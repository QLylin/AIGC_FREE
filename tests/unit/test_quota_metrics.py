"""每日配额闸门与运行指标。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient

from app.api.security import DailyQuota
from app.config import Settings
from app.core.exceptions import RateLimitError
from app.infra.metrics import Metrics

# ---------------- 每日配额 ----------------


async def test_quota_allows_until_limit_then_rejects() -> None:
    quota = DailyQuota()

    for _ in range(3):
        await quota.consume("tenant-a", per_key_limit=3, global_limit=100)

    assert await quota.used("tenant-a") == 3
    with pytest.raises(RateLimitError) as excinfo:
        await quota.consume("tenant-a", per_key_limit=3, global_limit=100)
    assert "额度已用完" in str(excinfo.value)
    assert 0 < excinfo.value.retry_after <= 86400


async def test_quota_is_per_principal() -> None:
    quota = DailyQuota()

    await quota.consume("a", per_key_limit=1, global_limit=10)
    assert await quota.used("a") == 1
    assert await quota.used("b") == 0
    # 另一个身份不受影响
    await quota.consume("b", per_key_limit=1, global_limit=10)


async def test_quota_resets_next_day() -> None:
    quota = DailyQuota()
    today = datetime(2026, 5, 1, 23, 0, 0)

    await quota.consume("a", per_key_limit=1, global_limit=10, now=today)
    with pytest.raises(RateLimitError):
        await quota.consume("a", per_key_limit=1, global_limit=10, now=today)

    tomorrow = today + timedelta(hours=2)
    await quota.consume("a", per_key_limit=1, global_limit=10, now=tomorrow)
    assert await quota.used("a", now=tomorrow) == 1


async def test_quota_retry_after_points_to_midnight() -> None:
    quota = DailyQuota()
    late = datetime(2026, 5, 1, 23, 59, 0)

    await quota.consume("a", per_key_limit=1, global_limit=0, now=late)
    with pytest.raises(RateLimitError) as excinfo:
        await quota.consume("a", per_key_limit=1, global_limit=0, now=late)

    assert excinfo.value.retry_after == 60, "23:59 距次日零点应正好 60 秒"


async def test_global_quota_blocks_even_when_personal_quota_left() -> None:
    quota = DailyQuota()

    await quota.consume("a", per_key_limit=10, global_limit=2)
    await quota.consume("b", per_key_limit=10, global_limit=2)

    with pytest.raises(RateLimitError) as excinfo:
        await quota.consume("c", per_key_limit=10, global_limit=2)
    assert "全站" in str(excinfo.value)


async def test_zero_limit_disables_quota() -> None:
    quota = DailyQuota()

    for _ in range(50):
        await quota.consume("a", per_key_limit=0, global_limit=0)

    assert await quota.used("a") == 0


# ---------------- 指标 ----------------


async def test_counter_and_gauge_render_in_prometheus_format() -> None:
    registry = Metrics()
    registry.inc("aigc_task_total", {"status": "completed"})
    registry.inc("aigc_task_total", {"status": "completed"})
    registry.inc("aigc_task_total", {"status": "failed"})
    registry.set("aigc_tasks_inflight", 2)

    text = registry.render()

    assert "# TYPE aigc_task_total counter" in text
    assert 'aigc_task_total{status="completed"} 2' in text
    assert 'aigc_task_total{status="failed"} 1' in text
    assert "# TYPE aigc_tasks_inflight gauge" in text
    assert "aigc_tasks_inflight 2" in text
    assert registry.counter_value("aigc_task_total", {"status": "completed"}) == 2


async def test_histogram_buckets_are_cumulative() -> None:
    registry = Metrics()
    registry.observe("aigc_http_request_duration_seconds", 0.03, {"path": "/health"})
    registry.observe("aigc_http_request_duration_seconds", 0.4, {"path": "/health"})

    text = registry.render()

    # 0.03 落进 <=0.05；0.4 落进 <=0.5；两个都应计入更宽的桶（累计语义）
    assert 'aigc_http_request_duration_seconds_bucket{path="/health",le="0.05"} 1' in text
    assert 'aigc_http_request_duration_seconds_bucket{path="/health",le="0.5"} 2' in text
    assert 'aigc_http_request_duration_seconds_bucket{path="/health",le="+Inf"} 2' in text
    assert 'aigc_http_request_duration_seconds_count{path="/health"} 2' in text


async def test_metrics_endpoint_requires_key_when_auth_enabled(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "API_KEYS", "metrics-key")

    from app.infra.metrics import metrics as global_metrics

    global_metrics.reset()
    # 先打一个会被统计的接口：/metrics 自身不计数，否则指标会被抓取行为污染
    await client.get("/health")

    assert (await client.get("/metrics")).status_code == 401

    response = await client.get("/metrics", headers={"X-API-Key": "metrics-key"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert 'aigc_http_requests_total{method="GET",path="/health",status="200"} 1' in response.text


async def test_middleware_records_request_by_route_template(client: AsyncClient) -> None:
    from app.infra.metrics import metrics as global_metrics

    global_metrics.reset()
    await client.get("/health")

    text = global_metrics.render()
    assert 'aigc_http_requests_total{method="GET",path="/health",status="200"} 1' in text
    # 抓自己不该被记录，否则监控端点会污染自身指标
    assert 'path="/metrics"' not in text


async def test_daily_quota_returns_429_on_second_submission(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA_PER_KEY", 1)
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA", 0)

    first = await client.post("/api/v1/videos", json={"topic": "第一支", "scene_count": 1})
    assert first.status_code == 202

    second = await client.post("/api/v1/videos", json={"topic": "第二支", "scene_count": 1})
    assert second.status_code == 429
    assert second.json()["code"] == "rate_limited"
    assert int(second.headers["Retry-After"]) > 0
