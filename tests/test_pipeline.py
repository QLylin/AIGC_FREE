"""用 Fake Compose 跑通整条流水线，验证状态机与事件顺序。"""

import asyncio
from pathlib import Path

from app.core.pipeline import VideoPipeline
from app.domain.models import TaskStatus, VideoProject
from app.infra.bus import EventBus
from app.providers.stub import (
    StubImageProvider,
    StubLLMProvider,
    StubTTSProvider,
    StubVideoProvider,
)
from app.services.audio import AudioService
from app.services.image import ImageService
from app.services.script import ScriptService
from app.services.video import VideoService


class FakeCompose:
    async def compose(self, project: VideoProject, *, srt_path: Path | None = None) -> str:
        return f"fake://output/{project.id}.mp4"


async def main() -> None:
    bus = EventBus()
    pipeline = VideoPipeline(
        script=ScriptService(StubLLMProvider()),
        image=ImageService(StubImageProvider()),
        video=VideoService(StubVideoProvider()),
        audio=AudioService(StubTTSProvider()),
        compose=FakeCompose(),  # type: ignore[arg-type]
        bus=bus,
    )
    project = VideoProject(topic="赛博城市里的猫", scene_count=3)
    done = await pipeline.run(project)

    assert done.status == TaskStatus.COMPLETED, done.error
    assert len(done.scenes) == 3
    assert all(s.image_url and s.video_url for s in done.scenes)
    assert done.output_url.startswith("fake://output/")


if __name__ == "__main__":
    asyncio.run(main())
