"""Worker 集成测试：幂等、取消与过期清理。"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.core.exceptions import NotFoundError
from app.core.pipeline import VideoPipeline
from app.domain.models import TaskStatus
from app.infra.bus import EventBus
from app.infra.db import InMemoryVideoProjectRepository
from app.services.audio import AudioService
from app.services.image import ImageService
from app.services.script import ScriptService
from app.services.subtitle import SubtitleService
from app.services.video import VideoService
from app.workers import tasks
from tests.conftest import (
    FakeImageProvider,
    FakeLLMProvider,
    FakeTTSProvider,
    FakeVideoProvider,
    StubComposeService,
    build_stub_pipeline,
)


async def test_execute_unknown_project_raises(
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
) -> None:
    with pytest.raises(NotFoundError):
        await tasks.execute("missing", settings=settings, repository=repository, bus=bus)


async def test_execute_skips_terminal_project(
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
    make_project: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = make_project(status=TaskStatus.COMPLETED)
    await repository.create(project)

    def fail_build(*_: Any, **__: Any) -> None:
        raise AssertionError("终态项目不应重新构建 pipeline")

    monkeypatch.setattr(tasks, "build_pipeline", fail_build)

    result = await tasks.execute(project.id, settings=settings, repository=repository, bus=bus)

    assert result == "completed"


async def test_execute_runs_pipeline_and_persists(
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
    make_project: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = make_project(scene_count=2)
    await repository.create(project)

    def fake_build(_settings: Any = None, *, repository: Any = None, bus: Any = None) -> VideoPipeline:
        return build_stub_pipeline(repository, bus, settings)

    monkeypatch.setattr(tasks, "build_pipeline", fake_build)

    result = await tasks.execute(project.id, settings=settings, repository=repository, bus=bus)

    assert result == "completed"
    stored = await repository.get(project.id)
    assert stored is not None
    assert stored.status == TaskStatus.COMPLETED
    assert stored.output_url == f"/media/{project.id}.mp4"


async def test_pipeline_stops_when_cancel_signal_arrives(
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
    make_project: Any,
) -> None:
    project = make_project(scene_count=2)
    await repository.create(project)
    cancelled = {"flag": False}

    def mark_cancelled() -> None:
        cancelled["flag"] = True

    async def should_stop(_: Any) -> bool:
        return cancelled["flag"]

    pipeline = VideoPipeline(
        script=ScriptService(FakeLLMProvider()),
        image=ImageService(FakeImageProvider(on_call=mark_cancelled), max_parallel=1),
        video=VideoService(FakeVideoProvider(), max_parallel=1),
        audio=AudioService(FakeTTSProvider()),
        compose=StubComposeService(settings.LOCAL_STORAGE_DIR),  # type: ignore[arg-type]
        bus=bus,
        subtitle=SubtitleService(settings.LOCAL_STORAGE_DIR),
        should_stop=should_stop,
        on_project_updated=repository.save,
    )

    result = await pipeline.run(project)

    assert result.status == TaskStatus.CANCELLED
    assert result.output_url is None


def test_cleanup_expired_removes_old_files(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    storage = Path(settings.LOCAL_STORAGE_DIR)
    storage.mkdir(parents=True, exist_ok=True)

    old = storage / "old.mp4"
    old.write_bytes(b"x")
    stale = time.time() - 10 * 86400
    os.utime(old, (stale, stale))
    fresh = storage / "fresh.mp4"
    fresh.write_bytes(b"x")

    removed = tasks.cleanup_expired(retention_days=7)

    assert removed == 1
    assert not old.exists()
    assert fresh.exists()


def test_cleanup_expired_handles_missing_dir(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)

    assert tasks.cleanup_expired(retention_days=1) == 0
