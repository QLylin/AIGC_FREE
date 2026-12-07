"""Kling 图生视频：提交任务 → 轮询状态 → 下载成片。"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import jwt

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import GenerationResult, VideoProvider
from app.providers.http import download_bytes, request_json

logger = logging.getLogger(__name__)

TOKEN_TTL_SECONDS = 1800
TASK_PATH = "/v1/videos/image2video"


class KlingVideoProvider(VideoProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.KLING_ACCESS_KEY or not self.settings.KLING_SECRET_KEY:
            raise ProviderError("KLING_ACCESS_KEY / KLING_SECRET_KEY 未配置，无法使用 Kling 生视频")
        self._client = client
        self.storage_dir = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.media_prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.settings.KLING_BASE_URL,
                # 必须用 Kling 自己的超时；此前误用了 OPENAI_TIMEOUT，
                # 默认 60s 会让分钟级的视频提交过早被判超时。
                timeout=self.settings.KLING_TIMEOUT,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        now = int(time.time())
        token = jwt.encode(
            {"iss": self.settings.KLING_ACCESS_KEY, "exp": now + TOKEN_TTL_SECONDS, "nbf": now - 5},
            self.settings.KLING_SECRET_KEY,
            algorithm="HS256",
        )
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async def image_to_video(
        self,
        image_url: str,
        motion_prompt: str,
        *,
        seconds: float,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        payload = {
            "model_name": self.settings.KLING_VIDEO_MODEL,
            "image": image_url,
            "prompt": motion_prompt,
            "duration": str(max(1, round(seconds))),
            "aspect_ratio": aspect_ratio,
        }

        async def submit() -> str:
            data = await request_json(
                self.client,
                "POST",
                TASK_PATH,
                vendor="Kling",
                json=payload,
                headers=self._headers(),
            )
            task_id = _extract_task_id(data)
            if not task_id:
                raise ProviderError("Kling 响应缺少 task_id")
            return task_id

        try:
            task_id = await self.with_retry(
                submit,
                retries=self.settings.PROVIDER_RETRIES,
                backoff=self.settings.PROVIDER_BACKOFF,
                timeout=self.settings.KLING_TIMEOUT,
                max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
            )
        except ProviderTransientError as exc:
            raise ProviderError(f"提交图生视频任务失败: {exc.message}") from exc

        remote_url = await self._poll(task_id)
        return await self._store(remote_url, seconds=seconds, aspect_ratio=aspect_ratio)

    async def _poll(self, task_id: str) -> str:
        deadline = time.monotonic() + self.settings.KLING_TIMEOUT
        while time.monotonic() < deadline:
            try:
                data = await request_json(
                    self.client,
                    "GET",
                    f"{TASK_PATH}/{task_id}",
                    vendor="Kling",
                    headers=self._headers(),
                )
            except ProviderTransientError as exc:
                logger.warning("Kling 轮询异常，继续重试: %s", exc.message)
                await asyncio.sleep(self.settings.KLING_POLL_INTERVAL)
                continue

            task = data.get("data") if isinstance(data.get("data"), dict) else {}
            status = str(task.get("task_status", "")).lower()
            if status == "succeed":
                url = _extract_video_url(data)
                if not url:
                    raise ProviderError("Kling 任务成功但未返回视频地址")
                return url
            if status == "failed":
                raise ProviderError(f"Kling 任务失败: {task.get('task_status_msg', '未知原因')}")
            await asyncio.sleep(self.settings.KLING_POLL_INTERVAL)

        raise ProviderTransientError(f"Kling 任务超时: {task_id}")

    async def _store(self, remote_url: str, *, seconds: float, aspect_ratio: str) -> GenerationResult:
        content = await download_bytes(self.client, remote_url, vendor="Kling")
        name = f"clip-{uuid4().hex}.mp4"
        (self.storage_dir / name).write_bytes(content)
        return GenerationResult(
            url=f"{self.media_prefix}/{name}",
            meta={
                "source_url": remote_url,
                "seconds": seconds,
                "aspect_ratio": aspect_ratio,
                "model": self.settings.KLING_VIDEO_MODEL,
                "bytes": len(content),
            },
        )


def _extract_task_id(data: dict[str, Any]) -> str | None:
    task = data.get("data") if isinstance(data.get("data"), dict) else {}
    task_id = task.get("task_id") or data.get("task_id")
    return str(task_id) if task_id else None


def _extract_video_url(data: dict[str, Any]) -> str | None:
    task = data.get("data") if isinstance(data.get("data"), dict) else {}
    result = task.get("task_result") if isinstance(task.get("task_result"), dict) else {}
    videos = result.get("videos")
    if isinstance(videos, list) and videos:
        first = videos[0]
        if isinstance(first, dict):
            url = first.get("url") or first.get("video_url")
            if url:
                return str(url)
    url = result.get("video_url") or task.get("video_url")
    return str(url) if url else None
