from typing import Annotated, Literal

from fastapi import APIRouter, File, Query, UploadFile
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .. import workers
from ..batches import service as batches
from ..collection import runs, search
from ..records import service as records
from ..vision import service as vision
from ..sources import source_bulk, source_imports
from ..errors import BusinessError
from ..jobs import repository
from .. import db

router = APIRouter(prefix="/api/v1")


class ManualBatch(batches.SourceBatchInput):
    kind: Literal["manual"]


class DiscoveryBatch(search.DiscoveryInput):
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
    action = batches.create_source_batch if payload.kind == "manual" else search.create_discovery
    return _queued(action, payload)


@router.post("/batches/{batch_id}/resume", status_code=202)
def resume_batch(batch_id: str, payload: batches.ResumeInput | None = None):
    return _queued(batches.resume_batch, batch_id, payload)


@router.post("/batches/{batch_id}/sources/retry", status_code=202)
def retry_sources(batch_id: str, payload: batches.SourceRetryInput):
    return _queued(batches.retry_sources, batch_id, payload)


@router.post("/batches/{batch_id}/sources/{source_id}/retry", status_code=202)
def retry_source(batch_id: str, source_id: str):
    return _queued(batches.retry_source, batch_id, source_id)


@router.post("/sources/{source_id}/run", status_code=202)
def run_source(source_id: str, payload: runs.SourceRunInput):
    return _queued(runs.run_source, source_id, payload)


@router.post("/sources/resume-ready", status_code=202)
def resume_ready_sources():
    return _queued(runs.resume_ready_sources)


@router.post("/sources/imports", status_code=202)
async def upload_source_files(files: Annotated[list[UploadFile], File()]):
    if not 1 <= len(files) <= source_imports.MAX_FILES:
        raise BusinessError(422, f"一次请选择 1–{source_imports.MAX_FILES} 个文件")
    accepted, rejected = [], []
    for file in files:
        try:
            filename, kind = source_imports.file_info(file.filename)
            data = await file.read(source_imports.MAX_BYTES + 1)
            if not data:
                raise BusinessError(400, "文件为空")
            if len(data) > source_imports.MAX_BYTES:
                raise BusinessError(413, "文件超过 20 MiB")
            accepted.append((filename, kind, data))
        except BusinessError as exc:
            rejected.append({"filename": (file.filename or "未命名文件")[-255:], "reason": exc.detail})
        finally:
            await file.close()
    items = await run_in_threadpool(source_imports.queue_files, accepted) if accepted else []
    return {"items": items, "rejected": rejected}


@router.post("/sources/imports/text", status_code=202)
def import_pasted_sources(payload: source_imports.PastedImport):
    return source_imports.queue_pasted_text(payload)


router.add_api_route("/sources/imports", source_imports.list_imports, methods=["GET"])
router.add_api_route("/sources/imports/{import_id}", source_imports.import_detail, methods=["GET"])
router.add_api_route("/sources/imports/{import_id}/retry", source_imports.retry_import, methods=["POST"], status_code=202)
router.add_api_route("/sources/imports/{import_id}/rows/{ordinal}", source_imports.correct_row, methods=["PATCH"])
router.add_api_route("/sources/bulk/preview", source_bulk.preview, methods=["POST"])
router.add_api_route("/sources/bulk/{preview_id}/execute", source_bulk.execute, methods=["POST"])


@router.post("/records/{record_id}/generate", status_code=202)
def generate(record_id: str):
    return {"job_id": vision.submit_single_vision(record_id), "status": "queued"}


@router.post("/records/{record_id}/audit", status_code=202)
def audit(record_id: str):
    return {"job_id": vision.submit_single_audit(record_id), "status": "queued"}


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
    if kind in {"vision_single", "vision_auto", "vision_audit_single"}:
        with db.connect() as connection:
            if not repository.cancel(connection, job_id):
                raise BusinessError(409, "单张图片的模型请求已开始")
    elif kind == "vision_review":
        vision.cancel_review_vision()
    elif kind in {"vision_retry", "vision_recheck"}:
        vision.cancel_batch_vision(job["batch_id"])
    elif kind == "source_import":
        raise BusinessError(409, "来源导入任务不支持取消")
    else:
        batches.cancel_batch(job["batch_id"])
    return {"status": "cancelled"}
