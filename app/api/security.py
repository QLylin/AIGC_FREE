"""鉴权、限流与并发闸门。

这个模块存在的理由很直接：提交一个任务会触发几十次付费 AI 调用，
接口如果裸奔，一条 `while true; do curl; done` 就能把账户余额刷爆。
所以这里做三层防护：

1. API Key 鉴权 —— 没有有效密钥一律 401。
2. 滑动窗口限流 —— 读接口与「提交任务」分开计数，后者严格得多。
3. 并发闸门 —— 全局与单身份的在跑任务数都有上限，超了直接 429 拒绝，
   而不是排队等着把余额烧完。

限流与闸门状态放在进程内存里。多 worker 部署时每个进程各算一份，
属于「单进程有效、整体偏松」的安全下限；要做到精确全局限流需要 Redis，
但那不该成为「先不设防」的理由。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.config import Settings
from app.core.exceptions import NotFoundError, RateLimitError, UnauthorizedError

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"
ANONYMOUS_ID = "anonymous"


@dataclass(frozen=True)
class Principal:
    """通过鉴权的调用方。"""

    id: str
    key_fingerprint: str
    is_anonymous: bool = False

    @property
    def label(self) -> str:
        return "anonymous" if self.is_anonymous else self.id


def _fingerprint(raw_key: str) -> str:
    """日志里只留指纹，不留密钥本身。"""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]


def _constant_time_in(candidate: str, allowed: list[str]) -> bool:
    """用 compare_digest 逐个比对，避免时序侧信道泄露密钥长度与前缀。"""
    matched = False
    for item in allowed:
        if hmac.compare_digest(candidate.encode("utf-8"), item.encode("utf-8")):
            matched = True
    return matched


def authenticate(raw_key: str | None, settings: Settings) -> Principal:
    """校验 API Key。

    API_KEYS 为空时放行并返回匿名身份——这是本地开发便利，
    启动时会打一条 WARNING，生产环境务必配置。
    """
    if not settings.auth_enabled:
        return Principal(id=ANONYMOUS_ID, key_fingerprint="-", is_anonymous=True)

    if not raw_key:
        raise UnauthorizedError(f"缺少 {API_KEY_HEADER} 请求头")

    if not _constant_time_in(raw_key, settings.api_key_list):
        logger.warning("拒绝无效 API Key（指纹 %s）", _fingerprint(raw_key))
        raise UnauthorizedError("API Key 无效")

    return Principal(id=_fingerprint(raw_key), key_fingerprint=_fingerprint(raw_key))


@dataclass
class _Window:
    """单个身份的滑动窗口计数。"""

    hits: deque[float] = field(default_factory=deque)

    def prune(self, now: float, window_seconds: float) -> None:
        threshold = now - window_seconds
        while self.hits and self.hits[0] <= threshold:
            self.hits.popleft()

    def retry_after(self, now: float, window_seconds: float) -> int:
        if not self.hits:
            return 0
        return max(1, int(self.hits[0] + window_seconds - now) + 1)


class RateLimiter:
    """按身份维度的滑动窗口限流。"""

    WINDOW_SECONDS = 60.0

    def __init__(self) -> None:
        self._windows: dict[tuple[str, str], _Window] = {}

    def check(self, scope: str, principal_id: str, limit: int) -> None:
        """在窗口内放行 limit 次，超出抛 RateLimitError。limit<=0 表示不限。"""
        if limit <= 0:
            return

        now = time.monotonic()
        key = (scope, principal_id)
        window = self._windows.setdefault(key, _Window())
        window.prune(now, self.WINDOW_SECONDS)

        if len(window.hits) >= limit:
            retry_after = window.retry_after(now, self.WINDOW_SECONDS)
            logger.warning("限流触发 scope=%s principal=%s limit=%s", scope, principal_id, limit)
            raise RateLimitError(
                f"请求过于频繁，请 {retry_after} 秒后重试",
                retry_after=retry_after,
            )

        window.hits.append(now)

    def reset(self) -> None:
        self._windows.clear()


class ConcurrencyGate:
    """在跑任务数闸门：全局上限 + 单身份上限。"""

    def __init__(self) -> None:
        self._global: set[str] = set()
        self._by_principal: dict[str, set[str]] = {}

    def acquire(self, project_id: str, principal_id: str, settings: Settings) -> None:
        """登记一个在跑任务；超限直接拒绝，不排队。"""
        if project_id in self._global:
            return

        global_limit = settings.MAX_CONCURRENT_PROJECTS
        if global_limit > 0 and len(self._global) >= global_limit:
            raise RateLimitError(
                f"系统繁忙，当前已有 {len(self._global)} 个任务在生成，请稍后再试",
                retry_after=30,
            )

        per_key_limit = settings.MAX_CONCURRENT_PROJECTS_PER_KEY
        owned = self._by_principal.setdefault(principal_id, set())
        if per_key_limit > 0 and len(owned) >= per_key_limit:
            raise RateLimitError(
                f"你已有 {len(owned)} 个任务在生成，请等待完成后再提交",
                retry_after=30,
            )

        self._global.add(project_id)
        owned.add(project_id)

    def release(self, project_id: str, principal_id: str | None = None) -> None:
        self._global.discard(project_id)
        if principal_id is not None:
            owned = self._by_principal.get(principal_id)
            if owned is not None:
                owned.discard(project_id)
                if not owned:
                    self._by_principal.pop(principal_id, None)
            return
        # 未指定身份时全量清理，避免泄漏
        for owned_set in self._by_principal.values():
            owned_set.discard(project_id)
        self._by_principal = {k: v for k, v in self._by_principal.items() if v}

    def release_all(self, project_id: str) -> None:
        self.release(project_id)

    def inflight(self) -> int:
        return len(self._global)

    def reset(self) -> None:
        self._global.clear()
        self._by_principal.clear()


class DailyQuota:
    """按自然日统计的提交配额（每身份 + 全站）。

    限流解决的是「一分钟内刷多少次」，解决不了「一天能烧多少钱」：
    即便限制每分钟 6 次，一个泄漏的 key 持续 24 小时也能提交 8640 次任务。
    真正的成本闸门必须落在「每天多少个任务」上，所以单独做一层。

    计数存在进程内存，与限流、并发闸门同一口径：单进程精确，多副本各自计数
    （整体偏松但仍在）。要精确全局限额需要落 Redis，规模到了再说。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._per_principal: dict[str, tuple[str, int]] = {}
        self._global: tuple[str, int] = ("", 0)

    def consume(
        self,
        principal_id: str,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> None:
        """占用一个当日名额；超限抛 RateLimitError，并告知多久后重置。"""
        if per_key_limit <= 0 and global_limit <= 0:
            return

        moment = now or datetime.now()
        day = moment.date().isoformat()
        retry_after = _seconds_to_midnight(moment)

        with self._lock:
            global_day, global_count = self._global
            if global_day != day:
                global_day, global_count = day, 0

            key_day, key_count = self._per_principal.get(principal_id, (day, 0))
            if key_day != day:
                key_day, key_count = day, 0

            if global_limit > 0 and global_count >= global_limit:
                logger.warning("全站日额度用尽：%s/%s", global_count, global_limit)
                raise RateLimitError(
                    "全站今日生成额度已用完，请明天再试",
                    retry_after=retry_after,
                )
            if per_key_limit > 0 and key_count >= per_key_limit:
                logger.warning(
                    "日额度用尽 principal=%s %s/%s", principal_id, key_count, per_key_limit
                )
                raise RateLimitError(
                    f"今日生成额度已用完（{per_key_limit} 个/天），明日 00:00 重置",
                    retry_after=retry_after,
                )

            self._per_principal[principal_id] = (key_day, key_count + 1)
            self._global = (global_day, global_count + 1)

    def used(self, principal_id: str, *, now: datetime | None = None) -> int:
        """当日已用额度，便于测试与排障。"""
        day = (now or datetime.now()).date().isoformat()
        with self._lock:
            key_day, key_count = self._per_principal.get(principal_id, (day, 0))
        return key_count if key_day == day else 0

    def reset(self) -> None:
        with self._lock:
            self._per_principal.clear()
            self._global = ("", 0)


def _seconds_to_midnight(moment: datetime) -> int:
    """到次日 00:00 的秒数，用于 Retry-After。"""
    tomorrow = datetime.combine(moment.date() + timedelta(days=1), datetime.min.time())
    return max(1, int((tomorrow - moment).total_seconds()))


rate_limiter = RateLimiter()
concurrency_gate = ConcurrencyGate()
daily_quota = DailyQuota()


def ensure_owner(project_owner: str | None, principal: Principal) -> None:
    """归属校验：项目没有 owner（历史数据）时放行，否则必须匹配。

    不匹配时抛 404 而不是 403——不向调用方确认「这个 id 存在」，
    避免通过遍历 id 探测他人任务。
    """
    if project_owner is None or principal.is_anonymous:
        return
    if project_owner != principal.id:
        raise NotFoundError("项目不存在")
