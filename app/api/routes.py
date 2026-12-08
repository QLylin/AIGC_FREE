"""FastAPI 入口：只做参数校验、序列化与任务派发，业务逻辑在 core 与 services。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.api.deps import (
    EventBusLike,
    get_bus,
    get_current_user,
    get_current_user_sse,
    get_repository,
    get_settings_dep,
)
from app.api.guards import Guards, get_guards
from app.api.idempotency import (
    IDEMPOTENCY_CONFLICT,
    IDEMPOTENCY_HEADER,
    IDEMPOTENCY_REPLAY,
)
from app.api.middleware import RequestContextMiddleware, configure_cors, register_exception_handlers
from app.api.observability import MetricsMiddleware
from app.api.readiness import router as readiness_router
from app.api.schemas import CreateVideoRequest, VideoListResponse, VideoResponse
from app.api.security import Principal, ensure_owner
from app.config import Settings, get_settings
from app.core.exceptions import AppError, ConflictError, NotFoundError, RateLimitError
from app.domain.events import project_cancelled, project_created
from app.domain.models import TaskStatus, VideoProject
from app.infra.db import ProjectRepository
from app.infra.logging_redaction import install as install_log_redaction
from app.infra.metrics import metrics
from app.infra.preflight import run_preflight
from app.services.moderation import check_topic

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED})
TERMINAL_STATUS_VALUES = frozenset(status.value for status in TERMINAL_STATUSES)

settings = get_settings()
# 先装日志脱敏再跑自检：自检本身会打印配置，必须在有过滤器之后
install_log_redaction(tuple(settings.api_key_list))
run_preflight(settings)
storage_dir = Path(settings.LOCAL_STORAGE_DIR)
storage_dir.mkdir(parents=True, exist_ok=True)

app = FastAPI(title=settings.APP_NAME)
app.add_middleware(MetricsMiddleware)
app.add_middleware(RequestContextMiddleware)
configure_cors(app, settings.cors_origin_list)
register_exception_handlers(app)
app.mount(settings.MEDIA_URL_PREFIX, StaticFiles(directory=str(storage_dir)), name="media")
# /health（liveness）与 /ready（依赖就绪）都由 readiness 模块提供，避免两处定义打架
app.include_router(readiness_router)


async def _dispatch(
    project_id: str,
    *,
    background: BackgroundTasks,
    runtime: Settings,
    repository: ProjectRepository,
    bus: EventBusLike,
    principal_id: str,
    guards: Guards,
) -> None:
    """memory 模式用进程内后台任务，celery 模式投递到队列；两者都只传 project_id。

    无论哪种模式，执行结束都必须释放并发闸门，否则闸门会永久占用，
    最终把后续提交全部拒掉。
    """
    if runtime.QUEUE_BACKEND == "celery":
        from app.workers.tasks import run_pipeline

        run_pipeline.delay(project_id)
        # celery 模式下闸门由 worker 侧释放，这里无法感知完成，
        # 因此不登记闸门，改由 worker 的全局信号量兜底（见 tasks.py）。
        return

    from app.workers.tasks import run_pipeline_inprocess

    async def _run_and_release() -> None:
        try:
            # 流水线是同步函数（内部自建事件循环），放到线程里跑，
            # 不能直接在事件循环里调用——那会把 SSE 心跳一起卡住。
            await asyncio.to_thread(
                run_pipeline_inprocess, project_id, repository=repository, bus=bus
            )
        finally:
            # 释放动作回到事件循环里执行：Redis 客户端绑定在创建它的事件循环上，
            # 在别的线程里 await 会直接抛 "attached to a different loop"。
            await guards.concurrency_gate.release(project_id, principal_id)

    background.add_task(_run_and_release)


async def _load(
    repository: ProjectRepository,
    project_id: str,
    principal: Principal,
) -> VideoProject:
    project = await repository.get(project_id)
    if project is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    ensure_owner(project.owner_id, principal)
    return project


@app.get("/metrics", dependencies=[Depends(get_current_user)])
async def metrics_endpoint(guards: Guards = Depends(get_guards)) -> PlainTextResponse:
    """Prometheus 文本格式指标。

    鉴权与业务接口一致：启用 API_KEYS 后抓取端也要带 `X-API-Key`，
    否则任何人都能从指标里读出你的调用量与错误率。
    """
    # 仪表要反映「此刻」，抓取时刷一次实时值（在跑任务数来自并发闸门）
    metrics.set("aigc_tasks_inflight", float(await guards.concurrency_gate.inflight()))
    # 当日已烧掉的视频段数：这是最贴近账单的一个数，必须能在监控里看到
    metrics.set(
        "aigc_video_segments_used_today", float(await guards.video_budget.global_used())
    )
    return PlainTextResponse(
        metrics.render(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.post("/api/v1/videos", response_model=VideoResponse, status_code=202)
async def create_video(
    req: CreateVideoRequest,
    background: BackgroundTasks,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias=IDEMPOTENCY_HEADER),
    principal: Principal = Depends(get_current_user),
    repository: ProjectRepository = Depends(get_repository),
    bus: EventBusLike = Depends(get_bus),
    guards: Guards = Depends(get_guards),
    runtime: Settings = Depends(get_settings_dep),
) -> VideoResponse:
    # 幂等检查要放在限流与扣额度**之前**。客户端超时重试时，重放请求既不该
    # 再扣一次配额，也不该占用「每分钟 6 次」的提交名额——否则它一重试就把
    # 自己限流掉，最坏情况是第一次其实成功、后面全部 429，用户只看到失败。
    reserved = False
    if idempotency_key:
        reservation = await guards.idempotency.begin(
            principal.id, idempotency_key, req.fingerprint()
        )
        if reservation.state == IDEMPOTENCY_CONFLICT:
            raise ConflictError("同一 Idempotency-Key 的请求体与首次请求不一致")
        if reservation.state == IDEMPOTENCY_REPLAY:
            if reservation.project_id is None:
                raise ConflictError("相同请求正在处理中，请稍后用同一 Idempotency-Key 重试")
            response.status_code = 200
            logger.info("幂等重放 key=%s project=%s", idempotency_key, reservation.project_id)
            return VideoResponse.from_project(
                await _load(repository, reservation.project_id, principal)
            )
        reserved = True

    try:
        # 提交会触发数十次付费 AI 调用，限流必须先于任何持久化与派发
        await guards.rate_limiter.check(
            "create", principal.id, runtime.RATE_LIMIT_CREATE_PER_MINUTE
        )

        # 内容审核必须在花钱之前：把违规内容送进付费模型既浪费余额也留下违规记录
        moderation = check_topic(req.topic)
        if not moderation.allowed:
            raise AppError(moderation.reason, code="content_rejected", status_code=400)

        # 分镜数上限：请求体的 le=20 只防离谱值，这里是真正压成本的闸门。
        # 一次提交 20 个分镜就是 20 次付费视频调用，比一个任务的名义价格高 20 倍。
        if req.scene_count > runtime.MAX_SCENE_COUNT:
            raise AppError(
                f"分镜数量最多 {runtime.MAX_SCENE_COUNT} 个，当前 {req.scene_count} 个",
                code="scene_count_exceeded",
                status_code=400,
            )

        # 每日额度闸门：限流挡的是「一分钟内刷多少」，这里挡的是「一天能烧多少」。
        # 一个泄漏的 key 只靠每分钟 6 次，24 小时仍能烧掉大量余额，必须有日上限。
        await guards.daily_quota.consume(
            principal.id,
            per_key_limit=runtime.DAILY_PROJECT_QUOTA_PER_KEY,
            global_limit=runtime.DAILY_PROJECT_QUOTA,
        )

        # 视频段数预算：按 scene_count 预扣，超了在这里就拒绝。
        # 预扣是重点——等 worker 生成到第 N 个分镜才发现预算不够，
        # 前面几段的钱已经花了，任务还会失败，比直接拒绝更糟。
        try:
            reserved_segments = await guards.video_budget.reserve(
                principal.id,
                req.scene_count,
                per_key_limit=runtime.DAILY_VIDEO_SEGMENTS_PER_KEY,
                global_limit=runtime.DAILY_VIDEO_SEGMENTS,
            )
        except RateLimitError:
            # 段数不够时任务名额不该被吃掉，退回去让调用方明天前还能提交小任务
            await guards.daily_quota.refund(principal.id)
            raise

        project = VideoProject(
            topic=req.topic,
            style=req.style,
            scene_count=req.scene_count,
            aspect_ratio=req.aspect_ratio,
            meta={
                "voice": req.resolved_voice(),
                "seconds_per_scene": runtime.DEFAULT_VIDEO_SECONDS,
            },
            owner_id=None if principal.is_anonymous else principal.id,
        )

        if runtime.QUEUE_BACKEND != "celery":
            await guards.concurrency_gate.acquire(project.id, principal.id, runtime)

        try:
            await repository.create(project)
        except Exception:
            # 落库失败 = 一分钱都没花、任务也没派发，预扣的名额与闸门必须全部回滚，
            # 否则一次数据库抖动就会永久吃掉当日预算和一个并发槽位。
            if runtime.QUEUE_BACKEND != "celery":
                await guards.concurrency_gate.release(project.id, principal.id)
            await guards.video_budget.refund(principal.id, reserved_segments)
            await guards.daily_quota.refund(principal.id)
            raise
    except Exception:
        # 执行失败必须释放幂等占位，否则这个 key 会永远停在「正在处理中」，
        # 客户端带着同一个 key 重试也拿不到结果。
        if reserved:
            await guards.idempotency.release(principal.id, idempotency_key or "")
        raise

    if reserved:
        await guards.idempotency.complete(principal.id, idempotency_key or "", project.id)

    logger.info("domain_event %s", project_created(project).to_dict())
    await _dispatch(
        project.id,
        background=background,
        runtime=runtime,
        repository=repository,
        bus=bus,
        principal_id=principal.id,
        guards=guards,
    )
    return VideoResponse.from_project(project)


@app.get("/api/v1/videos", response_model=VideoListResponse)
async def list_videos(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    principal: Principal = Depends(get_current_user),
    repository: ProjectRepository = Depends(get_repository),
    guards: Guards = Depends(get_guards),
    runtime: Settings = Depends(get_settings_dep),
) -> VideoListResponse:
    await guards.rate_limiter.check("read", principal.id, runtime.RATE_LIMIT_PER_MINUTE)
    # 匿名（未启用鉴权）时不过滤，保持本地开发体验；启用鉴权后严格按 owner 过滤
    owner_id = None if principal.is_anonymous else principal.id
    projects, total = await repository.list(limit=limit, offset=offset, owner_id=owner_id)
    return VideoListResponse(
        items=[VideoResponse.from_project(project) for project in projects],
        total=total,
    )


@app.get("/api/v1/videos/{project_id}", response_model=VideoResponse)
async def get_video(
    project_id: str,
    principal: Principal = Depends(get_current_user),
    repository: ProjectRepository = Depends(get_repository),
    guards: Guards = Depends(get_guards),
    runtime: Settings = Depends(get_settings_dep),
) -> VideoResponse:
    await guards.rate_limiter.check("read", principal.id, runtime.RATE_LIMIT_PER_MINUTE)
    project = await _load(repository, project_id, principal)
    return VideoResponse.from_project(project)


@app.post("/api/v1/videos/{project_id}/cancel", response_model=VideoResponse, status_code=202)
async def cancel_video(
    project_id: str,
    principal: Principal = Depends(get_current_user),
    repository: ProjectRepository = Depends(get_repository),
    bus: EventBusLike = Depends(get_bus),
    guards: Guards = Depends(get_guards),
    runtime: Settings = Depends(get_settings_dep),
) -> VideoResponse:
    await guards.rate_limiter.check("read", principal.id, runtime.RATE_LIMIT_PER_MINUTE)
    project = await _load(repository, project_id, principal)
    if project.status in TERMINAL_STATUSES:
        raise ConflictError(f"项目已处于终态: {project.status.value}")

    project.status = TaskStatus.CANCELLED
    await repository.save(project)
    logger.info("domain_event %s", project_cancelled(project).to_dict())
    await bus.publish(
        project_id=project.id,
        status=TaskStatus.CANCELLED.value,
        stage="done",
        progress=0.0,
        message="任务已取消",
    )
    return VideoResponse.from_project(project)


_DONE = object()


async def _safe_get(repository: ProjectRepository, project_id: str) -> VideoProject | None:
    """回读状态失败不应该把 SSE 流打断，降级为继续等事件。"""
    try:
        return await repository.get(project_id)
    except Exception as exc:  # noqa: BLE001 - 仓储实现可能是 DB，偶发连接错误
        logger.debug("回读项目 %s 状态失败: %s", project_id, exc)
        return None


def _sse(payload: Any) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _terminal_snapshot(project: VideoProject) -> dict[str, Any]:
    completed = project.status == TaskStatus.COMPLETED
    return {
        "project_id": project.id,
        "status": project.status.value,
        "stage": "done" if completed else "error",
        "progress": 1.0 if completed else 0.0,
        "message": project.error or "任务已结束",
        "payload": None,
        "ts": project.updated_at.isoformat(),
    }


async def _pump_events(source: Any, queue: asyncio.Queue[Any]) -> None:
    """把异步事件源推进队列。

    不能直接对 `anext(source)` 做 wait_for：取消会把底层异步生成器一并关闭，
    后续再取就永远拿不到事件了。用一个独立任务持续消费，主循环只等在队列上。
    """
    try:
        async for event in source:
            await queue.put(event)
    except Exception as exc:  # noqa: BLE001 - 订阅端类型随总线实现而异
        logger.warning("事件订阅异常，改用状态回读兜底: %s", exc)
    finally:
        await queue.put(_DONE)


@app.get("/api/v1/videos/{project_id}/events")
async def stream_events(
    project_id: str,
    principal: Principal = Depends(get_current_user_sse),
    repository: ProjectRepository = Depends(get_repository),
    bus: EventBusLike = Depends(get_bus),
    guards: Guards = Depends(get_guards),
    runtime: Settings = Depends(get_settings_dep),
) -> StreamingResponse:
    await guards.rate_limiter.check("read", principal.id, runtime.RATE_LIMIT_PER_MINUTE)
    project = await _load(repository, project_id, principal)

    heartbeat = max(1.0, runtime.SSE_HEARTBEAT_SECONDS)
    poll_every = max(1.0, runtime.SSE_STATUS_POLL_SECONDS)
    deadline = time.monotonic() + max(1.0, runtime.SSE_MAX_SECONDS)

    async def event_stream():
        if project.status in TERMINAL_STATUSES:
            yield _sse(_terminal_snapshot(project))
            return

        queue: asyncio.Queue[Any] = asyncio.Queue()
        pump = asyncio.create_task(_pump_events(bus.subscribe(project_id), queue))
        next_check = time.monotonic() + poll_every
        try:
            # 总时长上限：连接不会永久挂着，到点由前端 EventSource 自动重连
            while time.monotonic() < deadline:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=heartbeat)
                except TimeoutError:
                    # 心跳注释行：让反代/浏览器知道连接还活着
                    yield ": keep-alive\n\n"
                else:
                    if event is _DONE:
                        fresh = await _safe_get(repository, project_id)
                        if fresh is not None and fresh.status in TERMINAL_STATUSES:
                            yield _sse(_terminal_snapshot(fresh))
                        return
                    yield _sse(event)
                    if event.get("status") in TERMINAL_STATUS_VALUES:
                        return

                # 定期回读数据库：事件可能丢（Redis 抖动 / worker 崩溃）
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + poll_every
                    fresh = await _safe_get(repository, project_id)
                    if fresh is not None and fresh.status in TERMINAL_STATUSES:
                        yield _sse(_terminal_snapshot(fresh))
                        return
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
