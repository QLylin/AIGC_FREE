"""OpenAI 文生图；有参考图时走 images/edits 以保持主体与画风一致。

注意：`dall-e-3` 不支持参考图改图，需要一致性时把 OPENAI_IMAGE_MODEL 设为支持 edits 的模型
（如 `gpt-image-1`）。seed 仅记录在 meta 中，OpenAI 图像接口不保证可复现。
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import GenerationResult, ImageProvider
from app.providers.http import classify_response, idempotency_key, parse_json, submit_once

logger = logging.getLogger(__name__)


class OpenAIImageProvider(ImageProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.OPENAI_API_KEY:
            raise ProviderError("OPENAI_API_KEY 未配置，无法使用 OpenAI 生图")
        self._client = client
        self.storage_dir = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.media_prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.settings.OPENAI_BASE_URL,
                headers={"Authorization": f"Bearer {self.settings.OPENAI_API_KEY}"},
                timeout=self.settings.OPENAI_TIMEOUT,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def text_to_image(
        self,
        prompt: str,
        *,
        style: str,
        seed: int | None = None,
        ref_image: str | None = None,
        size: str | None = None,
    ) -> GenerationResult:
        # OpenAI 生图只接受固定档位（1024x1024 / 1792x1024 / 1024x1792），
        # 传任意 WxH 会 400，所以这里沿用配置值，忽略按比例推导的尺寸。
        full_prompt = prompt if style.lower() in prompt.lower() else f"{style} style, {prompt}"

        async def call() -> dict[str, Any]:
            if ref_image:
                return await self._edit(full_prompt, ref_image)
            return await self._generate(full_prompt)

        try:
            data = await self.with_retry(
                call,
                retries=self.settings.PROVIDER_RETRIES,
                backoff=self.settings.PROVIDER_BACKOFF,
                timeout=self.settings.OPENAI_TIMEOUT,
                max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
            )
        except ProviderTransientError as exc:
            raise ProviderError(f"生图失败: {exc.message}") from exc

        return self._store(data, prompt=full_prompt, seed=seed, used_ref=bool(ref_image))

    async def _generate(self, prompt: str) -> dict[str, Any]:
        payload = {
            "model": self.settings.OPENAI_IMAGE_MODEL,
            "prompt": prompt,
            "n": 1,
            "size": self.settings.OPENAI_IMAGE_SIZE,
            "response_format": "b64_json",
        }
        # 生图按次计费：502/超时后重试会重复扣费，必须带幂等键提交
        return await submit_once(
            self.client,
            "POST",
            "/images/generations",
            key=idempotency_key(
                "openai-image", self.settings.OPENAI_IMAGE_MODEL, prompt, self.settings.OPENAI_IMAGE_SIZE
            ),
            vendor="OpenAI",
            json=payload,
        )

    async def _edit(self, prompt: str, ref_image: str) -> dict[str, Any]:
        reference = await self._load_reference(ref_image)
        files = {"image": (reference.name, reference.read_bytes(), "image/png")}
        data = {
            "model": self.settings.OPENAI_IMAGE_MODEL,
            "prompt": prompt,
            "n": "1",
            "size": self.settings.OPENAI_IMAGE_SIZE,
            "response_format": "b64_json",
        }
        try:
            response = await self.client.post(
                "/images/edits",
                data=data,
                files=files,
                headers={
                    "Idempotency-Key": idempotency_key(
                        "openai-image-edit",
                        self.settings.OPENAI_IMAGE_MODEL,
                        prompt,
                        reference.name,
                    )
                },
            )
        except httpx.TimeoutException as exc:
            raise ProviderTransientError(f"OpenAI 请求超时: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderTransientError(f"OpenAI 网络错误: {exc}") from exc
        classify_response(response, vendor="OpenAI")
        return parse_json(response, vendor="OpenAI")

    async def _load_reference(self, ref_image: str) -> Path:
        prefix = f"{self.media_prefix}/"
        if ref_image.startswith(prefix):
            local = self.storage_dir / ref_image[len(prefix) :]
            if local.exists():
                return local
        candidate = Path(ref_image)
        if candidate.exists():
            return candidate
        if ref_image.startswith(("http://", "https://")):
            async with httpx.AsyncClient(timeout=self.settings.OPENAI_TIMEOUT) as client:
                response = await client.get(ref_image)
                classify_response(response, vendor="OpenAI")
                target = self.storage_dir / f"ref-{uuid4().hex}.png"
                target.write_bytes(response.content)
                return target
        raise ProviderError(f"无法解析参考图: {ref_image}")

    def _store(
        self,
        data: dict[str, Any],
        *,
        prompt: str,
        seed: int | None,
        used_ref: bool,
    ) -> GenerationResult:
        try:
            encoded = data["data"][0]["b64_json"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("OpenAI 响应缺少 data[0].b64_json") from exc

        try:
            content = base64.b64decode(encoded)
        except (ValueError, TypeError) as exc:
            raise ProviderError("OpenAI 返回的图像数据无法解码") from exc

        name = f"img-{uuid4().hex}.png"
        (self.storage_dir / name).write_bytes(content)
        return GenerationResult(
            url=f"{self.media_prefix}/{name}",
            meta={
                "prompt": prompt,
                "seed": seed,
                "used_ref": used_ref,
                "model": self.settings.OPENAI_IMAGE_MODEL,
                "bytes": len(content),
            },
        )
