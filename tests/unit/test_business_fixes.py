"""业务层缺陷回归测试：字幕对齐、音色生效、ffmpeg 超时、参数归一化。

这些缺陷的共同点是「代码写了但没接线」或「没有护栏」，单元测试覆盖不到，
只有真正跑一遍才会暴露。
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.domain.models import Scene, TaskStatus, VideoProject
from app.providers.base import GenerationResult
from app.services.audio import AudioService
from app.services.compose import ComposeService
from app.services.media_probe import (
    MediaProbeError,
    derive_ffprobe,
    probe_duration,
    probe_video_spec,
)
from app.services.subtitle import SubtitleService

FFMPEG = (
    "C:/Users/Assess/AppData/Local/Microsoft/WinGet/Packages/"
    "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe/"
    "ffmpeg-9.1-full_build/bin/ffmpeg.exe"
)
FFPROBE = derive_ffprobe(FFMPEG)
HAS_FFMPEG = Path(FFMPEG).exists() and Path(FFPROBE).exists()


# ---------------- 字幕对齐（此前 align_to_audio 从未被生产代码调用） ----------------


class _StubTTS:
    def __init__(self) -> None:
        self.voices: list[str] = []

    async def with_retry(self, fn: Any, **_: Any) -> Any:
        return await fn()

    async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
        self.voices.append(voice)
        return GenerationResult(url="/media/tts-x.mp3", meta={})


async def test_voice_override_reaches_provider(tmp_path: Path) -> None:
    """前端音色下拉框此前是纯装饰：选择存进 meta 但从不被读取。"""
    provider = _StubTTS()
    service = AudioService(provider, voice="default-voice", storage_dir=tmp_path)
    scenes = [Scene(index=1, narration="旁白", image_prompt="p", motion_prompt="m")]

    await service.generate_all(scenes, voice="zh-CN-YunxiNeural")

    assert provider.voices == ["zh-CN-YunxiNeural"]


async def test_voice_falls_back_to_default_when_not_specified(tmp_path: Path) -> None:
    provider = _StubTTS()
    service = AudioService(provider, voice="default-voice", storage_dir=tmp_path)
    scenes = [Scene(index=1, narration="旁白", image_prompt="p", motion_prompt="m")]

    await service.generate_all(scenes)

    assert provider.voices == ["default-voice"]


async def test_empty_narration_skips_tts(tmp_path: Path) -> None:
    provider = _StubTTS()
    service = AudioService(provider, storage_dir=tmp_path)
    scenes = [Scene(index=1, narration="   ", image_prompt="p", motion_prompt="m")]

    await service.generate_all(scenes)

    assert provider.voices == []
    assert scenes[0].audio_url is None


async def test_measure_durations_reads_real_audio(tmp_path: Path) -> None:
    """实测旁白时长是字幕对齐的前提。"""
    if not HAS_FFMPEG:
        pytest.skip("本机没有 ffmpeg/ffprobe")

    audio = tmp_path / "tts-1.mp3"
    subprocess.run(
        [
            FFMPEG, "-y", "-f", "lavfi", "-i", "anullsrc=r=32000:cl=mono",
            "-t", "3", "-q:a", "9", str(audio),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )

    service = AudioService(_StubTTS(), storage_dir=tmp_path, ffprobe_binary=FFPROBE)
    scenes = [
        Scene(index=1, narration="a", image_prompt="p", motion_prompt="m", audio_url="/media/tts-1.mp3")
    ]

    durations = await service.measure_durations(scenes)

    assert 1 in durations
    assert 2.5 <= durations[1] <= 3.5


async def test_measure_durations_tolerates_missing_file(tmp_path: Path) -> None:
    """探测失败不该让整条流水线挂掉，应退回 LLM 预估时长。"""
    service = AudioService(_StubTTS(), storage_dir=tmp_path, ffprobe_binary=FFPROBE)
    scenes = [
        Scene(index=1, narration="a", image_prompt="p", motion_prompt="m", audio_url="/media/nope.mp3")
    ]

    durations = await service.measure_durations(scenes)

    assert durations == {}


async def test_measure_durations_skips_scenes_without_audio(tmp_path: Path) -> None:
    service = AudioService(_StubTTS(), storage_dir=tmp_path, ffprobe_binary=FFPROBE)
    scenes = [Scene(index=1, narration="a", image_prompt="p", motion_prompt="m")]

    assert await service.measure_durations(scenes) == {}


def test_subtitle_timeline_follows_aligned_durations() -> None:
    """字幕时间轴必须基于对齐后的时长，否则旁白会压到下一句。"""
    scenes = [
        Scene(index=1, narration="第一句", image_prompt="p", motion_prompt="m", duration_seconds=5.0),
        Scene(index=2, narration="第二句", image_prompt="p", motion_prompt="m", duration_seconds=5.0),
    ]

    # 实测第一句只有 2 秒
    SubtitleService.align_to_audio(scenes, {1: 2.0})
    srt = SubtitleService().build_srt(scenes)

    assert "00:00:00,000 --> 00:00:02,000" in srt, "第一句字幕应缩短到 2 秒"
    assert "00:00:02,000 --> 00:00:07,000" in srt, "第二句起点应随之前移"


# ---------------- pipeline 接线 ----------------


async def test_pipeline_aligns_before_generating_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关键顺序：必须先配音、再按实测时长生视频。

    反过来做（先生视频后改时长）会导致字幕超出已生成的画面。
    """
    from app.core.pipeline import VideoPipeline
    from app.infra.bus import EventBus
    from app.services.image import ImageService
    from app.services.script import ScriptService
    from app.services.video import VideoService

    order: list[str] = []
    video_seconds: list[float] = []

    class _LLM:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict]:
            return [
                {
                    "narration": "旁白",
                    "image_prompt": "p",
                    "motion_prompt": "m",
                    "duration_seconds": 5.0,
                }
            ]

    class _Image:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def text_to_image(self, prompt: str, **_: Any) -> GenerationResult:
            order.append("image")
            return GenerationResult(url="/media/i.png", meta={})

    class _Video:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def image_to_video(
            self, image_url: str, motion_prompt: str, *, seconds: float, aspect_ratio: str
        ) -> GenerationResult:
            order.append("video")
            video_seconds.append(seconds)
            return GenerationResult(url="/media/v.mp4", meta={})

    class _TTS:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
            order.append("audio")
            return GenerationResult(url="/media/a.mp3", meta={})

    class _Compose:
        async def compose(self, project: VideoProject, *, srt_path: Path | None = None) -> str:
            order.append("compose")
            return "/media/out.mp4"

    class _Audio(AudioService):
        async def measure_durations(self, scenes: Any) -> dict[int, float]:
            order.append("measure")
            return {1: 8.0}

    pipeline = VideoPipeline(
        script=ScriptService(_LLM()),  # type: ignore[arg-type]
        image=ImageService(_Image(), max_parallel=1),  # type: ignore[arg-type]
        video=VideoService(_Video(), max_parallel=1),  # type: ignore[arg-type]
        audio=_Audio(_TTS(), storage_dir=tmp_path),  # type: ignore[arg-type]
        compose=_Compose(),  # type: ignore[arg-type]
        bus=EventBus(),
        subtitle=SubtitleService(tmp_path),
    )

    project = VideoProject(topic="t", scene_count=1)
    result = await pipeline.run(project)

    assert result.status == TaskStatus.COMPLETED
    assert order.index("audio") < order.index("measure"), "配音必须先于时长探测"
    assert order.index("measure") < order.index("video"), "时长对齐必须先于生视频"
    assert video_seconds == [8.0], "生视频必须使用实测时长，而非 LLM 预估的 5.0"


async def test_pipeline_survives_duration_probe_failure(tmp_path: Path) -> None:
    """探测失败时退回 LLM 预估时长，流水线不能挂。"""
    from app.core.pipeline import VideoPipeline
    from app.infra.bus import EventBus
    from app.services.image import ImageService
    from app.services.script import ScriptService
    from app.services.video import VideoService

    class _LLM:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict]:
            return [
                {"narration": "旁白", "image_prompt": "p", "motion_prompt": "m", "duration_seconds": 5.0}
            ]

    class _Image:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def text_to_image(self, prompt: str, **_: Any) -> GenerationResult:
            return GenerationResult(url="/media/i.png", meta={})

    class _Video:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def image_to_video(
            self, image_url: str, motion_prompt: str, *, seconds: float, aspect_ratio: str
        ) -> GenerationResult:
            return GenerationResult(url="/media/v.mp4", meta={})

    class _TTS:
        async def with_retry(self, fn: Any, **_: Any) -> Any:
            return await fn()

        async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
            return GenerationResult(url="/media/a.mp3", meta={})

    class _Compose:
        async def compose(self, project: VideoProject, *, srt_path: Path | None = None) -> str:
            return "/media/out.mp4"

    pipeline = VideoPipeline(
        script=ScriptService(_LLM()),  # type: ignore[arg-type]
        image=ImageService(_Image(), max_parallel=1),  # type: ignore[arg-type]
        video=VideoService(_Video(), max_parallel=1),  # type: ignore[arg-type]
        audio=AudioService(_TTS(), storage_dir=tmp_path),  # type: ignore[arg-type]
        compose=_Compose(),  # type: ignore[arg-type]
        bus=EventBus(),
        subtitle=SubtitleService(tmp_path),
    )

    result = await pipeline.run(VideoProject(topic="t", scene_count=1))

    assert result.status == TaskStatus.COMPLETED
    assert result.scenes[0].duration_seconds == 5.0, "探测失败应保留 LLM 预估时长"


# ---------------- ffmpeg 超时（此前完全缺失） ----------------


async def test_compose_times_out_instead_of_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ffmpeg 挂起会让任务永久卡在 composing 状态，必须有硬超时。"""

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout", 0))

    monkeypatch.setattr("app.services.compose.subprocess.run", fake_run)

    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "clip-1.mp4").write_bytes(b"data")

    service = ComposeService(str(storage), ffmpeg_timeout=1.0)
    project = VideoProject(
        id="p1",
        scenes=[
            Scene(
                index=1,
                narration="a",
                image_prompt="p",
                motion_prompt="m",
                video_url="/media/clip-1.mp4",
            )
        ],
    )

    with pytest.raises(RuntimeError, match="超时"):
        await service.compose(project)


async def test_compose_passes_timeout_to_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        captured.update(kwargs)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr("app.services.compose.subprocess.run", fake_run)

    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "clip-1.mp4").write_bytes(b"data")

    service = ComposeService(str(storage), ffmpeg_timeout=42.0)
    await service.compose(
        VideoProject(
            id="p1",
            scenes=[
                Scene(
                    index=1,
                    narration="a",
                    image_prompt="p",
                    motion_prompt="m",
                    video_url="/media/clip-1.mp4",
                )
            ],
        )
    )

    assert captured["timeout"] == 42.0


# ---------------- 媒体探测 ----------------


def test_probe_duration_rejects_missing_binary() -> None:
    with pytest.raises(MediaProbeError, match="找不到 ffprobe"):
        probe_duration("x.mp3", ffprobe_binary="definitely-not-a-real-binary")


def test_probe_duration_rejects_non_media_file(tmp_path: Path) -> None:
    if not HAS_FFMPEG:
        pytest.skip("本机没有 ffprobe")

    bogus = tmp_path / "not-audio.mp3"
    bogus.write_bytes(b"this is not audio")

    with pytest.raises(MediaProbeError):
        probe_duration(bogus, ffprobe_binary=FFPROBE)


def test_probe_video_spec_reads_dimensions(tmp_path: Path) -> None:
    if not HAS_FFMPEG:
        pytest.skip("本机没有 ffmpeg/ffprobe")

    clip = tmp_path / "clip.mp4"
    subprocess.run(
        [
            FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=24",
            "-t", "1", "-pix_fmt", "yuv420p", str(clip),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )

    spec = probe_video_spec(clip, ffprobe_binary=FFPROBE)

    assert spec["width"] == 320
    assert spec["height"] == 240
    assert spec["pix_fmt"] == "yuv420p"


def test_derive_ffprobe_from_ffmpeg_path() -> None:
    assert derive_ffprobe(FFMPEG).endswith("ffprobe.exe")
    assert derive_ffprobe("ffmpeg") == "ffprobe"


# ---------------- 音色白名单 ----------------


def test_voice_whitelist_rejects_arbitrary_values() -> None:
    """音色名会原样发给厂商，不能让客户端任意传值。"""
    from app.api.schemas import ALLOWED_VOICES, CreateVideoRequest

    ok = CreateVideoRequest(topic="t", voice="zh-CN-YunxiNeural")
    assert ok.resolved_voice() == "zh-CN-YunxiNeural"

    injected = CreateVideoRequest(topic="t", voice="../../etc/passwd")
    assert injected.resolved_voice() == "zh-CN-XiaoxiaoNeural"
    assert injected.resolved_voice() in ALLOWED_VOICES
