"""`Idempotency-Key` 请求幂等：防止「客户端超时重试」变成重复扣费。

要解决的场景很具体：客户端发出提交请求，服务端其实已经建好任务并开始烧钱，
但响应在网络上丢了（或者客户端自己超时）。客户端重发一次，就又建一个任务、
再扣一次配额、再跑一遍流水线。用户只看到「重试了一下」，账单却是两份。

约定与边界：

- key 由客户端生成（UUID 即可），同一逻辑请求必须复用同一个 key；
- 作用域是 `(调用方身份, key)`，不同 key 之间互不影响，不同身份互不可见；
- 同一个 key 配不同的请求体视为客户端 bug，返回 409 而不是"猜你要哪个"；
- 状态默认存在进程内存，**多副本部署时各自一份**。把 `GUARD_BACKEND` 设为
  `redis` 后改由 `RedisIdempotencyStore` 存储（`SET NX EX` 原子占位），
  多副本共享同一份判断。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

IDEMPOTENCY_HEADER = "Idempotency-Key"

# 保留一天：足够覆盖客户端重试窗口，又不会让内存无限增长
TTL_SECONDS = 24 * 3600.0

IDEMPOTENCY_NEW = "new"
IDEMPOTENCY_REPLAY = "replay"
IDEMPOTENCY_CONFLICT = "conflict"


@dataclass(frozen=True)
class Reservation:
    """一次幂等占位的结果。

    `state=NEW` 表示调用方拿到了执行权，必须用 `complete` 或 `release` 收尾；
    `state=REPLAY` 时 `project_id` 可能为空——说明首次请求还在处理中。
    """
    state: str
    project_id: str | None = None


class IdempotencyStore:
    def __init__(self, ttl_seconds: float = TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        # (principal_id, key) -> (fingerprint, project_id | None, created_at)
        self._entries: dict[tuple[str, str], tuple[str, str | None, float]] = {}

    async def begin(
        self,
        principal_id: str,
        key: str,
        fingerprint: str,
        *,
        now: float | None = None,
    ) -> Reservation:
        moment = now if now is not None else time.monotonic()
        with self._lock:
            self._prune(moment)
            scope = (principal_id, key)
            entry = self._entries.get(scope)
            if entry is None:
                self._entries[scope] = (fingerprint, None, moment)
                return Reservation(IDEMPOTENCY_NEW)

            stored_fingerprint, project_id, _ = entry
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
        moment = now if now is not None else time.monotonic()
        with self._lock:
            scope = (principal_id, key)
            entry = self._entries.get(scope)
            fingerprint = entry[0] if entry is not None else ""
            self._entries[scope] = (fingerprint, project_id, moment)

    async def release(self, principal_id: str, key: str) -> None:
        """执行失败时释放占位，否则这个 key 会被"正在处理中"永久卡住。"""
        with self._lock:
            self._entries.pop((principal_id, key), None)

    def _prune(self, moment: float) -> None:
        expired = [
            scope
            for scope, (_, _, created_at) in self._entries.items()
            if moment - created_at > self._ttl
        ]
        for scope in expired:
            self._entries.pop(scope, None)

    async def reset(self) -> None:
        with self._lock:
            self._entries.clear()


idempotency_store = IdempotencyStore()
