"""所有 AI 能力的抽象接口 + 通用重试/退避。

新增厂商时只需继承对应基类并实现唯一方法；pipeline 与 services 不需要改动。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from app.core.exceptions import ProviderTransientError

T = TypeVar("T")


@dataclass
class GenerationResult:
    url: str
    meta: dict[str, Any] = field(default_factory=dict)


class RetryMixin:
    """指数退避重试，默认 3 次，并支持给单次尝试加硬超时。

    异常若带 `retryable = False`（如鉴权失败、参数错误）则立即抛出，不浪费重试。

    `timeout` 是「每一次尝试」的上限，不是总时长：HTTP 调用本身有 httpx timeout，
    但 Edge TTS 这类 websocket 流的第三方实现没有超时参数，只能靠这层 wait_for
    兜住，否则一个挂起的连接会一直占着 worker 直到 Celery 硬超时。
    """

    async def with_retry(
        self,
        fn: Callable[[], Awaitable[T]],
        *,
        retries: int = 3,
        backoff: float = 1.0,
        timeout: float | None = None,
        max_backoff: float = 30.0,
    ) -> T:
        attempts = max(1, retries)
        last: Exception | None = None

        for attempt in range(attempts):
            try:
                if timeout is not None and timeout > 0:
                    return await asyncio.wait_for(fn(), timeout=timeout)
                return await fn()
            except Exception as exc:  # noqa: BLE001 - 厂商 SDK 异常类型各异
                if isinstance(exc, asyncio.TimeoutError):
                    # 统一成可重试错误，调用方能看到是超时而不是「未知异常」
                    exc = ProviderTransientError(
                        f"单次调用超时（>{timeout}s，第 {attempt + 1} 次尝试）"
                    )
                last = exc
                if getattr(exc, "retryable", True) is False:
                    break
                if attempt == attempts - 1:
                    break
                # 退避有上限：重试次数调大时不会等到天荒地老
                await asyncio.sleep(min(backoff * (2**attempt), max_backoff))

        raise last  # type: ignore[misc]


class LLMProvider(ABC, RetryMixin):
    @abstractmethod
    async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict[str, Any]]:
        """返回 [{narration, image_prompt, motion_prompt, duration_seconds}, ...]"""


class ImageProvider(ABC, RetryMixin):
    @abstractmethod
    async def text_to_image(
        self,
        prompt: str,
        *,
        style: str,
        seed: int | None = None,
        ref_image: str | None = None,
        size: str | None = None,
    ) -> GenerationResult:
        """文生图；ref_image 用于保持角色/画风一致。

        `size` 形如 "1024x576"：图生视频的输出比例基本由源图决定，
        不做这一步就只能拿方形图去硬凑 16:9。Provider 不支持自定义尺寸时可忽略。
        """


class VideoProvider(ABC, RetryMixin):
    @abstractmethod
    async def image_to_video(
        self,
        image_url: str,
        motion_prompt: str,
        *,
        seconds: float,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        """图生视频，返回视频文件 URL。"""

    async def text_to_video(
        self,
        prompt: str,
        *,
        seconds: float | None = None,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        """文生视频能力，默认不支持；支持该能力的 Provider 覆写此方法。

        做成可选方法而非抽象方法，避免只做图生视频的厂商被迫实现空壳。
        """
        raise NotImplementedError(f"{type(self).__name__} 不支持文生视频")


class TTSProvider(ABC, RetryMixin):
    @abstractmethod
    async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
        """文本转语音，返回音频文件 URL。"""
