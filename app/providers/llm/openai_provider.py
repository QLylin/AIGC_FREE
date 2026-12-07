"""OpenAI Chat Completions 分镜生成。"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.base import LLMProvider
from app.providers.http import request_json
from app.services.prompt import PromptService

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = "你是资深短视频编导，只输出 JSON，不要输出解释文字。"
DEFAULT_MOTION_PROMPT = "slow dolly in"


class OpenAILLMProvider(LLMProvider):
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        prompt_service: PromptService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.OPENAI_API_KEY:
            raise ProviderError("OPENAI_API_KEY 未配置，无法使用 OpenAI 分镜模型")
        self._client = client
        self._prompt = prompt_service or PromptService()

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

    async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict[str, Any]]:
        prompt = self._prompt.render_storyboard(
            topic=topic,
            style=style,
            scene_count=scene_count,
            seconds_per_scene=self.settings.DEFAULT_VIDEO_SECONDS,
        )
        payload = {
            "model": self.settings.OPENAI_LLM_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.7,
        }

        async def call() -> list[dict[str, Any]]:
            data = await request_json(
                self.client, "POST", "/chat/completions", vendor="OpenAI", json=payload
            )
            content = _extract_content(data)
            try:
                return _parse_scenes(content, self.settings.DEFAULT_VIDEO_SECONDS)
            except ProviderError as parse_error:
                logger.warning("分镜 JSON 解析失败，重试一次: %s", parse_error.message)
                data = await request_json(
                    self.client, "POST", "/chat/completions", vendor="OpenAI", json=payload
                )
                return _parse_scenes(_extract_content(data), self.settings.DEFAULT_VIDEO_SECONDS)

        try:
            return await self.with_retry(
                call,
                retries=self.settings.PROVIDER_RETRIES,
                backoff=self.settings.PROVIDER_BACKOFF,
                timeout=self.settings.OPENAI_TIMEOUT,
                max_backoff=self.settings.PROVIDER_MAX_BACKOFF,
            )
        except ProviderTransientError as exc:
            raise ProviderError(f"分镜生成失败: {exc.message}") from exc


def _extract_content(data: dict[str, Any]) -> str:
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("OpenAI 响应缺少 choices[0].message.content") from exc
    if not isinstance(content, str) or not content.strip():
        raise ProviderError("OpenAI 返回内容为空")
    return content


def _parse_scenes(content: str, default_seconds: float) -> list[dict[str, Any]]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ProviderError("分镜 JSON 解析失败") from exc

    scenes = data.get("scenes") if isinstance(data, dict) else data
    if not isinstance(scenes, list) or not scenes:
        raise ProviderError("分镜结果为空或结构不正确")

    normalized: list[dict[str, Any]] = []
    for item in scenes:
        if not isinstance(item, dict):
            raise ProviderError("分镜条目不是对象")
        narration = str(item.get("narration", "")).strip()
        if not narration:
            raise ProviderError("分镜缺少 narration")
        normalized.append(
            {
                "narration": narration,
                "image_prompt": str(item.get("image_prompt") or narration),
                "motion_prompt": str(item.get("motion_prompt") or DEFAULT_MOTION_PROMPT),
                "duration_seconds": _as_seconds(item.get("duration_seconds"), default_seconds),
            }
        )
    return normalized


def _as_seconds(value: Any, default: float) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    return seconds if seconds > 0 else default
