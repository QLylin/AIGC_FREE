"""Redis Pub/Sub 版事件总线：与 EventBus 签名一致，事件格式不变。

兜底策略：
- 连接与读写都设 socket 超时，避免一次网络抖动把 SSE 或发布永久挂住；
- 发布失败最多重试 N 次，仍失败则只记告警——进度事件丢了不该让一个已经
  付过费的生成任务整体失败（前端还有状态回读兜底）；
- 订阅端遇到连接错误主动结束迭代，让浏览器 EventSource 自动重连。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as redis

from app.config import Settings, get_settings
from app.core.events import ProgressEvent

logger = logging.getLogger(__name__)


class RedisEventBus:
    def __init__(
        self,
        url: str,
        *,
        channel_prefix: str = "project",
        settings: Settings | None = None,
    ) -> None:
        self._url = url
        self._prefix = channel_prefix
        self._settings = settings
        self._client: redis.Redis | None = None

    @property
    def settings(self) -> Settings:
        if self._settings is None:
            self._settings = get_settings()
        return self._settings

    @property
    def client(self) -> redis.Redis:
        if self._client is None:
            self._client = redis.from_url(
                self._url,
                decode_responses=True,
                socket_timeout=self.settings.REDIS_SOCKET_TIMEOUT,
                socket_connect_timeout=self.settings.REDIS_CONNECT_TIMEOUT,
                health_check_interval=30,
                retry_on_timeout=True,
            )
        return self._client

    def channel(self, project_id: str) -> str:
        return f"{self._prefix}:{project_id}"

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
        payload = json.dumps(event.to_dict(), ensure_ascii=False)
        attempts = max(1, self.settings.REDIS_PUBLISH_RETRIES)

        for attempt in range(attempts):
            try:
                await self.client.publish(self.channel(project_id), payload)
                return
            except redis.RedisError as exc:
                if attempt == attempts - 1:
                    # 进度事件是「尽力而为」：丢一条不应让整个生成任务失败
                    logger.warning(
                        "事件发布失败（已重试 %d 次），项目 %s 的进度可能显示滞后: %s",
                        attempts,
                        project_id,
                        exc,
                    )
                    return
                await asyncio.sleep(0.2 * (2**attempt))

    async def subscribe(self, project_id: str) -> AsyncIterator[dict[str, Any]]:
        pubsub = self.client.pubsub()
        channel = self.channel(project_id)
        await pubsub.subscribe(channel)
        try:
            while True:
                try:
                    message = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=1.0
                    )
                except redis.RedisError as exc:
                    # 连接断了：结束迭代，让 EventSource 重新发起请求
                    logger.warning("事件订阅中断，项目 %s: %s", project_id, exc)
                    return
                if message is None:
                    await asyncio.sleep(0.1)
                    continue
                data = message.get("data")
                if isinstance(data, bytes):
                    data = data.decode("utf-8")
                if not isinstance(data, str):
                    continue
                yield json.loads(data)
        finally:
            try:
                await pubsub.unsubscribe(channel)
                await pubsub.aclose()
            except redis.RedisError:
                # 清理阶段的错误无需上抛，否则会掩盖真正的业务异常
                logger.debug("关闭订阅连接失败，忽略", exc_info=True)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
