"""本地演示 Provider：用 ffmpeg 生成真实素材，无需任何 API Key。

与 stub 的区别：stub 只返回 `stub://` 假 URL，供单元测试验证状态机；
demo 生成真实的 PNG / MP4 / MP3 并落在本地 storage，让整条链路能跑到成片。

这些素材是占位内容（纯色画面 + 正弦音），不是 AI 生成结果。
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.config import Settings, get_settings
from app.providers.base import GenerationResult, ImageProvider, TTSProvider, VideoProvider
from app.providers.stub import StubLLMProvider


def _ffmpeg(settings: Settings) -> str:
    binary = settings.FFMPEG_BINARY
    return shutil.which(binary) or binary


def _run(command: list[str]) -> None:
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()[-3:]
        raise RuntimeError(f"ffmpeg 执行失败: {' | '.join(detail)}")


def _short_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


class DemoImageProvider(ImageProvider):
    """按 seed 生成一张纯色分镜图。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.storage = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage.mkdir(parents=True, exist_ok=True)
        self.prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

    async def text_to_image(
        self,
        prompt: str,
        *,
        style: str,
        seed: int | None = None,
        ref_image: str | None = None,
        size: str | None = None,
    ) -> GenerationResult:
        # 占位图不需要尺寸（纯色块，合成阶段会归一化）
        value = int(seed or 0) % 0xFFFFFF
        color = f"0x{value:06x}"
        name = f"demo-image-{value:06x}.png"
        target = self.storage / name
        if not target.exists():
            command = [
                _ffmpeg(self.settings), "-y", "-f", "lavfi",
                "-i", f"color=c={color}:s=1280x720:r=25",
                "-frames:v", "1", str(target),
            ]
            await asyncio.to_thread(_run, command)
        return GenerationResult(
            url=f"{self.prefix}/{name}",
            meta={"prompt": prompt, "color": color, "demo": True},
        )


class DemoVideoProvider(VideoProvider):
    """把分镜图做成一段静态视频片段；运镜提示词只记录到 meta。

    同时支持文生视频：按提示词 hash 生成一张纯色图再做片段，
    这样 text2video 模式在没有密钥时也能跑通整条链路。
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.storage = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage.mkdir(parents=True, exist_ok=True)
        self.prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

    def _local_image(self, url: str) -> Path:
        prefix = f"{self.prefix}/"
        candidate = self.storage / url[len(prefix) :] if url.startswith(prefix) else Path(url)
        if not candidate.is_file():
            raise ValueError(f"演示模式找不到分镜图: {url}")
        return candidate

    async def text_to_video(
        self,
        prompt: str,
        *,
        seconds: float | None = None,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        duration = max(float(seconds or self.settings.DEFAULT_VIDEO_SECONDS), 1.0)
        name = f"demo-t2v-{_short_hash(prompt + str(duration))}.mp4"
        target = self.storage / name
        if not target.exists():
            color_value = int(_short_hash(prompt), 16) % 0xFFFFFF
            command = [
                _ffmpeg(self.settings), "-y", "-f", "lavfi",
                "-i", f"color=c=0x{color_value:06x}:s=1280x720:r=25",
                "-t", f"{duration:.3f}",
                "-vf", "format=yuv420p", "-c:v", "libx264",
                "-preset", "veryfast", "-pix_fmt", "yuv420p", str(target),
            ]
            await asyncio.to_thread(_run, command)
        return GenerationResult(
            url=f"{self.prefix}/{name}",
            meta={"prompt": prompt, "seconds": duration, "aspect_ratio": aspect_ratio, "demo": True},
        )

    async def image_to_video(
        self,
        image_url: str,
        motion_prompt: str,
        *,
        seconds: float,
        aspect_ratio: str = "16:9",
    ) -> GenerationResult:
        image = self._local_image(image_url)
        duration = max(float(seconds), 1.0)
        name = f"demo-video-{_short_hash(image.name + str(duration))}.mp4"
        target = self.storage / name
        if not target.exists():
            command = [
                _ffmpeg(self.settings), "-y", "-loop", "1", "-i", str(image),
                "-t", f"{duration:.3f}", "-r", "25",
                "-vf",
                "scale=1280:720:force_original_aspect_ratio=decrease,"
                "pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                str(target),
            ]
            await asyncio.to_thread(_run, command)
        return GenerationResult(
            url=f"{self.prefix}/{name}",
            meta={"seconds": duration, "motion_prompt": motion_prompt, "demo": True},
        )


class DemoTTSProvider(TTSProvider):
    """生成低音量正弦音作为占位旁白，保证混音链路可跑通。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.storage = Path(self.settings.LOCAL_STORAGE_DIR)
        self.storage.mkdir(parents=True, exist_ok=True)
        self.prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")

    async def synthesize(self, text: str, *, voice: str) -> GenerationResult:
        duration = min(max(len(text) * 0.18, 1.0), 8.0, self.settings.DEFAULT_VIDEO_SECONDS)
        name = f"demo-audio-{_short_hash(text + voice + str(duration))}.mp3"
        target = self.storage / name
        if not target.exists():
            command = [
                _ffmpeg(self.settings), "-y", "-f", "lavfi",
                "-i", f"sine=frequency=330:duration={duration:.2f}",
                "-af", "volume=0.03", "-c:a", "libmp3lame", str(target),
            ]
            await asyncio.to_thread(_run, command)
        return GenerationResult(
            url=f"{self.prefix}/{name}",
            meta={"text": text, "voice": voice, "demo": True},
        )


class DemoLLMProvider(StubLLMProvider):
    """分镜脚本与 stub 相同，但时长跟随配置（默认 3 秒）。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    async def generate_script(self, topic: str, *, style: str, scene_count: int) -> list[dict[str, Any]]:
        seconds = self.settings.DEFAULT_VIDEO_SECONDS
        return [
            {
                "narration": f"{topic} —— 第 {i} 幕",
                "image_prompt": f"{topic}, cinematic shot {i}, central subject in focus, detailed environment",
                "motion_prompt": (
                    f"The subject of '{topic}' moves gently through the scene, "
                    "a single slow dolly-in camera move, "
                    "soft cinematic key light with cool tone and calm atmosphere, "
                    "ending on a steady composed final frame."
                ),
                "duration_seconds": seconds,
            }
            for i in range(1, scene_count + 1)
        ]


__all__ = [
    "DemoImageProvider",
    "DemoLLMProvider",
    "DemoTTSProvider",
    "DemoVideoProvider",
]
