"""Application-facing task submission. Broker integration runs in the worker process."""
from contextlib import contextmanager
from contextvars import ContextVar

from .jobs.repository import submit as store_job

_references: ContextVar[list[str] | None] = ContextVar("job_references", default=None)


@contextmanager
def capture_jobs():
    references = []
    token = _references.set(references)
    try:
        yield references
    finally:
        _references.reset(token)


def submit(db, kind, **fields):
    job_id = store_job(db, kind, **fields)
    if (references := _references.get()) is not None:
        references.append(job_id)
    return job_id


def gallery(db, batch_id, *, source_id=None, kind="gallery_discovery"):
    return submit(db, kind, scope=f"gallery:{batch_id}", batch_id=batch_id, source_id=source_id)


def auto_vision(db, *, batch_id, source_id, record_id):
    return submit(db, "vision_auto", scope=f"record:{record_id}", batch_id=batch_id,
                  source_id=source_id, record_id=record_id, total=1)
