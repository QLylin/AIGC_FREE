"""Celery 装配与启动命令契约测试。

`celery -A module:attribute` 里的 attribute 必须真实存在，写错时 worker 容器
会立刻退出，而这种错误单元测试发现不了——只有真正起 worker 才会暴露。
上次就是三处启动命令都写了不存在的 `app` 属性。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.workers import celery_app as celery_module

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STARTUP_FILES = [
    PROJECT_ROOT / "docker-compose.yml",
    PROJECT_ROOT / "scripts" / "dev.sh",
    PROJECT_ROOT / "README.md",
    PROJECT_ROOT / "docs" / "deployment.md",
]

# celery -A <module>:<attr>  或  -A <module>.<attr>
CELERY_APP_PATTERN = re.compile(r"-A\s+(?:app\.workers\.[\w.]+):(\w+)")


def test_celery_app_is_exported() -> None:
    assert hasattr(celery_module, "celery_app")


def test_app_alias_exists_for_legacy_commands() -> None:
    """保留 `app` 别名，兼容历史上写成 `:app` 的启动命令。"""
    assert hasattr(celery_module, "app")
    assert celery_module.app is celery_module.celery_app


@pytest.mark.parametrize("path", STARTUP_FILES, ids=lambda p: p.name)
def test_startup_commands_reference_existing_attribute(path: Path) -> None:
    if not path.is_file():
        pytest.skip(f"{path.name} 不存在")

    content = path.read_text(encoding="utf-8")
    attributes = CELERY_APP_PATTERN.findall(content)

    for attribute in attributes:
        assert hasattr(celery_module, attribute), (
            f"{path.name} 里的 celery -A 引用了 app.workers.celery_app:{attribute}，"
            f"但该模块没有 {attribute} 属性，worker 会启动失败"
        )


def test_task_time_limits_are_configured() -> None:
    """视频生成是分钟级任务，没有超时会永久占住 worker 槽位。"""
    conf = celery_module.celery_app.conf

    assert conf.task_soft_time_limit > 0
    assert conf.task_time_limit > conf.task_soft_time_limit


def test_late_ack_is_enabled_so_crashed_tasks_are_redelivered() -> None:
    assert celery_module.celery_app.conf.task_acks_late is True


def test_tasks_are_registered() -> None:
    from app.workers import tasks  # noqa: F401

    registered = celery_module.celery_app.tasks
    assert "pipeline.run" in registered
    assert "pipeline.cleanup" in registered


def test_beat_schedule_is_defined() -> None:
    from app.workers import beat  # noqa: F401

    schedule = celery_module.celery_app.conf.beat_schedule
    assert "cleanup-expired-artifacts" in schedule
    assert schedule["cleanup-expired-artifacts"]["task"] == "pipeline.cleanup"


def test_compose_services_have_restart_policy() -> None:
    """没有 restart 策略时容器退出后永不恢复，任务会永久卡在队列里。"""
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    for service in ("api:", "worker:", "beat:"):
        assert service in compose, f"compose 缺少 {service} 服务"

    assert compose.count("restart: unless-stopped") >= 3, (
        "api / worker / beat 三个服务都必须配置 restart 策略"
    )


def test_compose_worker_command_uses_valid_attribute() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "celery_app:celery_app" in compose
    assert "celery_app:app" not in compose
