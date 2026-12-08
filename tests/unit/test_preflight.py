"""启动自检测试。

这些配置错误不会让进程崩溃，只会让系统静默失效——比如 memory 仓储配 celery 队列，
用户提交后任务永远停在排队。所以必须有断言把这类组合钉住。
"""

from __future__ import annotations

import logging
from pathlib import Path

from app.config import Settings
from app.infra import preflight
from app.infra.preflight import ERROR, WARNING, check_config, run_preflight


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "API_KEYS": "k1",
        "REPOSITORY": "db",
        "EVENT_BUS": "redis",
        "QUEUE_BACKEND": "celery",
        # 多副本 celery 部署必须让护栏走 Redis，否则每个副本各算一份额度
        "GUARD_BACKEND": "redis",
        "DATABASE_URL": "postgresql+asyncpg://u:p@h:5432/d",
        "AI_LABEL_ENABLED": True,
        "VIDEO_MODE": "image2video",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def _levels(findings: list[preflight.Finding]) -> list[str]:
    return [f.level for f in findings]


def _messages(findings: list[preflight.Finding]) -> str:
    return " ".join(f.message for f in findings)


def test_production_combo_is_clean() -> None:
    findings = check_config(_settings(), font_file="/usr/share/fonts/x.ttf")

    assert findings == []


def test_missing_api_keys_warns_about_open_paid_endpoints() -> None:
    findings = check_config(_settings(API_KEYS=""), font_file="/f.ttf")

    assert WARNING in _levels(findings)
    assert "API_KEYS" in _messages(findings)


def test_celery_with_memory_guards_warns_about_multiplied_quota() -> None:
    """多副本 + 内存护栏 = N 倍额度，这不致命但必须说出来。"""
    findings = check_config(_settings(GUARD_BACKEND="memory"), font_file="/f.ttf")

    assert WARNING in _levels(findings)
    assert "GUARD_BACKEND=redis" in _messages(findings)
    assert not [f for f in findings if f.level == ERROR]


def test_invalid_guard_backend_is_an_error() -> None:
    findings = check_config(_settings(GUARD_BACKEND="sqlite"), font_file="/f.ttf")

    assert ERROR in _levels(findings)
    assert "GUARD_BACKEND" in _messages(findings)


def test_redis_guards_without_url_is_an_error() -> None:
    findings = check_config(_settings(GUARD_BACKEND="redis", REDIS_URL=""), font_file="/f.ttf")

    assert ERROR in _levels(findings)
    assert "REDIS_URL" in _messages(findings)


def test_celery_with_memory_repository_is_an_error() -> None:
    """worker 看不到 API 进程的内存仓储，任务会永久排队。"""
    findings = check_config(_settings(REPOSITORY="memory"), font_file="/f.ttf")

    assert ERROR in _levels(findings)
    assert "REPOSITORY=db" in _messages(findings)


def test_celery_with_memory_bus_is_an_error() -> None:
    findings = check_config(_settings(EVENT_BUS="memory"), font_file="/f.ttf")

    assert ERROR in _levels(findings)
    assert "EVENT_BUS=redis" in _messages(findings)


def test_memory_mode_without_celery_is_fine_for_local_dev() -> None:
    findings = check_config(
        _settings(
            REPOSITORY="memory",
            EVENT_BUS="memory",
            QUEUE_BACKEND="memory",
            DATABASE_URL="",
            API_KEYS="local",
        ),
        font_file="/f.ttf",
    )

    assert findings == [], "本地全内存模式是合法组合，不应报错"


def test_disabled_ai_label_warns() -> None:
    findings = check_config(_settings(AI_LABEL_ENABLED=False), font_file="/f.ttf")

    assert WARNING in _levels(findings)
    assert "AI_LABEL_ENABLED" in _messages(findings)


def test_missing_font_blocks_ai_label() -> None:
    findings = check_config(_settings(), font_file="")

    assert ERROR in _levels(findings)
    assert "字体" in _messages(findings)


def test_s3_storage_without_bucket_is_an_error() -> None:
    findings = check_config(
        _settings(STORAGE_BACKEND="s3", S3_BUCKET=""), font_file="/f.ttf"
    )

    assert ERROR in _levels(findings)
    assert "S3_BUCKET" in _messages(findings)


def test_s3_storage_requires_public_url_prefix() -> None:
    """预签名 URL 会过期，产物地址必须来自固定域名。"""
    findings = check_config(
        _settings(
            STORAGE_BACKEND="s3",
            S3_BUCKET="bucket",
            MEDIA_URL_PREFIX="/media",
        ),
        font_file="/f.ttf",
    )

    assert ERROR in _levels(findings)
    assert "MEDIA_URL_PREFIX" in _messages(findings)


def test_s3_storage_with_cdn_prefix_is_clean() -> None:
    findings = check_config(
        _settings(
            STORAGE_BACKEND="s3",
            S3_BUCKET="bucket",
            MEDIA_URL_PREFIX="https://cdn.example.com",
        ),
        font_file="/f.ttf",
    )

    assert ERROR not in _levels(findings)


def test_unknown_storage_backend_is_an_error() -> None:
    findings = check_config(_settings(STORAGE_BACKEND="oss"), font_file="/f.ttf")

    assert ERROR in _levels(findings)
    assert "STORAGE_BACKEND" in _messages(findings)


def test_missing_bgm_file_warns_but_does_not_block(tmp_path: Path) -> None:
    """BGM 配错路径时合成会降级，不该拦住启动，但必须让人知道没生效。"""
    findings = check_config(
        _settings(BGM_PATH=str(tmp_path / "nope.mp3")), font_file="/f.ttf"
    )

    assert _levels(findings) == [WARNING]
    assert "BGM_PATH" in _messages(findings)


def test_existing_bgm_file_is_clean(tmp_path: Path) -> None:
    bgm = tmp_path / "bgm.mp3"
    bgm.write_bytes(b"fake")

    findings = check_config(_settings(BGM_PATH=str(bgm)), font_file="/f.ttf")

    assert findings == []


def test_invalid_video_mode_is_an_error() -> None:
    findings = check_config(_settings(VIDEO_MODE="hybrid"), font_file="/f.ttf")

    assert ERROR in _levels(findings)
    assert "VIDEO_MODE" in _messages(findings)


def test_run_preflight_logs_errors(caplog) -> None:  # type: ignore[no-untyped-def]
    with caplog.at_level(logging.WARNING, logger="app.infra.preflight"):
        run_preflight(_settings(REPOSITORY="memory"), font_file="/f.ttf")

    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert "REPOSITORY=db" in caplog.text


def test_font_detection_used_when_not_injected(monkeypatch, tmp_path: Path) -> None:
    """不传 font_file 时应走真实探测；探测到字体则不应报字体错误。"""
    fake_font = tmp_path / "f.ttf"
    fake_font.write_bytes(b"\x00")
    monkeypatch.setattr(preflight, "detect_font_file", lambda: str(fake_font))

    findings = check_config(_settings())

    assert findings == []
