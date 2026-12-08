"""鉴权、限流、归属隔离与并发闸门测试。

这些测试对应的都是真实资金风险：提交一个任务会触发几十次付费 AI 调用，
接口裸奔或限流失效都可能被一条脚本刷爆余额。
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import deps
from app.api.routes import app
from app.api.security import (
    ANONYMOUS_ID,
    ConcurrencyGate,
    Principal,
    RateLimiter,
    authenticate,
    concurrency_gate,
    ensure_owner,
    rate_limiter,
)
from app.config import Settings
from app.core.exceptions import NotFoundError, RateLimitError, UnauthorizedError
from app.infra.bus import EventBus
from app.infra.db import InMemoryVideoProjectRepository

KEY_A = "key-alice"
KEY_B = "key-bob"


def make_settings(**kwargs: object) -> Settings:
    base: dict[str, object] = {
        "API_KEYS": f"{KEY_A},{KEY_B}",
        "RATE_LIMIT_PER_MINUTE": 100,
        "RATE_LIMIT_CREATE_PER_MINUTE": 100,
        "MAX_CONCURRENT_PROJECTS": 5,
        "MAX_CONCURRENT_PROJECTS_PER_KEY": 5,
    }
    base.update(kwargs)
    return Settings(**base)  # type: ignore[arg-type]


# ---------------- authenticate ----------------


async def test_valid_key_returns_principal() -> None:
    principal = authenticate(KEY_A, make_settings())

    assert not principal.is_anonymous
    assert principal.id != KEY_A, "身份标识不能是明文密钥"
    assert len(principal.id) == 12


async def test_same_key_yields_stable_identity() -> None:
    settings = make_settings()
    assert authenticate(KEY_A, settings).id == authenticate(KEY_A, settings).id


async def test_different_keys_yield_different_identities() -> None:
    settings = make_settings()
    assert authenticate(KEY_A, settings).id != authenticate(KEY_B, settings).id


async def test_missing_key_is_rejected() -> None:
    with pytest.raises(UnauthorizedError):
        authenticate(None, make_settings())


async def test_wrong_key_is_rejected() -> None:
    with pytest.raises(UnauthorizedError):
        authenticate("key-mallory", make_settings())


async def test_empty_key_string_is_rejected() -> None:
    with pytest.raises(UnauthorizedError):
        authenticate("", make_settings())


async def test_key_prefix_is_not_accepted() -> None:
    """防止前缀匹配导致的越权。"""
    with pytest.raises(UnauthorizedError):
        authenticate(KEY_A[:-1], make_settings())


async def test_auth_disabled_allows_anonymous() -> None:
    principal = authenticate(None, make_settings(API_KEYS=""))

    assert principal.is_anonymous
    assert principal.id == ANONYMOUS_ID


async def test_auth_disabled_still_accepts_any_key_as_anonymous() -> None:
    """未配置 API_KEYS 时不校验，避免开发环境被自己挡在门外。"""
    principal = authenticate("whatever", make_settings(API_KEYS=""))
    assert principal.is_anonymous


# ---------------- RateLimiter ----------------


async def test_rate_limiter_allows_up_to_limit() -> None:
    limiter = RateLimiter()
    for _ in range(3):
        await limiter.check("create", "alice", 3)


async def test_rate_limiter_rejects_beyond_limit() -> None:
    limiter = RateLimiter()
    for _ in range(3):
        await limiter.check("create", "alice", 3)

    with pytest.raises(RateLimitError) as exc:
        await limiter.check("create", "alice", 3)

    assert exc.value.retry_after > 0
    assert exc.value.status_code == 429


async def test_rate_limiter_is_per_principal() -> None:
    limiter = RateLimiter()
    for _ in range(3):
        await limiter.check("create", "alice", 3)

    await limiter.check("create", "bob", 3)  # bob 不受影响


async def test_rate_limiter_is_per_scope() -> None:
    limiter = RateLimiter()
    for _ in range(3):
        await limiter.check("create", "alice", 3)

    await limiter.check("read", "alice", 3)  # 读接口独立计数


async def test_rate_limiter_zero_limit_disables() -> None:
    limiter = RateLimiter()
    for _ in range(100):
        await limiter.check("create", "alice", 0)


async def test_rate_limiter_window_slides(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter = RateLimiter()
    clock = {"now": 1000.0}
    monkeypatch.setattr("app.api.security.time.monotonic", lambda: clock["now"])

    for _ in range(2):
        await limiter.check("create", "alice", 2)
    with pytest.raises(RateLimitError):
        await limiter.check("create", "alice", 2)

    clock["now"] += 61.0
    await limiter.check("create", "alice", 2)  # 窗口滑过后恢复放行


# ---------------- ConcurrencyGate ----------------


async def test_gate_rejects_when_global_limit_reached() -> None:
    gate = ConcurrencyGate()
    settings = make_settings(MAX_CONCURRENT_PROJECTS=2, MAX_CONCURRENT_PROJECTS_PER_KEY=10)

    await gate.acquire("p1", "alice", settings)
    await gate.acquire("p2", "alice", settings)

    with pytest.raises(RateLimitError):
        await gate.acquire("p3", "alice", settings)


async def test_gate_rejects_when_per_key_limit_reached() -> None:
    gate = ConcurrencyGate()
    settings = make_settings(MAX_CONCURRENT_PROJECTS=10, MAX_CONCURRENT_PROJECTS_PER_KEY=1)

    await gate.acquire("p1", "alice", settings)

    with pytest.raises(RateLimitError) as exc:
        await gate.acquire("p2", "alice", settings)

    assert "任务在生成" in exc.value.message


async def test_gate_per_key_limit_does_not_block_other_principals() -> None:
    gate = ConcurrencyGate()
    settings = make_settings(MAX_CONCURRENT_PROJECTS=10, MAX_CONCURRENT_PROJECTS_PER_KEY=1)

    await gate.acquire("p1", "alice", settings)
    await gate.acquire("p2", "bob", settings)  # bob 仍可提交


async def test_gate_release_frees_slot() -> None:
    gate = ConcurrencyGate()
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=1)

    await gate.acquire("p1", "alice", settings)
    with pytest.raises(RateLimitError):
        await gate.acquire("p2", "alice", settings)

    await gate.release("p1", "alice")
    await gate.acquire("p2", "alice", settings)


async def test_gate_acquire_is_idempotent_for_same_project() -> None:
    gate = ConcurrencyGate()
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=1)

    await gate.acquire("p1", "alice", settings)
    await gate.acquire("p1", "alice", settings)  # 重复投递不应二次占用

    assert await gate.inflight() == 1


async def test_gate_release_unknown_project_is_safe() -> None:
    gate = ConcurrencyGate()
    await gate.release("never-acquired", "alice")
    assert await gate.inflight() == 0


async def test_gate_release_without_principal_clears_all() -> None:
    gate = ConcurrencyGate()
    settings = make_settings(MAX_CONCURRENT_PROJECTS=5, MAX_CONCURRENT_PROJECTS_PER_KEY=5)

    await gate.acquire("p1", "alice", settings)
    await gate.release("p1")

    assert await gate.inflight() == 0
    await gate.acquire("p2", "alice", settings)  # 单身份配额也已释放


# ---------------- ensure_owner ----------------


async def test_owner_match_passes() -> None:
    principal = Principal(id="alice", key_fingerprint="alice")
    ensure_owner("alice", principal)


async def test_owner_mismatch_raises_not_found() -> None:
    """越权必须返回 404 而非 403，避免确认「这个 id 存在」。"""
    principal = Principal(id="alice", key_fingerprint="alice")
    with pytest.raises(NotFoundError):
        ensure_owner("bob", principal)


async def test_legacy_project_without_owner_is_accessible() -> None:
    principal = Principal(id="alice", key_fingerprint="alice")
    ensure_owner(None, principal)


async def test_anonymous_principal_bypasses_owner_check() -> None:
    """未启用鉴权时保持本地开发体验。"""
    principal = Principal(id=ANONYMOUS_ID, key_fingerprint="-", is_anonymous=True)
    ensure_owner("someone-else", principal)


# ---------------- HTTP 层集成 ----------------


@pytest.fixture
def auth_client_factory(monkeypatch: pytest.MonkeyPatch):
    """构造一个启用鉴权的 API 客户端，仓储与总线用测试替身。"""
    from app.workers import tasks

    def factory(settings: Settings) -> AsyncClient:
        repository = InMemoryVideoProjectRepository()
        bus = EventBus()

        async def fake_execute(project_id: str, **_: object) -> str:
            return "completed"

        monkeypatch.setattr(tasks, "execute", fake_execute)
        monkeypatch.setattr(tasks, "run_pipeline_inprocess", lambda *a, **k: "completed")

        app.dependency_overrides[deps.get_repository] = lambda: repository
        app.dependency_overrides[deps.get_bus] = lambda: bus
        app.dependency_overrides[deps.get_settings_dep] = lambda: settings
        # 覆盖鉴权依赖：让所有请求都以上述密钥的身份进入，
        # 便于专注测试归属隔离与限流，而不是重复测密钥校验。
        app.dependency_overrides[deps.get_current_user] = lambda: authenticate(KEY_A, settings)
        # 事件流走独立的 SSE 鉴权通道（EventSource 无法带请求头），必须一并覆盖
        app.dependency_overrides[deps.get_current_user_sse] = lambda: authenticate(
            KEY_A, settings
        )
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    yield factory
    app.dependency_overrides.clear()


async def test_missing_key_header_returns_401() -> None:
    """不覆盖 get_current_user，走真实鉴权链路。"""
    settings = make_settings()
    repository = InMemoryVideoProjectRepository()
    bus = EventBus()

    app.dependency_overrides[deps.get_repository] = lambda: repository
    app.dependency_overrides[deps.get_bus] = lambda: bus
    app.dependency_overrides[deps.get_settings_dep] = lambda: settings
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/videos")
        assert response.status_code == 401
        assert response.json()["code"] == "unauthorized"
    finally:
        app.dependency_overrides.clear()


async def test_invalid_key_header_returns_401() -> None:
    settings = make_settings()
    repository = InMemoryVideoProjectRepository()
    bus = EventBus()

    app.dependency_overrides[deps.get_repository] = lambda: repository
    app.dependency_overrides[deps.get_bus] = lambda: bus
    app.dependency_overrides[deps.get_settings_dep] = lambda: settings
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/api/v1/videos", headers={"X-API-Key": "key-mallory"}
            )
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


async def test_valid_key_is_accepted() -> None:
    settings = make_settings()
    repository = InMemoryVideoProjectRepository()
    bus = EventBus()

    app.dependency_overrides[deps.get_repository] = lambda: repository
    app.dependency_overrides[deps.get_bus] = lambda: bus
    app.dependency_overrides[deps.get_settings_dep] = lambda: settings
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/videos", headers={"X-API-Key": KEY_A})
        assert response.status_code == 200
    finally:
        app.dependency_overrides.clear()


async def test_health_needs_no_key() -> None:
    """容器探针不该需要密钥。"""
    settings = make_settings()
    app.dependency_overrides[deps.get_settings_dep] = lambda: settings
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/health")
        assert response.status_code == 200
    finally:
        app.dependency_overrides.clear()


async def test_list_only_returns_own_projects(auth_client_factory) -> None:
    """归属隔离：A 的列表里不能出现 B 的任务。"""
    from app.domain.models import VideoProject

    settings = make_settings()
    client = auth_client_factory(settings)
    repository: InMemoryVideoProjectRepository = app.dependency_overrides[
        deps.get_repository
    ]()

    alice_id = authenticate(KEY_A, settings).id
    bob_id = authenticate(KEY_B, settings).id

    await repository.create(VideoProject(topic="alice 的任务", owner_id=alice_id))
    await repository.create(VideoProject(topic="bob 的任务", owner_id=bob_id))

    async with client:
        body = (await client.get("/api/v1/videos")).json()

    assert body["total"] == 1
    assert body["items"][0]["topic"] == "alice 的任务"


async def test_cross_owner_get_returns_404(auth_client_factory) -> None:
    from app.domain.models import VideoProject

    settings = make_settings()
    client = auth_client_factory(settings)
    repository: InMemoryVideoProjectRepository = app.dependency_overrides[
        deps.get_repository
    ]()

    bob_id = authenticate(KEY_B, settings).id
    bob_project = await repository.create(VideoProject(topic="bob 的任务", owner_id=bob_id))

    async with client:
        response = await client.get(f"/api/v1/videos/{bob_project.id}")

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


async def test_cross_owner_cancel_returns_404(auth_client_factory) -> None:
    from app.domain.models import VideoProject

    settings = make_settings()
    client = auth_client_factory(settings)
    repository: InMemoryVideoProjectRepository = app.dependency_overrides[
        deps.get_repository
    ]()

    bob_id = authenticate(KEY_B, settings).id
    bob_project = await repository.create(VideoProject(topic="bob 的任务", owner_id=bob_id))

    async with client:
        response = await client.post(f"/api/v1/videos/{bob_project.id}/cancel")

    assert response.status_code == 404
    assert (await repository.get(bob_project.id)).status.value == "pending", "不能被他人取消"


async def test_cross_owner_events_returns_404(auth_client_factory) -> None:
    from app.domain.models import VideoProject

    settings = make_settings()
    client = auth_client_factory(settings)
    repository: InMemoryVideoProjectRepository = app.dependency_overrides[
        deps.get_repository
    ]()

    bob_id = authenticate(KEY_B, settings).id
    bob_project = await repository.create(VideoProject(topic="bob 的任务", owner_id=bob_id))

    async with client:
        response = await client.get(f"/api/v1/videos/{bob_project.id}/events")

    assert response.status_code == 404


async def test_create_rate_limit_returns_429_with_retry_after(auth_client_factory) -> None:
    settings = make_settings(RATE_LIMIT_CREATE_PER_MINUTE=2)
    await rate_limiter.reset()
    client = auth_client_factory(settings)

    try:
        async with client:
            for _ in range(2):
                ok = await client.post("/api/v1/videos", json={"topic": "t", "scene_count": 1})
                assert ok.status_code == 202

            blocked = await client.post("/api/v1/videos", json={"topic": "t", "scene_count": 1})

        assert blocked.status_code == 429
        assert blocked.json()["code"] == "rate_limited"
        assert int(blocked.headers["Retry-After"]) > 0
    finally:
        await rate_limiter.reset()


async def test_read_rate_limit_does_not_block_create(auth_client_factory) -> None:
    """读限流与提交限流必须分开计数，否则查几次进度就提交不了。"""
    settings = make_settings(RATE_LIMIT_PER_MINUTE=1, RATE_LIMIT_CREATE_PER_MINUTE=5)
    await rate_limiter.reset()
    client = auth_client_factory(settings)

    try:
        async with client:
            await client.get("/api/v1/videos")
            blocked_read = await client.get("/api/v1/videos")
            created = await client.post("/api/v1/videos", json={"topic": "t", "scene_count": 1})

        assert blocked_read.status_code == 429
        assert created.status_code == 202
    finally:
        await rate_limiter.reset()


async def test_concurrency_gate_rejects_when_saturated(auth_client_factory) -> None:
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=1)
    await rate_limiter.reset()
    await concurrency_gate.reset()
    client = auth_client_factory(settings)

    # 预占闸门，模拟「已有一个任务正在生成」。不能靠提交后不释放来测：
    # 后台任务跑完就释放闸门，那是正确行为，不是缺陷。
    alice_id = authenticate(KEY_A, settings).id
    await concurrency_gate.acquire("inflight-project", alice_id, settings)

    try:
        async with client:
            blocked = await client.post("/api/v1/videos", json={"topic": "t2", "scene_count": 1})

        assert blocked.status_code == 429
        assert blocked.json()["code"] == "rate_limited"
    finally:
        await rate_limiter.reset()
        await concurrency_gate.reset()


async def test_concurrency_gate_released_after_task_completes(auth_client_factory) -> None:
    """闸门必须在任务结束后释放，否则最终会把所有提交永久拒掉。"""
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=1)
    await rate_limiter.reset()
    await concurrency_gate.reset()
    client = auth_client_factory(settings)

    try:
        async with client:
            first = await client.post("/api/v1/videos", json={"topic": "t1", "scene_count": 1})
            # 后台任务已同步跑完并释放闸门，第二次提交应当放行
            second = await client.post("/api/v1/videos", json={"topic": "t2", "scene_count": 1})

        assert first.status_code == 202
        assert second.status_code == 202
        assert await concurrency_gate.inflight() == 0
    finally:
        await rate_limiter.reset()
        await concurrency_gate.reset()
