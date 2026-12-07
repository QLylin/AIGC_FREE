"""合成与字幕单测：命令构造、字幕时间轴、素材解析。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.domain.models import Scene, VideoProject
from app.services.compose import ComposeInput, ComposeService, size_for_aspect
from app.services.subtitle import SubtitleService


def test_build_command_without_audio_or_subtitles(tmp_path: Path) -> None:
    service = ComposeService(str(tmp_path))
    inputs = [ComposeInput(video_path=str(tmp_path / "a.mp4"), duration=4.0)]

    command = service.build_command("p1", inputs)

    assert command[0] == "ffmpeg"
    assert command[command.index("-f") + 1] == "concat"
    assert command[-1].endswith("p1.mp4")
    concat_text = (tmp_path / "p1.txt").read_text(encoding="utf-8")
    assert "file '" in concat_text
    assert "duration 4.0" in concat_text


def test_build_command_always_normalizes_video_params(tmp_path: Path) -> None:
    """参数归一化不能省：各分镜帧率/像素格式不一致时 concat 会报错或画面错乱。"""
    service = ComposeService(str(tmp_path))
    inputs = [ComposeInput(video_path="a.mp4", duration=4.0)]

    command = service.build_command("p1", inputs)
    graph = command[command.index("-filter_complex") + 1]

    assert "fps=24" in graph, "必须固定帧率"
    assert "format=yuv420p" in graph, "必须统一像素格式"
    assert command[command.index("-pix_fmt") + 1] == "yuv420p"
    assert command[command.index("-r") + 1] == "24"


def test_size_for_aspect_maps_common_ratios() -> None:
    assert size_for_aspect("16:9") == (1280, 720)
    assert size_for_aspect("9:16") == (720, 1280)
    assert size_for_aspect("1:1") == (720, 720)
    assert size_for_aspect("4:3") == (960, 720)
    assert size_for_aspect("21:9") == (1680, 720)


def test_size_for_aspect_returns_none_on_invalid_input() -> None:
    assert size_for_aspect("auto") is None
    assert size_for_aspect("16:0") is None
    assert size_for_aspect("") is None


def test_build_command_uses_requested_target_size(tmp_path: Path) -> None:
    """项目请求 9:16 时，输出必须按竖屏尺寸归一化，而不是沿用方形。"""
    service = ComposeService(str(tmp_path))
    inputs = [ComposeInput(video_path="a.mp4", duration=4.0)]

    command = service.build_command("p1", inputs, target_size=size_for_aspect("9:16"))
    graph = command[command.index("-filter_complex") + 1]

    assert "scale=720:1280" in graph
    assert "pad=720:1280" in graph


def test_build_command_scales_to_target_size_without_distortion(tmp_path: Path) -> None:
    """指定目标尺寸时用 pad 保持比例，避免拉伸变形。"""
    service = ComposeService(str(tmp_path), target_size=(1280, 720))
    inputs = [ComposeInput(video_path="a.mp4", duration=4.0)]

    command = service.build_command("p1", inputs)
    graph = command[command.index("-filter_complex") + 1]

    assert "scale=1280:720" in graph
    assert "force_original_aspect_ratio=decrease" in graph
    assert "pad=1280:720" in graph


def test_build_command_escapes_windows_subtitle_path(tmp_path: Path) -> None:
    """Windows 盘符里的冒号会破坏 ffmpeg 滤镜语法，必须转义。"""
    service = ComposeService(str(tmp_path))
    srt = tmp_path / "p1.srt"
    srt.write_text("1\n", encoding="utf-8")
    inputs = [ComposeInput(video_path="a.mp4", duration=4.0)]

    command = service.build_command("p1", inputs, srt_path=srt)
    graph = command[command.index("-filter_complex") + 1]

    assert "subtitles=" in graph
    assert "\\:" in graph or "/" in graph


def test_build_command_with_audio_and_subtitles(tmp_path: Path) -> None:
    service = ComposeService(str(tmp_path))
    inputs = [
        ComposeInput(video_path="a.mp4", duration=4.0, audio_path="a.mp3"),
        ComposeInput(video_path="b.mp4", duration=6.0, audio_path="b.mp3"),
    ]
    srt = tmp_path / "p2.srt"
    srt.write_text("1\n", encoding="utf-8")

    command = service.build_command("p2", inputs, srt_path=srt)

    graph = command[command.index("-filter_complex") + 1]
    assert "subtitles=" in graph
    assert "adelay=0|0[a0]" in graph
    assert "adelay=4000|4000[a1]" in graph
    assert "amix=inputs=2" in graph
    assert "[vout]" in command
    assert "[aout]" in command


def test_build_command_requires_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="没有可合成的视频片段"):
        ComposeService(str(tmp_path)).build_command("p3", [])


def test_build_srt_delegates_to_subtitle_service(tmp_path: Path, sample_scenes: list[Scene]) -> None:
    srt = ComposeService(str(tmp_path)).build_srt(sample_scenes)

    assert "00:00:00,000 --> 00:00:04,000" in srt
    assert "00:00:04,000 --> 00:00:10,000" in srt
    assert "夜色下的城市" in srt


async def test_compose_resolves_local_media(
    tmp_path: Path,
    sample_scenes: list[Scene],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    for name in ("clip-1.mp4", "clip-2.mp4", "tts-1.mp3", "tts-2.mp3"):
        (storage / name).write_bytes(b"data")

    captured: dict[str, list[str]] = {}

    def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        captured["command"] = command
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr("app.services.compose.subprocess.run", fake_run)

    service = ComposeService(str(storage))
    url = await service.compose(VideoProject(id="p4", scenes=sample_scenes))

    assert url == "/media/p4.mp4"
    concat_text = (storage / "p4.txt").read_text(encoding="utf-8")
    assert "clip-1.mp4" in concat_text
    assert "clip-2.mp4" in concat_text
    assert any("tts-1.mp3" in part for part in captured["command"])
    assert any("tts-2.mp3" in part for part in captured["command"])


async def test_compose_without_video_raises(tmp_path: Path) -> None:
    service = ComposeService(str(tmp_path))

    with pytest.raises(ValueError, match="没有可合成的视频片段"):
        await service.compose(VideoProject(id="p5", scenes=[]))


def test_subtitle_align_to_audio_clamps_minimum() -> None:
    scenes = [Scene(index=1, narration="a", image_prompt="a", motion_prompt="a", duration_seconds=5.0)]

    SubtitleService.align_to_audio(scenes, {1: 7.5})
    assert scenes[0].duration_seconds == 7.5

    SubtitleService.align_to_audio(scenes, {1: 0.2})
    assert scenes[0].duration_seconds == 1.0


def test_subtitle_write_creates_file(tmp_path: Path, sample_scenes: list[Scene]) -> None:
    project = VideoProject(id="p6", scenes=sample_scenes)

    path = SubtitleService(tmp_path).write_srt(project)

    assert path.name == "p6.srt"
    assert "夜色下的城市" in path.read_text(encoding="utf-8")
