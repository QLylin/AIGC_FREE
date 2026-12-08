"""路由层接线测试：确认 API 真的用了注入的护栏后端。

前面测的是「Redis 组件本身对不对」，这里测「路由有没有把它接上去」。
两者缺一：组件全绿但路由还在用内存单例，多副本部署照样超发。
做法是启动两个 AsyncClient 当两个副本，共享同一个 fakeredis server 与仓储。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import fakeredis
import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient

from app.api import deps
from app.api.guards import Guards, get_guards
from app.api.idempotency import IDEMPOTENCY_HEADER
from app.api.routes import app
from app.config import Settings
from app.infra.bus import EventBus
from app.infra.db import InMemoryVideoProjectRepository

KEY = "wiring-key"


def make_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "API_KEYS": KEY,
        "RATE_LIMIT_CREATE_PER_MINUTE": 1,
        "RATE_LIMIT_PER_MINUTE": 100,
        "DAILY_PROJECT_QUOTA_PER_KEY": 50,
        "DAILY_PROJECT_QUOTA": 100,
        "DAILY_VIDEO_SEGMENTS_PER_KEY": 50,
        "DAILY_VIDEO_SEGMENTS": 100,
        "MAX_CONCURRENT_PROJECTS": 10,
        "MAX_CONCURRENT_PROJECTS_PER_KEY": 10,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


@asynccontextmanager
async def replica(
    guards: Guards,
    settings: Settings,
    repository: InMemoryVideoProjectRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    """一个「副本」：独立的路由依赖覆盖，共享仓储与 Redis server。"""
    from app.workers import tasks

    # 后台流水线换成空实现，避免真的跑生成（测试只关心护栏）
    monkeypatch.setattr(tasks, "run_pipeline_inprocess", lambda *a, **k: "completed")

    app.dependency_overrides[deps.get_repository] = lambda: repository
    app.dependency_overrides[deps.get_bus] = lambda: EventBus()
    app.dependency_overrides[deps.get_settings_dep] = lambda: settings
    app.dependency_overrides[get_guards] = lambda: guards
    try:
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        async with client as opened:
            yield opened
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
async def shared_server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


def _guards(server: fakeredis.FakeServer) -> Guards:
    client = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    return Guards(backend="redis", redis_client=client, prefix="aigc:wiring")


async def test_create_rate_limit_is_shared_between_replicas(
    shared_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(RATE_LIMIT_CREATE_PER_MINUTE=1)
    repository = InMemoryVideoProjectRepository()
    headers = {"X-API-Key": KEY}

    async with replica(_guards(shared_server), settings, repository, monkeypatch) as a:
        first = await a.post("/api/v1/videos", json={"topic": "t1", "scene_count": 1}, headers=headers)
    assert first.status_code == 202

    # 换一个副本、同一个身份：额度已经被上面用掉了
    async with replica(_guards(shared_server), settings, repository, monkeypatch) as b:
        second = await b.post("/api/v1/videos", json={"topic": "t2", "scene_count": 1}, headers=headers)

    assert second.status_code == 429
    assert second.json()["code"] == "rate_limited"


async def test_video_segment_budget_is_shared_between_replicas(
    shared_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交时按 scene_count 预扣，跨副本必须看见同一份余额。"""
    settings = make_settings(
        RATE_LIMIT_CREATE_PER_MINUTE=100,
        DAILY_VIDEO_SEGMENTS_PER_KEY=3,
    )
    repository = InMemoryVideoProjectRepository()
    headers = {"X-API-Key": KEY}

    async with replica(_guards(shared_server), settings, repository, monkeypatch) as a:
        ok = await a.post("/api/v1/videos", json={"topic": "t1", "scene_count": 2}, headers=headers)
    assert ok.status_code == 202

    async with replica(_guards(shared_server), settings, repository, monkeypatch) as b:
        blocked = await b.post(
            "/api/v1/videos", json={"topic": "t2", "scene_count": 2}, headers=headers
        )

    assert blocked.status_code == 429
    assert "剩余 1 段" in blocked.json()["message"]


async def test_idempotency_replay_works_across_replicas(
    shared_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """客户端重试打到另一个副本时，必须返回原任务而不是再跑一遍。"""
    settings = make_settings(RATE_LIMIT_CREATE_PER_MINUTE=100)
    repository = InMemoryVideoProjectRepository()
    headers = {"X-API-Key": KEY, IDEMPOTENCY_HEADER: "same-key"}
    payload = {"topic": "幂等主题", "scene_count": 1}

    async with replica(_guards(shared_server), settings, repository, monkeypatch) as a:
        created = await a.post("/api/v1/videos", json=payload, headers=headers)
    assert created.status_code == 202
    project_id = created.json()["id"]

    async with replica(_guards(shared_server), settings, repository, monkeypatch) as b:
        replayed = await b.post("/api/v1/videos", json=payload, headers=headers)

    assert replayed.status_code == 200, "重放应返回 200 而不是新建 202"
    assert replayed.json()["id"] == project_id
    _, total = await repository.list(limit=10, offset=0, owner_id=None)
    assert total == 1, "重放不能多建一个任务"


async def test_idempotency_conflict_returns_409_across_replicas(
    shared_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(RATE_LIMIT_CREATE_PER_MINUTE=100)
    repository = InMemoryVideoProjectRepository()
    headers = {"X-API-Key": KEY, IDEMPOTENCY_HEADER: "conflict-key"}

    async with replica(_guards(shared_server), settings, repository, monkeypatch) as a:
        await a.post("/api/v1/videos", json={"topic": "原始主题", "scene_count": 1}, headers=headers)

    async with replica(_guards(shared_server), settings, repository, monkeypatch) as b:
        conflict = await b.post(
            "/api/v1/videos", json={"topic": "换了主题", "scene_count": 1}, headers=headers
        )

    assert conflict.status_code == 409
    assert conflict.json()["code"] == "conflict"
