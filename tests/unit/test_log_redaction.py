"""日志脱敏测试：密钥一旦进日志必须不可读。"""

from __future__ import annotations

import logging

from app.infra.logging_redaction import PLACEHOLDER, RedactionFilter, install, redact

# 拼接构造：仓库里的密钥扫描护栏不允许出现完整形态的假密钥
FAKE_KEY = "sk-" + "testabcdef0123456789"
AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


def test_redacts_vendor_prefix_keys() -> None:
    text = f"call failed with key {FAKE_KEY} and {AWS_KEY}"
    out = redact(text)
    assert FAKE_KEY not in out
    assert AWS_KEY not in out
    assert PLACEHOLDER in out


def test_redacts_sse_query_key_but_keeps_param_name() -> None:
    """SSE 的密钥在 query 里，这是最容易漏进访问日志的一条路径。"""

    out = redact("GET /api/v1/videos/abc/events?api_key=super-secret-value&x=1 HTTP/1.1")
    assert "super-secret-value" not in out
    assert "api_key=" in out
    assert "&x=1" in out


def test_redacts_bearer_and_header_form() -> None:
    assert "abc123" not in redact("Authorization: Bearer abc123")
    assert "abc123" not in redact("X-API-Key: abc123")


def test_known_secrets_are_replaced_even_without_prefix() -> None:
    """内部签发的 key 可能没有任何厂商前缀，只能靠精确值替换。"""

    out = redact("using smoke-key-a to call", ("smoke-key-a",))
    assert "smoke-key-a" not in out


def test_filter_scrubs_message_and_percent_args() -> None:
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="x",
        lineno=1,
        msg="%s - %s",
        args=("127.0.0.1", f"/events?api_key={FAKE_KEY}"),
        exc_info=None,
    )
    RedactionFilter((FAKE_KEY,)).filter(record)
    rendered = record.getMessage()
    assert FAKE_KEY not in rendered
    assert "127.0.0.1" in rendered  # 非密钥参数照常保留


def test_filter_keeps_non_string_args_intact() -> None:
    """%d 需要数字，把参数一律转成 str 会让格式化直接抛异常。"""

    record = logging.LogRecord(
        name="app", level=logging.INFO, pathname="x", lineno=1,
        msg="took %d ms with %s", args=(120, FAKE_KEY), exc_info=None,
    )
    RedactionFilter((FAKE_KEY,)).filter(record)
    assert record.args[0] == 120
    assert FAKE_KEY not in record.getMessage()


def test_install_is_idempotent() -> None:
    install(("k1",), force=True)
    install(("k1",), force=True)
    filters = [f for f in logging.getLogger("uvicorn.access").filters if isinstance(f, RedactionFilter)]
    assert len(filters) == 1, "重复安装不应叠加多个过滤器"


class _BoomScript:
    """模拟厂商异常：错误文本里带着完整请求 URL 与密钥。"""

    async def build_storyboard(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError(f"POST https://api.example.com/v1/video?api_key={FAKE_KEY} failed")


async def test_pipeline_failure_message_is_redacted() -> None:
    """失败原文会进库、进 SSE、进接口响应，必须在这里打码。"""

    from app.core.pipeline import VideoPipeline
    from app.domain.models import TaskStatus, VideoProject
    from app.infra.bus import EventBus

    class _Noop:
        async def generate_all(self, *a, **k):  # noqa: ANN002, ANN003
            return a[0] if a else []

        async def compose(self, *a, **k):  # noqa: ANN002, ANN003
            return "fake://out.mp4"

    pipeline = VideoPipeline(
        script=_BoomScript(),  # type: ignore[arg-type]
        image=_Noop(),  # type: ignore[arg-type]
        video=_Noop(),  # type: ignore[arg-type]
        audio=_Noop(),  # type: ignore[arg-type]
        compose=_Noop(),  # type: ignore[arg-type]
        bus=EventBus(),
    )
    project = await pipeline.run(VideoProject(topic="x", scene_count=1))

    assert project.status == TaskStatus.FAILED
    assert FAKE_KEY not in (project.error or ""), project.error
    assert "api_key=" in (project.error or ""), "参数名应保留，便于排障"
