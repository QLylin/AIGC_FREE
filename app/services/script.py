"""主题 → 分镜脚本。

LLM 输出常有多余文本/字段缺失，这里做归一化，保证下游拿到的 Scene 一定完整。
"""

from __future__ import annotations

from typing import Any

from app.domain.models import Scene
from app.providers.base import LLMProvider


class ScriptService:
    def __init__(self, provider: LLMProvider) -> None:
        self.provider = provider

    async def build_storyboard(
        self,
        topic: str,
        *,
        style: str,
        scene_count: int = 5,
        seconds_per_scene: float = 5.0,
    ) -> list[Scene]:
        # 重试由 Provider 负责，服务层不叠加（否则重试次数会相乘）
        raw = await self.provider.generate_script(
            topic, style=style, scene_count=scene_count
        )
        scenes: list[Scene] = []
        for i, item in enumerate(raw[:scene_count], start=1):
            data: dict[str, Any] = item if isinstance(item, dict) else {"narration": str(item)}
            scenes.append(
                Scene(
                    index=i,
                    narration=data.get("narration", ""),
                    image_prompt=data.get("image_prompt", topic),
                    motion_prompt=data.get("motion_prompt", "slow camera push-in"),
                    duration_seconds=float(data.get("duration_seconds", seconds_per_scene)),
                )
            )
        return scenes
