"""硅基流动（SiliconFlow）视频生成：文生视频 + 图生视频（首帧锚定）。

协议要点（与通用 T2V Provider 的差异）：

- 提交：`POST /video/submit`，返回 `{"requestId": "..."}`
- 轮询：`POST /video/status`，请求体 `{"requestId": "..."}`（**POST 而非 GET**）
- 状态：`InQueue` / `InProgress` / `Succeed` / `Failed`，注意大小写
- 成片：`results.videos[0].url`，**临时地址，必须立即落盘**
- 时长：整数 5–15 秒，超出范围会被拒绝，这里做钳制
- 画幅：`ratio` 取 `1:1 / 3:4 / 4:3 / 9:16 / 16:9 / 21:9`
- 图生视频：`images: [{"url": ..., "role": "first_frame"}]`

可用模型：`MiniMaxAI/MiniMax-H3`（文生视频 + 首尾帧）。Wan 系列在当前账户下被禁用，
换账户或开通后可改 SILICONFLOW_VIDEO_MODEL 切换。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import GenerationResult, VideoProvider
from app.providers.http import (
    download_bytes,
    idempotency_key,
    request_json,
    submit_once,
)

logger = logging.getLogger(__name__)

SUBMIT_PATH = "/video/submit"
STATUS_PATH = "/video/status"

MIN_DURATION = 5
MAX_DURATION = 15
SUPPORTED_RATIOS = frozenset({"1:1", "3:4", "4:3", "9:16", "16:9", "21:9"})

# 轮询状态：严格按厂商文档的大小写比对，避免误判。
PENDING = frozenset({"InQueue", "InProgress"})
SUCCEEDED = frozenset({"Succeed"})
FAILED = frozenset({"Failed"})


class SiliconFlowVideoProvider(VideoProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.SILICONFLOW_API_KEY:
            raise ProviderError("SILICONFLOW_API_KEY 未配置，无法使用硅基流动生视频")
        self._client = client
        self.storage_dir = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.media_prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            headers = {"Authorization": f"Bearer {self.settings.SILICONFLOW_API_KEY}"}
            if not self.settings.SILICONFLOW_ENABLE_WATERMARK:
                headers["X-Enable-Watermark"] = "0"
            self._client = httpx.AsyncClient(
                base_url=self.settings.SILICONFLOW_BASE_URL,
                headers=headers,
                timeout=self.settings.SILICONFLOW_TIMEOUT,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ 公开能力

    async def text_to_video(
        self,
        prompt: str,
        *,
        seconds: float | None = None,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        payload = self._base_payload(prompt, seconds, aspect_ratio)
        return await self._run(payload, prompt=prompt, seconds=seconds, aspect_ratio=aspect_ratio)

    async def image_to_video(
        self,
        image_url: str,
        motion_prompt: str,
        *,
        seconds: float,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        payload = self._base_payload(motion_prompt, seconds, aspect_ratio)
        payload["images"] = [{"url": await self._reference(image_url), "role": "first_frame"}]
        return await self._run(
            payload,
            prompt=motion_prompt,
            seconds=seconds,
            aspect_ratio=aspect_ratio,
            used_ref=True,
        )

    # ------------------------------------------------------------------ 内部实现

    def _base_payload(
        self,
        prompt: str,
        seconds: float | None,
        aspect_ratio: str,
    ) -> dict[str, Any]:
        return {
            "model": self.settings.SILICONFLOW_VIDEO_MODEL,
            "prompt": prompt,
            "duration": _clamp_duration(seconds, self.settings.DEFAULT_VIDEO_SECONDS),
            "resolution": self.settings.SILICONFLOW_VIDEO_RESOLUTION,
            "ratio": _normalize_ratio(aspect_ratio),
        }

    async def _run(
        self,
        payload: dict[str, Any],
        *,
        prompt: str,
        seconds: float | None,
        aspect_ratio: str,
        used_ref: bool = False,
    ) -> GenerationResult:
        # 幂等键覆盖全部提交参数：同一次生成重试不会重复建单计费。
        key = idempotency_key(
            "siliconflow-video",
            payload["model"],
            prompt,
            payload["duration"],
            payload["ratio"],
            payload.get("images"),
        )

        async def submit() -> dict[str, Any]:
            return await submit_once(
                self.client, "POST", SUBMIT_PATH, key=key, vendor="SiliconFlow", json=payload
            )

        data = await self.with_retry(
            submit,
            retries=self.settings.PROVIDER_RETRIES,
            backoff=self.settings.PROVIDER_BACKOFF,
            timeout=self.settings.SILICONFLOW_TIMEOUT,
            max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
        )
        request_id = _extract_request_id(data)
        if not request_id:
            raise ProviderError("硅基流动响应缺少 requestId")

        remote_url = await self._poll(request_id)
        content = await download_bytes(self.client, remote_url, vendor="SiliconFlow")
        name = f"clip-{uuid4().hex}.mp4"
        (self.storage_dir / name).write_bytes(content)
        return GenerationResult(
            url=f"{self.media_prefix}/{name}",
            meta={
                "prompt": prompt,
                "request_id": request_id,
                "seconds": payload["duration"],
                "aspect_ratio": payload["ratio"],
                "model": payload["model"],
                "used_ref": used_ref,
                "bytes": len(content),
            },
        )

    async def _poll(self, request_id: str) -> str:
        deadline = time.monotonic() + self.settings.SILICONFLOW_VIDEO_TIMEOUT
        while time.monotonic() < deadline:
            try:
                data = await request_json(
                    self.client,
                    "POST",
                    STATUS_PATH,
                    vendor="SiliconFlow",
                    json={"requestId": request_id},
                )
            except ProviderTransientError as exc:
                logger.warning("硅基流动轮询异常，继续重试: %s", exc.message)
                await self._sleep()
                continue

            status = _extract_status(data)
            if status in SUCCEEDED:
                url = _extract_video_url(data)
                if not url:
                    raise ProviderError("硅基流动任务成功但未返回视频地址")
                return url
            if status in FAILED:
                raise ProviderError(f"硅基流动任务失败: {data.get('reason') or '未知原因'}")
            if status not in PENDING:
                logger.warning("硅基流动返回未知状态 %r，按处理中继续轮询", status)
            await self._sleep()

        raise ProviderTransientError(f"硅基流动视频任务超时: {request_id}")

    async def _sleep(self) -> None:
        await asyncio.sleep(self.settings.SILICONFLOW_VIDEO_POLL_INTERVAL)

    async def _reference(self, image_url: str) -> str:
        """把本地分镜图转成厂商可访问的 URL 或 data URI。

        本地 /media 地址对厂商不可见，必须内联成 data URI。
        """
        if image_url.startswith(("http://", "https://", "data:")):
            return image_url

        prefix = f"{self.media_prefix}/"
        local: Path | None = None
        if image_url.startswith(prefix):
            candidate = self.storage_dir / image_url[len(prefix) :]
            if candidate.is_file():
                local = candidate
        if local is None:
            candidate = Path(image_url)
            if candidate.is_file():
                local = candidate
        if local is None:
            raise ProviderError(f"无法解析首帧图: {image_url}")

        encoded = base64.b64encode(local.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{encoded}"


# ---------------------------------------------------------------------- 解析函数


def _clamp_duration(seconds: float | None, default: float) -> int:
    """硅基流动只接受 5–15 的整数秒，超出范围会直接 400。"""
    value = float(seconds if seconds and seconds > 0 else default)
    return max(MIN_DURATION, min(MAX_DURATION, round(value)))


def _normalize_ratio(aspect_ratio: str) -> str:
    value = (aspect_ratio or "").strip()
    if value in SUPPORTED_RATIOS:
        return value
    logger.warning("画幅 %s 不受支持，回退到 16:9", aspect_ratio)
    return "16:9"


def _extract_request_id(data: dict[str, Any]) -> str | None:
    for field in ("requestId", "request_id", "id"):
        value = data.get(field)
        if value:
            return str(value)
    return None


def _extract_status(data: dict[str, Any]) -> str:
    value = data.get("status")
    return str(value) if value else ""


def _extract_video_url(data: dict[str, Any]) -> str | None:
    results = data.get("results")
    if isinstance(results, dict):
        videos = results.get("videos")
        if isinstance(videos, list) and videos and isinstance(videos[0], dict):
            url = videos[0].get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
    return None


__all__ = ["SiliconFlowVideoProvider"]
