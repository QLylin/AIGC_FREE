"""文生视频模式单测：pipeline 跳过生图、Provider 解析与轮询。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.core.pipeline import VideoPipeline
from app.domain.models import VideoProject
from app.infra.bus import EventBus
from app.providers.video.text2video_provider import (
    TextToVideoProvider,
    _extract_status,
    _extract_task_id,
    _extract_video_url,
)
from app.services.audio import AudioService
from app.services.image import ImageService
from app.services.script import ScriptService
from app.services.subtitle import SubtitleService
from app.services.video import VideoService
from tests.conftest import (
    FakeImageProvider,
    FakeLLMProvider,
    FakeTTSProvider,
    FakeVideoProvider,
    StubComposeService,
)


def build_pipeline(tmp_path: Path, *, mode: str, image: FakeImageProvider, video: FakeVideoProvider) -> VideoPipeline:
    return VideoPipeline(
        script=ScriptService(FakeLLMProvider()),
        image=ImageService(image, max_parallel=2),
        video=VideoService(video, max_parallel=2),
        audio=AudioService(FakeTTSProvider(), voice="zh-CN-XiaoxiaoNeural"),
        compose=StubComposeService(tmp_path),  # type: ignore[arg-type]
        bus=EventBus(),
        subtitle=SubtitleService(tmp_path),
        video_mode=mode,
    )


async def test_text2video_mode_skips_image_generation(tmp_path: Path) -> None:
    image = FakeImageProvider()
    video = FakeVideoProvider()
    pipeline = build_pipeline(tmp_path, mode="text2video", image=image, video=video)
    project = VideoProject(topic="雨夜的猫", scene_count=1)

    result = await pipeline.run(project)

    assert result.status.value == "completed"
    assert image.prompts == []
    assert all(scene.image_url is None for scene in result.scenes)
    assert all(scene.video_url for scene in result.scenes)


async def test_image2video_mode_still_uses_images(tmp_path: Path) -> None:
    image = FakeImageProvider()
    video = FakeVideoProvider()
    pipeline = build_pipeline(tmp_path, mode="image2video", image=image, video=video)
    project = VideoProject(topic="雨夜的猫", scene_count=1)

    result = await pipeline.run(project)

    assert len(image.prompts) == 1
    assert all(scene.image_url and scene.video_url for scene in result.scenes)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"task_id": "a"}, "a"),
        ({"id": "b"}, "b"),
        ({"data": {"task_id": "c"}}, "c"),
    ],
)
def test_extract_task_id(payload: dict[str, Any], expected: str) -> None:
    assert _extract_task_id(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"status": "succeed"}, "succeed"),
        ({"data": {"task_status": "failed"}}, "failed"),
    ],
)
def test_extract_status(payload: dict[str, Any], expected: str) -> None:
    assert _extract_status(payload) == expected


def test_extract_nested_video_url() -> None:
    payload = {"data": {"task_result": {"videos": [{"url": "https://cdn/x.mp4?sign=1"}]}}}
    assert _extract_video_url(payload) == "https://cdn/x.mp4?sign=1"


async def test_provider_requires_credentials() -> None:
    from app.core.exceptions import ProviderError

    with pytest.raises(ProviderError, match="文生视频未配置"):
        TextToVideoProvider(Settings(T2V_API_BASE_URL="", T2V_API_KEY=""))


async def test_provider_submit_poll_and_store(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if request.method == "POST":
            return httpx.Response(200, json={"task_id": "t-9"})
        if path.endswith("/t-9"):
            return httpx.Response(200, json={"status": "succeed", "url": "https://cdn/x.mp4"})
        return httpx.Response(200, content=b"mp4-bytes")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        settings = Settings(
            T2V_API_BASE_URL="https://vendor",
            T2V_API_KEY="key",
            T2V_MODEL="m",
            T2V_POLL_INTERVAL=0,
            LOCAL_STORAGE_DIR=str(tmp_path),
        )
        provider = TextToVideoProvider(settings, client=client)
        result = await provider.text_to_video("a cat walking", seconds=3, aspect_ratio="16:9")

    assert result.url.startswith("/media/t2v-")
    assert "POST" in calls or any("generations" in item for item in calls)
    assert any(item.endswith("/t-9") for item in calls)
