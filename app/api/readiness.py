"""就绪探针：区分「进程还活着」和「现在能真正干活」。

`/health` 只回答前者——它是 liveness，用来决定要不要重启容器。
真正决定「能不能接流量」的是依赖是否可用，而这正是 `/ready` 的职责：

- `REPOSITORY=db` 时数据库连不上：请求一进来就 500，但容器看着很健康；
- `EVENT_BUS=redis` 时 Redis 挂了：任务能提交，前端 SSE 永远没有进度；
- `STORAGE_BACKEND=s3` 配置不完整：任务跑完但产物地址是错的。

只检查**当前实际用到的**依赖，memory 模式下不存在的依赖直接跳过，
避免本地开发被一个 503 拦住。

探针不鉴权：K8s / 负载均衡不会带 `X-API-Key`。所以响应里只给状态，
不给连接串或异常原文——细节只进日志。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.deps import EventBusLike, get_bus, get_settings_dep
from app.config import Settings
from app.infra.db import ping_database
from app.infra.metrics import metrics

logger = logging.getLogger(__name__)

router = APIRouter()


async def _check_database(settings: Settings) -> bool:
    if settings.REPOSITORY != "db":
        return True
    await asyncio.wait_for(ping_database(settings), timeout=settings.READINESS_TIMEOUT)
    return True


async def _check_redis(settings: Settings, bus: EventBusLike) -> bool:
    if settings.EVENT_BUS != "redis":
        return True
    client = getattr(bus, "client", None)
    if client is None:
        return True
    # redis-py 是同步客户端，ping 走线程避免阻塞事件循环
    await asyncio.wait_for(asyncio.to_thread(client.ping), timeout=settings.READINESS_TIMEOUT)
    return True


async def _check_storage(settings: Settings) -> bool:
    if settings.STORAGE_BACKEND == "s3":
        # 不真的往 S3 发请求：探针每几秒一次，会产生可观的请求量与延迟。
        # 配置完整性由 preflight 在启动时保证，这里只做快速一致性判断。
        return bool(settings.S3_BUCKET) and settings.MEDIA_URL_PREFIX.startswith(
            ("http://", "https://")
        )
    return Path(settings.LOCAL_STORAGE_DIR).is_dir()


@router.get("/ready")
async def ready(
    settings: Settings = Depends(get_settings_dep),
    bus: EventBusLike = Depends(get_bus),
) -> JSONResponse:
    probes: dict[str, asyncio.Future[bool] | asyncio.Task[bool]] = {
        "database": asyncio.ensure_future(_check_database(settings)),
        "redis": asyncio.ensure_future(_check_redis(settings, bus)),
        "storage": asyncio.ensure_future(_check_storage(settings)),
    }
    results = await asyncio.gather(*probes.values(), return_exceptions=True)

    checks: dict[str, str] = {}
    for name, result in zip(probes.keys(), results, strict=True):
        healthy = result is True
        checks[name] = "ok" if healthy else "unavailable"
        if not healthy:
            # 细节只进日志：探针无鉴权，响应里不能吐连接串
            logger.warning("就绪检查失败 %s: %r", name, result)

    is_ready = all(value == "ok" for value in checks.values())
    metrics.set("aigc_ready", 1.0 if is_ready else 0.0)
    return JSONResponse(
        status_code=200 if is_ready else 503,
        content={"status": "ready" if is_ready else "not_ready", "checks": checks},
    )


@router.get("/health")
async def liveness() -> dict[str, str]:
    """liveness：只要进程还能响应就算活着，不查依赖。

    查了反而有害——数据库抖动时若 liveness 失败，编排会不停重启容器，
    而重启对「数据库不可用」这件事毫无帮助，只会把正在跑的任务全部打断。
    """
    return {"status": "ok"}
