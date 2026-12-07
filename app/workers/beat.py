"""定时任务：周期性清理过期产物。

启动方式：celery -A app.workers.beat:celery_app beat --loglevel=info
"""

from __future__ import annotations

from app.workers import tasks as _tasks  # noqa: F401  确保任务注册
from app.workers.celery_app import celery_app

CLEANUP_EVERY_SECONDS = 3600.0

celery_app.conf.beat_schedule = {
    "cleanup-expired-artifacts": {
        "task": "pipeline.cleanup",
        "schedule": CLEANUP_EVERY_SECONDS,
        "kwargs": {"retention_days": None},
    }
}
