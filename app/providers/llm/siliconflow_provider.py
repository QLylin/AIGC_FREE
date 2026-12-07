"""硅基流动（SiliconFlow）分镜生成：兼容 OpenAI Chat Completions 协议。

与 OpenAI 版本的差别只有两处：
1. 鉴权与模型名来自 SILICONFLOW_* 配置；
2. 部分模型不支持 `response_format={"type":"json_object"}`，因此默认不发该字段，
   由 PromptService 的提示词约束输出 JSON，解析器本身已兼容 ```json 包裹与裸 JSON。

错误分类沿用公共封装；余额不足（402）与模型禁用（403）都是不可重试错误。
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import LLMProvider
from app.providers.http import request_json
from app.providers.llm.openai_provider import _extract_content, _parse_scenes
from app.services.prompt import PromptService

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = "你是资深短视频编导，只输出 JSON，不要输出解释文字。"


class SiliconFlowLLMProvider(LLMProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        prompt_service: PromptService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.SILICONFLOW_API_KEY:
            raise ProviderError("SILICONFLOW_API_KEY 未配置，无法使用硅基流动分镜模型")
        self._client = client
        self._prompt = prompt_service or PromptService()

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

    async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict[str, Any]]:
        prompt = self._prompt.render_storyboard(
            topic=topic,
            style=style,
            scene_count=scene_count,
            seconds_per_scene=self.settings.DEFAULT_VIDEO_SECONDS,
        )
        payload = {
            "model": self.settings.SILICONFLOW_LLM_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.7,
        }

        async def call() -> list[dict[str, Any]]:
            data = await request_json(
                self.client, "POST", "/chat/completions", vendor="SiliconFlow", json=payload
            )
            content = _extract_content(data)
            try:
                return _parse_scenes(content, self.settings.DEFAULT_VIDEO_SECONDS)
            except ProviderError as parse_error:
                logger.warning("分镜 JSON 解析失败，重试一次: %s", parse_error.message)
                data = await request_json(
                    self.client, "POST", "/chat/completions", vendor="SiliconFlow", json=payload
                )
                return _parse_scenes(_extract_content(data), self.settings.DEFAULT_VIDEO_SECONDS)

        try:
            return await self.with_retry(
                call,
                retries=self.settings.PROVIDER_RETRIES,
                backoff=self.settings.PROVIDER_BACKOFF,
                timeout=self.settings.SILICONFLOW_TIMEOUT,
                max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
            )
        except ProviderTransientError as exc:
            raise ProviderError(f"分镜生成失败: {exc.message}") from exc


__all__ = ["SiliconFlowLLMProvider"]
