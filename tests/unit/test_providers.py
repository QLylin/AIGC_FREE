"""Provider 单测：全部走 httpx MockTransport 或注入替身，不打真实网络。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.core.exceptions import ProviderError, ProviderTransientError
from app.providers.image.openai_provider import OpenAIImageProvider
from app.providers.llm.openai_provider import OpenAILLMProvider
from app.providers.tts.edge_provider import EdgeTTSProvider
from app.providers.video.kling_provider import KlingVideoProvider


def make_client(handler: Any, base_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url)


def llm_response(content: str) -> dict[str, Any]:
    return {"choices": [{"message": {"content": content}}]}


async def test_llm_parses_scenes(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        payload = llm_response(
            json.dumps(
                {
                    "scenes": [
                        {
                            "narration": "第一幕",
                            "image_prompt": "a cat",
                            "motion_prompt": "dolly in",
                            "duration_seconds": 4,
                        }
                    ]
                }
            )
        )
        return httpx.Response(200, json=payload)

    provider = OpenAILLMProvider(settings, client=make_client(handler, settings.OPENAI_BASE_URL))
    scenes = await provider.generate_script("主题", style="cinematic", scene_count=1)

    assert scenes[0]["narration"] == "第一幕"
    assert scenes[0]["duration_seconds"] == 4.0


async def test_llm_retries_once_on_invalid_json(settings: Settings) -> None:
    calls = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        content = "这不是 JSON" if calls["count"] == 1 else json.dumps({"scenes": [{"narration": "第二幕"}]})
        return httpx.Response(200, json=llm_response(content))

    provider = OpenAILLMProvider(settings, client=make_client(handler, settings.OPENAI_BASE_URL))
    scenes = await provider.generate_script("主题", style="cinematic", scene_count=1)

    assert calls["count"] == 2
    assert scenes[0]["narration"] == "第二幕"
    assert scenes[0]["image_prompt"] == "第二幕"


async def test_llm_retries_on_rate_limit(settings: Settings) -> None:
    calls = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(200, json=llm_response(json.dumps({"scenes": [{"narration": "ok"}]})))

    provider = OpenAILLMProvider(settings, client=make_client(handler, settings.OPENAI_BASE_URL))
    scenes = await provider.generate_script("主题", style="cinematic", scene_count=1)

    assert calls["count"] == 2
    assert scenes[0]["narration"] == "ok"


async def test_llm_auth_error_is_not_retried(settings: Settings) -> None:
    calls = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(401, json={"error": "invalid api key"})

    provider = OpenAILLMProvider(settings, client=make_client(handler, settings.OPENAI_BASE_URL))

    with pytest.raises(ProviderError):
        await provider.generate_script("主题", style="cinematic", scene_count=1)
    assert calls["count"] == 1


def test_llm_requires_api_key(settings: Settings) -> None:
    broken = settings.model_copy(update={"OPENAI_API_KEY": ""})

    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        OpenAILLMProvider(broken)


async def test_image_stores_decoded_png(settings: Settings) -> None:
    encoded = base64.b64encode(b"fake-png").decode()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/images/generations")
        return httpx.Response(200, json={"data": [{"b64_json": encoded}]})

    provider = OpenAIImageProvider(settings, client=make_client(handler, settings.OPENAI_BASE_URL))
    result = await provider.text_to_image("a cat", style="cinematic", seed=7)

    name = result.url.rsplit("/", 1)[-1]
    assert result.url.startswith("/media/img-")
    assert (Path(settings.LOCAL_STORAGE_DIR) / name).read_bytes() == b"fake-png"
    assert result.meta["seed"] == 7
    assert result.meta["used_ref"] is False


async def test_image_uses_edits_when_reference_given(settings: Settings) -> None:
    storage = Path(settings.LOCAL_STORAGE_DIR)
    storage.mkdir(parents=True, exist_ok=True)
    (storage / "img-ref.png").write_bytes(b"ref")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(b"out").decode()}]})

    provider = OpenAIImageProvider(settings, client=make_client(handler, settings.OPENAI_BASE_URL))
    result = await provider.text_to_image("a cat", style="cinematic", ref_image="/media/img-ref.png")

    assert seen["path"].endswith("/images/edits")
    assert result.meta["used_ref"] is True


def test_image_requires_api_key(settings: Settings) -> None:
    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        OpenAIImageProvider(settings.model_copy(update={"OPENAI_API_KEY": ""}))


def kling_handler(*, task_status: str = "succeed", message: str = "") -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/image2video"):
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "t-1"}})
        if request.url.path.endswith("/image2video/t-1"):
            data: dict[str, Any] = {"task_status": task_status}
            if task_status == "succeed":
                data["task_result"] = {"videos": [{"url": "https://cdn.example.com/v.mp4"}]}
            if message:
                data["task_status_msg"] = message
            return httpx.Response(200, json={"code": 0, "data": data})
        if request.url.host == "cdn.example.com":
            return httpx.Response(200, content=b"video-bytes")
        return httpx.Response(404, json={"error": "not found"})

    return handler


async def test_kling_submits_polls_and_downloads(settings: Settings) -> None:
    client = make_client(kling_handler(), settings.KLING_BASE_URL)
    provider = KlingVideoProvider(settings, client=client)

    result = await provider.image_to_video("/media/img-1.png", "dolly in", seconds=5, aspect_ratio="16:9")

    name = result.url.rsplit("/", 1)[-1]
    assert result.url.startswith("/media/clip-")
    assert (Path(settings.LOCAL_STORAGE_DIR) / name).read_bytes() == b"video-bytes"
    assert result.meta["seconds"] == 5


async def test_kling_failed_task_raises(settings: Settings) -> None:
    client = make_client(kling_handler(task_status="failed", message="内容审核未通过"), settings.KLING_BASE_URL)
    provider = KlingVideoProvider(settings, client=client)

    with pytest.raises(ProviderError, match="内容审核未通过"):
        await provider.image_to_video("/media/img-1.png", "dolly in", seconds=5)


async def test_kling_timeout(settings: Settings) -> None:
    client = make_client(kling_handler(), settings.KLING_BASE_URL)
    provider = KlingVideoProvider(settings.model_copy(update={"KLING_TIMEOUT": 0.0}), client=client)

    with pytest.raises(ProviderTransientError, match="超时"):
        await provider.image_to_video("/media/img-1.png", "dolly in", seconds=5)


def test_kling_requires_credentials(settings: Settings) -> None:
    with pytest.raises(ProviderError, match="KLING_ACCESS_KEY"):
        KlingVideoProvider(settings.model_copy(update={"KLING_ACCESS_KEY": ""}))


class FakeCommunicate:
    def __init__(self, text: str, voice: str) -> None:
        self.text = text
        self.voice = voice

    async def stream(self):
        yield {"type": "audio", "data": b"abc"}
        yield {"type": "WordBoundary", "data": b""}


async def test_edge_tts_writes_audio(settings: Settings) -> None:
    provider = EdgeTTSProvider(settings, communicate_factory=FakeCommunicate)

    result = await provider.synthesize("你好", voice="zh-CN-XiaoxiaoNeural")

    name = result.url.rsplit("/", 1)[-1]
    assert result.url.startswith("/media/tts-")
    assert (Path(settings.LOCAL_STORAGE_DIR) / name).read_bytes() == b"abc"
    assert result.meta["voice"] == "zh-CN-XiaoxiaoNeural"


async def test_edge_tts_rejects_blank_text(settings: Settings) -> None:
    provider = EdgeTTSProvider(settings, communicate_factory=FakeCommunicate)

    with pytest.raises(ProviderError, match="待合成文本为空"):
        await provider.synthesize("   ", voice="zh-CN-XiaoxiaoNeural")
