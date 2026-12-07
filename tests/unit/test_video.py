"""生视频服务单测。"""

from __future__ import annotations

import pytest

from app.core.exceptions import ProviderTransientError
from app.domain.models import Scene
from app.services.video import VideoService
from tests.conftest import FakeVideoProvider


def make_scene(index: int, *, image_url: str | None) -> Scene:
    return Scene(
        index=index,
        narration=f"第 {index} 幕",
        image_prompt=f"shot {index}",
        motion_prompt="slow dolly in",
        image_url=image_url,
    )


async def test_generates_video_for_each_scene() -> None:
    provider = FakeVideoProvider()
    service = VideoService(provider, max_parallel=2)
    scenes = [make_scene(1, image_url="/media/img-1.png"), make_scene(2, image_url="/media/img-2.png")]

    result = await service.generate_all(scenes, aspect_ratio="9:16")

    assert [scene.video_url for scene in result] == ["/media/clip-1.mp4", "/media/clip-2.mp4"]
    assert provider.calls == ["/media/img-1.png", "/media/img-2.png"]


async def test_missing_image_url_raises() -> None:
    service = VideoService(FakeVideoProvider())

    with pytest.raises(ValueError, match="缺少 image_url"):
        await service.generate_all([make_scene(1, image_url=None)])


async def test_service_does_not_retry_provider_errors() -> None:
    """重试只发生在 Provider 层；服务层重复重试会让分钟级的生视频成本翻倍。"""
    provider = FakeVideoProvider(fail_times=1)
    service = VideoService(provider)

    with pytest.raises(ProviderTransientError):
        await service.generate_all([make_scene(1, image_url="/media/img-1.png")])

    assert provider.fail_times == 0, "服务层不应重复调用 Provider"


async def test_text_to_video_composes_full_prompt() -> None:
    provider = FakeVideoProvider()
    service = VideoService(provider)
    scene = Scene(
        index=1,
        narration="雨夜的猫",
        image_prompt="a tabby cat on a rain-soaked street",
        motion_prompt="slow dolly in, neon reflections, ending in alley haze",
        duration_seconds=4.0,
    )

    result = await service.generate_text_all([scene], aspect_ratio="16:9")

    assert result[0].video_url == "/media/t2v-1.mp4"
    assert "a tabby cat" in provider.calls[0]
    assert "slow dolly in" in provider.calls[0]


async def test_text_to_video_requires_prompt() -> None:
    service = VideoService(FakeVideoProvider())
    scene = Scene(index=1, narration="", image_prompt="", motion_prompt="")

    with pytest.raises(ValueError, match="缺少可用提示词"):
        await service.generate_text_all([scene])
