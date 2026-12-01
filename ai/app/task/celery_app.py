from celery import Celery

from app.config.settings import settings

celery_app = Celery(
    "ax_wms_ai",
    broker=settings.celery_broker_url or settings.redis_url,
    backend=settings.celery_result_backend or settings.redis_url,
    include=[
        "app.task.worklog_tasks",
        "app.task.tagging_tasks",
        "app.task.embedding_tasks",
        "app.task.file_tasks",
        "app.task.light_worklog_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Seoul",
    task_acks_late=True,
    # 긴 색인 작업을 한 프로세스가 미리 쌓아 두지 않고 쉬는 프로세스가 바로 가져가게 한다.
    worker_prefetch_multiplier=1,
    task_reject_on_worker_lost=True,
    task_time_limit=settings.celery_task_time_limit_seconds,
    task_always_eager=settings.celery_task_always_eager,
    task_default_queue="ai_general",
    task_routes={
        "worklog.light_index": {"queue": "worklog_index"},
        "worklog.light_index_result": {"queue": "worklog_index"},
    },
)
