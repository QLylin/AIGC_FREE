"""通用文生视频 Provider：提交任务 → 轮询状态 → 签名 URL 落盘。

这是"只差密钥"的那一块：HTTP 协议、幂等、轮询、下载、超时都已就位。
接入具体厂商时，通常只需调整 payload / 状态字段 / URL 字段的解析，
或直接用 T2V_API_BASE_URL 指向兼容该协议的网关。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import GenerationResult, VideoProvider
from app.providers.http import idempotency_key, request_json, store_signed_url, submit_once

logger = logging.getLogger(__name__)

SUCCEEDED = frozenset({"succeed", "succeeded", "success", "completed", "done"})
FAILED = frozenset({"failed", "error", "cancelled", "canceled"})


class TextToVideoProvider(VideoProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.T2V_API_BASE_URL or not self.settings.T2V_API_KEY:
            raise ProviderError("文生视频未配置：请设置 T2V_API_BASE_URL 与 T2V_API_KEY")
        self.storage_dir = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self._client = client

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.settings.T2V_API_BASE_URL,
                headers={
                    "Authorization": f"Bearer {self.settings.T2V_API_KEY}",
                    "Content-Type": "application/json",
                },
                timeout=self.settings.T2V_TIMEOUT,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def image_to_video(
        self,
        image_url: str,
        motion_prompt: str,
        *,
        seconds: float,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        """本 Provider 只做文生视频，图生视频请使用 VIDEO_PROVIDER=kling。"""
        raise ProviderError("TextToVideoProvider 不支持图生视频，请使用 VIDEO_PROVIDER=kling")

    async def text_to_video(
        self,
        prompt: str,
        *,
        seconds: float | None = None,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        duration = float(seconds or self.settings.DEFAULT_VIDEO_SECONDS)
        payload = {
            "model": self.settings.T2V_MODEL,
            "prompt": prompt,
            "duration": max(1, round(duration)),
            "aspect_ratio": aspect_ratio,
        }
        key = idempotency_key("t2v", self.settings.T2V_MODEL, prompt, duration, aspect_ratio)

        async def submit() -> dict[str, Any]:
            return await submit_once(
                self.client,
                "POST",
                self.settings.T2V_SUBMIT_PATH,
                key=key,
                vendor="T2V",
                json=payload,
            )

        data = await self.with_retry(
            submit,
            retries=self.settings.PROVIDER_RETRIES,
            backoff=self.settings.PROVIDER_BACKOFF,
            timeout=self.settings.T2V_TIMEOUT,
            max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
        )
        task_id = _extract_task_id(data)
        if not task_id:
            raise ProviderError("文生视频响应缺少 task_id")

        remote_url = await self._poll(task_id)
        media_url = await store_signed_url(
            self.client,
            remote_url,
            self.storage_dir,
            media_prefix=self.settings.MEDIA_URL_PREFIX,
            vendor="T2V",
        )
        return GenerationResult(
            url=media_url,
            meta={
                "prompt": prompt,
                "task_id": task_id,
                "seconds": duration,
                "aspect_ratio": aspect_ratio,
                "model": self.settings.T2V_MODEL,
            },
        )

    async def _poll(self, task_id: str) -> str:
        path = self.settings.T2V_TASK_PATH.format(task_id=task_id)
        deadline = time.monotonic() + self.settings.T2V_TIMEOUT
        while time.monotonic() < deadline:
            try:
                data = await request_json(self.client, "GET", path, vendor="T2V")
            except ProviderTransientError as exc:
                logger.warning("文生视频轮询异常，继续重试: %s", exc.message)
                await self._sleep()
                continue

            status = str(_extract_status(data)).lower()
            if status in SUCCEEDED:
                url = _extract_video_url(data)
                if not url:
                    raise ProviderError("文生视频任务成功但未返回视频地址")
                return url
            if status in FAILED:
                raise ProviderError(f"文生视频任务失败: {status}")
            await self._sleep()

        raise ProviderTransientError(f"文生视频任务超时: {task_id}")

    async def _sleep(self) -> None:
        import asyncio

        await asyncio.sleep(self.settings.T2V_POLL_INTERVAL)


def _extract_task_id(data: dict[str, Any]) -> str | None:
    task = data.get("data") if isinstance(data.get("data"), dict) else data
    for field in ("task_id", "id", "taskId"):
        value = task.get(field) or data.get(field)
        if value:
            return str(value)
    return None


def _extract_status(data: dict[str, Any]) -> str:
    task = data.get("data") if isinstance(data.get("data"), dict) else data
    for field in ("task_status", "status", "state"):
        value = task.get(field) or data.get(field)
        if value:
            return str(value)
    return ""


def _extract_video_url(data: dict[str, Any]) -> str | None:
    def walk(obj: Any, depth: int = 0) -> str | None:
        if depth > 4:
            return None
        if isinstance(obj, dict):
            for field in ("url", "video_url", "download_url", "file_url"):
                value = obj.get(field)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    return value
            for value in obj.values():
                found = walk(value, depth + 1)
                if found:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = walk(value, depth + 1)
                if found:
                    return found
        return None

    return walk(data)


__all__ = ["TextToVideoProvider"]
