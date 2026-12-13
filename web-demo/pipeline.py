"""真生成流水线：把 AIGC_FREE 本地链路移植成单端口服务可用的自包含实现。

链路与本地项目一致：
    LLM 分镜 → 文生图 → TTS 配音（实测时长） → 图生视频 → ffmpeg 合成

关键约束：
- API Key 由调用方随任务传入，只存在于内存，不写日志、不落盘、不进响应。
- 生图/生视频/配音按次计费，重试只在明确的临时错误上进行，避免重复扣费。
- 每一步失败都抛 PipelineError 并带上阶段信息，方便前端定位。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

logger = logging.getLogger("pipeline")

# 允许用环境变量指向兼容端点（本地假厂商做回归测试时用，生产不设置即走官方）
SF_BASE = os.environ.get("SF_BASE", "https://api.siliconflow.cn/v1")
LLM_MODEL = "Qwen/Qwen3-8B"
IMAGE_MODEL = "Kwai-Kolors/Kolors"
TTS_MODEL = "FunAudioLLM/CosyVoice2-0.5B"
TTS_VOICE = "FunAudioLLM/CosyVoice2-0.5B:anna"
VIDEO_MODEL = "MiniMaxAI/MiniMax-H3"
VIDEO_RESOLUTION = "768p"

VIDEO_TIMEOUT = 900.0
VIDEO_POLL_INTERVAL = 6.0
HTTP_TIMEOUT = 120.0

# 画幅 → 生图尺寸（硅基流动 Kolors 只支持：1024x1024 / 960x1280 / 768x1024 / 720x1440 / 720x1280）
# 厂商无横屏尺寸，16:9 先用方图生成，合成阶段裁剪成横屏
IMAGE_SIZE = {
    "16:9": "1024x1024",
    "9:16": "720x1280",
    "1:1": "1024x1024",
}
# 画幅 → 合成目标像素
TARGET_SIZE = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "1:1": (720, 720),
}

STYLE_LABEL = {
    "cinematic": "cinematic", "anime": "anime", "realistic": "photorealistic",
    "pixel": "pixel art", "watercolor": "watercolor painting",
}
TONE_LABEL = {
    "professional": "专业沉稳", "friendly": "活泼亲和", "warm": "温情叙事",
    "hype": "激昂促销", "none": "无旁白",
}

ProgressCB = Callable[[str, str], None]


class PipelineError(Exception):
    def __init__(self, stage: str, message: str) -> None:
        self.stage = stage
        super().__init__(message)


@dataclass
class Scene:
    index: int
    narration: str
    image_prompt: str
    motion_prompt: str
    duration: float = 5.0
    image_path: Path | None = None
    audio_path: Path | None = None
    video_path: Path | None = None


@dataclass
class PipelineConfig:
    topic: str
    purpose: str = "brand"
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: int = 3
    tone: str = "warm"
    bgm: str = "none"
    subtitle: str = "zh"
    api_key: str = ""
    api_key_custom: str = ""
    # 由 Agent 策划产出的分镜（存在则跳过内置分镜阶段）
    scenes_data: list[dict] | None = None
    # 媒体模型可覆盖（默认硅基流动的三个模型）
    image_model: str = IMAGE_MODEL
    video_model: str = VIDEO_MODEL
    tts_model: str = TTS_MODEL
    voice: str = TTS_VOICE


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _err_detail(resp: httpx.Response) -> str:
    """尽可能完整地提取厂商错误，兼容 error.message / msg / detail / message 等结构。"""
    try:
        j = resp.json()
    except Exception:
        return (resp.text or "")[:300]
    if isinstance(j, dict):
        err = j.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("msg") or err.get("code") or "")
            if msg:
                return msg
        for k in ("message", "msg", "detail", "error"):
            v = j.get(k)
            if v and isinstance(v, (str, int)):
                return str(v)[:300]
            if isinstance(v, dict):
                for kk in ("message", "msg", "detail"):
                    if v.get(kk):
                        return str(v[kk])[:300]
        return str(j)[:300]
    return str(j)[:300]


async def _post_json(client: httpx.AsyncClient, path: str, key: str, payload: dict, stage: str) -> dict:
    resp = await client.post(SF_BASE + path, json=payload, headers=_auth(key))
    if resp.status_code == 401 or resp.status_code == 403:
        raise PipelineError(stage, f"密钥无效或无权限（{resp.status_code}）" + (("：" + _err_detail(resp)) if _err_detail(resp) else ""))
    if resp.status_code == 402:
        raise PipelineError(stage, "账户余额不足，请到硅基流动充值后再试")
    if resp.status_code == 429:
        raise PipelineError(stage, "请求过于频繁，请稍后再试")
    if not resp.is_success:
        raise PipelineError(stage, f"请求失败（{resp.status_code}）" + (("：" + _err_detail(resp)) if _err_detail(resp) else ""))
    return resp.json()


# ---------------------------------------------------------------- 阶段 1：分镜脚本
SYS_PROMPT = "你是资深短视频编导，只输出 JSON，不要输出解释文字。"


def _storyboard_prompt(cfg: PipelineConfig) -> str:
    style = STYLE_LABEL.get(cfg.style, cfg.style)
    tone = TONE_LABEL.get(cfg.tone, "")
    return f"""你是一名资深短视频编导。请把下面的主题拆分成 {cfg.scenes} 个连续分镜，用于自动生成短视频。

主题：{cfg.topic}
画面风格：{style}
旁白语气：{tone or '自然平实'}
每个分镜时长：5 秒

要求：
1. 分镜之间要有叙事递进，第一幕交代环境与主体，最后一幕给出收束。
2. narration 是中文旁白，每幕 1~2 句，符合指定的旁白语气，不要出现「第一幕」「分镜」这类词。若指定无旁白，则每幕只写画面描述。
3. image_prompt 用于文生图：描述画面主体、动作、场景、光线色温与氛围，使用英文，不要写镜头运动。
4. motion_prompt 是文生视频的核心提示词，必须同时包含：主体动作、单一运镜、光线氛围、结束状态，写成一整段连贯英文。
5. 所有分镜保持主体与画风一致。
6. 不要输出解释文字。

只输出 JSON，结构如下：
{{"scenes":[{{"narration":"中文旁白","image_prompt":"english scene description","motion_prompt":"english action + one camera move + lighting + ending","duration_seconds":5}}]}}"""


async def gen_storyboard(client: httpx.AsyncClient, cfg: PipelineConfig, cb: ProgressCB) -> list[Scene]:
    cb("SCRIPTING", "正在调用 Qwen3-8B 生成分镜脚本…")
    data = await _post_json(client, "/chat/completions", cfg.api_key, {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": SYS_PROMPT},
            {"role": "user", "content": _storyboard_prompt(cfg)},
        ],
        "temperature": 0.7,
    }, "SCRIPTING")
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
    if not content:
        raise PipelineError("SCRIPTING", "分镜返回内容为空")
    content = content.strip()
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    try:
        parsed = json.loads(content)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", content)
        if not m:
            raise PipelineError("SCRIPTING", "分镜 JSON 解析失败")
        parsed = json.loads(m.group(0))
    scenes_raw = parsed.get("scenes") or []
    if not scenes_raw:
        raise PipelineError("SCRIPTING", "分镜结果为空")
    scenes: list[Scene] = []
    for i, s in enumerate(scenes_raw[: cfg.scenes]):
        scenes.append(Scene(
            index=i + 1,
            narration=str(s.get("narration", ""))[:200],
            image_prompt=str(s.get("image_prompt", ""))[:300],
            motion_prompt=str(s.get("motion_prompt", ""))[:300],
            duration=float(s.get("duration_seconds") or 5),
        ))
    return scenes


# ---------------------------------------------------------------- 阶段 2：文生图
async def gen_images(client: httpx.AsyncClient, cfg: PipelineConfig, scenes: list[Scene], workdir: Path, cb: ProgressCB) -> None:
    style = STYLE_LABEL.get(cfg.style, cfg.style)
    size = IMAGE_SIZE.get(cfg.ratio, "1024x1024")
    total = len(scenes)

    async def one(scene: Scene) -> None:
        prompt = scene.image_prompt if style.lower() in scene.image_prompt.lower() else f"{style} style, {scene.image_prompt}"
        data = await _post_json(client, "/images/generations", cfg.api_key, {
            "model": cfg.image_model,
            "prompt": prompt,
            "image_size": size,
        }, "GENERATING_IMAGES")
        images = data.get("images") or data.get("data") or []
        url = ""
        if images and isinstance(images[0], dict):
            url = images[0].get("url") or images[0].get("b64_json") or ""
        if not url:
            raise PipelineError("GENERATING_IMAGES", f"分镜 {scene.index} 生图响应缺少图片地址")
        dest = workdir / f"img-{scene.index}.png"
        if url.startswith("data:"):
            b64 = url.split(",", 1)[-1]
            dest.write_bytes(base64.b64decode(b64))
        else:
            r = await client.get(url)
            if not r.is_success:
                raise PipelineError("GENERATING_IMAGES", f"分镜 {scene.index} 画面下载失败（{r.status_code}）")
            dest.write_bytes(r.content)
        scene.image_path = dest

    for i, scene in enumerate(scenes):
        cb("GENERATING_IMAGES", f"正在生成第 {i + 1}/{total} 张分镜画面…")
        await one(scene)


# ---------------------------------------------------------------- 阶段 3：TTS 配音
def _to_data_uri(path: Path) -> str:
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


async def gen_audio(client: httpx.AsyncClient, cfg: PipelineConfig, scenes: list[Scene], workdir: Path, cb: ProgressCB) -> None:
    if cfg.tone == "none":
        cb("GENERATING_AUDIO", "已选择无旁白，跳过语音合成")
        return
    total = len(scenes)
    for i, scene in enumerate(scenes):
        if not scene.narration.strip():
            continue
        cb("GENERATING_AUDIO", f"正在合成第 {i + 1}/{total} 段旁白…")
        resp = await client.post(SF_BASE + "/audio/speech", json={
            "model": cfg.tts_model,
            "input": scene.narration,
            "voice": cfg.voice,
            "response_format": "mp3",
        }, headers=_auth(cfg.api_key), timeout=HTTP_TIMEOUT)
        if resp.status_code == 402:
            raise PipelineError("GENERATING_AUDIO", "账户余额不足，无法合成配音")
        if not resp.is_success:
            raise PipelineError("GENERATING_AUDIO", f"配音失败（{resp.status_code}）" + (("：" + _err_detail(resp)) if _err_detail(resp) else ""))
        dest = workdir / f"audio-{scene.index}.mp3"
        dest.write_bytes(resp.content)
        scene.audio_path = dest
        # 实测时长，保证字幕与旁白对齐
        scene.duration = await probe_duration(dest, fallback=scene.duration)


async def probe_duration(path: Path, *, fallback: float, ffmpeg: str = "ffmpeg") -> float:
    """用 ffmpeg -i 解析时长（imageio-ffmpeg 不带 ffprobe）。失败则回退预估值。"""
    try:
        proc = await asyncio.to_thread(
            subprocess.run, [ffmpeg, "-i", str(path)], capture_output=True, text=True, timeout=30
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", proc.stderr)
        if m:
            h, mm, ss = m.groups()
            return max(1.0, int(h) * 3600 + int(mm) * 60 + float(ss))
    except Exception:
        pass
    return fallback


# ---------------------------------------------------------------- 阶段 4：图生视频
async def gen_videos(client: httpx.AsyncClient, cfg: PipelineConfig, scenes: list[Scene], workdir: Path, cb: ProgressCB, ffmpeg: str) -> None:
    total = len(scenes)
    for i, scene in enumerate(scenes):
        if scene.image_path is None:
            raise PipelineError("GENERATING_VIDEOS", f"分镜 {scene.index} 缺少首帧图")
        cb("GENERATING_VIDEOS", f"正在生成第 {i + 1}/{total} 段视频（约 1-3 分钟，请耐心等待）…")
        submit = await _post_json(client, "/video/submit", cfg.api_key, {
            "model": cfg.video_model,
            "prompt": scene.motion_prompt,
            "duration": 5,
            "resolution": VIDEO_RESOLUTION,
            "ratio": cfg.ratio,
            "images": [{"url": _to_data_uri(scene.image_path), "role": "first_frame"}],
        }, "GENERATING_VIDEOS")
        request_id = submit.get("requestId") or submit.get("request_id") or submit.get("id")
        if not request_id:
            raise PipelineError("GENERATING_VIDEOS", "视频提交响应缺少 requestId")

        remote_url = await poll_video(client, cfg.api_key, str(request_id), scene.index, cb, i, total)
        dest = workdir / f"video-{scene.index}.mp4"
        r = await client.get(remote_url, timeout=HTTP_TIMEOUT)
        if not r.is_success:
            raise PipelineError("GENERATING_VIDEOS", f"第 {scene.index} 段视频下载失败（{r.status_code}）")
        dest.write_bytes(r.content)
        scene.video_path = dest
        scene.duration = await probe_duration(dest, fallback=5.0, ffmpeg=ffmpeg)


async def poll_video(client: httpx.AsyncClient, key: str, request_id: str, idx: int, cb: ProgressCB, i: int, total: int) -> str:
    deadline = time.monotonic() + VIDEO_TIMEOUT
    ticks = 0
    while time.monotonic() < deadline:
        try:
            data = await _post_json(client, "/video/status", key, {"requestId": request_id}, "GENERATING_VIDEOS")
        except PipelineError:
            await asyncio.sleep(VIDEO_POLL_INTERVAL)
            continue
        status = str(data.get("status", ""))
        if status == "Succeed":
            results = data.get("results") or {}
            videos = results.get("videos") or []
            if videos and isinstance(videos[0], dict) and videos[0].get("url"):
                return videos[0]["url"]
            raise PipelineError("GENERATING_VIDEOS", "视频任务成功但未返回地址")
        if status == "Failed":
            raise PipelineError("GENERATING_VIDEOS", f"视频任务失败：{data.get('reason') or '未知原因'}")
        ticks += 1
        if ticks % 3 == 0:
            cb("GENERATING_VIDEOS", f"第 {i + 1}/{total} 段视频生成中（任务 {request_id[:8]}…）…")
        await asyncio.sleep(VIDEO_POLL_INTERVAL)
    raise PipelineError("GENERATING_VIDEOS", f"视频任务超时：{request_id[:8]}")


# ---------------------------------------------------------------- 阶段 5：合成
def _esc(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _concat_path(path: Path) -> str:
    """concat 清单按自身所在目录解析相对路径，必须写绝对路径（正斜杠 + 转义单引号）。"""
    text = str(path.resolve()).replace("\\", "/")
    return text.replace("'", "'\\''")


def build_ffmpeg_command(
    scenes: list[Scene], srt: Path, out: Path, ratio: str,
    ffmpeg: str, font: Path, subtitle_on: bool, label_on: bool,
) -> list[str]:
    concat_txt = out.parent / "concat.txt"
    lines = []
    for s in scenes:
        if s.video_path:
            lines.append(f"file '{_concat_path(s.video_path)}'")
            lines.append(f"duration {s.duration:.3f}")
    # 不要在这里重复写最后一段：那是给「静帧序列」用的写法，
    # 对真实视频文件会让末段被完整重播一次，成片多出一段无字幕的重复画面。
    concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt)]
    audio_inputs: list[tuple[int, float]] = []
    pos = 1
    offset = 0.0
    for s in scenes:
        if s.audio_path:
            cmd += ["-i", str(s.audio_path)]
            audio_inputs.append((pos, offset))
            pos += 1
        offset += s.duration

    w, h = TARGET_SIZE.get(ratio, (1280, 720))
    graph: list[str] = []
    vlabel = "0:v"
    # 生图尺寸与目标画幅比例不同（尤其 16:9 用方图生成），用 increase+crop 裁剪铺满，避免黑边
    graph.append(
        f"[{vlabel}]scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},fps=24,format=yuv420p[vnorm]"
    )
    vlabel = "vnorm"

    if label_on:
        text = "AI生成".replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")
        graph.append(
            f"[{vlabel}]drawtext=fontfile='{_esc(font)}':text='{text}':fontsize=36:"
            "fontcolor=white@0.85:box=1:boxcolor=black@0.45:boxborderw=10:"
            f"x=w-tw-24:y=h-th-24:enable='lt(t,3)'[vlabel]"
        )
        vlabel = "vlabel"

    if subtitle_on:
        graph.append(
            f"[{vlabel}]subtitles='{_esc(srt)}':fontsdir='{_esc(font.parent)}'[vout]"
        )
        vlabel = "vout"

    alabel = None
    if audio_inputs:
        labels = []
        for n, (p, start) in enumerate(audio_inputs):
            delay = int(round(start * 1000))
            graph.append(f"[{p}:a]adelay={delay}|{delay}[a{n}]")
            labels.append(f"[a{n}]")
        graph.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0[aout]")
        alabel = "[aout]"

    if graph:
        cmd += ["-filter_complex", ";".join(graph)]
    cmd += ["-map", f"[{vlabel}]"]
    if alabel:
        cmd += ["-map", alabel]
    cmd += [
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "24",
        "-c:a", "aac", "-movflags", "+faststart",
        "-metadata", "comment=AI-generated content",
        "-metadata", "description=AI生成合成内容；服务提供者=AIGC_FREE；AIGC=1",
        str(out),
    ]
    return cmd


async def compose(cfg: PipelineConfig, scenes: list[Scene], workdir: Path, cb: ProgressCB, ffmpeg: str, font: Path) -> Path:
    cb("COMPOSING", "正在对齐字幕并合成成片…")
    # 生成 SRT
    blocks = []
    cursor = 0.0
    for s in scenes:
        end = cursor + s.duration
        blocks.append(f"{s.index}\n{_srt_time(cursor)} --> {_srt_time(end)}\n{s.narration}\n")
        cursor = end
    srt = workdir / "subs.srt"
    srt.write_text("\n".join(blocks), encoding="utf-8")

    out = workdir / "final.mp4"
    # libass 的 fontsdir 会把目录里所有文件都尝试当字体加载；必须给一个只含字体的干净目录，
    # 否则同目录的视频/音频会被误当字体（日志刷 Error opening memory font）。
    fontdir = workdir / "fonts"
    fontdir.mkdir(parents=True, exist_ok=True)
    clean_font = fontdir / font.name
    if not clean_font.exists():
        shutil.copy2(font, clean_font)
    cmd = build_ffmpeg_command(
        scenes, srt, out, cfg.ratio, ffmpeg, clean_font,
        subtitle_on=(cfg.subtitle != "none" and cfg.tone != "none"),
        label_on=True,
    )
    proc = await asyncio.to_thread(
        subprocess.run, cmd, capture_output=True, text=True, timeout=900
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
        raise PipelineError("COMPOSING", "视频合成失败：" + " | ".join(tail))
    return out


def _srt_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def resolve_ffmpeg() -> str:
    """优先用 imageio-ffmpeg 自带的静态二进制（沙箱保证可用），否则回退系统 ffmpeg。"""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def scenes_from_plan(items: list[dict]) -> list[Scene]:
    """把前端/Agent 提交的分镜方案转换成 Scene。"""
    scenes: list[Scene] = []
    for i, item in enumerate(items):
        narration = str(item.get("narration") or "").strip()
        image_prompt = str(item.get("image_prompt") or "").strip()
        motion_prompt = str(item.get("motion_prompt") or "").strip()
        if not image_prompt:
            raise PipelineError("GENERATING_IMAGES", f"分镜 {i + 1} 缺少画面提示词")
        if not motion_prompt:
            motion_prompt = f"slow cinematic camera move, {image_prompt}, ends on a composed frame"
        scenes.append(Scene(
            index=i + 1,
            narration=narration[:300],
            image_prompt=image_prompt[:600],
            motion_prompt=motion_prompt[:600],
            duration=max(1.0, float(item.get("duration_seconds") or 5)),
        ))
    if not scenes:
        raise PipelineError("SCRIPTING", "分镜方案为空")
    return scenes


async def run_pipeline(cfg: PipelineConfig, workdir: Path, cb: ProgressCB, font: Path) -> Path:
    """执行完整链路，返回成片路径。任何阶段失败抛 PipelineError。"""
    ffmpeg = resolve_ffmpeg()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        if cfg.scenes_data:
            scenes = scenes_from_plan(cfg.scenes_data)
            cb("SCRIPTING", f"已接收策划方案：{len(scenes)} 幕，跳过脚本生成")
        else:
            scenes = await gen_storyboard(client, cfg, cb)
        await gen_images(client, cfg, scenes, workdir, cb)
        await gen_audio(client, cfg, scenes, workdir, cb)
        await gen_videos(client, cfg, scenes, workdir, cb, ffmpeg)
    cb("COMPOSING", "正在合成成片…")
    return await compose(cfg, scenes, workdir, cb, ffmpeg, font)
