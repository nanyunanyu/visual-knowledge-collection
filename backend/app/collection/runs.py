"""Queue, resume, cancel, and execute gallery collection runs."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from threading import Event
from typing import Literal

from pydantic import BaseModel, Field

from .. import config as config_store
from .. import constants, workers
from .. import db as storage
from ..errors import BusinessError
from . import gallery, search
from .search import check_manual_source, continuable_gallery, recover_legacy_jobs, register_legacy_source

logger = logging.getLogger(__name__)
POLL_SECONDS = 2
def _enqueue_source(db: storage.Transaction, source_id: str, *, revalidate: bool, discipline: str = "") -> str:
    db.lock(f"source:{source_id}")
    source = db.execute("""SELECT s.name,s.disciplines,s.access_policy,g.* FROM sources s JOIN gallery_sources g ON g.source_id=s.id
        WHERE s.id=? AND s.deleted_at=''""", (source_id,)).fetchone()
    if not source:
        raise BusinessError(404, "未找到已登记的图库")
    if source["state"] == "alias" or source["access_policy"] == "manual":
        raise BusinessError(409, "该来源已合并或仅允许人工接入")
    if search._active_source(db, source_id):
        raise BusinessError(409, "该图库已有采集任务")
    if revalidate:
        subject = discipline or source["subject"] or next((item for item in constants.VISION_CATEGORIES if item in source["disciplines"]), "")
        if discipline and discipline not in constants.VISION_CATEGORIES:
            raise BusinessError(422, "请选择用于验证的学科")
        db.execute("UPDATE gallery_sources SET subject=?,state='testing',validation_json='[]' WHERE source_id=?", (subject, source_id))
    elif source["state"] not in {"validated", "ready"} or not source["adapter_version"]:
        raise BusinessError(409, "该图库需重新验证后才能续采")
    else:
        adapter_row = db.execute(
            "SELECT enabled FROM gallery_adapters WHERE source_id=? AND version=?",
            (source_id, source["adapter_version"]),
        ).fetchone()
        if adapter_row and not adapter_row[0]:
            raise BusinessError(409, "该来源采集脚本已停用，请先启用或重新验证")
    batch_id = search._new_batch(db, "重新验证" if revalidate else "增量采集", "", source["name"])
    kind = "revalidate" if revalidate else "incremental"
    db.execute("INSERT INTO gallery_jobs(batch_id,kind,state,source_id) VALUES(?,?,'queued',?)", (batch_id, kind, source_id))
    search._add_task(db, batch_id, source_id)
    workers.gallery(db, batch_id, source_id=source_id, kind=f"gallery_{kind}")
    return batch_id


def enqueue_ready(db: storage.Transaction) -> list[str]:
    """Queue one incremental batch for every gallery that can continue and is idle."""
    rows = db.execute("""SELECT g.source_id FROM gallery_sources g JOIN sources s ON s.id=g.source_id
        LEFT JOIN gallery_adapters a ON a.source_id=g.source_id AND a.version=g.adapter_version
        WHERE s.deleted_at='' AND g.state IN ('ready','validated') AND g.adapter_version>0
          AND COALESCE(a.enabled, 1)=1
          AND s.access_policy!='manual' AND NOT EXISTS (
            SELECT 1 FROM batch_sources bs WHERE bs.source_id=g.source_id AND bs.status IN ('queued','running'))
        ORDER BY s.name,g.source_id""").fetchall()
    return [_enqueue_source(db, row["source_id"], revalidate=False) for row in rows]


def resume_ready_sources():
    with storage.connect() as db:
        db.lock("gallery-schedule")
        batch_ids = enqueue_ready(db)
    return {"ids": batch_ids, "count": len(batch_ids)}


class SourceRunInput(BaseModel):
    revalidate: bool = False
    discipline: str = Field(default="", max_length=100)


def run_source(source_id: str, payload: SourceRunInput):
    if payload.revalidate:
        search._require_validation_models()
    with storage.connect() as db:
        db.lock("gallery-schedule")
        batch_id = _enqueue_source(db, source_id, revalidate=payload.revalidate, discipline=payload.discipline)
    return {"id": batch_id, "status": "queued"}


class PauseInput(BaseModel):
    paused: bool


def pause_source(source_id: str, payload: PauseInput):
    with storage.connect() as db:
        db.lock("gallery-schedule", f"source:{source_id}")
        if not db.execute("UPDATE gallery_sources SET paused=? WHERE source_id=? AND state IN ('ready','validated')",
                          (int(payload.paused), source_id)).rowcount:
            raise BusinessError(409, "请先验证该图库的适配器")
    return {"paused": payload.paused}


def _can_collect(row) -> bool:
    return bool(row["adapter_version"]) and (
        _resumable_cursor(row["cursor"]) or row["state"] in {"ready", "validated"})


def queue_gallery_sources(db: storage.Transaction, batch_id: str, source_ids: list[str]) -> bool:
    """Queue one worker per failed gallery source. Leave the parent gallery job unchanged."""
    job = db.execute("SELECT kind FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
    if job is None:
        return False
    rows = []
    for source_id in source_ids:
        row = db.execute("""SELECT bs.status,g.state,g.adapter_version,g.cursor
            FROM batch_sources bs JOIN gallery_sources g ON g.source_id=bs.source_id
            WHERE bs.batch_id=? AND bs.source_id=?""", (batch_id, source_id)).fetchone()
        if row is None:
            if db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone():
                raise BusinessError(409, "该来源不能在此批次重试")
            raise BusinessError(404, "未找到该批次来源")
        rows.append((source_id, row))
    needs_validation = False
    for source_id, row in rows:
        if row["status"] not in {"failed", "partial"}:
            raise BusinessError(409, "只有失败或待继续的来源任务可以重试")
        if db.execute("""SELECT 1 FROM batch_sources WHERE source_id=? AND batch_id!=? AND status IN ('queued','running')""",
                      (source_id, batch_id)).fetchone():
            raise BusinessError(409, "该图库已有采集任务")
        if row["state"] == "failed" and not _can_collect(row) and job["kind"] == "discovery":
            needs_validation = True
    if needs_validation:
        search._require_validation_models()
    for source_id, row in rows:
        collecting = _can_collect(row)
        if row["state"] == "failed":
            if collecting:
                db.execute("UPDATE gallery_sources SET state='ready',detail='' WHERE source_id=?", (source_id,))
            else:
                db.execute("UPDATE gallery_sources SET state='testing',detail='',validation_json='[]' WHERE source_id=?", (source_id,))
        db.execute("""UPDATE gallery_candidates SET state=?,detail=''
            WHERE batch_id=? AND source_id=? AND state!='duplicate'""",
                   ("collecting" if collecting else "testing", batch_id, source_id))
        db.execute("""UPDATE batch_sources SET status='queued',stage='queued',error='',progress=0,attempts=attempts+1,updated_at=?
            WHERE batch_id=? AND source_id=?""", (storage.now(), batch_id, source_id))
        workers.submit(db, "gallery_source", scope=f"gallery:{batch_id}:{source_id}", batch_id=batch_id,
                       source_id=source_id, payload={"gallery_kind": job["kind"]})
    db.execute("UPDATE gallery_jobs SET detail='' WHERE batch_id=? AND state='failed'", (batch_id,))
    db.execute("UPDATE batches SET status='running' WHERE id=? AND status!='cancelled'", (batch_id,))
    return True

_USER_CANCELLED_CANDIDATE = "用户取消来源任务"
_GALLERY_CANCELLED = {"验证已取消，可重新验证", "已取消验证", "来源任务中断"}


def _resumable_cursor(cursor: str) -> bool:
    return (cursor or "").strip() not in {"", "[]"}


def _requeue_failed_sources(db: storage.Transaction, batch_id: str) -> None:
    """Clear failed tasks in this batch so they are tried again. Succeeded tasks stay finished."""
    db.execute("""UPDATE batch_sources SET status='queued',stage='queued',error='',progress=0,updated_at=?
        WHERE batch_id=? AND status='failed'""", (storage.now(), batch_id))
    rows = db.execute("""SELECT DISTINCT c.source_id, g.adapter_version, g.cursor, g.state AS gallery_state
        FROM gallery_candidates c JOIN gallery_sources g ON g.source_id=c.source_id
        WHERE c.batch_id=? AND c.state='failed'""", (batch_id,)).fetchall()
    for row in rows:
        collecting = bool(row["adapter_version"]) and (
            _resumable_cursor(row["cursor"]) or row["gallery_state"] in {"ready", "validated"})
        db.execute("""UPDATE gallery_candidates SET state=?,detail=''
            WHERE batch_id=? AND source_id=? AND state='failed'""",
                   ("collecting" if collecting else "testing", batch_id, row["source_id"]))
        if row["gallery_state"] != "failed":
            continue
        if collecting:
            db.execute("UPDATE gallery_sources SET state='ready',detail='' WHERE source_id=?", (row["source_id"],))
        else:
            db.execute("UPDATE gallery_sources SET state='testing',detail='',validation_json='[]' WHERE source_id=?",
                       (row["source_id"],))


def resume_cancelled_batch(db: storage.Transaction, batch_id: str, *, retry_failed: bool = False) -> Literal["gallery", "manual"]:
    """Requeue work interrupted by cancellation. Failed sources are included only when requested."""
    job = db.execute("SELECT * FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
    cancelled_sources = [row[0] for row in db.execute(
        "SELECT source_id FROM batch_sources WHERE batch_id=? AND status='cancelled'", (batch_id,))]
    failed_sources = [row[0] for row in db.execute(
        "SELECT source_id FROM batch_sources WHERE batch_id=? AND status='failed'", (batch_id,))] if retry_failed else []
    if job is None and not cancelled_sources and not failed_sources:
        raise BusinessError(409, "已导入的批次没有可恢复的采集任务")
    if (job is None or job["state"] != "cancelled") and not cancelled_sources and not failed_sources:
        raise BusinessError(409, "没有被取消打断的采集可以恢复")
    candidates = db.execute("""SELECT DISTINCT c.source_id, g.adapter_version, g.cursor, g.state AS gallery_state, g.detail
        FROM gallery_candidates c JOIN gallery_sources g ON g.source_id=c.source_id
        WHERE c.batch_id=? AND c.state='cancelled' AND c.detail=?""", (batch_id, _USER_CANCELLED_CANDIDATE)).fetchall()
    involved = list(dict.fromkeys([*cancelled_sources, *failed_sources, *([job["source_id"]] if job and job["source_id"] else []),
                                   *(row["source_id"] for row in candidates)]))
    for source_id in involved:
        if db.execute("""SELECT 1 FROM batch_sources WHERE source_id=? AND batch_id!=? AND status IN ('queued','running')""",
                      (source_id, batch_id)).fetchone():
            raise BusinessError(409, "该图库已有采集任务")
    db.execute("""UPDATE batch_sources SET status='queued',stage='queued',error='',progress=0,updated_at=?
        WHERE batch_id=? AND status='cancelled'""", (storage.now(), batch_id))
    for row in candidates:
        collecting = bool(row["adapter_version"]) and _resumable_cursor(row["cursor"])
        db.execute("""UPDATE gallery_candidates SET state=?,detail=''
            WHERE batch_id=? AND source_id=? AND state='cancelled' AND detail=?""",
                   ("collecting" if collecting else "testing", batch_id, row["source_id"], _USER_CANCELLED_CANDIDATE))
        if row["gallery_state"] == "failed" and row["detail"] in _GALLERY_CANCELLED:
            db.execute("UPDATE gallery_sources SET state=?,detail='' WHERE source_id=?",
                       ("ready" if collecting else "testing", row["source_id"]))
    if job and job["source_id"]:
        gallery = db.execute("SELECT adapter_version,cursor,state,detail FROM gallery_sources WHERE source_id=?",
                             (job["source_id"],)).fetchone()
        if gallery and gallery["state"] == "failed" and gallery["detail"] in _GALLERY_CANCELLED:
            collecting = bool(gallery["adapter_version"]) and _resumable_cursor(gallery["cursor"])
            db.execute("UPDATE gallery_sources SET state=?,detail='' WHERE source_id=?",
                       ("ready" if collecting else "testing", job["source_id"]))
    if job and job["state"] == "cancelled":
        db.execute("UPDATE gallery_jobs SET state='queued',retry_only=0 WHERE batch_id=?", (batch_id,))
    if retry_failed:
        _requeue_failed_sources(db, batch_id)
    db.execute("UPDATE batches SET status='queued' WHERE id=?", (batch_id,))
    return "gallery" if job is not None else "manual"


def cancel_job(batch_id: str) -> None:
    with storage.connect() as db:
        job = db.execute("SELECT * FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
        if job and job["state"] == "queued":
            db.execute("UPDATE gallery_jobs SET state='cancelled' WHERE batch_id=?", (batch_id,))
            if job["kind"] == "revalidate":
                db.execute("UPDATE gallery_sources SET state='failed',detail='已取消验证' WHERE source_id=? AND state='testing'", (job["source_id"],))


def enqueue_due(when: datetime) -> str | None:
    with storage.connect() as db:
        db.lock("gallery-schedule")
        enabled = db.execute("SELECT value FROM app_settings WHERE key='discovery.weekly_enabled'").fetchone()
        if not enabled or enabled[0] != "1":
            return None
        source = db.execute("""SELECT g.source_id FROM gallery_sources g JOIN sources s ON s.id=g.source_id
            LEFT JOIN gallery_adapters a ON a.source_id=g.source_id AND a.version=g.adapter_version
            WHERE g.state='ready' AND g.paused=0 AND COALESCE(a.enabled, 1)=1 AND g.next_at!='' AND g.next_at<=? AND s.deleted_at='' AND s.access_policy!='manual'
            AND NOT EXISTS (SELECT 1 FROM batch_sources bs WHERE bs.source_id=g.source_id AND bs.status IN ('queued','running'))
            ORDER BY g.next_at,g.source_id LIMIT 1""", (gallery._stamp(when),)).fetchone()
        if source:
            return _enqueue_source(db, source[0], revalidate=False)
    return None


def queue_existing(db, batch_id):
    job = db.execute("SELECT kind,source_id FROM gallery_jobs WHERE batch_id=? AND state='queued'", (batch_id,)).fetchone()
    if job:
        return workers.gallery(db, batch_id, source_id=job["source_id"], kind=f"gallery_{job['kind']}")


def _take_job(batch_id=None) -> storage.Row | None:
    with storage.connect() as db:
        filter_batch = "AND j.batch_id=?" if batch_id else ""
        job = db.execute(f"""SELECT j.* FROM gallery_jobs j JOIN batches b ON b.id=j.batch_id
            WHERE j.state='queued' AND b.status!='cancelled' {filter_batch}
            ORDER BY b.created_at,b.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED""", (batch_id,) if batch_id else ()).fetchone()
        if job:
            db.execute("UPDATE gallery_jobs SET state='running' WHERE batch_id=?", (job["batch_id"],))
            db.execute("UPDATE batches SET status='running' WHERE id=?", (job["batch_id"],))
    return job


def _parallel_source_ids(db: storage.Transaction, batch_id: str) -> set[str]:
    """Sources that have their own queued or running retry, separate from the parent gallery job."""
    return {row[0] for row in db.execute("""SELECT source_id FROM jobs
        WHERE batch_id=? AND kind='gallery_source' AND status IN ('queued','running') AND source_id IS NOT NULL""",
        (batch_id,))}


def refresh_batch_status(db: storage.Transaction, batch_id: str) -> None:
    """Set the batch status from its sources once no parent job or source retry is still active."""
    state = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
    if not state or state[0] == "cancelled":
        return
    pending = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND status IN ('queued','running')", (batch_id,)).fetchone()
    parent = db.execute("SELECT kind,state FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
    if pending or (parent and parent["state"] in {"queued", "running"}):
        db.execute("UPDATE batches SET status='running' WHERE id=? AND status!='cancelled'", (batch_id,))
        return
    failed = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND status='failed'", (batch_id,)).fetchone()
    partial = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND status='partial'", (batch_id,)).fetchone()
    collected = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND collected_count>0", (batch_id,)).fetchone()
    nothing_new = parent is not None and parent["kind"] in {"incremental", "revalidate"} and not collected
    statuses = {row[0] for row in db.execute("SELECT DISTINCT status FROM batch_sources WHERE batch_id=?", (batch_id,))}
    status = ("completed_with_errors" if failed else "partial" if partial
              else "no_images" if nothing_new or statuses == {"no_images"} else "completed")
    db.execute("UPDATE batches SET status=? WHERE id=? AND status!='cancelled'", (status, batch_id))


def _finish_job(batch_id: str, error: str, *, cancelled: bool = False) -> None:
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}")
        parallel = _parallel_source_ids(db, batch_id)
        active = [row for row in db.execute(
            "SELECT source_id FROM batch_sources WHERE batch_id=? AND status IN ('queued','running')", (batch_id,)
        ).fetchall() if row[0] not in parallel]
        state = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()[0]
        cancelled = cancelled or state == "cancelled"
        failed = error or active or db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND status='failed'", (batch_id,)).fetchone()
        partial = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND status='partial'", (batch_id,)).fetchone()
        collected = db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND collected_count>0", (batch_id,)).fetchone()
        job = db.execute("SELECT kind FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
        nothing_new = job is not None and job["kind"] in {"incremental", "revalidate"} and not collected
        status = ("cancelled" if cancelled else "completed_with_errors" if failed else "partial" if partial
                  else "no_images" if nothing_new else "completed")
        task_status = "cancelled" if cancelled else "failed"
        for row in active:
            db.execute("UPDATE gallery_sources SET state='failed',detail=? WHERE source_id=? AND state='testing'",
                       (error or "来源任务中断", row[0]))
            db.execute("UPDATE batch_sources SET status=?,stage=?,error=?,updated_at=? WHERE batch_id=? AND source_id=?",
                       (task_status, task_status, error, storage.now(), batch_id, row[0]))
        db.execute("UPDATE gallery_jobs SET state=?,detail=COALESCE(NULLIF(?,''),detail) WHERE batch_id=?",
                   ("failed" if failed and not cancelled else status, error, batch_id))
        if parallel and not cancelled:
            db.execute("UPDATE batches SET status='running' WHERE id=? AND status!='cancelled'", (batch_id,))
        else:
            db.execute("UPDATE batches SET status=? WHERE id=?", (status, batch_id))


def work_once(stop: Event, *, when: datetime | None = None, batch_id=None) -> bool:
    if stop.is_set():
        return False
    job = _take_job(batch_id)
    if not job and batch_id is None and enqueue_due(when or datetime.now(timezone.utc)):
        job = _take_job()
    if not job:
        return False
    batch_id = job["batch_id"]
    try:
        if job["kind"] == "discovery":
            search._run_discovery(job, stop)
        else:
            gallery._run_source(batch_id, job["source_id"], job["kind"], stop)
        _finish_job(batch_id, "")
    except gallery.Interrupted:
        if not stop.is_set():
            _finish_job(batch_id, "", cancelled=True)
    except Exception as exc:
        detail = gallery._error(exc)
        config_store._event(batch_id, None, "search" if job["kind"] == "discovery" else "failed", "failed", detail)
        _finish_job(batch_id, detail)
    return True


def _job_terminal(state):
    if not state or state[0] == "cancelled":
        return "cancelled", "", None
    if state[0] == "failed":
        return "failed", state[1], None
    return "completed", "", None


def _handle_gallery(job):
    work_once(Event(), batch_id=job["batch_id"])
    with storage.connect() as connection:
        state = connection.execute("SELECT state,detail FROM gallery_jobs WHERE batch_id=?", (job["batch_id"],)).fetchone()
    return _job_terminal(state)


def _handle_gallery_source(job):
    kind = (job.get("payload") or {}).get("gallery_kind") or "discovery"
    try:
        gallery._run_source(job["batch_id"], job["source_id"], kind, Event())
    except gallery.Interrupted:
        pass
    with storage.connect() as db:
        db.lock(f"batch:{job['batch_id']}")
        refresh_batch_status(db, job["batch_id"])
        state = db.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?",
                           (job["batch_id"], job["source_id"])).fetchone()
    return _job_terminal(state)


def register_jobs():
    from ..jobs.service import register

    register("gallery", _handle_gallery)
    register("gallery_source", _handle_gallery_source)


def run_worker(stop: Event) -> None:
    while not stop.is_set():
        try:
            if work_once(stop):
                continue
        except Exception:
            logger.exception("Gallery scheduler could not claim or finish a job")
        stop.wait(POLL_SECONDS)
