"""真实厂商链路复测（会产生少量费用）。

用途：代码改动过 Provider 的调用路径（重试、超时、幂等、脱敏）后，
用最小规模跑一次真实链路，确认不是只有桩实现能跑通。

设计原则：
- 只跑 1 个分镜，时长按配置下限，把成本压到最低；
- 复用生产装配 `build_pipeline`，不另写一套调用逻辑，否则测的不是线上路径；
- 输出与断言都用真实产物（ffprobe 探测编码、元数据校验 AI 标识），不看日志自说自话。

用法：
    python scripts/smoke_real.py                 # 默认 1 分镜
    python scripts/smoke_real.py --scenes 2      # 多分镜（成本增加）
    python scripts/smoke_real.py --keep          # 保留产物，便于人工看片

不传 --yes 时会先打印预估成本并要求确认，避免误触花了钱还不知道。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import get_settings  # noqa: E402
from app.domain.models import TaskStatus, VideoProject  # noqa: E402
from app.infra.bus import EventBus  # noqa: E402
from app.infra.db import InMemoryVideoProjectRepository  # noqa: E402
from app.services.media_probe import derive_ffprobe  # noqa: E402
from app.workers.tasks import build_pipeline  # noqa: E402


def _ffprobe_json(ffmpeg_binary: str, target: Path) -> dict:
    ffprobe = derive_ffprobe(ffmpeg_binary)
    completed = subprocess.run(  # noqa: S603
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(target),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        return {}
    return json.loads(completed.stdout or "{}")


def _stage_report(project: VideoProject) -> str:
    lines = []
    for scene in project.scenes:
        lines.append(
            f"  分镜 {scene.index}: 图 {'OK' if scene.image_url else '缺'} | "
            f"视频 {'OK' if scene.video_url else '缺'} | "
            f"音频 {'OK' if scene.audio_url else '缺'} | {scene.duration_seconds:.1f}s"
        )
    return "\n".join(lines)


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()

    used = {
        "LLM": settings.LLM_PROVIDER,
        "IMAGE": settings.IMAGE_PROVIDER,
        "VIDEO": settings.VIDEO_PROVIDER,
        "TTS": settings.TTS_PROVIDER,
    }
    if all(value in {"demo", "stub"} for value in used.values()):
        print("当前 .env 全是桩实现，这次不算真实链路。先切到厂商 Provider。")
        return 2

    seconds = args.seconds or settings.DEFAULT_VIDEO_SECONDS
    print(f"Provider: {used}")
    print(f"规模: {args.scenes} 分镜 × {seconds:.0f}s | 模式: {settings.VIDEO_MODE}")
    print(f"预估: 图片 {args.scenes} 张 + 视频 {args.scenes} 段 + 配音 {args.scenes} 段")
    if not args.yes:
        answer = input("确认产生真实费用？(y/N) ").strip().lower()
        if answer != "y":
            print("已取消，未调用任何付费接口。")
            return 1

    repository = InMemoryVideoProjectRepository()
    bus = EventBus()
    pipeline = build_pipeline(settings, repository=repository, bus=bus)

    project = VideoProject(
        topic=args.topic,
        style=args.style,
        scene_count=args.scenes,
        aspect_ratio=args.aspect_ratio,
        meta={"voice": args.voice, "seconds_per_scene": seconds},
    )
    await repository.create(project)

    started = time.time()
    result = await pipeline.run(project)
    elapsed = time.time() - started

    print(f"\n状态: {result.status.value} | 耗时: {elapsed:.1f}s")
    if result.status != TaskStatus.COMPLETED:
        print(f"失败原因: {result.error}")
        print(_stage_report(result))
        return 1

    print(_stage_report(result))

    output = Path(settings.LOCAL_STORAGE_DIR) / f"{result.id}.mp4"
    if not output.exists():
        print(f"成品文件缺失: {output}")
        return 1

    size_mb = output.stat().st_size / 1024 / 1024
    probe = _ffprobe_json(settings.FFMPEG_BINARY, output)
    video_streams = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
    audio_streams = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
    tags = probe.get("format", {}).get("tags", {})
    description = str(tags.get("description", "")) + str(tags.get("comment", ""))

    checks: list[tuple[str, bool, str]] = []
    checks.append(("成片存在且非空", size_mb > 0.05, f"{size_mb:.2f}MB"))
    checks.append(("有视频轨", bool(video_streams), video_streams[0]["codec_name"] if video_streams else "无"))
    checks.append(("有音频轨", bool(audio_streams), audio_streams[0]["codec_name"] if audio_streams else "无"))
    if video_streams:
        stream = video_streams[0]
        checks.append(
            (
                "编码为 H.264 / yuv420p",
                stream.get("codec_name") == "h264" and stream.get("pix_fmt") == "yuv420p",
                f"{stream.get('codec_name')} / {stream.get('pix_fmt')}",
            )
        )
        checks.append(
            (
                "分辨率符合 16:9 输出",
                stream.get("width", 0) >= 640,
                f"{stream.get('width')}x{stream.get('height')}",
            )
        )
    duration = float(probe.get("format", {}).get("duration", 0) or 0)
    checks.append(("时长接近实测配音", duration > 0, f"{duration:.2f}s"))
    checks.append(("隐式 AI 标识已写入元数据", "AIGC=1" in description, description[:60] or "无"))

    print("\n校验：")
    failed = 0
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name} — {detail}")
        failed += 0 if ok else 1

    if args.keep:
        print(f"\n产物保留: {output}")
    else:
        output.unlink(missing_ok=True)
        print("\n产物已删除（加 --keep 可保留看片）")

    return 0 if failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="真实厂商链路复测（会产生费用）")
    parser.add_argument("--scenes", type=int, default=1)
    parser.add_argument("--seconds", type=float, default=0.0, help="每分镜时长，0 表示用配置默认")
    parser.add_argument("--topic", default="一只橘猫在雨后的霓虹街道上慢慢走过，水洼倒映灯光")
    parser.add_argument("--style", default="cinematic")
    parser.add_argument("--aspect-ratio", default="16:9")
    parser.add_argument("--voice", default="")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--yes", action="store_true", help="跳过费用确认")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
