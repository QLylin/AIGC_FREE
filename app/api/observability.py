"""HTTP 观测中间件：请求计数与耗时。

用纯 ASGI 实现而不是 `@app.middleware("http")`，原因有两个：

1. 函数式中间件基于 `BaseHTTPMiddleware`，会给每个响应套一层 anyio 流，
   SSE 这种长连接会被额外缓冲，心跳可能被吞；
2. 纯 ASGI 能看到 `http.response.start` 这一帧，状态码拿得最准，
   也顺带绕开「响应已开始发送再改状态码」的老问题。

路径一律取路由模板（`/api/v1/videos/{project_id}`），否则每个项目 id
都会变成独立时间序列，把 Prometheus 的基数打爆。
"""

from __future__ import annotations

import time
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.infra.metrics import metrics

# 抓指标本身不记录，避免自噪声
_SKIP_PATHS = frozenset({"/metrics"})


class MetricsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_path = scope.get("path", "")
        if raw_path in _SKIP_PATHS:
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status_holder: dict[str, Any] = {"status": 500}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # 路由模板由 router 在同一个 scope 字典上写入，这里能读到；
            # 404 之类没匹配到路由的请求退回真实路径，数量有限不会炸基数。
            route = scope.get("route")
            template = getattr(route, "path", None) or raw_path or "unknown"
            labels = {
                "method": scope.get("method", "UNKNOWN"),
                "path": template,
                "status": str(status_holder["status"]),
            }
            duration = time.perf_counter() - started
            metrics.inc("aigc_http_requests_total", labels)
            metrics.observe("aigc_http_request_duration_seconds", duration, {"path": template})
