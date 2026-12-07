"""硅基流动（SiliconFlow）语音合成：CosyVoice2 / MOSS-TTSD。

响应是音频二进制流（不是 JSON），因此不能用 `request_json`，这里直接读 `response.content`。
`response_format` 默认 mp3，sample_rate 默认 32000。
"""

from __future__ import annotations

import logging
from pathlib import Path
from uuid import uuid4

import httpx

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import GenerationResult, TTSProvider
from app.providers.http import idempotency_key, submit_once_bytes

logger = logging.getLogger(__name__)

SPEECH_PATH = "/audio/speech"


class SiliconFlowTTSProvider(TTSProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.SILICONFLOW_API_KEY:
            raise ProviderError("SILICONFLOW_API_KEY 未配置，无法使用硅基流动语音合成")
        self._client = client
        self.storage_dir = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.media_prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.settings.SILICONFLOW_BASE_URL,
                headers={"Authorization": f"Bearer {self.settings.SILICONFLOW_API_KEY}"},
                timeout=self.settings.SILICONFLOW_TIMEOUT,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
        if not text.strip():
            raise ProviderError("待合成文本为空")

        # 传入的 voice 来自 AudioService（默认 EDGE_TTS_VOICE）；硅基流动需要自己的音色名，
        # 因此优先用 SILICONFLOW_TTS_VOICE，只有显式传入硅基流动格式的音色才覆盖。
        resolved_voice = voice if voice.startswith(self.settings.SILICONFLOW_TTS_MODEL) else (
            self.settings.SILICONFLOW_TTS_VOICE
        )
        payload = {
            "model": self.settings.SILICONFLOW_TTS_MODEL,
            "input": text,
            "voice": resolved_voice,
            "response_format": "mp3",
        }

        async def call() -> bytes:
            # 配音按次计费：502/超时后重试会重复扣费，必须带幂等键提交。
            # 响应是音频二进制流而非 JSON，因此用 submit_once_bytes。
            return await submit_once_bytes(
                self.client,
                "POST",
                SPEECH_PATH,
                key=idempotency_key(
                    "siliconflow-tts",
                    payload["model"],
                    resolved_voice,
                    text,
                ),
                vendor="SiliconFlow",
                json=payload,
            )

        try:
            audio = await self.with_retry(
                call,
                retries=self.settings.PROVIDER_RETRIES,
                backoff=self.settings.PROVIDER_BACKOFF,
                timeout=self.settings.SILICONFLOW_TIMEOUT,
                max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
            )
        except ProviderTransientError as exc:
            raise ProviderError(f"配音失败: {exc.message}") from exc

        name = f"tts-{uuid4().hex}.mp3"
        (self.storage_dir / name).write_bytes(audio)
        return GenerationResult(
            url=f"{self.media_prefix}/{name}",
            meta={"voice": resolved_voice, "bytes": len(audio), "model": payload["model"]},
        )


__all__ = ["SiliconFlowTTSProvider"]
