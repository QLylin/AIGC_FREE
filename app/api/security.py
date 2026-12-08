"""鉴权、限流与并发闸门。

这个模块存在的理由很直接：提交一个任务会触发几十次付费 AI 调用，
接口如果裸奔，一条 `while true; do curl; done` 就能把账户余额刷爆。
所以这里做三层防护：

1. API Key 鉴权 —— 没有有效密钥一律 401。
2. 滑动窗口限流 —— 读接口与「提交任务」分开计数，后者严格得多。
3. 并发闸门 —— 全局与单身份的在跑任务数都有上限，超了直接 429 拒绝，
   而不是排队等着把余额烧完。
4. 日配额与视频段数预算 —— 分钟级限流挡不住「一天烧多少」，任务数配额又
   挡不住「一个任务 20 个分镜」；按段数预扣才真正贴着账单。

本模块只放**内存实现**（以及不涉及状态的鉴权工具）。内存实现是默认后端：
零依赖、便于本地与测试跑通，但多副本部署时每个进程各算一份，整体偏松。

精确的全局限流/配额/幂等需要跨进程共享状态，由 `app/infra/guards_redis.py`
提供 Redis 后端，`app/api/guards.py` 负责选择后端并在 Redis 故障时降级。

两种后端的方法签名完全一致（全部 async），调用方无需关心当前用的是哪种。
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
    """按身份维度的滑动窗口限流（内存实现）。"""

    WINDOW_SECONDS = 60.0

    def __init__(self) -> None:
        self._windows: dict[tuple[str, str], _Window] = {}

    async def check(self, scope: str, principal_id: str, limit: int) -> None:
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

    async def reset(self) -> None:
        self._windows.clear()


class ConcurrencyGate:
    """在跑任务数闸门：全局上限 + 单身份上限（内存实现）。"""

    def __init__(self) -> None:
        self._global: set[str] = set()
        self._by_principal: dict[str, set[str]] = {}

    async def acquire(self, project_id: str, principal_id: str, settings: Settings) -> None:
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

    async def release(self, project_id: str, principal_id: str | None = None) -> None:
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

    async def release_all(self, project_id: str) -> None:
        await self.release(project_id)

    async def inflight(self) -> int:
        return len(self._global)

    async def reset(self) -> None:
        self._global.clear()
        self._by_principal.clear()


class DailyQuota:
    """按自然日统计的提交配额（每身份 + 全站）。

    限流解决的是「一分钟内刷多少次」，解决不了「一天能烧多少钱」：
    即便限制每分钟 6 次，一个泄漏的 key 持续 24 小时也能提交 8640 次任务。
    真正的成本闸门必须落在「每天多少个任务」上，所以单独做一层。

    计数存在进程内存（内存实现），与限流、并发闸门同一口径：单进程精确，
    多副本各自计数（整体偏松但仍在）。要精确全局限额请把 GUARD_BACKEND 设为
    redis——那里用同一套自然日 key + 到期自动清零。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._per_principal: dict[str, tuple[str, int]] = {}
        self._global: tuple[str, int] = ("", 0)

    async def consume(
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

    async def used(self, principal_id: str, *, now: datetime | None = None) -> int:
        """当日已用额度，便于测试与排障。"""
        day = (now or datetime.now()).date().isoformat()
        with self._lock:
            key_day, key_count = self._per_principal.get(principal_id, (day, 0))
        return key_count if key_day == day else 0

    async def refund(self, principal_id: str, *, now: datetime | None = None) -> None:
        """退回一个名额，只用于「任务没真正落库/没被派发」的失败路径。

        正常完成或执行失败都不退：失败任务通常也已经调用了 LLM / 生图 / 配音，
        把额度退回去等于允许无限次「失败重试」把余额刷光。
        """
        day = (now or datetime.now()).date().isoformat()
        with self._lock:
            global_day, global_count = self._global
            if global_day == day:
                self._global = (global_day, max(0, global_count - 1))
            key_day, key_count = self._per_principal.get(principal_id, (day, 0))
            if key_day == day:
                self._per_principal[principal_id] = (key_day, max(0, key_count - 1))

    async def reset(self) -> None:
        with self._lock:
            self._per_principal.clear()
            self._global = ("", 0)


class VideoSegmentBudget:
    """按「视频段数」计的自然日预算闸门（内存实现）。

    `DailyQuota` 按任务数计，粒度太粗：一个任务是 1 段还是 20 段，成本差 20 倍，
    20 个任务/天可能就是 400 段视频。真正贴着账单走的是「视频接口被调了几次」，
    所以这里按段数单独计一层。

    关键在**提交时按 scene_count 预扣**，而不是等 worker 生成到第 N 个分镜才发现
    预算不够——那时候前面几段的钱已经花掉，任务还会失败，比直接拒绝提交更糟。

    预扣不自动退还：失败任务通常已经产生了 LLM / 生图 / 配音调用。只有仓储写入
    失败这类「一分钱都没花」的路径才由调用方显式 `refund`。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._per_principal: dict[str, tuple[str, int]] = {}
        self._global: tuple[str, int] = ("", 0)

    async def reserve(
        self,
        principal_id: str,
        segments: int,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> int:
        """预扣 segments 段预算；不足则抛 RateLimitError 且不改变任何计数。"""
        amount = max(0, int(segments))
        if amount == 0:
            return 0
        if per_key_limit <= 0 and global_limit <= 0:
            return amount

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

            if global_limit > 0 and global_count + amount > global_limit:
                logger.warning(
                    "全站视频段数预算不足：需要 %s，已用 %s/%s", amount, global_count, global_limit
                )
                raise RateLimitError(
                    f"全站今日视频预算不足：本次需 {amount} 段，剩余 {max(0, global_limit - global_count)} 段",
                    retry_after=retry_after,
                )
            if per_key_limit > 0 and key_count + amount > per_key_limit:
                logger.warning(
                    "视频段数预算不足 principal=%s 需要 %s 已用 %s/%s",
                    principal_id,
                    amount,
                    key_count,
                    per_key_limit,
                )
                raise RateLimitError(
                    f"今日视频预算不足：本次需 {amount} 段，剩余 {max(0, per_key_limit - key_count)} 段"
                    f"（每日 {per_key_limit} 段，明日 00:00 重置）",
                    retry_after=retry_after,
                )

            # 两个上限都校验通过后才落账，避免「全局够、单key不够」时留下脏计数
            self._per_principal[principal_id] = (key_day, key_count + amount)
            self._global = (global_day, global_count + amount)

        return amount

    async def refund(self, principal_id: str, segments: int, *, now: datetime | None = None) -> None:
        """退回预扣的段数（仅用于一分钱都没花的失败路径）。"""
        amount = max(0, int(segments))
        if amount == 0:
            return
        day = (now or datetime.now()).date().isoformat()
        with self._lock:
            global_day, global_count = self._global
            if global_day == day:
                self._global = (global_day, max(0, global_count - amount))
            key_day, key_count = self._per_principal.get(principal_id, (day, 0))
            if key_day == day:
                self._per_principal[principal_id] = (key_day, max(0, key_count - amount))

    async def used(self, principal_id: str, *, now: datetime | None = None) -> int:
        day = (now or datetime.now()).date().isoformat()
        with self._lock:
            key_day, key_count = self._per_principal.get(principal_id, (day, 0))
        return key_count if key_day == day else 0

    async def global_used(self, *, now: datetime | None = None) -> int:
        day = (now or datetime.now()).date().isoformat()
        with self._lock:
            global_day, global_count = self._global
        return global_count if global_day == day else 0

    async def remaining(
        self,
        principal_id: str,
        *,
        per_key_limit: int,
        global_limit: int,
        now: datetime | None = None,
    ) -> int:
        """还能再提交多少段（取个人与全站余额的较小值）。"""
        use_day = (now or datetime.now()).date().isoformat()
        with self._lock:
            key_day, key_count = self._per_principal.get(principal_id, (use_day, 0))
            global_day, global_count = self._global
        key_used = key_count if key_day == use_day else 0
        global_used = global_count if global_day == use_day else 0
        limits = [
            (limit, used)
            for limit, used in ((per_key_limit, key_used), (global_limit, global_used))
            if limit > 0
        ]
        if not limits:  # 两个上限都是 0，表示不限制
            return -1
        return max(0, min(limit - used for limit, used in limits))

    async def reset(self) -> None:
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
video_budget = VideoSegmentBudget()


def ensure_owner(project_owner: str | None, principal: Principal) -> None:
    """归属校验：项目没有 owner（历史数据）时放行，否则必须匹配。

    不匹配时抛 404 而不是 403——不向调用方确认「这个 id 存在」，
    避免通过遍历 id 探测他人任务。
    """
    if project_owner is None or principal.is_anonymous:
        return
    if project_owner != principal.id:
        raise NotFoundError("项目不存在")
