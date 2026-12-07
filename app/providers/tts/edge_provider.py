"""Edge TTS 旁白合成（依赖 edge-tts，无需密钥）。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import GenerationResult, TTSProvider

logger = logging.getLogger(__name__)


class EdgeTTSProvider(TTSProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        communicate_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.storage_dir = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.media_prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

        if communicate_factory is not None:
            self._factory = communicate_factory
            return

        try:
            import edge_tts
        except ImportError as exc:  # pragma: no cover - 取决于安装环境
            raise ProviderError("未安装 edge-tts，无法使用 Edge TTS") from exc
        self._factory = edge_tts.Communicate

    async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
        if not text.strip():
            raise ProviderError("待合成文本为空")

        async def call() -> bytes:
            try:
                stream: AsyncIterator[dict[str, Any]] = self._factory(text, voice).stream()
                buffer = bytearray()
                async for chunk in stream:
                    if chunk.get("type") == "audio":
                        buffer.extend(chunk["data"])
            except Exception as exc:  # noqa: BLE001 - edge-tts 异常类型不固定
                raise ProviderTransientError(f"Edge TTS 合成失败: {exc}") from exc
            if not buffer:
                raise ProviderError("Edge TTS 未返回音频数据")
            return bytes(buffer)

        try:
            audio = await self.with_retry(
                call,
                retries=self.settings.PROVIDER_RETRIES,
                backoff=self.settings.PROVIDER_BACKOFF,
                timeout=self.settings.EDGE_TTS_TIMEOUT,
                max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
            )
        except ProviderTransientError as exc:
            raise ProviderError(f"配音失败: {exc.message}") from exc

        name = f"tts-{uuid4().hex}.mp3"
        (self.storage_dir / name).write_bytes(audio)
        return GenerationResult(
            url=f"{self.media_prefix}/{name}",
            meta={"voice": voice, "bytes": len(audio)},
        )
