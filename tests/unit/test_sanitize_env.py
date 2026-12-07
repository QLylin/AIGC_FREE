"""脱敏脚本测试：分享出去的配置不能带任何凭证或本机路径。

注意：样例里的假密钥用运行时拼接，避免仓库里出现形似真实密钥的字符串
（有专门的 key 泄漏扫描测试会把这些当成违规）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]

FAKE_SF_KEY = "sk-" + "a" * 24
FAKE_VENDOR_KEY = "vendor-" + "x" * 24
FAKE_SECRET = "super" + "secret"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "sanitize_env", PROJECT_ROOT / "scripts" / "sanitize_env.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sanitize_env = _load_module()


SAMPLE = (
    "# 注释保留\n"
    "APP_NAME=demo\n"
    f"SILICONFLOW_API_KEY={FAKE_SF_KEY}\n"
    f"EXAMPLE_API_KEY={FAKE_VENDOR_KEY}\n"
    "API_KEYS=key-a,key-b\n"
    f"KLING_SECRET_KEY={FAKE_SECRET}\n"
    "DATABASE_URL=postgresql+asyncpg://app:pa55word@localhost:5432/aigc\n"
    "REDIS_URL=redis://:redispass@localhost:6379/0\n"
    "FFMPEG_BINARY=C:\\\\Users\\\\me\\\\ffmpeg.exe\n"
    "LOCAL_STORAGE_DIR=D:\\\\data\\\\aigc\n"
    "DEFAULT_STYLE=cinematic\n"
)


def test_secrets_are_blanked() -> None:
    result = sanitize_env.sanitize(SAMPLE)

    for name in ("SILICONFLOW_API_KEY", "EXAMPLE_API_KEY", "API_KEYS", "KLING_SECRET_KEY"):
        assert f"{name}=\n" in result, f"{name} 必须被清空"
    assert FAKE_SF_KEY not in result
    assert FAKE_VENDOR_KEY not in result
    assert FAKE_SECRET not in result


def test_url_credentials_are_masked() -> None:
    result = sanitize_env.sanitize(SAMPLE)

    assert "pa55word" not in result
    assert "redispass" not in result
    assert "postgresql+asyncpg://app:***@localhost" in result
    assert "redis://:***@localhost" in result


def test_machine_specific_paths_are_normalized() -> None:
    result = sanitize_env.sanitize(SAMPLE)

    assert "Users" not in result
    assert "FFMPEG_BINARY=ffmpeg" in result
    assert "LOCAL_STORAGE_DIR=<your-path>" in result


def test_comments_and_plain_values_survive() -> None:
    result = sanitize_env.sanitize(SAMPLE)

    assert "# 注释保留" in result
    assert "APP_NAME=demo" in result
    assert "DEFAULT_STYLE=cinematic" in result


def test_output_is_idempotent() -> None:
    once = sanitize_env.sanitize(SAMPLE)
    twice = sanitize_env.sanitize(once)

    assert once == twice
