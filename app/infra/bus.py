"""进度事件总线。

开发态用进程内队列；多 worker 生产环境替换为 Redis Pub/Sub 即可，
事件格式 ProgressEvent.to_dict() 不变。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from app.core.events import ProgressEvent


class EventBus:
    def __init__(self) -> None:
        self._queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}

    async def publish(
        self,
        *,
        project_id: str,
        status: str,
        stage: str,
        progress: float,
        message: str = "",
    ) -> None:
        event = ProgressEvent(
            project_id=project_id,
            status=status,
            stage=stage,
            progress=progress,
            message=message,
        )
        queue = self._queues.setdefault(project_id, asyncio.Queue())
        await queue.put(event.to_dict())

    async def subscribe(self, project_id: str) -> AsyncIterator[dict[str, Any]]:
        queue = self._queues.setdefault(project_id, asyncio.Queue())
        while True:
            yield await queue.get()
