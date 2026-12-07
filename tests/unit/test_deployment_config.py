"""部署配置契约测试。

这些问题不会在单元测试里自然暴露，但会让容器一上线就废掉：

- 镜像没装中文字体 → drawtext 报错，合规标识直接让合成失败
- 镜像没带 migrations → `alembic upgrade head` 找不到脚本，表建不出来
- compose 沿用 .env 的 localhost / memory → api 与 worker 各持一份内存仓储，
  提交的任务永远查不到，表现为「任务一直排队」
- 迁移靠人手动 exec → 首次部署稍一疏忽就是 500

所以这里对 Dockerfile / compose / deploy.sh 做最小契约断言。
"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _read(rel: str) -> str:
    return (PROJECT_ROOT / rel).read_text(encoding="utf-8")


# ---------------- 镜像 ----------------

def test_image_installs_cjk_fonts_for_ai_label() -> None:
    """AI 标识的文字是中文，镜像缺中文字体时 drawtext 会失败。"""
    dockerfile = _read("Dockerfile")

    assert "fonts-noto-cjk" in dockerfile


def test_image_carries_migration_scripts() -> None:
    dockerfile = _read("Dockerfile")

    assert "alembic.ini" in dockerfile
    assert "migrations" in dockerfile


def test_image_ships_application_code_into_site_packages() -> None:
    """`pip install .` 需要 app 包在场，否则构建出的镜像里没有可导入的包。"""
    dockerfile = _read("Dockerfile")

    copy_app = dockerfile.find("COPY app ./app")
    pip_install = dockerfile.find("pip install")
    assert copy_app != -1, "Dockerfile 必须先拷贝 app 目录"
    assert pip_install != -1
    assert copy_app < pip_install, "必须先 COPY app 再 pip install ."


# ---------------- compose ----------------

def test_compose_runs_migration_before_app_services() -> None:
    compose = _read("docker-compose.yml")

    assert "migrate:" in compose
    assert "alembic upgrade head" in compose
    # api 与 worker 都不能在迁移完成前启动
    assert compose.count("condition: service_completed_successfully") >= 2


def test_compose_overrides_localhost_and_memory_mode() -> None:
    """容器内必须连服务名，且必须切到 db/redis/celery，否则两个进程看不到彼此的数据。"""
    compose = _read("docker-compose.yml")

    assert "REPOSITORY: db" in compose
    assert "EVENT_BUS: redis" in compose
    assert "QUEUE_BACKEND: celery" in compose
    assert "@postgres:5432" in compose
    assert "redis://redis:6379" in compose


def test_compose_does_not_bind_localhost_database_in_containers() -> None:
    compose = _read("docker-compose.yml")

    assert "@localhost:5432" not in compose
    assert "REDIS_URL: redis://localhost" not in compose


# ---------------- 部署脚本 ----------------

def test_deploy_script_refuses_unauthorized_deployment() -> None:
    """没有 API_KEYS 就上线等于公开付费接口，脚本必须直接拒绝。"""
    script = _read("scripts/deploy.sh")

    assert "API_KEYS" in script
    assert "exit 1" in script


def test_deploy_script_no_longer_needs_manual_migration() -> None:
    """迁移已由 compose 的 migrate 服务承担，脚本里只做版本校验。"""
    script = _read("scripts/deploy.sh")

    assert "alembic current" in script
    assert "alembic upgrade head" not in script
