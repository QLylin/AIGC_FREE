"""媒体探测：用 ffprobe 读取音视频实际时长与规格。

存在的理由：TTS 接口只返回音频字节流，不返回时长。分镜时长是 LLM 估的，
如果旁白实际比预估长，字幕就会提前消失、下一句旁白会压上来爆音。
所以配音完成后必须实测时长，再回写到分镜。
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

PROBE_TIMEOUT = 30.0


class MediaProbeError(RuntimeError):
    """探测失败。"""


def _derive_ffprobe(ffmpeg_binary: str) -> str:
    """从 ffmpeg 路径推导出同目录的 ffprobe。

    用户通常只配 FFMPEG_BINARY；ffprobe 与 ffmpeg 在同一目录，
    推导可以少一个必填配置项。
    """
    path = Path(ffmpeg_binary)
    if path.parent != Path("."):
        candidate = path.with_name(path.name.replace("ffmpeg", "ffprobe"))
        if candidate.exists():
            return str(candidate)
    return "ffprobe"


def derive_ffprobe(ffmpeg_binary: str) -> str:
    """公开版本：供工厂从 FFMPEG_BINARY 推导 ffprobe 路径。"""
    return _derive_ffprobe(ffmpeg_binary)


def probe_duration(path: str | Path, *, ffprobe_binary: str = "ffprobe") -> float:
    """同步读取媒体时长（秒）。失败抛 MediaProbeError。"""
    target = str(path)
    command = [
        ffprobe_binary,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        target,
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise MediaProbeError(f"找不到 ffprobe: {ffprobe_binary}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaProbeError(f"ffprobe 探测超时: {target}") from exc

    if result.returncode != 0:
        detail = (result.stderr or "").strip()[:200]
        raise MediaProbeError(f"ffprobe 探测失败: {detail}")

    try:
        payload = json.loads(result.stdout or "{}")
        duration = float(payload["format"]["duration"])
    except (ValueError, KeyError, TypeError) as exc:
        raise MediaProbeError(f"ffprobe 输出无法解析: {target}") from exc

    if duration <= 0:
        raise MediaProbeError(f"探测到非法时长 {duration}: {target}")
    return duration


async def probe_duration_async(path: str | Path, *, ffprobe_binary: str = "ffprobe") -> float:
    """异步版本：放到线程池执行，避免阻塞事件循环。"""
    return await asyncio.to_thread(probe_duration, path, ffprobe_binary=ffprobe_binary)


def probe_video_spec(path: str | Path, *, ffprobe_binary: str = "ffprobe") -> dict[str, object]:
    """读取视频流规格：宽高、帧率、像素格式。用于拼接前的参数归一化判断。"""
    target = str(path)
    command = [
        ffprobe_binary,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,pix_fmt",
        "-of",
        "json",
        target,
    ]
    try:
        result = subprocess.run(
            command, check=False, capture_output=True, text=True, timeout=PROBE_TIMEOUT
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise MediaProbeError(f"ffprobe 探测失败: {exc}") from exc

    if result.returncode != 0:
        raise MediaProbeError(f"ffprobe 探测失败: {(result.stderr or '').strip()[:200]}")

    try:
        payload = json.loads(result.stdout or "{}")
        stream = payload["streams"][0]
        return {
            "width": int(stream["width"]),
            "height": int(stream["height"]),
            "frame_rate": str(stream.get("r_frame_rate", "")),
            "pix_fmt": str(stream.get("pix_fmt", "")),
        }
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise MediaProbeError(f"ffprobe 输出无法解析: {target}") from exc
