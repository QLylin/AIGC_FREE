"""内测上线防护：限流、并发保护、配额账本与磁盘水位。

全部为单进程内存/本地文件实现（与项目当前单实例运行方式一致），
阈值都可用环境变量覆盖，默认值按邀请制内测给出。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path


def env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------- 阈值（内测默认）
RATE_WINDOW = max(10, env_int("AIGC_RL_WINDOW", 60))
RATE_GENERAL = env_int("AIGC_RL_GENERAL", 600)
RATE_GENERATE = env_int("AIGC_RL_GENERATE", 30)
RATE_UPLOAD = env_int("AIGC_RL_UPLOAD", 60)
RATE_LOGIN = env_int("AIGC_RL_LOGIN", 15)
MAX_INFLIGHT_PER_OWNER = max(1, env_int("AIGC_MAX_INFLIGHT_PER_OWNER", 4))
VIDEO_QUEUE_MAX = max(1, env_int("AIGC_VIDEO_QUEUE_MAX", 20))

RETENTION_HOURS = max(1, env_int("AIGC_RETENTION_HOURS", 24))
OWNER_SESSIONS_MAX = max(1, env_int("AIGC_MAX_SESSIONS_PER_OWNER", 30))
OWNER_CANVAS_MAX = max(1, env_int("AIGC_MAX_CANVAS_PER_OWNER", 30))
OWNER_DISK_MB = max(1, env_int("AIGC_OWNER_DISK_MB", 1024))
DAILY_UPLOAD_MB = max(1, env_int("AIGC_DAILY_UPLOAD_MB", 300))
DISK_WATERMARK_MB = max(0, env_int("AIGC_DISK_WATERMARK_MB", 500))

_GEN_PREFIXES = (
    "/api/generate", "/api/plan", "/api/agent", "/api/storyboard/", "/api/script/",
    "/api/prompt/optimize", "/api/shot/", "/api/canvas/node", "/api/canvas/extend",
    "/api/canvas/compose", "/api/compose", "/api/canvas/import-session",
    "/api/canvas/apply-audio", "/api/subtitle/", "/api/audio/", "/api/jobs",
)
_UPLOAD_PREFIXES = ("/api/upload/", "/api/library/upload", "/api/canvas/upload")


def classify(path: str, method: str = "POST") -> str | None:
    """把 API 路径归类到限流桶；不消耗配额的读接口返回 None。"""
    if not path.startswith("/api/"):
        return None
    if path.startswith("/api/auth/") or path in ("/api/config", "/api/health"):
        return None
    if path.startswith(_UPLOAD_PREFIXES):
        return "upload"
    if method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith(_GEN_PREFIXES):
        return "gen"
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        return "general"
    return None


class RateLimiter:
    """按 key 的滑动窗口限流（线程安全，单进程）。"""

    def __init__(self) -> None:
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window: float = RATE_WINDOW) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - window
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry = max(1, int(window - (now - q[0])) + 1)
                return False, retry
            q.append(now)
            if len(self._hits) > 6000:
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
                    self._hits.pop(k, None)
        return True, 0


class ConcurrencyGuard:
    """单账号并发重请求保护，避免一个账号开多标签页把生成/上传打满。"""

    def __init__(self) -> None:
        self._active: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def try_enter(self, owner: str, limit: int = MAX_INFLIGHT_PER_OWNER) -> bool:
        with self._lock:
            if self._active.get(owner, 0) >= limit:
                return False
            self._active[owner] = self._active.get(owner, 0) + 1
            return True

    def leave(self, owner: str) -> None:
        with self._lock:
            n = self._active.get(owner, 0)
            if n <= 1:
                self._active.pop(owner, None)
            else:
                self._active[owner] = n - 1


class QuotaStore:
    """每日上传字节账本（落盘到工作目录，重启不丢）。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    @staticmethod
    def today() -> str:
        return time.strftime("%Y%m%d")

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _save(self, data: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / f".quota-{uuid.uuid4().hex[:8]}.tmp"
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:  # noqa: BLE001
            pass

    def used(self, owner: str, day: str | None = None) -> int:
        day = day or self.today()
        with self._lock:
            data = self._load()
            rec = (data.get("uploads") or {}).get(owner) or {}
            return int(rec.get("bytes") or 0) if rec.get("day") == day else 0

    def add(self, owner: str, n: int, day: str | None = None) -> int:
        day = day or self.today()
        n = max(0, int(n or 0))
        with self._lock:
            data = self._load()
            uploads = data.get("uploads")
            if not isinstance(uploads, dict):
                uploads = {}
            rec = uploads.get(owner) or {}
            total = int(rec.get("bytes") or 0) if rec.get("day") == day else 0
            total += n
            uploads[owner] = {"day": day, "bytes": total}
            if len(uploads) > 5000:
                uploads = {k: v for k, v in uploads.items()
                           if isinstance(v, dict) and v.get("day") == day}
            data["uploads"] = uploads
            self._save(data)
            return total


def disk_free_mb(path: Path | str) -> float:
    try:
        return shutil.disk_usage(str(path)).free / 1048576.0
    except Exception:  # noqa: BLE001
        return 999999.0
