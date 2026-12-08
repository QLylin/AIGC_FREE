"""启动自检：把「配置组合必然导致故障」的情况提前打出来。

这些问题不会让进程起不来，但会让系统「看起来在跑、实际不工作」：

- `QUEUE_BACKEND=celery` + `REPOSITORY=memory`：worker 是独立进程，看不到 API
  进程内存里的任务，用户提交后永远是「排队中」。
- `QUEUE_BACKEND=celery` + `EVENT_BUS=memory`：worker 的进度事件送不到 API，
  前端 SSE 一直停在初始状态。
- 没装中文字体却开着 AI 标识：`drawtext` 直接失败，合成环节报错。

容器编排里已经用 environment 强制覆盖了前两条，但本机直跑、K8s、其他部署方式
仍然会踩，所以放到进程启动时检查一次。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings
from app.services.ai_label import detect_font_file

logger = logging.getLogger(__name__)

ERROR = "error"
WARNING = "warning"


@dataclass(frozen=True)
class Finding:
    level: str
    message: str


def check_config(settings: Settings, *, font_file: str | None = None) -> list[Finding]:
    """返回配置问题清单。`font_file` 传空串可跳过字体探测（测试用）。"""
    findings: list[Finding] = []

    if not settings.auth_enabled:
        findings.append(
            Finding(
                WARNING,
                "API_KEYS 未配置：鉴权关闭，所有付费接口无需密钥即可调用。"
                "仅限本地开发，生产环境必须配置。",
            )
        )

    if settings.QUEUE_BACKEND == "celery" and settings.REPOSITORY == "memory":
        findings.append(
            Finding(
                ERROR,
                "QUEUE_BACKEND=celery 但 REPOSITORY=memory：worker 是独立进程，"
                "看不到 API 进程内存中的任务，提交后会永久停在排队状态。请改 REPOSITORY=db。",
            )
        )

    if settings.QUEUE_BACKEND == "celery" and settings.EVENT_BUS == "memory":
        findings.append(
            Finding(
                ERROR,
                "QUEUE_BACKEND=celery 但 EVENT_BUS=memory：worker 的进度事件无法跨进程送达，"
                "前端 SSE 永远收不到更新。请改 EVENT_BUS=redis。",
            )
        )

    if settings.REPOSITORY == "db" and not settings.DATABASE_URL:
        findings.append(
            Finding(ERROR, "REPOSITORY=db 但 DATABASE_URL 为空，仓储无法初始化。")
        )

    if settings.STORAGE_BACKEND not in {"local", "s3"}:
        findings.append(
            Finding(
                ERROR,
                f"STORAGE_BACKEND={settings.STORAGE_BACKEND} 不是合法值（local | s3）。",
            )
        )

    if settings.STORAGE_BACKEND == "s3":
        if not settings.S3_BUCKET:
            findings.append(
                Finding(ERROR, "STORAGE_BACKEND=s3 但 S3_BUCKET 为空，产物无处存放。")
            )
        # 预签名 URL 会过期，存进数据库的产物地址第二天就 403，
        # 所以 s3 模式必须有一个固定的 CDN / 公开桶域名。
        if not settings.MEDIA_URL_PREFIX.startswith(("http://", "https://")):
            findings.append(
                Finding(
                    ERROR,
                    f"STORAGE_BACKEND=s3 但 MEDIA_URL_PREFIX={settings.MEDIA_URL_PREFIX!r} "
                    "不是 http(s) 地址。请填 CDN 或公开桶域名，否则前端拿到的产物地址会失效。",
                )
            )
        try:
            import boto3  # noqa: F401
        except ImportError:
            findings.append(
                Finding(ERROR, "STORAGE_BACKEND=s3 但未安装 boto3，上传会直接失败。")
            )

    if settings.GUARD_BACKEND not in {"memory", "redis"}:
        findings.append(
            Finding(
                ERROR,
                f"GUARD_BACKEND={settings.GUARD_BACKEND} 不是合法值（memory | redis），"
                "将按 memory 处理。",
            )
        )
    elif settings.GUARD_BACKEND == "memory" and settings.QUEUE_BACKEND == "celery":
        # 这是最容易踩的一条：多副本跑着 celery，护栏却各算一份。
        # 不报 error（单副本 celery 完全合法），但必须说清后果。
        findings.append(
            Finding(
                WARNING,
                "QUEUE_BACKEND=celery 但 GUARD_BACKEND=memory：每个副本各自计数，"
                "限流/日配额/视频段数预算与幂等都会被放大 N 倍。多副本请改 GUARD_BACKEND=redis。",
            )
        )

    if settings.GUARD_BACKEND == "redis" and not settings.REDIS_URL:
        findings.append(
            Finding(ERROR, "GUARD_BACKEND=redis 但 REDIS_URL 为空，护栏无处存放。")
        )

    if settings.BGM_PATH and not Path(settings.BGM_PATH).exists():
        # 不报 error：合成会自动降级为无 BGM，只是配了却没生效容易让人以为功能坏了
        findings.append(
            Finding(
                WARNING,
                f"BGM_PATH 指向的文件不存在：{settings.BGM_PATH}。本次合成将不带背景音乐。",
            )
        )

    if settings.VIDEO_MODE not in {"image2video", "text2video"}:
        findings.append(
            Finding(
                ERROR,
                f"VIDEO_MODE={settings.VIDEO_MODE} 不是合法值（image2video | text2video）。",
            )
        )

    if not settings.AI_LABEL_ENABLED:
        findings.append(
            Finding(
                WARNING,
                "AI_LABEL_ENABLED=false：成片缺少法定 AI 生成标识，仅限内部测试使用。",
            )
        )
    else:
        resolved = font_file if font_file is not None else detect_font_file()
        if not resolved:
            findings.append(
                Finding(
                    ERROR,
                    "未找到中文字体：显式 AI 标识的 drawtext 会失败或显示方块，合成可能中断。"
                    "请安装中文字体（容器内置 fonts-noto-cjk）或配置 AI_LABEL_FONT_FILE。",
                )
            )

    return findings


def run_preflight(settings: Settings, *, font_file: str | None = None) -> list[Finding]:
    """检查并把问题写进日志。error 级只告警不阻止启动，避免把本地调试也堵死。"""
    findings = check_config(settings, font_file=font_file)
    for finding in findings:
        level = logging.ERROR if finding.level == ERROR else logging.WARNING
        logger.log(level, "配置自检：%s", finding.message)
    if not findings:
        logger.info("配置自检通过")
    return findings
