"""长生命周期资源必须复用：连接池不能按任务重建。

celery 模式下 `execute()` 每个任务都会调 `build_repository()` / `build_bus()`。
如果这两个函数每次返回新实例，一个 worker 跑 N 个任务就会留下 N 个
数据库连接池与 N 个 Redis 连接池，最终 max_connections / maxclients 被打满，
表现成「任务莫名超时」而不是明显的连接错误——排查成本极高。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.config import Settings
from app.infra.bus import EventBus
from app.infra.db import (
    InMemoryVideoProjectRepository,
    build_repository,
    reset_repository_cache,
)
from app.infra.redis_bus import RedisEventBus
from app.workers.tasks import build_bus, reset_bus_cache


@pytest.fixture(autouse=True)
def _clean_caches() -> Iterator[None]:
    reset_repository_cache()
    reset_bus_cache()
    yield
    reset_repository_cache()
    reset_bus_cache()


def _db_settings(url: str = "postgresql+asyncpg://u:p@localhost:5432/aigc") -> Settings:
    return Settings(REPOSITORY="db", DATABASE_URL=url)


def test_db_repository_is_reused_for_same_url() -> None:
    settings = _db_settings()

    assert build_repository(settings) is build_repository(settings)


def test_db_repository_is_per_url() -> None:
    first = build_repository(_db_settings("postgresql+asyncpg://u:p@localhost:5432/a"))
    second = build_repository(_db_settings("postgresql+asyncpg://u:p@localhost:5432/b"))

    assert first is not second


def test_repository_cache_can_be_reset() -> None:
    settings = _db_settings()
    before = build_repository(settings)

    reset_repository_cache()

    assert build_repository(settings) is not before


def test_memory_repository_is_never_cached() -> None:
    """内存仓储只是一个 dict，缓存会把不同调用方/用例的数据串在一起。"""
    settings = Settings(REPOSITORY="memory")

    first = build_repository(settings)
    second = build_repository(settings)

    assert isinstance(first, InMemoryVideoProjectRepository)
    assert first is not second


def test_redis_bus_is_reused_for_same_url() -> None:
    settings = Settings(EVENT_BUS="redis", REDIS_URL="redis://localhost:6379/0")

    first = build_bus(settings)

    assert isinstance(first, RedisEventBus)
    assert first is build_bus(settings)


def test_redis_bus_is_per_url() -> None:
    first = build_bus(Settings(EVENT_BUS="redis", REDIS_URL="redis://localhost:6379/1"))
    second = build_bus(Settings(EVENT_BUS="redis", REDIS_URL="redis://localhost:6379/2"))

    assert first is not second


def test_memory_bus_is_never_cached() -> None:
    settings = Settings(EVENT_BUS="memory")

    first = build_bus(settings)

    assert isinstance(first, EventBus)
    assert first is not build_bus(settings)
