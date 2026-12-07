"""背景音乐混音：命令构造与真实渲染。

BGM 不是「加个输入」那么简单，两个坑必须钉死：
1. 音乐通常比成片短，不循环就会后半段静音 → `-stream_loop -1` + `atrim`；
2. 混音不能把成片拉长 → `amix duration=first`，以旁白长度为准。
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

import pytest

from app.domain.models import Scene, VideoProject
from app.services.compose import ComposeInput, ComposeService
from app.services.media_probe import derive_ffprobe

_CANDIDATES = (
    "C:/Users/Assess/AppData/Local/Microsoft/WinGet/Packages/"
    "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe/ffmpeg-9.1-full_build/bin/ffmpeg.exe",
)
FFMPEG = shutil.which("ffmpeg") or next((p for p in _CANDIDATES if Path(p).exists()), "")
HAS_FFMPEG = bool(FFMPEG)


def _make_bgm(tmp_path: Path, seconds: float = 2.0) -> Path:
    target = tmp_path / "bgm.wav"
    subprocess.run(  # noqa: S603
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=220:duration={seconds}",
         "-c:a", "pcm_s16le", "-y", str(target)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return target


def test_command_loops_and_trims_bgm(tmp_path: Path) -> None:
    """BGM 短于成片时必须循环，并按成片长度截断。"""
    bgm = _make_bgm(tmp_path, seconds=2.0)
    service = ComposeService(str(tmp_path), bgm_path=str(bgm), bgm_volume=0.2)
    inputs = [ComposeInput(video_path="a.mp4", duration=8.0)]

    command = service.build_command("p1", inputs)
    graph = command[command.index("-filter_complex") + 1]

    assert "-stream_loop" in command and command[command.index("-stream_loop") + 1] == "-1"
    assert "atrim=duration=8.000" in graph
    assert "volume=0.200" in graph


def test_bgm_mixes_with_narration_keeping_its_length(tmp_path: Path) -> None:
    bgm = _make_bgm(tmp_path)
    service = ComposeService(str(tmp_path), bgm_path=str(bgm))
    inputs = [ComposeInput(video_path="a.mp4", duration=4.0, audio_path="voice.mp3")]

    command = service.build_command("p1", inputs)
    graph = command[command.index("-filter_complex") + 1]

    assert "amix=inputs=2:duration=first:normalize=0" in graph
    # 映射的音频标签必须是混音后的，不能只剩旁白或只剩 BGM
    assert "[amix]" in command


def test_missing_bgm_file_degrades_instead_of_failing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """配错路径不该让整条片子失败，降级为无 BGM 并留下告警。"""
    with caplog.at_level(logging.WARNING):
        service = ComposeService(str(tmp_path), bgm_path=str(tmp_path / "nope.mp3"))

    assert service.bgm_path is None
    assert "BGM 文件不存在" in caplog.text
    command = service.build_command("p1", [ComposeInput(video_path="a.mp4", duration=2.0)])
    assert "-stream_loop" not in command


def test_bgm_volume_is_clamped(tmp_path: Path) -> None:
    bgm = _make_bgm(tmp_path)

    assert ComposeService(str(tmp_path), bgm_path=str(bgm), bgm_volume=5).bgm_volume == 1.0
    assert ComposeService(str(tmp_path), bgm_path=str(bgm), bgm_volume=-1).bgm_volume == 0.0


@pytest.mark.skipif(not HAS_FFMPEG, reason="本机没有 ffmpeg")
async def test_render_with_bgm_keeps_film_length(tmp_path: Path) -> None:
    """真实渲染：8 秒画面 + 2 秒音乐 + 8 秒旁白，成片仍是 8 秒且带音轨。"""
    video = tmp_path / "clip.mp4"
    subprocess.run(  # noqa: S603
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=320x180:d=8",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(video)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    voice = tmp_path / "voice.wav"
    subprocess.run(  # noqa: S603
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
         "-c:a", "pcm_s16le", "-y", str(voice)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    bgm = _make_bgm(tmp_path, seconds=2.0)

    project = VideoProject(
        topic="bgm",
        aspect_ratio="16:9",
        scenes=[
            Scene(
                index=1,
                narration="旁白",
                image_prompt="x",
                motion_prompt="x",
                duration_seconds=8.0,
                video_url=str(video),
                audio_url=str(voice),
            )
        ],
    )
    service = ComposeService(str(tmp_path), ffmpeg_binary=FFMPEG, bgm_path=str(bgm))
    output = await service.compose(project)

    produced = tmp_path / Path(output).name
    assert produced.exists()

    probe = subprocess.run(  # noqa: S603
        [derive_ffprobe(FFMPEG), "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(produced)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    import json

    info = json.loads(probe.stdout)
    duration = float(info["format"]["duration"])
    streams = [s["codec_type"] for s in info["streams"]]

    assert 7.5 < duration < 8.6, f"成片长度应等于旁白长度，实际 {duration}"
    assert "audio" in streams, "混音后必须仍有音轨"
