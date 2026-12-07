"""FastAPI 依赖装配：配置、事件总线、仓储与鉴权。"""

from __future__ import annotations

import logging

from fastapi import Depends, Header, Query

from app.api.security import API_KEY_HEADER, Principal, authenticate
from app.config import Settings, get_settings
from app.infra.bus import EventBus
from app.infra.db import ProjectRepository, build_repository
from app.infra.redis_bus import RedisEventBus

logger = logging.getLogger(__name__)

EventBusLike = EventBus | RedisEventBus

_bus: EventBusLike | None = None
_repository: ProjectRepository | None = None
_warned_no_auth = False


def get_settings_dep() -> Settings:
    return get_settings()


def get_bus() -> EventBusLike:
    global _bus
    if _bus is None:
        settings = get_settings()
        _bus = (
            RedisEventBus(settings.REDIS_URL, settings=settings)
            if settings.EVENT_BUS == "redis"
            else EventBus()
        )
    return _bus


def get_repository() -> ProjectRepository:
    global _repository
    if _repository is None:
        _repository = build_repository(get_settings())
    return _repository


def get_current_user(
    settings: Settings = Depends(get_settings_dep),
    x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
) -> Principal:
    """校验 API Key 并返回调用方身份。

    配置必须走依赖注入而不是直接调 get_settings()：否则依赖覆盖对鉴权不生效，
    测试里配了 API_KEYS 也照样匿名放行，生产换配置源时同样会漏。

    API_KEYS 未配置时放行匿名身份——仅为本地开发便利。生产环境漏配会让所有
    付费接口裸奔，所以这里在首次放行时打一条 WARNING。
    """
    global _warned_no_auth
    principal = authenticate(x_api_key, settings)
    if principal.is_anonymous and not _warned_no_auth:
        _warned_no_auth = True
        logger.warning(
            "API_KEYS 未配置，鉴权已关闭：所有付费接口当前无需密钥即可调用。"
            "生产环境请在 .env 配置 API_KEYS。"
        )
    return principal


def get_current_user_sse(
    settings: Settings = Depends(get_settings_dep),
    x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
    api_key: str | None = Query(default=None, include_in_schema=False),
) -> Principal:
    """SSE 专用鉴权：额外允许 query 参数传密钥。

    浏览器原生 EventSource 不支持自定义请求头，无法带 X-API-Key。
    这是协议限制，只能开一个 query 通道。

    代价是密钥会出现在 URL 里，可能被反向代理访问日志与浏览器历史记录到。
    因此该通道**仅限事件流接口**，其他接口一律只认请求头；生产环境建议
    同时在网关层关闭该路径的访问日志。
    """
    global _warned_no_auth
    principal = authenticate(x_api_key or api_key, settings)
    if principal.is_anonymous and not _warned_no_auth:
        _warned_no_auth = True
        logger.warning(
            "API_KEYS 未配置，鉴权已关闭：所有付费接口当前无需密钥即可调用。"
            "生产环境请在 .env 配置 API_KEYS。"
        )
    return principal


def reset_dependencies() -> None:
    """测试用：清空进程内单例，避免用例之间互相污染。"""
    global _bus, _repository, _warned_no_auth
    _bus = None
    _repository = None
    _warned_no_auth = False
