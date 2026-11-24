from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import Field

from .. import batches, discovery, records, vision, workers
from ..errors import BusinessError
from ..jobs import repository
from .. import db

router = APIRouter(prefix="/api/v1")


class ManualBatch(batches.SourceBatchInput):
    kind: Literal["manual"]


class DiscoveryBatch(discovery.DiscoveryInput):
    kind: Literal["discovery"]


def _queued(action, *args):
    with workers.capture_jobs() as references:
        response = action(*args)
    if references:
        response["job_id"] = references[0]
        if len(references) > 1:
            response["job_ids"] = references
    return response


@router.post("/batches", status_code=202)
def create_batch(payload: Annotated[ManualBatch | DiscoveryBatch, Field(discriminator="kind")]):
    action = batches.create_source_batch if payload.kind == "manual" else discovery.create_discovery
    return _queued(action, payload)


@router.post("/batches/{batch_id}/resume", status_code=202)
def resume_batch(batch_id: str, payload: batches.ResumeInput | None = None):
    return _queued(batches.resume_batch, batch_id, payload)


@router.post("/batches/{batch_id}/sources/{source_id}/retry", status_code=202)
def retry_source(batch_id: str, source_id: str):
    return _queued(batches.retry_source, batch_id, source_id)


@router.post("/sources/{source_id}/run", status_code=202)
def run_source(source_id: str, payload: discovery.SourceRunInput):
    return _queued(discovery.run_source, source_id, payload)


@router.post("/sources/resume-ready", status_code=202)
def resume_ready_sources():
    return _queued(discovery.resume_ready_sources)


@router.post("/records/{record_id}/generate", status_code=202)
def generate(record_id: str):
    return {"job_id": vision.submit_single_vision(record_id), "status": "queued"}


@router.post("/records/vision/jobs", status_code=202)
def review_vision(payload: records.ReviewVisionInput):
    return _queued(vision.start_review_vision, payload)


@router.post("/batches/{batch_id}/vision/cancel")
def cancel_batch_vision(batch_id: str):
    return vision.cancel_batch_vision(batch_id)


@router.post("/batches/{batch_id}/vision/{kind}", status_code=202)
def batch_vision(batch_id: str, kind: Literal["retry", "recheck"]):
    return _queued(vision._start_batch_vision, batch_id, kind)


@router.get("/jobs")
def list_jobs(batch_id: str | None = None, record_id: str | None = None,
              source_id: str | None = None, kind: str | None = None,
              limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    return repository.list_jobs(batch_id=batch_id, record_id=record_id, source_id=source_id,
                                kind=kind, limit=limit, offset=offset)


@router.get("/jobs/summary")
def job_summary():
    return repository.stats()


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    job = repository.get(job_id)
    if not job:
        raise BusinessError(404, "未找到该任务")
    return job


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    job = get_job(job_id)
    if job["status"] not in repository.ACTIVE:
        raise BusinessError(409, "任务已结束")
    kind = job["kind"]
    if kind in {"vision_single", "vision_auto"}:
        with db.connect() as connection:
            if not repository.cancel(connection, job_id):
                raise BusinessError(409, "单张图片的模型请求已开始")
    elif kind == "vision_review":
        vision.cancel_review_vision()
    elif kind in {"vision_retry", "vision_recheck"}:
        vision.cancel_batch_vision(job["batch_id"])
    else:
        batches.cancel_batch(job["batch_id"])
    return {"status": "cancelled"}
