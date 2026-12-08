"""共享夹具：假 Provider、临时存储、内存仓储、事件总线与异步 HTTP 客户端。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.api import deps
from app.api.routes import app
from app.config import Settings
from app.core.exceptions import ProviderTransientError
from app.core.pipeline import VideoPipeline
from app.domain.models import Scene, TaskStatus, VideoProject
from app.infra.bus import EventBus
from app.infra.db import InMemoryVideoProjectRepository
from app.providers.base import (
    GenerationResult,
    ImageProvider,
    LLMProvider,
    TTSProvider,
    VideoProvider,
)
from app.services.audio import AudioService
from app.services.image import ImageService
from app.services.script import ScriptService
from app.services.subtitle import SubtitleService
from app.services.video import VideoService


class FakeLLMProvider(LLMProvider):
    def __init__(self, scenes: list[dict[str, Any]] | None = None) -> None:
        self.scenes = scenes
        self.calls = 0

    async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict[str, Any]]:
        self.calls += 1
        if self.scenes is not None:
            return self.scenes
        return [
            {
                "narration": f"{topic} 第 {index} 幕",
                "image_prompt": f"{topic} shot {index}",
                "motion_prompt": "slow dolly in",
                "duration_seconds": 5.0,
            }
            for index in range(1, scene_count + 1)
        ]


class _FastRetryMixin:
    """测试里不要真的等待退避。"""

    async def with_retry(self, fn: Callable[[], Any], *, retries: int = 3, backoff: float = 1.0) -> Any:
        return await super().with_retry(fn, retries=retries, backoff=0.0)  # type: ignore[misc]


class FakeImageProvider(_FastRetryMixin, ImageProvider):
    def __init__(self, *, fail_times: int = 0, on_call: Callable[[], None] | None = None) -> None:
        self.fail_times = fail_times
        self.on_call = on_call
        self.prompts: list[str] = []
        self.refs: list[str | None] = []
        self.sizes: list[str | None] = []

    async def text_to_image(
        self,
        prompt: str,
        *,
        style: str,
        seed: int | None = None,
        ref_image: str | None = None,
        size: str | None = None,
    ) -> GenerationResult:
        if self.on_call is not None:
            self.on_call()
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ProviderTransientError("生图服务限流")
        self.prompts.append(prompt)
        self.refs.append(ref_image)
        self.sizes.append(size)
        return GenerationResult(url=f"/media/img-{len(self.prompts)}.png", meta={"seed": seed})


class FakeVideoProvider(_FastRetryMixin, VideoProvider):
    def __init__(self, *, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls: list[str] = []

    async def image_to_video(
        self,
        image_url: str,
        motion_prompt: str,
        *,
        seconds: float,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ProviderTransientError("生视频服务限流")
        self.calls.append(image_url)
        return GenerationResult(url=f"/media/clip-{len(self.calls)}.mp4", meta={"seconds": seconds})

    async def text_to_video(
        self,
        prompt: str,
        *,
        seconds: float | None = None,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        self.calls.append(prompt)
        return GenerationResult(url=f"/media/t2v-{len(self.calls)}.mp4", meta={"seconds": seconds})


class FakeTTSProvider(_FastRetryMixin, TTSProvider):
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
        self.texts.append(text)
        return GenerationResult(url=f"/media/tts-{len(self.texts)}.mp3", meta={"voice": voice})


class StubComposeService:
    """不依赖 ffmpeg 的合成替身：写出占位成片并返回媒体 URL。"""

    def __init__(self, storage_dir: str | Path, *, media_prefix: str = "/media") -> None:
        self.storage_dir = Path(storage_dir)
        self.media_prefix = media_prefix.rstrip("/")
        self.calls: list[str] = []

    async def compose(self, project: VideoProject, *, srt_path: Path | None = None) -> str:
        self.calls.append(project.id)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        (self.storage_dir / f"{project.id}.mp4").write_bytes(b"fake-video")
        return f"{self.media_prefix}/{project.id}.mp4"


@pytest.fixture(autouse=True)
async def _reset_guards() -> AsyncIterator[None]:
    """限流、并发闸门、日配额、段数预算与幂等都是单例，跨用例会累积。

    漏掉任何一个都会让测试彼此污染：比如前面用例提交了 6 次，
    后面的用例就会莫名其妙吃到「每分钟 6 次」的限流。

    这些状态现在可能在 Redis（fakeredis）里，所以清理也必须是异步的。
    `reset_guards()` 会顺带丢弃可能被 dependency_overrides 换上去的后端单例。
    """
    from app.api.guards import reset_guards
    from app.api.idempotency import idempotency_store
    from app.api.security import concurrency_gate, daily_quota, rate_limiter, video_budget

    registries = (rate_limiter, concurrency_gate, daily_quota, video_budget)

    async def _clear() -> None:
        for registry in registries:
            await registry.reset()
        await idempotency_store.reset()

    await reset_guards()
    await _clear()
    yield
    await _clear()
    await reset_guards()


@pytest.fixture(autouse=True)
def _reset_resource_caches() -> Iterator[None]:
    """引擎与 Redis 总线是按配置缓存的单例，用例之间必须清掉。

    否则前一个用例创建的连接池会带着它的 DATABASE_URL 一直留在缓存里，
    后一个用例改配置也不生效。
    """
    from app.infra.db import reset_repository_cache
    from app.workers.tasks import reset_bus_cache

    reset_repository_cache()
    reset_bus_cache()
    yield
    reset_repository_cache()
    reset_bus_cache()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    # API_KEYS 必须显式置空：Settings 会读 .env，本地一旦配了密钥，
    # 所有不带密钥的用例都会莫名 401。测试的鉴权行为只由用例自己决定。
    return Settings(
        API_KEYS="",
        LOCAL_STORAGE_DIR=str(tmp_path / "storage"),
        MEDIA_URL_PREFIX="/media",
        REPOSITORY="memory",
        EVENT_BUS="memory",
        QUEUE_BACKEND="memory",
        LLM_PROVIDER="stub",
        IMAGE_PROVIDER="stub",
        VIDEO_PROVIDER="stub",
        TTS_PROVIDER="stub",
        PROVIDER_RETRIES=2,
        PROVIDER_BACKOFF=0.0,
        OPENAI_API_KEY="test-key",
        KLING_ACCESS_KEY="test-ak",
        KLING_SECRET_KEY="test-secret-key-with-more-than-32-bytes",
        KLING_POLL_INTERVAL=0.0,
        KLING_TIMEOUT=5.0,
    )


@pytest.fixture
def repository() -> InMemoryVideoProjectRepository:
    return InMemoryVideoProjectRepository()


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


@pytest.fixture
def sample_scenes() -> list[Scene]:
    return [
        Scene(
            index=1,
            narration="夜色下的城市",
            image_prompt="cyber city at night",
            motion_prompt="slow dolly in",
            duration_seconds=4.0,
            image_url="/media/img-1.png",
            video_url="/media/clip-1.mp4",
            audio_url="/media/tts-1.mp3",
        ),
        Scene(
            index=2,
            narration="一只猫穿过霓虹",
            image_prompt="a cat walking through neon lights",
            motion_prompt="tracking shot",
            duration_seconds=6.0,
            image_url="/media/img-2.png",
            video_url="/media/clip-2.mp4",
            audio_url="/media/tts-2.mp3",
        ),
    ]


def build_stub_pipeline(
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
    settings: Settings,
    *,
    image: FakeImageProvider | None = None,
    video: FakeVideoProvider | None = None,
    storage: Any | None = None,
) -> VideoPipeline:
    return VideoPipeline(
        script=ScriptService(FakeLLMProvider()),
        image=ImageService(image or FakeImageProvider(), max_parallel=2),
        video=VideoService(video or FakeVideoProvider(), max_parallel=2),
        audio=AudioService(FakeTTSProvider(), voice=settings.EDGE_TTS_VOICE),
        compose=StubComposeService(settings.LOCAL_STORAGE_DIR, media_prefix=settings.MEDIA_URL_PREFIX),  # type: ignore[arg-type]
        bus=bus,
        subtitle=SubtitleService(settings.LOCAL_STORAGE_DIR),
        should_stop=lambda project: repository.is_cancelled(project.id),
        on_project_updated=repository.save,
        storage=storage,
        storage_dir=settings.LOCAL_STORAGE_DIR,
    )


@pytest_asyncio.fixture
async def client(
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    """把仓储、事件总线与后台执行全部替换为测试替身。"""
    from app.workers import tasks

    original_repository = deps.get_repository
    original_bus = deps.get_bus
    original_settings = deps.get_settings_dep

    async def fake_execute(project_id: str, **_: Any) -> str:
        project = await repository.get(project_id)
        assert project is not None
        pipeline = build_stub_pipeline(repository, bus, settings)
        result = await pipeline.run(project)
        await repository.save(result)
        return result.status.value

    monkeypatch.setattr(tasks, "execute", fake_execute)

    app.dependency_overrides[original_repository] = lambda: repository
    app.dependency_overrides[original_bus] = lambda: bus
    app.dependency_overrides[original_settings] = lambda: settings

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client

    app.dependency_overrides.clear()


@pytest.fixture
def make_project() -> Callable[..., VideoProject]:
    def factory(**kwargs: Any) -> VideoProject:
        defaults: dict[str, Any] = {
            "topic": "一只猫在赛博城市里漫步",
            "style": "cinematic",
            "scene_count": 2,
            "status": TaskStatus.PENDING,
        }
        defaults.update(kwargs)
        return VideoProject(**defaults)

    return factory
