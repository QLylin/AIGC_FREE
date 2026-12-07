"""文生图服务：统一风格、角色一致性与并发控制。"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from app.domain.models import Scene
from app.providers.base import ImageProvider

# 按比例挑一个厂商白名单里的尺寸：图生视频的画面比例基本由源图决定，
# 源图是方的，后面再怎么补边都只能得到黑边。
# 这些值来自硅基流动生图支持的尺寸表，尽量贴近目标比例。
_ASPECT_IMAGE_SIZES: dict[str, str] = {
    "16:9": "1664x928",  # 1.793
    "9:16": "928x1664",
    "1:1": "1024x1024",
    "4:3": "1472x1140",  # 1.291
    "3:4": "1140x1472",
    "3:2": "1584x1056",  # 1.5
    "2:3": "1056x1584",
    "21:9": "1568x672",  # 2.333
}


def image_size_for(aspect_ratio: str | None) -> str | None:
    """把项目比例映射成生图尺寸；未知比例返回 None（交给 Provider 用配置默认值）。"""
    if not aspect_ratio:
        return None
    return _ASPECT_IMAGE_SIZES.get(aspect_ratio.strip())


class ImageService:
    def __init__(
        self,
        provider: ImageProvider,
        max_parallel: int = 4,
        *,
        aspect_size_enabled: bool = False,
    ) -> None:
        self.provider = provider
        self._sem = asyncio.Semaphore(max_parallel)
        # 默认关闭：按比例生图能避免补黑边，但「厂商是否接受该尺寸」需要在
        # 真实账户上验一张图才算数。没验过的路径不能当默认值，否则所有
        # 16:9 项目可能直接卡在生图这一步。
        self.aspect_size_enabled = aspect_size_enabled

    async def generate_all(
        self,
        project_id: str,
        scenes: Sequence[Scene],
        *,
        style: str,
        aspect_ratio: str | None = None,
    ) -> list[Scene]:
        """同一项目共享 seed 与第一幕参考图，降低画风漂移。"""
        base_seed = abs(hash(project_id)) % (2**31)
        first_ref: str | None = None
        size = image_size_for(aspect_ratio) if self.aspect_size_enabled else None

        async def one(scene: Scene) -> Scene:
            async with self._sem:
                # 重试只在 Provider 层做一次：服务层再包一层会把 3 次放大成 9 次，
                # 对分钟级的图生视频来说是致命的成本与耗时放大。
                result = await self.provider.text_to_image(
                    f"{style} style, {scene.image_prompt}",
                    style=style,
                    seed=base_seed + scene.index,
                    ref_image=first_ref,
                    size=size,
                )
                scene.image_url = result.url
                return scene

        # 第一幕先出图，作为后续分镜的风格参考
        if scenes:
            first = await one(scenes[0])
            first_ref = first.image_url

        remaining = await asyncio.gather(*(one(s) for s in scenes[1:]))
        return [scenes[0], *remaining] if scenes else []
