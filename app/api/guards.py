"""护栏后端装配：内存 / Redis 二选一，Redis 故障时自动降级。

拆成「实现」与「装配」两层的原因：

- `app/api/security.py` 与 `app/infra/guards_redis.py` 只管各自后端怎么算；
- 本模块决定**用哪个后端**，并处理「Redis 挂了怎么办」。

**降级策略**：Redis 读写失败时回退到进程内存，并在接下来一段时间内不再尝试
Redis（熔断），避免每个请求都先超时 5 秒再降级。降级后保护力度变弱——N 个副本
各算一份额度——但服务可用；相比直接在 Redis 抖动时 503 掉所有提交，这是更
合理的选择：护栏是防雪崩的，不是法定账本。

熔断状态在进程内，多副本各自熔断，这一点无法共享，也没必要共享。
"""

from __future__ import annotations

import functools
import logging
import time
from datetime import datetime
from typing import Any

import redis.asyncio as redis
from redis.exceptions import RedisError

from app.api.idempotency import Reservation, idempotency_store
from app.api.security import (
    concurrency_gate,
    daily_quota,
    rate_limiter,
    video_budget,
)
from app.config import Settings, get_settings
from app.infra.guards_redis import (
    RedisConcurrencyGate,
    RedisDailyQuota,
    RedisIdempotencyStore,
    RedisRateLimiter,
    RedisVideoBudget,
    build_redis_client,
)
from app.infra.metrics import metrics

logger = logging.getLogger(__name__)

# 触发熔断后，多少秒内不再尝试 Redis
DEFAULT_FALLBACK_SECONDS = 30.0


class RedisBreaker:
    """极简熔断器：失败一次就静默一段时间，期间所有请求直接走内存。

    没有做「半开探测」——护栏操作都很轻（单条 Lua），到点直接再试一次即可，
    失败就再熔断一轮。比维护一个状态机简单，也不会因为探测请求堆积而更糟。
    """

    def __init__(self, cooldown: float = DEFAULT_FALLBACK_SECONDS) -> None:
        self._cooldown = cooldown
        self._open_until = 0.0

    @property
    def is_open(self) -> bool:
        return time.monotonic() < self._open_until

    def trip(self, exc: BaseException) -> None:
        self._open_until = time.monotonic() + self._cooldown
        metrics.inc("aigc_guard_fallback_total")
        logger.warning(
            "护栏 Redis 不可用，%.0f 秒内降级到进程内存（保护力度下降，多副本各自计数）: %s",
            self._cooldown,
            exc,
        )

    def reset(self) -> None:
        self._open_until = 0.0


def _with_fallback(func):
    """把「选后端 + 降级」从业务实现里抽出来。

    被装饰的方法第一个业务参数是 backend（内存或 Redis 实例），方法体只写
    「对任一 backend 怎么做」。Redis 抛连接类异常时自动改走内存。
    """

    @functools.wraps(func)
    async def wrapper(self: _Guarded, *args: Any, **kwargs: Any) -> Any:
        remote = self._active_remote()
        if remote is not None:
            try:
                return await func(self, remote, *args, **kwargs)
            except RedisError as exc:
                self._breaker.trip(exc)
            except OSError as exc:  # 连接被拒绝、DNS 失败等不在 RedisError 体系内
                self._breaker.trip(exc)
        return await func(self, self._memory, *args, **kwargs)

    return wrapper


class _Guarded:
    """一个护栏组件的双后端包装。"""

    def __init__(self, memory: Any, remote: Any, breaker: RedisBreaker) -> None:
        self._memory = memory
        self._remote = remote
        self._breaker = breaker

    def _active_remote(self) -> Any | None:
        if self._remote is None or self._breaker.is_open:
            return None
        return self._remote

    async def reset(self) -> None:
        """同时清空两个后端，主要用于测试与运维排障。"""
        await self._memory.reset()
        if self._remote is not None:
            try:
                await self._remote.reset()
            except (RedisError, OSError) as exc:
                logger.warning("清理 Redis 护栏状态失败（内存已清）: %s", exc)


class RateLimiterGuard(_Guarded):
    @_with_fallback
    async def check(self, backend: Any, scope: str, principal_id: str, limit: int) -> None:
        await backend.check(scope, principal_id, limit)


class ConcurrencyGateGuard(_Guarded):
    @_with_fallback
    async def acquire(
        self, backend: Any, project_id: str, principal_id: str, settings: Settings
    ) -> None:
        await backend.acquire(project_id, principal_id, settings)

    @_with_fallback
    async def release(
        self, backend: Any, project_id: str, principal_id: str | None = None
    ) -> None:
        await backend.release(project_id, principal_id)

    @_with_fallback
    async def inflight(self, backend: Any) -> int:
        return int(await backend.inflight())


class DailyQuotaGuard(_Guarded):
    @_with_fallback
    async def consume(
        self,
        backend: Any,
        principal_id: str,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> None:
        await backend.consume(
            principal_id, per_key_limit=per_key_limit, global_limit=global_limit, now=now
        )

    @_with_fallback
    async def refund(self, backend: Any, principal_id: str, *, now: datetime | None = None) -> None:
        await backend.refund(principal_id, now=now)

    @_with_fallback
    async def used(self, backend: Any, principal_id: str, *, now: datetime | None = None) -> int:
        return int(await backend.used(principal_id, now=now))


class VideoBudgetGuard(_Guarded):
    @_with_fallback
    async def reserve(
        self,
        backend: Any,
        principal_id: str,
        segments: int,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> int:
        return int(
            await backend.reserve(
                principal_id,
                segments,
                per_key_limit=per_key_limit,
                global_limit=global_limit,
                now=now,
            )
        )

    @_with_fallback
    async def refund(
        self,
        backend: Any,
        principal_id: str,
        segments: int,
        *,
        now: datetime | None = None,
    ) -> None:
        await backend.refund(principal_id, segments, now=now)

    @_with_fallback
    async def used(self, backend: Any, principal_id: str, *, now: datetime | None = None) -> int:
        return int(await backend.used(principal_id, now=now))

    @_with_fallback
    async def global_used(self, backend: Any, *, now: datetime | None = None) -> int:
        return int(await backend.global_used(now=now))

    @_with_fallback
    async def remaining(
        self,
        backend: Any,
        principal_id: str,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> int:
        return int(
            await backend.remaining(
                principal_id,
                per_key_limit=per_key_limit,
                global_limit=global_limit,
                now=now,
            )
        )


class IdempotencyGuard(_Guarded):
    @_with_fallback
    async def begin(
        self, backend: Any, principal_id: str, key: str, fingerprint: str
    ) -> Reservation:
        return await backend.begin(principal_id, key, fingerprint)

    @_with_fallback
    async def complete(
        self, backend: Any, principal_id: str, key: str, project_id: str
    ) -> None:
        await backend.complete(principal_id, key, project_id)

    @_with_fallback
    async def release(self, backend: Any, principal_id: str, key: str) -> None:
        await backend.release(principal_id, key)


class Guards:
    """五个护栏组件的统一入口，由 FastAPI 依赖注入提供。"""

    def __init__(
        self,
        *,
        backend: str = "memory",
        redis_client: redis.Redis | None = None,
        prefix: str = "aigc:guard",
        fallback_seconds: float = DEFAULT_FALLBACK_SECONDS,
    ) -> None:
        self.backend = backend
        self._client = redis_client
        breaker = RedisBreaker(fallback_seconds)

        remote = _RemoteBackends(redis_client, prefix) if redis_client is not None else None

        self.rate_limiter = RateLimiterGuard(
            rate_limiter, remote.rate_limiter if remote else None, breaker
        )
        self.concurrency_gate = ConcurrencyGateGuard(
            concurrency_gate, remote.concurrency_gate if remote else None, breaker
        )
        self.daily_quota = DailyQuotaGuard(
            daily_quota, remote.daily_quota if remote else None, breaker
        )
        self.video_budget = VideoBudgetGuard(
            video_budget, remote.video_budget if remote else None, breaker
        )
        self.idempotency = IdempotencyGuard(
            idempotency_store, remote.idempotency if remote else None, breaker
        )

    async def reset(self) -> None:
        for guard in (
            self.rate_limiter,
            self.concurrency_gate,
            self.daily_quota,
            self.video_budget,
            self.idempotency,
        ):
            await guard.reset()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()


class _RemoteBackends:
    """把 Redis 实现打包，便于一次性传进各个 Guard。"""

    def __init__(self, client: redis.Redis, prefix: str) -> None:
        self.rate_limiter = RedisRateLimiter(client, prefix)
        self.concurrency_gate = RedisConcurrencyGate(client, prefix)
        self.daily_quota = RedisDailyQuota(client, prefix)
        self.video_budget = RedisVideoBudget(client, prefix)
        self.idempotency = RedisIdempotencyStore(client, prefix)


def build_guards(settings: Settings) -> Guards:
    """按配置装配。

    `GUARD_BACKEND=redis` 但没装依赖或连不上时**不在启动期失败**：
    护栏不该成为服务起不来的原因，运行期由熔断器降级并打告警即可。
    启动自检（preflight）会把配置问题说清楚。
    """
    backend = (settings.GUARD_BACKEND or "memory").strip().lower()
    if backend != "redis":
        return Guards(backend="memory")

    client = build_redis_client(
        settings.REDIS_URL,
        socket_timeout=settings.REDIS_SOCKET_TIMEOUT,
        connect_timeout=settings.REDIS_CONNECT_TIMEOUT,
    )
    logger.info("护栏后端：redis（前缀 %s）", settings.GUARD_REDIS_PREFIX)
    return Guards(
        backend="redis",
        redis_client=client,
        prefix=settings.GUARD_REDIS_PREFIX,
        fallback_seconds=settings.GUARD_REDIS_FALLBACK_SECONDS,
    )


_guards: Guards | None = None


def get_guards() -> Guards:
    """FastAPI 依赖：全局单例。

    做成依赖而不是模块级常量，测试可以用 `dependency_overrides` 注入
    fakeredis 版本，无需真的连一个 Redis。
    """
    global _guards
    if _guards is None:
        _guards = build_guards(get_settings())
    return _guards


async def reset_guards() -> None:
    """测试用：清空状态并丢弃单例（关闭可能是 fakeredis 的连接）。"""
    global _guards
    if _guards is not None:
        await _guards.reset()
        await _guards.aclose()
    _guards = None
