"""配音服务单测。"""

from __future__ import annotations

from app.domain.models import Scene
from app.services.audio import AudioService
from tests.conftest import FakeTTSProvider


def make_scene(index: int, narration: str) -> Scene:
    return Scene(
        index=index,
        narration=narration,
        image_prompt=f"shot {index}",
        motion_prompt="slow dolly in",
    )


async def test_synthesizes_non_empty_narration() -> None:
    provider = FakeTTSProvider()
    service = AudioService(provider, voice="zh-CN-YunxiNeural")

    result = await service.generate_all([make_scene(1, "第一幕"), make_scene(2, "第二幕")])

    assert [scene.audio_url for scene in result] == ["/media/tts-1.mp3", "/media/tts-2.mp3"]
    assert provider.texts == ["第一幕", "第二幕"]


async def test_skips_blank_narration() -> None:
    provider = FakeTTSProvider()
    service = AudioService(provider)

    result = await service.generate_all([make_scene(1, "   ")])

    assert result[0].audio_url is None
    assert provider.texts == []
