#!/usr/bin/env python3
"""从 .env 生成脱敏副本：只保留参数名与非敏感默认值，密钥一律清空。

用途：把「我这边配了哪些参数」分享给别人或存档，而不泄露任何凭证。

处理规则：
- 名称以 _API_KEY / _SECRET_KEY / _ACCESS_KEY / _TOKEN 结尾，或名为 API_KEYS → 值清空
- DATABASE_URL / REDIS_URL 中的密码段替换为 ***
- 绝对路径（Windows 盘符或 /home/...）替换为命令名或占位，避免泄露本机目录结构
- 注释与参数顺序原样保留

用法：
    python scripts/sanitize_env.py                 # 输出到 .env.sanitized
    python scripts/sanitize_env.py -o out.env      # 指定输出
    python scripts/sanitize_env.py --print         # 只打印到标准输出
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

SECRET_SUFFIXES = ("_API_KEY", "_SECRET_KEY", "_ACCESS_KEY", "_TOKEN")
SECRET_EXACT = {"API_KEYS"}

# scheme://user:password@host → scheme://user:***@host；用户名为空（redis://:pwd@）也要命中
URL_CREDENTIALS = re.compile(r"(?P<scheme>[a-z0-9+]+://[^:/@\s]*:)(?P<secret>[^@\s]+)(?=@)")
# Windows 绝对路径或 POSIX home 路径
WINDOWS_ABS = re.compile(r"^[A-Za-z]:[\\/]")
POSIX_HOME = re.compile(r"^(/home/|/Users/|~/)")


def is_secret(name: str) -> bool:
    return name in SECRET_EXACT or name.endswith(SECRET_SUFFIXES)


def sanitize_value(name: str, value: str) -> str:
    if not value:
        return value
    if is_secret(name):
        return ""
    masked = URL_CREDENTIALS.sub(r"\g<scheme>***", value)
    if masked != value:
        return masked
    if name.endswith("_BINARY") and (WINDOWS_ABS.match(value) or POSIX_HOME.match(value)):
        # 本机 ffmpeg 绝对路径对别人没有意义，回退成命令名
        return re.sub(r".*[\\/]", "", value).replace(".exe", "") or "ffmpeg"
    if WINDOWS_ABS.match(value) or POSIX_HOME.match(value):
        return "<your-path>"
    return value


def sanitize(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            lines.append(line)
            continue
        name, _, value = stripped.partition("=")
        lines.append(f"{name.strip()}={sanitize_value(name.strip(), value.strip())}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成脱敏版 .env")
    parser.add_argument("-i", "--input", default=str(PROJECT_ROOT / ".env"))
    parser.add_argument("-o", "--output", default=str(PROJECT_ROOT / ".env.sanitized"))
    parser.add_argument("--print", action="store_true", dest="to_stdout")
    args = parser.parse_args(argv)

    source = Path(args.input)
    if not source.is_file():
        print(f"找不到 {source}，请先 cp .env.example .env", file=sys.stderr)
        return 1

    result = sanitize(source.read_text(encoding="utf-8"))
    if args.to_stdout:
        sys.stdout.write(result)
        return 0

    target = Path(args.output)
    target.write_text(result, encoding="utf-8")
    print(f"已生成脱敏配置：{target}（密钥已清空，可直接分享）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
