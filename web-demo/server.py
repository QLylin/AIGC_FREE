"""单端口 AIGC 创作服务。

- 托管前端工作台（三栏：角色 / 对话 / 参数）
- POST /api/plan           多角色 Agent 生成创作方案（导演→编剧→分镜→抽卡→音频）
- GET  /api/plan/{id}      轮询方案生成进度（逐角色流式返回）
- POST /api/agent          单独重跑某个角色
- POST /api/generate       按方案生成视频
- GET  /api/task/{id}      轮询生成进度
- GET  /api/media/{id}     成片播放/下载
- GET  /api/gallery        作品库
- GET  /api/config         前端可用的模型预设、角色、音色

密钥全部随请求传入，只在单次调用中使用；不落盘、不写日志、不进响应。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import unicodedata
import uuid
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agents
import pipeline
from llm import PRESETS, LLMConfig, LLMError
from pipeline import PipelineConfig, PipelineError, run_pipeline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("server")

ROOT = Path(__file__).parent
STATIC = ROOT
WORK_ROOT = Path(os.environ.get("WORK_DIR", str(ROOT / "work")))
WORK_ROOT.mkdir(parents=True, exist_ok=True)
FONT = ROOT / "assets" / "simhei.ttf"  # 字幕与 AI 标识烧录用的中文字体

STAGES = ["SCRIPTING", "GENERATING_IMAGES", "GENERATING_AUDIO", "GENERATING_VIDEOS", "COMPOSING"]
RETENTION_SECONDS = 3 * 60 * 60

API_KEY_PREFIXES = ("pk", "sk")
_KEY_TRANSLATION = str.maketrans({"－": "-", "—": "-", "–": "-", "−": "-"})


def normalize_api_key(key: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(key or ""))
    return "".join(normalized.translate(_KEY_TRANSLATION).split())


def is_valid_api_key(key: str) -> bool:
    return key.lower().startswith(API_KEY_PREFIXES)


app = FastAPI(title="智绘工坊", docs_url=None, redoc_url=None)

TASKS: dict[str, dict] = {}
PLANS: dict[str, dict] = {}
SESSIONS: dict[str, dict] = {}
JOBS: dict[str, dict] = {}
LOCK = asyncio.Lock()


def _noop(stage: str, message: str) -> None:
    """pipeline 的回调是必需的，但单镜接口自己记录状态。"""


# ------------------------------------------------------------------ 请求模型
class LLMIn(BaseModel):
    preset: str = "siliconflow"
    base_url: str = ""
    model: str = ""
    api_key: str = ""


class PlanRequest(BaseModel):
    topic: str = Field(..., min_length=1, max_length=300)
    brief: str = ""
    purpose: str = "brand"
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: int = Field(3, ge=1, le=6)
    tone: str = "warm"
    subtitle: str = "zh"
    voice: str = ""
    llm: LLMIn | None = None
    roles: list[str] | None = None
    api_key: str = ""


class AgentRequest(BaseModel):
    role: str
    topic: str = ""
    brief: str = ""
    purpose: str = "brand"
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: int = Field(3, ge=1, le=6)
    tone: str = "warm"
    plan: dict | None = None
    llm: LLMIn | None = None
    api_key: str = ""


class SceneIn(BaseModel):
    index: int = 0
    narration: str = ""
    image_prompt: str = ""
    motion_prompt: str = ""
    duration_seconds: float = 5.0


class GenerateRequest(BaseModel):
    topic: str = ""
    brief: str = ""
    purpose: str = "brand"
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: int = Field(3, ge=1, le=6)
    tone: str = "warm"
    bgm: str = "none"
    subtitle: str = "zh"
    voice: str = ""
    scenes_data: list[SceneIn] | None = None
    image_model: str = ""
    video_model: str = ""
    tts_model: str = ""
    api_key: str = ""
    llm: LLMIn | None = None
    roles: list[str] | None = None


class SessionIn(BaseModel):
    topic: str = ""
    style: str = "cinematic"
    ratio: str = "16:9"


class ShotIn(BaseModel):
    session_id: str
    index: int = Field(1, ge=1, le=16)
    api_key: str = ""
    prompt: str = ""
    prompts: list[str] | None = None   # 抽卡：一次给多个提示词，各出一张候选
    text: str = ""
    voice: str = ""
    ratio: str = "16:9"
    style: str = "cinematic"
    model: str = ""
    duration: float = 5.0


class PickIn(BaseModel):
    session_id: str
    index: int = Field(1, ge=1, le=16)
    k: int = 0


class ComposeIn(BaseModel):
    session_id: str
    ratio: str = "16:9"
    subtitle: str = "zh"
    tone: str = "warm"
    scenes: list[SceneIn]
    api_key: str = ""


# ------------------------------------------------------------------ 通用工具
def resolve_llm(req_llm: LLMIn | None, media_key: str) -> LLMConfig | None:
    """解析策划模型配置。未填完整则返回 None（走内置模板）。"""
    if req_llm is None:
        return None
    preset = PRESETS.get(req_llm.preset or "custom", {})
    base = (req_llm.base_url or preset.get("base_url") or "").strip()
    model = (req_llm.model or preset.get("model") or "").strip()
    key = normalize_api_key(req_llm.api_key)
    if not key and (req_llm.preset in ("", "siliconflow", "custom")):
        key = media_key  # 选硅基流动时默认复用媒体密钥
    if not (base and model and key):
        return None
    try:
        return LLMConfig(base_url=base, model=model, api_key=key)
    except LLMError:
        return None


def _public(task: dict) -> dict:
    return {
        "status": task["status"],
        "stage": task["stage"],
        "stage_index": task["stage_index"],
        "message": task["message"],
        "progress": task["progress"],
        "error_stage": task.get("error_stage"),
        "error": task.get("error"),
        "done": task["status"] in ("completed", "failed", "cancelled"),
    }


def _ctx(req) -> dict:
    return {
        "topic": (req.topic or "").strip(),
        "brief": (req.brief or "").strip(),
        "purpose": req.purpose,
        "style": req.style,
        "ratio": req.ratio,
        "scenes": req.scenes,
        "tone": req.tone,
        "subtitle": req.subtitle,
        "voice": req.voice,
    }


# ------------------------------------------------------------------ 方案（多角色 Agent）
async def _run_plan(plan_id: str, req: PlanRequest, cfg: LLMConfig | None) -> None:
    state = PLANS[plan_id]
    ctx = _ctx(req)
    roles = [r["key"] for r in agents.ROLES] if not req.roles else [r for r in req.roles if r in {x["key"] for x in agents.ROLES}]

    def cb(role: str, message: str, entry: dict | None = None) -> None:
        state["message"] = message
        state["active_role"] = role
        if entry:
            state["steps"].append(entry)

    try:
        if cfg is None:
            plan = agents.fallback_plan(ctx)
            state["steps"] = plan["trace"]
            state["message"] = "未配置策划模型，已使用内置模板生成方案"
        else:
            plan = await agents.build_plan(ctx, cfg, roles, cb)
        state["plan"] = plan
        state["status"] = "completed"
        state["message"] = "方案已就绪"
    except (LLMError, agents.AgentError) as exc:
        state["status"] = "failed"
        state["error"] = str(exc)
        state["message"] = "策划失败"
        logger.warning("方案 %s 失败：%s", plan_id, exc)
    except Exception as exc:  # noqa: BLE001
        state["status"] = "failed"
        state["error"] = "策划过程出现未知错误"
        state["message"] = "策划失败"
        logger.exception("方案 %s 未预期异常", plan_id)


@app.post("/api/plan")
async def create_plan(req: PlanRequest):
    if not req.topic.strip():
        raise HTTPException(400, "请先填写创意主题")
    media_key = normalize_api_key(req.api_key)
    cfg = resolve_llm(req.llm, media_key)
    plan_id = uuid.uuid4().hex[:12]
    async with LOCK:
        PLANS[plan_id] = {
            "status": "running", "message": "正在召集创作团队…", "active_role": "director",
            "steps": [], "plan": None, "error": None, "created_at": int(time.time()),
            "fallback": cfg is None,
        }
        if len(PLANS) > 60:
            for k in sorted(PLANS, key=lambda x: PLANS[x]["created_at"])[:-60]:
                PLANS.pop(k, None)
    asyncio.create_task(_run_plan(plan_id, req, cfg))
    return {"plan_id": plan_id, "fallback": cfg is None}


@app.get("/api/plan/{plan_id}")
async def get_plan(plan_id: str):
    state = PLANS.get(plan_id)
    if not state:
        raise HTTPException(404, "方案不存在或已过期")
    return {
        "status": state["status"],
        "message": state["message"],
        "active_role": state.get("active_role"),
        "steps": state["steps"],
        "plan": state["plan"],
        "error": state["error"],
        "fallback": state.get("fallback", False),
    }


@app.post("/api/agent")
async def run_agent(req: AgentRequest):
    """单独重跑一个角色（前端「重跑此环节」）。"""
    if req.role not in {r["key"] for r in agents.ROLES}:
        raise HTTPException(400, "未知角色")
    cfg = resolve_llm(req.llm, normalize_api_key(req.api_key))
    if cfg is None:
        raise HTTPException(400, "请先在右侧配置策划模型（Base URL / 模型 / 密钥）")

    plan = dict(req.plan or {})
    plan.setdefault("scenes", [])
    plan.setdefault("director", {})
    plan.setdefault("screenwriter", {})
    try:
        async with httpx.AsyncClient(timeout=150.0) as client:
            out = await agents.run_role(req.role, _ctx(req), plan, cfg, client)
        entry = agents.merge_role(plan, req.role, out)
    except (LLMError, agents.AgentError) as exc:
        raise HTTPException(400, str(exc))
    return {"entry": entry, "plan": plan}


# ------------------------------------------------------------------ 生成
async def _run_task(task_id: str, cfg: PipelineConfig) -> None:
    workdir = WORK_ROOT / task_id
    workdir.mkdir(parents=True, exist_ok=True)
    task = TASKS[task_id]

    def cb(stage: str, message: str) -> None:
        if stage in STAGES:
            task["stage_index"] = STAGES.index(stage)
        task["stage"] = stage
        task["message"] = message
        base = task["stage_index"] / len(STAGES) * 100
        task["progress"] = min(99, base + 5)

    try:
        final = await run_pipeline(cfg, workdir, cb, FONT)
        task["file"] = final.name
        task["status"] = "completed"
        task["stage"] = "COMPLETED"
        task["stage_index"] = len(STAGES)
        task["message"] = "成片已就绪"
        task["progress"] = 100
        logger.info("任务 %s 完成", task_id)
    except PipelineError as exc:
        task["status"] = "failed"
        task["error_stage"] = exc.stage
        task["error"] = str(exc)
        task["message"] = "生成失败"
        logger.warning("任务 %s 失败于 %s: %s", task_id, exc.stage, exc)
    except asyncio.CancelledError:
        task["status"] = "cancelled"
        task["message"] = "已取消"
        raise
    except Exception:
        task["status"] = "failed"
        task["error"] = "生成过程出现未知错误"
        task["message"] = "生成失败"
        logger.exception("任务 %s 未预期异常", task_id)


@app.post("/api/generate")
async def generate(req: GenerateRequest):
    key = normalize_api_key(req.api_key)
    if not key:
        raise HTTPException(400, "请填写硅基流动 API Key（pk 或 sk 开头），生图/配音/生视频需要它")
    if not is_valid_api_key(key):
        raise HTTPException(400, "API Key 格式不正确，应以 pk 或 sk 开头")

    scenes_data = None
    if req.scenes_data:
        scenes_data = [s.model_dump() for s in req.scenes_data]
        if not any((s.get("image_prompt") or "").strip() for s in scenes_data):
            raise HTTPException(400, "分镜缺少画面提示词，请先生成或编辑方案")
    elif not req.topic.strip():
        raise HTTPException(400, "请先填写创意主题，或提交一份分镜方案")

    task_id = uuid.uuid4().hex[:12]
    cfg = PipelineConfig(
        topic=req.topic.strip() or "创意短片",
        purpose=req.purpose, style=req.style, ratio=req.ratio,
        scenes=req.scenes, tone=req.tone, bgm=req.bgm, subtitle=req.subtitle,
        api_key=key,
        scenes_data=scenes_data,
        image_model=req.image_model or pipeline.IMAGE_MODEL,
        video_model=req.video_model or pipeline.VIDEO_MODEL,
        tts_model=req.tts_model or pipeline.TTS_MODEL,
        voice=req.voice or pipeline.TTS_VOICE,
    )
    task = {
        "status": "running", "stage": "PENDING", "stage_index": 0,
        "message": "任务已提交，排队中…", "progress": 0, "file": None,
        "error_stage": None, "error": None, "created_at": int(time.time()),
    }
    async with LOCK:
        TASKS[task_id] = task
    asyncio.create_task(_run_task(task_id, cfg))
    return {"task_id": task_id, "status": "running"}


@app.get("/api/task/{task_id}")
async def task_status(task_id: str):
    task = TASKS.get(task_id)
    if not task:
        raise HTTPException(404, "任务不存在或已过期")
    d = WORK_ROOT / task_id
    return {**_public(task),
            "shots": _scan_assets(d) if d.is_dir() else {},
            "elapsed": int(time.time() - task.get("created_at", time.time()))}


def _find_media(task_id: str) -> Path | None:
    if not task_id or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        return None
    d = WORK_ROOT / task_id
    if not d.is_dir():
        return None
    # 只认合成后的成片：生产台目录里还有逐镜的 video-N.mp4，不能被当成作品
    final = d / "final.mp4"
    return final if final.is_file() else None


@app.get("/api/media/{task_id}")
async def media(task_id: str):
    path = _find_media(task_id)
    if not path:
        raise HTTPException(404, "成片不存在或尚未就绪")
    headers = {
        "Cache-Control": f"public, max-age={RETENTION_SECONDS}",
        "Accept-Ranges": "bytes",
    }
    return FileResponse(path, media_type="video/mp4", filename=f"aigc-{task_id}.mp4", headers=headers)


@app.get("/api/gallery")
async def gallery():
    items = []
    try:
        for d in WORK_ROOT.iterdir():
            if not d.is_dir() or not re.fullmatch(r"[A-Za-z0-9_-]+", d.name):
                continue
            media_path = _find_media(d.name)
            if not media_path:
                continue
            task = TASKS.get(d.name, {})
            stat = media_path.stat()
            created = task.get("created_at") or stat.st_mtime
            expires = created + RETENTION_SECONDS
            remaining = max(0, int(expires - time.time()))
            items.append({
                "task_id": d.name, "created_at": created, "expires_at": expires,
                "remaining_seconds": remaining, "expired": remaining <= 0,
                "size": stat.st_size, "url": "/api/media/" + d.name,
            })
    except Exception:
        pass
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return {"items": items[:50], "retention_seconds": RETENTION_SECONDS, "server_time": time.time()}


@app.get("/api/config")
async def config():
    return {
        "presets": [
            {"key": k, **v} for k, v in PRESETS.items()
        ],
        "roles": agents.ROLES,
        "voices": agents.VOICES,
        "default_models": {
            "image": pipeline.IMAGE_MODEL,
            "video": pipeline.VIDEO_MODEL,
            "tts": pipeline.TTS_MODEL,
        },
        "limits": {"scenes_max": 6, "topic_max": 300},
        "retention_seconds": RETENTION_SECONDS,
    }


@app.get("/health")
async def health():
    return {"ok": True}


# ------------------------------------------------------------------ 生产台：会话与逐镜生成
# 设计目的：把「一键黑盒」拆成可以看、可以改、可以单独重来的生产台。
# 每一幕的画面 / 配音 / 镜头都是独立接口，成功后落盘，前端随时能拿地址预览。
def _session_dir(sid: str) -> Path | None:
    if not sid or not re.fullmatch(r"[A-Za-z0-9_-]{4,40}", sid):
        return None
    d = WORK_ROOT / sid
    return d if d.is_dir() else None


def _meta_path(d: Path) -> Path:
    return d / "meta.json"


def _load_meta(d: Path) -> dict:
    p = _meta_path(d)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_meta(d: Path, meta: dict) -> None:
    try:
        _meta_path(d).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except Exception:
        logger.warning("写入 %s 的 meta 失败", d.name)


def _scan_assets(d: Path) -> dict:
    """扫描会话目录，返回每一幕已有的画面 / 候选 / 配音 / 镜头 / 成片。

    不依赖内存表：进程重启、换浏览器回来都能看到已有素材。
    """
    sid = d.name
    meta = _load_meta(d)
    out: dict = {"images": {}, "candidates": {}, "audios": {}, "videos": {}, "final": None,
                 "picked": meta.get("picked", {})}

    def item(p: Path, extra: dict | None = None) -> dict:
        base = {"name": p.name, "url": f"/api/asset/{sid}/{p.name}",
                "size": p.stat().st_size, "t": int(p.stat().st_mtime)}
        if extra:
            base.update(extra)
        return base

    for p in d.glob("img-*.png"):
        m = re.fullmatch(r"img-(\d+)(?:-c(\d+))?\.png", p.name)
        if not m:
            continue
        idx = int(m.group(1))
        if m.group(2) is None:
            out["images"][str(idx)] = item(p)
        else:
            out["candidates"].setdefault(str(idx), []).append(item(p, {"k": int(m.group(2))}))
    for k in out["candidates"]:
        out["candidates"][k].sort(key=lambda x: x["k"])

    for p in d.glob("audio-*.mp3"):
        m = re.fullmatch(r"audio-(\d+)\.mp3", p.name)
        if m:
            out["audios"][m.group(1)] = item(p, {"duration": meta.get("audio", {}).get(m.group(1))})
    for p in d.glob("video-*.mp4"):
        m = re.fullmatch(r"video-(\d+)\.mp4", p.name)
        if m:
            out["videos"][m.group(1)] = item(p, {"duration": meta.get("video", {}).get(m.group(1))})

    final = d / "final.mp4"
    if final.is_file():
        out["final"] = item(final)
    return out


@app.post("/api/session")
async def create_session(req: SessionIn):
    sid = uuid.uuid4().hex[:12]
    d = WORK_ROOT / sid
    d.mkdir(parents=True, exist_ok=True)
    SESSIONS[sid] = {"created_at": int(time.time()), "topic": req.topic[:120], "ratio": req.ratio}
    return {"session_id": sid}


@app.get("/api/session/{sid}")
async def get_session(sid: str):
    d = _session_dir(sid)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    jobs = [{"job_id": k, **v} for k, v in JOBS.items() if v.get("session_id") == sid]
    return {"session_id": sid, **_scan_assets(d), "jobs": jobs}


def _need_key(raw: str) -> str:
    key = normalize_api_key(raw)
    if not key:
        raise HTTPException(400, "请先在「参数」里填入媒体密钥（pk 或 sk 开头）")
    if not is_valid_api_key(key):
        raise HTTPException(400, "媒体密钥格式不正确，应以 pk 或 sk 开头")
    return key


@app.post("/api/shot/image")
async def shot_image(req: ShotIn):
    """生成一幕的画面。prompts 多于 1 条时视为抽卡，每条约一张候选。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    prompts = [p.strip() for p in (req.prompts or [req.prompt]) if p and p.strip()][:4]
    if not prompts:
        raise HTTPException(400, "缺少画面提示词")

    cfg = PipelineConfig(topic="", style=req.style, ratio=req.ratio, api_key=key,
                         image_model=req.model or pipeline.IMAGE_MODEL)
    try:
        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
            for k, prompt in enumerate(prompts):
                scene = pipeline.Scene(index=req.index, narration="", image_prompt=prompt[:600], motion_prompt="")
                await pipeline.gen_images(client, cfg, [scene], d, _noop)
                produced = d / f"img-{req.index}.png"
                if not produced.is_file():
                    raise HTTPException(502, "生图接口返回成功，但没有拿到图片文件")
                produced.replace(d / f"img-{req.index}-c{k}.png")
            shutil.copy2(d / f"img-{req.index}-c0.png", d / f"img-{req.index}.png")
            meta = _load_meta(d)
            meta.setdefault("picked", {})[str(req.index)] = 0
            _save_meta(d, meta)
    except PipelineError as exc:
        raise HTTPException(400, str(exc))

    info = _scan_assets(d)
    return {"ok": True, "index": req.index,
            "image": info["images"].get(str(req.index)),
            "candidates": info["candidates"].get(str(req.index), [])}


@app.post("/api/shot/audio")
async def shot_audio(req: ShotIn):
    """合成一幕的旁白，并回传实测时长（字幕要按它对齐）。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(400, "这一幕还没有旁白文案")

    cfg = PipelineConfig(topic="", tone="warm", api_key=key,
                         tts_model=req.model or pipeline.TTS_MODEL,
                         voice=req.voice or pipeline.TTS_VOICE)
    scene = pipeline.Scene(index=req.index, narration=text[:300], image_prompt="x", motion_prompt="x")
    try:
        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
            await pipeline.gen_audio(client, cfg, [scene], d, _noop)
    except PipelineError as exc:
        raise HTTPException(400, str(exc))
    if not (d / f"audio-{req.index}.mp3").is_file():
        raise HTTPException(502, "配音接口返回成功，但没有拿到音频文件")

    meta = _load_meta(d)
    meta.setdefault("audio", {})[str(req.index)] = round(scene.duration, 3)
    _save_meta(d, meta)
    info = _scan_assets(d)
    return {"ok": True, "index": req.index, "duration": round(scene.duration, 3),
            "audio": info["audios"].get(str(req.index))}


@app.post("/api/shot/video")
async def shot_video(req: ShotIn):
    """以本幕画面为首帧生成镜头。1~3 分钟，走异步任务 + 轮询。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    img = d / f"img-{req.index}.png"
    if not img.is_file():
        raise HTTPException(409, "请先生成这一幕的画面，再用它当首帧")

    motion = (req.prompt or "").strip()[:600] or "slow cinematic push in, subtle natural motion, consistent lighting"
    cfg = PipelineConfig(topic="", ratio=req.ratio, style=req.style, api_key=key,
                         video_model=req.model or pipeline.VIDEO_MODEL)
    scene = pipeline.Scene(index=req.index, narration="", image_prompt="", motion_prompt=motion, image_path=img)
    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {"status": "running", "message": "已提交，等待厂商排队…", "index": req.index,
                    "session_id": req.session_id, "created_at": int(time.time()),
                    "url": None, "error": None, "duration": None}
    asyncio.create_task(_run_video_job(job_id, d, cfg, scene))
    return {"job_id": job_id, "status": "running", "index": req.index}


async def _run_video_job(job_id: str, d: Path, cfg: PipelineConfig, scene: "pipeline.Scene") -> None:
    job = JOBS[job_id]
    ff = pipeline.resolve_ffmpeg()

    def cb(stage: str, message: str) -> None:
        job["message"] = message

    try:
        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
            await pipeline.gen_videos(client, cfg, [scene], d, cb, ff)
        meta = _load_meta(d)
        meta.setdefault("video", {})[str(scene.index)] = round(scene.duration, 3)
        _save_meta(d, meta)
        job.update(status="completed", message="镜头已生成",
                   url=f"/api/asset/{d.name}/video-{scene.index}.mp4",
                   duration=round(scene.duration, 3))
        logger.info("镜头任务 %s 完成（第 %s 幕）", job_id, scene.index)
    except PipelineError as exc:
        job.update(status="failed", error=str(exc), message="镜头生成失败")
        logger.warning("镜头任务 %s 失败：%s", job_id, exc)
    except asyncio.CancelledError:
        job.update(status="cancelled", message="已取消")
        raise
    except Exception:
        job.update(status="failed", error="镜头生成出现未知错误", message="镜头生成失败")
        logger.exception("镜头任务 %s 未预期异常", job_id)


@app.get("/api/job/{job_id}")
async def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在或已过期")
    return {"job_id": job_id, **job}


@app.post("/api/shot/pick")
async def shot_pick(req: PickIn):
    """从抽卡候选里选定一张，作为这一幕的正式首帧。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    src = d / f"img-{req.index}-c{req.k}.png"
    if not src.is_file():
        raise HTTPException(404, "该候选不存在")
    shutil.copy2(src, d / f"img-{req.index}.png")
    meta = _load_meta(d)
    meta.setdefault("picked", {})[str(req.index)] = req.k
    _save_meta(d, meta)
    info = _scan_assets(d)
    return {"ok": True, "index": req.index, "image": info["images"].get(str(req.index))}


@app.post("/api/compose")
async def compose_session(req: ComposeIn):
    """把已生成的镜头与配音合成成片（不再调用任何付费接口）。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    meta = _load_meta(d)

    scenes: list = []
    missing: list[int] = []
    for i, s in enumerate(req.scenes):
        idx = s.index or i + 1
        video = d / f"video-{idx}.mp4"
        if not video.is_file():
            missing.append(idx)
            continue
        dur = float(meta.get("video", {}).get(str(idx)) or meta.get("audio", {}).get(str(idx))
                    or s.duration_seconds or 5)
        audio = d / f"audio-{idx}.mp3"
        scenes.append(pipeline.Scene(
            index=len(scenes) + 1, narration=s.narration, image_prompt="", motion_prompt="",
            duration=max(1.0, dur), audio_path=audio if audio.is_file() else None, video_path=video,
        ))
    if missing:
        raise HTTPException(409, "第 " + "、".join(str(x) for x in missing) + " 幕还没有镜头，请先生成")
    if not scenes:
        raise HTTPException(400, "没有可合成的镜头")

    cfg = PipelineConfig(topic="", ratio=req.ratio, subtitle=req.subtitle, tone=req.tone,
                         api_key=normalize_api_key(req.api_key))
    try:
        out = await pipeline.compose(cfg, scenes, d, _noop, pipeline.resolve_ffmpeg(), FONT)
    except PipelineError as exc:
        raise HTTPException(500, str(exc))
    return {"ok": True, "url": f"/api/asset/{d.name}/{out.name}",
            "duration": round(sum(x.duration for x in scenes), 2), "scenes": len(scenes)}


@app.get("/api/asset/{sid}/{name}")
async def asset(sid: str, name: str):
    d = _session_dir(sid)
    if not d:
        raise HTTPException(404, "会话不存在")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = (d / name).resolve()
    if d.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404, "文件不存在")
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".mp3": "audio/mpeg", ".mp4": "video/mp4"}.get(
        p.suffix.lower(), "application/octet-stream")
    headers = {"Cache-Control": "no-store"} if p.suffix.lower() == ".png" else {
        "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=60"}
    return FileResponse(p, media_type=mime, headers=headers)



# 静态资源与首页：放在最后，避免覆盖 API 路由
app.mount("/assets", StaticFiles(directory=str(STATIC / "assets")), name="assets")

# 首页必须不缓存：否则部署后浏览器还拿着旧 HTML，引用的还是旧 app.js
NO_STORE = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}


@app.get("/app.js")
async def app_js():
    return FileResponse(STATIC / "app.js", media_type="application/javascript", headers=NO_STORE)


@app.get("/styles.css")
async def styles_css():
    return FileResponse(STATIC / "styles.css", media_type="text/css", headers=NO_STORE)


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers=NO_STORE)


@app.on_event("startup")
async def startup():
    logger.info("服务启动，工作目录 %s，字体 %s", WORK_ROOT, FONT)
