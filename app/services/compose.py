"""成片合成：片段拼接、旁白混音、字幕烧录。

`build_command` 是纯函数，便于单测断言；`compose` 负责把远程素材落到本地再执行 ffmpeg。
生产环境建议把 ffmpeg 放到独立 worker / GPU 机器上。

拼接前必须做参数归一化：不同分镜可能来自不同模型，帧率、分辨率、像素格式都可能
不一致。concat 滤镜遇到参数不一致会直接报错或输出错乱画面，所以统一 scale 到
目标分辨率、固定帧率、强制 yuv420p——后者还决定 Safari 与移动端能否播放。
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx

from app.domain.models import Scene, VideoProject
from app.services.ai_label import AiLabelOptions, drawtext_filter, metadata_args
from app.services.subtitle import SubtitleService

logger = logging.getLogger(__name__)

FFMPEG_BINARY = "ffmpeg"
DEFAULT_MEDIA_PREFIX = "/media"
DOWNLOAD_TIMEOUT = 120.0
# ffmpeg 挂起会让 _inflight 永不释放、任务永久卡死，必须有硬超时
FFMPEG_TIMEOUT = 900.0
# 统一输出帧率，避免各分镜帧率不一致导致拼接错乱
TARGET_FPS = 24
# 统一像素格式：yuv420p 是 Safari / 移动端唯一能稳定硬解的格式
TARGET_PIX_FMT = "yuv420p"


@dataclass(frozen=True)
class ComposeInput:
    video_path: str
    duration: float
    audio_path: str | None = None


def _escape_filter_path(path: Path) -> str:
    text = str(path).replace("\\", "/")
    return text.replace(":", "\\:").replace("'", "\\'")


def _concat_path(path: str) -> str:
    """concat 清单按自身所在目录解析相对路径，因此统一写绝对路径 + 正斜杠。"""
    text = str(Path(path).resolve()).replace("\\", "/")
    return text.replace("'", "'\\''")


class ComposeService:
    def __init__(
        self,
        storage_dir: str = "./storage",
        *,
        media_prefix: str = DEFAULT_MEDIA_PREFIX,
        ffmpeg_binary: str = FFMPEG_BINARY,
        ffmpeg_timeout: float = FFMPEG_TIMEOUT,
        target_size: tuple[int, int] | None = None,
        ai_label: AiLabelOptions | None = None,
        provider_name: str = "",
    ) -> None:
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.media_prefix = media_prefix.rstrip("/")
        self.ffmpeg_binary = ffmpeg_binary
        self.ffmpeg_timeout = ffmpeg_timeout
        self.target_size = target_size
        # AI 生成内容标识：显式（起始画面文字）+ 隐式（文件元数据）
        self.ai_label = ai_label
        self.provider_name = provider_name
        self._subtitle = SubtitleService(self.storage_dir)

    def build_srt(self, scenes: list[Scene]) -> str:
        """兼容旧调用：委托给 SubtitleService。"""
        return self._subtitle.build_srt(scenes)

    async def compose(self, project: VideoProject, *, srt_path: Path | None = None) -> str:
        inputs = await self._prepare_inputs(project)
        command = self.build_command(project.id, inputs, srt_path=srt_path)
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=self.ffmpeg_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            # 没有超时的话 ffmpeg 挂起会让任务永久卡在 composing 状态
            raise RuntimeError(
                f"ffmpeg 合成超时（>{self.ffmpeg_timeout}s），已中止: {project.id}"
            ) from exc

        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()[-5:]
            raise RuntimeError(f"ffmpeg 合成失败: {' | '.join(detail)}")
        return f"{self.media_prefix}/{project.id}.mp4"

    def build_command(
        self,
        project_id: str,
        inputs: list[ComposeInput],
        *,
        srt_path: Path | None = None,
    ) -> list[str]:
        if not inputs:
            raise ValueError("没有可合成的视频片段")

        concat_list = self.storage_dir / f"{project_id}.txt"
        concat_list.write_text(
            "".join(
                f"file '{_concat_path(item.video_path)}'\nduration {item.duration}\n"
                for item in inputs
            ),
            encoding="utf-8",
        )
        output_path = self.storage_dir / f"{project_id}.mp4"

        command = [self.ffmpeg_binary, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list)]

        audio_positions: list[tuple[int, float]] = []
        position = 1
        offset = 0.0
        for item in inputs:
            if item.audio_path:
                command += ["-i", item.audio_path]
                audio_positions.append((position, offset))
                position += 1
            offset += item.duration

        graph: list[str] = []
        # 当前视频流的标签名（不含方括号）。拼滤镜时统一用 f"[{video_label}]"，
        # 混用带/不带方括号会产生 "[[vnorm]]" 这种非法标签。
        video_label = "0:v"

        # 参数归一化：统一分辨率、帧率与像素格式。
        # 不做这一步，不同分镜参数不一致时 concat 会报错或输出错乱画面。
        normalize = self._normalize_chain()
        if normalize:
            graph.append(f"[{video_label}]{normalize}[vnorm]")
            video_label = "vnorm"

        # 显式标识：法规要求视频起始画面有显著提示标识
        if self.ai_label is not None:
            label_filter = drawtext_filter(self.ai_label)
            if label_filter:
                graph.append(f"[{video_label}]{label_filter}[vlabel]")
                video_label = "vlabel"

        if srt_path is not None:
            graph.append(f"[{video_label}]subtitles='{_escape_filter_path(srt_path)}'[vout]")
            video_label = "vout"

        audio_label: str | None = None
        if audio_positions:
            labels: list[str] = []
            for index, (input_position, start) in enumerate(audio_positions):
                delay_ms = int(round(start * 1000))
                graph.append(f"[{input_position}:a]adelay={delay_ms}|{delay_ms}[a{index}]")
                labels.append(f"[a{index}]")
            graph.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0[aout]")
            audio_label = "[aout]"

        if graph:
            command += ["-filter_complex", ";".join(graph)]
        # -map 需要带方括号的标签；滤镜链内部用不带方括号的变量名
        command += ["-map", f"[{video_label}]"]
        if audio_label is not None:
            command += ["-map", audio_label]
        command += [
            "-c:v",
            "libx264",
            "-pix_fmt",
            TARGET_PIX_FMT,
            "-r",
            str(TARGET_FPS),
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
        ]
        # 隐式标识：法规要求在文件元数据中写入生成合成属性、服务提供者与内容编号
        command += metadata_args(
            provider_name=self.provider_name,
            content_id=project_id,
        )
        command.append(str(output_path))
        return command

    def _normalize_chain(self) -> str:
        """构造视频参数归一化滤镜链。"""
        parts: list[str] = []
        if self.target_size is not None:
            width, height = self.target_size
            # force_original_aspect_ratio + pad 保证不变形；decrease 避免放大产生模糊
            parts.append(
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
            )
        parts.append(f"fps={TARGET_FPS}")
        parts.append(f"format={TARGET_PIX_FMT}")
        return ",".join(parts)

    async def _prepare_inputs(self, project: VideoProject) -> list[ComposeInput]:
        inputs: list[ComposeInput] = []
        for scene in project.scenes:
            if not scene.video_url:
                continue
            video_path = await self._resolve(scene.video_url, suffix=".mp4")
            audio_path = (
                await self._resolve(scene.audio_url, suffix=".mp3") if scene.audio_url else None
            )
            inputs.append(
                ComposeInput(
                    video_path=str(video_path),
                    duration=scene.duration_seconds,
                    audio_path=str(audio_path) if audio_path is not None else None,
                )
            )
        if not inputs:
            raise ValueError("没有可合成的视频片段")
        return inputs

    async def _resolve(self, url: str, *, suffix: str) -> Path:
        local = self._local_path(url)
        if local is not None:
            return local
        if url.startswith(("http://", "https://")):
            return await self._download(url, suffix=suffix)
        raise ValueError(f"无法解析媒体文件: {url}")

    def _local_path(self, url: str) -> Path | None:
        prefix = f"{self.media_prefix}/"
        if url.startswith(prefix):
            candidate = self.storage_dir / url[len(prefix) :]
            return candidate if candidate.exists() else None
        candidate = Path(url)
        return candidate if candidate.exists() else None

    async def _download(self, url: str, *, suffix: str) -> Path:
        target = self.storage_dir / f"src-{uuid4().hex}{suffix}"
        async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT) as client:
            response = await client.get(url)
            response.raise_for_status()
            target.write_bytes(response.content)
        return target
