"""本地演示模式冒烟测试：不用 API Key，验证从分镜到成片的完整链路。

用法：
  FFMPEG_BINARY=/path/to/ffmpeg.exe python scripts/smoke_demo.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.domain.models import VideoProject  # noqa: E402
from app.infra.bus import EventBus  # noqa: E402
from app.infra.db import InMemoryVideoProjectRepository  # noqa: E402
from app.workers.tasks import build_pipeline  # noqa: E402


async def main() -> int:
    settings = Settings(
        LLM_PROVIDER="demo",
        IMAGE_PROVIDER="demo",
        VIDEO_PROVIDER="demo",
        TTS_PROVIDER="demo",
    )
    repository = InMemoryVideoProjectRepository()
    project = VideoProject(topic="本地演示：赛博城市的猫", scene_count=2)
    await repository.create(project)

    pipeline = build_pipeline(settings, repository=repository, bus=EventBus())
    done = await pipeline.run(project)
    print("status:", done.status.value)
    if done.error:
        print("error:", done.error)
        return 1
    print("output:", done.output_url)
    target = Path(settings.LOCAL_STORAGE_DIR) / Path(done.output_url).name
    print("file:", target, target.stat().st_size if target.exists() else "MISSING")
    return 0 if target.exists() and target.stat().st_size > 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
