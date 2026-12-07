"""厂商 HTTP 调用的公共封装：超时、错误分类、幂等提交与签名 URL 落盘。"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from app.core.exceptions import ProviderError, ProviderTransientError

RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

# 进程内幂等状态：同一个 key 的提交只发一次，结果会被复用。
# 分布式部署时应换成 Redis SETNX，接口保持不变。
_idempotency_locks: dict[str, asyncio.Lock] = {}
_idempotency_results: dict[str, dict[str, Any]] = {}


def idempotency_key(*parts: Any) -> str:
    """把提交参数稳定序列化成 hash，作为幂等键。"""
    payload = "|".join(str(part) for part in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def submit_once(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    key: str,
    vendor: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """带幂等键的提交：并发重复调用合并为一次请求，成功结果在进程内缓存。

    `Idempotency-Key` 头随请求发给厂商，配合厂商侧的幂等能力，可以覆盖
    "服务端已受理但响应是 502" 的场景——重试时厂商不会二次建单计费。

    适用于返回 JSON 的接口（生图、任务提交等）。返回二进制流的接口
    （语音合成）请用 `submit_once_bytes`。
    """
    lock = _idempotency_locks.setdefault(key, asyncio.Lock())
    async with lock:
        if key in _idempotency_results:
            return dict(_idempotency_results[key])
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Idempotency-Key"] = key
        data = await request_json(client, method, url, vendor=vendor, headers=headers, **kwargs)
        _idempotency_results[key] = data
        return data


async def submit_once_bytes(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    key: str,
    vendor: str,
    **kwargs: Any,
) -> bytes:
    """`submit_once` 的二进制版本，用于语音合成等返回字节流的接口。

    配音同样按次计费，502/超时后重试会重复扣费，所以必须与生图一样受幂等保护。
    """
    lock = _idempotency_locks.setdefault(key, asyncio.Lock())
    async with lock:
        cached = _idempotency_results.get(key)
        if cached is not None and isinstance(cached.get("__bytes__"), bytes):
            return cached["__bytes__"]
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Idempotency-Key"] = key
        content = await request_bytes(client, method, url, vendor=vendor, headers=headers, **kwargs)
        _idempotency_results[key] = {"__bytes__": content}
        return content


def reset_idempotency() -> None:
    """清空幂等缓存，主要用于测试隔离。"""
    _idempotency_locks.clear()
    _idempotency_results.clear()


async def store_signed_url(
    client: httpx.AsyncClient,
    url: str,
    storage_dir: str | Path,
    *,
    media_prefix: str,
    vendor: str,
    suffix: str = ".mp4",
) -> str:
    """下载带签名的临时 URL 并落盘，返回稳定的 /media 地址。

    云端成片地址通常带时效签名，必须及时转存到本地或对象存储。
    """
    content = await download_bytes(client, url, vendor=vendor)
    target_dir = Path(storage_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    name = f"t2v-{uuid4().hex}{suffix}"
    (target_dir / name).write_bytes(content)
    return f"{media_prefix.rstrip('/')}/{name}"


def classify_response(response: httpx.Response, *, vendor: str) -> None:
    if response.status_code in RETRYABLE_STATUS:
        raise ProviderTransientError(f"{vendor} 返回 {response.status_code}: {response.text[:200]}")
    if response.status_code >= 400:
        raise ProviderError(f"{vendor} 返回 {response.status_code}: {response.text[:200]}")


def parse_json(response: httpx.Response, *, vendor: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderError(f"{vendor} 响应不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise ProviderError(f"{vendor} 响应结构不符合预期")
    return data


async def request_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    vendor: str,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        raise ProviderTransientError(f"{vendor} 请求超时: {exc}") from exc
    except httpx.HTTPError as exc:
        raise ProviderTransientError(f"{vendor} 网络错误: {exc}") from exc
    classify_response(response, vendor=vendor)
    return parse_json(response, vendor=vendor)


async def request_bytes(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    vendor: str,
    **kwargs: Any,
) -> bytes:
    """请求并返回原始字节流，用于语音合成等非 JSON 响应。"""
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        raise ProviderTransientError(f"{vendor} 请求超时: {exc}") from exc
    except httpx.HTTPError as exc:
        raise ProviderTransientError(f"{vendor} 网络错误: {exc}") from exc
    classify_response(response, vendor=vendor)
    if not response.content:
        raise ProviderError(f"{vendor} 未返回数据")
    return response.content


async def download_bytes(client: httpx.AsyncClient, url: str, *, vendor: str) -> bytes:
    try:
        response = await client.get(url)
    except httpx.TimeoutException as exc:
        raise ProviderTransientError(f"{vendor} 下载超时: {exc}") from exc
    except httpx.HTTPError as exc:
        raise ProviderTransientError(f"{vendor} 下载失败: {exc}") from exc
    classify_response(response, vendor=vendor)
    return response.content
