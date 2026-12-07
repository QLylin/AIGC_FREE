"""密钥策略测试：密钥只允许存在于 .env，其余文件一律通过 Settings 读取。

这类问题靠 code review 防不住——一次调试粘贴、一份示例配置就可能把真实密钥
带进仓库。所以用测试当护栏：仓库里出现形似真实密钥的字符串就直接失败。
"""

from __future__ import annotations

import re
from pathlib import Path

from app.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 扫描范围：源码、配置、文档、脚本；跳过依赖与运行时产物
SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".pytest_tmp",
    ".ruff_cache",
    ".venv",
    "venv",
    "storage",
    "logs",
    "dist",
}
SCAN_SUFFIXES = {
    ".py", ".md", ".txt", ".json", ".yml", ".yaml", ".ts", ".tsx",
    ".sh", ".toml", ".ini", ".example", ".sanitized",
}

# 真实密钥的特征（厂商前缀 + 足够长度），占位符如 sk-xxx 不会命中
SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"ark-[0-9a-fA-F-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]

# 配置里属于「密钥」的字段名
SECRET_SUFFIXES = ("_API_KEY", "_SECRET_KEY", "_ACCESS_KEY", "_TOKEN")


def _iter_files():
    for path in PROJECT_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.name == ".env":
            # 唯一允许存放密钥的文件
            continue
        if path.suffix.lower() in SCAN_SUFFIXES or path.name.endswith(".env.example"):
            yield path


def test_no_plaintext_secrets_outside_env() -> None:
    offenders: list[str] = []
    for path in _iter_files():
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pattern in SECRET_PATTERNS:
            if pattern.search(text):
                offenders.append(str(path.relative_to(PROJECT_ROOT)))
                break

    assert not offenders, f"以下文件疑似包含明文密钥，应改为从 .env / 环境变量读取：{offenders}"


def test_env_example_contains_no_secret_values() -> None:
    template = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")

    for line in template.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        name = name.strip()
        if name == "API_KEYS" or name.endswith(SECRET_SUFFIXES):
            assert value.strip() == "", f".env.example 中 {name} 必须留空，实际填了值"


def test_env_example_covers_all_secret_settings() -> None:
    """模板缺项会让新环境漏配密钥，且只能等到运行时才发现。"""
    template = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    declared = {
        line.split("=", 1)[0].strip()
        for line in template.splitlines()
        if "=" in line and not line.strip().startswith("#")
    }

    secret_fields = [
        name
        for name in Settings.model_fields
        if name == "API_KEYS" or name.endswith(SECRET_SUFFIXES)
    ]
    missing = [name for name in secret_fields if name not in declared]

    assert not missing, f".env.example 缺少密钥类配置项：{missing}"


def test_gitignore_excludes_env_file() -> None:
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")

    assert ".env" in gitignore


def test_dockerignore_excludes_env_file() -> None:
    """密钥文件不能进镜像层，否则任何拿到镜像的人都能读出密钥。"""
    dockerignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8")

    assert ".env" in dockerignore
