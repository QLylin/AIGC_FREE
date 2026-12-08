"""Redis 版护栏：限流 / 并发闸门 / 日配额 / 段数预算 / 请求幂等。

为什么必须能落 Redis：这五份状态原本各自存在进程内存里，N 个副本就等于
N 倍额度。一个「每日 12 段视频」的预算配 3 个副本，实际放出 36 段——
护栏看着在，实际形同虚设。挪到 Redis 后所有副本读同一份计数。

**原子性**：凡是「先检查再写」的操作都必须走 Lua 脚本。分成 GET 再 SET 两步时，
两个并发请求会同时通过检查、同时写入，限流就漏了；配额更糟，会超发。

**键设计**（前缀可配 `GUARD_REDIS_PREFIX`，默认 `aigc:guard`）::

    {p}:rl:{scope}:{principal}       ZSET  滑动窗口，member 随机串、score 毫秒时间戳
    {p}:cg:global                    ZSET  在跑任务，score = 过期时刻（毫秒）
    {p}:cg:{principal}               ZSET  同上，按身份分
    {p}:quota:{day}:{principal}      STRING 当日任务数
    {p}:quota:{day}:__all__          STRING 全站当日任务数
    {p}:segments:{day}:{principal}   STRING 当日已预扣视频段数
    {p}:segments:{day}:__all__       STRING 全站当日已预扣视频段数
    {p}:idem:{principal}:{key}       STRING "<fingerprint>|<project_id>"

带 `{day}` 的键靠 EXPIRE 到次日零点清理；即使 TTL 丢失，日期变了也是新键，
不会把昨天的用量算进今天。
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta

import redis.asyncio as redis

from app.api.idempotency import (
    IDEMPOTENCY_CONFLICT,
    IDEMPOTENCY_NEW,
    IDEMPOTENCY_REPLAY,
    Reservation,
)
from app.config import Settings
from app.core.exceptions import RateLimitError

logger = logging.getLogger(__name__)

# 闸门成员的兜底过期时间（秒）。worker 崩溃没走到 release 时，成员到点自动消失，
# 否则一个泄漏的槽位会永久占用，最终把后续提交全部拒掉。
GATE_MEMBER_TTL_SECONDS = 7200

# --------------------------------------------------------------------------
# Lua 脚本
# --------------------------------------------------------------------------

# 滑动窗口限流。返回 {放行(1/0), retry_after 秒}
_RATE_LIMIT_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry = 1
    if oldest[2] then
        retry = math.ceil((tonumber(oldest[2]) + window - now) / 1000)
        if retry < 1 then retry = 1 end
    end
    return {0, retry}
end
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window)
return {1, 0}
"""

# 并发闸门：清理过期成员 -> 判重 -> 同时校验全局与单身份上限 -> 双写。
# 返回 {放行, 原因(0=无 1=全站 2=单身份), 当前计数}
_GATE_ACQUIRE_LUA = """
local now = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local g_limit = tonumber(ARGV[4])
local k_limit = tonumber(ARGV[5])

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)

-- 重复投递同一个项目时不应二次占用槽位
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    return {1, 0, redis.call('ZCARD', KEYS[1])}
end

local g = redis.call('ZCARD', KEYS[1])
if g_limit > 0 and g >= g_limit then
    return {0, 1, g}
end
local k = redis.call('ZCARD', KEYS[2])
if k_limit > 0 and k >= k_limit then
    return {0, 2, k}
end

local expire_at = now + ttl
redis.call('ZADD', KEYS[1], expire_at, ARGV[1])
redis.call('ZADD', KEYS[2], expire_at, ARGV[1])
return {1, 0, g + 1}
"""

# 日配额：两个计数器一起校验、一起自增。返回 {放行, 原因(1=单身份 2=全站), 当前}
_QUOTA_CONSUME_LUA = """
local k_limit = tonumber(ARGV[1])
local g_limit = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local k = tonumber(redis.call('GET', KEYS[1]) or '0')
local g = tonumber(redis.call('GET', KEYS[2]) or '0')

if g_limit > 0 and g >= g_limit then
    return {0, 2, g}
end
if k_limit > 0 and k >= k_limit then
    return {0, 1, k}
end

k = redis.call('INCR', KEYS[1])
g = redis.call('INCR', KEYS[2])
if ttl > 0 then
    redis.call('EXPIRE', KEYS[1], ttl)
    redis.call('EXPIRE', KEYS[2], ttl)
end
return {1, 0, k}
"""

# 段数预算：一次性预扣 amount 段。返回 {放行, 原因(1=单身份 2=全站), 剩余}
_SEGMENT_RESERVE_LUA = """
local amount = tonumber(ARGV[1])
local k_limit = tonumber(ARGV[2])
local g_limit = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local k = tonumber(redis.call('GET', KEYS[1]) or '0')
local g = tonumber(redis.call('GET', KEYS[2]) or '0')

if g_limit > 0 and g + amount > g_limit then
    return {0, 2, g_limit - g}
end
if k_limit > 0 and k + amount > k_limit then
    return {0, 1, k_limit - k}
end

k = redis.call('INCRBY', KEYS[1], amount)
g = redis.call('INCRBY', KEYS[2], amount)
if ttl > 0 then
    redis.call('EXPIRE', KEYS[1], ttl)
    redis.call('EXPIRE', KEYS[2], ttl)
end
local left = k_limit - k
if g_limit - g < left then left = g_limit - g end
return {1, 0, left}
"""

# 幂等占位完成：只覆盖自己的占位，指纹从现值里读，避免误改别人的状态
_IDEM_COMPLETE_LUA = """
local cur = redis.call('GET', KEYS[1])
if not cur then
    return 0
end
local fp = string.match(cur, '^([^|]*)')
local ttl = redis.call('TTL', KEYS[1])
if ttl <= 0 then ttl = tonumber(ARGV[2]) end
redis.call('SET', KEYS[1], fp .. '|' .. ARGV[1], 'EX', ttl)
return 1
"""

# 幂等占位释放：指纹不一致时不动，防止误删同名 key 的他人占位
_IDEM_RELEASE_LUA = """
local cur = redis.call('GET', KEYS[1])
if not cur then
    return 0
end
local fp = string.match(cur, '^([^|]*)')
if fp ~= ARGV[1] then
    return 0
end
redis.call('DEL', KEYS[1])
return 1
"""

# 退款：两个计数器各自的减法都要贴着 0 兜底，否则并发退款会把计数减成负数，
# 负数意味着额度凭空变多——比超发更难排查。
_QUOTA_REFUND_LUA = """
local k = tonumber(redis.call('GET', KEYS[1]) or '0')
if k > 0 then redis.call('DECR', KEYS[1]) end
local g = tonumber(redis.call('GET', KEYS[2]) or '0')
if g > 0 then redis.call('DECR', KEYS[2]) end
return 1
"""

_SEGMENT_REFUND_LUA = """
local want = tonumber(ARGV[1])
local k = tonumber(redis.call('GET', KEYS[1]) or '0')
if k > 0 then redis.call('DECRBY', KEYS[1], math.min(k, want)) end
local g = tonumber(redis.call('GET', KEYS[2]) or '0')
if g > 0 then redis.call('DECRBY', KEYS[2], math.min(g, want)) end
return 1
"""


def _now_ms(moment: datetime | None) -> int:
    """毫秒时间戳。传入 moment 便于测试里冻结时间。"""
    if moment is None:
        return int(time.time() * 1000)
    return int(moment.timestamp() * 1000)


def _seconds_to_midnight(moment: datetime) -> int:
    tomorrow = datetime.combine(moment.date() + timedelta(days=1), datetime.min.time())
    return max(1, int((tomorrow - moment).total_seconds()))


class _RedisGuardBase:
    def __init__(self, client: redis.Redis, prefix: str = "aigc:guard") -> None:
        self._client = client
        self._prefix = prefix.rstrip(":")

    def _key(self, *parts: str) -> str:
        return ":".join((self._prefix, *parts))

    async def _delete_by_pattern(self, pattern: str) -> None:
        """reset 专用：SCAN 增量删除，避免生产环境用 KEYS 卡住 Redis。"""
        batch: list[str] = []
        async for key in self._client.scan_iter(match=pattern, count=500):
            batch.append(key)
            if len(batch) >= 500:
                await self._client.delete(*batch)
                batch.clear()
        if batch:
            await self._client.delete(*batch)


class RedisRateLimiter(_RedisGuardBase):
    """滑动窗口限流：ZSET 按毫秒时间戳清理，窗口内计数即基数。"""

    WINDOW_SECONDS = 60.0

    async def check(self, scope: str, principal_id: str, limit: int) -> None:
        if limit <= 0:
            return

        now_ms = _now_ms(None)
        window_ms = int(self.WINDOW_SECONDS * 1000)
        allowed, retry_after = await self._client.eval(
            _RATE_LIMIT_LUA,
            1,
            self._key("rl", scope, principal_id),
            now_ms,
            window_ms,
            limit,
            uuid.uuid4().hex,
        )
        if not int(allowed):
            logger.warning(
                "限流触发 scope=%s principal=%s limit=%s", scope, principal_id, limit
            )
            raise RateLimitError(
                f"请求过于频繁，请 {max(1, int(retry_after))} 秒后重试",
                retry_after=max(1, int(retry_after)),
            )

    async def reset(self) -> None:
        await self._delete_by_pattern(self._key("rl", "*"))


class RedisConcurrencyGate(_RedisGuardBase):
    """在跑任务数闸门。

    成员用 ZSET 存而不是 SET：score 存过期时刻，每次操作前先按当前时间裁剪。
    worker 崩溃导致 release 缺失时，成员到点自动消失，不会永久占死槽位。
    """

    async def acquire(self, project_id: str, principal_id: str, settings: Settings) -> None:
        global_limit = settings.MAX_CONCURRENT_PROJECTS
        per_key_limit = settings.MAX_CONCURRENT_PROJECTS_PER_KEY
        allowed, reason, current = await self._client.eval(
            _GATE_ACQUIRE_LUA,
            2,
            self._key("cg", "global"),
            self._key("cg", principal_id),
            project_id,
            _now_ms(None),
            int(GATE_MEMBER_TTL_SECONDS * 1000),
            global_limit,
            per_key_limit,
        )
        if int(allowed):
            return

        if int(reason) == 1:
            raise RateLimitError(
                f"系统繁忙，当前已有 {int(current)} 个任务在生成，请稍后再试",
                retry_after=30,
            )
        raise RateLimitError(
            f"你已有 {int(current)} 个任务在生成，请等待完成后再提交",
            retry_after=30,
        )

    async def release(self, project_id: str, principal_id: str | None = None) -> None:
        if principal_id is None:
            await self.release_all(project_id)
            return
        await self._client.zrem(self._key("cg", principal_id), project_id)
        await self._client.zrem(self._key("cg", "global"), project_id)

    async def release_all(self, project_id: str) -> None:
        """不知道身份时清全量：逐个身份集合删，最后删全局。

        只在这个项目曾被别的身份登记过时才有意义（正常路径都带 principal）。
        清不干净的残留也有 TTL 兜底，不会永久占位。
        """
        await self._client.zrem(self._key("cg", "global"), project_id)
        global_key = self._key("cg", "global")
        async for key in self._client.scan_iter(match=self._key("cg", "*"), count=500):
            if key == global_key:
                continue
            await self._client.zrem(key, project_id)

    async def inflight(self) -> int:
        key = self._key("cg", "global")
        await self._client.zremrangebyscore(key, "-inf", _now_ms(None))
        return int(await self._client.zcard(key))

    async def reset(self) -> None:
        await self._delete_by_pattern(self._key("cg", "*"))


class RedisDailyQuota(_RedisGuardBase):
    """按自然日的任务数配额（单身份 + 全站）。"""

    async def consume(
        self,
        principal_id: str,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> None:
        if per_key_limit <= 0 and global_limit <= 0:
            return

        moment = now or datetime.now()
        day = moment.date().isoformat()
        allowed, reason, current = await self._client.eval(
            _QUOTA_CONSUME_LUA,
            2,
            self._key("quota", day, principal_id),
            self._key("quota", day, "__all__"),
            per_key_limit,
            global_limit,
            _seconds_to_midnight(moment),
        )
        if int(allowed):
            return

        retry_after = _seconds_to_midnight(moment)
        if int(reason) == 2:
            logger.warning("全站日额度用尽：%s/%s", int(current), global_limit)
            raise RateLimitError("全站今日生成额度已用完，请明天再试", retry_after=retry_after)
        logger.warning(
            "日额度用尽 principal=%s %s/%s", principal_id, int(current), per_key_limit
        )
        raise RateLimitError(
            f"今日生成额度已用完（{per_key_limit} 个/天），明日 00:00 重置",
            retry_after=retry_after,
        )

    async def used(self, principal_id: str, *, now: datetime | None = None) -> int:
        day = (now or datetime.now()).date().isoformat()
        raw = await self._client.get(self._key("quota", day, principal_id))
        return int(raw or 0)

    async def refund(self, principal_id: str, *, now: datetime | None = None) -> None:
        """退回一个名额：只用于任务没落库、一分钱没花的失败路径。"""
        day = (now or datetime.now()).date().isoformat()
        await self._client.eval(
            _QUOTA_REFUND_LUA,
            2,
            self._key("quota", day, principal_id),
            self._key("quota", day, "__all__"),
        )

    async def reset(self) -> None:
        await self._delete_by_pattern(self._key("quota", "*"))


class RedisVideoBudget(_RedisGuardBase):
    """按「视频段数」计的自然日预算，提交时预扣。"""

    async def reserve(
        self,
        principal_id: str,
        segments: int,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> int:
        amount = max(0, int(segments))
        if amount == 0:
            return 0
        if per_key_limit <= 0 and global_limit <= 0:
            return amount

        moment = now or datetime.now()
        day = moment.date().isoformat()
        allowed, reason, left = await self._client.eval(
            _SEGMENT_RESERVE_LUA,
            2,
            self._key("segments", day, principal_id),
            self._key("segments", day, "__all__"),
            amount,
            per_key_limit,
            global_limit,
            _seconds_to_midnight(moment),
        )
        if int(allowed):
            return amount

        retry_after = _seconds_to_midnight(moment)
        left = max(0, int(left))
        if int(reason) == 2:
            logger.warning(
                "全站视频段数预算不足：需要 %s，剩余 %s/%s", amount, left, global_limit
            )
            raise RateLimitError(
                f"全站今日视频预算不足：本次需 {amount} 段，剩余 {left} 段",
                retry_after=retry_after,
            )
        logger.warning(
            "视频段数预算不足 principal=%s 需要 %s 剩余 %s/%s",
            principal_id,
            amount,
            left,
            per_key_limit,
        )
        raise RateLimitError(
            f"今日视频预算不足：本次需 {amount} 段，剩余 {left} 段"
            f"（每日 {per_key_limit} 段，明日 00:00 重置）",
            retry_after=retry_after,
        )

    async def refund(self, principal_id: str, segments: int, *, now: datetime | None = None) -> None:
        """退回预扣的段数（仅用于一分钱都没花的失败路径）。"""
        amount = max(0, int(segments))
        if amount == 0:
            return
        day = (now or datetime.now()).date().isoformat()
        await self._client.eval(
            _SEGMENT_REFUND_LUA,
            2,
            self._key("segments", day, principal_id),
            self._key("segments", day, "__all__"),
            amount,
        )

    async def used(self, principal_id: str, *, now: datetime | None = None) -> int:
        day = (now or datetime.now()).date().isoformat()
        raw = await self._client.get(self._key("segments", day, principal_id))
        return int(raw or 0)

    async def global_used(self, *, now: datetime | None = None) -> int:
        day = (now or datetime.now()).date().isoformat()
        raw = await self._client.get(self._key("segments", day, "__all__"))
        return int(raw or 0)

    async def remaining(
        self,
        principal_id: str,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> int:
        day = (now or datetime.now()).date().isoformat()
        key_used, global_used = await self._client.mget(
            self._key("segments", day, principal_id),
            self._key("segments", day, "__all__"),
        )
        limits = [
            (limit, int(used or 0))
            for limit, used in ((per_key_limit, key_used), (global_limit, global_used))
            if limit > 0
        ]
        if not limits:
            return -1
        return max(0, min(limit - used for limit, used in limits))

    async def reset(self) -> None:
        await self._delete_by_pattern(self._key("segments", "*"))


class RedisIdempotencyStore(_RedisGuardBase):
    """`Idempotency-Key` 占位表，用 `SET NX EX` 保证「只有一个请求拿到执行权」。"""

    TTL_SECONDS = 24 * 3600

    @staticmethod
    def _payload(fingerprint: str, project_id: str | None) -> str:
        return f"{fingerprint}|{project_id or ''}"

    @staticmethod
    def _parse(raw: str) -> tuple[str, str | None]:
        fingerprint, _, project_id = raw.partition("|")
        return fingerprint, (project_id or None)

    async def begin(
        self,
        principal_id: str,
        key: str,
        fingerprint: str,
        *,
        now: float | None = None,
    ) -> Reservation:
        redis_key = self._key("idem", principal_id, key)
        payload = self._payload(fingerprint, None)

        if await self._client.set(redis_key, payload, nx=True, ex=self.TTL_SECONDS):
            return Reservation(IDEMPOTENCY_NEW)

        raw = await self._client.get(redis_key)
        if raw is None:
            # 上一轮占位刚被 release 掉（或 TTL 到期）：再抢一次，抢到就算新的
            if await self._client.set(redis_key, payload, nx=True, ex=self.TTL_SECONDS):
                return Reservation(IDEMPOTENCY_NEW)
            raw = await self._client.get(redis_key)
            if raw is None:
                return Reservation(IDEMPOTENCY_NEW)

        stored_fingerprint, project_id = self._parse(raw)
        if stored_fingerprint != fingerprint:
            return Reservation(IDEMPOTENCY_CONFLICT)
        return Reservation(IDEMPOTENCY_REPLAY, project_id)

    async def complete(
        self,
        principal_id: str,
        key: str,
        project_id: str,
        *,
        now: float | None = None,
    ) -> None:
        await self._client.eval(
            _IDEM_COMPLETE_LUA,
            1,
            self._key("idem", principal_id, key),
            project_id,
            self.TTL_SECONDS,
        )

    async def release(self, principal_id: str, key: str) -> None:
        redis_key = self._key("idem", principal_id, key)
        raw = await self._client.get(redis_key)
        if raw is None:
            return
        fingerprint, _ = self._parse(raw)
        await self._client.eval(_IDEM_RELEASE_LUA, 1, redis_key, fingerprint)

    async def reset(self) -> None:
        await self._delete_by_pattern(self._key("idem", "*"))


def build_redis_client(
    url: str,
    *,
    socket_timeout: float = 5.0,
    connect_timeout: float = 5.0,
) -> redis.Redis:
    """护栏用的 Redis 客户端。

    超时必须显式设置：Redis 挂住时，一个没有超时的客户端会把整个提交流程
    卡死在 await 上，表现为「接口不报错也不返回」。
    """
    return redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=socket_timeout,
        socket_connect_timeout=connect_timeout,
        health_check_interval=30,
        retry_on_timeout=False,
    )
