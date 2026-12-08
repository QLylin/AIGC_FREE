"""Worker：Provider 工厂、幂等执行与取消感知。"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path

from app.config import Settings, get_settings
from app.core.exceptions import NotFoundError
from app.core.pipeline import VideoPipeline
from app.domain.models import TaskStatus
from app.infra.bus import EventBus
from app.infra.db import ProjectRepository, build_repository
from app.infra.metrics import metrics
from app.infra.redis_bus import RedisEventBus
from app.infra.storage import build_storage
from app.providers.base import ImageProvider, LLMProvider, TTSProvider, VideoProvider
from app.providers.stub import (
    StubImageProvider,
    StubLLMProvider,
    StubTTSProvider,
    StubVideoProvider,
)
from app.services.ai_label import AiLabelOptions
from app.services.audio import AudioService
from app.services.compose import ComposeService
from app.services.image import ImageService
from app.services.media_probe import derive_ffprobe
from app.services.script import ScriptService
from app.services.subtitle import SubtitleService
from app.services.video import VideoService
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED})
EventBusLike = EventBus | RedisEventBus
_inflight: set[str] = set()
_inflight_lock = threading.Lock()

# 进程级并发闸门。
#
# 不能用 asyncio.Semaphore：memory 模式下每个任务由 run_pipeline_inprocess 在
# 独立线程的独立事件循环里跑，跨事件循环共享 asyncio 原语会直接抛
# "attached to a different loop"。而 ImageService/VideoService 的信号量是
# 实例级的，每次 build_pipeline 都新建——只约束单个项目内的分镜并发，
# 多个项目同时跑时总并发会线性叠加，MAX_PARALLEL_SCENES 形同虚设。
#
# threading.BoundedSemaphore 是跨线程安全的，用来卡住「同时在跑的任务数」，
# 这才是真正决定花钱速度的那个量。
_project_gate: threading.BoundedSemaphore | None = None
_project_gate_size = 0
_project_gate_lock = threading.Lock()


def _get_project_gate(settings: Settings) -> threading.BoundedSemaphore | None:
    global _project_gate, _project_gate_size
    limit = settings.MAX_CONCURRENT_PROJECTS
    if limit <= 0:
        return None
    with _project_gate_lock:
        if _project_gate is None or _project_gate_size != limit:
            _project_gate = threading.BoundedSemaphore(limit)
            _project_gate_size = limit
        return _project_gate


def reset_project_gate() -> None:
    """测试用：清掉闸门与在跑集合，避免用例之间互相污染。"""
    global _project_gate, _project_gate_size
    with _project_gate_lock:
        _project_gate = None
        _project_gate_size = 0
    with _inflight_lock:
        _inflight.clear()


def build_llm(settings: Settings) -> LLMProvider:
    if settings.LLM_PROVIDER == "siliconflow":
        from app.providers.llm.siliconflow_provider import SiliconFlowLLMProvider

        return SiliconFlowLLMProvider(settings)
    if settings.LLM_PROVIDER == "openai":
        from app.providers.llm.openai_provider import OpenAILLMProvider

        return OpenAILLMProvider(settings)
    if settings.LLM_PROVIDER == "demo":
        from app.providers.demo import DemoLLMProvider

        return DemoLLMProvider(settings)
    return StubLLMProvider()


def build_image(settings: Settings) -> ImageProvider:
    if settings.IMAGE_PROVIDER == "siliconflow":
        from app.providers.image.siliconflow_provider import SiliconFlowImageProvider

        return SiliconFlowImageProvider(settings)
    if settings.IMAGE_PROVIDER == "openai":
        from app.providers.image.openai_provider import OpenAIImageProvider

        return OpenAIImageProvider(settings)
    if settings.IMAGE_PROVIDER == "demo":
        from app.providers.demo import DemoImageProvider

        return DemoImageProvider(settings)
    return StubImageProvider()


def build_video(settings: Settings) -> VideoProvider:
    # 硅基流动同时支持文生视频与图生视频，直接按 VIDEO_PROVIDER 选择即可，
    # 不受 VIDEO_MODE 影响。
    if settings.VIDEO_PROVIDER == "siliconflow":
        from app.providers.video.siliconflow_provider import SiliconFlowVideoProvider

        return SiliconFlowVideoProvider(settings)
    # text2video 模式要求 Provider 支持文生视频；若显式指定 demo/stub 则尊重配置，
    # 否则从默认的图生视频厂商切换到通用文生视频 Provider，避免模式与厂商不匹配。
    if settings.VIDEO_MODE == "text2video" and settings.VIDEO_PROVIDER not in ("demo", "stub", "text2video"):
        from app.providers.video.text2video_provider import TextToVideoProvider

        return TextToVideoProvider(settings)
    if settings.VIDEO_PROVIDER == "text2video":
        from app.providers.video.text2video_provider import TextToVideoProvider

        return TextToVideoProvider(settings)
    if settings.VIDEO_PROVIDER == "kling":
        from app.providers.video.kling_provider import KlingVideoProvider

        return KlingVideoProvider(settings)
    if settings.VIDEO_PROVIDER == "demo":
        from app.providers.demo import DemoVideoProvider

        return DemoVideoProvider(settings)
    return StubVideoProvider()


def build_tts(settings: Settings) -> TTSProvider:
    if settings.TTS_PROVIDER == "siliconflow":
        from app.providers.tts.siliconflow_provider import SiliconFlowTTSProvider

        return SiliconFlowTTSProvider(settings)
    if settings.TTS_PROVIDER == "edge":
        from app.providers.tts.edge_provider import EdgeTTSProvider

        return EdgeTTSProvider(settings)
    if settings.TTS_PROVIDER == "demo":
        from app.providers.demo import DemoTTSProvider

        return DemoTTSProvider(settings)
    return StubTTSProvider()


_bus_cache: dict[str, EventBusLike] = {}
_bus_lock = threading.Lock()


def build_bus(settings: Settings) -> EventBusLike:
    """redis 模式复用同一个总线实例。

    `RedisEventBus` 惰性创建 redis 连接池，而 celery 模式下每个任务都会走到
    `execute()` → `build_bus()`。每次新建就是每个任务一个连接池，靠 GC 回收，
    任务密集时 Redis 的 `maxclients` 会先被打满。
    """
    if settings.EVENT_BUS != "redis":
        # memory 总线是进程内的，缓存无意义；调用方（API 层）本来就有单例
        return EventBus()
    with _bus_lock:
        bus = _bus_cache.get(settings.REDIS_URL)
        if bus is None:
            bus = RedisEventBus(settings.REDIS_URL, settings=settings)
            _bus_cache[settings.REDIS_URL] = bus
        return bus


def reset_bus_cache() -> None:
    """测试用：清掉缓存的 redis 总线。"""
    with _bus_lock:
        _bus_cache.clear()


def build_pipeline(
    settings: Settings | None = None,
    *,
    repository: ProjectRepository | None = None,
    bus: EventBusLike | None = None,
) -> VideoPipeline:
    """Provider 工厂：按配置选择真实或桩实现，pipeline 结构不变。"""
    settings = settings or get_settings()
    repository = repository or build_repository(settings)
    bus = bus or build_bus(settings)
    return VideoPipeline(
        script=ScriptService(build_llm(settings)),
        image=ImageService(
            build_image(settings),
            max_parallel=settings.MAX_PARALLEL_SCENES,
            aspect_size_enabled=settings.IMAGE_SIZE_FROM_ASPECT,
        ),
        video=VideoService(build_video(settings), max_parallel=2),
        audio=AudioService(
            build_tts(settings),
            voice=settings.EDGE_TTS_VOICE,
            storage_dir=settings.LOCAL_STORAGE_DIR,
            media_prefix=settings.MEDIA_URL_PREFIX,
            ffprobe_binary=derive_ffprobe(settings.FFMPEG_BINARY),
        ),
        compose=ComposeService(
            settings.LOCAL_STORAGE_DIR,
            media_prefix=settings.MEDIA_URL_PREFIX,
            ffmpeg_binary=settings.FFMPEG_BINARY,
            ffmpeg_timeout=settings.FFMPEG_TIMEOUT,
            ai_label=(
                AiLabelOptions(
                    text=settings.AI_LABEL_TEXT,
                    font_size=settings.AI_LABEL_FONT_SIZE,
                    seconds=settings.AI_LABEL_SECONDS,
                    font_file=settings.AI_LABEL_FONT_FILE,
                )
                if settings.AI_LABEL_ENABLED
                else None
            ),
            provider_name=settings.AI_LABEL_PROVIDER_NAME,
            bgm_path=settings.BGM_PATH or None,
            bgm_volume=settings.BGM_VOLUME,
        ),
        bus=bus,
        subtitle=SubtitleService(settings.LOCAL_STORAGE_DIR),
        should_stop=lambda project: repository.is_cancelled(project.id),
        on_project_updated=repository.save,
        video_mode=settings.VIDEO_MODE,
        # 本地模式是透明包装，s3 模式才会真正上传；两者都不改流程结构
        storage=build_storage(settings),
        storage_dir=settings.LOCAL_STORAGE_DIR,
    )


async def execute(
    project_id: str,
    *,
    settings: Settings | None = None,
    repository: ProjectRepository | None = None,
    bus: EventBusLike | None = None,
) -> str:
    """执行一次完整流水线；重复投递与终态项目直接返回，保证幂等。"""
    settings = settings or get_settings()
    repository = repository or build_repository(settings)
    bus = bus or build_bus(settings)

    project = await repository.get(project_id)
    if project is None:
        raise NotFoundError(f"unknown project: {project_id}")
    if project.status in TERMINAL_STATUSES:
        logger.info("project %s already terminal: %s", project_id, project.status.value)
        return project.status.value

    with _inflight_lock:
        if project_id in _inflight:
            logger.info("project %s already running, skip duplicate delivery", project_id)
            return project.status.value
        _inflight.add(project_id)
        metrics.set("aigc_tasks_inflight", float(len(_inflight)))

    # 闸门在事件循环里等待，但用线程信号量实现，跨线程/跨循环都安全。
    gate = _get_project_gate(settings)
    if gate is not None:
        await asyncio.to_thread(gate.acquire)

    try:
        pipeline = build_pipeline(settings, repository=repository, bus=bus)
        result = await pipeline.run(project)
        await repository.save(result)
        metrics.inc("aigc_task_total", {"status": result.status.value})
        return result.status.value
    except Exception:
        # 流水线内部已把异常转成 FAILED 并落库；能走到这里的是更外层的意外
        metrics.inc("aigc_task_total", {"status": "error"})
        raise
    finally:
        if gate is not None:
            gate.release()
        with _inflight_lock:
            _inflight.discard(project_id)
            metrics.set("aigc_tasks_inflight", float(len(_inflight)))


def run_pipeline_inprocess(
    project_id: str,
    *,
    settings: Settings | None = None,
    repository: ProjectRepository | None = None,
    bus: EventBusLike | None = None,
) -> str:
    """FastAPI BackgroundTasks 用：在后台线程里跑一个独立事件循环。

    memory 模式下必须复用 API 层的仓储与事件总线单例，否则新建的内存仓储
    看不到刚创建的任务，事件也无法推送给 SSE 订阅者。
    """
    return asyncio.run(execute(project_id, settings=settings, repository=repository, bus=bus))


@celery_app.task(bind=True, name="pipeline.run")
def run_pipeline(self, project_id: str) -> str:
    return asyncio.run(execute(project_id))


@celery_app.task(name="pipeline.cleanup")
def cleanup_expired(retention_days: int | None = None) -> int:
    """删除超过保留期的成片、字幕与中间文件，返回删除数量。"""
    settings = get_settings()
    days = retention_days if retention_days is not None else settings.RETENTION_DAYS
    cutoff = time.time() - days * 86400
    root = Path(settings.LOCAL_STORAGE_DIR)
    if not root.is_dir():
        return 0

    removed = 0
    for path in root.iterdir():
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed
