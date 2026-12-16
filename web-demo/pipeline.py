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

import free_media
import media

logger = logging.getLogger("pipeline")

# 允许用环境变量指向兼容端点（本地假厂商做回归测试时用，生产不设置即走官方）
SF_BASE = os.environ.get("SF_BASE", "https://api.siliconflow.cn/v1")
LLM_MODEL = "Qwen/Qwen3-8B"
IMAGE_MODEL = "Kwai-Kolors/Kolors"
TTS_MODEL = "FunAudioLLM/CosyVoice2-0.5B"
TTS_VOICE = "FunAudioLLM/CosyVoice2-0.5B:anna"
VIDEO_MODEL = "MiniMaxAI/MiniMax-H3"
VIDEO_RESOLUTION = "768p"

FREE_MODEL = "本地免费模型"
FREE_LLM_MODEL = "内置模板（免费）"

# 下拉清单：每类给 3~4 个主流模型，用户仍可自由手填任意名称；留空走默认。
# 每类最后一个是「最低档免费模型」——不接入 API 时默认用它，全程本地生成、不花额度。
MODEL_OPTIONS = {
    "llm": [
        "Qwen/Qwen3-8B", "deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-7B-Instruct",
        "gpt-4o-mini", FREE_LLM_MODEL,
    ],
    "image": [
        "Kwai-Kolors/Kolors", "Qwen/Qwen-Image", "black-forest-labs/FLUX.1-schnell",
        "stability-ai/stable-diffusion-3.5-large", "本地免费模型",
    ],
    "video": [
        "MiniMaxAI/MiniMax-H3", "Wan-AI/Wan2.2-I2V-A14B", "KlingAI/Kling-V1.6",
        "MiniMaxAI/MiniMax-H2", "本地免费模型",
    ],
    "tts": [
        "FunAudioLLM/CosyVoice2-0.5B", "FunAudioLLM/CosyVoice-300M", "本地免费模型",
    ],
}


def is_free_model(model: str) -> bool:
    """是否为免费档：显式选择免费模型，或没填模型且没接 API。"""
    return (model or "").strip() == FREE_MODEL


def use_free(key: str, model: str) -> bool:
    """没接 API（无 key）或显式选免费模型时，走本地免费引擎。"""
    return is_free_model(model) or not (key or "").strip()


def engine_of(cfg: "PipelineConfig", kind: str = "image") -> str:
    """这一路实际会走哪个引擎：free（本地免费）/ vendor（真实模型）。"""
    model = {"image": cfg.image_model, "video": cfg.video_model,
             "audio": cfg.tts_model}.get(kind) or cfg.image_model
    return "free" if use_free(cfg.api_key, model) else "vendor"

VIDEO_TIMEOUT = float(os.environ.get("VIDEO_TIMEOUT", "900"))
VIDEO_POLL_INTERVAL = float(os.environ.get("VIDEO_POLL", "5"))
HTTP_TIMEOUT = 180.0

# 并发度：生图/配音可以放开一些，生视频要照顾厂商排队与额度
CONCURRENCY = {
    "image": max(1, int(os.environ.get("CC_IMAGE", "3"))),
    "audio": max(1, int(os.environ.get("CC_AUDIO", "4"))),
    "video": max(1, int(os.environ.get("CC_VIDEO", "2"))),
}

# 画幅 → 生图尺寸。Kolors 只有方图与竖图，横屏只能先方后裁；
# Qwen-Image 等支持原生横屏的模型直接按画幅出图，避免裁切损失构图。
IMAGE_SIZE = {
    "16:9": "1024x1024",
    "9:16": "720x1280",
    "1:1": "1024x1024",
    "4:3": "1024x1024",
    "3:4": "768x1024",
}
IMAGE_SIZE_WIDE = {
    "16:9": "1664x928",
    "9:16": "928x1664",
    "1:1": "1328x1328",
    "4:3": "1472x1104",
    "3:4": "1104x1472",
}
# 支持原生横屏尺寸的模型关键字
WIDE_IMAGE_MODELS = ("qwen-image", "qwen/qwen-image", "flux", "seedream", "sd3.5", "stable-diffusion-3.5")

# 画幅 → 合成目标像素
TARGET_SIZE = dict(media.TARGET)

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
    narration: str = ""
    image_prompt: str = ""
    motion_prompt: str = ""
    duration: float = 5.0
    image_path: Path | None = None
    audio_path: Path | None = None
    video_path: Path | None = None
    # —— 生成参数（对齐即梦/LibTV 的可控项）——
    negative_prompt: str = ""
    seed: int | None = None
    camera: str = ""            # 运镜 key，见 CAMERAS
    motion: int = 0             # 运动幅度 1-10，0 表示厂商默认
    end_image: Path | None = None   # 尾帧
    ref_image: Path | None = None   # 参考图（角色/风格一致）
    voice: str = ""
    speed: float = 1.0
    audio_duration: float = 0.0


# 运镜：既写进提示词，也作为前端可点的选项
CAMERAS = {
    "static": ("固定机位", "static locked camera, no camera movement"),
    "push": ("推近", "slow dolly in, camera pushes toward the subject"),
    "pull": ("拉远", "slow dolly out, camera pulls back revealing the scene"),
    "pan_l": ("左摇", "camera pans left smoothly"),
    "pan_r": ("右摇", "camera pans right smoothly"),
    "tilt_up": ("上摇", "camera tilts up slowly"),
    "tilt_down": ("下摇", "camera tilts down slowly"),
    "orbit": ("环绕", "camera orbits around the subject, 360 degree arc"),
    "follow": ("跟随", "camera follows the moving subject from behind"),
    "handheld": ("手持", "handheld camera with subtle natural shake"),
    "zoom_in": ("急速推进", "fast zoom in on the subject's face"),
    "crane": ("升降", "crane shot rising from low to high"),
}

MOTION_WORDS = {
    1: "extremely subtle motion, almost still",
    4: "gentle natural movement",
    7: "clear dynamic motion",
    10: "strong dramatic motion",
}


def camera_hint(camera: str, motion: int, fallback: str = "") -> str:
    """把结化的运镜/幅度选项翻译成厂商能吃的英文提示词。"""
    if not camera and not motion:
        return fallback
    parts = []
    if camera and camera in CAMERAS:
        parts.append(CAMERAS[camera][1])
    if motion:
        key = min(MOTION_WORDS, key=lambda k: abs(k - motion))
        parts.append(MOTION_WORDS[key])
    base = fallback.strip()
    if base:
        parts.append(base)
    return ", ".join(parts)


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
    resolution: str = VIDEO_RESOLUTION
    # 生成时是否把风格词拼进提示词（关掉则原样透传，追求与模型默认一致的出片）
    style_prefix: bool = True
    # 多角色配音表：{角色名: 音色 id}。旁白每行「角色名：台词」按角色音色分轨合成
    cast: dict[str, str] = field(default_factory=dict)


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
def image_size_for(model: str, ratio: str) -> str:
    low = (model or "").lower()
    table = IMAGE_SIZE_WIDE if any(k in low for k in WIDE_IMAGE_MODELS) else IMAGE_SIZE
    return table.get(ratio, "1024x1024")


async def _fetch_image(client: httpx.AsyncClient, cfg: PipelineConfig, prompt: str,
                       dest: Path, stage: str = "GENERATING_IMAGES",
                       ref: Path | None = None, ref_meta: dict | None = None,
                       **extra) -> Path:
    """生成一张图；ref_meta 回传参考图通道是否真正生效。

    applied=True 表示「走了图生图通道」，不代表主体一定与参考图一致；
    fallback=True 表示模型拒绝 image 参数、已自动回退纯文生图。
    """
    want_ref = bool(ref and Path(ref).is_file())
    if ref_meta is not None:
        ref_meta.update({"requested": want_ref, "applied": False, "fallback": False})
    if use_free(cfg.api_key, cfg.image_model):
        w, h = free_media.pixel_size(cfg.ratio, cfg.resolution)
        seed = str(extra.get("seed") or "")
        await asyncio.to_thread(free_media.make_image, dest, w, h, prompt, seed, ref)
        if ref_meta is not None:
            ref_meta["applied"] = want_ref
        return dest
    payload = {"model": cfg.image_model, "prompt": prompt,
               "image_size": image_size_for(cfg.image_model, cfg.ratio)}
    for k, v in extra.items():
        if v not in (None, "", 0):
            payload[k] = v
    data = None
    if ref and Path(ref).is_file():
        # 参考图（角色/风格一致）：支持图生图的模型直接吃 image=dataURI；
        # 厂商若不支持该参数会回 400/404/422 —— 自动回退纯文生图，避免整幕失败
        try:
            with_ref = dict(payload)
            with_ref["image"] = _to_data_uri(Path(ref), "image/png")
            data = await _post_json(client, "/images/generations", cfg.api_key, with_ref, stage)
            if ref_meta is not None:
                ref_meta["applied"] = True
        except PipelineError as first:
            msg = str(first)
            if any(code in msg for code in ("（400）", "（404）", "（422）")):
                logger.info("参考图参数被模型拒绝，回退纯文生图：%s", msg[:120])
                if ref_meta is not None:
                    ref_meta["fallback"] = True
                data = None
            else:
                raise
    if data is None:
        data = await _post_json(client, "/images/generations", cfg.api_key, payload, stage)
    images = data.get("images") or data.get("data") or []
    url = ""
    if images and isinstance(images[0], dict):
        url = images[0].get("url") or images[0].get("b64_json") or ""
    if not url:
        raise PipelineError(stage, "生图响应缺少图片地址")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("data:"):
        dest.write_bytes(base64.b64decode(url.split(",", 1)[-1]))
    else:
        r = await client.get(url, timeout=HTTP_TIMEOUT)
        if not r.is_success:
            raise PipelineError(stage, f"画面下载失败（{r.status_code}）")
        dest.write_bytes(r.content)
    return dest


def _decorate(cfg: PipelineConfig, scene: Scene) -> str:
    style = STYLE_LABEL.get(cfg.style, cfg.style)
    prompt = (scene.image_prompt or "").strip()
    if cfg.style_prefix and style and style.lower() not in prompt.lower():
        prompt = f"{style} style, {prompt}"
    return prompt[:1800]


async def gen_images(client: httpx.AsyncClient, cfg: PipelineConfig, scenes: list[Scene],
                     workdir: Path, cb: ProgressCB) -> None:
    """并行生图：逐幕生产台里，一串串行下载是最没必要的等待。"""
    total = len(scenes)
    sem = asyncio.Semaphore(CONCURRENCY["image"])
    done = 0

    async def one(scene: Scene) -> None:
        nonlocal done
        async with sem:
            dest = workdir / f"img-{scene.index}.png"
            await _fetch_image(client, cfg, _decorate(cfg, scene), dest,
                               negative_prompt=scene.negative_prompt, seed=scene.seed,
                               ref=scene.ref_image)
            scene.image_path = dest
            done += 1
            cb("GENERATING_IMAGES", f"已出 {done}/{total} 张分镜画面")

    await asyncio.gather(*[one(s) for s in scenes])


async def gen_image_candidates(client: httpx.AsyncClient, cfg: PipelineConfig, scene: Scene,
                               prompts: list[str], workdir: Path,
                               ref: Path | None = None,
                               ref_meta: list[dict] | None = None,
                               k_offset: int = 0) -> list[Path]:
    """抽卡：同一幕一次出多张，落 img-N-cK.png，互不覆盖。

    ref_meta 逐张回传参考图通道状态；k_offset 让两条通道的候选落在不同编号，
    默认 0 保持旧调用方行为不变。
    """
    outs: list[Path] = []

    async def one(k: int, prompt: str) -> None:
        dest = workdir / f"img-{scene.index}-c{k + k_offset}.png"
        seed = (scene.seed + k) if scene.seed else None
        st: dict = {}
        await _fetch_image(client, cfg, prompt[:1800], dest,
                           negative_prompt=scene.negative_prompt, seed=seed,
                           ref=ref, ref_meta=st)
        if ref_meta is not None:
            while len(ref_meta) <= k:
                ref_meta.append({})
            ref_meta[k] = st
        outs.append(dest)

    await asyncio.gather(*[one(k, p) for k, p in enumerate(prompts)])
    return outs


# ---------------------------------------------------------------- 阶段 3：TTS 配音
def _to_data_uri(path: Path, mime: str = "image/png") -> str:
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


_ROLE_LINE_RE = re.compile(r"^\s*[【\[]?\s*([^：:\[\]【】]{1,12}?)\s*[】\]]?\s*[：:]\s*(.+?)\s*$")


def _clean_role_name(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip(" 　:：【】[]")


def split_voice_lines(text: str, cast: dict[str, str] | None,
                       default_voice: str) -> list[tuple[str, str]]:
    """把旁白拆成 [(voice, text)]：行首「角色名：台词」且角色表里配了音色时用角色音色，
    其余行沿用默认音色；相邻且同一音色的行合并成一次合成，单音色旁白与原来完全一致。"""
    lines = [ln.strip() for ln in str(text or "").replace("\r", "\n").split("\n") if ln.strip()]
    if not lines:
        return []
    voices: dict[str, str] = {}
    for k, v in (cast or {}).items():
        name, vid = _clean_role_name(k), str(v or "").strip()
        if name and vid:
            voices[name] = vid
    segs: list[tuple[str, str]] = []
    for ln in lines:
        m = _ROLE_LINE_RE.match(ln)
        name = _clean_role_name(m.group(1)) if m else ""
        if m and name in voices and m.group(2).strip():
            segs.append((voices[name], m.group(2).strip()))
        else:
            segs.append((default_voice, ln))
    merged: list[tuple[str, str]] = []
    for vid, txt in segs:
        if not txt:
            continue
        if merged and merged[-1][0] == vid:
            merged[-1] = (vid, merged[-1][1] + "\n" + txt)
        else:
            merged.append((vid, txt))
    return merged


async def gen_audio(client: httpx.AsyncClient, cfg: PipelineConfig, scenes: list[Scene],
                    workdir: Path, cb: ProgressCB) -> None:
    if cfg.tone == "none":
        cb("GENERATING_AUDIO", "已选择无旁白，跳过语音合成")
        return
    todo = [s for s in scenes if s.narration.strip()]
    total = len(todo)
    if not total:
        return
    sem = asyncio.Semaphore(CONCURRENCY["audio"])
    done = 0
    free = use_free(cfg.api_key, cfg.tts_model)

    async def synth(voice: str, text: str, dest: Path, speed: float) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if free:
            await asyncio.to_thread(free_media.make_voice, dest, text, speed or 1.0)
            return
        payload = {
            "model": cfg.tts_model,
            "input": text,
            "voice": voice or cfg.voice or TTS_VOICE,
            "response_format": "mp3",
        }
        if speed and abs(speed - 1.0) > 0.01:
            payload["speed"] = max(0.5, min(2.0, speed))
        resp = await client.post(SF_BASE + "/audio/speech", json=payload,
                                 headers=_auth(cfg.api_key), timeout=HTTP_TIMEOUT)
        if resp.status_code == 402:
            raise PipelineError("GENERATING_AUDIO", "账户余额不足，无法合成配音")
        if not resp.is_success:
            raise PipelineError("GENERATING_AUDIO", f"配音失败（{resp.status_code}）"
                                + (("：" + _err_detail(resp)) if _err_detail(resp) else ""))
        dest.write_bytes(resp.content)

    async def one(scene: Scene) -> None:
        nonlocal done
        async with sem:
            dest = workdir / f"audio-{scene.index}.mp3"
            fallback_voice = scene.voice or cfg.voice or TTS_VOICE
            segs = split_voice_lines(scene.narration, getattr(cfg, "cast", None), fallback_voice) \
                or [(fallback_voice, scene.narration)]
            multi = len(segs) > 1
            if not multi:
                await synth(segs[0][0], segs[0][1], dest, scene.speed)
            else:
                # 多角色对白：每句按角色音色分别合成，再按顺序拼成这一幕的整轨配音
                parts: list[Path] = []
                for k, (voice, text) in enumerate(segs):
                    part = workdir / "_tts" / f"audio-{scene.index}-p{k}.mp3"
                    await synth(voice, text, part, scene.speed)
                    parts.append(part)
                await asyncio.to_thread(media.join_audio, parts, dest)
                for p in parts:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                try:
                    (workdir / "_tts").rmdir()
                except OSError:
                    pass
            scene.audio_path = dest
            scene.audio_duration = media.duration_of(dest, scene.duration)
            scene.duration = scene.audio_duration
            done += 1
            cb("GENERATING_AUDIO", f"已配音 {done}/{total} 段"
               + ("（免费）" if free else ("（多角色）" if multi else "")))

    await asyncio.gather(*[one(s) for s in todo])


async def probe_duration(path: Path, *, fallback: float, ffmpeg: str = "ffmpeg") -> float:
    return media.duration_of(path, fallback)


# ---------------------------------------------------------------- 阶段 4：图生视频
def video_params(model: str, resolution: str, duration: float) -> tuple[str, int]:
    """把界面参数映射到厂商真实支持的取值。

    MiniMax-H3：清晰度只接受 480p / 768p，单段时长必须是 4~15 秒整数。
    其它模型原样透传（不改用户选择）。
    """
    low = (model or "").lower()
    res = (resolution or "720p").strip().lower()
    dur = int(round(max(1.0, float(duration or 5))))
    if "minimax" in low:
        res = "480p" if res in ("480p", "360p", "540p", "sd") else "768p"
        dur = max(4, min(15, dur))
    return res, dur


def _video_payload(cfg: PipelineConfig, scene: Scene, prompt: str) -> dict:
    res, dur = video_params(cfg.video_model, cfg.resolution, scene.duration)
    images = []
    if scene.image_path and scene.image_path.is_file():
        images.append({"url": _to_data_uri(scene.image_path), "role": "first_frame"})
    if scene.end_image and scene.end_image.is_file():
        images.append({"url": _to_data_uri(scene.end_image), "role": "last_frame"})
    # 参考图接入图生视频：作为 reference_image 角色随请求发送（厂商不支持时 submit_video 自动降级去掉）
    if scene.ref_image and scene.ref_image.is_file():
        images.append({"url": _to_data_uri(scene.ref_image), "role": "reference_image"})
    payload = {
        "model": cfg.video_model,
        "prompt": prompt[:1800],
        "duration": dur,
        "resolution": res,
        "ratio": cfg.ratio,
        "images": images,
    }
    if scene.negative_prompt:
        payload["negative_prompt"] = scene.negative_prompt[:600]
    if scene.seed:
        payload["seed"] = int(scene.seed)
    if not images:
        payload.pop("images")
    return payload


async def render_video_free(cfg: PipelineConfig, scene: Scene, dest: Path,
                            prompt: str = "", cb: ProgressCB | None = None) -> Path:
    """免费档出片：本地合成，参数（时长/画幅/首尾帧）全部照常透传。"""
    if cb:
        cb("GENERATING_VIDEOS", "本地免费引擎出片中…")
    w, h = free_media.pixel_size(cfg.ratio, cfg.resolution)
    first = scene.image_path if (scene.image_path and scene.image_path.is_file()) else None
    last = scene.end_image if (scene.end_image and scene.end_image.is_file()) else None
    tag = (prompt or scene.motion_prompt or "local free")[:48]
    await asyncio.to_thread(free_media.make_video, dest, w, h, scene.duration, tag, first, last)
    scene.video_path = dest
    info = media.probe(dest)
    if info["duration"] > 0:
        scene.duration = info["duration"]
    return dest


async def submit_video(client: httpx.AsyncClient, cfg: PipelineConfig, scene: Scene, prompt: str) -> str:
    payload = _video_payload(cfg, scene, prompt)
    has_ref = any(isinstance(x, dict) and x.get("role") == "reference_image"
                  for x in (payload.get("images") or []))
    try:
        submit = await _post_json(client, "/video/submit", cfg.api_key, payload, "GENERATING_VIDEOS")
    except PipelineError as first:
        msg = str(first)
        if has_ref and any(code in msg for code in ("（400）", "（404）", "（422）")):
            # 厂商不支持 reference_image 角色：自动去掉参考图重试，不影响首尾帧出片
            logger.info("图生视频厂商不接受参考图角色，降级为首尾帧请求：%s", msg[:120])
            payload = dict(payload)
            payload["images"] = [x for x in (payload.get("images") or [])
                                 if not (isinstance(x, dict) and x.get("role") == "reference_image")]
            if not payload["images"]:
                payload.pop("images", None)
            submit = await _post_json(client, "/video/submit", cfg.api_key, payload, "GENERATING_VIDEOS")
        else:
            raise
    rid = submit.get("requestId") or submit.get("request_id") or submit.get("id")
    if not rid:
        raise PipelineError("GENERATING_VIDEOS", "视频提交响应缺少 requestId")
    return str(rid)


async def download_video(client: httpx.AsyncClient, cfg: PipelineConfig, scene: Scene,
                         remote: str, dest: Path) -> Path:
    r = await client.get(remote, timeout=HTTP_TIMEOUT)
    if not r.is_success:
        raise PipelineError("GENERATING_VIDEOS", f"第 {scene.index} 段视频下载失败（{r.status_code}）")
    dest.write_bytes(r.content)
    scene.video_path = dest
    info = media.probe(dest)
    if info["duration"] > 0:
        scene.duration = info["duration"]
    return dest


async def gen_videos(client: httpx.AsyncClient, cfg: PipelineConfig, scenes: list[Scene],
                     workdir: Path, cb: ProgressCB, ffmpeg: str) -> None:
    total = len(scenes)
    sem = asyncio.Semaphore(CONCURRENCY["video"])
    done = 0

    async def one(i: int, scene: Scene) -> None:
        nonlocal done
        if scene.image_path is None or not scene.image_path.is_file():
            raise PipelineError("GENERATING_VIDEOS", f"分镜 {scene.index} 缺少首帧图")
        async with sem:
            prompt = camera_hint(scene.camera, scene.motion, scene.motion_prompt or
                                 "slow cinematic camera move, subtle natural motion, consistent lighting")
            if use_free(cfg.api_key, cfg.video_model):
                await render_video_free(cfg, scene, workdir / f"video-{scene.index}.mp4", prompt, cb)
                done += 1
                cb("GENERATING_VIDEOS", f"已出片 {done}/{total} 段（免费）")
                return
            cb("GENERATING_VIDEOS", f"第 {scene.index} 幕已提交，等待厂商出片…")
            rid = await submit_video(client, cfg, scene, prompt)
            remote = await poll_video(client, cfg.api_key, rid, scene.index, cb, i, total)
            await download_video(client, cfg, scene, remote, workdir / f"video-{scene.index}.mp4")
            done += 1
            cb("GENERATING_VIDEOS", f"已出片 {done}/{total} 段")

    await asyncio.gather(*[one(i, s) for i, s in enumerate(scenes)])


async def poll_video(client: httpx.AsyncClient, key: str, request_id: str, idx: int,
                     cb: ProgressCB, i: int, total: int) -> str:
    deadline = time.monotonic() + VIDEO_TIMEOUT
    ticks = 0
    while time.monotonic() < deadline:
        try:
            data = await _post_json(client, "/video/status", key, {"requestId": request_id},
                                    "GENERATING_VIDEOS")
        except PipelineError:
            await asyncio.sleep(VIDEO_POLL_INTERVAL)
            continue
        status = str(data.get("status", ""))
        if status == "Succeed":
            videos = (data.get("results") or {}).get("videos") or []
            if videos and isinstance(videos[0], dict) and videos[0].get("url"):
                return videos[0]["url"]
            raise PipelineError("GENERATING_VIDEOS", "视频任务成功但未返回地址")
        if status == "Failed":
            raise PipelineError("GENERATING_VIDEOS", f"视频任务失败：{data.get('reason') or '未知原因'}")
        ticks += 1
        if ticks % 3 == 0:
            cb("GENERATING_VIDEOS", f"第 {idx} 幕生成中（任务 {request_id[:8]}…）")
        await asyncio.sleep(VIDEO_POLL_INTERVAL)
    raise PipelineError("GENERATING_VIDEOS", f"视频任务超时：{request_id[:8]}")


# ---------------------------------------------------------------- 阶段 5：合成
async def compose(cfg: PipelineConfig, scenes: list[Scene], workdir: Path,
                  cb: ProgressCB, ffmpeg: str, font: Path, **opts) -> Path:
    """把逐幕镜头合成成片。真正的 ffmpeg 细节在 media.compose。

    返回 Path（final.mp4）；需要编码方式等细节时用 compose_detail。
    """
    detail = await compose_detail(cfg, scenes, workdir, cb, font, **opts)
    return detail["path"]


async def compose_detail(cfg: PipelineConfig, scenes: list[Scene], workdir: Path,
                         cb: ProgressCB, font: Path, **opts) -> dict:
    clips = []
    for s in scenes:
        if not s.video_path or not s.video_path.is_file():
            raise PipelineError("COMPOSING", f"第 {s.index} 幕缺少镜头文件")
        clips.append(media.Clip(
            video=s.video_path,
            audio=s.audio_path if (s.audio_path and s.audio_path.is_file()) else None,
            narration=s.narration, duration=s.duration, index=s.index,
        ))
    # 无旁白时不烧字幕
    subtitle = "none" if cfg.tone == "none" else opts.pop("subtitle", cfg.subtitle)
    o = media.ComposeOptions(
        ratio=cfg.ratio, subtitle=subtitle,
        resolution=opts.pop("resolution", cfg.resolution),
        subtitle_size=float(opts.pop("subtitle_size", 1.0)),
        subtitle_pos=opts.pop("subtitle_pos", "bottom"),
        label=bool(opts.pop("label", True)),
        transition=opts.pop("transition", "cut"),
        fit_audio=bool(opts.pop("fit_audio", True)),
        bgm=opts.pop("bgm", None),
        bgm_volume=float(opts.pop("bgm_volume", 0.22)),
        crf=int(opts.pop("crf", 16)),
        preset=opts.pop("preset", "medium"),
        clean_export=bool(opts.pop("clean_export", False)),
    )
    cb("COMPOSING", "正在拼接镜头、对齐旁白与字幕…")
    try:
        out = await asyncio.to_thread(media.compose, clips, o, Path(workdir), font)
    except media.MediaError as exc:
        raise PipelineError(exc.stage, str(exc)) from exc
    cb("COMPOSING", f"合成完成（{out['duration']:.1f}s，{out['mode']}）")
    return out


def resolve_ffmpeg() -> str:
    """优先用 imageio-ffmpeg 自带的静态二进制（沙箱保证可用），否则回退系统 ffmpeg。"""
    return media.FFMPEG


def scenes_from_plan(items: list[dict]) -> list[Scene]:
    """把前端/Agent 提交的分镜方案转换成 Scene（逐幕参数一并带上）。"""
    scenes: list[Scene] = []
    for i, item in enumerate(items):
        image_prompt = str(item.get("image_prompt") or "").strip()
        if not image_prompt:
            raise PipelineError("GENERATING_IMAGES", f"分镜 {i + 1} 缺少画面提示词")
        motion_prompt = str(item.get("motion_prompt") or "").strip()
        if not motion_prompt:
            motion_prompt = f"slow cinematic camera move, {image_prompt}, ends on a composed frame"
        scenes.append(Scene(
            index=i + 1,
            narration=str(item.get("narration") or "").strip()[:300],
            image_prompt=image_prompt[:1200],
            motion_prompt=motion_prompt[:1200],
            duration=max(1.0, float(item.get("duration_seconds") or 5)),
            negative_prompt=str(item.get("negative_prompt") or "")[:400],
            seed=int(item["seed"]) if str(item.get("seed") or "").strip().isdigit() else None,
            camera=str(item.get("camera") or ""),
            motion=int(item.get("motion") or 0),
            voice=str(item.get("voice") or ""),
            speed=float(item.get("speed") or 1.0),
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
