from celery import Celery

from app.config import get_settings
from app.infra.logging_redaction import install as install_log_redaction
from app.infra.preflight import run_preflight

settings = get_settings()
install_log_redaction(tuple(settings.api_key_list))
# worker 是独立进程，配置错配（如 memory 仓储 + celery 队列）在这里同样要暴露一次
run_preflight(settings)

celery_app = Celery(
    "aigc_free",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=["app.workers.tasks"],
)

# `celery -A` 惯用 `:app` 后缀，而本模块导出名是 celery_app。
# 显式补一个别名，避免启动命令写错导致 worker 容器直接退出。
app = celery_app

celery_app.conf.update(
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    result_expires=3600,
    # 长任务保护：视频生成是分钟级，必须有超时，否则 worker 会永久挂住一个槽位
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
    task_time_limit=settings.CELERY_TASK_TIME_LIMIT,
    # acks_late 意味着任务崩溃后会重投；pipeline 自身幂等，但重投仍会重复花钱，
    # 因此限制重试次数而不是无限重投。
    task_default_retry_delay=30,
    task_max_retries=0,
    # 任务结果不必要地占用 Redis 内存
    task_ignore_result=True,
)
