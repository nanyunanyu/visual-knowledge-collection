from __future__ import annotations

from contextvars import ContextVar
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import Job, Outbox
from ..infrastructure.database import engine

ACTIVE = ("queued", "running")
LEASE = timedelta(seconds=90)
REPUBLISH_AFTER = timedelta(seconds=60)
current_attempt: ContextVar[tuple[str, int] | None] = ContextVar("current_attempt", default=None)


class JobConflict(Exception):
    pass


class LeaseLost(Exception):
    pass


JOB_FIELDS = ("id", "kind", "status", "batch_id", "source_id", "record_id", "total", "processed",
              "error", "result", "error_code", "created_at", "updated_at")


def public(job):
    return {name: getattr(job, name) for name in JOB_FIELDS}


def submit(db, kind, *, scope, batch_id=None, source_id=None, record_id=None, job_id=None, total=0, payload=None):
    queue = "vision" if kind.startswith("vision_") else "collection"
    statement = insert(Job).values(id=job_id or str(uuid4()), kind=kind, scope=scope, queue=queue,
                                   batch_id=batch_id, source_id=source_id, record_id=record_id,
                                   payload=payload or {}, total=total)
    job = db.connection.execute(statement.on_conflict_do_nothing().returning(Job.id)).scalar()
    if not job:
        raise JobConflict("已有任务正在处理该资源")
    db.connection.execute(insert(Outbox).values(job_id=job))
    return job


def get(job_id):
    with Session(engine()) as session:
        job = session.get(Job, job_id)
        return public(job) if job else None


def list_jobs(*, limit, offset, **filters):
    query = select(Job)
    for key, value in filters.items():
        if value is not None:
            query = query.where(getattr(Job, key) == value)
    with Session(engine()) as session:
        total = session.scalar(select(func.count()).select_from(query.subquery()))
        rows = session.scalars(query.order_by(Job.created_at.desc(), Job.id).limit(limit).offset(offset))
        return {"items": [public(row) for row in rows], "total": total}


def _owned(job_id, attempt):
    return Job.id == job_id, Job.attempt == attempt, Job.status == "running", Job.lease_until > func.clock_timestamp()


def verify_lease(connection):
    claimed = current_attempt.get()
    if claimed and connection.scalar(select(Job.id).where(*_owned(*claimed)).with_for_update(read=True)) is None:
        raise LeaseLost()


def claim(job_id):
    with Session(engine()) as session, session.begin():
        job = session.scalar(update(Job).where(Job.id == job_id, Job.status == "queued")
                             .values(status="running", attempt=Job.attempt + 1, lease_until=func.clock_timestamp() + LEASE,
                                     updated_at=func.now()).returning(Job))
        if job is None:
            return None
        return public(job) | {"attempt": job.attempt, "payload": job.payload}


def renew(job_id, attempt):
    with engine().begin() as connection:
        return connection.execute(update(Job).where(*_owned(job_id, attempt))
                                  .values(lease_until=func.clock_timestamp() + LEASE)).rowcount == 1


def before_external_call():
    claimed = current_attempt.get()
    if claimed:
        with engine().begin() as connection:
            if not connection.execute(update(Job).where(*_owned(*claimed)).values(external_call=True)).rowcount:
                raise LeaseLost()


def progress(processed):
    claimed = current_attempt.get()
    if claimed:
        with engine().begin() as connection:
            connection.execute(update(Job).where(*_owned(*claimed)).values(processed=processed, updated_at=func.now()))


def finish(job, *, status, result=None, error="", error_code=None):
    with Session(engine()) as session, session.begin():
        updated = session.execute(update(Job).where(*_owned(job["id"], job["attempt"]))
                                  .values(status=status, result=result, error=error, error_code=error_code,
                                          lease_until=None, updated_at=func.now()))
        if updated.rowcount:
            outbox = session.get(Outbox, job["id"])
            if outbox:
                session.delete(outbox)


def cancel(db, job_id, *, running=False):
    statuses = ACTIVE if running else ("queued",)
    return db.connection.execute(update(Job).where(Job.id == job_id, Job.status.in_(statuses))
                                 .values(status="cancelled", lease_until=None, updated_at=func.now())).rowcount == 1


def set_batch_cancelled(db, batch_id, kinds):
    db.connection.execute(update(Job).where(Job.batch_id == batch_id, Job.status == "queued", Job.kind.in_(kinds))
                          .values(status="cancelled", lease_until=None, updated_at=func.now()))


def stats():
    with Session(engine()) as session:
        return dict(session.execute(select(Job.status, func.count()).group_by(Job.status)).all())
