"""视频段数预算闸门与单任务分镜上限。

为什么要单独一层按「段数」计：`DailyQuota` 按任务数算，一个任务可能 1 段
也可能 20 段，成本差 20 倍；20 个任务/天可能就是 400 段视频的钱。
这里验证的是「提交时就拦住」，而不是等 worker 生成到一半才发现。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient

from app.api.schemas import CreateVideoRequest
from app.api.security import DailyQuota, VideoSegmentBudget
from app.config import Settings
from app.core.exceptions import RateLimitError
from app.domain.models import VideoProject

# ---------------- 段数预算 ----------------


async def test_reserve_accumulates_per_principal_and_globally() -> None:
    budget = VideoSegmentBudget()

    assert await budget.reserve("a", 2, per_key_limit=10, global_limit=30) == 2
    assert await budget.reserve("a", 3, per_key_limit=10, global_limit=30) == 3
    assert await budget.reserve("b", 1, per_key_limit=10, global_limit=30) == 1

    assert await budget.used("a") == 5
    assert await budget.used("b") == 1
    assert await budget.global_used() == 6


async def test_over_personal_budget_is_rejected_without_dirty_count() -> None:
    budget = VideoSegmentBudget()
    await budget.reserve("a", 4, per_key_limit=5, global_limit=100)

    with pytest.raises(RateLimitError) as excinfo:
        await budget.reserve("a", 2, per_key_limit=5, global_limit=100)

    assert "视频预算不足" in str(excinfo.value)
    assert 0 < excinfo.value.retry_after <= 86400
    # 校验失败必须不落账：否则客户端重试一次就能把当天额度吃光
    assert await budget.used("a") == 4
    assert await budget.global_used() == 4


async def test_global_budget_blocks_across_principals() -> None:
    budget = VideoSegmentBudget()
    await budget.reserve("a", 2, per_key_limit=10, global_limit=3)

    with pytest.raises(RateLimitError) as excinfo:
        await budget.reserve("b", 2, per_key_limit=10, global_limit=3)

    assert "全站" in str(excinfo.value)
    # 被拒的调用不能把全局计数改脏
    assert await budget.global_used() == 2
    assert await budget.used("b") == 0


async def test_refund_returns_prepaid_segments() -> None:
    budget = VideoSegmentBudget()
    await budget.reserve("a", 4, per_key_limit=10, global_limit=30)

    await budget.refund("a", 3)

    assert await budget.used("a") == 1
    assert await budget.global_used() == 1


async def test_refund_never_goes_negative() -> None:
    budget = VideoSegmentBudget()
    await budget.reserve("a", 1, per_key_limit=10, global_limit=30)

    await budget.refund("a", 5)
    await budget.refund("never-reserved", 5)

    assert await budget.used("a") == 0
    assert await budget.global_used() == 0


async def test_budget_resets_on_new_day() -> None:
    budget = VideoSegmentBudget()
    today = datetime(2026, 5, 1, 22, 0, 0)
    await budget.reserve("a", 2, per_key_limit=2, global_limit=10, now=today)

    with pytest.raises(RateLimitError):
        await budget.reserve("a", 1, per_key_limit=2, global_limit=10, now=today)

    tomorrow = today + timedelta(hours=3)
    await budget.reserve("a", 2, per_key_limit=2, global_limit=10, now=tomorrow)

    assert await budget.used("a", now=tomorrow) == 2
    # 昨天的计数不再对外呈现，否则跨天后仍会误报已用额度
    assert await budget.used("a", now=today) == 0


async def test_zero_limits_disable_budget() -> None:
    budget = VideoSegmentBudget()

    for _ in range(10):
        assert await budget.reserve("a", 5, per_key_limit=0, global_limit=0) == 5

    assert await budget.used("a") == 0, "不限时不该累计任何计数"


async def test_zero_segments_is_noop() -> None:
    budget = VideoSegmentBudget()

    assert await budget.reserve("a", 0, per_key_limit=1, global_limit=1) == 0
    assert await budget.used("a") == 0


async def test_remaining_takes_the_tighter_side() -> None:
    budget = VideoSegmentBudget()
    await budget.reserve("a", 2, per_key_limit=5, global_limit=100)

    assert await budget.remaining("a", per_key_limit=5, global_limit=100) == 3
    # 全站余额比个人更紧时，按全站算
    assert await budget.remaining("a", per_key_limit=5, global_limit=2) == 0
    # 两个上限都关闭时返回 -1，表示「不受限」而不是「只剩 0」
    assert await budget.remaining("a", per_key_limit=0, global_limit=0) == -1


# ---------------- 任务配额退款 ----------------


async def test_daily_quota_refund_releases_slot() -> None:
    quota = DailyQuota()
    await quota.consume("a", per_key_limit=1, global_limit=1)

    await quota.refund("a")

    assert await quota.used("a") == 0
    # 退回后必须能重新提交：对应「落库失败不该吃掉当日额度」
    await quota.consume("a", per_key_limit=1, global_limit=1)
    assert await quota.used("a") == 1


async def test_daily_quota_refund_is_bounded_at_zero() -> None:
    quota = DailyQuota()
    await quota.refund("a")
    await quota.refund("a")

    assert await quota.used("a") == 0


# ---------------- 默认值 ----------------


async def test_default_scene_count_is_two() -> None:
    """默认值直接等于一次任务的付费视频调用次数，不能开大。"""
    assert CreateVideoRequest(topic="默认值").scene_count == 2
    assert VideoProject().scene_count == 2


# ---------------- 端到端 ----------------


async def test_scene_count_over_business_limit_is_rejected_before_any_charge(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "MAX_SCENE_COUNT", 3)

    response = await client.post("/api/v1/videos", json={"topic": "超限分镜", "scene_count": 4})

    assert response.status_code == 400
    assert response.json()["code"] == "scene_count_exceeded"
    # 纯参数校验失败不该消耗任何额度：任务名额与视频段数都必须为 0
    from app.api.security import daily_quota, video_budget

    assert await daily_quota.used("anonymous") == 0
    assert await video_budget.used("anonymous") == 0


async def test_video_budget_rejection_refunds_task_quota(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """段数不够时，已经预扣的任务名额必须退回，否则小任务也被连坐。"""
    monkeypatch.setattr(settings, "DAILY_VIDEO_SEGMENTS_PER_KEY", 2)
    monkeypatch.setattr(settings, "DAILY_VIDEO_SEGMENTS", 100)
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA_PER_KEY", 3)
    monkeypatch.setattr(settings, "DAILY_PROJECT_QUOTA", 0)

    first = await client.post("/api/v1/videos", json={"topic": "占满预算", "scene_count": 2})
    assert first.status_code == 202

    second = await client.post("/api/v1/videos", json={"topic": "再来一段", "scene_count": 1})
    assert second.status_code == 429
    assert second.json()["code"] == "rate_limited"
    assert "视频预算不足" in second.json()["message"]

    from app.api.security import daily_quota, video_budget

    assert await video_budget.used("anonymous") == 2, "被拒的请求不能占用段数"
    assert await daily_quota.used("anonymous") == 1, "段数不足时任务名额必须退回"


async def test_submission_reserves_segments_upfront(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交即预扣：不等 worker 跑起来，账单口径当场就能看到。"""
    monkeypatch.setattr(settings, "DAILY_VIDEO_SEGMENTS_PER_KEY", 10)
    monkeypatch.setattr(settings, "DAILY_VIDEO_SEGMENTS", 100)

    response = await client.post("/api/v1/videos", json={"topic": "三段任务", "scene_count": 3})

    assert response.status_code == 202

    from app.api.security import video_budget

    assert await video_budget.used("anonymous") == 3
