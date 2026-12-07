"""兜底能力测试：重试、超时、连接池与降级。

覆盖的是「出故障时系统怎么表现」，正常路径测试覆盖不到这些分支：
- 重试次数被服务层放大（3×3）
- 没有单次超时，第三方流挂死拖到 Celery 硬超时
- 数据库/Redis 无连接超时，一次网络抖动让任务永久卡住
- 进度事件发布失败把已付费的任务整体判失败
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.api.routes import _DONE, _pump_events, _terminal_snapshot
from app.config import Settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.domain.models import Scene, TaskStatus, VideoProject
from app.infra.db import build_engine_kwargs
from app.infra.redis_bus import RedisEventBus
from app.providers.base import RetryMixin
from app.providers.tts.edge_provider import EdgeTTSProvider
from app.providers.video.kling_provider import KlingVideoProvider
from app.services.image import ImageService


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "LOCAL_STORAGE_DIR": "./storage",
        "MEDIA_URL_PREFIX": "/media",
        "PROVIDER_RETRIES": 2,
        "PROVIDER_BACKOFF": 0.0,
        "PROVIDER_MAX_BACKOFF": 30.0,
        "EDGE_TTS_TIMEOUT": 5.0,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


class _Retrier(RetryMixin):
    pass


# ---------------------------------------------------------------- 重试语义

async def test_retry_succeeds_after_transient_failures() -> None:
    calls = {"n": 0}

    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise ProviderTransientError("暂时失败")
        return "ok"

    assert await _Retrier().with_retry(flaky, retries=3, backoff=0) == "ok"
    assert calls["n"] == 3


async def test_non_retryable_error_is_not_retried() -> None:
    calls = {"n": 0}

    async def unauthorized() -> str:
        calls["n"] += 1
        raise ProviderError("401 鉴权失败")

    with pytest.raises(ProviderError):
        await _Retrier().with_retry(unauthorized, retries=5, backoff=0)

    assert calls["n"] == 1, "不可重试错误必须立刻抛出，不能浪费 5 次重试"


async def test_attempt_timeout_is_converted_to_transient_error() -> None:
    async def hang() -> None:
        await asyncio.sleep(5)

    with pytest.raises(ProviderTransientError) as excinfo:
        await _Retrier().with_retry(hang, retries=2, backoff=0, timeout=0.01)

    assert "超时" in excinfo.value.message


async def test_backoff_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def always_fail() -> None:
        raise ProviderTransientError("失败")

    with pytest.raises(ProviderTransientError):
        await _Retrier().with_retry(always_fail, retries=4, backoff=100, max_backoff=1)

    assert delays == [1, 1, 1], "退避必须被 max_backoff 截断，否则等待会指数爆炸"


# ---------------------------------------------------------------- 重试不能叠加

async def test_image_service_does_not_multiply_retries() -> None:
    """服务层再包一层 with_retry 会让 3 次变成 9 次，成本与耗时都翻倍。"""

    class FailingProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def text_to_image(self, *_: Any, **__: Any) -> Any:
            self.calls += 1
            raise ProviderTransientError("厂商 502")

    provider = FailingProvider()
    service = ImageService(provider, max_parallel=1)  # type: ignore[arg-type]
    scene = Scene(
        index=1,
        narration="",
        image_prompt="p",
        motion_prompt="m",
        duration_seconds=5.0,
    )

    with pytest.raises(ProviderTransientError):
        await service.generate_all("proj", [scene], style="cinematic")

    assert provider.calls == 1, "服务层不应重复调用，重试只属于 Provider 层"


# ---------------------------------------------------------------- 厂商超时

async def test_kling_uses_its_own_timeout() -> None:
    settings = _settings(
        KLING_ACCESS_KEY="a" * 32,
        KLING_SECRET_KEY="b" * 32,
        KLING_TIMEOUT=123.0,
        OPENAI_TIMEOUT=7.0,
    )
    provider = KlingVideoProvider(settings)
    try:
        assert provider.client.timeout.read == 123.0, "Kling 不能误用 OpenAI 的超时"
    finally:
        await provider.aclose()


async def test_edge_tts_enforces_timeout(tmp_path: Path) -> None:
    class HangingCommunicate:
        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        def stream(self):
            async def gen():
                await asyncio.sleep(5)
                yield {"type": "audio", "data": b"x"}

            return gen()

    settings = _settings(
        LOCAL_STORAGE_DIR=str(tmp_path),
        EDGE_TTS_TIMEOUT=0.05,
        PROVIDER_RETRIES=1,
        PROVIDER_BACKOFF=0.0,
    )
    provider = EdgeTTSProvider(settings, communicate_factory=HangingCommunicate)

    with pytest.raises(ProviderError):
        await asyncio.wait_for(provider.synthesize("你好", voice="v"), timeout=2)


# ---------------------------------------------------------------- 数据库

def test_postgres_engine_has_pool_and_timeouts() -> None:
    settings = _settings(
        DB_CONNECT_TIMEOUT=3.0,
        DB_COMMAND_TIMEOUT=9.0,
        DB_POOL_SIZE=7,
        DB_MAX_OVERFLOW=3,
        DB_POOL_PRE_PING=True,
    )

    kwargs = build_engine_kwargs("postgresql+asyncpg://u:p@h:5432/d", settings)

    assert kwargs["pool_pre_ping"] is True
    assert kwargs["pool_size"] == 7
    assert kwargs["max_overflow"] == 3
    assert kwargs["connect_args"] == {"timeout": 3.0, "command_timeout": 9.0}


def test_sqlite_engine_skips_postgres_only_options() -> None:
    kwargs = build_engine_kwargs("sqlite+aiosqlite:///tmp.db", _settings())

    assert "pool_size" not in kwargs
    assert "connect_args" not in kwargs


# ---------------------------------------------------------------- Redis

async def test_redis_client_has_socket_timeouts() -> None:
    settings = _settings(REDIS_SOCKET_TIMEOUT=2.0, REDIS_CONNECT_TIMEOUT=1.0)
    bus = RedisEventBus("redis://localhost:6379/0", settings=settings)

    kwargs = bus.client.connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] == 2.0
    assert kwargs["socket_connect_timeout"] == 1.0
    await bus.aclose()


async def test_publish_failure_degrades_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """进度事件丢了不该让一个已付过费的生成任务失败。"""

    class DownRedis:
        def __init__(self) -> None:
            self.calls = 0

        async def publish(self, *_: Any, **__: Any) -> None:
            self.calls += 1
            raise RedisConnectionError("redis down")

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    bus = RedisEventBus("redis://x", settings=_settings(REDIS_PUBLISH_RETRIES=2))
    fake = DownRedis()
    bus._client = fake  # type: ignore[assignment]

    await bus.publish(project_id="p1", status="rendering", stage="video", progress=0.5)

    assert fake.calls == 2, "应重试 REDIS_PUBLISH_RETRIES 次后放弃，而不是直接抛错"


# ---------------------------------------------------------------- SSE

async def test_pump_events_surfaces_error_as_done() -> None:
    async def broken():
        yield {"status": "scripting"}
        raise RuntimeError("订阅断了")

    queue: asyncio.Queue[Any] = asyncio.Queue()
    await _pump_events(broken(), queue)

    assert queue.get_nowait() == {"status": "scripting"}
    assert queue.get_nowait() is _DONE


def test_terminal_snapshot_marks_failure() -> None:
    project = VideoProject(topic="t", scene_count=1)
    project.status = TaskStatus.FAILED
    project.error = "厂商超时"

    snapshot = _terminal_snapshot(project)

    assert snapshot["status"] == "failed"
    assert snapshot["stage"] == "error"
    assert snapshot["progress"] == 0.0
    assert snapshot["message"] == "厂商超时"
