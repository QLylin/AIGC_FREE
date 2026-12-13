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
import logging
import os
import re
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
LOCK = asyncio.Lock()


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
    return _public(task)


def _find_media(task_id: str) -> Path | None:
    if not task_id or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        return None
    d = WORK_ROOT / task_id
    if not d.is_dir():
        return None
    final = d / "final.mp4"
    if final.is_file():
        return final
    for p in sorted(d.glob("*.mp4")):
        return p
    return None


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


# 静态资源与首页：放在最后，避免覆盖 API 路由
app.mount("/assets", StaticFiles(directory=str(STATIC / "assets")), name="assets")

# 首页必须不缓存：否则部署后浏览器还拿着旧 HTML，引用的还是旧 app.js
NO_STORE = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}


@app.get("/app.js")
async def app_js():
    return FileResponse(STATIC / "app.js", media_type="application/javascript")


@app.get("/styles.css")
async def styles_css():
    return FileResponse(STATIC / "styles.css", media_type="text/css")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers=NO_STORE)


@app.on_event("startup")
async def startup():
    logger.info("服务启动，工作目录 %s，字体 %s", WORK_ROOT, FONT)
