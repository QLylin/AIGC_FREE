"""HTTP 公共能力单测：幂等提交、签名 URL 落盘。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.http import (
    idempotency_key,
    request_bytes,
    reset_idempotency,
    store_signed_url,
    submit_once,
    submit_once_bytes,
)


@pytest.fixture(autouse=True)
def _clean_idempotency() -> None:
    reset_idempotency()
    yield
    reset_idempotency()


def test_idempotency_key_is_stable() -> None:
    a = idempotency_key("t2v", "model", "a prompt", 5, "16:9")
    b = idempotency_key("t2v", "model", "a prompt", 5, "16:9")
    c = idempotency_key("t2v", "model", "other", 5, "16:9")

    assert a == b
    assert a != c


async def test_submit_once_deduplicates_concurrent_calls() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers.get("Idempotency-Key", ""))
        return httpx.Response(200, json={"task_id": "t-1"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://vendor") as client:
        results = await asyncio.gather(
            *(
                submit_once(client, "POST", "/v1/tasks", key="key-1", vendor="T")
                for _ in range(5)
            )
        )

    assert len(calls) == 1
    assert all(result["task_id"] == "t-1" for result in results)


async def test_submit_once_sends_idempotency_header() -> None:
    """幂等键必须真的发给厂商，否则「服务端已受理但响应 502」时厂商仍会二次建单。"""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        await submit_once(client, "POST", "/v1/tasks", key="key-abc", vendor="T")

    assert seen == ["key-abc"]


async def test_submit_once_caches_success_across_sequential_calls() -> None:
    """进程内缓存：成功后再调不应重新发请求。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"task_id": "t-1"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        first = await submit_once(client, "POST", "/v1/tasks", key="k", vendor="T")
        second = await submit_once(client, "POST", "/v1/tasks", key="k", vendor="T")

    assert calls["n"] == 1
    assert first == second


async def test_submit_once_different_keys_are_independent() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"n": calls["n"]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        await submit_once(client, "POST", "/v1/tasks", key="k1", vendor="T")
        await submit_once(client, "POST", "/v1/tasks", key="k2", vendor="T")

    assert calls["n"] == 2


async def test_submit_once_does_not_cache_failures() -> None:
    """失败不能缓存，否则重试永远拿到同一个错误。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, json={"task_id": "t-1"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        with pytest.raises(ProviderTransientError):
            await submit_once(client, "POST", "/v1/tasks", key="k", vendor="T")
        result = await submit_once(client, "POST", "/v1/tasks", key="k", vendor="T")

    assert result["task_id"] == "t-1"
    assert calls["n"] == 2


async def test_submit_once_bytes_deduplicates() -> None:
    """配音返回二进制流，同样需要幂等保护。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=b"audio-bytes")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        results = await asyncio.gather(
            *(
                submit_once_bytes(client, "POST", "/audio", key="tts-1", vendor="T")
                for _ in range(4)
            )
        )

    assert calls["n"] == 1
    assert all(content == b"audio-bytes" for content in results)


async def test_submit_once_bytes_sends_idempotency_header() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, content=b"audio")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        await submit_once_bytes(client, "POST", "/audio", key="tts-key", vendor="T")

    assert seen == ["tts-key"]


async def test_submit_once_bytes_does_not_cache_failures() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, content=b"audio")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        with pytest.raises(ProviderTransientError):
            await submit_once_bytes(client, "POST", "/audio", key="k", vendor="T")
        content = await submit_once_bytes(client, "POST", "/audio", key="k", vendor="T")

    assert content == b"audio"


async def test_request_bytes_rejects_empty_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        with pytest.raises(ProviderError):
            await request_bytes(client, "POST", "/audio", vendor="T")


async def test_request_bytes_classifies_5xx_as_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://vendor"
    ) as client:
        with pytest.raises(ProviderTransientError):
            await request_bytes(client, "POST", "/audio", vendor="T")


async def test_store_signed_url_writes_file(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("sign") == "abc"
        return httpx.Response(200, content=b"video-bytes")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await store_signed_url(
            client,
            "https://cdn.example.com/clip.mp4?sign=abc",
            tmp_path,
            media_prefix="/media",
            vendor="T",
        )

    assert url.startswith("/media/t2v-")
    assert url.endswith(".mp4")
    saved = tmp_path / url.split("/", 2)[2]
    assert saved.read_bytes() == b"video-bytes"


# ---------------- Provider 层接入验证 ----------------


async def test_image_provider_retries_without_double_charging(tmp_path: Path) -> None:
    """关键场景：生图首次返回 502（服务端可能已受理并计费），重试必须带同一幂等键。

    厂商侧据此去重，不会因为我们的重试而二次建单。
    """
    from app.config import Settings
    from app.providers.image.siliconflow_provider import SiliconFlowImageProvider

    attempts: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/images/generations":
            attempts.append(request.headers.get("Idempotency-Key"))
            if len(attempts) == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(200, json={"images": [{"url": "https://cdn/x.png"}]})
        return httpx.Response(200, content=b"png-bytes")

    settings = Settings(
        SILICONFLOW_API_KEY="k",
        LOCAL_STORAGE_DIR=str(tmp_path),
        PROVIDER_RETRIES=3,
        PROVIDER_BACKOFF=0.0,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowImageProvider(settings, client=client)
        result = await provider.text_to_image("a cat", style="cinematic", seed=7)

    assert len(attempts) == 2, "应当重试一次"
    assert attempts[0] == attempts[1], "重试必须复用同一个幂等键，否则厂商会二次计费"
    assert attempts[0], "必须携带 Idempotency-Key 头"
    assert result.url.startswith("/media/")


async def test_image_provider_different_scenes_use_different_keys(tmp_path: Path) -> None:
    """不同分镜必须用不同幂等键，否则第二幕会拿到第一幕的缓存图。"""
    from app.config import Settings
    from app.providers.image.siliconflow_provider import SiliconFlowImageProvider

    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/images/generations":
            keys.append(request.headers.get("Idempotency-Key"))
            return httpx.Response(200, json={"images": [{"url": "https://cdn/x.png"}]})
        return httpx.Response(200, content=b"png-bytes")

    settings = Settings(
        SILICONFLOW_API_KEY="k",
        LOCAL_STORAGE_DIR=str(tmp_path),
        PROVIDER_RETRIES=1,
        PROVIDER_BACKOFF=0.0,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowImageProvider(settings, client=client)
        await provider.text_to_image("scene one", style="cinematic", seed=1)
        await provider.text_to_image("scene two", style="cinematic", seed=2)

    assert len(keys) == 2
    assert keys[0] != keys[1]


async def test_tts_provider_retries_without_double_charging(tmp_path: Path) -> None:
    """配音同样是付费调用，重试必须复用幂等键。"""
    from app.config import Settings
    from app.providers.tts.siliconflow_provider import SiliconFlowTTSProvider

    attempts: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.headers.get("Idempotency-Key"))
        if len(attempts) == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, content=b"audio-bytes")

    settings = Settings(
        SILICONFLOW_API_KEY="k",
        LOCAL_STORAGE_DIR=str(tmp_path),
        PROVIDER_RETRIES=3,
        PROVIDER_BACKOFF=0.0,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowTTSProvider(settings, client=client)
        result = await provider.synthesize("测试配音", voice="default")

    assert len(attempts) == 2
    assert attempts[0] == attempts[1], "重试必须复用同一个幂等键"
    assert attempts[0]
    assert result.url.startswith("/media/")
