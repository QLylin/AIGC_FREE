"""API 集成测试：全接口、错误体与 SSE 终态。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from httpx import AsyncClient

from app.config import Settings
from app.domain.models import TaskStatus
from app.infra.bus import EventBus
from app.infra.db import InMemoryVideoProjectRepository


async def test_health(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_create_runs_pipeline_to_completion(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/videos",
        json={"topic": "一只猫在赛博城市里漫步", "style": "cinematic", "scene_count": 2},
    )

    assert response.status_code == 202
    project_id = response.json()["id"]

    detail = (await client.get(f"/api/v1/videos/{project_id}")).json()
    assert detail["status"] == "completed"
    assert detail["output_url"] == f"/media/{project_id}.mp4"
    assert len(detail["scenes"]) == 2
    assert all(scene["image_url"] and scene["video_url"] for scene in detail["scenes"])


async def test_list_returns_items_and_total(client: AsyncClient) -> None:
    for index in range(2):
        await client.post("/api/v1/videos", json={"topic": f"主题 {index}", "scene_count": 1})

    response = await client.get("/api/v1/videos", params={"limit": 10, "offset": 0})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert len(body["items"]) == 2


async def test_unknown_project_returns_not_found(client: AsyncClient) -> None:
    response = await client.get("/api/v1/videos/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "not_found"
    assert body["request_id"]


async def test_validation_error_shape(client: AsyncClient) -> None:
    response = await client.post("/api/v1/videos", json={"topic": "", "scene_count": 99})

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "validation_error"
    assert body["details"]


async def test_cancel_then_conflict(
    client: AsyncClient,
    repository: InMemoryVideoProjectRepository,
    make_project: Any,
) -> None:
    project = make_project(status=TaskStatus.PENDING)
    await repository.create(project)

    cancelled = await client.post(f"/api/v1/videos/{project.id}/cancel")
    assert cancelled.status_code == 202
    assert cancelled.json()["status"] == "cancelled"

    again = await client.post(f"/api/v1/videos/{project.id}/cancel")
    assert again.status_code == 409
    assert again.json()["code"] == "conflict"


async def test_cancel_unknown_project_returns_not_found(client: AsyncClient) -> None:
    response = await client.post("/api/v1/videos/does-not-exist/cancel")

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


async def test_sse_returns_snapshot_for_terminal_project(client: AsyncClient) -> None:
    created = await client.post("/api/v1/videos", json={"topic": "终态快照", "scene_count": 1})
    project_id = created.json()["id"]

    events = await collect_events(client, project_id)

    assert events
    assert events[-1]["status"] == "completed"
    assert events[-1]["progress"] == 1.0


async def test_sse_streams_live_events_until_terminal(
    client: AsyncClient,
    repository: InMemoryVideoProjectRepository,
    bus: EventBus,
    make_project: Any,
) -> None:
    project = make_project(status=TaskStatus.PENDING)
    await repository.create(project)

    async def publish() -> None:
        await asyncio.sleep(0.05)
        await bus.publish(
            project_id=project.id,
            status="scripting",
            stage="script",
            progress=0.05,
            message="正在拆分镜",
        )
        await bus.publish(
            project_id=project.id,
            status="completed",
            stage="done",
            progress=1.0,
            message="生成完成",
        )

    publisher = asyncio.create_task(publish())
    events = await collect_events(client, project.id)
    await publisher

    assert [event["status"] for event in events] == ["scripting", "completed"]


async def test_requires_api_key_when_configured(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配了 API_KEYS 就必须带密钥——这条链路是应用装配，不是纯函数。

    鉴权逻辑在 test_security.py 里单测过，但「路由是否真的挂了鉴权依赖」
    只能从 HTTP 这一层验证，所以放在集成测试里。
    """
    monkeypatch.setattr(settings, "API_KEYS", "unit-test-key")

    anonymous = await client.get("/api/v1/videos")
    assert anonymous.status_code == 401
    assert anonymous.json()["code"] == "unauthorized"

    wrong = await client.get("/api/v1/videos", headers={"X-API-Key": "not-the-key"})
    assert wrong.status_code == 401

    accepted = await client.get("/api/v1/videos", headers={"X-API-Key": "unit-test-key"})
    assert accepted.status_code == 200


async def collect_events(client: AsyncClient, project_id: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client.stream("GET", f"/api/v1/videos/{project_id}/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[len("data: ") :])
            events.append(event)
            if event["status"] in {"completed", "failed", "cancelled"}:
                break
    return events
