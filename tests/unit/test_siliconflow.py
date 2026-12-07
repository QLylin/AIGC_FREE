"""硅基流动 Provider 单测：协议适配、参数钳制、轮询状态与落盘。"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.core.exceptions import ProviderError
from app.providers.http import reset_idempotency
from app.providers.image.siliconflow_provider import (
    SiliconFlowImageProvider,
    _extract_image_url,
    _normalize_size,
)
from app.providers.llm.siliconflow_provider import SiliconFlowLLMProvider
from app.providers.tts.siliconflow_provider import SiliconFlowTTSProvider
from app.providers.video.siliconflow_provider import (
    SiliconFlowVideoProvider,
    _clamp_duration,
    _extract_request_id,
    _extract_status,
    _extract_video_url,
    _normalize_ratio,
)

KEY = "sk-test"


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "SILICONFLOW_API_KEY": KEY,
        "SILICONFLOW_BASE_URL": "https://vendor",
        "LOCAL_STORAGE_DIR": str(tmp_path),
        "SILICONFLOW_VIDEO_POLL_INTERVAL": 0,
        "PROVIDER_RETRIES": 1,
        "PROVIDER_BACKOFF": 0,
    }
    base.update(overrides)
    return Settings(**base)


# ------------------------------------------------------------------ 参数规范化


@pytest.mark.parametrize(
    ("seconds", "default", "expected"),
    [
        (None, 5.0, 5),
        (3.0, 5.0, 5),  # 低于下限被钳到 5
        (5.0, 5.0, 5),
        (8.4, 5.0, 8),
        (20.0, 5.0, 15),  # 高于上限被钳到 15
        (0, 5.0, 5),
    ],
)
def test_clamp_duration(seconds: float | None, default: float, expected: int) -> None:
    assert _clamp_duration(seconds, default) == expected


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [("16:9", "16:9"), ("9:16", "9:16"), ("21:9", "21:9"), ("2:1", "16:9"), ("", "16:9")],
)
def test_normalize_ratio(ratio: str, expected: str) -> None:
    assert _normalize_ratio(ratio) == expected


@pytest.mark.parametrize(
    ("size", "expected"),
    [("1024x1024", "1024x1024"), ("1664x928", "1664x928"), ("1664X928", "1664x928"), ("800x800", "1024x1024")],
)
def test_normalize_size(size: str, expected: str) -> None:
    assert _normalize_size(size) == expected


# ------------------------------------------------------------------ 响应解析


def test_extract_request_id() -> None:
    assert _extract_request_id({"requestId": "r-1"}) == "r-1"
    assert _extract_request_id({"request_id": "r-2"}) == "r-2"
    assert _extract_request_id({"other": 1}) is None


def test_extract_status_keeps_vendor_case() -> None:
    # 厂商状态区分大小写，解析器不能归一化
    assert _extract_status({"status": "InProgress"}) == "InProgress"
    assert _extract_status({"status": "Succeed"}) == "Succeed"
    assert _extract_status({}) == ""


def test_extract_video_url() -> None:
    payload = {"status": "Succeed", "results": {"videos": [{"url": "https://cdn/x.mp4?sig=1"}]}}
    assert _extract_video_url(payload) == "https://cdn/x.mp4?sig=1"
    assert _extract_video_url({"results": {"videos": []}}) is None


def test_extract_image_url_supports_both_shapes() -> None:
    assert _extract_image_url({"images": [{"url": "https://cdn/a.png"}]}) == "https://cdn/a.png"
    assert _extract_image_url({"data": [{"url": "https://cdn/b.png"}]}) == "https://cdn/b.png"
    assert _extract_image_url({"images": []}) is None


# ------------------------------------------------------------------ 凭证校验


def test_all_providers_require_key(tmp_path: Path) -> None:
    settings = Settings(SILICONFLOW_API_KEY="", LOCAL_STORAGE_DIR=str(tmp_path))
    for factory in (
        SiliconFlowLLMProvider,
        SiliconFlowImageProvider,
        SiliconFlowVideoProvider,
        SiliconFlowTTSProvider,
    ):
        with pytest.raises(ProviderError, match="SILICONFLOW_API_KEY"):
            factory(settings)


# ------------------------------------------------------------------ LLM


async def test_llm_parses_scenes(tmp_path: Path) -> None:
    content = (
        '{"scenes":[{"narration":"雨夜","image_prompt":"cat","motion_prompt":"dolly",'
        '"duration_seconds":5}]}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/chat/completions"
        # 硅基流动部分模型不支持 json_object，Provider 不应发送该字段
        assert "response_format" not in request.read().decode()
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowLLMProvider(make_settings(tmp_path), client=client)
        scenes = await provider.generate_script("雨夜的猫", style="cinematic", scene_count=1)

    assert scenes[0]["narration"] == "雨夜"
    assert scenes[0]["duration_seconds"] == 5


# ------------------------------------------------------------------ 生图


async def test_image_size_from_aspect_ratio_overrides_config(tmp_path: Path) -> None:
    """按项目比例传进来的尺寸必须覆盖配置默认值，否则永远只能拿到方图。"""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/images/generations":
            bodies.append(__import__("json").loads(request.read().decode()))
            return httpx.Response(200, json={"images": [{"url": "https://cdn/pic.png?sig=1"}]})
        return httpx.Response(200, content=b"PNG-BYTES")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowImageProvider(make_settings(tmp_path), client=client)
        await provider.text_to_image("a cat", style="cinematic", size="1664x928")

    assert bodies[0]["image_size"] == "1664x928"


async def test_image_uses_image_size_and_stores_signed_url(tmp_path: Path) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/images/generations":
            bodies.append(__import__("json").loads(request.read().decode()))
            return httpx.Response(200, json={"images": [{"url": "https://cdn/pic.png?sig=1"}]})
        return httpx.Response(200, content=b"PNG-BYTES")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowImageProvider(make_settings(tmp_path), client=client)
        result = await provider.text_to_image("a cat", style="cinematic", seed=7)

    # 关键协议差异：字段名是 image_size，不是 size
    assert bodies[0]["image_size"] == "1024x1024"
    assert "size" not in bodies[0]
    assert bodies[0]["seed"] == 7
    # 临时 URL 必须落盘成稳定的 /media 地址
    assert result.url.startswith("/media/t2v-")
    assert (tmp_path / Path(result.url).name).read_bytes() == b"PNG-BYTES"


async def test_image_reference_becomes_data_uri(tmp_path: Path) -> None:
    (tmp_path / "ref.png").write_bytes(b"REF")
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/images/generations":
            bodies.append(__import__("json").loads(request.read().decode()))
            return httpx.Response(200, json={"images": [{"url": "https://cdn/pic.png"}]})
        return httpx.Response(200, content=b"PNG")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowImageProvider(make_settings(tmp_path), client=client)
        await provider.text_to_image("a cat", style="cinematic", ref_image="/media/ref.png")

    # 本地 /media 对厂商不可见，必须内联成 data URI
    assert bodies[0]["image"].startswith("data:image/png;base64,")
    assert base64.b64decode(bodies[0]["image"].split(",", 1)[1]) == b"REF"


# ------------------------------------------------------------------ 视频


async def test_video_submit_poll_and_store(tmp_path: Path) -> None:
    reset_idempotency()
    submits: list[dict[str, Any]] = []
    status_bodies: list[dict[str, Any]] = []
    polls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/video/submit":
            submits.append(__import__("json").loads(request.read().decode()))
            return httpx.Response(200, json={"requestId": "r-1"})
        if path == "/video/status":
            status_bodies.append(__import__("json").loads(request.read().decode()))
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(200, json={"status": "InQueue"})
            if polls["n"] == 2:
                return httpx.Response(200, json={"status": "InProgress"})
            return httpx.Response(
                200,
                json={
                    "status": "Succeed",
                    "results": {"videos": [{"url": "https://cdn/out.mp4?sig=1"}]},
                },
            )
        return httpx.Response(200, content=b"MP4-BYTES")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowVideoProvider(make_settings(tmp_path), client=client)
        result = await provider.text_to_video("a cat walking", seconds=8, aspect_ratio="16:9")

    assert submits[0]["duration"] == 8
    assert submits[0]["ratio"] == "16:9"
    assert submits[0]["resolution"] == "768p"
    # 状态轮询用 POST + requestId，而不是 GET
    assert all(body == {"requestId": "r-1"} for body in status_bodies)
    assert len(status_bodies) == 3
    assert result.url.startswith("/media/clip-")
    assert (tmp_path / Path(result.url).name).read_bytes() == b"MP4-BYTES"
    assert result.meta["request_id"] == "r-1"


async def test_video_image_to_video_sends_first_frame(tmp_path: Path) -> None:
    reset_idempotency()
    (tmp_path / "shot.png").write_bytes(b"SHOT")
    submits: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/video/submit":
            submits.append(__import__("json").loads(request.read().decode()))
            return httpx.Response(200, json={"requestId": "r-2"})
        if path == "/video/status":
            return httpx.Response(
                200, json={"status": "Succeed", "results": {"videos": [{"url": "https://cdn/o.mp4"}]}}
            )
        return httpx.Response(200, content=b"MP4")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowVideoProvider(make_settings(tmp_path), client=client)
        result = await provider.image_to_video(
            "/media/shot.png", "slow dolly in", seconds=6, aspect_ratio="16:9"
        )

    images = submits[0]["images"]
    assert images[0]["role"] == "first_frame"
    assert images[0]["url"].startswith("data:image/png;base64,")
    assert result.meta["used_ref"] is True


async def test_video_failed_status_raises(tmp_path: Path) -> None:
    reset_idempotency()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/video/submit":
            return httpx.Response(200, json={"requestId": "r-3"})
        return httpx.Response(200, json={"status": "Failed", "reason": "内容审核未通过"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowVideoProvider(make_settings(tmp_path), client=client)
        with pytest.raises(ProviderError, match="内容审核未通过"):
            await provider.text_to_video("x", seconds=5)


async def test_video_insufficient_balance_is_not_retried(tmp_path: Path) -> None:
    reset_idempotency()
    hits = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        return httpx.Response(402, json={"code": 30001, "message": "balance is insufficient"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowVideoProvider(
            make_settings(tmp_path, PROVIDER_RETRIES=3), client=client
        )
        with pytest.raises(ProviderError, match="402"):
            await provider.text_to_video("x", seconds=5)

    # 402 不可重试：只应发出一次请求，避免无意义重试
    assert hits["n"] == 1


async def test_video_idempotent_submit_sends_once(tmp_path: Path) -> None:
    reset_idempotency()
    submits = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/video/submit":
            submits["n"] += 1
            return httpx.Response(200, json={"requestId": "r-4"})
        if request.url.path == "/video/status":
            return httpx.Response(
                200, json={"status": "Succeed", "results": {"videos": [{"url": "https://cdn/o.mp4"}]}}
            )
        return httpx.Response(200, content=b"MP4")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowVideoProvider(make_settings(tmp_path), client=client)
        await provider.text_to_video("same prompt", seconds=5)
        await provider.text_to_video("same prompt", seconds=5)

    # 相同参数第二次调用复用缓存，不重复建单计费
    assert submits["n"] == 1
    reset_idempotency()


# ------------------------------------------------------------------ TTS


async def test_tts_reads_binary_and_ignores_edge_voice(tmp_path: Path) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/audio/speech"
        bodies.append(__import__("json").loads(request.read().decode()))
        return httpx.Response(200, content=b"MP3-BYTES")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://vendor"
    ) as client:
        provider = SiliconFlowTTSProvider(make_settings(tmp_path), client=client)
        result = await provider.synthesize("雨夜的猫", voice="zh-CN-XiaoxiaoNeural")

    # 传入 Edge 音色名时应回退到硅基流动自己的音色
    assert bodies[0]["voice"] == "FunAudioLLM/CosyVoice2-0.5B:anna"
    assert bodies[0]["response_format"] == "mp3"
    assert (tmp_path / Path(result.url).name).read_bytes() == b"MP3-BYTES"
