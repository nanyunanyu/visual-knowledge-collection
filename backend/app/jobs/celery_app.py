import os

from celery import Celery
from celery.signals import worker_ready

from . import service

celery = Celery("visual_knowledge", broker=os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0"))
celery.conf.update(
    task_serializer="json", accept_content=["json"], task_ignore_result=True,
    worker_prefetch_multiplier=1, task_acks_late=True, task_reject_on_worker_lost=True,
    broker_connection_retry_on_startup=True, broker_transport_options={"visibility_timeout": 10_800},
    task_time_limit=7200, task_soft_time_limit=7140,
    beat_schedule={"maintain-jobs": {"task": "workbench.maintain", "schedule": 2.0,
                                    "options": {"queue": "maintenance", "expires": 5}}},
)


@celery.task(name="workbench.execute")
def execute(job_id):
    service.execute(job_id)


@celery.task(name="workbench.maintain", acks_late=False, soft_time_limit=25, time_limit=30)
def maintain():
    service.maintain(lambda job_id, queue: execute.apply_async((job_id,), queue=queue, retry=False))


@worker_ready.connect
def _check_sandbox_on_ready(sender=None, **_kwargs):
    try:
        from ..collection import sandbox

        if sandbox.sandbox_url():
            sandbox.check_health()
    except Exception:
        pass
