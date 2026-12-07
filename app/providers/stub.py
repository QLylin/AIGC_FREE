"""无 API Key 时的桩 Provider：用于跑通流程与测试。

真实接入时新增 openai_provider.py / kling_provider.py / edge_provider.py，
继承 base.py 的抽象类，并在 workers/tasks.py 的工厂里替换即可。
"""

from __future__ import annotations

from typing import Any

from app.providers.base import (
    GenerationResult,
    ImageProvider,
    LLMProvider,
    TTSProvider,
    VideoProvider,
)


class StubLLMProvider(LLMProvider):
    async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict[str, Any]]:
        return [
            {
                "narration": f"{topic} —— 第 {i} 幕",
                "image_prompt": f"{topic}, cinematic shot {i}",
                "motion_prompt": "slow dolly in",
                "duration_seconds": 5.0,
            }
            for i in range(1, scene_count + 1)
        ]


class StubImageProvider(ImageProvider):
    async def text_to_image(
        self,
        prompt: str,
        *,
        style: str,
        seed: int | None = None,
        ref_image: str | None = None,
        size: str | None = None,
    ) -> GenerationResult:
        return GenerationResult(url=f"stub://image/{seed}", meta={"prompt": prompt})


class StubVideoProvider(VideoProvider):
    async def image_to_video(
        self,
        image_url: str,
        motion_prompt: str,
        *,
        seconds: float,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        return GenerationResult(url=f"stub://video/{image_url}", meta={"seconds": seconds})


class StubTTSProvider(TTSProvider):
    async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
        return GenerationResult(url=f"stub://audio/{voice}", meta={"text": text})
