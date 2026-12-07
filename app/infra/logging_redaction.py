"""日志脱敏：保证密钥永远不会以明文落到日志里。

为什么需要这一层：密钥「只在 .env 里」并不等于「只在 .env 里出现」。
实际运行中至少有三条路径会把密钥带出来：

1. SSE 事件流只能用 query 传密钥（浏览器 EventSource 不支持自定义头），
   于是 `GET /api/v1/videos/xxx/events?api_key=...` 会被访问日志整行记下。
2. 异常栈里的请求对象、第三方 SDK 的 debug 日志，可能带上 Authorization。
3. 开发者本地调试时的 `logger.debug(headers)`。

脱敏放在 logging 层而不是逐处改调用点，是因为新增日志很容易忘，而过滤器
一旦挂在 logger 上就是全局兜底。已知密钥做精确替换，未知密钥靠厂商前缀
正则兜底——后者能覆盖「读到配置前就已经打印」的情况。
"""

from __future__ import annotations

import logging
import re

PLACEHOLDER = "<redacted>"

# 带前缀的形态：保留前缀（api_key= 这类参数名对排障有用），只打码值。
_PREFIX_PATTERNS: tuple[re.Pattern[str], ...] = (
    # api_key=xxx（SSE query 通道）
    re.compile(r"(?i)(api[_-]?key=)([^&\s\"'<>]+)"),
    # Authorization: Bearer xxx
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([^\s\"',}]+)"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)([^\s\"',}]+)"),
)

# 裸串形态：整段替换。少了这一类，「配置还没读到就打印」的场景会漏。
_BARE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
)

_installed = False
_known_cache: tuple[str, ...] | None = None


def redact(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """把已知密钥与符合前缀特征的串替换成占位符。"""

    result = text
    for secret in extra_secrets:
        if secret:
            result = result.replace(secret, PLACEHOLDER)
    for pattern in _PREFIX_PATTERNS:
        result = pattern.sub(lambda m: m.group(1) + PLACEHOLDER, result)
    for pattern in _BARE_PATTERNS:
        result = pattern.sub(PLACEHOLDER, result)
    return result


class RedactionFilter(logging.Filter):
    """改写 LogRecord，而不是丢弃——保留行号与上下文便于排障。"""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(str(record.msg), self._secrets)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._scrub(v) for k, v in record.args.items()}
            else:
                record.args = tuple(self._scrub(v) for v in record.args)
        return True

    def _scrub(self, value: object) -> object:
        # 非字符串（数字、对象）原样返回，避免 %d 之类格式化炸掉
        if isinstance(value, str):
            return redact(value, self._secrets)
        return value


def known_secrets() -> tuple[str, ...]:
    """从配置里取出所有真实密钥，用于「无前缀密钥」的精确打码。

    结果做了缓存：这段代码在每个失败分支都会跑，不能每次都遍历配置。
    """

    global _known_cache
    if _known_cache is not None:
        return _known_cache
    try:
        from app.config import get_settings

        settings = get_settings()
        values = (
            settings.OPENAI_API_KEY,
            settings.KLING_ACCESS_KEY,
            settings.KLING_SECRET_KEY,
            settings.SILICONFLOW_API_KEY,
            *settings.api_key_list,
        )
        _known_cache = tuple(v for v in values if v)
    except Exception:  # 配置不可用时不阻塞调用方，退化为前缀正则
        _known_cache = ()
    return _known_cache


def redact_known(text: str) -> str:
    """用配置中的真实密钥做一次脱敏。失败信息落库/回传前必须过这一层。"""

    return redact(text, known_secrets())


def install(secrets: tuple[str, ...] = (), *, force: bool = False) -> bool:
    """给 root 与 uvicorn/celery 的 logger 挂上过滤器。重复调用安全。"""

    global _installed
    if _installed and not force:
        return False

    log_filter = RedactionFilter(secrets)
    targets = ["", "uvicorn", "uvicorn.access", "uvicorn.error", "celery", "app"]
    for name in targets:
        logger = logging.getLogger(name)
        # 避免热重载/多次启动时叠加
        if any(isinstance(f, RedactionFilter) for f in logger.filters):
            continue
        logger.addFilter(log_filter)

    _installed = True
    return True
