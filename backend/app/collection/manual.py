"""Manual source collection: page walk, image download, and screening."""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urlparse
from uuid import uuid4

from .. import config as config_store
from .. import constants, workers
from .. import db as storage
from ..errors import BusinessError
from ..infrastructure import fetch
from ..records import service as records
from ..repositories import vision as vision_store
from ..vision import service as vision
from . import ingest as collected_images
from . import page as parsing
from . import runs

def _fetch_with_retry(request):
    for attempt in range(3):
        try:
            return request()
        except Exception as exc:
            if attempt == 2 or not fetch.is_transient_error(exc):
                raise
            time.sleep(0.5 * (attempt + 1))
MAX_HTML_PAGES_PER_RUN = 120


def _walk_html_candidates(page: bytes, content_type: str, final_url: str, hosts: set[str], extra_hosts: set[str],
                         fetch_document, *, checkpoint: dict[str, Any] | None = None
                         ) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """Collect same-site images and return a resumable checkpoint when page-capped."""
    html_types = {"text/html", "application/xhtml+xml"}
    entry = urldefrag(final_url).url
    pending = deque(dict.fromkeys(checkpoint.get("pending", [])) if checkpoint else [entry])
    visited: set[str] = set(checkpoint.get("visited", [])) if checkpoint else set()
    found: list[str] = []
    errors: list[str] = []
    deferred: list[str] = []
    pages = 0
    while pending and pages < MAX_HTML_PAGES_PER_RUN:
        target = pending.popleft()
        if target in visited:
            continue
        pages += 1
        if target == entry and not visited:
            blob, mime, current = page, content_type, final_url
        else:
            try:
                blob, mime, current = fetch_document(target)
            except Exception as exc:
                errors.append(f"{target}: {exc}")
                if fetch.is_transient_error(exc):
                    deferred.append(target)
                else:
                    visited.add(target)
                continue
        visited.update((target, urldefrag(current).url))
        if mime not in html_types:
            continue
        found.extend(parsing._collect_html_images(blob, current, hosts, extra_hosts))
        parser = parsing._Links()
        try:
            parser.feed(blob.decode("utf-8", "replace"))
            parser.close()
        except Exception:
            parser = parsing._Links()
        navigation_scope = (hosts - extra_hosts) | {urlparse(final_url).hostname or "", urlparse(current).hostname or ""}
        skip = visited | set(pending) | set(deferred)
        sections = parsing.select_section_pages(parser.page_links, current, navigation_scope, skip=skip,
                                                use_agent=(target == entry and checkpoint is None))
        for link in [*parsing.next_page_urls(parser.page_links, parser.next, current, navigation_scope), *sections]:
            if link not in skip:
                pending.append(link)
                skip.add(link)
    remaining = [*pending, *deferred]
    state = {"pending": remaining, "visited": sorted(visited)} if remaining else {}
    return list(dict.fromkeys(found)), state, errors

def _source_task(batch_id: str, source_id: str):
    try:
        options = config_store._collector_options()
        policy = options["policy"]
        image_limit = options["max_image_mib"] * constants.MIB
        mode = options["resolution_mode"]
        minimum_resolution = (options["custom_long_edge"], options["custom_short_edge"]) if mode == "custom" else constants.RESOLUTION_PRESETS.get(mode)
        with storage.connect() as db:
            source = db.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if not source: raise ValueError("来源已不存在")
        url = (source["url"] or "").strip()
        acquisition = source["acquisition"] or ""
        extra_hosts = {item.strip().lower() for item in (source["extra_hosts"] or "").split(",") if item.strip()}
        access_policy = (source["access_policy"] or "auto").strip().lower()
        if not url or not urlparse(url).hostname: raise ValueError("来源没有可访问的网址，需人工接入")
        if access_policy == "manual":
            raise ValueError("该来源已标记为仅人工接入；把采集策略改为 auto 或 credentials 后可自动尝试")
        hints = [term for term in ("申请", "采购", "商务", "登录", "授权", "洽谈") if term in acquisition.lower()]
        if hints and policy == "strict":
            raise ValueError("该来源需要申请、采购或授权，已标记为待人工接入")
        host = urlparse(url).hostname.lower().rstrip(".")
        credentials = config_store._source_credentials(source_id)
        detail = "打开来源入口"
        if hints:
            detail = f"获取方式提示：{acquisition}；按开放策略继续尝试采集。" + detail
        config_store._event(batch_id, source_id, "validation", "running", detail)
        page, content_type, final_url = _fetch_with_retry(
            lambda: fetch._bounded_fetch(url, {host}, extra_hosts=extra_hosts, credentials=credentials,
                                         policy=policy, verify_tls=False))
        media_scope = {host} | extra_hosts
        summary = "入口页面已有 JPEG/PNG，直接采集"

        def fetch_document(target: str) -> tuple[bytes, str, str]:
            return _fetch_with_retry(lambda: fetch._bounded_fetch(
                target, media_scope, extra_hosts=extra_hosts, credentials=credentials, policy=policy))

        def fetch_json(target: str) -> Any:
            blob, _, _ = fetch_document(target)
            return json.loads(blob.decode("utf-8", errors="replace") or "null")

        json_types = {"application/json", "application/ld+json", "text/json"}
        xml_types = {"application/xml", "text/xml", "application/rss+xml", "application/atom+xml"}
        html_types = {"text/html", "application/xhtml+xml"}
        partial_scan = False
        checkpoint = {}
        saved = {}
        resuming_html = False

        def save_checkpoint(state):
            if state:
                saved["crawl_checkpoint"] = state
            elif "crawl_checkpoint" in saved:
                saved.pop("crawl_checkpoint")
            else:
                return
            with storage.connect() as db:
                serialized = json.dumps(saved, ensure_ascii=False) if saved else ""
                db.execute("UPDATE batch_sources SET adapter_json=?,updated_at=? WHERE batch_id=? AND source_id=?",
                           (serialized, storage.now(), batch_id, source_id))

        if content_type in html_types:
            with storage.connect() as db:
                raw = db.execute("SELECT adapter_json FROM batch_sources WHERE batch_id=? AND source_id=?",
                                 (batch_id, source_id)).fetchone()[0]
            try:
                saved = json.loads(raw) if raw else {}
            except (TypeError, json.JSONDecodeError):
                saved = {}
            if not isinstance(saved, dict):
                saved = {}
            previous = saved.get("crawl_checkpoint")
            resuming_html = isinstance(previous, dict) and bool(previous.get("pending"))
            candidates, checkpoint, page_errors = _walk_html_candidates(
                page, content_type, final_url, media_scope, extra_hosts, fetch_document,
                checkpoint=previous if resuming_html else None)
            partial_scan = bool(checkpoint.get("pending"))
            if page_errors:
                config_store._event(batch_id, source_id, "validation", "warning",
                                    f"{len(page_errors)} 个栏目访问失败。首个错误：{page_errors[0]}", source_status="running")
        elif content_type in xml_types:
            candidates = parsing._collect_sitemap(page, final_url, media_scope, extra_hosts)
        elif content_type in json_types:
            candidates = []
        else:
            config_store._event(batch_id, source_id, "collect", "partial", f"来源内容类型暂不支持自动抽取：{content_type}；已记录，可人工适配")
            return
        if not candidates and partial_scan:
            save_checkpoint(checkpoint)
            config_store._event(batch_id, source_id, "collect", "partial",
                                "已保存栏目扫描断点；本轮尚未发现图片，点击继续采集后会接着访问剩余页面。",
                                source_status="partial")
            return
        if not candidates and resuming_html:
            save_checkpoint({})
            with storage.connect() as db:
                count = db.execute("SELECT collected_count FROM batch_sources WHERE batch_id=? AND source_id=?",
                                   (batch_id, source_id)).fetchone()[0]
            if count:
                runs.register_legacy_source(source_id, url)
            config_store._event(batch_id, source_id, "complete", "succeeded" if count else "no_images",
                                f"栏目扫描结束，最后一轮无新增。批次已入库 {count} 张。")
            return
        if not candidates:
            try:
                recovered = parsing.recover_collection(page, content_type, final_url, media_scope)
            except ValueError as exc:
                if parsing._credential_wall(str(exc)) or "需人工或凭据接入" in str(exc):
                    raise
                recovered = None
            if recovered:
                summary = "子 Agent 根据入口页面给出可回放的图片地址"
                media_scope |= set(recovered["media_hosts"])
                with storage.connect() as db:
                    db.execute("UPDATE batch_sources SET adapter_json=?,progress=20,updated_at=? WHERE batch_id=? AND source_id=?",
                               (json.dumps({**recovered, "version": 2}, ensure_ascii=False), storage.now(), batch_id, source_id))
                    db.commit()
                if recovered["kind"] == "json_list":
                    document = json.loads(page.decode("utf-8", errors="replace") or "null")
                    candidates = parsing._collect_json_images(document, final_url, recovered, fetch_json, media_scope, extra_hosts)
                else:
                    candidates = list(recovered["image_urls"])
        looked_further = False
        if not candidates:
            explored, looked_further = parsing.explore_download_entries(page, content_type, final_url, media_scope, fetch_document)
            if explored:
                summary = "子 Agent 从站内链接探寻到图片下载入口"
                recovered = {"kind": "html_images", "entry_url": final_url, "media_hosts": sorted(media_scope),
                             "items_path": "", "image_field": "", "id_field": "", "next_path": "",
                             "image_urls": explored, "image_select": parsing._empty_image_select()}
                with storage.connect() as db:
                    db.execute("UPDATE batch_sources SET adapter_json=?,progress=20,updated_at=? WHERE batch_id=? AND source_id=?",
                               (json.dumps({**recovered, "version": 2}, ensure_ascii=False), storage.now(), batch_id, source_id))
                    db.commit()
                candidates = explored
        if not candidates:
            rendered = parsing.render_image_urls(final_url, media_scope)
            if rendered:
                summary = "浏览器渲染后得到图片地址"
                media_scope |= {(urlparse(item).hostname or "").lower().rstrip(".") for item in rendered}
                candidates = rendered
        if not candidates:
            raise ValueError("已探寻站内链接，仍没有可下载的 JPEG/PNG" if looked_further else "入口页面没有可下载的 JPEG/PNG")
        candidates = parsing.thin_numbered_series(candidates)
        config_store._event(batch_id, source_id, "validation", "succeeded", f"发现 {len(candidates)} 个图片候选", source_status="running")
        settings = vision.model_settings()
        source_subjects = [subject for subject in constants.VISION_CATEGORIES if subject in source["disciplines"]]
        context = {"subject": source_subjects[0] if len(source_subjects) == 1 else "",
                   "source_subjects": source_subjects, "image_types": source["image_types"][:300]}
        accepted = 0
        denied = 0
        skipped = 0
        below_resolution = 0
        unrelated = 0
        vision_empty = 0
        target_met = False
        for index, image_url in enumerate(candidates):
            with storage.connect() as db:
                batch_state = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
                if batch_state and storage.image_target_reached(db, batch_id):
                    target_met = True
                    break
            if not batch_state or batch_state[0]=="cancelled":
                config_store._event(batch_id,source_id,"cancel","cancelled","批次已取消，停止当前来源采集")
                return
            time.sleep(0.4)
            try:
                blob, mime, resolved = _fetch_with_retry(lambda: fetch._bounded_fetch(
                    image_url, media_scope, image_limit, extra_hosts=extra_hosts, credentials=credentials, policy=policy))
                if mime not in {"image/jpeg","image/png"}:
                    skipped += 1
                    continue
                digest, quality, note = records.image_quality(blob, minimum_resolution=minimum_resolution)
                if quality == "below_resolution":
                    below_resolution += 1
                    continue
                if quality == "reject":
                    skipped += 1
                    continue
                filename = Path(urlparse(resolved).path).name or f"source-{index+1}.jpg"
                ext = Path(filename).suffix.lower()
                if ext not in constants.ALLOWED_IMAGES: ext = ".jpg" if mime == "image/jpeg" else ".png"
                filename = re.sub(r"[^\w.-]", "_", filename)[:100] or f"image-{index+1}{ext}"
                record_id = hashlib.sha256(f"{batch_id}:{source_id}:{resolved}".encode()).hexdigest()[:32]
                with storage.connect() as db:
                    known_digest = db.execute("SELECT 1 FROM image_hashes WHERE sha256=?", (digest,)).fetchone()
                recognition = None if known_digest else vision._screen_image(blob, context, settings, stage="recognition_screen")
                with storage.connect() as db:
                    db.lock(f"batch:{batch_id}", f"digest:{digest}")
                    if db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()[0] == "cancelled":
                        db.execute("UPDATE batch_sources SET status='cancelled',stage='cancelled',updated_at=? WHERE batch_id=? AND source_id=?",
                                   (storage.now(), batch_id, source_id))
                        return
                    if storage.image_target_reached(db, batch_id):
                        target_met = True
                        break
                    prior = db.execute("SELECT record_id FROM image_hashes WHERE sha256=?", (digest,)).fetchone()
                    if prior:
                        collected_images.duplicate(db, digest=digest, batch_id=batch_id, source_id=source_id,
                                                   source_url=resolved, record_id=prior["record_id"])
                        db.commit()
                        continue
                    if vision._vision_miss(recognition, context["subject"]):
                        outcome = "uncertain" if recognition and recognition["relevance"] == "uncertain" else "unrelated"
                        db.execute("""INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,created_at)
                            VALUES(?,?,?,?,?,?)""", (digest, batch_id, source_id, resolved, outcome, storage.now()))
                        unrelated += 1
                        db.commit()
                        continue
                    subject = recognition["subject"]
                    collected_images.store(db, batch_id=batch_id, source_id=source_id, source_url=resolved,
                        source_name=source["name"], license_name=source["license"], record_id=record_id,
                        filename=filename, blob=blob, digest=digest, quality=quality, quality_note=note,
                        discipline=constants.VISION_CATEGORIES[subject], subject=subject,
                        image_type=recognition["image_type"], description="图片已通过相关性筛查，知识点待生成。",
                        event=f"适配器版本 2；来源 {source['name']}")
                    vision_store.insert_screened(db, record_id, recognition, context)
                    workers.auto_vision(db, batch_id=batch_id, source_id=source_id, record_id=record_id)
                    db.commit()
                    accepted += 1
            except BusinessError as exc:
                if not vision._empty_stream(exc):
                    raise
                vision_empty += 1
                continue
            except Exception as exc:
                message = str(exc)
                if "HTTP 401" in message or "HTTP 403" in message:
                    denied += 1
                    if policy == "strict":
                        raise ValueError("来源拒绝访问；停止采集，不尝试绕过访问控制") from exc
                    continue
                skipped += 1
                continue
        with storage.connect() as db:
            collected_total, duplicate_total = db.execute("SELECT collected_count,duplicate_count FROM batch_sources WHERE batch_id=? AND source_id=?",
                                                          (batch_id, source_id)).fetchone()
            target_met = target_met or storage.image_target_reached(db, batch_id)
        save_checkpoint(checkpoint if not target_met else {})
        if partial_scan and not target_met:
            config_store._event(
                batch_id, source_id, "collect", "partial",
                f"本轮新增 {accepted} 张，重复跳过 {duplicate_total} 张，相关性未通过 {unrelated} 张，其他跳过 {skipped} 张；栏目扫描尚有未访问页面，已保存断点，可点击继续采集。",
                source_status="partial",
            )
            return
        resolution_note = ""
        if below_resolution and minimum_resolution:
            long_edge, short_edge = minimum_resolution
            resolution_note = f"，低于 {long_edge}×{short_edge} 分辨率跳过 {below_resolution} 张"
        if not collected_total and not duplicate_total and not target_met:
            if vision_empty and not unrelated:
                raise ValueError("视觉识别失败：模型返回的事件流没有可用内容")
            raise ValueError(f"没有图片符合采集条件（相关性未通过 {unrelated} 张，其他跳过 {skipped} 张，拒绝访问 {denied} 张{resolution_note}）")
        stop_note = "，达到批次图片目标后停止" if target_met else ""
        result = "succeeded" if collected_total else "skipped" if target_met else "no_images"
        details = f"新增 {accepted} 张，重复跳过 {duplicate_total} 张，相关性未通过 {unrelated} 张，其他跳过 {skipped} 张，拒绝访问 {denied} 张{resolution_note}{stop_note}"
        config_store._event(batch_id, source_id, "collect", "succeeded", details, source_status="running")
        runs.register_legacy_source(source_id, url)
        config_store._event(batch_id, source_id, "complete", result, f"{summary}。{details}" if result == "succeeded" else details)
    except Exception as exc:
        config_store._event(batch_id,source_id,"failed","failed",str(exc.detail) if isinstance(exc, BusinessError) else str(exc))
    finally:
        with storage.connect() as db:
            db.lock(f"batch:{batch_id}")
            pending=db.execute("SELECT COUNT(*) FROM batch_sources WHERE batch_id=? AND status IN ('queued','running')",(batch_id,)).fetchone()[0]
            failures=db.execute("SELECT COUNT(*) FROM batch_sources WHERE batch_id=? AND status='failed'",(batch_id,)).fetchone()[0]
            partial = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND status='partial'", (batch_id,)).fetchone()
            statuses = {row[0] for row in db.execute("SELECT DISTINCT status FROM batch_sources WHERE batch_id=?", (batch_id,))}
            result = ("running" if pending else "completed_with_errors" if failures else "partial" if partial
                      else "no_images" if statuses == {"no_images"} else "completed")
            db.execute("UPDATE batches SET status=? WHERE id=? AND status!='cancelled'", (result, batch_id))


def _job_terminal(state):
    if not state or state[0] == "cancelled":
        return "cancelled", "", None
    if state[0] == "failed":
        return "failed", state[1], None
    return "completed", "", None


def _handle_manual_source(job):
    _source_task(job["batch_id"], job["source_id"])
    with storage.connect() as connection:
        state = connection.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?",
                                   (job["batch_id"], job["source_id"])).fetchone()
    return _job_terminal(state)


def register_jobs():
    from ..jobs.service import register

    register("manual_source", _handle_manual_source)
