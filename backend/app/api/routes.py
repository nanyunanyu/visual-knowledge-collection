from fastapi import File, UploadFile
from starlette.responses import FileResponse, StreamingResponse

from .. import config as settings
from .. import prompts
from ..batches import projects, service as batches
from ..collection import runs, search
from ..infrastructure import provider
from ..repositories import gallery as gallery_repo
from . import overview
from ..records import service as records
from ..vision import service as vision
from ..sources import sources


async def import_records(file: UploadFile = File(...)):
    return await records.import_archive(file)


async def import_sources(file: UploadFile = File(...)):
    return await sources.import_sources(file)



def get_image(record_id: str):
    path, filename = records.get_image(record_id)
    return FileResponse(path, filename=filename)


def export_batch(batch_id: str):
    return StreamingResponse(records.export_batch(batch_id), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="dataset-{batch_id[:8]}.zip"'})


ROUTES = [
    ("/health", "GET", overview.health, {}),
    ("/config", "GET", overview.config, {}),
    ("/dashboard", "GET", overview.dashboard, {}),
    ('/config/collector', 'GET', settings.get_collector_config, {}),
    ('/config/collector', 'POST', settings.save_collector_config, {}),
    ('/config/prompts', 'GET', prompts.get_prompts, {}),
    ('/config/prompts', 'POST', prompts.save_prompts, {}),
    ('/config/prompts/reset', 'POST', prompts.reset_prompts, {}),
    ('/config/agent', 'POST', settings.save_agent_config, {}),
    ('/config/vision', 'POST', settings.save_vision_config, {}),
    ('/config/audit', 'POST', settings.save_audit_config, {}),
    ('/config/{kind}/models', 'POST', provider.list_models, {}),
    ('/config/{kind}/test', 'POST', provider.test_model_config, {}),
    ('/sources', 'GET', sources.list_sources, {}),
    ('/sources/{source_id}/duplicates', 'GET', sources.source_duplicates, {}),
    ('/sources/{source_id}', 'PATCH', sources.patch_source, {}),
    ('/sources/{source_id}/credentials', 'POST', sources.save_source_credentials, {}),
    ('/sources/import', 'POST', import_sources, {}),
    ('/import', 'POST', import_records, {}),
    ('/records', 'GET', records.list_records, {}),
    ('/records/{record_id}/adjacent', 'GET', records.adjacent_record, {}),
    ('/records/{record_id}', 'GET', records.record_detail, {}),
    ('/images/{record_id}', 'GET', get_image, {}),
    ('/records/{record_id}', 'PATCH', records.edit_record, {}),
    ('/records/{record_id}/review', 'POST', records.review_record, {}),
    ('/export/{batch_id}', 'GET', export_batch, {}),
    ('/records/{record_id}/generate', 'POST', vision.generate_record, {}),
    ('/records/{record_id}/audit', 'POST', vision.audit_record, {}),
    ('/records/vision/job', 'GET', vision.review_vision_status, {}),
    ('/records/vision/jobs', 'POST', vision.start_review_vision, {'status_code': 202}),
    ('/records/vision/job/cancel', 'POST', vision.cancel_review_vision, {}),
    ('/batches/{batch_id}/vision/retry', 'POST', vision.retry_batch_vision, {'status_code': 202}),
    ('/batches/{batch_id}/vision/recheck', 'POST', vision.recheck_batch_vision, {'status_code': 202}),
    ('/batches/{batch_id}/vision/cancel', 'POST', vision.cancel_batch_vision, {}),
    ('/batches', 'GET', batches.list_batches, {}),
    ('/projects', 'GET', projects.list_projects, {}),
    ('/projects', 'POST', projects.create_project, {'status_code': 201}),
    ('/projects/{project_id}', 'PATCH', projects.rename_project, {}),
    ('/projects/{project_id}', 'DELETE', projects.delete_project, {}),
    ('/batches/{batch_id}/project', 'PATCH', projects.assign_batch, {}),
    ('/batches/from-sources', 'POST', batches.create_source_batch, {}),
    ('/batches/{batch_id}/cancel', 'POST', batches.cancel_batch, {}),
    ('/batches/{batch_id}/resume', 'POST', batches.resume_batch, {}),
    ('/batches/{batch_id}/archive', 'POST', batches.archive_batch, {}),
    ('/batches/{batch_id}/unarchive', 'POST', batches.unarchive_batch, {}),
    ('/batches/{batch_id}', 'DELETE', batches.delete_batch, {}),
    ('/batches/{batch_id}/sources', 'GET', batches.batch_source_status, {}),
    ('/batches/{batch_id}/sources/retry', 'POST', batches.retry_sources, {}),
    ('/batches/{batch_id}/sources/{source_id}/retry', 'POST', batches.retry_source, {}),
    ('/batches/{batch_id}/events', 'GET', batches.batch_events, {}),
    ('/config/discovery/search-check', 'POST', search.test_search, {}),
    ('/config/discovery', 'GET', search.get_config, {}),
    ('/config/discovery', 'POST', search.save_config, {}),
    ('/batches/discovery', 'POST', search.create_discovery, {'status_code': 202}),
    ('/sources/resume-ready', 'POST', runs.resume_ready_sources, {'status_code': 202}),
    ('/sources/{source_id}/run', 'POST', runs.run_source, {'status_code': 202}),
    ('/sources/{source_id}/schedule', 'PATCH', runs.pause_source, {}),
    ('/sources/{source_id}/adapter', 'GET', gallery_repo.get_source_adapter, {}),
    ('/sources/{source_id}/adapter', 'PATCH', gallery_repo.toggle_source_adapter, {}),
]
