"""`Idempotency-Key`：客户端超时重试不该变成重复扣费。

线上最常见的事故不是「请求没到」，而是「请求到了、钱花了、响应丢了」。
客户端一重试，就又建一个任务、再扣一次配额、再跑一遍流水线。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.api.idempotency import (
    IDEMPOTENCY_CONFLICT,
    IDEMPOTENCY_HEADER,
    IDEMPOTENCY_NEW,
    IDEMPOTENCY_REPLAY,
    IdempotencyStore,
)
from app.config import Settings

# ---------------- 存储语义 ----------------


async def test_first_request_reserves_and_repeats_are_replayed() -> None:
    store = IdempotencyStore()

    first = await store.begin("tenant", "k1", "fp")
    assert first.state == IDEMPOTENCY_NEW

    # 首次请求处理中（尚未 complete），同 key 再来只能知道"在跑"
    pending = await store.begin("tenant", "k1", "fp")
    assert pending.state == IDEMPOTENCY_REPLAY
    assert pending.project_id is None

    await store.complete("tenant", "k1", "project-1")
    replay = await store.begin("tenant", "k1", "fp")
    assert replay.state == IDEMPOTENCY_REPLAY
    assert replay.project_id == "project-1"


async def test_same_key_with_different_body_conflicts() -> None:
    store = IdempotencyStore()
    await store.begin("tenant", "k1", "fingerprint-a")

    assert (await store.begin("tenant", "k1", "fingerprint-b")).state == IDEMPOTENCY_CONFLICT


async def test_keys_are_scoped_per_principal() -> None:
    store = IdempotencyStore()
    await store.begin("tenant-a", "shared", "fp")
    await store.complete("tenant-a", "shared", "project-a")

    # 另一个身份用同样的 key 不该看到别人的任务
    assert (await store.begin("tenant-b", "shared", "fp")).state == IDEMPOTENCY_NEW


async def test_release_frees_the_key_for_retry() -> None:
    store = IdempotencyStore()
    await store.begin("tenant", "k1", "fp")

    await store.release("tenant", "k1")

    assert (await store.begin("tenant", "k1", "fp")).state == IDEMPOTENCY_NEW


async def test_entries_expire() -> None:
    store = IdempotencyStore(ttl_seconds=10)
    await store.begin("tenant", "k1", "fp", now=1000.0)
    await store.complete("tenant", "k1", "project-1", now=1000.0)

    # 仍在有效期内
    assert (await store.begin("tenant", "k1", "fp", now=1005.0)).state == IDEMPOTENCY_REPLAY
    # 过期后同一个 key 可以重新提交（对应「隔天重试」）
    assert (await store.begin("tenant", "k1", "fp", now=1020.0)).state == IDEMPOTENCY_NEW


# ---------------- 端到端 ----------------


def _headers(key: str) -> dict[str, str]:
    return {IDEMPOTENCY_HEADER: key}


async def test_repeated_submission_replays_same_project(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA_PER_KEY", 5)
    monkeypatch.setattr(settings, "DAILY_VIDEO_SEGMENTS_PER_KEY", 20)
    payload = {"topic": "幂等重试", "scene_count": 1}

    first = await client.post("/api/v1/videos", json=payload, headers=_headers("retry-1"))
    second = await client.post("/api/v1/videos", json=payload, headers=_headers("retry-1"))

    assert first.status_code == 202
    assert second.status_code == 200, "重放应是「已存在」，不是再建一个"
    assert second.json()["id"] == first.json()["id"]

    from app.api.security import daily_quota, video_budget

    # 配额与段数只该被扣一次
    assert await daily_quota.used("anonymous") == 1
    assert await video_budget.used("anonymous") == 1


async def test_same_key_different_body_is_rejected(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA_PER_KEY", 5)

    first = await client.post(
        "/api/v1/videos", json={"topic": "原始请求", "scene_count": 1}, headers=_headers("k-same")
    )
    assert first.status_code == 202

    conflicting = await client.post(
        "/api/v1/videos", json={"topic": "换了主题", "scene_count": 1}, headers=_headers("k-same")
    )

    assert conflicting.status_code == 409
    assert conflicting.json()["code"] == "conflict"


async def test_without_key_every_submission_creates_a_project(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA_PER_KEY", 5)
    monkeypatch.setattr(settings, "DAILY_VIDEO_SEGMENTS_PER_KEY", 20)
    payload = {"topic": "无幂等键", "scene_count": 1}

    first = await client.post("/api/v1/videos", json=payload)
    second = await client.post("/api/v1/videos", json=payload)

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["id"] != second.json()["id"]


async def test_failed_submission_releases_the_key(client: AsyncClient) -> None:
    """审核拒绝后同一个 key 必须能重提，否则客户端改完内容也永远 409。"""
    rejected = {"topic": "诈骗话术教学", "scene_count": 1}
    first = await client.post("/api/v1/videos", json=rejected, headers=_headers("k-fail"))
    assert first.status_code == 400

    retry = await client.post("/api/v1/videos", json=rejected, headers=_headers("k-fail"))
    assert retry.status_code == 400, "应是重新审核拒绝，而不是「请求正在处理中」"

    # 换一个合法请求、复用同一个 key 也能正常走通
    ok = await client.post(
        "/api/v1/videos", json={"topic": "合法主题", "scene_count": 1}, headers=_headers("k-fail")
    )
    assert ok.status_code == 202


async def test_replay_does_not_consume_rate_limit(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重试被限流挡住是最坏情况：第一次其实成功，后面全 429，用户只看到失败。"""
    monkeypatch.setattr(settings, "RATE_LIMIT_CREATE_PER_MINUTE", 1)
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA_PER_KEY", 5)
    payload = {"topic": "重放不限流", "scene_count": 1}

    first = await client.post("/api/v1/videos", json=payload, headers=_headers("k-rl"))
    assert first.status_code == 202

    for _ in range(3):
        replay = await client.post("/api/v1/videos", json=payload, headers=_headers("k-rl"))
        assert replay.status_code == 200
