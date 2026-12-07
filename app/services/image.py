"""文生图服务：统一风格、角色一致性与并发控制。"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from app.domain.models import Scene
from app.providers.base import ImageProvider


class ImageService:
    def __init__(self, provider: ImageProvider, max_parallel: int = 4) -> None:
        self.provider = provider
        self._sem = asyncio.Semaphore(max_parallel)

    async def generate_all(self, project_id: str, scenes: Sequence[Scene], *, style: str) -> list[Scene]:
        """同一项目共享 seed 与第一幕参考图，降低画风漂移。"""
        base_seed = abs(hash(project_id)) % (2**31)
        first_ref: str | None = None

        async def one(scene: Scene) -> Scene:
            async with self._sem:
                # 重试只在 Provider 层做一次：服务层再包一层会把 3 次放大成 9 次，
                # 对分钟级的图生视频来说是致命的成本与耗时放大。
                result = await self.provider.text_to_image(
                    f"{style} style, {scene.image_prompt}",
                    style=style,
                    seed=base_seed + scene.index,
                    ref_image=first_ref,
                )
                scene.image_url = result.url
                return scene

        # 第一幕先出图，作为后续分镜的风格参考
        if scenes:
            first = await one(scenes[0])
            first_ref = first.image_url

        remaining = await asyncio.gather(*(one(s) for s in scenes[1:]))
        return [scenes[0], *remaining] if scenes else []
