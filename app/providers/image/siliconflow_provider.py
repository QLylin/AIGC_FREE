"""硅基流动（SiliconFlow）文生图。

与 OpenAI 生图的协议差异（这是必须适配的部分）：

| 项目 | OpenAI | 硅基流动 |
|---|---|---|
| 尺寸字段 | `size` | `image_size` |
| 响应结构 | `data[0].b64_json` | `images[0].url` |
| 返回形式 | base64 | 临时 URL（1 小时有效） |

因此这里不做 base64 解码，而是走 `store_signed_url` 立即下载落盘——临时 URL 过期后
再取就拿不到了。参考图（ref_image）通过 `image` 字段传入，支持 URL 或 data URI。
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import GenerationResult, ImageProvider
from app.providers.http import idempotency_key, store_signed_url, submit_once

logger = logging.getLogger(__name__)

# 硅基流动对不同模型的尺寸取值有约束，配置值不在白名单时回退到模型通用尺寸。
COMMON_SIZES = frozenset(
    {
        "1024x1024",
        "960x1280",
        "768x1024",
        "720x1440",
        "720x1280",
        "1328x1328",
        "1664x928",
        "928x1664",
        "1472x1140",
        "1140x1472",
        "1584x1056",
        "1056x1584",
        "832x1216",
        "1216x832",
        "896x1152",
        "1152x896",
        "768x1344",
        "1344x768",
        "1568x672",
    }
)


class SiliconFlowImageProvider(ImageProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.SILICONFLOW_API_KEY:
            raise ProviderError("SILICONFLOW_API_KEY 未配置，无法使用硅基流动生图")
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

    async def text_to_image(
        self,
        prompt: str,
        *,
        style: str,
        seed: int | None = None,
        ref_image: str | None = None,
        size: str | None = None,
    ) -> GenerationResult:
        full_prompt = prompt if style.lower() in prompt.lower() else f"{style} style, {prompt}"

        payload: dict[str, Any] = {
            "model": self.settings.SILICONFLOW_IMAGE_MODEL,
            "prompt": full_prompt,
            # 按项目比例推导的尺寸优先：图生视频的画面比例由源图决定，
            # 一直用 1024x1024 就只能靠后期补边凑 16:9，白边很难看。
            "image_size": _normalize_size(size or self.settings.SILICONFLOW_IMAGE_SIZE),
        }
        if seed is not None:
            payload["seed"] = seed
        if ref_image:
            payload["image"] = await self._reference(ref_image)

        async def call() -> dict[str, Any]:
            # 生图按次计费：502/超时后重试会重复扣费，必须带幂等键提交。
            # 幂等键覆盖全部会影响产物的参数，避免不同分镜共用同一个键。
            return await submit_once(
                self.client,
                "POST",
                "/images/generations",
                key=idempotency_key(
                    "siliconflow-image",
                    self.settings.SILICONFLOW_IMAGE_MODEL,
                    full_prompt,
                    payload["image_size"],
                    seed,
                    ref_image or "",
                ),
                vendor="SiliconFlow",
                json=payload,
            )

        try:
            data = await self.with_retry(
                call,
                retries=self.settings.PROVIDER_RETRIES,
                backoff=self.settings.PROVIDER_BACKOFF,
                timeout=self.settings.SILICONFLOW_TIMEOUT,
                max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
            )
        except ProviderTransientError as exc:
            raise ProviderError(f"生图失败: {exc.message}") from exc

        remote_url = _extract_image_url(data)
        if not remote_url:
            raise ProviderError("硅基流动响应缺少 images[0].url")

        # 临时 URL 只有 1 小时有效，必须立刻转存。
        media_url = await store_signed_url(
            self.client,
            remote_url,
            self.storage_dir,
            media_prefix=self.media_prefix,
            vendor="SiliconFlow",
            suffix=".png",
        )
        return GenerationResult(
            url=media_url,
            meta={
                "prompt": full_prompt,
                "seed": seed,
                "used_ref": bool(ref_image),
                "model": self.settings.SILICONFLOW_IMAGE_MODEL,
                "source_url": remote_url,
            },
        )

    async def _reference(self, ref_image: str) -> str:
        """把参考图转成硅基流动接受的 URL 或 data URI。

        本地 /media 地址必须转成 data URI——厂商服务器访问不到本机路径。
        """
        if ref_image.startswith(("http://", "https://", "data:")):
            return ref_image

        prefix = f"{self.media_prefix}/"
        local: Path | None = None
        if ref_image.startswith(prefix):
            candidate = self.storage_dir / ref_image[len(prefix) :]
            if candidate.is_file():
                local = candidate
        if local is None:
            candidate = Path(ref_image)
            if candidate.is_file():
                local = candidate
        if local is None:
            raise ProviderError(f"无法解析参考图: {ref_image}")

        encoded = base64.b64encode(local.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{encoded}"


def _normalize_size(size: str) -> str:
    value = (size or "").strip().lower().replace("*", "x")
    if value in COMMON_SIZES:
        return value
    logger.warning("SILICONFLOW_IMAGE_SIZE=%s 不在支持列表，回退到 1024x1024", size)
    return "1024x1024"


def _extract_image_url(data: dict[str, Any]) -> str | None:
    images = data.get("images")
    if isinstance(images, list) and images:
        first = images[0]
        if isinstance(first, dict):
            url = first.get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
    # 兼容部分网关返回 OpenAI 风格 data[0].url
    items = data.get("data")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        url = items[0].get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
    return None


__all__ = ["SiliconFlowImageProvider"]
