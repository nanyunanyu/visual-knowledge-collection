"""Dispatch durable workbench tasks and reconcile their business state."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from threading import Event, Thread
from time import monotonic, sleep

from sqlalchemy import delete, func, select, update

from . import repository
from .models import Job, Outbox
from .. import db

logger = logging.getLogger(__name__)


def _dispatch(job):
    from .. import batches, discovery, source_imports, vision

    job_id, kind, batch_id = job["id"], job["kind"], job["batch_id"]
    if kind == "source_import":
        return source_imports.run_import(job["payload"]["import_id"], job_id)
    if kind.startswith("gallery_"):
        discovery.work_once(Event(), batch_id=batch_id)
    elif kind == "manual_dispatch":
        batches._dispatch_batch(batch_id)
    elif kind == "manual_source":
        batches._source_task(batch_id, job["source_id"])
    elif kind in {"vision_single", "vision_auto"}:
        mode = "single" if kind == "vision_single" else "inline"
        return vision._process_vision(job["record_id"], vision.model_settings(), mode=mode)
    elif kind == "vision_review":
        vision._run_review_vision(job_id, job["payload"]["record_ids"], vision.model_settings())
    elif kind in {"vision_retry", "vision_recheck"}:
        vision._run_batch_vision_retry(batch_id, job["payload"]["record_ids"], vision.model_settings(),
                                       kind.removeprefix("vision_"))
    else:
        raise ValueError(f"Unknown job type: {kind}")
    return None


def _outcome(job):
    if job["kind"] == "source_import":
        return "completed", ""
    with db.connect() as connection:
        kind = job["kind"]
        if kind == "vision_review":
            state = connection.execute("SELECT status,error FROM review_vision_job WHERE id=?", (job["id"],)).fetchone()
        elif kind in {"vision_retry", "vision_recheck"}:
            state = connection.execute("SELECT status,error FROM batch_vision_jobs WHERE batch_id=?", (job["batch_id"],)).fetchone()
        elif kind in {"vision_single", "vision_auto"}:
            return "completed", ""
        elif kind == "manual_source":
            state = connection.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?",
                                       (job["batch_id"], job["source_id"])).fetchone()
        elif kind.startswith("gallery_"):
            state = connection.execute("SELECT state,detail FROM gallery_jobs WHERE batch_id=?", (job["batch_id"],)).fetchone()
        else:
            state = connection.execute("SELECT status,'' FROM batches WHERE id=?", (job["batch_id"],)).fetchone()
        if not state or state[0] == "cancelled":
            return "cancelled", ""
        if state[0] == "failed":
            return "failed", state[1]
        return "completed", ""


def _keep_lease(stop, job):
    while not stop.wait(15):
        try:
            if not repository.renew(job["id"], job["attempt"]):
                return
        except Exception:
            logger.exception("Could not renew job %s", job["id"])


def execute(job_id, *, heartbeat=True):
    job = repository.claim(job_id)
    if not job:
        return
    logger.info("Running job %s (%s)", job_id, job["kind"])
    stop = Event()
    thread = Thread(target=_keep_lease, args=(stop, job), daemon=True) if heartbeat else None
    if thread:
        thread.start()
    token = repository.current_attempt.set((job_id, job["attempt"]))
    try:
        result = _dispatch(job)
        status, error = _outcome(job)
        if job["kind"] in {"vision_single", "vision_auto"}:
            repository.progress(1)
        repository.finish(job, status=status, result=result, error=error)
    except repository.LeaseLost:
        logger.info("Lease ended for job %s", job_id)
    except Exception as exc:
        from ..settings import _redact_secrets

        code = getattr(exc, "status_code", 503)
        message = _redact_secrets(str(exc.detail))[:1000] if hasattr(exc, "detail") else "后台任务中断，可手动重试"
        logger.warning("Job %s failed (%s)", job_id, exc.__class__.__name__)
        _reconcile(job, message, error_code=code)
    finally:
        repository.current_attempt.reset(token)
        stop.set()
        if thread:
            thread.join(timeout=1)


def _repair(connection, job, message, record_ids):
    kind = job["kind"]
    job_id, batch_id = job["id"], job["batch_id"]
    if kind == "source_import":
        return
    if kind.startswith("vision_"):
        if record_ids:
            connection.execute("""UPDATE record_vision SET
                relevance=CASE WHEN active_stage='recognition' THEN 'failed' ELSE relevance END,
                generation=CASE WHEN active_stage='generation' THEN 'failed' ELSE generation END,
                active_stage='',active_job_id=NULL,error=? WHERE active_job_id=?""", (message, job_id))
        if kind == "vision_review":
            changed = connection.execute("UPDATE review_vision_job SET status='failed',error=? WHERE id=? AND status='running'",
                                         (message, job_id))
            if changed.rowcount:
                connection.execute("DELETE FROM review_vision_queue")
        elif kind in {"vision_retry", "vision_recheck"}:
            connection.execute("UPDATE batch_vision_jobs SET status='failed',error=? WHERE batch_id=? AND status='running'",
                               (message, batch_id))
        return

    if kind.startswith("gallery_"):
        connection.execute("UPDATE gallery_jobs SET state='failed',detail=? WHERE batch_id=? AND state IN ('queued','running')",
                           (message, batch_id))
        connection.execute("""UPDATE gallery_sources SET state='failed',detail=? WHERE state IN ('testing','collecting') AND
            source_id IN (SELECT source_id FROM batch_sources WHERE batch_id=? AND status IN ('queued','running'))""",
                           (message, batch_id))
    condition = " AND source_id=?" if job["source_id"] else ""
    parameters = (message, batch_id, job["source_id"]) if condition else (message, batch_id)
    task_status = "cancelled" if connection.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()[0] == "cancelled" else "failed"
    connection.execute(f"""UPDATE batch_sources SET status=?,stage=?,error=?
        WHERE batch_id=? AND status IN ('queued','running'){condition}""", (task_status, task_status, *parameters))
    connection.execute("""UPDATE batches SET status='completed_with_errors' WHERE id=? AND status!='cancelled'
        AND NOT EXISTS (SELECT 1 FROM batch_sources WHERE batch_id=? AND status IN ('queued','running'))""",
                       (batch_id, batch_id))


def _reconcile(job, message, *, expired=False, error_code=None):
    """Fence the attempt and update its workflow in the same PostgreSQL transaction."""
    from ..infrastructure.database import Transaction, engine

    record_ids = job["payload"].get("record_ids") or ([job["record_id"]] if job["record_id"] else [])
    keys = [f"batch:{job['batch_id']}"] if job["batch_id"] else []
    if job["kind"].startswith("vision_"):
        keys.extend(["vision-review", *(f"record:{record_id}" for record_id in record_ids)])
    with engine().begin() as connection:
        transaction = Transaction(connection)
        transaction.lock(*keys)
        criteria = (Job.id == job["id"], Job.attempt == job["attempt"], Job.status == "running")
        clock = func.clock_timestamp()
        lease = Job.lease_until <= clock if expired else Job.lease_until > clock
        current = connection.execute(select(Job.external_call).where(*criteria, lease).with_for_update()).first()
        if current is None:
            return
        resumable = (expired and not current.external_call and
                     job["kind"] in {"gallery_discovery", "gallery_incremental"} and
                     transaction.execute("SELECT status FROM batches WHERE id=?", (job["batch_id"],)).fetchone()[0] != "cancelled")
        if resumable:
            transaction.execute("UPDATE gallery_jobs SET state='queued' WHERE batch_id=? AND state='running'", (job["batch_id"],))
            connection.execute(update(Outbox).where(Outbox.job_id == job["id"]).values(publish_after=clock))
        else:
            _repair(transaction, job, message, record_ids)
            connection.execute(delete(Outbox).where(Outbox.job_id == job["id"]))
        connection.execute(update(Job).where(*criteria).values(status="queued" if resumable else "failed",
                           error="" if resumable else message, error_code=error_code, updated_at=clock, lease_until=None))


def wait_for_job(job_id, timeout=180):
    from ..errors import BusinessError

    deadline = monotonic() + timeout
    while monotonic() < deadline:
        job = repository.get(job_id)
        if job["status"] == "completed":
            return job["result"]
        if job["status"] == "failed":
            raise BusinessError(job["error_code"] or 503, job["error"])
        if job["status"] == "cancelled":
            raise BusinessError(409, "任务已取消")
        sleep(0.2)
    raise BusinessError(503, "任务仍在后台处理，请刷新记录状态")


def _recover_expired():
    from sqlalchemy.orm import Session
    from ..infrastructure.database import engine

    with Session(engine()) as session:
        jobs = session.scalars(select(Job).where(Job.status == "running", Job.lease_until <= func.clock_timestamp())
                               .order_by(Job.lease_until).limit(25))
        expired = [repository.public(job) | {"payload": job.payload, "attempt": job.attempt} for job in jobs]
    for job in expired:
        _reconcile(job, "Worker 中断，任务可手动重试", expired=True)


def maintain(publish):
    from .. import discovery
    from ..infrastructure.database import engine

    _recover_expired()
    for _ in range(25):
        if not discovery.enqueue_due(datetime.now(timezone.utc)):
            break
    # Reserve a delivery window. The relay retries queued jobs if publish fails or Redis loses a message.
    with engine().begin() as connection:
        queued = connection.execute(select(Outbox.job_id, Job.queue).join(Job, Job.id == Outbox.job_id)
                                    .where(Job.status == "queued", Outbox.publish_after <= func.now())
                                    .order_by(Outbox.publish_after, Outbox.job_id).limit(50)
                                    .with_for_update(of=Outbox, skip_locked=True)).all()
        if queued:
            connection.execute(update(Outbox).where(Outbox.job_id.in_([row.job_id for row in queued]))
                               .values(publish_after=func.now() + repository.REPUBLISH_AFTER))
        connection.execute(delete(Outbox).where(Outbox.job_id.in_(select(Job.id).where(Job.status.in_(("cancelled", "failed", "completed"))))))
    for job_id, queue in queued:
        try:
            publish(job_id, queue)
        except Exception:
            logger.warning("Broker delivery failed for job %s, queued for another attempt", job_id)
