"""生图服务单测：风格一致性、并发与错误上抛。"""

from __future__ import annotations

import pytest

from app.core.exceptions import ProviderTransientError
from app.domain.models import Scene
from app.services.image import ImageService
from tests.conftest import FakeImageProvider


def make_scenes(count: int) -> list[Scene]:
    return [
        Scene(
            index=index,
            narration=f"第 {index} 幕",
            image_prompt=f"shot {index}",
            motion_prompt="slow dolly in",
        )
        for index in range(1, count + 1)
    ]


async def test_image_service_requests_size_matching_project_aspect_ratio() -> None:
    """开启该开关后，请求 16:9 就按 16:9 生图，而不是方图补边。"""
    provider = FakeImageProvider()
    service = ImageService(provider, max_parallel=2, aspect_size_enabled=True)

    await service.generate_all("project-1", make_scenes(2), style="cinematic", aspect_ratio="16:9")

    assert provider.sizes == ["1664x928", "1664x928"]


async def test_aspect_size_is_off_by_default() -> None:
    """未在真实账户验过尺寸前不能默认开启，否则可能整批卡在生图。"""
    provider = FakeImageProvider()
    service = ImageService(provider)

    await service.generate_all("project-1", make_scenes(1), style="cinematic", aspect_ratio="16:9")

    assert provider.sizes == [None]


async def test_unknown_aspect_ratio_leaves_size_to_provider() -> None:
    provider = FakeImageProvider()
    service = ImageService(provider, aspect_size_enabled=True)

    await service.generate_all("project-1", make_scenes(1), style="cinematic", aspect_ratio="auto")

    assert provider.sizes == [None]


async def test_first_scene_becomes_reference_for_others() -> None:
    provider = FakeImageProvider()
    service = ImageService(provider, max_parallel=2)
    scenes = make_scenes(3)

    result = await service.generate_all("project-1", scenes, style="cinematic")

    assert [scene.image_url for scene in result] == [
        "/media/img-1.png",
        "/media/img-2.png",
        "/media/img-3.png",
    ]
    assert provider.refs[0] is None
    assert provider.refs[1] == "/media/img-1.png"
    assert provider.refs[2] == "/media/img-1.png"


async def test_prompt_includes_style() -> None:
    provider = FakeImageProvider()
    service = ImageService(provider)

    await service.generate_all("project-2", make_scenes(1), style="anime")

    assert provider.prompts[0].startswith("anime style,")


async def test_service_does_not_retry_provider_errors() -> None:
    """重试只发生在 Provider 层；服务层再包一层会把 3 次放大成 9 次付费调用。"""
    provider = FakeImageProvider(fail_times=1)
    service = ImageService(provider)

    with pytest.raises(ProviderTransientError):
        await service.generate_all("project-3", make_scenes(1), style="cinematic")

    assert provider.fail_times == 0, "服务层不应重复调用 Provider"


async def test_empty_scene_list_returns_empty() -> None:
    service = ImageService(FakeImageProvider())

    assert await service.generate_all("project-4", [], style="cinematic") == []
