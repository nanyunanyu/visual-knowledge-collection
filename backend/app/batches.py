from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any
from pathlib import Path, PurePosixPath
from uuid import uuid4
from urllib.parse import urldefrag, urlparse
from .errors import BusinessError
from pydantic import BaseModel, Field
from . import constants, fetch, agent, parsing, records, vision, discovery, workers
from . import db as storage
from .repositories import gallery as gallery_store
from .collection import ingest as collected_images
from .repositories import vision as vision_store
from .jobs import repository as jobs
from . import settings as config_store
from . import projects

class SourceBatchInput(BaseModel):
    name: str = Field(default="", max_length=200)
    source_ids: list[str] = Field(min_length=1)
    target_images: int = Field(default=0, ge=0, le=1_000_000)
    project_id: str = Field(default=projects.UNGROUPED_PROJECT_ID, min_length=1, max_length=80)


def _fetch_with_retry(request):
    for attempt in range(3):
        try:
            return request()
        except Exception as exc:
            if attempt == 2 or not fetch.is_transient_error(exc):
                raise
            time.sleep(0.5 * (attempt + 1))

def list_batches():
    with storage.connect() as db:
        rows = db.execute("""SELECT b.*,COUNT(r.id) AS total,
          SUM(CASE WHEN r.status='approved' THEN 1 ELSE 0 END) AS approved,
          SUM(CASE WHEN r.status='pending' THEN 1 ELSE 0 END) AS pending,
          SUM(CASE WHEN r.status='rejected' THEN 1 ELSE 0 END) AS rejected,
          (SELECT kind FROM gallery_jobs WHERE batch_id=b.id) AS kind,p.name AS project_name
          FROM batches b LEFT JOIN records r ON r.batch_id=b.id LEFT JOIN projects p ON p.id=b.project_id
          GROUP BY b.id,p.name ORDER BY b.created_at DESC""").fetchall()
    return [storage.row_dict(r) for r in rows]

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
                discovery.register_legacy_source(source_id, url)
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
        discovery.register_legacy_source(source_id, url)
        config_store._event(batch_id, source_id, "complete", result, summary if result == "succeeded" else details)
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

def create_source_batch(payload: SourceBatchInput):
    ids = sorted(set(payload.source_ids))
    if not config_store._public_profile("agent")["configured"]:
        raise BusinessError(503,"请先在设置页配置主 Agent 和子 Agent 模型")
    with storage.connect() as db:
        db.lock(*(f"source:{source_id}" for source_id in ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            count = db.execute(f"SELECT COUNT(*) FROM sources WHERE deleted_at='' AND id IN ({placeholders})", chunk).fetchone()[0]
            if count != len(chunk):
                raise BusinessError(422, "所选来源中包含已删除或未知条目")
        for source_id in ids:
            discovery.check_manual_source(db, source_id)
        return enqueue_manual_batch(db, payload, ids)


def enqueue_manual_batch(db, payload, ids):
    batch_id = str(uuid4())
    name = payload.name.strip() or f"采集批次 {datetime.now().strftime('%Y%m%d-%H%M%S')}"
    project_id = projects.require_project(db, payload.project_id)
    db.execute("INSERT INTO batches(id,name,created_at,source_name,status,target_images,project_id) VALUES(?,?,?,?,?,?,?)",
               (batch_id,name,storage.now(),f"手动选择 {len(ids)} 个来源","queued",payload.target_images,project_id))
    db.executemany("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",
                   ((str(uuid4()),batch_id,source_id,storage.now()) for source_id in ids))
    workers.submit(db, "manual_dispatch", scope=f"collect:{batch_id}", batch_id=batch_id)
    return {"id":batch_id,"name":name,"status":"queued","sources":len(ids)}

def _dispatch_batch(batch_id: str):
    config_store._event(batch_id,None,"dispatch","running","主 Agent 开始调度所选来源")
    with storage.connect() as db:
        if not db.execute("UPDATE batches SET status='running' WHERE id=? AND status!='cancelled'", (batch_id,)).rowcount:
            return
    last_source_id = ""
    while True:
        with storage.connect() as db:
            if db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()[0] == "cancelled":
                return
            rows = db.execute("""SELECT bs.source_id,s.name,s.url,s.acquisition
                FROM batch_sources bs JOIN sources s ON s.id=bs.source_id
                WHERE bs.batch_id=? AND bs.status='queued' AND bs.source_id>? ORDER BY bs.source_id LIMIT ?""",
                              (batch_id, last_source_id, constants.SOURCE_DISPATCH_PAGE_SIZE)).fetchall()
        if not rows:
            break
        last_source_id = rows[-1]["source_id"]
        try:
            plan = agent._run_codex(
                "你是本批次主 Agent。只能调度用户已选择的来源，不得新增来源。"
                "按公开可访问、低风险、适配成本低的顺序安排子 Agent。"
                "source_order 仅填写以下列表中的 source_id，每个 ID 只填一次。\n"
                + json.dumps([dict(r) for r in rows], ensure_ascii=False),
                config_store._profile("agent")["main_agent_model"], schema=agent.DISPATCH_SCHEMA,
            )
            order=plan.get("source_order",[]); allowed={r["source_id"] for r in rows}
            if isinstance(order,list) and set(order).issubset(allowed):
                by_id = {r["source_id"]: r for r in rows}
                rows = [by_id[sid] for sid in dict.fromkeys([*order, *by_id])]
            config_store._event(batch_id,None,"dispatch","succeeded",plan.get("summary","主 Agent 已安排来源子任务"))
        except Exception as exc:
            config_store._event(batch_id, None, "dispatch", "warning", f"主 Agent 调度不可用，按目录顺序继续：{exc}")
        for row in rows:
            with storage.connect() as db:
                current = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
                if not current or current[0] == "cancelled":
                    return
                if storage.image_target_reached(db, batch_id):
                    db.execute("""UPDATE batch_sources SET status='skipped',stage='complete',progress=100,
                        error='已达到批次图片目标，未再采集',updated_at=? WHERE batch_id=? AND status='queued'""",
                               (storage.now(), batch_id))
                    db.commit()
                    reached = True
                else:
                    reached = False
            if reached:
                config_store._event(batch_id, None, "collect", "succeeded", "已达到批次图片目标，后续来源不再采集")
                break
            _source_task(batch_id, row["source_id"])
    with storage.connect() as db:
        db.execute("""UPDATE batches SET status=CASE WHEN EXISTS (SELECT 1 FROM batch_sources
            WHERE batch_id=batches.id AND status='failed') THEN 'completed_with_errors'
            WHEN EXISTS (SELECT 1 FROM batch_sources WHERE batch_id=batches.id AND status='partial') THEN 'partial'
            ELSE 'completed' END
            WHERE id=? AND status='running' AND NOT EXISTS (SELECT 1 FROM batch_sources
            WHERE batch_id=batches.id AND status IN ('queued','running'))""", (batch_id,))

def cancel_batch(batch_id: str):
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}")
        row=db.execute("SELECT id FROM batches WHERE id=?",(batch_id,)).fetchone()
        if not row: raise BusinessError(404,"未找到该批次")
        db.execute("UPDATE batches SET status='cancelled' WHERE id=?",(batch_id,))
        db.execute("UPDATE batch_sources SET status='cancelled',stage='cancelled',updated_at=? WHERE batch_id=? AND status='queued'",(storage.now(),batch_id))
        jobs.set_batch_cancelled(db, batch_id, ('manual_dispatch', 'manual_source', 'gallery_discovery', 'gallery_incremental', 'gallery_revalidate', 'vision_auto'))
    discovery.cancel_job(batch_id)
    config_store._event(batch_id,None,"cancel","cancelled","用户取消批次；当前来源请求结束后停止后续调度")
    return {"ok":True,"status":"cancelled"}

class ResumeInput(BaseModel):
    retry_failed: bool = False

def resume_batch(batch_id: str, payload: ResumeInput | None = None):
    retry_failed = bool(payload and payload.retry_failed)
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", "vision-review")
        row = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
        if not row:
            raise BusinessError(404, "未找到该批次")
        if row["status"] != "cancelled":
            raise BusinessError(409, "只有已取消的批次可以恢复")
        kind = discovery.resume_cancelled_batch(db, batch_id, retry_failed=retry_failed)
        if kind == "manual":
            workers.submit(db, "manual_dispatch", scope=f"collect:{batch_id}", batch_id=batch_id)
        else:
            discovery.queue_existing(db, batch_id)
    detail = "已恢复被取消打断的采集，并清除失败记录后重新排队" if retry_failed else "已恢复被取消打断的采集；失败来源保持不变"
    config_store._event(batch_id, None, "resume", "queued", detail)
    return {"ok": True, "status": "queued", "retry_failed": retry_failed}

def delete_batch(batch_id: str):
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", "vision-review")
        batch = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
        if not batch:
            raise BusinessError(404, "未找到该批次")
        if batch["status"] in {"queued", "running"}:
            raise BusinessError(409, "请先取消正在运行的批次")
        if db.execute("SELECT 1 FROM jobs WHERE batch_id=? AND status IN ('queued','running')", (batch_id,)).fetchone():
            raise BusinessError(409, "请等待批次后台任务结束后再删除")
        if db.execute("SELECT 1 FROM review_vision_queue WHERE batch_id=?", (batch_id,)).fetchone():
            raise BusinessError(409, "请等待图文审核的 AI 任务结束后再删除")
        files = [row[0] for row in db.execute("SELECT stored_file FROM records WHERE batch_id=?", (batch_id,))]
        db.execute("DELETE FROM image_observations WHERE batch_id=?", (batch_id,))
        db.execute("DELETE FROM batch_events WHERE batch_id=?", (batch_id,))
        db.execute("DELETE FROM gallery_candidates WHERE batch_id=?", (batch_id,))
        db.execute("DELETE FROM gallery_jobs WHERE batch_id=?", (batch_id,))
        db.execute("DELETE FROM batches WHERE id=?", (batch_id,))
        db.commit()
    for name in files:
        path = storage.IMAGE_DIR / Path(name).name
        if path.is_file():
            path.unlink()
    return {"ok": True}

def batch_source_status(batch_id: str, source_offset: int = 0, candidate_offset: int = 0):
    with storage.connect() as db:

        batch = db.execute("SELECT status,target_images FROM batches WHERE id=?", (batch_id,)).fetchone()
        if not batch:
            raise BusinessError(404, "未找到该批次")
        source_total, source_active = db.execute("""SELECT COUNT(*),COUNT(CASE WHEN status IN ('running','queued') THEN 1 END)
            FROM batch_sources WHERE batch_id=?""", (batch_id,)).fetchone()
        rows=db.execute("""SELECT bs.*,s.name,s.url,s.license FROM batch_sources bs JOIN sources s ON s.id=bs.source_id
            WHERE bs.batch_id=? ORDER BY s.name,bs.source_id LIMIT 100 OFFSET ?""", (batch_id,max(0, source_offset))).fetchall()
        discovery_detail = gallery_store.batch_details(db, batch_id, candidate_offset)
        events=db.execute("SELECT * FROM batch_events WHERE batch_id=? ORDER BY id DESC LIMIT 200",(batch_id,)).fetchall()
        counts = dict(db.execute(f"""SELECT {constants.VISION_STATE} AS state,COUNT(*) FROM records r
            JOIN record_vision v ON v.record_id=r.id WHERE r.batch_id=? AND v.automatic=1 GROUP BY state""", (batch_id,)))
        counts.pop("not_applicable", None)
        failures = db.execute(f"""SELECT * FROM (SELECT r.id,r.file,{constants.VISION_STATE} AS state,v.error FROM records r
            JOIN record_vision v ON v.record_id=r.id WHERE r.batch_id=? AND v.automatic=1)
            WHERE state IN ('recognition_failed','generation_failed') ORDER BY file,id LIMIT 100""", (batch_id,)).fetchall()
        job = db.execute("SELECT status,total,processed,error,kind FROM batch_vision_jobs WHERE batch_id=?", (batch_id,)).fetchone()
        review_running = bool(db.execute("SELECT 1 FROM review_vision_queue WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone())
        recheck_count = db.execute(f"""SELECT COUNT(*) FROM records r LEFT JOIN record_vision v ON v.record_id=r.id
            WHERE r.batch_id=? AND ({constants.LEGACY_RECHECK_ELIGIBLE})""", (batch_id,)).fetchone()[0]
        available = (batch["status"] in ("completed", "completed_with_errors", "cancelled") and not source_active
                     and not (job and job["status"] == "running") and not review_running
                     and not (counts.get("recognition_running") or counts.get("generation_running")))
        collected_images = db.execute("SELECT COALESCE(SUM(collected_count),0) FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    return {"status": batch["status"], "target_images": batch["target_images"], "collected_images": collected_images,
            "discovery": discovery_detail, "sources": [storage.row_dict(row) for row in rows],
            "source_total": source_total, "events": [storage.row_dict(row) for row in events],
            "vision": {"counts": counts, "failures": [storage.row_dict(row) for row in failures], "job": storage.row_dict(job) if job else None,
                       "review_running": review_running, "legacy_recheck_count": recheck_count,
                       "can_recheck": available and recheck_count > 0,
                       "can_retry": available and any(counts.get(state) for state in constants.VISION_RETRYABLE_STATES)}}

def retry_source(batch_id: str,source_id: str):
    gallery_retry = discovery.retry_batch_source(batch_id, source_id)
    if gallery_retry is not None:
        return gallery_retry
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", "vision-review")
        if db.execute("SELECT 1 FROM batch_vision_jobs WHERE batch_id=? AND status='running'", (batch_id,)).fetchone():
            raise BusinessError(409, "请等待批次 AI 补跑结束后再重试来源")
        if db.execute("SELECT 1 FROM review_vision_queue WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone():
            raise BusinessError(409, "请等待图文审核批量 AI 处理结束后再重试来源")
        row=db.execute("SELECT status FROM batch_sources WHERE batch_id=? AND source_id=?",(batch_id,source_id)).fetchone()
        if not row: raise BusinessError(404,"未找到该批次来源")
        if row["status"] not in {"failed", "partial"}: raise BusinessError(409,"只有失败或待继续的来源任务可以重试")
        if not db.execute("SELECT 1 FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone():
            raise BusinessError(409,"该来源已从目录删除，无法重试")
        discovery.check_manual_source(db, source_id)
        db.execute("UPDATE batch_sources SET status='queued',stage='queued',error='',attempts=attempts+1,updated_at=? WHERE batch_id=? AND source_id=?",(storage.now(),batch_id,source_id)); db.execute("UPDATE batches SET status='running' WHERE id=?",(batch_id,))
        workers.submit(db, "manual_source", scope=f"collect:{batch_id}:{source_id}", batch_id=batch_id, source_id=source_id)
    return {"ok":True,"status":"queued"}

def batch_events(batch_id: str):
    with storage.connect() as db:
        rows = db.execute("""SELECT e.*,r.file,r.knowledge_point FROM events e JOIN records r ON r.id=e.record_id
          WHERE r.batch_id=? ORDER BY e.id DESC LIMIT 100""", (batch_id,)).fetchall()
    return [storage.row_dict(r) for r in rows]
