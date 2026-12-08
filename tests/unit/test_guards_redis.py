"""Redis 护栏测试。

用 fakeredis 起一个「共享服务器」，再挂两个独立客户端来模拟两个 API 副本。
这才是把状态搬进 Redis 的目的：副本 A 扣掉的额度，副本 B 必须看得见。
如果只用一个客户端测，测的仍然是单实例语义，跟内存实现没区别。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import fakeredis
import fakeredis.aioredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.api.guards import Guards
from app.api.idempotency import (
    IDEMPOTENCY_CONFLICT,
    IDEMPOTENCY_NEW,
    IDEMPOTENCY_REPLAY,
)
from app.config import Settings
from app.core.exceptions import RateLimitError
from app.infra.guards_redis import (
    RedisConcurrencyGate,
    RedisDailyQuota,
    RedisIdempotencyStore,
    RedisRateLimiter,
    RedisVideoBudget,
)

PREFIX = "aigc:test"


def make_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "API_KEYS": "k1",
        "MAX_CONCURRENT_PROJECTS": 2,
        "MAX_CONCURRENT_PROJECTS_PER_KEY": 2,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


@pytest.fixture
async def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


async def make_client(server: fakeredis.FakeServer) -> fakeredis.aioredis.FakeRedis:
    return fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)


@pytest.fixture
async def replica_a(server: fakeredis.FakeServer):
    client = await make_client(server)
    yield client
    await client.aclose()


@pytest.fixture
async def replica_b(server: fakeredis.FakeServer):
    client = await make_client(server)
    yield client
    await client.aclose()


# ---------------- 限流 ----------------


async def test_rate_limit_is_shared_between_replicas(replica_a, replica_b) -> None:
    """副本 A 用掉的次数，副本 B 必须算进去——否则限流形同虚设。"""
    limiter_a = RedisRateLimiter(replica_a, PREFIX)
    limiter_b = RedisRateLimiter(replica_b, PREFIX)

    await limiter_a.check("create", "alice", 2)
    await limiter_a.check("create", "alice", 2)
    with pytest.raises(RateLimitError):
        await limiter_b.check("create", "alice", 2)


async def test_rate_limit_is_per_principal_and_scope(replica_a) -> None:
    limiter = RedisRateLimiter(replica_a, PREFIX)
    for _ in range(2):
        await limiter.check("create", "alice", 2)

    await limiter.check("create", "bob", 2)  # 别的身份不受影响
    await limiter.check("read", "alice", 2)  # 读接口独立计数


async def test_rate_limit_returned_exception_has_retry_after(replica_a) -> None:
    limiter = RedisRateLimiter(replica_a, PREFIX)
    await limiter.check("create", "alice", 1)

    with pytest.raises(RateLimitError) as exc:
        await limiter.check("create", "alice", 1)

    assert exc.value.retry_after >= 1
    assert exc.value.status_code == 429


async def test_rate_limit_zero_means_unlimited(replica_a) -> None:
    limiter = RedisRateLimiter(replica_a, PREFIX)
    for _ in range(20):
        await limiter.check("create", "alice", 0)


async def test_rate_limit_window_slides(replica_a, monkeypatch: pytest.MonkeyPatch) -> None:
    """窗口滑过后必须恢复放行，否则一个 key 被永久锁死。"""
    clock = {"ms": 1_000_000}
    monkeypatch.setattr(
        "app.infra.guards_redis._now_ms", lambda moment=None: clock["ms"]
    )
    limiter = RedisRateLimiter(replica_a, PREFIX)

    await limiter.check("create", "alice", 1)
    with pytest.raises(RateLimitError):
        await limiter.check("create", "alice", 1)

    clock["ms"] += int(limiter.WINDOW_SECONDS * 1000) + 1
    await limiter.check("create", "alice", 1)


# ---------------- 并发闸门 ----------------


async def test_gate_global_limit_shared_between_replicas(replica_a, replica_b) -> None:
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=5)
    gate_a = RedisConcurrencyGate(replica_a, PREFIX)
    gate_b = RedisConcurrencyGate(replica_b, PREFIX)

    await gate_a.acquire("p1", "alice", settings)

    with pytest.raises(RateLimitError) as exc:
        await gate_b.acquire("p2", "bob", settings)
    assert "系统繁忙" in exc.value.message


async def test_gate_per_key_limit(replica_a) -> None:
    settings = make_settings(MAX_CONCURRENT_PROJECTS=10, MAX_CONCURRENT_PROJECTS_PER_KEY=1)
    gate = RedisConcurrencyGate(replica_a, PREFIX)

    await gate.acquire("p1", "alice", settings)
    with pytest.raises(RateLimitError) as exc:
        await gate.acquire("p2", "alice", settings)

    assert "任务在生成" in exc.value.message


async def test_gate_acquire_is_idempotent_for_same_project(replica_a) -> None:
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=1)
    gate = RedisConcurrencyGate(replica_a, PREFIX)

    await gate.acquire("p1", "alice", settings)
    await gate.acquire("p1", "alice", settings)  # 重复投递不该二次占位

    assert await gate.inflight() == 1


async def test_gate_release_frees_slot(replica_a, replica_b) -> None:
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=1)
    gate_a = RedisConcurrencyGate(replica_a, PREFIX)
    gate_b = RedisConcurrencyGate(replica_b, PREFIX)

    await gate_a.acquire("p1", "alice", settings)
    await gate_b.release("p1", "alice")
    await gate_b.acquire("p2", "alice", settings)

    assert await gate_a.inflight() == 1


async def test_gate_release_without_principal_clears_all(replica_a) -> None:
    settings = make_settings(MAX_CONCURRENT_PROJECTS=5, MAX_CONCURRENT_PROJECTS_PER_KEY=5)
    gate = RedisConcurrencyGate(replica_a, PREFIX)

    await gate.acquire("p1", "alice", settings)
    await gate.acquire("p1", "bob", settings)
    await gate.release("p1")

    assert await gate.inflight() == 0


async def test_gate_members_expire_when_worker_crashes(replica_a, monkeypatch) -> None:
    """worker 崩了没释放，槽位不能永久占死——这是比内存实现更硬的一层兜底。"""
    clock = {"ms": 1_000_000}
    monkeypatch.setattr("app.infra.guards_redis._now_ms", lambda moment=None: clock["ms"])
    settings = make_settings(MAX_CONCURRENT_PROJECTS=1, MAX_CONCURRENT_PROJECTS_PER_KEY=1)
    gate = RedisConcurrencyGate(replica_a, PREFIX)

    await gate.acquire("p1", "alice", settings)
    with pytest.raises(RateLimitError):
        await gate.acquire("p2", "alice", settings)

    from app.infra.guards_redis import GATE_MEMBER_TTL_SECONDS

    clock["ms"] += int(GATE_MEMBER_TTL_SECONDS * 1000) + 1
    await gate.acquire("p2", "alice", settings)  # 过期成员已自动清掉


# ---------------- 日配额 ----------------


async def test_quota_counts_across_replicas(replica_a, replica_b) -> None:
    quota_a = RedisDailyQuota(replica_a, PREFIX)
    quota_b = RedisDailyQuota(replica_b, PREFIX)

    await quota_a.consume("alice", per_key_limit=2, global_limit=10)
    await quota_b.consume("alice", per_key_limit=2, global_limit=10)

    with pytest.raises(RateLimitError) as exc:
        await quota_a.consume("alice", per_key_limit=2, global_limit=10)

    assert "今日生成额度已用完" in exc.value.message
    assert await quota_b.used("alice") == 2


async def test_quota_global_limit_reports_different_message(replica_a) -> None:
    quota = RedisDailyQuota(replica_a, PREFIX)
    await quota.consume("alice", per_key_limit=10, global_limit=1)

    with pytest.raises(RateLimitError) as exc:
        await quota.consume("bob", per_key_limit=10, global_limit=1)

    assert "全站" in exc.value.message


async def test_quota_refund_never_goes_negative(replica_a) -> None:
    """退款把计数减成负数，等于额度凭空变多，比超发更难排查。"""
    quota = RedisDailyQuota(replica_a, PREFIX)
    await quota.refund("alice")
    await quota.refund("alice")

    assert await quota.used("alice") == 0


async def test_quota_rolls_over_on_new_day(replica_a) -> None:
    quota = RedisDailyQuota(replica_a, PREFIX)
    today = datetime(2026, 5, 1, 23, 0, 0)
    tomorrow = today + timedelta(days=1)

    await quota.consume("alice", per_key_limit=1, global_limit=10, now=today)
    with pytest.raises(RateLimitError):
        await quota.consume("alice", per_key_limit=1, global_limit=10, now=today)

    await quota.consume("alice", per_key_limit=1, global_limit=10, now=tomorrow)
    assert await quota.used("alice", now=tomorrow) == 1
    assert await quota.used("alice", now=today) == 1, "跨天的旧键不该被清零改写"


# ---------------- 视频段数预算 ----------------


async def test_segment_budget_reserves_atomically(replica_a, replica_b) -> None:
    budget_a = RedisVideoBudget(replica_a, PREFIX)
    budget_b = RedisVideoBudget(replica_b, PREFIX)

    assert await budget_a.reserve("alice", 4, per_key_limit=5, global_limit=100) == 4

    with pytest.raises(RateLimitError) as exc:
        await budget_b.reserve("alice", 2, per_key_limit=5, global_limit=100)
    assert "剩余 1 段" in exc.value.message

    assert await budget_a.used("alice") == 4, "被拒的预扣不能留下脏计数"


async def test_segment_budget_global_limit(replica_a) -> None:
    budget = RedisVideoBudget(replica_a, PREFIX)
    await budget.reserve("alice", 2, per_key_limit=10, global_limit=3)

    with pytest.raises(RateLimitError) as exc:
        await budget.reserve("bob", 2, per_key_limit=10, global_limit=3)

    assert "全站" in exc.value.message
    assert await budget.used("bob") == 0


async def test_segment_budget_refund_clamped(replica_a) -> None:
    budget = RedisVideoBudget(replica_a, PREFIX)
    await budget.reserve("alice", 2, per_key_limit=10, global_limit=30)

    await budget.refund("alice", 99)
    await budget.refund("never", 5)

    assert await budget.used("alice") == 0
    assert await budget.global_used() == 0


async def test_segment_budget_remaining_takes_min(replica_a) -> None:
    budget = RedisVideoBudget(replica_a, PREFIX)
    await budget.reserve("alice", 2, per_key_limit=5, global_limit=100)

    assert await budget.remaining("alice", per_key_limit=5, global_limit=100) == 3
    assert await budget.remaining("alice", per_key_limit=5, global_limit=2) == 0
    assert await budget.remaining("alice", per_key_limit=0, global_limit=0) == -1


# ---------------- 幂等 ----------------


async def test_idempotency_new_then_replay(replica_a, replica_b) -> None:
    store_a = RedisIdempotencyStore(replica_a, PREFIX)
    store_b = RedisIdempotencyStore(replica_b, PREFIX)

    first = await store_a.begin("alice", "k1", "fp")
    assert first.state == IDEMPOTENCY_NEW

    # 另一个副本拿到同一个 key：必须是「处理中」，不能又跑一遍
    pending = await store_b.begin("alice", "k1", "fp")
    assert pending.state == IDEMPOTENCY_REPLAY
    assert pending.project_id is None

    await store_a.complete("alice", "k1", "project-1")
    replay = await store_b.begin("alice", "k1", "fp")
    assert replay.state == IDEMPOTENCY_REPLAY
    assert replay.project_id == "project-1"


async def test_idempotency_conflict_on_different_body(replica_a) -> None:
    store = RedisIdempotencyStore(replica_a, PREFIX)
    await store.begin("alice", "k1", "fp-a")

    conflict = await store.begin("alice", "k1", "fp-b")
    assert conflict.state == IDEMPOTENCY_CONFLICT


async def test_idempotency_is_scoped_by_principal(replica_a) -> None:
    store = RedisIdempotencyStore(replica_a, PREFIX)
    await store.begin("alice", "shared", "fp")
    await store.complete("alice", "shared", "p-a")

    other = await store.begin("bob", "shared", "fp")
    assert other.state == IDEMPOTENCY_NEW, "不同身份的同一个 key 必须互不可见"


async def test_idempotency_release_allows_retry(replica_a) -> None:
    store = RedisIdempotencyStore(replica_a, PREFIX)
    await store.begin("alice", "k1", "fp")
    await store.release("alice", "k1")

    again = await store.begin("alice", "k1", "fp")
    assert again.state == IDEMPOTENCY_NEW


async def test_idempotency_release_is_scoped_to_one_key(replica_a) -> None:
    """释放一个失败请求的 key，不能把同身份其他 key 的占位一起清掉。"""
    store = RedisIdempotencyStore(replica_a, PREFIX)
    await store.begin("alice", "k1", "fp")
    await store.begin("alice", "k2", "fp")

    await store.release("alice", "k1")

    assert (await store.begin("alice", "k1", "fp")).state == IDEMPOTENCY_NEW
    assert (await store.begin("alice", "k2", "fp")).state == IDEMPOTENCY_REPLAY


async def test_idempotency_complete_keeps_fingerprint(replica_a) -> None:
    store = RedisIdempotencyStore(replica_a, PREFIX)
    await store.begin("alice", "k1", "fp")
    await store.complete("alice", "k1", "project-1")

    assert (await store.begin("alice", "k1", "other")).state == IDEMPOTENCY_CONFLICT


# ---------------- reset ----------------


async def test_reset_clears_only_prefixed_keys(replica_a) -> None:
    limiter = RedisRateLimiter(replica_a, PREFIX)
    quota = RedisDailyQuota(replica_a, PREFIX)
    await replica_a.set("unrelated:key", "keep")

    await limiter.check("create", "alice", 5)
    await quota.consume("alice", per_key_limit=5, global_limit=10)

    await limiter.reset()
    assert await quota.used("alice") == 1, "reset 只清本组件的键"
    assert await replica_a.get("unrelated:key") == "keep"


# ---------------- 聚合层：故障降级 ----------------


class _BrokenRedis:
    """模拟 Redis 彻底不可用：任何操作都抛连接错误。"""

    def __getattr__(self, name: str):
        async def _boom(*args, **kwargs):
            raise RedisConnectionError("connection refused")

        return _boom


async def test_guards_falls_back_to_memory_when_redis_fails() -> None:
    """Redis 挂了不该让所有提交 503，而是降级到内存并继续提供保护。"""
    guards = Guards(backend="redis", redis_client=_BrokenRedis(), prefix=PREFIX)

    # 不抛异常：降级成功
    await guards.rate_limiter.check("create", "alice", 1)
    with pytest.raises(RateLimitError):
        await guards.rate_limiter.check("create", "alice", 1)

    await guards.daily_quota.consume("alice", per_key_limit=1, global_limit=10)
    assert await guards.daily_quota.used("alice") == 1


async def test_guards_breaker_stops_retrying_broken_redis(monkeypatch) -> None:
    """首次失败后进入熔断，后续请求不该再等一次超时。"""
    guards = Guards(
        backend="redis", redis_client=_BrokenRedis(), prefix=PREFIX, fallback_seconds=60
    )
    await guards.rate_limiter.check("create", "alice", 5)

    breaker = guards.rate_limiter._breaker
    assert breaker.is_open

    # 熔断期间即使 Redis「恢复」了也不会被调用
    calls = {"n": 0}

    class _CountingRedis(_BrokenRedis):
        def __getattr__(self, name: str):
            async def _boom(*args, **kwargs):
                calls["n"] += 1
                raise RedisConnectionError("still down")

            return _boom

    guards.rate_limiter._remote = _CountingRedis()
    for _ in range(3):
        await guards.rate_limiter.check("create", "alice", 5)

    assert calls["n"] == 0


async def test_guards_reset_clears_both_backends(replica_a) -> None:
    guards = Guards(backend="redis", redis_client=replica_a, prefix=PREFIX)
    await guards.rate_limiter.check("create", "alice", 5)
    await guards.video_budget.reserve("alice", 2, per_key_limit=10, global_limit=10)

    await guards.reset()

    assert await guards.video_budget.used("alice") == 0
    await guards.rate_limiter.check("create", "alice", 1)  # 计数已清空
