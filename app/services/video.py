"""视频生成服务：图生视频（多分镜）与文生视频（单镜头）两条路径。"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from app.domain.models import Scene
from app.providers.base import VideoProvider


def compose_text_prompt(scene: Scene) -> str:
    """把分镜的画面描述与镜头语言拼成一条完整文生视频提示词。"""
    parts = [scene.image_prompt.strip(), scene.motion_prompt.strip()]
    return ". ".join(part for part in parts if part)


class VideoService:
    def __init__(self, provider: VideoProvider, max_parallel: int = 2) -> None:
        self.provider = provider
        # 生视频通常更慢更贵，并发比生图更保守
        self._sem = asyncio.Semaphore(max_parallel)

    async def generate_all(
        self,
        scenes: Sequence[Scene],
        *,
        aspect_ratio: str = "16:9",
    ) -> list[Scene]:
        """图生视频：依赖分镜图，适合多分镜且需要跨镜头一致性。"""
        async def one(scene: Scene) -> Scene:
            if not scene.image_url:
                raise ValueError(f"scene {scene.index} 缺少 image_url，无法图生视频")
            async with self._sem:
                # 重试由 Provider 负责（它知道厂商超时与幂等键），服务层不叠加
                result = await self.provider.image_to_video(
                    scene.image_url,  # type: ignore[arg-type]
                    scene.motion_prompt,
                    seconds=scene.duration_seconds,
                    aspect_ratio=aspect_ratio,
                )
                scene.video_url = result.url
                return scene

        return list(await asyncio.gather(*(one(s) for s in scenes)))

    async def generate_text_all(
        self,
        scenes: Sequence[Scene],
        *,
        aspect_ratio: str = "16:9",
    ) -> list[Scene]:
        """文生视频：用完整提示词一步成片，无需先生成分镜图。"""
        async def one(scene: Scene) -> Scene:
            prompt = compose_text_prompt(scene)
            if not prompt:
                raise ValueError(f"scene {scene.index} 缺少可用提示词，无法文生视频")
            async with self._sem:
                try:
                    # 同上：重试只在 Provider 层，避免 3×3 次调用
                    result = await self.provider.text_to_video(
                        prompt,
                        seconds=scene.duration_seconds,
                        aspect_ratio=aspect_ratio,
                    )
                except NotImplementedError as exc:
                    raise ValueError(
                        "当前视频 Provider 不支持文生视频，请把 VIDEO_PROVIDER 换成支持 text2video 的实现"
                    ) from exc
                scene.video_url = result.url
                return scene

        return list(await asyncio.gather(*(one(s) for s in scenes)))
