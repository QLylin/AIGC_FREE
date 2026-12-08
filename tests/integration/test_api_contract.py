"""前后端路径契约测试。

前端 `frontend/src/api/client.ts` 默认用 `/api/v1` 作为 base，5 个接口全部依赖这个前缀。
如果后端改了前缀而前端不知道（或反过来），整条主链路会静默 404——而单元测试发现不了，
因为它们各自只测自己那一侧。这里从后端侧把前缀钉死。
"""

from __future__ import annotations

from fastapi.routing import APIRoute

from app.api.routes import app

# 前端 client.ts 的默认值，改这里时必须同步改前端
EXPECTED_PREFIX = "/api/v1"

EXPECTED_ROUTES = {
    ("POST", f"{EXPECTED_PREFIX}/videos"),
    ("GET", f"{EXPECTED_PREFIX}/videos"),
    ("GET", f"{EXPECTED_PREFIX}/videos/{{project_id}}"),
    ("POST", f"{EXPECTED_PREFIX}/videos/{{project_id}}/cancel"),
    ("GET", f"{EXPECTED_PREFIX}/videos/{{project_id}}/events"),
}


def _video_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if not route.path.startswith(EXPECTED_PREFIX):
            continue
        for method in route.methods:
            if method in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                routes.add((method, route.path))
    return routes


def test_all_video_routes_are_registered_under_expected_prefix() -> None:
    """前端依赖的 5 个接口必须全部存在且路径完全一致。"""
    assert _video_routes() == EXPECTED_ROUTES


def test_no_video_route_escapes_the_prefix() -> None:
    """不允许出现 /api/videos 这类少了 v1 的影子路由——那会让旧前端「看起来能连」。"""
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if "videos" in route.path:
            assert route.path.startswith(f"{EXPECTED_PREFIX}/videos"), (
                f"路由 {route.path} 不在 {EXPECTED_PREFIX} 下，前端会 404"
            )


def test_health_and_ready_are_public_and_outside_prefix() -> None:
    """探针必须留在前缀外，容器探针不该需要鉴权。

    用 OpenAPI 而不是反射 `app.routes`：`include_router` 注入的路由不会以
    `APIRoute` 的形式出现在 `app.routes` 里（FastAPI 会包一层 `_IncludedRouter`），
    反射写法会把「路由其实注册好了」误判成缺失。
    """
    paths = set(app.openapi()["paths"])

    assert "/health" in paths, "liveness 探针缺失，容器会被判定不健康"
    assert "/ready" in paths, "readiness 探针缺失，编排无法判断能否接流量"
    # 不能变成 /api/v1/health：那会要求探针带 API Key
    assert not any("health" in path for path in paths if path.startswith(EXPECTED_PREFIX))
