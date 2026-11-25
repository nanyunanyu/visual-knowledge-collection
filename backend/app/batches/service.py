from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from ..errors import BusinessError
from pydantic import BaseModel, Field
from .. import constants, workers
from ..collection import manual, runs
from ..infrastructure import agent
from .. import db as storage
from ..repositories import gallery as gallery_store
from ..jobs import repository as jobs
from .. import config as config_store
from . import projects

class SourceBatchInput(BaseModel):
    name: str = Field(default="", max_length=200)
    source_ids: list[str] = Field(min_length=1)
    target_images: int = Field(default=0, ge=0, le=1_000_000)
    project_id: str = Field(default=projects.UNGROUPED_PROJECT_ID, min_length=1, max_length=80)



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
            runs.check_manual_source(db, source_id)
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
            manual._source_task(batch_id, row["source_id"])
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
        jobs.set_batch_cancelled(db, batch_id, ('manual_dispatch', 'manual_source', 'gallery_discovery', 'gallery_incremental', 'gallery_revalidate', 'gallery_source', 'vision_auto'))
    runs.cancel_job(batch_id)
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
        kind = runs.resume_cancelled_batch(db, batch_id, retry_failed=retry_failed)
        if kind == "manual":
            workers.submit(db, "manual_dispatch", scope=f"collect:{batch_id}", batch_id=batch_id)
        else:
            runs.queue_existing(db, batch_id)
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
        retryable_count = db.execute("SELECT COUNT(*) FROM batch_sources WHERE batch_id=? AND status IN ('failed','partial')", (batch_id,)).fetchone()[0]
    sources = []
    for row in rows:
        item = storage.row_dict(row)
        count = item.get("collected_count") or 0
        item["low_yield"] = item.get("status") == "succeeded" and 0 < count <= constants.LOW_YIELD_MAX
        sources.append(item)
    return {"status": batch["status"], "target_images": batch["target_images"], "collected_images": collected_images,
            "retryable_count": retryable_count,
            "discovery": discovery_detail, "sources": sources,
            "source_total": source_total, "events": [storage.row_dict(row) for row in events],
            "vision": {"counts": counts, "failures": [storage.row_dict(row) for row in failures], "job": storage.row_dict(job) if job else None,
                       "review_running": review_running, "legacy_recheck_count": recheck_count,
                       "can_recheck": available and recheck_count > 0,
                       "can_retry": available and any(counts.get(state) for state in constants.VISION_RETRYABLE_STATES)}}

class SourceRetryInput(BaseModel):
    source_ids: list[str] = Field(default_factory=list, max_length=1000)
    all: bool = False


def _queue_manual_sources(db, batch_id: str, source_ids: list[str]) -> None:
    for source_id in source_ids:
        row = db.execute("SELECT status FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone()
        if not row:
            raise BusinessError(404, "未找到该批次来源")
        if row["status"] not in {"failed", "partial"}:
            raise BusinessError(409, "只有失败或待继续的来源任务可以重试")
        if not db.execute("SELECT 1 FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone():
            raise BusinessError(409, "该来源已从目录删除，无法重试")
        runs.check_manual_source(db, source_id)
        db.execute("""UPDATE batch_sources SET status='queued',stage='queued',error='',attempts=attempts+1,updated_at=?
            WHERE batch_id=? AND source_id=?""", (storage.now(), batch_id, source_id))
        workers.submit(db, "manual_source", scope=f"collect:{batch_id}:{source_id}", batch_id=batch_id, source_id=source_id)
    db.execute("UPDATE batches SET status='running' WHERE id=? AND status!='cancelled'", (batch_id,))


def retry_sources(batch_id: str, payload: SourceRetryInput):
    """Queue every selected failed or partial source. Each source gets its own collection job."""
    if payload.all == bool(payload.source_ids):
        raise BusinessError(422, "请选择要重试的来源，或重试全部失败与待继续来源")
    requested = list(dict.fromkeys(payload.source_ids))
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", "vision-review")
        if not db.execute("SELECT 1 FROM batches WHERE id=?", (batch_id,)).fetchone():
            raise BusinessError(404, "未找到该批次")
        if db.execute("SELECT 1 FROM batch_vision_jobs WHERE batch_id=? AND status='running'", (batch_id,)).fetchone():
            raise BusinessError(409, "请等待批次 AI 补跑结束后再重试来源")
        if db.execute("SELECT 1 FROM review_vision_queue WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone():
            raise BusinessError(409, "请等待图文审核批量 AI 处理结束后再重试来源")
        if payload.all:
            requested = [row[0] for row in db.execute(
                "SELECT source_id FROM batch_sources WHERE batch_id=? AND status IN ('failed','partial') ORDER BY source_id",
                (batch_id,))]
            if not requested:
                raise BusinessError(409, "没有可重试的来源任务")
        db.lock(*(f"source:{source_id}" for source_id in requested))
        gallery = runs.queue_gallery_sources(db, batch_id, requested)
        if not gallery:
            _queue_manual_sources(db, batch_id, requested)
    if gallery:
        for source_id in requested:
            config_store._event(batch_id, source_id, "retry", "queued", "在本批次重新排队", source_status="queued")
    return {"ok": True, "status": "queued", "queued": len(requested), "source_ids": requested}


def retry_source(batch_id: str, source_id: str):
    retry_sources(batch_id, SourceRetryInput(source_ids=[source_id]))
    return {"ok": True, "status": "queued"}

def _job_terminal(state):
    if not state or state[0] == "cancelled":
        return "cancelled", "", None
    if state[0] == "failed":
        return "failed", state[1], None
    return "completed", "", None


def _handle_manual_dispatch(job):
    _dispatch_batch(job["batch_id"])
    with storage.connect() as connection:
        state = connection.execute("SELECT status,'' FROM batches WHERE id=?", (job["batch_id"],)).fetchone()
    return _job_terminal(state)


def register_jobs():
    from ..jobs.service import register

    register("manual_dispatch", _handle_manual_dispatch)


def batch_events(batch_id: str):
    with storage.connect() as db:
        rows = db.execute("""SELECT e.*,r.file,r.knowledge_point FROM events e JOIN records r ON r.id=e.record_id
          WHERE r.batch_id=? ORDER BY e.id DESC LIMIT 100""", (batch_id,)).fetchall()
    return [storage.row_dict(r) for r in rows]
