"""就绪探针：`/health` 说"进程活着"，`/ready` 说"现在能接活"。

这两个混用是编排里最常见的坑：把依赖检查写进 liveness，数据库抖一下
整个集群开始反复重启，而重启对「数据库不可用」毫无帮助，还会把正在跑的
任务全部打断。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient

from app.config import Settings
from app.infra.bus import EventBus


def _ensure_storage(settings: Settings) -> None:
    Path(settings.LOCAL_STORAGE_DIR).mkdir(parents=True, exist_ok=True)


async def test_ready_reports_ok_in_memory_mode(
    client: AsyncClient,
    settings: Settings,
) -> None:
    _ensure_storage(settings)

    response = await client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"] == {"database": "ok", "redis": "ok", "storage": "ok"}


async def test_liveness_ignores_dependencies(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数据库挂了也不该让编排重启容器——重启解决不了依赖不可用。"""
    monkeypatch.setattr(settings, "REPOSITORY", "db")

    async def _boom(_: Settings) -> None:
        raise ConnectionError("db down")

    monkeypatch.setattr("app.api.readiness.ping_database", _boom)

    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/ready")).status_code == 503


async def test_ready_fails_when_database_is_down(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_storage(settings)
    monkeypatch.setattr(settings, "REPOSITORY", "db")

    async def _boom(_: Settings) -> None:
        raise ConnectionError("db down")

    monkeypatch.setattr("app.api.readiness.ping_database", _boom)

    response = await client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["database"] == "unavailable"
    # 探针无鉴权，响应里不能出现连接串或异常原文
    assert "db down" not in response.text


async def test_ready_fails_when_redis_is_down(
    client: AsyncClient,
    settings: Settings,
    bus: EventBus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_storage(settings)
    monkeypatch.setattr(settings, "EVENT_BUS", "redis")

    class _BrokenRedis:
        def ping(self) -> bool:
            raise ConnectionError("redis down")

    # redis 模式下 bus 才会暴露 client；这里直接塞一个会失败的桩
    bus.client = _BrokenRedis()  # type: ignore[attr-defined]

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["redis"] == "unavailable"


async def test_ready_fails_when_local_storage_dir_is_missing(
    client: AsyncClient,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = str(tmp_path / "no-such-dir")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", missing)

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["storage"] == "unavailable"


async def test_ready_rejects_incomplete_s3_config(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_storage(settings)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET", "bucket")
    # 预签名 URL 会过期，非 http 前缀的产物地址是不可用的
    monkeypatch.setattr(settings, "MEDIA_URL_PREFIX", "/media")

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["storage"] == "unavailable"


async def test_ready_accepts_complete_s3_config(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_storage(settings)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET", "bucket")
    monkeypatch.setattr(settings, "MEDIA_URL_PREFIX", "https://cdn.example.com")

    response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["storage"] == "ok"


async def test_ready_is_not_behind_auth(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K8s / 负载均衡不会带 X-API-Key，探针必须免鉴权。"""
    _ensure_storage(settings)
    monkeypatch.setattr(settings, "API_KEYS", "secret-key")

    assert (await client.get("/ready")).status_code == 200
    # 业务接口仍然要求鉴权
    assert (await client.get("/api/v1/videos")).status_code == 401
