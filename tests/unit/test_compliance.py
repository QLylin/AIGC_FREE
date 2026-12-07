"""合规测试：AI 生成内容标识（显式 + 隐式）与内容审核。

依据《人工智能生成合成内容标识办法》（2025-09-01 施行）：
视频需在起始画面有显著标识，文件元数据需有隐式标识。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.services.ai_label import AiLabelOptions, drawtext_filter, metadata_args
from app.services.compose import ComposeInput, ComposeService
from app.services.media_probe import derive_ffprobe
from app.services.moderation import (
    ContentRejectedError,
    assert_topic_allowed,
    check_topic,
    normalize,
)

FFMPEG = (
    "C:/Users/Assess/AppData/Local/Microsoft/WinGet/Packages/"
    "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe/"
    "ffmpeg-9.1-full_build/bin/ffmpeg.exe"
)
FFPROBE = derive_ffprobe(FFMPEG)
HAS_FFMPEG = Path(FFMPEG).exists() and Path(FFPROBE).exists()


# ---------------- 显式标识 ----------------


def test_drawtext_covers_opening_seconds() -> None:
    """法规要求起始画面有标识，因此 enable 必须限定在开头。"""
    filter_text = drawtext_filter(AiLabelOptions(text="AI生成", seconds=3.0))

    assert "drawtext=" in filter_text
    assert "text='AI生成'" in filter_text
    assert "enable='lt(t,3.0)'" in filter_text


def test_drawtext_escapes_special_characters() -> None:
    """冒号、单引号、反斜杠不转义会直接破坏 ffmpeg 滤镜语法。"""
    filter_text = drawtext_filter(AiLabelOptions(text="AI:生成'测试'"))

    assert "\\:" in filter_text
    assert "\\'" in filter_text


def test_drawtext_empty_text_produces_no_filter() -> None:
    assert drawtext_filter(AiLabelOptions(text="")) == ""


def test_drawtext_includes_font_file_when_provided() -> None:
    filter_text = drawtext_filter(
        AiLabelOptions(text="AI生成", font_file="C:/Windows/Fonts/msyh.ttc")
    )

    assert "fontfile=" in filter_text
    assert "msyh.ttc" in filter_text


# ---------------- 隐式标识 ----------------


def test_metadata_contains_required_fields() -> None:
    """隐式标识须含生成合成属性、服务提供者名称、内容编号。"""
    args = metadata_args(provider_name="AIGC_FREE", content_id="abc123", model="test-model")
    joined = " ".join(args)

    assert "AI-generated content" in joined, "缺少生成合成属性信息"
    assert "AIGC_FREE" in joined, "缺少服务提供者名称"
    assert "abc123" in joined, "缺少内容编号"
    assert "AIGC=1" in joined, "缺少平台可识别的 AIGC 字段"
    assert "test-model" in joined


def test_metadata_works_without_model() -> None:
    args = metadata_args(provider_name="X", content_id="c1")
    assert " ".join(args).count("model=") == 0


# ---------------- 合成接入 ----------------


def test_compose_command_includes_label_and_metadata(tmp_path: Path) -> None:
    service = ComposeService(
        str(tmp_path),
        ai_label=AiLabelOptions(text="AI生成"),
        provider_name="AIGC_FREE",
    )
    command = service.build_command("p1", [ComposeInput(video_path="a.mp4", duration=4.0)])
    joined = " ".join(command)

    assert "drawtext=" in joined, "成片必须带显式标识"
    assert "AI-generated content" in joined, "成片必须带隐式标识"
    assert "p1" in joined


def test_compose_can_disable_label(tmp_path: Path) -> None:
    """内部测试时可关闭，但元数据标识仍保留——那部分不遮挡画面。"""
    service = ComposeService(str(tmp_path), ai_label=None, provider_name="X")
    command = service.build_command("p1", [ComposeInput(video_path="a.mp4", duration=4.0)])
    joined = " ".join(command)

    assert "drawtext=" not in joined
    assert "AI-generated content" in joined


def test_label_is_applied_before_subtitles(tmp_path: Path) -> None:
    """标识在字幕之前烧录，避免被字幕滤镜覆盖。"""
    service = ComposeService(str(tmp_path), ai_label=AiLabelOptions(text="AI生成"))
    srt = tmp_path / "p1.srt"
    srt.write_text("1\n", encoding="utf-8")

    command = service.build_command(
        "p1", [ComposeInput(video_path="a.mp4", duration=4.0)], srt_path=srt
    )
    graph = command[command.index("-filter_complex") + 1]

    assert graph.index("drawtext=") < graph.index("subtitles=")


@pytest.mark.skipif(not HAS_FFMPEG, reason="本机没有 ffmpeg")
def test_labeled_output_is_readable_and_carries_metadata(tmp_path: Path) -> None:
    """真跑一次：确认带标识的成片能被 ffprobe 正常读取且元数据存在。"""
    source = tmp_path / "clip.mp4"
    subprocess.run(
        [
            FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=24",
            "-t", "2", "-pix_fmt", "yuv420p", str(source),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )

    storage = tmp_path / "storage"
    storage.mkdir()
    service = ComposeService(
        str(storage),
        ffmpeg_binary=FFMPEG,
        ai_label=AiLabelOptions(text="AI", font_size=16, seconds=2.0),
        provider_name="AIGC_FREE",
    )
    command = service.build_command("p1", [ComposeInput(video_path=str(source), duration=2.0)])

    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, f"ffmpeg 失败: {result.stderr[-500:]}"

    output = storage / "p1.mp4"
    assert output.is_file()

    probe = subprocess.run(
        [
            FFPROBE, "-v", "error", "-show_entries",
            "format=duration:format_tags=comment,AIGC,description",
            "-of", "json", str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0
    import json

    payload = json.loads(probe.stdout)
    tags = payload["format"].get("tags", {})
    assert tags.get("comment") == "AI-generated content"
    # mp4 muxer 会丢弃自定义键，所以关键信息必须在标准字段里
    assert "AIGC_FREE" in tags.get("description", "")
    assert "AIGC=1" in tags.get("description", "")
    assert "p1" in tags.get("description", "")
    assert float(payload["format"]["duration"]) > 0


# ---------------- 内容审核 ----------------


def test_normal_topic_passes() -> None:
    assert check_topic("一只猫在赛博城市里漫步").allowed


def test_blocked_keyword_is_rejected() -> None:
    assert not check_topic("色情内容").allowed


def test_keyword_with_spaces_cannot_bypass() -> None:
    """插空格是最常见的绕过手法。"""
    assert not check_topic("色 情 内容").allowed


def test_keyword_with_punctuation_cannot_bypass() -> None:
    assert not check_topic("色.情.内.容").allowed


def test_keyword_with_zero_width_chars_cannot_bypass() -> None:
    assert not check_topic("色\u200b情").allowed


def test_case_insensitive_for_english() -> None:
    assert not check_topic("PORN video").allowed
    assert not check_topic("Porn video").allowed


def test_empty_topic_is_rejected() -> None:
    assert not check_topic("").allowed
    assert not check_topic("   ").allowed


def test_normalize_strips_noise() -> None:
    assert normalize("A B-C_D!") == "abcd"
    assert normalize("色\u200b情") == "色情"


def test_assert_topic_allowed_raises() -> None:
    with pytest.raises(ContentRejectedError):
        assert_topic_allowed("赌博")


def test_extra_keywords_can_be_added() -> None:
    assert check_topic("内部代号X").allowed
    assert not check_topic("内部代号X", extra_keywords=frozenset({"内部代号"})).allowed


def test_false_positive_is_avoided() -> None:
    """正常主题不应被误拦。"""
    for topic in ("猫在雨夜行走", "赛博朋克城市", "春天的花园", "a cat in the rain"):
        assert check_topic(topic).allowed, f"误拦了正常主题: {topic}"
