"""Manual source collection unified onto the standalone script authoring and sandbox replay pipeline."""
from __future__ import annotations

import time
from threading import Event
from urllib.parse import urlparse

from .. import config as config_store
from .. import constants
from .. import db as storage
from ..errors import BusinessError
from ..infrastructure import fetch
from ..vision import service as vision
from . import gallery, search

MAX_HTML_PAGES_PER_RUN = 120


def _fetch_with_retry(request):
    for attempt in range(3):
        try:
            return request()
        except Exception as exc:
            if attempt == 2 or not fetch.is_transient_error(exc):
                raise
            time.sleep(0.5 * (attempt + 1))


def _ensure_manual_gallery(source_id: str, source: storage.Row) -> tuple[bool, str]:
    """Ensure a gallery_sources record exists for a manual source and return (needs_validation, subject)."""
    raw_url = (source["url"] or "").strip()
    try:
        canonical = search.normalized_url(raw_url)
    except ValueError:
        canonical = raw_url
    subject = next((item for item in constants.VISION_CATEGORIES if item in (source["disciplines"] or "")), "")

    with storage.connect() as db:
        db.lock("gallery-catalog", f"source:{source_id}")
        row = db.execute(
            "SELECT source_id,state,adapter_version,subject FROM gallery_sources WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if not row:
            db.execute(
                """INSERT INTO gallery_sources(source_id,canonical_url,origin_url,subject,state,topic)
                VALUES(?,?,?,?,'testing','') ON CONFLICT DO NOTHING""",
                (source_id, canonical, canonical, subject),
            )
            db.execute("INSERT INTO gallery_aliases(url,source_id) VALUES(?,?) ON CONFLICT DO NOTHING", (canonical, source_id))
            return True, subject
        needs_validation = row["state"] not in {"validated", "ready"} or not row["adapter_version"]
        if needs_validation and row["state"] != "testing":
            db.execute(
                "UPDATE gallery_sources SET state='testing',validation_json='[]',subject=CASE WHEN subject='' THEN ? ELSE subject END WHERE source_id=?",
                (subject, source_id),
            )
        return needs_validation, row["subject"] or subject


def _source_task(batch_id: str, source_id: str):
    validate = True
    try:
        options = config_store._collector_options()
        policy = options["policy"]
        with storage.connect() as db:
            source = db.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if not source:
            raise ValueError("来源已不存在")
        url = (source["url"] or "").strip()
        acquisition = source["acquisition"] or ""
        access_policy = (source["access_policy"] or "auto").strip().lower()
        if not url or not urlparse(url).hostname:
            raise ValueError("来源没有可访问的网址，需人工接入")
        if access_policy == "manual":
            raise ValueError("该来源已标记为仅人工接入；把采集策略改为 auto 或 credentials 后可自动尝试")
        hints = [term for term in ("申请", "采购", "商务", "登录", "授权", "洽谈") if term in acquisition.lower()]
        if hints and policy == "strict":
            raise ValueError("该来源需要申请、采购或授权，已标记为待人工接入")

        credentials = config_store._source_credentials(source_id)
        if hints:
            config_store._event(
                batch_id,
                source_id,
                "validation",
                "running",
                f"获取方式提示：{acquisition}；按开放策略继续尝试采集。",
                source_status="running",
            )

        validate, subject = _ensure_manual_gallery(source_id, source)
        with storage.connect() as db:
            gallery_row = db.execute(
                "SELECT state,adapter_version,topic FROM gallery_sources WHERE source_id=?",
                (source_id,),
            ).fetchone()

        if not validate and gallery_row:
            with storage.connect() as db:
                enabled_row = db.execute(
                    "SELECT enabled FROM gallery_adapters WHERE source_id=? AND version=?",
                    (source_id, gallery_row["adapter_version"]),
                ).fetchone()
            if enabled_row and not enabled_row[0]:
                raise ValueError("该来源采集脚本已停用；请在来源台账启用或重新验证后再采集")

        source_subjects = [item for item in constants.VISION_CATEGORIES if item in (source["disciplines"] or "")]
        context = {
            "subject": subject,
            "source_subjects": source_subjects,
            "topic": gallery_row["topic"] if gallery_row else "",
            "image_types": (source["image_types"] or "")[:300],
        }
        settings = vision.model_settings()
        screened: dict = {}
        session = gallery.PublicSession(batch_id, Event(), verify_entry_tls=False)

        if validate:
            matched_id = gallery._validate_gallery(
                session, source_id, source, context, settings, screened, kind="manual", credentials=credentials
            )
            if matched_id != source_id:
                return

        try:
            gallery._collect_gallery(
                session,
                source,
                context,
                settings,
                screened,
                kind="manual",
                credentials=credentials,
            )
        except gallery.AdapterChanged as exc:
            if validate:
                raise
            config_store._event(batch_id, source_id, "validation", "running", f"{gallery._error(exc)}，正在重新嗅探并修复脚本")
            session.dynamic_images.clear()
            session.trial_blobs.clear()
            matched_id = gallery._validate_gallery(
                session, source_id, source, context, settings, screened, kind="manual", credentials=credentials
            )
            if matched_id != source_id:
                return
            gallery._collect_gallery(
                session,
                source,
                context,
                settings,
                screened,
                kind="manual",
                credentials=credentials,
            )
    except gallery.Interrupted:
        config_store._event(batch_id, source_id, "cancel", "cancelled", "批次已取消，停止当前来源采集")
    except Exception as exc:
        detail = str(exc.detail) if isinstance(exc, BusinessError) else str(exc)
        detail = config_store._redact_secrets(detail)[:1000]
        if isinstance(exc, gallery.AdapterChanged) or validate:
            try:
                with storage.connect() as db:
                    db.execute(
                        "UPDATE gallery_sources SET state='failed',last_result='failed',detail=? WHERE source_id=? AND state IN ('testing','validated')",
                        (detail, source_id),
                    )
            except Exception:
                pass
        config_store._event(batch_id, source_id, "failed", "failed", detail)
    finally:
        with storage.connect() as db:
            db.lock(f"batch:{batch_id}")
            pending = db.execute("SELECT COUNT(*) FROM batch_sources WHERE batch_id=? AND status IN ('queued','running')", (batch_id,)).fetchone()[0]
            failures = db.execute("SELECT COUNT(*) FROM batch_sources WHERE batch_id=? AND status='failed'", (batch_id,)).fetchone()[0]
            partial = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND status='partial'", (batch_id,)).fetchone()
            statuses = {row[0] for row in db.execute("SELECT DISTINCT status FROM batch_sources WHERE batch_id=?", (batch_id,))}
            result = (
                "running"
                if pending
                else "completed_with_errors"
                if failures
                else "partial"
                if partial
                else "no_images"
                if statuses == {"no_images"}
                else "completed"
            )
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
        state = connection.execute(
            "SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?",
            (job["batch_id"], job["source_id"]),
        ).fetchone()
    return _job_terminal(state)


def register_jobs():
    from ..jobs.service import register

    register("manual_source", _handle_manual_source)
