"""单端口 AIGC 创作服务。

- 托管前端工作台（三栏：角色 / 对话 / 参数）
- POST /api/plan           多角色 Agent 生成创作方案（导演→编剧→分镜→抽卡→音频）
- GET  /api/plan/{id}      轮询方案生成进度（逐角色流式返回）
- POST /api/agent          单独重跑某个角色
- POST /api/session        新建生产会话（落盘目录）
- GET  /api/session/{sid}  读回会话：素材、抽卡选中、逐幕参数、镜头分段
- POST /api/shot/image     生成首帧（prompts 多条 = 抽卡）
- POST /api/shot/endframe  生成尾帧
- POST /api/shot/audio     合成旁白（回传实测时长）
- POST /api/shot/video     以首帧生成镜头（异步 job）
- POST /api/shot/extend    视频延长：抽末帧续写一段，接在同一幕后面
- POST /api/shot/pick      从候选里定图
- POST /api/shot/order     调整幕序
- POST /api/prompt/optimize 提示词扩写（走策划模型）
- POST /api/compose        合成成片（可选无损直出、BGM、转场、字幕样式）
- GET  /api/asset/...      会话内素材
- GET  /api/jobs?ids=      批量查任务（一屏多个镜头只发一个请求）
- GET  /api/config         模型预设、角色、音色、运镜、画幅等

密钥全部随请求传入，只在单次调用中使用；不落盘、不写日志、不进响应。
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agents
import auth
import budget
import executor
import free_media
import intents
import limits
import style_dna
import versions
import media
import pipeline
import qc
import router as router_mod
from llm import PRESETS, LLMConfig, LLMError, chat as llm_chat, chat_json, validate_base_url
from pipeline import PipelineConfig, PipelineError, run_pipeline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("server")

ROOT = Path(__file__).parent
STATIC = ROOT
WORK_ROOT = Path(os.environ.get("WORK_DIR", str(ROOT / "work")))
WORK_ROOT.mkdir(parents=True, exist_ok=True)
FONT = ROOT / "assets" / "simhei.ttf"

STAGES = ["SCRIPTING", "GENERATING_IMAGES", "GENERATING_AUDIO", "GENERATING_VIDEOS", "COMPOSING"]
RETENTION_SECONDS = limits.RETENTION_HOURS * 3600
# 素材路由只放行媒体与字幕文件，内部 json/tmp 等不对外
_ASSET_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".mp3", ".wav", ".m4a", ".aac", ".ogg",
               ".mp4", ".mov", ".webm", ".srt"}

API_KEY_PREFIXES = ("pk", "sk")
_KEY_TRANSLATION = str.maketrans({"－": "-", "—": "-", "–": "-", "−": "-"})

RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4"]
RESOLUTIONS = [{"v": "720p", "t": "720p · 更快"}, {"v": "1080p", "t": "1080p · 更清晰"}]
DURATIONS = [3, 5, 8, 10]
SUBTITLE_STYLES = [
    {"v": "bottom", "t": "底部"}, {"v": "middle", "t": "居中"},
    {"v": "top", "t": "顶部"}, {"v": "none", "t": "不烧字幕"},
]
TRANSITIONS = [{"v": "cut", "t": "硬切"}, {"v": "fade", "t": "淡入淡出"}]
STYLE_PRESETS = [
    {"v": "cinematic", "t": "电影感", "en": "cinematic film still, anamorphic, shallow depth of field"},
    {"v": "realistic", "t": "写实", "en": "photorealistic, natural lighting, 50mm lens"},
    {"v": "anime", "t": "动漫", "en": "anime key visual, clean line art, vibrant"},
    {"v": "ink", "t": "水墨", "en": "chinese ink wash painting, rice paper texture"},
    {"v": "3d", "t": "3D 渲染", "en": "stylized 3D render, soft global illumination, octane"},
    {"v": "product", "t": "产品广告", "en": "commercial product photography, seamless studio backdrop, rim light"},
    {"v": "pixel", "t": "像素", "en": "pixel art, 8-bit palette, crisp pixels"},
    {"v": "watercolor", "t": "水彩", "en": "watercolor painting, wet-on-wet, paper grain"},
]


def normalize_api_key(key: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(key or ""))
    return "".join(normalized.translate(_KEY_TRANSLATION).split())


def is_valid_api_key(key: str) -> bool:
    return key.lower().startswith(API_KEY_PREFIXES)


app = FastAPI(title="智绘工坊", docs_url=None, redoc_url=None,
              openapi_url=("/openapi.json" if auth.mode() == "dev" else None))

_OWNER_CTX: contextvars.ContextVar[str | None] = contextvars.ContextVar("aigc_owner", default=None)
_RATE = limits.RateLimiter()
_INFLIGHT = limits.ConcurrencyGuard()
_QUOTAS = limits.QuotaStore(WORK_ROOT / ".quotas.json")

TASKS: dict[str, dict] = {}
PLANS: dict[str, dict] = {}
SESSIONS: dict[str, dict] = {}
JOBS: dict[str, dict] = {}
LOCK = asyncio.Lock()


# ---------------------------------------------------------------- 任务状态落盘
# 只放内存的话，服务一重启前端就会拿到「任务不存在」；落盘后能明确告知「被重启中断」
JOBS_FILE = WORK_ROOT / ".jobs.json"
JOB_KEYS = ("status", "message", "index", "kind", "url", "error", "duration", "part",
            "parts", "engine", "model", "session_id", "created_at",
            "canvas_id", "node_id", "file", "candidates", "progress", "owner", "autosave")


def _persist_jobs() -> None:
    try:
        WORK_ROOT.mkdir(parents=True, exist_ok=True)
        items = sorted(JOBS.items(), key=lambda kv: kv[1].get("created_at") or 0)[-400:]
        tmp = WORK_ROOT / f".jobs.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps({k: {f: v.get(f) for f in JOB_KEYS} for k, v in items},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(JOBS_FILE)
    except Exception:  # noqa: BLE001
        logger.warning("任务状态落盘失败", exc_info=True)


def _load_jobs() -> None:
    if not JOBS_FILE.is_file():
        return
    try:
        data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    for jid, job in (data or {}).items():
        if not isinstance(job, dict):
            continue
        if job.get("status") in ("queued", "running"):
            job.update(status="lost", message="服务已重启，任务已中断，请重跑这一幕",
                       error="服务重启导致任务中断")
        JOBS[jid] = job


_load_jobs()
# 厂商排队有限，服务端统一闸门，避免一屏 6 个镜头同时把并发打满
VIDEO_GATE = asyncio.Semaphore(max(1, int(os.environ.get("CC_VIDEO_SERVER", "2"))))
# 画布节点任务统一闸门与任务句柄（可取消、可落盘恢复）
CANVAS_GATE = asyncio.Semaphore(max(1, int(os.environ.get("CC_CANVAS_SERVER", "2"))))
CANVAS_TASKS: dict[str, asyncio.Task] = {}
_CANVAS_CANCEL: set[str] = set()


# ------------------------------------------------------------------ 内测上线加固：鉴权 / 限流 / 安全头 / 日志脱敏
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; "
        "media-src 'self' data: blob: https:; "
        "connect-src 'self' https:; "
        "font-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    ),
}


def _sanitize_owner(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", (raw or "").strip())[:64] or "local"


def _request_owner() -> str | None:
    return _OWNER_CTX.get()


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff and re.fullmatch(r"[0-9a-fA-F:.]{3,45}", xff):
        return xff
    return request.client.host if request.client else "unknown"


def _is_public_api(path: str, method: str) -> bool:
    if not path.startswith("/api/"):
        return True
    if path in ("/health", "/api/config", "/api/auth/login", "/api/auth/logout", "/api/auth/me"):
        return True
    if method in ("GET", "HEAD"):
        if re.fullmatch(r"/api/share/sh-[a-f0-9]{8,16}", path):
            return True
        if re.fullmatch(r"/api/share/sh-[a-f0-9]{8,16}/asset/[A-Za-z0-9_.-]{1,80}", path):
            return True
    return False


def _rate_limit_for(bucket: str) -> int:
    return {"gen": limits.RATE_GENERATE, "upload": limits.RATE_UPLOAD}.get(bucket, limits.RATE_GENERAL)


def _json_429(detail: str, retry: int = 3) -> JSONResponse:
    return JSONResponse({"detail": detail, "retry_after": retry}, status_code=429,
                        headers={"Retry-After": str(retry)})


@app.middleware("http")
async def hardening_middleware(request: Request, call_next):
    started = time.perf_counter()
    rid = uuid.uuid4().hex[:12]
    request.state.request_id = rid
    path = request.url.path
    method = request.method.upper()
    resp = None
    entered_owner: str | None = None
    owner: str | None = None
    try:
        # 跨站写请求拦截（同源校验；无 Origin 的非浏览器调用不受影响）
        if method not in ("GET", "HEAD", "OPTIONS"):
            origin = (request.headers.get("origin") or "").strip()
            if origin:
                try:
                    o_host = urlsplit(origin).netloc.lower()
                except Exception:  # noqa: BLE001
                    o_host = ""
                hosts = {(request.headers.get("host") or "").lower(),
                         (request.headers.get("x-forwarded-host") or "").lower()}
                if o_host and o_host not in hosts:
                    resp = JSONResponse({"detail": "跨站请求已拒绝"}, status_code=403)
        public = _is_public_api(path, method)
        if auth.mode() == "dev":
            owner = _sanitize_owner(request.headers.get("x-owner-id") or "local")
        else:
            sess = auth.read_session(request.cookies.get(auth.COOKIE_NAME))
            if sess:
                owner = sess["id"]
                request.state.user = sess
        if resp is None and not public and not owner:
            resp = JSONResponse({"detail": "请先登录后再操作"}, status_code=401)
        if resp is None and path.startswith("/api/"):
            if path == "/api/auth/login":
                allowed, retry = _RATE.hit(f"login:{_client_ip(request)}", limits.RATE_LOGIN)
                if not allowed:
                    resp = _json_429("登录尝试过于频繁，请稍后再试", retry)
            elif owner:
                bucket = limits.classify(path, method)
                if bucket:
                    allowed, retry = _RATE.hit(f"{bucket}:{owner}", _rate_limit_for(bucket))
                    if not allowed:
                        resp = _json_429("操作过于频繁，请稍后再试", retry)
                    elif bucket in ("gen", "upload"):
                        if not _INFLIGHT.try_enter(owner):
                            resp = _json_429("当前已有较多生成/上传在处理，请稍后再试", 4)
                        else:
                            entered_owner = owner
        if resp is None:
            token = _OWNER_CTX.set(owner)
            try:
                resp = await call_next(request)
            finally:
                _OWNER_CTX.reset(token)
        for k, v in _SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        resp.headers.setdefault("X-Request-Id", rid)
        if path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
        if proto == "https" and auth.mode() != "dev":
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp
    finally:
        if entered_owner:
            _INFLIGHT.leave(entered_owner)
        log_path = "/api/share/[token]" if path.startswith("/api/share/sh-") else path
        code = getattr(resp, "status_code", 500)
        logger.info("req=%s %s %s -> %s %dms owner=%s", rid, method, log_path, code,
                    int((time.perf_counter() - started) * 1000), owner or "-")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    rid = getattr(request.state, "request_id", "-")
    logger.exception("req=%s 未预期异常 %s %s: %s", rid, request.method,
                     request.url.path[:160], exc.__class__.__name__)
    return JSONResponse({"detail": "服务内部错误，请稍后重试", "request_id": rid}, status_code=500)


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
    scenes: int = Field(3, ge=1, le=8)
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
    scenes: int = Field(3, ge=1, le=8)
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
    negative_prompt: str = ""
    seed: int | None = None
    camera: str = ""
    motion: int = 0
    voice: str = ""
    speed: float = 1.0


class ShotCast(BaseModel):
    name: str = ""
    voice: str = ""


def cast_map(items: list[ShotCast] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for c in items or []:
        name = (c.name or "").strip()[:12]
        voice = (c.voice or "").strip()
        if name and voice:
            out[name] = voice
    return out


class GenerateRequest(BaseModel):
    topic: str = ""
    brief: str = ""
    purpose: str = "brand"
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: int = Field(3, ge=1, le=8)
    tone: str = "warm"
    bgm: str = "none"
    subtitle: str = "zh"
    voice: str = ""
    cast: list[ShotCast] = Field(default_factory=list)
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
    index: int = Field(1, ge=1, le=24)
    api_key: str = ""
    prompt: str = ""
    prompts: list[str] | None = None   # 抽卡：一次给多个提示词，各出一张候选
    text: str = ""
    voice: str = ""
    speed: float = 1.0
    ratio: str = "16:9"
    style: str = "cinematic"
    model: str = ""                    # 兼容旧前端：单模型名
    image_model: str = ""              # 新前端：分类型选模型
    video_model: str = ""
    tts_model: str = ""
    duration: float = 5.0
    resolution: str = "720p"
    negative_prompt: str = ""
    seed: int | None = None
    camera: str = ""
    motion: int = 0
    end_image: str = ""               # 尾帧文件名（会话内）
    ref_image: str = ""               # 参考图文件名（会话内）
    image_mode: str = "auto"          # auto/ref/text/both：生图通道（双通道出对照候选）
    style_prefix: bool = True
    cast: list[ShotCast] = Field(default_factory=list)   # 多角色配音表 [{name, voice}]


class PickIn(BaseModel):
    session_id: str
    index: int = Field(1, ge=1, le=24)
    k: int = 0


class HistoryRestoreIn(BaseModel):
    session_id: str
    index: int = Field(1, ge=1, le=24)
    id: str = ""


class OrderIn(BaseModel):
    session_id: str
    order: list[int]


class PromptIn(BaseModel):
    session_id: str = ""
    kind: str = "image"               # image / motion
    prompt: str = ""
    style: str = "cinematic"
    ratio: str = "16:9"
    llm: LLMIn | None = None
    api_key: str = ""


class ComposeIn(BaseModel):
    session_id: str
    ratio: str = "16:9"
    subtitle: str = "zh"
    tone: str = "warm"
    scenes: list[SceneIn] = Field(default_factory=list)
    api_key: str = ""
    resolution: str = "720p"
    subtitle_pos: str = "bottom"
    subtitle_size: float = 1.0
    subtitle_style: str = "classic"
    label: bool = True
    transition: str = "cut"
    fit_audio: bool = True
    bgm: str = ""
    bgm_volume: float = 0.22
    crf: int = 16
    clean_export: bool = False
    duck: bool = True              # 有旁白时自动压低 BGM
    voice_volume: float = 0.0      # 旁白统一音量倍率（0=不调整）
    subtitle_bi: bool = False      # 中英双语字幕
    intro_title: str = ""          # P16 片头标题卡（留空不加片头）
    intro_subtitle: str = ""       # P16 片头副标题
    outro_text: str = ""           # P16 片尾落款卡（留空不加片尾）


# ------------------------------------------------------------------ 通用工具
def resolve_llm(req_llm: LLMIn | None, media_key: str) -> LLMConfig | None:
    """解析策划模型配置。未填完整则返回 None（走内置模板）。"""
    if req_llm is None:
        return None
    preset = PRESETS.get(req_llm.preset or "custom", {})
    base = (req_llm.base_url or preset.get("base_url") or "").strip()
    model = (req_llm.model or preset.get("model") or "").strip()
    # 选了「内置模板（免费）」等同于不配策划模型，直接走免费内置方案。
    if model == pipeline.FREE_LLM_MODEL:
        return None
    key = normalize_api_key(req_llm.api_key)
    if not key and (req_llm.preset in ("", "siliconflow", "custom")):
        key = media_key
    if not (base and model and key):
        return None
    try:
        return LLMConfig(base_url=validate_base_url(base), model=model, api_key=key)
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
    roles = ([r["key"] for r in agents.ROLES] if not req.roles
             else [r for r in req.roles if r in {x["key"] for x in agents.ROLES}])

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
        # 模型不可用（密钥失效/欠费/网络/返回格式）时自动降级到内置模板，
        # 不让整个策划中断；原因原样回传前端提示用户。
        reason = str(exc)
        fallback = agents.fallback_plan(ctx)
        state["plan"] = fallback
        state["steps"] = fallback["trace"]
        state["status"] = "completed"
        state["fallback"] = True
        state["degraded"] = True
        state["error"] = reason
        state["message"] = "模型不可用，已自动改用内置模板"
        logger.warning("方案 %s 模型失败，降级模板：%s", plan_id, reason)
    except Exception as exc:
        # 任何未预期异常也降级，不让策划整体失败
        reason = str(exc) or exc.__class__.__name__
        fallback = agents.fallback_plan(ctx)
        state["plan"] = fallback
        state["steps"] = fallback["trace"]
        state["status"] = "completed"
        state["fallback"] = True
        state["degraded"] = True
        state["error"] = reason
        state["message"] = "策划模型不可用，已自动改用内置模板"
        logger.exception("方案 %s 未预期异常，降级模板", plan_id)


@app.post("/api/plan")
async def create_plan(req: PlanRequest):
    if not req.topic.strip():
        raise HTTPException(400, "请先填写创意主题")
    cfg = resolve_llm(req.llm, normalize_api_key(req.api_key))
    plan_id = uuid.uuid4().hex[:12]
    async with LOCK:
        PLANS[plan_id] = {
            "status": "running", "message": "正在召集创作团队…", "active_role": "director",
            "steps": [], "plan": None, "error": None, "created_at": int(time.time()),
            "fallback": cfg is None, "degraded": False,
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
        "degraded": state.get("degraded", False),
        "elapsed": max(0, int(time.time()) - int(state.get("created_at") or time.time())),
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
        async with httpx.AsyncClient(timeout=180.0) as client:
            out = await agents.run_role(req.role, _ctx(req), plan, cfg, client)
        entry = agents.merge_role(plan, req.role, out)
    except (LLMError, agents.AgentError) as exc:
        raise HTTPException(400, str(exc))
    return {"entry": entry, "plan": plan}


@app.post("/api/prompt/optimize")
async def optimize_prompt(req: PromptIn):
    """提示词扩写：把一句话变成一段能直接喂模型的英文描述。

    没配策划模型时退化成规则扩写，不阻断流程。
    """
    raw = (req.prompt or "").strip()
    if not raw:
        raise HTTPException(400, "先写一点提示词再来扩写")
    cfg = resolve_llm(req.llm, normalize_api_key(req.api_key))
    kind = "画面首帧" if req.kind == "image" else "镜头运动"
    if cfg is None:
        extra = ("，补上主体、场景、光线、色调与构图" if req.kind == "image"
                 else "，补上主体动作、运镜方式、速度与结束状态")
        return {"prompt": raw + extra, "fallback": True}
    sys = "你是资深分镜师，只输出扩写后的英文提示词，不要解释、不要引号。"
    user = (f"把下面这条{kind}提示词扩写成 60-120 词的英文描述，保留原意与画幅 {req.ratio}、"
            f"风格 {req.style}，只输出提示词本身：\n{raw}")
    try:
        text = await llm_chat(cfg, [{"role": "system", "content": sys},
                                    {"role": "user", "content": user}], temperature=0.6)
    except LLMError as exc:
        raise HTTPException(400, str(exc))
    text = (text or "").strip().strip('"').strip()
    return {"prompt": text[:1200] or raw, "fallback": False}


# ------------------------------------------------------------------ 一键生成（保留旧链路）
async def _run_task(task_id: str, cfg: PipelineConfig) -> None:
    workdir = WORK_ROOT / task_id
    workdir.mkdir(parents=True, exist_ok=True)
    task = TASKS[task_id]

    def cb(stage: str, message: str) -> None:
        if stage in STAGES:
            task["stage_index"] = STAGES.index(stage)
        task["stage"] = stage
        task["message"] = message
        task["progress"] = min(99, task["stage_index"] / len(STAGES) * 100 + 5)

    try:
        final = await run_pipeline(cfg, workdir, cb, FONT)
        task["file"] = final.name
        task["status"] = "completed"
        task["stage"] = "COMPLETED"
        task["stage_index"] = len(STAGES)
        task["message"] = "成片已就绪"
        task["progress"] = 100
    except PipelineError as exc:
        task["status"] = "failed"
        task["error_stage"] = exc.stage
        task["error"] = str(exc)
        task["message"] = "生成失败"
        logger.warning("任务 %s 失败于 %s: %s", task_id, exc.stage, exc)
    except Exception:
        task["status"] = "failed"
        task["error"] = "生成过程出现未知错误"
        task["message"] = "生成失败"
        logger.exception("任务 %s 未预期异常", task_id)


@app.post("/api/generate")
async def generate(req: GenerateRequest):
    key = normalize_api_key(req.api_key)
    if key and not is_valid_api_key(key):
        raise HTTPException(400, "API Key 格式不正确，应以 pk 或 sk 开头")
    # 未填密钥时走本地免费引擎，不花额度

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
        api_key=key, scenes_data=scenes_data,
        image_model=(req.image_model or "").strip() or pipeline.IMAGE_MODEL,
        video_model=(req.video_model or "").strip() or pipeline.VIDEO_MODEL,
        tts_model=(req.tts_model or "").strip() or pipeline.TTS_MODEL,
        voice=req.voice or pipeline.TTS_VOICE,
        cast=cast_map(req.cast),
    )
    async with LOCK:
        TASKS[task_id] = {
            "status": "running", "stage": "PENDING", "stage_index": 0,
            "message": "任务已提交，排队中…", "progress": 0, "file": None,
            "error_stage": None, "error": None, "created_at": int(time.time()),
            "engines": {"image": pipeline.engine_of(cfg, "image"),
                        "video": pipeline.engine_of(cfg, "video"),
                        "audio": pipeline.engine_of(cfg, "audio")},
            "models": {"image": cfg.image_model, "video": cfg.video_model,
                       "audio": cfg.tts_model},
        }
    asyncio.create_task(_run_task(task_id, cfg))
    return {"task_id": task_id, "status": "running",
            "engines": TASKS[task_id]["engines"], "models": TASKS[task_id]["models"]}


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
    final = d / "final.mp4"
    return final if final.is_file() else None


@app.get("/api/media/{task_id}")
async def media_file(task_id: str):
    path = _find_media(task_id)
    if not path:
        raise HTTPException(404, "成片不存在或尚未就绪")
    return FileResponse(path, media_type="video/mp4", filename=f"aigc-{task_id}.mp4",
                        headers={"Cache-Control": f"public, max-age={RETENTION_SECONDS}",
                                 "Accept-Ranges": "bytes"})


@app.get("/api/gallery")
async def gallery():
    # 多用户版本：作品归属改由云端 Database 的 owner_id + RLS 判定。
    # 这个本地接口会枚举磁盘上的全部会话（等于把别人的视频列出来），因此不再返回任何条目；
    # 页面「我的作品」只读当前登录用户的云端记录。
    return {
        "items": [],
        "retention_seconds": RETENTION_SECONDS,
        "server_time": time.time(),
        "note": "作品列表已迁移到按账号隔离的云端创作库",
    }


# ---------------------------------------------------------------- 资产库接口
class LibSaveIn(BaseModel):
    session_id: str = ""
    file: str = ""
    prompt: str = ""
    label: str = ""
    category: str = ""
    engine: str = ""
    model: str = ""
    ratio: str = ""


class LibIdIn(BaseModel):
    id: str = ""
    favorite: bool | None = None


class LibApplyIn(BaseModel):
    id: str = ""
    session_id: str = ""
    kind: str = "ref"          # ref = 创作台参考图；canvas = 复制进画布目录当图像节点
    scene: int = 0             # ref 时 0=全局参考图，1..N=只绑给第 N 幕


@app.get("/api/library")
async def library_list(request: Request, category: str = "", media: str = "",
                       q: str = "", limit: int = 0):
    owner = _owner_id(request)
    all_items = [e for e in _lib_read() if e.get("owner") == owner]
    media_counts: dict[str, int] = {"image": 0, "video": 0, "audio": 0}
    for e in all_items:
        m = e.get("media") or _lib_media_of(Path(e.get("file") or "x.png"))
        media_counts[m] = media_counts.get(m, 0) + 1
    # 先按媒体类型（图片/视频/音频）过滤，分类计数也只统计当前类型，避免切到「视频」还看到图片分类
    items = all_items
    if media and media != "all":
        items = [e for e in items
                 if (e.get("media") or _lib_media_of(Path(e.get("file") or "x.png"))) == media]
    counts: dict[str, int] = {}
    for e in items:
        key = e.get("category") or "image"
        counts[key] = counts.get(key, 0) + 1
    kw = (q or "").strip().lower()
    out = []
    for e in sorted(items, key=lambda x: x.get("created_at") or 0, reverse=True):
        if category and category != "all" and e.get("category") != category:
            continue
        if kw and not any(kw in str(e.get(f) or "").lower()
                          for f in ("prompt", "label", "model", "source")):
            continue
        out.append(_lib_public(e))
    total = len(out)
    if limit and limit > 0:
        out = out[:limit]
    cat_media = {k: ("video" if k in ("video", "extend", "canvas_video", "final")
                     else "audio" if k == "audio" else "image") for k in LIB_CATEGORIES}
    usage_bytes = sum(int(e.get("bytes") or 0) for e in all_items)
    return {"items": out, "total": total, "all_total": len(all_items), "counts": counts,
            "media_counts": media_counts, "category_media": cat_media,
            "max": LIB_MAX_PER_OWNER, "categories": LIB_CATEGORIES,
            "usage": {"bytes": usage_bytes, "count": len(all_items), "max": LIB_MAX_PER_OWNER}}


@app.get("/api/library/file/{aid}")
async def library_file(aid: str, request: Request):
    if not re.fullmatch(r"as-[a-f0-9]{8,20}", aid):
        raise HTTPException(404, "资产不存在或已删除")
    hit = next((e for e in _lib_read() if e.get("id") == aid), None)
    if not hit or (auth.mode() != "dev" and hit.get("owner") != _owner_id(request)):
        raise HTTPException(404, "资产不存在或已删除")
    path = LIB_DIR / Path(hit.get("file", "")).name
    if not path.is_file():
        raise HTTPException(404, "资产文件已丢失")
    media = hit.get("media") or _lib_media_of(path)
    mime = {"image": "image/jpeg" if path.suffix.lower() in (".jpg", ".jpeg") else "image/png",
            "video": "video/mp4", "audio": "audio/mpeg"}.get(media, "application/octet-stream")
    if path.suffix.lower() == ".webm":
        mime = "video/webm"
    if path.suffix.lower() == ".wav":
        mime = "audio/wav"
    return FileResponse(path, media_type=mime,
                        headers={"Cache-Control": "public, max-age=86400, immutable",
                                 "Accept-Ranges": "bytes"})


@app.post("/api/library/save")
async def library_save(req: LibSaveIn, request: Request):
    """手动把当前会话里已生成的一张图存入资产库（自动存入关闭时用，或补存旧图）。"""
    d = _lib_source_dir(req.session_id)
    name = Path(req.file or "").name
    src = (d / name) if (d and name) else None
    if not d or not src or not src.is_file():
        raise HTTPException(404, "找不到要保存的图片，先生成一次")
    cat = req.category if req.category in LIB_CATEGORIES else _lib_category_of(src)
    entry = _lib_add(src, request, prompt=req.prompt, category=cat,
                     label=req.label or LIB_CATEGORIES.get(cat, "图片"), source="创作台",
                     engine=req.engine, model=req.model, ratio=req.ratio,
                     session_id=d.name, origin=_lib_origin(d, src))
    if not entry:
        raise HTTPException(500, "写入资产库失败")
    return {"ok": True, "item": entry}


@app.post("/api/library/import-session")
async def library_import_session(request: Request, session_id: str = ""):
    """把某个会话里已经出过的图（首帧/候选/尾帧）一次性补存进资产库。"""
    d = _lib_source_dir(session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    info = _scan_assets(d)
    meta = info.get("meta") or {}
    scene_meta = meta.get("scene") or {}
    before = {e.get("origin") for e in _lib_read() if e.get("owner") == _owner_id(request)}

    def add(rel_name: str, **kw) -> None:
        src = d / rel_name
        if not src.is_file():
            return
        _lib_add(src, request, session_id=d.name, origin=_lib_origin(d, src), **kw)

    for k, a in (info.get("images") or {}).items():
        add(a["name"], prompt=scene_meta.get(k, {}).get("image_prompt", ""),
            category="image", label="分镜首帧", ratio="", scene_index=int(k))
    for k, a in (info.get("endframes") or {}).items():
        add(a["name"], prompt=scene_meta.get(k, {}).get("end_prompt", ""),
            category="endframe", label="分镜尾帧", scene_index=int(k))
    for k, lst in (info.get("candidates") or {}).items():
        for c in lst:
            add(c["name"], prompt="", category="card",
                label=f"抽卡候选 {int(c.get('k') or 0) + 1}", scene_index=int(k))
    for k, a in (info.get("videos") or {}).items():
        add(a["name"], prompt=scene_meta.get(k, {}).get("motion_prompt", ""),
            category="video", label=f"第 {k} 幕镜头", scene_index=int(k))
    for k, a in (info.get("audios") or {}).items():
        add(a["name"], prompt=scene_meta.get(k, {}).get("narration", ""),
            category="audio", label=f"第 {k} 幕配音", scene_index=int(k))
    if info.get("final"):
        add((info["final"])["name"], prompt=meta.get("topic") or "", category="final",
            label="成片", source="创作台")
    after = {e.get("origin") for e in _lib_read() if e.get("owner") == _owner_id(request)}
    added = len(after - before)
    total = len([e for e in _lib_read() if e.get("owner") == _owner_id(request)])
    return {"ok": True, "added": added, "total": total}


@app.post("/api/library/upload")
async def library_upload(request: Request, file: UploadFile = File(...), prompt: str = ""):
    """从本机上传图片 / 视频 / 音频存入资产库。"""
    ext = Path(file.filename or "upload.png").suffix.lower()
    if ext not in LIB_EXT_MEDIA:
        raise HTTPException(400, "只支持图片（png/jpg/webp）、视频（mp4/webm/mov）或音频（mp3/wav/m4a）")
    media_kind = LIB_EXT_MEDIA[ext]
    owner = _owner_id(request)
    limit_mb = {"image": 20, "video": 120, "audio": 30}[media_kind]
    data = await _read_limited(file, limit_mb * 1024 * 1024,
                               f"{LIB_MEDIA_LABEL[media_kind]}过大（上限 {limit_mb}MB）")
    if not data:
        raise HTTPException(400, "文件是空的")
    sniff = _sniff_media(data)
    if _MEDIA_KIND_BY_SNIFF.get(sniff) != media_kind:
        raise HTTPException(400, "文件内容与扩展名不符，请上传真实的媒体文件")
    _check_upload_quota(owner, len(data))
    media = media_kind
    LIB_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LIB_DIR / ("_up-" + uuid.uuid4().hex[:12] + ext)
    try:
        tmp.write_bytes(data)
        entry = _lib_add_owner(
            tmp, owner,
            prompt=prompt or Path(file.filename or "").stem, label="手动上传",
            category="upload", source="上传", origin=f"upload/{tmp.name}", media=media)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
    if not entry:
        raise HTTPException(500, "写入资产库失败")
    _record_upload(owner, len(data))
    return {"ok": True, "item": entry}


@app.post("/api/library/delete")
async def library_delete(req: LibIdIn, request: Request):
    owner = _owner_id(request)
    with _lib_lock:
        items = _lib_read()
        hit = next((e for e in items if e.get("id") == req.id and e.get("owner") == owner), None)
        if not hit:
            raise HTTPException(404, "资产不存在或已删除")
        items = [e for e in items if e.get("id") != req.id]
        _lib_write(items)
        try:
            (LIB_DIR / Path(hit.get("file", "")).name).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "id": req.id}


class LibBatchIn(BaseModel):
    ids: list[str] = Field(default_factory=list)


@app.post("/api/library/delete-batch")
async def library_delete_batch(req: LibBatchIn, request: Request):
    """批量删除：只删当前账号名下的资产，一次最多 100 条。"""
    owner = _owner_id(request)
    ids = [str(x) for x in (req.ids or []) if str(x).strip()][:100]
    if not ids:
        raise HTTPException(400, "请先勾选要删除的资产")
    deleted: list[str] = []
    with _lib_lock:
        items = _lib_read()
        keep: list[dict] = []
        for e in items:
            if e.get("id") in ids and e.get("owner") == owner:
                deleted.append(str(e.get("id")))
                try:
                    (LIB_DIR / Path(e.get("file", "")).name).unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass
            else:
                keep.append(e)
        if deleted:
            _lib_write(keep)
    if not deleted:
        raise HTTPException(404, "没有可删除的资产（不存在或不属于当前账号）")
    return {"ok": True, "deleted": deleted, "count": len(deleted)}


@app.post("/api/library/favorite")
async def library_favorite(req: LibIdIn, request: Request):
    owner = _owner_id(request)
    with _lib_lock:
        items = _lib_read()
        hit = next((e for e in items if e.get("id") == req.id and e.get("owner") == owner), None)
        if not hit:
            raise HTTPException(404, "资产不存在或已删除")
        hit["favorite"] = (not bool(hit.get("favorite"))) if req.favorite is None else bool(req.favorite)
        _lib_write(items)
        return {"ok": True, "item": _lib_public(hit)}


@app.post("/api/library/apply")
async def library_apply(req: LibApplyIn, request: Request):
    """把资产用起来：ref → 复制为会话参考图 ref.png；canvas → 复制进画布目录当图像节点。"""
    hit = _lib_find(request, req.id)
    if not hit:
        raise HTTPException(404, "资产不存在或已删除")
    src = LIB_DIR / Path(hit.get("file", "")).name
    if not src.is_file():
        raise HTTPException(404, "资产文件已丢失")
    d = _lib_source_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期，请先新建创作/画布")
    mtype = hit.get("media") or _lib_media_of(src)
    kind = (req.kind or "ref").lower()
    if kind == "audio":
        if mtype != "audio":
            raise HTTPException(400, "只有音频资产可以设为背景音乐")
        dest = d / "bgm.mp3"
        shutil.copyfile(src, dest)
        _remember(d, 0, bgm=dest.name)
        return {"ok": True, "kind": "audio", "file": dest.name, "url": _asset_url(d.name, dest.name)}
    if kind == "canvas_asset":
        # 时间线精剪：把资产库里的视频/音频复制进画布目录（保留原扩展名），用作镜头/配音/BGM
        ext = src.suffix.lower() or (".mp4" if mtype == "video" else ".mp3" if mtype == "audio" else ".png")
        dest = d / f"lib-{hit['id']}{ext}"
        shutil.copyfile(src, dest)
        return {"ok": True, "kind": "canvas_asset", "file": dest.name, "url": _asset_url(d.name, dest.name),
                "media": mtype, "prompt": hit.get("prompt") or "",
                "duration": round(media.duration_of(dest, 0.0), 2)}
    if mtype != "image":
        raise HTTPException(400, "只有图片资产可以用作参考图 / 加入画布")
    if kind == "canvas":
        dest = d / f"lib-{hit['id']}.png"
        shutil.copyfile(src, dest)
        return {"ok": True, "kind": "canvas", "file": dest.name, "url": _asset_url(d.name, dest.name),
                "prompt": hit.get("prompt") or "", "ratio": hit.get("ratio") or "16:9"}
    scene = int(req.scene or 0)
    dest = d / (f"ref-s{scene}.png" if scene and 1 <= scene <= 24 else "ref.png")
    shutil.copyfile(src, dest)
    return {"ok": True, "kind": "ref", "file": dest.name, "url": _asset_url(d.name, dest.name),
            "scene": scene if 1 <= scene <= 24 else 0}


@app.get("/api/config")
async def config():
    return {
        "presets": [{"key": k, **v} for k, v in PRESETS.items()],
        "roles": agents.ROLES,
        "voices": agents.VOICES,
        "cameras": [{"v": k, "t": v[0]} for k, v in pipeline.CAMERAS.items()],
        "styles": STYLE_PRESETS,
        "ratios": RATIOS,
        "resolutions": RESOLUTIONS,
        "durations": DURATIONS,
        "subtitle_styles": SUBTITLE_STYLES,
        "subtitle_themes": [{"v": k, "t": v["t"]} for k, v in media.SUBTITLE_THEMES.items()],
        "transitions": TRANSITIONS,
        "default_models": {
            "image": pipeline.IMAGE_MODEL,
            "video": pipeline.VIDEO_MODEL,
            "tts": pipeline.TTS_MODEL,
        },
        "model_options": pipeline.MODEL_OPTIONS,
        "free_model": pipeline.FREE_MODEL,
        # 出图通道：真实厂商地址，还是本地调试用的假厂商
        "vendor_base": pipeline.SF_BASE,
        "vendor_is_local": ("127.0.0.1" in pipeline.SF_BASE or "localhost" in pipeline.SF_BASE),
        "concurrency": pipeline.CONCURRENCY,
        "limits": {"scenes_max": 8, "topic_max": 300, "duration_max": 10},
        "retention_seconds": RETENTION_SECONDS,
        "audio_library": {"bgm": AUDIO_BGM_ITEMS, "sfx": AUDIO_SFX_ITEMS},
        "role_limits": {"max": ROLE_MAX, "name_max": 16},
        "canvas_lib": {"history_max": CANVAS_HISTORY_MAX, "jobs_max": 80},
        "features": {"share": True, "roles": True, "storyboard": True, "canvas_jobs": True,
                     "subtitles_bi": True, "duck": True, "library_sqlite": True,
                     "multi_ref": True, "script": True, "qc": True, "script_edit": True,
                     "packaging": True, "dual_channel": True, "history": True,
                     "hardening": True, "ssrf_dns": True, "auth_session": True,
                     "rate_limit": True, "quotas": True, "security_headers": True},
        "auth": {"mode": auth.mode(), "required": auth.mode() != "dev",
                 "invite_required": auth.invite_required(),
                 "session_ttl": auth.SESSION_TTL},
        "quotas": {"daily_upload_mb": limits.DAILY_UPLOAD_MB,
                   "owner_disk_mb": limits.OWNER_DISK_MB,
                   "max_sessions": limits.OWNER_SESSIONS_MAX,
                   "max_canvas": limits.OWNER_CANVAS_MAX},
        "rate_limit": {"general_per_min": limits.RATE_GENERAL,
                       "generate_per_min": limits.RATE_GENERATE,
                       "upload_per_min": limits.RATE_UPLOAD,
                       "max_inflight": limits.MAX_INFLIGHT_PER_OWNER},
    }


class LoginIn(BaseModel):
    access_token: str = ""
    invite_code: str = ""


@app.post("/api/auth/login")
async def auth_login(req: LoginIn, request: Request):
    """用 WorkBuddy Cloud access_token（+ 可选邀请码）换取后端 HttpOnly 会话 Cookie。"""
    if auth.mode() == "dev":
        owner = _sanitize_owner(request.headers.get("x-owner-id") or "local")
        return {"ok": True, "mode": "dev", "user": {"id": owner, "name": "本机创作"}}
    token = str(req.access_token or "").strip()
    if not token:
        bearer = request.headers.get("authorization") or ""
        if bearer.lower().startswith("bearer "):
            token = bearer[7:].strip()
    try:
        cookie, user = await auth.exchange_login(token, req.invite_code or "")
    except auth.AuthError as exc:
        raise HTTPException(exc.status, exc.message)
    resp = JSONResponse({"ok": True, "mode": "cloud", "user": {"id": user["id"], "name": user.get("name") or ""}})
    resp.set_cookie(auth.COOKIE_NAME, cookie, max_age=auth.SESSION_TTL, path="/",
                    httponly=True, secure=auth.COOKIE_SECURE, samesite="lax")
    return resp


@app.get("/api/auth/me")
async def auth_me(request: Request):
    if auth.mode() == "dev":
        owner = _sanitize_owner(request.headers.get("x-owner-id") or "local")
        return {"ok": True, "mode": "dev", "user": {"id": owner, "name": "本机创作"}}
    sess = auth.read_session(request.cookies.get(auth.COOKIE_NAME))
    if not sess:
        raise HTTPException(401, "未登录或登录已过期")
    return {"ok": True, "mode": "cloud", "user": {"id": sess["id"], "name": sess.get("name") or ""}}


@app.post("/api/auth/logout")
async def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


_PRUNE_AT = 0.0


def _prune_retention(force: bool = False) -> None:
    """回收过期会话/画布目录与内存任务表（默认 24 小时，可用 AIGC_RETENTION_HOURS 调整）。"""
    global _PRUNE_AT
    now = time.time()
    if not force and now - _PRUNE_AT < 300:
        return
    _PRUNE_AT = now
    cutoff = now - RETENTION_SECONDS
    for table in (SESSIONS, TASKS, PLANS, JOBS):
        for k in [k for k, v in table.items()
                  if isinstance(v, dict) and v.get("created_at")
                  and float(v.get("created_at") or 0) < cutoff]:
            table.pop(k, None)
    try:
        media.prune_probe_cache()
    except Exception:  # noqa: BLE001
        pass
    try:
        active: set[str] = set()
        for j in JOBS.values():
            if j.get("status") in ("queued", "running"):
                active.add(str(j.get("session_id") or ""))
                active.add(str(j.get("canvas_id") or ""))
        for child in WORK_ROOT.iterdir():
            if not child.is_dir() or child.name.startswith("_") or child.name in active:
                continue
            anchor = child / "meta.json"
            if not anchor.is_file():
                anchor = child / "canvas.json"
            try:
                mt = anchor.stat().st_mtime if anchor.is_file() else child.stat().st_mtime
            except OSError:
                continue
            if mt < cutoff:
                shutil.rmtree(child, ignore_errors=True)
    except OSError:
        pass


@app.get("/health")
async def health():
    _prune_retention()
    active_jobs = sum(1 for j in JOBS.values() if j.get("status") in ("queued", "running"))
    return {
        "ok": True, "version": 2,
        "build": "v20261227l",
        "auth_mode": auth.mode(),
        "disk_free_mb": round(limits.disk_free_mb(WORK_ROOT), 1),
        "active_jobs": active_jobs,
        "video_queue_max": limits.VIDEO_QUEUE_MAX,
        "retention_hours": limits.RETENTION_HOURS,
        "session_secret": auth.session_secret_source(),
    }


# ------------------------------------------------------------------ 会话与素材
def _dir_owner_hint(d: Path) -> str:
    """读目录归属：会话 meta.json / 画布 canvas.json / 未保存画布的 .owner 标记。"""
    try:
        mf = d / "meta.json"
        if mf.is_file():
            return str(json.loads(mf.read_text(encoding="utf-8")).get("owner") or "")
        cf = d / "canvas.json"
        if cf.is_file():
            return str(json.loads(cf.read_text(encoding="utf-8")).get("owner") or "")
        of = d / ".owner"
        if of.is_file():
            return of.read_text(encoding="utf-8").strip()[:64]
    except Exception:  # noqa: BLE001
        pass
    return ""


def _session_dir(sid: str) -> Path | None:
    # 必须以字母/数字开头：排除 _assets / _roles / _shares 等保留目录，防止被当会话读取
    if not sid or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{3,39}", sid):
        return None
    d = WORK_ROOT / sid
    if not d.is_dir():
        return None
    if auth.mode() != "dev":
        owner = _OWNER_CTX.get()
        if owner and _dir_owner_hint(d) != owner:
            return None
    return d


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
        tmp = d / f".meta.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_meta_path(d))
    except Exception:
        logger.warning("写入 %s 的 meta 失败", d.name)


def _shot_parts(d: Path, idx: int) -> list[Path]:
    """一幕可能有多个分段（视频延长），按 p1/p2… 顺序返回。"""
    main = d / f"video-{idx}.mp4"
    parts = [main] if main.is_file() else []
    n = 2
    while True:
        p = d / f"video-{idx}-p{n}.mp4"
        if not p.is_file():
            break
        parts.append(p)
        n += 1
    return parts


# ---------------------------------------------------------------- P18 版本历史
# 每次重出首帧 / 尾帧 / 镜头前，先把当前生效的文件复制进 history/ 并登记；
# 内容与最新一条相同则不重复归档（选同一候选、连续恢复同一版都不会刷记录）。
HISTORY_MAX = 8              # 每幕每类（首帧 / 尾帧 / 镜头）保留最近 N 版
_HIST_KIND_LABEL = {"image": "首帧", "endframe": "尾帧", "video": "镜头"}
_HIST_SOURCE_LABEL = {"regen": "重新生成", "pick": "换候选", "extend": "延长前",
                      "before-restore": "恢复前"}


def _hist_dir(d: Path) -> Path:
    h = d / "history"
    h.mkdir(parents=True, exist_ok=True)
    return h


def _hist_load(d: Path) -> list[dict]:
    p = d / "history" / "index.json"
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
        except Exception:
            pass
    return []


def _hist_save(d: Path, items: list[dict]) -> None:
    try:
        h = _hist_dir(d)
        tmp = h / f".index.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        tmp.replace(h / "index.json")
    except Exception:
        logger.warning("写入 %s 的历史索引失败", d.name)


def _hist_sha(files: list[Path]) -> str:
    h = hashlib.sha1()
    try:
        for p in files:
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _hist_current_files(d: Path, idx: int, kind: str) -> list[Path]:
    """当前生效的素材：首帧 img-N.png / 尾帧 img-N-end.png / 镜头 video-N.mp4 及其分段。"""
    if kind == "image":
        p = d / f"img-{idx}.png"
        return [p] if p.is_file() else []
    if kind == "endframe":
        p = d / f"img-{idx}-end.png"
        return [p] if p.is_file() else []
    if kind == "video":
        return _shot_parts(d, idx)
    return []


def _hist_archive(d: Path, idx: int, kind: str, source: str = "regen",
                  prompt: str | None = None) -> dict | None:
    """把当前生效素材复制进 history/ 并登记一条历史；与最新一条内容相同则跳过。"""
    cur = _hist_current_files(d, idx, kind)
    if not cur:
        return None
    sha = _hist_sha(cur)
    if not sha:
        return None
    items = _hist_load(d)
    same = [x for x in items if x.get("idx") == idx and x.get("kind") == kind]
    if same and same[-1].get("sha") == sha:
        return None
    meta = _load_meta(d)
    hdir = _hist_dir(d)
    eid = uuid.uuid4().hex[:10]
    stored: list[str] = []
    for i, p in enumerate(cur):
        tail = f"-p{i + 1}" if (kind == "video" and i > 0) else ""
        name = f"{kind}-{idx}-{eid}{tail}{p.suffix}"
        shutil.copy2(p, hdir / name)
        stored.append(name)
    info: dict = {"id": eid, "idx": idx, "kind": kind, "files": stored, "sha": sha,
                  "t": int(time.time()), "source": source, "prompt": "", "image_mode": "",
                  "ref_applied": None, "duration": None}
    if prompt is not None:
        info["prompt"] = str(prompt)[:200]
    elif kind == "image":
        info["prompt"] = str((meta.get("last_image_prompt") or {}).get(str(idx), ""))[:200]
    elif kind == "endframe":
        info["prompt"] = str((meta.get("last_endframe_prompt") or {}).get(str(idx), ""))[:200]
    elif kind == "video":
        info["prompt"] = str((meta.get("last_motion_prompt") or {}).get(str(idx), ""))[:200]
    if kind == "image":
        info["image_mode"] = str((meta.get("image_mode") or {}).get(str(idx), ""))[:20]
        vs = (meta.get("variants") or {}).get(str(idx)) or []
        pk = int((meta.get("picked") or {}).get(str(idx), 0) or 0)
        v = next((x for x in vs if int(x.get("k", -1)) == pk), None)
        if v:
            info["ref_applied"] = bool(v.get("applied")) if v.get("mode") == "ref" else False
    if kind == "video":
        info["duration"] = (meta.get("video") or {}).get(str(idx))
    items.append(info)
    same = [x for x in items if x.get("idx") == idx and x.get("kind") == kind]
    if len(same) > HISTORY_MAX:
        drop = same[:-HISTORY_MAX]
        drop_ids = {x.get("id") for x in drop}
        for x in drop:
            for n in x.get("files") or []:
                (hdir / n).unlink(missing_ok=True)
        items = [x for x in items if x.get("id") not in drop_ids]
    _hist_save(d, items)
    return info


def _hist_public(d: Path, idx: int | None = None) -> list[dict]:
    items = _hist_load(d)
    hdir = _hist_dir(d)
    cur_sha: dict[tuple, str] = {}
    out: list[dict] = []
    for pos, x in enumerate(items):
        if idx is not None and x.get("idx") != idx:
            continue
        kind = x.get("kind")
        files = [n for n in (x.get("files") or []) if (hdir / n).is_file()]
        if not files:
            continue
        key = (x.get("idx"), kind)
        if key not in cur_sha:
            cf = _hist_current_files(d, x.get("idx"), kind)
            cur_sha[key] = _hist_sha(cf) if cf else ""
        out.append({
            "id": x.get("id"), "index": x.get("idx"), "kind": kind,
            "kind_label": _HIST_KIND_LABEL.get(kind, kind),
            "source": x.get("source", ""),
            "source_label": _HIST_SOURCE_LABEL.get(x.get("source", ""), x.get("source", "")),
            "t": x.get("t", 0), "prompt": x.get("prompt", ""),
            "image_mode": x.get("image_mode", ""), "ref_applied": x.get("ref_applied"),
            "duration": x.get("duration"),
            "current": bool(cur_sha[key]) and x.get("sha") == cur_sha[key],
            "url": f"/api/history/{d.name}/{files[0]}",
            "files": [f"/api/history/{d.name}/{n}" for n in files],
            "_pos": pos,
        })
    # 同一秒内多次归档时 t 相同：用写入顺序兜底，保证最新一版排最前
    out.sort(key=lambda z: (z.get("t") or 0, z.get("_pos", 0)), reverse=True)
    for z in out:
        z.pop("_pos", None)
    return out


def _scan_assets(d: Path) -> dict:
    """扫描会话目录，返回每一幕已有的画面 / 候选 / 配音 / 镜头 / 成片。

    不依赖内存表：进程重启、换浏览器回来都能看到已有素材。
    """
    sid = d.name
    meta = _load_meta(d)
    out: dict = {"images": {}, "candidates": {}, "audios": {}, "videos": {}, "final": None,
                 "picked": meta.get("picked", {}), "endframes": {}, "refs": {},
                 "parts": {}, "variants": meta.get("variants", {}),
                 "image_mode": meta.get("image_mode", {}),
                 "variant_note": meta.get("variant_note", {}),
                 "meta": {"order": meta.get("order") or [],
                          "scene": meta.get("scene") or {},
                          "final_meta": meta.get("final_meta"),
                          "bgm": meta.get("bgm"), "topic": meta.get("topic", ""),
                          "created_at": meta.get("created_at")}}

    def item(p: Path, extra: dict | None = None) -> dict:
        base = {"name": p.name, "url": f"/api/asset/{sid}/{p.name}",
                "size": p.stat().st_size, "t": int(p.stat().st_mtime)}
        if extra:
            base.update(extra)
        return base

    for p in d.glob("img-*.png"):
        m = re.fullmatch(r"img-(\d+)(-c(\d+))?(-end)?\.png", p.name)
        if not m:
            continue
        idx = int(m.group(1))
        if m.group(4):
            out["endframes"][str(idx)] = item(p)
        elif m.group(3) is not None:
            out["candidates"].setdefault(str(idx), []).append(item(p, {"k": int(m.group(3))}))
        else:
            out["images"][str(idx)] = item(p)
    for k in out["candidates"]:
        out["candidates"][k].sort(key=lambda x: x["k"])

    if (d / "ref.png").is_file():
        out["refs"]["main"] = item(d / "ref.png")
    for p in d.glob("ref-s*.png"):
        m = re.fullmatch(r"ref-s(\d+)\.png", p.name)
        if m:
            out["refs"]["s" + m.group(1)] = item(p)
    if (d / "bgm.mp3").is_file():
        out["bgm"] = item(d / "bgm.mp3")

    for p in d.glob("audio-*.mp3"):
        m = re.fullmatch(r"audio-(\d+)\.mp3", p.name)
        if m:
            out["audios"][m.group(1)] = item(p, {"duration": meta.get("audio", {}).get(m.group(1))})

    for k in {*[p.stem.replace("video-", "").split("-")[0] for p in d.glob("video-*.mp4")]}:
        try:
            idx = int(k)
        except ValueError:
            continue
        parts = _shot_parts(d, idx)
        if not parts:
            continue
        out["videos"][str(idx)] = item(parts[0], {"duration": meta.get("video", {}).get(str(idx)),
                                                  "parts": len(parts)})
        if len(parts) > 1:
            out["parts"][str(idx)] = [item(p) for p in parts]

    final = d / "final.mp4"
    if final.is_file():
        out["final"] = item(final)
    clean = d / "final-clean.mp4"
    if clean.is_file():
        out["final_clean"] = item(clean)
    srt = d / "subs.srt"
    if srt.is_file():
        out["srt"] = item(srt)
    return out


def _video_url(sid: str, meta: dict, parts: list[Path]) -> str:
    """预览地址带上分段数与版本，前端据此判断是否需要刷新播放器。"""
    name = parts[0].name if parts else "video-1.mp4"
    return f"/api/asset/{sid}/{name}?p={len(parts)}&v={int(meta.get('video_ts') or 0)}"


# ---------------------------------------------------------------- 资产库（生成图沉淀）
# 文生图/抽卡/尾帧/画布出图的产物统一复制一份到 WORK_ROOT/_assets，按 X-Owner-Id 隔离
# （线上传当前登录账号 uid，本机开发为 local）。生成接口自动入库，前端可关掉自动存入。
LIB_DIR = WORK_ROOT / "_assets"
LIB_INDEX = LIB_DIR / "index.json"
LIB_MAX_PER_OWNER = 300
LIB_CATEGORIES = {"image": "分镜首帧", "card": "抽卡候选", "endframe": "分镜尾帧",
                  "canvas": "画布出图", "upload": "手动上传",
                  "video": "分镜镜头", "extend": "延长镜头", "canvas_video": "画布视频",
                  "audio": "旁白配音", "final": "成片"}
# 每类资产允许的扩展名：入库时按后缀判断媒体类型，列表按「图片/视频/音频」筛选
LIB_MEDIA_EXTS = {"image": (".png", ".jpg", ".jpeg", ".webp"),
                  "video": (".mp4", ".webm", ".mov"),
                  "audio": (".mp3", ".wav", ".m4a")}
LIB_EXT_MEDIA = {ext: m for m, exts in LIB_MEDIA_EXTS.items() for ext in exts}
LIB_MEDIA_LABEL = {"image": "图片", "video": "视频", "audio": "音频"}
_lib_lock = threading.Lock()


def _lib_media_of(p: Path) -> str:
    return LIB_EXT_MEDIA.get(p.suffix.lower(), "image")


def _lib_category_of(p: Path) -> str:
    return {"video": "video", "audio": "audio"}.get(_lib_media_of(p), "image")


def _owner_id(request: Request) -> str:
    owner = _OWNER_CTX.get()
    if owner:
        return owner
    if auth.mode() == "dev":
        raw = (request.headers.get("x-owner-id") or "local").strip()
        return _sanitize_owner(raw)
    raise HTTPException(401, "请先登录后再操作")


def _owned_dirs(owner: str) -> list[Path]:
    out = []
    try:
        for child in WORK_ROOT.iterdir():
            if child.is_dir() and not child.name.startswith("_") and _dir_owner_hint(child) == owner:
                out.append(child)
    except OSError:
        pass
    return out


def _dir_tree_bytes(d: Path) -> int:
    total = 0
    try:
        for p in d.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _owner_workspace_bytes(owner: str) -> int:
    total = sum(_dir_tree_bytes(d) for d in _owned_dirs(owner))
    try:
        total += sum(int(e.get("bytes") or 0) for e in _lib_read() if e.get("owner") == owner)
    except Exception:  # noqa: BLE001
        pass
    return total


def _ensure_disk_watermark() -> None:
    if limits.DISK_WATERMARK_MB <= 0:
        return
    if limits.disk_free_mb(WORK_ROOT) >= limits.DISK_WATERMARK_MB:
        return
    try:
        _prune_retention(force=True)
    except Exception:  # noqa: BLE001
        pass
    if limits.disk_free_mb(WORK_ROOT) < limits.DISK_WATERMARK_MB:
        raise HTTPException(503, "服务存储空间不足，请稍后再试")


def _check_owner_dir_quota(owner: str, kind: str) -> None:
    _ensure_disk_watermark()
    dirs = _owned_dirs(owner)
    if kind == "session":
        n = sum(1 for d in dirs if (d / "meta.json").is_file())
        if n >= limits.OWNER_SESSIONS_MAX:
            raise HTTPException(429, f"活跃会话数量已达上限（{limits.OWNER_SESSIONS_MAX}），请先清理旧会话")
    elif kind == "canvas":
        n = sum(1 for d in dirs if (d / "canvas.json").is_file() or (d / ".owner").is_file())
        if n >= limits.OWNER_CANVAS_MAX:
            raise HTTPException(429, f"活跃画布数量已达上限（{limits.OWNER_CANVAS_MAX}），请先清理旧画布")
    if _owner_workspace_bytes(owner) >= limits.OWNER_DISK_MB * 1024 * 1024:
        raise HTTPException(413, f"个人工作区空间已用完（上限 {limits.OWNER_DISK_MB}MB），请清理旧作品")


def _check_upload_quota(owner: str, nbytes: int) -> None:
    _ensure_disk_watermark()
    limit = limits.DAILY_UPLOAD_MB * 1024 * 1024
    if _QUOTAS.used(owner) + nbytes > limit:
        raise HTTPException(413, f"今日上传额度已用完（每日上限 {limits.DAILY_UPLOAD_MB}MB），请明天再试")
    if _owner_workspace_bytes(owner) + nbytes > limits.OWNER_DISK_MB * 1024 * 1024:
        raise HTTPException(413, f"个人工作区空间不足（上限 {limits.OWNER_DISK_MB}MB），请清理旧作品")


def _assert_job_queue_room() -> None:
    active = sum(1 for j in JOBS.values() if j.get("status") in ("queued", "running"))
    if active >= limits.VIDEO_QUEUE_MAX:
        raise HTTPException(429, f"任务队列已满（上限 {limits.VIDEO_QUEUE_MAX}），请稍后再试",
                            headers={"Retry-After": "5"})


def _record_upload(owner: str, nbytes: int) -> None:
    try:
        _QUOTAS.add(owner, nbytes)
    except Exception:  # noqa: BLE001
        logger.warning("上传额度记账失败", exc_info=True)


def _sniff_media(data: bytes) -> str:
    """按文件魔数识别真实媒体类型，防止伪装扩展名上传。"""
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "avi"
    if len(data) >= 3 and data[:3] == b"ID3":
        return "mp3"
    if len(data) >= 4 and data[:4] == b"OggS":
        return "ogg"
    if len(data) >= 4 and data[:4] == b"fLaC":
        return "flac"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        brand = data[8:12].lower() if len(data) >= 12 else b""
        if brand.startswith(b"m4a"):
            return "m4a"
        if brand in (b"qt  ", b"moov", b"wide"):
            return "mov"
        return "mp4"
    if len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if len(data) >= 4 and data[:4] in (b"\x00\x00\x01\x00", b"\x00\x00\x01\xba"):
        return "mpg"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return "mp3"
    return ""


_MEDIA_KIND_BY_SNIFF = {
    "png": "image", "jpg": "image", "webp": "image",
    "wav": "audio", "mp3": "audio", "ogg": "audio", "m4a": "audio", "flac": "audio", "aac": "audio",
    "mp4": "video", "mov": "video", "webm": "video", "avi": "video", "mpg": "video",
}


async def _read_limited(file: UploadFile, limit: int, too_big: str) -> bytes:
    """分块读取上传文件并在超限时立刻中断，避免先把超大文件整包读进内存。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(400, too_big)
        chunks.append(chunk)
    return b"".join(chunks)


def _lib_autosave(request: Request) -> bool:
    return (request.headers.get("x-lib-autosave") or "1").strip() != "0"


# ---------------------------------------------------------------- 资产库存储：SQLite 主库 + index.json 镜像
# 多请求并发写时 JSON 容易互相覆盖；改用 SQLite（WAL）存元数据，文件仍放同目录，
# 同时把快照镜像写回 index.json，兼容旧脚本/备份排查。
LIB_DB = LIB_DIR / "library.db"
_LIB_COLS = ("id", "owner", "file", "origin", "media", "prompt", "label", "category",
             "source", "engine", "model", "ratio", "session_id", "scene_index",
             "created_at", "bytes", "favorite")
_LIB_DDL = """CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, file TEXT NOT NULL, origin TEXT DEFAULT '',
    media TEXT DEFAULT 'image', prompt TEXT DEFAULT '', label TEXT DEFAULT '',
    category TEXT DEFAULT 'image', source TEXT DEFAULT '', engine TEXT DEFAULT '',
    model TEXT DEFAULT '', ratio TEXT DEFAULT '', session_id TEXT DEFAULT '',
    scene_index INTEGER, created_at REAL DEFAULT 0, bytes INTEGER DEFAULT 0,
    favorite INTEGER DEFAULT 0)"""
_lib_init_lock = threading.Lock()
_lib_ready = False


def _lib_db() -> sqlite3.Connection:
    LIB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(LIB_DB), timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:  # noqa: BLE001
        pass
    conn.execute(_LIB_DDL)
    return conn


def _lib_row(e: dict) -> dict:
    row = {k: e.get(k) for k in _LIB_COLS}
    row["favorite"] = 1 if e.get("favorite") else 0
    row["id"] = row.get("id") or ("as-" + uuid.uuid4().hex[:12])
    row["owner"] = row.get("owner") or "local"
    row["file"] = row.get("file") or ""
    for k in ("origin", "media", "prompt", "label", "category", "source", "engine", "model",
              "ratio", "session_id"):
        row[k] = row.get(k) or ""
    row["media"] = row["media"] or "image"
    row["category"] = row["category"] or "image"
    row["scene_index"] = int(row["scene_index"]) if str(row.get("scene_index") or "").strip().isdigit() else None
    try:
        row["created_at"] = float(row.get("created_at") or 0)
    except (TypeError, ValueError):
        row["created_at"] = 0.0
    try:
        row["bytes"] = int(row.get("bytes") or 0)
    except (TypeError, ValueError):
        row["bytes"] = 0
    return row


def _lib_db_insert(conn: sqlite3.Connection, e: dict) -> None:
    row = _lib_row(e)
    conn.execute(
        "INSERT OR REPLACE INTO assets (" + ",".join(_LIB_COLS) + ") VALUES (" +
        ",".join("?" for _ in _LIB_COLS) + ")", [row.get(k) for k in _LIB_COLS])


def _lib_ensure() -> None:
    """首次使用时建库；已有旧 index.json 时自动迁移进 SQLite。"""
    global _lib_ready
    if _lib_ready:
        return
    with _lib_init_lock:
        if _lib_ready:
            return
        conn = _lib_db()
        try:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"]
            if cnt == 0 and LIB_INDEX.is_file():
                try:
                    data = json.loads(LIB_INDEX.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    data = []
                with conn:
                    for e in (data if isinstance(data, list) else []):
                        if isinstance(e, dict) and e.get("id"):
                            _lib_db_insert(conn, e)
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_owner ON assets(owner, created_at)")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_assets_origin "
                             "ON assets(owner, origin) WHERE origin != ''")
            except Exception:  # noqa: BLE001
                pass
        finally:
            conn.close()
        _lib_ready = True


def _lib_read() -> list[dict]:
    _lib_ensure()
    try:
        conn = _lib_db()
        try:
            rows = conn.execute("SELECT * FROM assets ORDER BY created_at ASC").fetchall()
        finally:
            conn.close()
        out: list[dict] = []
        for r in rows:
            e = dict(r)
            e["favorite"] = bool(e.get("favorite"))
            out.append(e)
        return out
    except Exception:  # noqa: BLE001
        logger.warning("读取资产库 SQLite 失败，尝试读取 index.json 镜像", exc_info=True)
        if not LIB_INDEX.is_file():
            return []
        try:
            data = json.loads(LIB_INDEX.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            logger.warning("资产库索引损坏，已按空库处理")
            return []


def _lib_write(items: list[dict]) -> None:
    """整表写回 SQLite（事务），并同步写 index.json 镜像，保证外部工具/旧脚本仍可读。"""
    _lib_ensure()
    rows = [_lib_row(e) for e in items if isinstance(e, dict) and e.get("id")]
    seen: set[tuple[str, str]] = set()
    uniq: list[dict] = []
    for r in rows:
        key = (r["owner"], r["origin"])
        if r["origin"] and key in seen:
            continue
        if r["origin"]:
            seen.add(key)
        uniq.append(r)
    rows = uniq
    conn = _lib_db()
    try:
        with conn:
            conn.execute("DELETE FROM assets")
            conn.executemany(
                "INSERT INTO assets (" + ",".join(_LIB_COLS) + ") VALUES (" +
                ",".join("?" for _ in _LIB_COLS) + ")",
                [[r.get(k) for k in _LIB_COLS] for r in rows])
    finally:
        conn.close()
    try:
        LIB_DIR.mkdir(parents=True, exist_ok=True)
        tmp = LIB_INDEX.with_name(".index.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        tmp.replace(LIB_INDEX)
    except Exception:  # noqa: BLE001
        logger.warning("写入 index.json 镜像失败（SQLite 已保存）", exc_info=True)


def _lib_public(e: dict) -> dict:
    cat = e.get("category") or "image"
    media = e.get("media") or _lib_media_of(Path(e.get("file") or "x.png"))
    return {
        "id": e.get("id"), "url": f"/api/library/file/{e.get('id')}",
        "media": media, "media_name": LIB_MEDIA_LABEL.get(media, "图片"),
        "prompt": e.get("prompt") or "", "label": e.get("label") or "",
        "category": cat, "category_name": LIB_CATEGORIES.get(cat, "图片"),
        "source": e.get("source") or "创作台",
        "engine": e.get("engine") or "", "model": e.get("model") or "",
        "ratio": e.get("ratio") or "", "session_id": e.get("session_id") or "",
        "scene_index": e.get("scene_index"),
        "created_at": e.get("created_at") or 0, "bytes": e.get("bytes") or 0,
        "favorite": bool(e.get("favorite")),
    }


def _lib_origin(d: Path, p: Path) -> str:
    """来源指纹：同一文件被重新生成覆盖（mtime 变化）时视为新图，可重复入库。"""
    try:
        ns = p.stat().st_mtime_ns
    except OSError:
        ns = 0
    return f"{d.name}/{p.name}@{ns}"


def _lib_add_owner(src: Path, owner: str, *, prompt: str = "", category: str = "image",
                   label: str = "", source: str = "创作台", engine: str = "", model: str = "",
                   ratio: str = "", session_id: str = "", scene_index: int | None = None,
                   origin: str = "", media: str = "") -> dict | None:
    if not src.is_file():
        return None
    owner = re.sub(r"[^A-Za-z0-9_-]", "", owner or "local")[:64] or "local"
    origin = origin or _lib_origin(src.parent, src)
    ext = src.suffix.lower()
    media = media if media in LIB_MEDIA_EXTS else _lib_media_of(src)
    if ext not in LIB_MEDIA_EXTS["image"] + LIB_MEDIA_EXTS["video"] + LIB_MEDIA_EXTS["audio"]:
        ext = ".png"
    with _lib_lock:
        items = _lib_read()
        for e in items:
            if e.get("owner") == owner and origin and e.get("origin") == origin:
                return _lib_public(e)
        LIB_DIR.mkdir(parents=True, exist_ok=True)
        aid = "as-" + uuid.uuid4().hex[:12]
        name = aid + ext
        try:
            shutil.copyfile(src, LIB_DIR / name)
        except Exception:  # noqa: BLE001
            logger.warning("资产库复制文件失败：%s", src, exc_info=True)
            return None
        entry = {
            "id": aid, "owner": owner, "file": name, "origin": origin, "media": media,
            "prompt": (prompt or "").strip()[:600], "label": (label or "").strip()[:40],
            "category": category if category in LIB_CATEGORIES else "image",
            "source": source, "engine": engine, "model": model, "ratio": ratio,
            "session_id": session_id, "scene_index": scene_index,
            "created_at": time.time(), "bytes": (LIB_DIR / name).stat().st_size,
            "favorite": False,
        }
        items.append(entry)
        mine = [e for e in items if e.get("owner") == owner]
        if len(mine) > LIB_MAX_PER_OWNER:
            # 超出上限时清理最旧的未收藏项，收藏的保留
            drop = sorted([e for e in mine if not e.get("favorite")],
                          key=lambda e: e.get("created_at") or 0)[:len(mine) - LIB_MAX_PER_OWNER]
            drop_ids = {e["id"] for e in drop}
            for e in drop:
                try:
                    (LIB_DIR / Path(e.get("file", "")).name).unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass
            items = [e for e in items if e.get("id") not in drop_ids]
        _lib_write(items)
        return _lib_public(entry)


def _lib_add(src: Path, request: Request, **kw) -> dict | None:
    return _lib_add_owner(src, _owner_id(request), **kw)


def _lib_find(request: Request, aid: str) -> dict | None:
    owner = _owner_id(request)
    for e in _lib_read():
        if e.get("id") == aid and e.get("owner") == owner:
            return e
    return None


def _lib_source_dir(session_id: str) -> Path | None:
    if not session_id or not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", session_id):
        return None
    d = WORK_ROOT / session_id
    return d if d.is_dir() else None


def _lib_save_generated(d: Path, request: Request, file_path: Path, *, prompt: str,
                        category: str, label: str, engine: str = "", model: str = "",
                        ratio: str = "", scene_index: int | None = None,
                        source: str = "创作台", media: str = "") -> None:
    """生成接口的自动入库钩子：失败只记日志，绝不影响出图响应。"""
    _lib_save_job(d, _owner_id(request), _lib_autosave(request), file_path, prompt=prompt,
                  category=category, label=label, engine=engine, model=model, ratio=ratio,
                  scene_index=scene_index, source=source, media=media)


def _lib_save_job(d: Path, owner: str | None, autosave: bool, file_path: Path, *, prompt: str,
                  category: str, label: str, engine: str = "", model: str = "",
                  ratio: str = "", scene_index: int | None = None,
                  source: str = "创作台", media: str = "") -> None:
    """后台任务（视频/延长）没有 Request，用提交任务时记下的 owner/autosave 入库。"""
    if not autosave or not owner:
        return
    try:
        _lib_add_owner(file_path, owner, prompt=prompt, category=category, label=label,
                       source=source, engine=engine, model=model, ratio=ratio,
                       session_id=d.name, scene_index=scene_index,
                       origin=_lib_origin(d, file_path), media=media)
    except Exception:  # noqa: BLE001
        logger.warning("资产库自动入库失败", exc_info=True)


@app.post("/api/session")
async def create_session(req: SessionIn, request: Request):
    _prune_retention()
    owner = _owner_id(request)
    _check_owner_dir_quota(owner, "session")
    sid = uuid.uuid4().hex[:12]
    d = WORK_ROOT / sid
    d.mkdir(parents=True, exist_ok=True)
    meta = {"topic": req.topic[:120], "style": req.style, "ratio": req.ratio,
            "owner": owner,
            "created_at": int(time.time()), "order": [], "picked": {}, "audio": {},
            "video": {}, "scene": {}, "parts": {}}
    _save_meta(d, meta)
    SESSIONS[sid] = {"created_at": int(time.time()), "topic": req.topic[:120], "ratio": req.ratio}
    return {"session_id": sid}


@app.get("/api/session/{sid}")
async def get_session(sid: str):
    d = _session_dir(sid)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    jobs = [{"job_id": k, **v} for k, v in JOBS.items() if v.get("session_id") == sid]
    return {"session_id": sid, **_scan_assets(d), "jobs": jobs}


@app.get("/api/session/{sid}/qc")
async def session_qc(sid: str):
    """成片质检：逐幕检查黑屏/长时间静止/配音无声/音画时长/角色参考图，给出评分与修复动作。"""
    d = _session_dir(sid)
    if not d or not d.is_dir():
        raise HTTPException(404, "会话不存在或已过期")
    meta = _load_meta(d)
    scan = _scan_assets(d)
    try:
        return await asyncio.to_thread(qc.analyze_session, d, meta, scan, meta.get("scene") or {})
    except Exception as exc:  # noqa: BLE001
        logger.exception("质检失败 %s", sid)
        raise HTTPException(500, f"质检分析失败：{exc}")


@app.post("/api/session/{sid}/scene")
async def save_scene(sid: str, req: Request):
    """把逐幕参数写进 meta：换浏览器回来时，提示词/运镜/种子都还在。"""
    d = _session_dir(sid)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    body = await req.json()
    meta = _load_meta(d)
    scene = meta.get("scene") or {}
    for k, v in (body.get("scene") or {}).items():
        scene[str(k)] = v
    meta["scene"] = scene
    if body.get("order"):
        meta["order"] = [int(x) for x in body["order"]]
    if body.get("topic"):
        meta["topic"] = str(body["topic"])[:120]
    _save_meta(d, meta)
    return {"ok": True}


def _need_key(raw: str) -> str:
    """没填密钥不再报错：会走本地免费引擎。填了就校验格式。"""
    key = normalize_api_key(raw)
    if key and not is_valid_api_key(key):
        raise HTTPException(400, "媒体密钥格式不正确，应以 pk 或 sk 开头")
    return key


def _shot_cfg(key: str, req: ShotIn, **kw) -> PipelineConfig:
    model = (req.model or "").strip()
    img = (req.image_model or "").strip() or model
    vid = (req.video_model or "").strip() or model
    tts = (req.tts_model or "").strip() or model
    return PipelineConfig(topic="", style=req.style, ratio=req.ratio, api_key=key,
                          image_model=kw.get("image_model") or img or pipeline.IMAGE_MODEL,
                          video_model=kw.get("video_model") or vid or pipeline.VIDEO_MODEL,
                          tts_model=kw.get("tts_model") or tts or pipeline.TTS_MODEL,
                          voice=req.voice or pipeline.TTS_VOICE,
                          resolution=req.resolution or pipeline.VIDEO_RESOLUTION,
                          subtitle="zh", style_prefix=req.style_prefix,
                          cast=cast_map(req.cast))


def _resolve_ref(d: Path, name: str) -> Path | None:
    """把前端传来的参考图文件名（ref.png / ref-sN.png）解析成会话目录内真实存在的文件。"""
    base = Path(str(name or "")).name
    if not base or not re.fullmatch(r"ref(?:-s\d+)?\.(?:png|jpg|jpeg|webp)", base, re.I):
        return None
    p = d / base
    return p if p.is_file() else None


def _remember(d: Path, idx: int, **kw) -> dict:
    meta = _load_meta(d)
    for k, v in kw.items():
        if isinstance(v, dict):
            meta.setdefault(k, {}).update(v)
        else:
            meta[k] = v
    _save_meta(d, meta)
    return meta


_IMAGE_MODES = ("auto", "ref", "text", "both")


@app.post("/api/shot/image")
async def shot_image(req: ShotIn, request: Request):
    """生成一幕的首帧。prompts 多于 1 条时视为抽卡，每条约一张候选。

    image_mode:
      auto  — 有参考图就走图生图，没有就纯提示词（旧行为）；
      ref   — 强制参考图通道，没绑参考图则跳过该通道并提示；
      text  — 强制纯提示词通道；
      both  — 两路并行：前 n 张参考图候选 + 后 n 张纯提示词候选。
    """
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    prompts = [p.strip() for p in (req.prompts or [req.prompt]) if p and p.strip()][:4]
    if not prompts:
        raise HTTPException(400, "缺少画面提示词")
    mode = str(req.image_mode or "auto").strip().lower()
    if mode not in _IMAGE_MODES:
        raise HTTPException(400, "生图通道只支持 auto / ref / text / both")

    cfg = _shot_cfg(key, req)
    scene = pipeline.Scene(index=req.index, image_prompt=prompts[0][:1200],
                           negative_prompt=req.negative_prompt, seed=req.seed)
    ref = _resolve_ref(d, req.ref_image)
    variants: list[dict] = []
    note = ""
    _hist_archive(d, req.index, "image", source="regen")
    try:
        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
            if mode in ("auto", "text", "ref") and len(prompts) == 1:
                st: dict = {}
                use_ref = bool(ref) and mode in ("auto", "ref")
                # 单图重出：清掉上一轮抽卡/双通道残留的候选，避免过期文件继续被当候选
                for old in d.glob(f"img-{req.index}-c*.png"):
                    old.unlink(missing_ok=True)
                if mode == "ref" and not ref:
                    note = "未绑定参考图，参考图通道已跳过（本次按纯提示词出图）"
                await pipeline._fetch_image(client, cfg, pipeline._decorate(cfg, scene),
                                            d / f"img-{req.index}.png",
                                            negative_prompt=req.negative_prompt, seed=req.seed,
                                            ref=ref if use_ref else None, ref_meta=st)
                variants.append({"k": 0, "mode": "ref" if use_ref else "text",
                                 "skipped": mode == "ref" and not ref, **st})
                _remember(d, req.index, picked={str(req.index): 0})
            else:
                # 抽卡或双通道：候选统一落 img-N-cK.png，两条通道用不同编号避免互相覆盖
                for old in d.glob(f"img-{req.index}-c*.png"):
                    old.unlink(missing_ok=True)
                branches: list[tuple[str, Path | None, int]] = []
                if mode == "both":
                    if ref:
                        branches.append(("ref", ref, 0))
                    else:
                        note = "未绑定参考图，双通道对比只生成纯提示词候选"
                    branches.append(("text", None, len(prompts)))
                elif mode == "ref" and not ref:
                    note = "未绑定参考图，参考图通道已跳过（本次按纯提示词出图）"
                    branches.append(("text", None, 0))
                else:
                    use_ref = bool(ref) and mode in ("auto", "ref")
                    branches.append(("ref" if use_ref else "text", ref if use_ref else None, 0))
                for label, branch_ref, offset in branches:
                    states: list[dict] = []
                    await pipeline.gen_image_candidates(
                        client, cfg, scene, prompts, d, ref=branch_ref,
                        ref_meta=states, k_offset=offset)
                    for i, st in enumerate(states):
                        variants.append({"k": offset + i, "mode": label,
                                         "skipped": False, **st})
                variants.sort(key=lambda x: x["k"])
                outs = sorted(d.glob(f"img-{req.index}-c*.png"),
                              key=lambda p: int(re.search(r"-c(\d+)\.png$", p.name).group(1)))
                for old in d.glob(f"img-{req.index}.png"):
                    old.unlink(missing_ok=True)
                if outs:
                    shutil.copy2(outs[0], d / f"img-{req.index}.png")
                _remember(d, req.index, picked={str(req.index): 0})
    except PipelineError as exc:
        raise HTTPException(400, str(exc))

    _remember(d, req.index, variants={str(req.index): variants},
              image_mode={str(req.index): mode}, variant_note={str(req.index): note},
              last_image_prompt={str(req.index): prompts[0][:200]})
    info = _scan_assets(d)
    eng, mdl = pipeline.engine_of(cfg, "image"), cfg.image_model
    main = info["images"].get(str(req.index))
    if main:
        _lib_save_generated(d, request, d / main["name"], prompt=prompts[0], category="image",
                            label="分镜首帧", engine=eng, model=mdl, ratio=cfg.ratio,
                            scene_index=req.index)
    for c in info["candidates"].get(str(req.index), []):
        k = int(c.get("k") or 0)
        v = next((x for x in variants if x.get("k") == k), {})
        label = "参考图候选" if v.get("mode") == "ref" else "纯提示词候选"
        _lib_save_generated(d, request, d / c["name"],
                            prompt=prompts[k] if k < len(prompts) else prompts[0],
                            category="card", label=f"{label} {k + 1}", engine=eng,
                            model=mdl, ratio=cfg.ratio, scene_index=req.index)
    return {"ok": True, "index": req.index,
            "engine": eng, "model": mdl,
            "ref": ref.name if ref else "",
            "image_mode": mode, "variants": variants, "note": note,
            "image": main,
            "candidates": info["candidates"].get(str(req.index), []),
            "prompts": prompts}


@app.post("/api/shot/endframe")
async def shot_endframe(req: ShotIn, request: Request):
    """生成尾帧：首尾帧模式能让镜头的落点可控，不再是随机漂移。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "缺少尾帧提示词")
    cfg = _shot_cfg(key, req)
    scene = pipeline.Scene(index=req.index, image_prompt=prompt[:1200],
                           negative_prompt=req.negative_prompt, seed=req.seed)
    ref = _resolve_ref(d, req.ref_image)
    _hist_archive(d, req.index, "endframe", source="regen")
    try:
        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
            await pipeline._fetch_image(client, cfg, pipeline._decorate(cfg, scene),
                                        d / f"img-{req.index}-end.png",
                                        negative_prompt=req.negative_prompt, seed=req.seed,
                                        ref=ref)
    except PipelineError as exc:
        raise HTTPException(400, str(exc))
    _remember(d, req.index, last_endframe_prompt={str(req.index): prompt[:200]})
    info = _scan_assets(d)
    eng, mdl = pipeline.engine_of(cfg, "image"), cfg.image_model
    _lib_save_generated(d, request, d / f"img-{req.index}-end.png", prompt=prompt,
                        category="endframe", label="分镜尾帧", engine=eng, model=mdl,
                        ratio=cfg.ratio, scene_index=req.index)
    return {"ok": True, "index": req.index,
            "engine": eng, "model": mdl,
            "endframe": info["endframes"].get(str(req.index))}


@app.post("/api/shot/audio")
async def shot_audio(req: ShotIn, request: Request):
    """合成一幕的旁白，并回传实测时长（字幕与补帧都要按它对齐）。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(400, "这一幕还没有旁白文案")

    cfg = _shot_cfg(key, req)
    scene = pipeline.Scene(index=req.index, narration=text[:300], image_prompt="x",
                           motion_prompt="x", voice=req.voice, speed=req.speed)
    try:
        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
            await pipeline.gen_audio(client, cfg, [scene], d, _noop)
    except PipelineError as exc:
        raise HTTPException(400, str(exc))
    if not (d / f"audio-{req.index}.mp3").is_file():
        raise HTTPException(502, "配音接口返回成功，但没有拿到音频文件")

    _remember(d, req.index, audio={str(req.index): round(scene.duration, 3)})
    _lib_save_generated(d, request, d / f"audio-{req.index}.mp3", prompt=text[:200],
                        category="audio", label=f"第 {req.index} 幕配音",
                        engine=pipeline.engine_of(cfg, "audio"), model=cfg.tts_model,
                        scene_index=req.index, media="audio")
    info = _scan_assets(d)
    return {"ok": True, "index": req.index, "duration": round(scene.duration, 3),
            "engine": pipeline.engine_of(cfg, "audio"), "model": cfg.tts_model,
            "audio": info["audios"].get(str(req.index))}


def _build_scene(d: Path, req: ShotIn) -> pipeline.Scene:
    meta = _load_meta(d)
    img = d / f"img-{req.index}.png"
    if not img.is_file():
        raise HTTPException(409, "请先生成这一幕的画面，再用它当首帧")
    end = None
    if req.end_image:
        cand = d / Path(req.end_image).name
        if cand.is_file():
            end = cand
    elif (d / f"img-{req.index}-end.png").is_file():
        end = d / f"img-{req.index}-end.png"
    dur = float(req.duration or meta.get("audio", {}).get(str(req.index)) or 5)
    return pipeline.Scene(
        index=req.index, narration="", image_prompt="", motion_prompt=req.prompt,
        duration=max(1.0, min(12.0, dur)), image_path=img, end_image=end,
        negative_prompt=req.negative_prompt, seed=req.seed,
        camera=req.camera, motion=req.motion,
    )


@app.post("/api/shot/video")
async def shot_video(req: ShotIn, request: Request):
    """以本幕画面为首帧生成镜头。走异步任务 + 批量轮询。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    scene = _build_scene(d, req)
    cfg = _shot_cfg(key, req)
    _assert_job_queue_room()
    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {"status": "queued", "message": "已提交，等待并发位…", "index": req.index,
                    "session_id": req.session_id, "created_at": int(time.time()),
                    "url": None, "error": None, "duration": None, "kind": "video",
                    "engine": pipeline.engine_of(cfg, "video"), "model": cfg.video_model,
                    "owner": _owner_id(request), "autosave": _lib_autosave(request)}
    asyncio.create_task(_run_video_job(job_id, d, cfg, scene, "video"))
    _persist_jobs()
    return {"job_id": job_id, "status": "queued", "index": req.index,
            "engine": pipeline.engine_of(cfg, "video"), "model": cfg.video_model}


@app.post("/api/shot/extend")
async def shot_extend(req: ShotIn, request: Request):
    """视频延长：抽上一段的末帧当首帧，再续一段，接在同一幕后面。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    key = _need_key(req.api_key)
    parts = _shot_parts(d, req.index)
    if not parts:
        raise HTTPException(409, "这一幕还没有镜头，先出片再延长")
    tail = d / f"img-{req.index}-tail.png"
    try:
        media.last_frame(parts[-1], tail)
    except media.MediaError as exc:
        raise HTTPException(500, str(exc))
    scene = pipeline.Scene(index=req.index, narration="", image_prompt="", motion_prompt=req.prompt,
                           duration=max(1.0, min(12.0, float(req.duration or 5))),
                           image_path=tail, negative_prompt=req.negative_prompt, seed=req.seed,
                           camera=req.camera, motion=req.motion)
    cfg = _shot_cfg(key, req)
    _assert_job_queue_room()
    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {"status": "queued", "message": "已提交，等待并发位…", "index": req.index,
                    "session_id": req.session_id, "created_at": int(time.time()),
                    "url": None, "error": None, "duration": None, "kind": "extend",
                    "part": len(parts) + 1,
                    "owner": _owner_id(request), "autosave": _lib_autosave(request)}
    asyncio.create_task(_run_video_job(job_id, d, cfg, scene, "extend"))
    _persist_jobs()
    return {"job_id": job_id, "status": "queued", "index": req.index, "part": len(parts) + 1}


async def _run_video_job(job_id: str, d: Path, cfg: PipelineConfig, scene: pipeline.Scene,
                         kind: str) -> None:
    job = JOBS[job_id]
    try:
        async with VIDEO_GATE:
            # 重出 / 延长前先把当前镜头（含分段）留档，出问题可恢复
            await asyncio.to_thread(_hist_archive, d, scene.index, "video",
                                    "extend" if kind == "extend" else "regen")
            if kind == "extend":
                parts = _shot_parts(d, scene.index)
                dest = d / f"video-{scene.index}-p{len(parts) + 1}.mp4"
            else:
                dest = d / f"video-{scene.index}.mp4"
                for old in d.glob(f"video-{scene.index}-p*.mp4"):
                    old.unlink(missing_ok=True)
            if pipeline.use_free(cfg.api_key, cfg.video_model):
                job.update(status="running", message="本地免费引擎出片中…")
                prompt = pipeline.camera_hint(scene.camera, scene.motion, scene.motion_prompt or
                                              "slow cinematic camera move, subtle natural motion, consistent lighting")
                await pipeline.render_video_free(cfg, scene, dest, prompt,
                                                 lambda s, m: job.update(message=m))
            else:
                job.update(status="running", message="厂商排队中…")
                async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
                    prompt = pipeline.camera_hint(scene.camera, scene.motion, scene.motion_prompt or
                                                  "slow cinematic camera move, subtle natural motion, consistent lighting")
                    rid = await pipeline.submit_video(client, cfg, scene, prompt)
                    job["message"] = "已提交，等待厂商出片…"
                    remote = await pipeline.poll_video(client, cfg.api_key, rid, scene.index,
                                                       lambda s, m: job.update(message=m), 0, 1)
                    job["message"] = "正在下载成片…"
                    await pipeline.download_video(client, cfg, scene, remote, dest)

        parts = _shot_parts(d, scene.index)
        # 一幕可能有多段（延长），对外只报一个总长，前端时间轴与估算才对得上
        total = round(sum(media.duration_of(p, 0) for p in parts), 3) or round(scene.duration, 3)
        _remember(d, scene.index,
                  video={str(scene.index): total},
                  parts={str(scene.index): [p.name for p in parts]},
                  last_motion_prompt={str(scene.index): (scene.motion_prompt or "")[:200]},
                  video_ts=int(time.time()))
        meta = _load_meta(d)
        job.update(status="completed", message=("镜头已延长" if kind == "extend" else "镜头已生成"),
                   url=_video_url(d.name, meta, parts), duration=total,
                   parts=len(parts))
        logger.info("镜头任务 %s 完成（第 %s 幕，%s 段）", job_id, scene.index, len(parts))
        # 镜头自动存入资产库（后台任务没有 Request，用提交时记下的 owner/autosave）
        saved = dest if kind == "extend" else (parts[0] if parts else dest)
        _lib_save_job(d, job.get("owner"), bool(job.get("autosave")), saved,
                      prompt=(scene.motion_prompt or "")[:300],
                      category="extend" if kind == "extend" else "video",
                      label=f"第 {scene.index} 幕" + ("延长镜头" if kind == "extend" else "镜头"),
                      engine=pipeline.engine_of(cfg, "video"), model=cfg.video_model,
                      ratio=cfg.ratio, scene_index=scene.index, media="video")
    except PipelineError as exc:
        job.update(status="failed", error=str(exc), message="镜头生成失败")
        logger.warning("镜头任务 %s 失败：%s", job_id, exc)
    except asyncio.CancelledError:
        job.update(status="cancelled", message="已取消")
        raise
    except Exception as exc:  # noqa: BLE001
        job.update(status="failed", error=f"镜头生成出现未知错误：{exc}", message="镜头生成失败")
        logger.exception("镜头任务 %s 未预期异常", job_id)
    finally:
        _persist_jobs()


@app.get("/api/job/{job_id}")
async def job_status(job_id: str, request: Request):
    job = JOBS.get(job_id)
    if not job or (auth.mode() != "dev" and (job.get("owner") or "") != _owner_id(request)):
        return {"job_id": job_id, "status": "lost",
                "message": "任务已随服务重启中断，请重跑这一幕",
                "error": "服务重启导致任务中断"}
    return {"job_id": job_id, **job}


@app.get("/api/jobs")
async def jobs_batch(request: Request, ids: str = ""):
    """批量查询：一屏三个镜头同时跑时，前端只发一个请求。"""
    owner = _owner_id(request) if auth.mode() != "dev" else ""
    out = {}
    for jid in [x.strip() for x in ids.split(",") if x.strip()][:12]:
        job = JOBS.get(jid)
        if job and (auth.mode() == "dev" or (job.get("owner") or "") == owner):
            out[jid] = job
        else:
            out[jid] = {"status": "lost",
                        "message": "任务已随服务重启中断，请重跑这一幕",
                        "error": "服务重启导致任务中断"}
    return {"jobs": out}


@app.post("/api/shot/pick")
async def shot_pick(req: PickIn):
    """从抽卡候选里选定一张，作为这一幕的正式首帧。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    src = d / f"img-{req.index}-c{req.k}.png"
    if not src.is_file():
        raise HTTPException(404, "该候选不存在")
    cur = d / f"img-{req.index}.png"
    # 选中的就是当前首帧（重复点同一张）时不留历史，避免刷重复记录
    if cur.is_file() and _hist_sha([cur]) != _hist_sha([src]):
        _hist_archive(d, req.index, "image", source="pick")
    shutil.copy2(src, d / f"img-{req.index}.png")
    _remember(d, req.index, picked={str(req.index): req.k}, video_ts=int(time.time()))
    info = _scan_assets(d)
    return {"ok": True, "index": req.index, "image": info["images"].get(str(req.index))}


@app.get("/api/shot/history")
async def shot_history(session_id: str, index: int = 0):
    """历史版本列表：重出首帧 / 尾帧 / 镜头前会自动把上一版留档，按时间倒序返回。"""
    d = _session_dir(session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    return {"ok": True, "session_id": session_id, "index": index, "max": HISTORY_MAX,
            "items": _hist_public(d, index if index > 0 else None)}


@app.get("/api/history/{sid}/{name}")
async def history_file(sid: str, name: str):
    """历史版本文件回放（只允许读 history/ 目录下的文件）。"""
    d = _session_dir(sid)
    if not d:
        raise HTTPException(404, "会话不存在")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or ".." in name:
        raise HTTPException(400, "非法文件名")
    hd = (d / "history").resolve()
    p = (hd / name).resolve()
    if hd not in p.parents or not p.is_file():
        raise HTTPException(404, "文件不存在")
    if p.suffix.lower() not in _ASSET_EXTS:
        raise HTTPException(404, "文件不存在")
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".mp3": "audio/mpeg",
            ".mp4": "video/mp4"}.get(p.suffix.lower(), "application/octet-stream")
    return FileResponse(p, media_type=mime, headers={"Cache-Control": "no-store"})


@app.post("/api/shot/history/restore")
async def shot_history_restore(req: HistoryRestoreIn):
    """把某个历史版本恢复为当前生效素材；恢复前先把当前版本留档，便于反悔。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    items = _hist_load(d)
    ent = next((x for x in items if x.get("id") == req.id and x.get("idx") == req.index), None)
    if not ent:
        raise HTTPException(404, "历史版本不存在")
    hdir = _hist_dir(d)
    files = [hdir / n for n in (ent.get("files") or [])]
    if not files or any(not p.is_file() for p in files):
        raise HTTPException(404, "历史文件已缺失")
    kind = ent.get("kind")
    idx = req.index
    cur = _hist_current_files(d, idx, kind)
    if cur and _hist_sha(cur) != ent.get("sha"):
        _hist_archive(d, idx, kind, source="before-restore")
    if kind == "image":
        shutil.copyfile(files[0], d / f"img-{idx}.png")   # 不保留旧 mtime，前端据此刷新缓存
        _remember(d, idx, picked={str(idx): -1}, video_ts=int(time.time()))
    elif kind == "endframe":
        shutil.copyfile(files[0], d / f"img-{idx}-end.png")
    elif kind == "video":
        for old in list(d.glob(f"video-{idx}.mp4")) + list(d.glob(f"video-{idx}-p*.mp4")):
            old.unlink(missing_ok=True)
        names: list[str] = []
        for i, p in enumerate(files):
            dest = d / (f"video-{idx}.mp4" if i == 0 else f"video-{idx}-p{i + 1}.mp4")
            shutil.copyfile(p, dest)
            names.append(dest.name)
        dur = ent.get("duration")
        if not dur:
            try:
                dur = round(sum(media.duration_of(p, 0) for p in files), 3)
            except Exception:
                dur = 0
        _remember(d, idx, video={str(idx): dur}, parts={str(idx): names},
                  video_ts=int(time.time()))
    else:
        raise HTTPException(400, "该版本类型不支持恢复")
    info = _scan_assets(d)
    logger.info("会话 %s 第 %s 幕恢复历史版本 %s（%s）", d.name, idx, req.id, kind)
    return {"ok": True, "index": idx, "kind": kind, "id": req.id,
            "image": info["images"].get(str(idx)),
            "endframe": info["endframes"].get(str(idx)),
            "video": info["videos"].get(str(idx)),
            "parts": info["parts"].get(str(idx), []),
            "picked": info.get("picked", {})}


@app.post("/api/shot/order")
async def shot_order(req: OrderIn):
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    order = [int(x) for x in req.order][:24]
    _remember(d, 0, order=order)
    return {"ok": True, "order": order}


@app.post("/api/upload/{sid}")
async def upload(sid: str, request: Request, file: UploadFile = File(...),
                 kind: str = "ref", scene: int = 0):
    """上传参考图 / BGM。kind=ref 时 scene=0 为全局参考图，1..N 为分幕参考图（ref-sN.png）。"""
    d = _session_dir(sid)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    owner = _owner_id(request)
    kind = (kind or "ref").strip().lower()
    if kind not in ("ref", "bgm"):
        raise HTTPException(400, "kind 只支持 ref 或 bgm")
    if scene < 0 or scene > 24:
        raise HTTPException(400, "scene 必须在 0–24 之间")
    if kind == "bgm" and scene:
        raise HTTPException(400, "BGM 只支持会话级（scene=0）")
    data = await _read_limited(file, 12 * 1024 * 1024, "文件太大（上限 12MB）")
    if not data:
        raise HTTPException(400, "文件是空的")
    if kind == "ref":
        sniff = _sniff_media(data)
        if _MEDIA_KIND_BY_SNIFF.get(sniff) != "image":
            raise HTTPException(400, "参考图需为真实的 PNG / JPG / WebP 图片")
    _check_upload_quota(owner, len(data))
    if kind == "bgm":
        tmp = d / f".bgm-{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp.write_bytes(data)
            try:
                info = await asyncio.to_thread(media.probe, tmp)
            except media.MediaError:
                raise HTTPException(400, "BGM 文件无法解析为音频，请上传真实的 mp3/wav 等音频")
            if not info.get("has_audio") or float(info.get("duration") or 0) <= 0.05:
                raise HTTPException(400, "BGM 文件里没有可用的音频轨")
            dest = d / "bgm.mp3"
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    elif scene and 1 <= scene <= 24:
        dest = d / f"ref-s{scene}.png"
        dest.write_bytes(data)
    else:
        dest = d / "ref.png"
        dest.write_bytes(data)
    _record_upload(owner, len(data))
    if kind == "bgm":
        _remember(d, 0, bgm=dest.name)
    info = _scan_assets(d)
    if kind == "bgm":
        ref_out = info["bgm"]
    elif scene and 1 <= scene <= 24:
        ref_out = info["refs"].get(f"s{scene}") or {"name": dest.name, "url": f"/api/asset/{sid}/{dest.name}"}
    else:
        ref_out = info["refs"].get("main") or {"name": dest.name, "url": f"/api/asset/{sid}/{dest.name}"}
    return {"ok": True, "kind": kind, "scene": scene if kind != "bgm" else 0, "file": ref_out}


class RefClearIn(BaseModel):
    scene: int = 0


@app.post("/api/session/{sid}/ref/clear")
async def clear_ref(sid: str, req: RefClearIn):
    """取消参考图：scene=0 清全局，1..N 清对应分幕的独立参考图。"""
    d = _session_dir(sid)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    if req.scene and 1 <= req.scene <= 24:
        dest = d / f"ref-s{req.scene}.png"
    else:
        dest = d / "ref.png"
    dest.unlink(missing_ok=True)
    return {"ok": True, "scene": req.scene or 0}


@app.post("/api/compose")
async def compose_session(req: ComposeIn, request: Request):
    """把已生成的镜头与配音合成成片（不再调用任何付费接口）。"""
    d = _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "会话不存在或已过期")
    meta = _load_meta(d)
    order = meta.get("order") or []
    by_idx = {int(s.index or i + 1): s for i, s in enumerate(req.scenes)}
    seq = [i for i in order if i in by_idx] + [i for i in by_idx if i not in order]
    if not seq:
        seq = sorted(by_idx)

    clips: list[media.Clip] = []
    missing: list[int] = []
    for idx in seq:
        parts = _shot_parts(d, idx)
        if not parts:
            missing.append(idx)
            continue
        s = by_idx.get(idx)
        audio = d / f"audio-{idx}.mp3"
        for n, p in enumerate(parts):
            clips.append(media.Clip(
                video=p,
                audio=(audio if (n == 0 and audio.is_file()) else None),
                narration=((s.narration if s else "") if n == len(parts) - 1 else ""),
                duration=5.0, index=idx,
            ))
    if missing:
        raise HTTPException(409, "第 " + "、".join(str(x) for x in missing) + " 幕还没有镜头，请先生成")
    if not clips:
        raise HTTPException(400, "没有可合成的镜头")

    # P16 成片包装：片头标题卡 / 片尾落款卡作为独立片段插到首尾，时长/字幕/BGM 自动顺延
    intro_title = str(req.intro_title or "").strip()[:40]
    intro_sub = str(req.intro_subtitle or "").strip()[:60]
    outro_text = str(req.outro_text or "").strip()[:80]
    intro_sec, outro_sec = 2.2, 1.8
    tw, th = media._target_size(req.ratio, req.resolution)
    try:
        if intro_title or intro_sub:
            ip = media.title_card(d / "_intro.mp4", intro_title, intro_sub, tw, th, intro_sec, FONT, bg="0x0F1729")
            clips.insert(0, media.Clip(video=ip, audio=None, narration="", duration=intro_sec, index=0))
        if outro_text:
            op = media.title_card(d / "_outro.mp4", outro_text, "", tw, th, outro_sec, FONT, bg="0x0B1220")
            clips.append(media.Clip(video=op, audio=None, narration="", duration=outro_sec, index=len(clips) + 1))
    except media.MediaError as exc:
        raise HTTPException(500, str(exc))

    bgm = None
    if req.bgm:
        cand = d / Path(req.bgm).name
        if cand.is_file():
            bgm = cand
    elif (d / "bgm.mp3").is_file():
        bgm = d / "bgm.mp3"

    cfg = PipelineConfig(topic="", ratio=req.ratio, subtitle=req.subtitle, tone=req.tone,
                         api_key=normalize_api_key(req.api_key), resolution=req.resolution)
    # 每次合成用独立工作目录，结束后清理：并发合成不互相覆盖中间文件，也不污染会话目录
    wd = d / f"_compose_{uuid.uuid4().hex[:8]}"
    try:
        out = await asyncio.to_thread(
            media.compose, clips,
            media.ComposeOptions(
                ratio=req.ratio, resolution=req.resolution, subtitle=req.subtitle,
                subtitle_pos=req.subtitle_pos, subtitle_size=req.subtitle_size,
                subtitle_style=req.subtitle_style if req.subtitle_style in media.SUBTITLE_THEMES else "classic",
                label=req.label, transition=req.transition, fit_audio=req.fit_audio,
                bgm=bgm, bgm_volume=req.bgm_volume, crf=req.crf, clean_export=req.clean_export,
                duck=req.duck, voice_volume=req.voice_volume, subtitle_bi=req.subtitle_bi,
            ), wd, FONT)
        final = d / "final.mp4"
        shutil.copyfile(out["path"], final)
        out["path"] = str(final)
        srt_dst = d / "subs.srt"
        if out.get("srt") and Path(out["srt"]).is_file():
            shutil.copyfile(out["srt"], srt_dst)
            out["srt"] = str(srt_dst)
        else:
            srt_dst.unlink(missing_ok=True)
        # 保留纯文本 ASS 字幕稿，方便排查样式/手动二次编辑（中间文件仍随工作目录清理）
        ass_src = wd / "subs.ass"
        ass_dst = d / "subs.ass"
        if ass_src.is_file():
            shutil.copyfile(ass_src, ass_dst)
        else:
            ass_dst.unlink(missing_ok=True)
        clean_dst = d / "final-clean.mp4"
        if out.get("clean") and Path(out["clean"]).is_file():
            shutil.copyfile(out["clean"], clean_dst)
            out["clean"] = str(clean_dst)
        else:
            clean_dst.unlink(missing_ok=True)
            out["clean"] = None
    except media.MediaError as exc:
        raise HTTPException(500, str(exc))
    finally:
        shutil.rmtree(wd, ignore_errors=True)

    pkg_parts = []
    if intro_title or intro_sub:
        pkg_parts.append(f"片头 {intro_sec:g}s")
    if outro_text:
        pkg_parts.append(f"片尾 {outro_sec:g}s")
    note_out = out["note"] + ("；含" + "、".join(pkg_parts) if pkg_parts else "")
    _remember(d, 0, final_meta={
        "mode": out["mode"], "note": note_out, "duration": out["duration"],
        "size": out["size"], "width": out["width"], "height": out["height"],
        "ts": int(time.time()), "clean": bool(out.get("clean")),
    })
    _lib_save_generated(d, request, d / "final.mp4", prompt=(meta.get("topic") or "")[:200],
                        category="final", label="成片", engine="ffmpeg", model="",
                        ratio=req.ratio, media="video")
    return {"ok": True, "url": f"/api/asset/{d.name}/{Path(out['path']).name}",
            "clean_url": (f"/api/asset/{d.name}/{Path(out['clean']).name}" if out.get("clean") else None),
            "srt_url": f"/api/asset/{d.name}/subs.srt",
            "duration": out["duration"], "mode": out["mode"], "note": note_out,
            "size": out["size"], "size_text": _size_text(out["size"]),
            "scenes": len(seq), "clips": len(clips),
            "packaging": {"intro": bool(intro_title or intro_sub), "outro": bool(outro_text),
                          "intro_seconds": intro_sec if (intro_title or intro_sub) else 0,
                          "outro_seconds": outro_sec if outro_text else 0}}


def _size_text(n: int) -> str:
    n = int(n or 0)
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} KB"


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
    # 只放行素材类文件，meta.json / canvas.json / history/index.json 等内部文件不对外暴露
    if p.suffix.lower() not in _ASSET_EXTS:
        raise HTTPException(404, "文件不存在")
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".mp3": "audio/mpeg", ".wav": "audio/wav",
            ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
            ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
            ".srt": "text/plain; charset=utf-8"}.get(
        p.suffix.lower(), "application/octet-stream")
    if p.suffix.lower() == ".png":
        headers = {"Cache-Control": "no-store"}
    elif p.suffix.lower() == ".srt":
        headers = {"Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{name}"'}
    else:
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=600"}
    return FileResponse(p, media_type=mime, headers=headers)


# ---------------------------------------------------------------- 画布工作流（对标即梦画布）
# 每个画布一个工作目录 canvas-<id>，节点产物直接落盘，用 /api/asset 同一个路由回放。
class NodeRefIn(BaseModel):
    file: str = ""               # 画布目录内的参考图文件名
    role: str = "character"      # character | style | scene | pose
    weight: float = 0.8          # 0.2–1.0，越高越强调一致


class CanvasNodeIn(BaseModel):
    canvas_id: str = ""
    node_id: str = ""
    kind: str = "image"          # image | video | audio
    prompt: str = ""
    text: str = ""
    model: str = ""
    ratio: str = "16:9"
    resolution: str = "720p"
    duration: float = 5.0
    voice: str = ""
    camera: str = ""
    first: str = ""              # 首帧文件名（同画布目录内）
    last: str = ""               # 尾帧文件名
    ref: str = ""                # 参考图文件名（同画布目录内，兼容旧的单张）
    refs: list[NodeRefIn] = []   # 多图参考：每项含文件/用途/权重（最多 4 张）
    seed: int | None = None
    api_key: str = ""
    unique: bool = False         # 每次生成独立文件名，保留节点历史版本不互相覆盖
    speed: float = 1.0           # 配音语速（0.5–2.0）
    candidates: int = 1          # 一次生成多个候选（1–4）
    background: bool = False     # True = 异步任务，返回 job_id，可轮询/取消/落盘恢复


def _canvas_cfg(req: "CanvasNodeIn", key: str) -> PipelineConfig:
    model = (req.model or "").strip()
    return PipelineConfig(
        topic="", style="cinematic", ratio=req.ratio or "16:9", api_key=key,
        image_model=model or pipeline.IMAGE_MODEL,
        video_model=model or pipeline.VIDEO_MODEL,
        tts_model=model or pipeline.TTS_MODEL,
        voice=req.voice or pipeline.TTS_VOICE,
        resolution=req.resolution or "720p", subtitle="zh", style_prefix=False,
    )


def _node_name(req: "CanvasNodeIn", ext: str) -> str:
    nid = re.sub(r"[^A-Za-z0-9_-]", "", req.node_id or "")[:32] or uuid.uuid4().hex[:8]
    tail = ("-" + uuid.uuid4().hex[:6]) if req.unique else ""
    return f"node-{nid}{tail}.{ext}"


def _asset_url(dir_name: str, name: str) -> str:
    return f"/api/asset/{dir_name}/{name}?v={int(time.time())}"


@app.post("/api/canvas/new")
async def canvas_new(request: Request):
    _prune_retention()
    owner = _owner_id(request)
    _check_owner_dir_quota(owner, "canvas")
    cid = "canvas-" + uuid.uuid4().hex[:10]
    d = WORK_ROOT / cid
    d.mkdir(parents=True, exist_ok=True)
    try:
        (d / ".owner").write_text(owner, encoding="utf-8")
    except OSError:
        pass
    return {"canvas_id": cid}


# ---------------------------------------------------------------- 画布云同步（按账号保存，跨设备/换浏览器可恢复）

class CanvasSaveIn(BaseModel):
    canvas_id: str = ""
    title: str = "未命名画布"
    nodes: list = Field(default_factory=list)
    edges: list = Field(default_factory=list)
    seq: int = 0
    view: dict = Field(default_factory=dict)
    timeline: dict | None = None   # 时间线精剪配置（片段裁剪/顺序/字幕/BGM 等）


def _canvas_state_path(cid: str) -> tuple[Path | None, Path | None]:
    d = _session_dir(cid)
    if not d:
        return None, None
    return d, d / "canvas.json"


CANVAS_HISTORY_MAX = 6


def _canvas_hist_dir(d: Path) -> Path:
    hd = d / "history"
    hd.mkdir(parents=True, exist_ok=True)
    return hd


def _canvas_content_key(state: dict) -> str:
    part = {"title": state.get("title"), "nodes": state.get("nodes") or [],
            "edges": state.get("edges") or [], "timeline": state.get("timeline") or {}}
    return json.dumps(part, ensure_ascii=False, sort_keys=True)


def _canvas_norm_nodes(nodes):
    """和前端 normNodes 对齐：把只有 out 的节点补成 vers=[out]，避免恢复后又被当成改动画布留下重复快照。"""
    out = []
    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        n = dict(n)
        vers = n.get("vers")
        if isinstance(vers, list) and vers:
            vidx = n.get("vidx")
            if not isinstance(vidx, int) or isinstance(vidx, bool) or vidx < 0 or vidx >= len(vers):
                vidx = 0
            n["vidx"] = vidx
            n["out"] = vers[vidx]
        elif n.get("out"):
            n["vers"] = [n["out"]]
            n["vidx"] = 0
        else:
            n["vers"] = []
            n["vidx"] = 0
        out.append(n)
    return out


def _canvas_keep_history(d: Path, prev_raw: str) -> None:
    """保存前把上一版画布快照到 history/（同样内容不重复留，最多保留最近 N 版）。"""
    if not prev_raw:
        return
    try:
        prev = json.loads(prev_raw)
    except Exception:  # noqa: BLE001
        return
    if not isinstance(prev, dict) or not isinstance(prev.get("nodes"), list):
        return
    key = _canvas_content_key(prev)
    hd = _canvas_hist_dir(d)
    snaps = sorted(hd.glob("h-*.json"))
    if snaps:
        try:
            last = json.loads(snaps[-1].read_text(encoding="utf-8"))
            if _canvas_content_key(last.get("state") or {}) == key:
                return
        except Exception:  # noqa: BLE001
            pass
    now = time.time()
    fname = f"h-{int(now * 1000)}-{uuid.uuid4().hex[:6]}.json"
    snap = {"saved_at": now, "state": dict(prev, updated_at=prev.get("updated_at") or now)}
    try:
        (hd / fname).write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        for old in sorted(hd.glob("h-*.json"))[:-CANVAS_HISTORY_MAX]:
            old.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        logger.warning("画布历史版本快照失败", exc_info=True)


@app.post("/api/canvas/save")
async def canvas_save(req: CanvasSaveIn, request: Request):
    """保存画布（节点/连线/标题/视口）到服务端，按账号归属隔离；保存前自动留存上一版历史。"""
    d, p = _canvas_state_path(req.canvas_id)
    if not d or not p:
        raise HTTPException(404, "画布不存在或已过期，请新建画布")
    if len(req.nodes) > 80 or len(req.edges) > 200:
        raise HTTPException(400, "画布过于庞大（上限 80 个节点 / 200 条连线）")
    state = {
        "canvas_id": req.canvas_id, "owner": _owner_id(request),
        "title": (req.title or "未命名画布").strip()[:40] or "未命名画布",
        "nodes": req.nodes, "edges": req.edges, "seq": int(req.seq or 0),
        "view": req.view or {}, "timeline": req.timeline or {}, "updated_at": time.time(),
    }
    raw = json.dumps(state, ensure_ascii=False)
    if len(raw.encode("utf-8")) > 2 * 1024 * 1024:
        raise HTTPException(400, "画布数据过大（上限 2MB）")
    prev_raw = ""
    prev_state = None
    if p.is_file():
        try:
            prev_raw = p.read_text(encoding="utf-8")
            prev_state = json.loads(prev_raw)
        except Exception:  # noqa: BLE001
            prev_raw, prev_state = "", None
    p.write_text(raw, encoding="utf-8")
    # 内容完全没变（只刷新了保存时间）时不留重复快照
    same = isinstance(prev_state, dict) and _canvas_content_key(prev_state) == _canvas_content_key(state)
    if prev_raw and not same:
        _canvas_keep_history(d, prev_raw)
    return {"ok": True, "updated_at": state["updated_at"], "nodes": len(req.nodes)}


@app.get("/api/canvas/state/{cid}")
async def canvas_state(cid: str, request: Request):
    d, p = _canvas_state_path(cid)
    if not d or not p or not p.is_file():
        raise HTTPException(404, "画布尚未保存到云端")
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        raise HTTPException(404, "画布数据损坏")
    owner = state.get("owner")
    if owner and owner != _owner_id(request):
        raise HTTPException(403, "这张画布属于其他账号，无法打开")
    return state


# ---------------------------------------------------------------- 意图图谱（一等公民的语义节点）
# 独立存到画布目录的 intents.json，不并入 canvas.json：旧画布没有这个文件也能照常打开。

def _intents_path(cid: str) -> tuple[Path | None, Path | None]:
    """返回 (画布目录, intents.json 路径)。画布必须存在且归属当前账号。"""
    d = _session_dir(cid)
    if not d:
        return None, None
    # _session_dir 在 cloud 模式已按归属校验；dev 模式再补一层 hint 校验。
    owner = _OWNER_CTX.get()
    hint = _dir_owner_hint(d)
    if owner and hint and hint != owner:
        return None, None
    return d, d / "intents.json"


def _load_intents(p: Path, cid: str) -> dict:
    if not p or not p.is_file():
        return intents.empty_graph(cid)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return intents.empty_graph(cid)
    return intents.normalize_graph(raw, cid)


def _save_intents(d: Path, p: Path, graph: dict) -> None:
    tmp = d / f".intents.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


@app.get("/api/canvas/intents/{cid}")
async def canvas_intents_get(cid: str, request: Request):
    """读画布的意图图谱；旧画布无文件时返回空图（零破坏兼容）。"""
    d, p = _intents_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    return _load_intents(p, cid)


class IntentsSaveIn(BaseModel):
    canvas_id: str = ""
    intents: list = Field(default_factory=list)
    version: int = 0


@app.post("/api/canvas/intents/{cid}")
async def canvas_intents_save(cid: str, req: IntentsSaveIn, request: Request):
    """保存意图图谱。内容有变化才递增版本，纯刷新不产生新版本。"""
    d, p = _intents_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    now = time.time()
    prev = _load_intents(p, cid)
    carried = intents.carry_over_ids(req.intents, prev)
    incoming = intents.normalize_graph(
        {"intents": carried, "version": req.version}, cid, now)
    if intents.graph_changed(prev, incoming):
        incoming["version"] = (prev.get("version") or 0) + 1
        incoming["updated_at"] = now
    else:
        incoming["version"] = prev.get("version") or 0
        incoming["updated_at"] = prev.get("updated_at") or now
    _save_intents(d, p, incoming)
    return {"ok": True, **incoming}


class IntentsImpactIn(BaseModel):
    intent_ids: list[str] = Field(default_factory=list)
    nodes: list = Field(default_factory=list)
    edges: list = Field(default_factory=list)


@app.post("/api/canvas/intents/{cid}/impact")
async def canvas_intents_impact(cid: str, req: IntentsImpactIn, request: Request):
    """算变更闭包：哪些画布节点依赖了被修改的意图。前端据此高亮/只重生成相关镜头。"""
    d, p = _intents_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    graph = _load_intents(p, cid)
    return intents.impact_closure(graph, req.intent_ids, req.edges)


# ---------------------------------------------------------------- 风格 DNA（项目级风格记忆）
# 与 intents.json 并列存到画布目录的 style_dna.json：旧画布无文件返回默认 DNA，零破坏兼容。

def _dna_path(cid: str) -> tuple[Path | None, Path | None]:
    """返回 (画布目录, style_dna.json 路径)。画布必须存在且归属当前账号。"""
    d = _session_dir(cid)
    if not d:
        return None, None
    owner = _OWNER_CTX.get()
    hint = _dir_owner_hint(d)
    if owner and hint and hint != owner:
        return None, None
    return d, d / "style_dna.json"


def _load_dna(p: Path, cid: str) -> dict:
    if not p or not p.is_file():
        return style_dna.empty_dna(cid)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return style_dna.empty_dna(cid)
    return style_dna.normalize_dna(raw, cid)


def _save_dna(d: Path, p: Path, dna: dict) -> None:
    tmp = d / f".dna.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(dna, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


@app.get("/api/canvas/style-dna/{cid}")
async def canvas_dna_get(cid: str, request: Request):
    """读画布风格 DNA；旧画布返回默认空 DNA。"""
    d, p = _dna_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    return _load_dna(p, cid)


class DnaSaveIn(BaseModel):
    canvas_id: str = ""
    fields: dict = Field(default_factory=dict)
    anchors: list = Field(default_factory=list)
    source: str = "manual"
    version: int = 0


@app.post("/api/canvas/style-dna/{cid}")
async def canvas_dna_save(cid: str, req: DnaSaveIn, request: Request):
    """保存风格 DNA。内容有变化才递增版本，纯刷新不产生新版本。"""
    d, p = _dna_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    now = time.time()
    prev = _load_dna(p, cid)
    incoming = style_dna.normalize_dna({
        "fields": req.fields, "anchors": req.anchors,
        "source": req.source, "version": req.version,
    }, cid, now)
    if style_dna.dna_changed(prev, incoming):
        incoming["version"] = (prev.get("version") or 0) + 1
        incoming["updated_at"] = now
        if req.source == "manual":
            incoming["source"] = "manual"
    else:
        incoming["version"] = prev.get("version") or 0
        incoming["updated_at"] = prev.get("updated_at") or now
        incoming["source"] = prev.get("source") or "manual"
    _save_dna(d, p, incoming)
    return {"ok": True, **incoming}


@app.post("/api/canvas/style-dna/{cid}/seed")
async def canvas_dna_seed(cid: str, request: Request):
    """从当前画布的意图图谱 + 节点提示词播种 DNA 草案（可人工修正）。"""
    d, p = _dna_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    idir, ipath = _intents_path(cid)
    graph = _load_intents(ipath, cid) if ipath else {}
    sdir, spath = _canvas_state_path(cid)
    state = {}
    if spath and spath.is_file():
        try:
            state = json.loads(spath.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = {}
    nodes = state.get("nodes") or []
    # 从节点提示词里抽取显性关键词作为补充默认值
    texts = []
    for n in nodes[:40]:
        if not isinstance(n, dict):
            continue
        texts.append(str(n.get("note") or ""))
        data = n.get("data") or {}
        if isinstance(data, dict):
            texts.append(str(data.get("prompt") or data.get("image_prompt") or ""))
    extracted = style_dna.extract_from_text(" ".join(texts))
    seed = style_dna.seed_dna(cid, graph, None, anchors=[])
    for key, val in extracted.items():
        if not seed["fields"].get(key):
            seed["fields"][key] = val
    seed["source"] = "seed"
    seed["version"] = 1 if any(seed["fields"].values()) else 0
    seed["updated_at"] = time.time() if seed["version"] else 0
    _save_dna(d, p, seed)
    return {"ok": True, **seed}


class DnaExtractIn(BaseModel):
    text: str = ""


@app.post("/api/canvas/style-dna/{cid}/extract")
async def canvas_dna_extract(cid: str, req: DnaExtractIn, request: Request):
    """从一段参考描述/参考图说明里抽取风格字段草案（不落盘，供用户确认后再保存）。"""
    d, p = _dna_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    fields = style_dna.extract_from_text(req.text)
    return {"ok": True, "fields": fields}


class DnaApplyIn(BaseModel):
    prompt: str = ""
    mode: str = "append"


@app.post("/api/canvas/style-dna/{cid}/apply")
async def canvas_dna_apply(cid: str, req: DnaApplyIn, request: Request):
    """把 DNA 应用到一段提示词，返回带统一风格约束的结果（不落盘）。"""
    d, p = _dna_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    dna = _load_dna(p, cid)
    mode = req.mode if req.mode in ("append", "prepend") else "append"
    return {"ok": True, "prompt": style_dna.apply_to_prompt(dna, req.prompt, mode),
            "suffix": style_dna.prompt_suffix(dna)}


class DnaConsistencyIn(BaseModel):
    nodes: list = Field(default_factory=list)


@app.post("/api/canvas/style-dna/{cid}/consistency")
async def canvas_dna_consistency(cid: str, req: DnaConsistencyIn, request: Request):
    """对比节点提示词是否遵守 DNA。nodes 为空时用画布当前节点。"""
    d, p = _dna_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    dna = _load_dna(p, cid)
    nodes = req.nodes
    if not nodes:
        spath = d / "canvas.json"
        if spath.is_file():
            try:
                nodes = (json.loads(spath.read_text(encoding="utf-8")).get("nodes") or [])
            except Exception:  # noqa: BLE001
                nodes = []
    return style_dna.consistency_report(dna, nodes)


# ---------------------------------------------------------------- 版本 DAG（分支 / 回放 / 并排评选）
# 在 P18 已有的 history/h-*.json 快照之上加一层关系边，独立存 versions.json。
# 旧画布无文件返回空 DAG；不改动已有快照与恢复机制。

def _versions_path(cid: str) -> tuple[Path | None, Path | None]:
    """返回 (画布目录, versions.json 路径)。画布必须存在且归属当前账号。"""
    d = _session_dir(cid)
    if not d:
        return None, None
    owner = _OWNER_CTX.get()
    hint = _dir_owner_hint(d)
    if owner and hint and hint != owner:
        return None, None
    return d, d / "versions.json"


def _list_canvas_snapshots(d: Path) -> list[dict]:
    """列出画布的 history/h-*.json 快照摘要（供播种 DAG / 并排评选取内容）。"""
    out: list[dict] = []
    hd = d / "history"
    if not hd.is_dir():
        return out
    try:
        for fp in sorted(hd.glob("h-*.json")):
            snap = json.loads(fp.read_text(encoding="utf-8"))
            state = snap.get("state") or {}
            out.append({
                "id": fp.stem,
                "saved_at": snap.get("saved_at") or 0,
                "title": state.get("title") or "",
                "nodes": len(state.get("nodes") or []),
                "state": state,
            })
    except Exception:  # noqa: BLE001
        pass
    return out


def _load_versions(p: Path, cid: str) -> dict:
    if not p or not p.is_file():
        return versions.empty_graph(cid)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return versions.empty_graph(cid)
    return versions.normalize_graph(raw, cid)


def _save_versions(d: Path, p: Path, graph: dict) -> None:
    tmp = d / f".versions.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _commit_versions(d: Path, p: Path, cid: str, prev: dict, nxt: dict) -> dict:
    """统一提交：只有内容变化才递增版本并落盘。"""
    if versions.graph_changed(prev, nxt):
        nxt["version"] = (prev.get("version") or 0) + 1
        nxt["updated_at"] = time.time()
    else:
        nxt["version"] = prev.get("version") or 0
        nxt["updated_at"] = prev.get("updated_at") or time.time()
    _save_versions(d, p, nxt)
    return nxt


@app.get("/api/canvas/versions/{cid}")
async def canvas_versions_get(cid: str, request: Request):
    """读版本 DAG；旧画布无 versions.json 时用现有历史快照播种一条 main 分支（不写盘）。"""
    d, p = _versions_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    g = _load_versions(p, cid)
    if not g["nodes"]:
        snaps = _list_canvas_snapshots(d)
        if snaps:
            g = versions.seed_from_history(cid, snaps)
    return g


class VersionAddIn(BaseModel):
    parent: str = ""
    branch: str = "main"
    label: str = ""
    note: str = ""
    snapshot: str = ""
    refs: list = Field(default_factory=list)
    score: int | None = None
    intents_version: int = 0
    dna_version: int = 0
    tags: list = Field(default_factory=list)
    auto_snapshot: bool = True   # 自动把当前画布状态存成一份 history 快照并引用


@app.post("/api/canvas/versions/{cid}/add")
async def canvas_versions_add(cid: str, req: VersionAddIn, request: Request):
    """从某版本派生新版本（A/B/C 分支）。auto_snapshot=1 时先把当前画布留档。"""
    d, p = _versions_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    prev = _load_versions(p, cid)
    if not prev["nodes"]:
        prev = versions.seed_from_history(cid, _list_canvas_snapshots(d))
    # 未指定父版本时，默认从当前分支的 head 派生（维持一棵连贯的 DAG）
    parent = req.parent.strip() or prev.get("current") or ""
    snap = req.snapshot.strip()
    if req.auto_snapshot and not snap:
        spath = d / "canvas.json"
        if spath.is_file():
            try:
                raw_old = spath.read_text(encoding="utf-8")
                _canvas_keep_history(d, raw_old)
                snaps = _list_canvas_snapshots(d)
                if snaps:
                    snap = snaps[-1]["id"]
            except Exception:  # noqa: BLE001
                logger.warning("派生版本时留存画布快照失败", exc_info=True)
    nxt = versions.add_branch(
        prev, parent, req.branch, req.label, snapshot=snap, refs=req.refs,
        note=req.note, score=req.score, intents_version=req.intents_version,
        dna_version=req.dna_version, tags=req.tags)
    nxt["canvas_id"] = cid
    result = _commit_versions(d, p, cid, prev, nxt)
    return {"ok": True, **result}


class VersionCurrentIn(BaseModel):
    node_id: str = ""


@app.post("/api/canvas/versions/{cid}/current")
async def canvas_versions_current(cid: str, req: VersionCurrentIn, request: Request):
    """切换当前版本（回放选中）。"""
    d, p = _versions_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    prev = _load_versions(p, cid)
    nxt = versions.set_current(prev, req.node_id)
    result = _commit_versions(d, p, cid, prev, nxt)
    return {"ok": True, **result}


class VersionStatusIn(BaseModel):
    node_id: str = ""
    status: str = "active"


@app.post("/api/canvas/versions/{cid}/status")
async def canvas_versions_status(cid: str, req: VersionStatusIn, request: Request):
    """归档 / 召回版本（归档不删除）。"""
    d, p = _versions_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    prev = _load_versions(p, cid)
    nxt = versions.set_status(prev, req.node_id, req.status)
    result = _commit_versions(d, p, cid, prev, nxt)
    return {"ok": True, **result}


class VersionScoreIn(BaseModel):
    scores: dict = Field(default_factory=dict)


@app.post("/api/canvas/versions/{cid}/score")
async def canvas_versions_score(cid: str, req: VersionScoreIn, request: Request):
    """批量评选打分。"""
    d, p = _versions_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    prev = _load_versions(p, cid)
    nxt = versions.set_score(prev, req.scores)
    result = _commit_versions(d, p, cid, prev, nxt)
    return {"ok": True, **result}


class VersionCompareIn(BaseModel):
    node_ids: list[str] = Field(default_factory=list)


@app.post("/api/canvas/versions/{cid}/compare")
async def canvas_versions_compare(cid: str, req: VersionCompareIn, request: Request):
    """并排评选：返回最多 4 个版本的元信息 + 快照内容 + 分叉点。"""
    d, p = _versions_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    g = _load_versions(p, cid)
    snaps = {s["id"]: s["state"] for s in _list_canvas_snapshots(d)}
    return versions.compare(g, req.node_ids, snaps)


class VersionReplayIn(BaseModel):
    node_id: str = ""


@app.post("/api/canvas/versions/{cid}/replay")
async def canvas_versions_replay(cid: str, req: VersionReplayIn, request: Request):
    """回放：返回 root → 目标版本的路径（每步含标签与快照）。"""
    d, p = _versions_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    g = _load_versions(p, cid)
    path_ids = versions.replay_path(g, req.node_id)
    by_id = {n["id"]: n for n in g["nodes"]}
    snaps = {s["id"]: s["state"] for s in _list_canvas_snapshots(d)}
    steps = []
    for vid in path_ids:
        n = by_id[vid]
        steps.append({
            "id": vid, "label": n["label"], "branch": n["branch"],
            "snapshot": n.get("snapshot"),
            "node_count": len((snaps.get(n.get("snapshot") or "").get("nodes") or [])) if snaps.get(n.get("snapshot") or "") else None,
            "created_at": n.get("created_at"),
        })
    return {"ok": True, "path": steps}


# ---------------------------------------------------------------- 预算感知调度（增量重生成执行计划）
# 与 intents.json / style_dna.json / versions.json 并列存 budget.json：旧画布无文件返回默认配置。
# 把「意图图谱的影响闭包」接到执行上：只重生成受影响节点，按预算切批次、记录账本。

def _budget_path(cid: str) -> tuple[Path | None, Path | None]:
    """返回 (画布目录, budget.json 路径)。画布必须存在且归属当前账号。"""
    d = _session_dir(cid)
    if not d:
        return None, None
    owner = _OWNER_CTX.get()
    hint = _dir_owner_hint(d)
    if owner and hint and hint != owner:
        return None, None
    return d, d / "budget.json"


def _load_budget(p: Path, cid: str) -> dict:
    if not p or not p.is_file():
        return budget.empty_config(cid)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return budget.empty_config(cid)
    return budget.normalize_config(raw, cid)


def _save_budget(d: Path, p: Path, cfg: dict) -> None:
    tmp = d / f".budget.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _canvas_nodes_for_budget(d: Path) -> list:
    """读画布当前节点列表（用于成本估算与计划），失败返回空。"""
    sp = d / "canvas.json"
    if not sp.is_file():
        return []
    try:
        data = json.loads(sp.read_text(encoding="utf-8"))
        nodes = data.get("nodes") or []
        return [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []
    except Exception:  # noqa: BLE001
        return []


class BudgetSaveIn(BaseModel):
    budget: int = 0
    daily_limit: int = 0
    strategy: str = ""


@app.get("/api/canvas/budget/{cid}")
async def canvas_budget_get(cid: str, request: Request):
    """读预算配置；旧画布无文件返回默认配置（零破坏兼容）。"""
    d, p = _budget_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    cfg = _load_budget(p, cid)
    return {**cfg, "spent_today": budget.spent_today(cfg),
            "remaining_today": budget.remaining_today(cfg)}


@app.post("/api/canvas/budget/{cid}")
async def canvas_budget_save(cid: str, req: BudgetSaveIn, request: Request):
    """保存预算上限/每日额度/调度策略；内容变化才递增版本。"""
    d, p = _budget_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    prev = _load_budget(p, cid)
    patch = {"budget": req.budget, "daily_limit": req.daily_limit, "strategy": req.strategy}
    incoming = budget.normalize_config({**prev, **patch}, cid)
    if budget.config_changed(prev, incoming):
        incoming["version"] = (prev.get("version") or 0) + 1
        incoming["updated_at"] = time.time()
        incoming["plans"] = prev.get("plans") or []
        incoming["ledger"] = prev.get("ledger") or {}
    _save_budget(d, p, incoming)
    return {"ok": True, **incoming,
            "spent_today": budget.spent_today(incoming),
            "remaining_today": budget.remaining_today(incoming)}


class BudgetEstimateIn(BaseModel):
    node_ids: list[str] = Field(default_factory=list)


@app.post("/api/canvas/budget/{cid}/estimate")
async def canvas_budget_estimate(cid: str, req: BudgetEstimateIn, request: Request):
    """估算指定节点的成本（不落盘）。前端在生成前预览花费用。"""
    d, p = _budget_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    nodes = _canvas_nodes_for_budget(d)
    wanted = {str(x) for x in (req.node_ids or [])}
    selected = [n for n in nodes if wanted and str(n.get("id") or "") in wanted]
    cfg = _load_budget(p, cid)
    est = budget.estimate_nodes(selected)
    return {**est, "remaining_today": budget.remaining_today(cfg)}


class BudgetPlanIn(BaseModel):
    intent_ids: list[str] = Field(default_factory=list)
    node_ids: list[str] = Field(default_factory=list)
    edges: list = Field(default_factory=list)
    budget: int = 0
    name: str = ""


@app.post("/api/canvas/budget/{cid}/plan")
async def canvas_budget_plan(cid: str, req: BudgetPlanIn, request: Request):
    """生成增量重生成计划：只纳入影响闭包节点，按预算切批次；保存为 draft。"""
    d, p = _budget_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    cfg = _load_budget(p, cid)
    nodes = _canvas_nodes_for_budget(d)

    impact = {"nodes": list(req.node_ids or [])}
    if req.intent_ids:
        igraph = _load_intents(d / "intents.json", cid)
        closure = intents.impact_closure(igraph, req.intent_ids, req.edges)
        # 若显式给了 node_ids，取交集；否则用闭包节点
        if req.node_ids:
            wanted = set(req.node_ids)
            impact["nodes"] = [n for n in closure["nodes"] if n in wanted]
        else:
            impact["nodes"] = closure["nodes"]

    plan = budget.make_plan(cfg, nodes, impact, req.edges,
                            budget=req.budget or None, name=req.name)
    cfg = budget.save_plan(cfg, plan)
    _save_budget(d, p, cfg)
    return {"ok": True, "plan": plan,
            "spent_today": budget.spent_today(cfg),
            "remaining_today": budget.remaining_today(cfg)}


class BudgetAdvanceIn(BaseModel):
    plan_id: str = ""
    node_id: str = ""
    status: str = "done"


@app.post("/api/canvas/budget/{cid}/advance")
async def canvas_budget_advance(cid: str, req: BudgetAdvanceIn, request: Request):
    """推进计划节点状态；标记 done 时把成本记入当日账本。"""
    d, p = _budget_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    cfg = _load_budget(p, cid)
    plan = next((x for x in (cfg.get("plans") or []) if x.get("id") == req.plan_id), None)
    if not plan:
        raise HTTPException(404, "执行计划不存在或已过期")
    cfg, plan = budget.advance_plan(cfg, plan, req.node_id, req.status)
    _save_budget(d, p, cfg)
    return {"ok": True, "plan": plan,
            "spent_today": budget.spent_today(cfg),
            "remaining_today": budget.remaining_today(cfg)}


# ================================================================== P26 意图路由（快判层 + 动态规划）
# 自然语言 → 受限意图（动作/范围/高风险）→ 置信度门禁 → 预算计划草案。
# provider 可插拔：rules/llm/jev/nemotron，外部决策端点走 OpenAI 兼容协议并复用 SSRF 校验；
# 任一外部 provider 不可用逐级降级到 rules，绝不成为单点依赖。草案独立存 router.json，
# 采纳时才写进 budget.json 成为可执行计划。旧画布无文件返回空草案，零破坏兼容。

def _router_path(cid: str) -> tuple[Path | None, Path | None]:
    """返回 (画布目录, router.json 路径)。画布必须存在且归属当前账号。"""
    d = _session_dir(cid)
    if not d:
        return None, None
    owner = _OWNER_CTX.get()
    hint = _dir_owner_hint(d)
    if owner and hint and hint != owner:
        return None, None
    return d, d / "router.json"


def _load_router(p: Path, cid: str) -> dict:
    empty = {"schema": router_mod.SCHEMA, "canvas_id": cid,
             "draft": None, "updated_at": 0, "history": []}
    if not p or not p.is_file():
        return empty
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return empty
    out = dict(empty)
    if isinstance(raw, dict):
        d = router_mod.normalize_draft(raw.get("draft"))
        out["draft"] = d
        try:
            out["updated_at"] = float(raw.get("updated_at") or 0)
        except (TypeError, ValueError):
            pass
        hist = raw.get("history") if isinstance(raw.get("history"), list) else []
        out["history"] = [x for x in
                          (router_mod.normalize_draft(h) for h in hist[:10]) if x]
    return out


def _save_router(d: Path, p: Path, state: dict) -> None:
    tmp = d / f".router.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


class RouterDecisionIn(BaseModel):
    """外部决策端点（Jev / Nemotron）：OpenAI 兼容 Base URL + 模型 + 密钥。"""
    base_url: str = ""
    model: str = ""
    api_key: str = ""


class RouterRecognizeIn(BaseModel):
    text: str = ""
    provider: str = "auto"
    llm: LLMIn | None = None
    api_key: str = ""
    jev: RouterDecisionIn | None = None
    nemotron: RouterDecisionIn | None = None


def _external_decider(cfg: "LLMConfig", name: str):
    """把一个 OpenAI 兼容端点包装成 router 的 decide_fn（复用 chat_json 的 SSRF 校验与 JSON 修复）。"""
    async def decide(state: str, questions: list) -> dict:
        prompt = router_mod.build_decide_prompt(state, questions)
        return await chat_json(cfg, router_mod.DECIDE_SYS, prompt, temperature=0.1)
    return decide


async def _prepare_router_providers(req: RouterRecognizeIn):
    """按 provider 配置构造依赖。外部端点缺配置即留空，recognize 内部自动降级。"""
    llm_cfg = resolve_llm(req.llm, req.api_key)
    jev_fn = None
    nemotron_fn = None
    for name, item, slot in (("jev", req.jev, "jev"), ("nemotron", req.nemotron, "nemotron")):
        if not item or not item.base_url or not item.model:
            continue
        key = normalize_api_key(item.api_key)
        if not key:
            continue
        try:
            cfg = LLMConfig(base_url=validate_base_url(item.base_url),
                            model=item.model, api_key=key)
        except LLMError:
            continue
        if slot == "jev":
            jev_fn = _external_decider(cfg, name)
        else:
            nemotron_fn = _external_decider(cfg, name)
    return llm_cfg, jev_fn, nemotron_fn


@app.get("/api/canvas/router/{cid}")
async def canvas_router_get(cid: str, request: Request):
    """读意图路由状态；旧画布无文件返回空草案（零破坏兼容）。"""
    d, p = _router_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    state = _load_router(p, cid)
    return {**state,
            "providers": list(router_mod.PROVIDERS),
            "actions": [{"key": k, "desc": v} for k, v in router_mod.ACTIONS.items()]}


@app.post("/api/canvas/router/{cid}/recognize")
async def canvas_router_recognize(cid: str, req: RouterRecognizeIn, request: Request):
    """只识别意图 + 生成草案预览，不落盘、不改画布。前端可反复试探。"""
    d, p = _router_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    text = (req.text or "").strip()[:router_mod.MAX_TEXT]
    if not text:
        raise HTTPException(400, "请先描述你想改什么")
    nodes = _canvas_nodes_for_budget(d)
    candidates = router_mod.compress_candidates(nodes)
    llm_cfg, jev_fn, nemotron_fn = await _prepare_router_providers(req)
    intent = await router_mod.recognize(
        text, candidates, req.provider,
        llm_cfg=llm_cfg, jev_fn=jev_fn, nemotron_fn=nemotron_fn)
    graph = _load_intents(d / "intents.json", cid)
    cfg = _load_budget(_budget_path(cid)[1], cid)
    state = _canvas_state_read(d)
    edges = (state.get("edges") or []) if isinstance(state, dict) else []
    draft = router_mod.build_draft(intent, graph=graph, nodes=nodes, edges=edges, cfg=cfg)
    return {"ok": True, "intent": intent, "draft": draft, "candidates": candidates}


class RouterDraftIn(RouterRecognizeIn):
    pass


@app.post("/api/canvas/router/{cid}/draft")
async def canvas_router_draft(cid: str, req: RouterDraftIn, request: Request):
    """识别 + 生成草案并落盘 router.json（不执行、不写画布）。"""
    d, p = _router_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    text = (req.text or "").strip()[:router_mod.MAX_TEXT]
    if not text:
        raise HTTPException(400, "请先描述你想改什么")
    nodes = _canvas_nodes_for_budget(d)
    candidates = router_mod.compress_candidates(nodes)
    llm_cfg, jev_fn, nemotron_fn = await _prepare_router_providers(req)
    intent = await router_mod.recognize(
        text, candidates, req.provider,
        llm_cfg=llm_cfg, jev_fn=jev_fn, nemotron_fn=nemotron_fn)
    graph = _load_intents(d / "intents.json", cid)
    cfg = _load_budget(_budget_path(cid)[1], cid)
    state = _canvas_state_read(d)
    edges = (state.get("edges") or []) if isinstance(state, dict) else []
    draft = router_mod.build_draft(intent, graph=graph, nodes=nodes, edges=edges, cfg=cfg)
    store = _load_router(p, cid)
    store["draft"] = draft
    hist = [h for h in (store.get("history") or []) if h.get("id") != draft["id"]]
    if store.get("draft"):
        hist.insert(0, store["draft"])
    store["history"] = hist[:10]
    store["updated_at"] = time.time()
    _save_router(d, p, store)
    return {"ok": True, "intent": intent, "draft": draft}


class RouterAdoptIn(BaseModel):
    draft_id: str = ""
    budget: int = 0
    name: str = ""


@app.post("/api/canvas/router/{cid}/adopt")
async def canvas_router_adopt(cid: str, req: RouterAdoptIn, request: Request):
    """采纳草案：把它转成 budget.json 里的正式计划，供既有预算面板/批次执行器使用。"""
    rd, rp = _router_path(cid)
    bd, bp = _budget_path(cid)
    if not rd or not rp or not bd or not bp:
        raise HTTPException(404, "画布不存在或无权访问")
    store = _load_router(rp, cid)
    draft = store.get("draft")
    if not draft:
        raise HTTPException(404, "没有可采纳的草案")
    if req.draft_id and draft.get("id") != req.draft_id:
        raise HTTPException(404, "草案不存在或已被替换")
    if draft.get("gate") == router_mod.GATE_FALLBACK:
        raise HTTPException(400, "低置信草案不能直接采纳，请补充说明或改用手动计划")
    plan = dict(draft.get("plan") or {})
    if not isinstance(plan, dict) or not plan.get("steps"):
        raise HTTPException(400, "草案里没有可执行节点")
    plan["id"] = budget.new_id()
    plan["name"] = (req.name or "").strip()[:60] or f"意图生成 · {draft.get('action', '')}"
    if req.budget > 0:
        plan["budget"] = int(req.budget)
    plan["source"] = {"router": draft.get("provider"), "action": draft.get("action"),
                      "confidence": draft.get("confidence"), "gate": draft.get("gate")}
    cfg = _load_budget(bp, cid)
    cfg = budget.save_plan(cfg, plan)
    _save_budget(bd, bp, cfg)
    return {"ok": True, "plan": plan,
            "spent_today": budget.spent_today(cfg),
            "remaining_today": budget.remaining_today(cfg)}


# ================================================================== P25 计划执行器
# 把预算计划真正落成一批「按序重出图/视频」：逐步骤调用既有生成链路，结果回写 canvas.json，
# 成功才记账（与 budget.advance_plan 联动），可取消、失败可只重试失败项。
# 运行记录独立存画布目录的 runs.json：旧画布无该文件返回空列表，零破坏兼容。

RUN_TASKS: dict[str, asyncio.Task] = {}
RUN_CANCEL: set[str] = set()
MAX_ACTIVE_RUNS = 4


def _runs_path(cid: str) -> tuple[Path | None, Path | None]:
    """返回 (画布目录, runs.json 路径)。画布必须存在且归属当前账号。"""
    d = _session_dir(cid)
    if not d:
        return None, None
    owner = _OWNER_CTX.get()
    hint = _dir_owner_hint(d)
    if owner and hint and hint != owner:
        return None, None
    return d, d / "runs.json"


def _load_runs(p: Path, cid: str) -> dict:
    if not p or not p.is_file():
        return executor.empty_store(cid)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return executor.empty_store(cid)
    return executor.normalize_store(raw, cid)


def _save_runs(d: Path, p: Path, store: dict) -> None:
    tmp = d / f".runs.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _canvas_state_read(d: Path) -> dict:
    sp = d / "canvas.json"
    if not sp.is_file():
        return {}
    try:
        data = json.loads(sp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _canvas_state_write(d: Path, state: dict) -> None:
    tmp = d / f".canvas.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(d / "canvas.json")


def _state_node(state: dict, node_id: str) -> dict | None:
    for n in (state.get("nodes") or []):
        if isinstance(n, dict) and str(n.get("id") or "") == node_id:
            return n
    return None


def _state_upstream(state: dict, node_id: str) -> list[dict]:
    """节点直接上游节点列表（按连线顺序去重）。"""
    by_id = {str((n or {}).get("id") or ""): n for n in (state.get("nodes") or []) if isinstance(n, dict)}
    out = []
    seen = set()
    for e in (state.get("edges") or []):
        if not isinstance(e, dict):
            continue
        src = str(e.get("from") or "").strip()
        dst = str(e.get("to") or "").strip()
        if dst != node_id or not src or src in seen:
            continue
        node = by_id.get(src)
        if node:
            seen.add(src)
            out.append(node)
    return out


def _state_upstream_text(state: dict, node_id: str) -> str:
    texts = []
    for src in _state_upstream(state, node_id):
        out = src.get("out") if isinstance(src.get("out"), dict) else {}
        data = src.get("data") if isinstance(src.get("data"), dict) else {}
        txt = ""
        if out.get("kind") == "text":
            txt = str(out.get("text") or "")
        elif str(src.get("type") or "") == "text":
            txt = str(data.get("text") or out.get("text") or "")
        if txt.strip():
            texts.append(txt.strip())
    return "\n".join(texts).strip()


def _state_upstream_images(state: dict, node_id: str) -> list[str]:
    files = []
    for src in _state_upstream(state, node_id):
        out = src.get("out") if isinstance(src.get("out"), dict) else {}
        if out.get("kind") == "image" and out.get("file"):
            files.append(str(out.get("file")))
    return files


def _safe_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _node_req_from_state(state: dict, node: dict, *, api_key: str = "",
                         model: str = "") -> "CanvasNodeIn | None":
    """把画布节点还原成一次生成请求（参数规则与前端 execNode 一致）。

    缺提示词 / 非生成类节点返回 None，由调用方标失败原因。
    """
    kind = str(node.get("type") or "").strip().lower()
    if kind not in ("image", "audio", "video"):
        return None
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    nid = str(node.get("id") or "")
    refs: list[NodeRefIn] = []
    for r in (data.get("refs") if isinstance(data.get("refs"), list) else [])[:4]:
        if not isinstance(r, dict) or not str(r.get("file") or "").strip():
            continue
        w = max(0.2, min(1.0, _safe_float(r.get("weight", 0.8), 0.8)))
        refs.append(NodeRefIn(file=str(r.get("file")), role=str(r.get("role") or "character"), weight=w))
    ref = str(data.get("ref") or (refs[0].file if refs else ""))
    common = dict(
        node_id=nid, kind=kind, model=str(model or data.get("model") or ""),
        ratio=str(data.get("ratio") or "16:9"),
        resolution=str(data.get("resolution") or "720p"),
        duration=_safe_float(data.get("duration"), 5.0),
        voice=str(data.get("voice") or ""),
        camera=str(data.get("camera") or ""),
        ref=ref, refs=refs, api_key=api_key, unique=True,
        candidates=max(1, min(4, int(_safe_float(data.get("candidates"), 1)))),
    )
    if kind == "image":
        prompt = str(data.get("prompt") or _state_upstream_text(state, nid) or "").strip()
        if not prompt:
            return None
        return CanvasNodeIn(prompt=prompt[:1800], **common)
    if kind == "audio":
        text = str(data.get("text") or _state_upstream_text(state, nid) or "").strip()
        if not text:
            return None
        return CanvasNodeIn(text=text[:1800], speed=max(0.5, min(2.0, _safe_float(data.get("speed"), 1.0))), **common)
    prompt = str(data.get("prompt") or _state_upstream_text(state, nid) or "").strip()
    if not prompt:
        return None
    imgs = _state_upstream_images(state, nid)
    return CanvasNodeIn(prompt=prompt[:1800], first=imgs[0] if imgs else "",
                        last=imgs[1] if len(imgs) > 1 else "", **common)


def _apply_out_to_state(d: Path, node_id: str, out: dict, *, note: str = "") -> bool:
    """把生成结果回写到 canvas.json 的节点（与前端 setNodeOut 同形状：out/vers/vidx/status）。"""
    state = _canvas_state_read(d)
    node = _state_node(state, node_id)
    if not node:
        return False
    kind = str(out.get("kind") or "image")
    clean: dict = {"kind": kind}
    if kind == "text":
        clean["text"] = str(out.get("text") or "")
    else:
        clean["url"] = str(out.get("url") or "")
        clean["file"] = str(out.get("file") or "")
        if out.get("duration") is not None:
            clean["duration"] = out.get("duration")
        cands = out.get("candidates")
        if isinstance(cands, list) and len(cands) > 1:
            clean["candidates"] = cands
    vers = node.get("vers") if isinstance(node.get("vers"), list) else []
    vers = [clean] + [v for v in vers if isinstance(v, dict)]
    node["vers"] = vers[:6]   # 与前端一致：只留最近 6 个版本
    node["vidx"] = 0
    node["out"] = clean
    node["status"] = "ok"
    node.pop("phase", None)
    node.pop("progress", None)
    if note:
        node["note"] = note
    state["updated_at"] = time.time()
    _canvas_state_write(d, state)
    return True


def _pick_out_from_upstream(state: dict, node_id: str) -> dict | None:
    ups = _state_upstream(state, node_id)
    for want in ("video", "image", "audio"):
        for src in ups:
            out = src.get("out")
            if isinstance(out, dict) and out.get("kind") == want and out.get("file"):
                return dict(out)
    return None


def _canvas_result_note(kind: str, engine: str, node: dict) -> str:
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    has_ref = bool(data.get("ref") or data.get("refs"))
    if kind == "image":
        if engine == "free":
            return "免费出图 · 带参考" if has_ref else "免费出图"
        return "模型出图 · 带参考" if has_ref else "模型出图"
    if kind == "audio":
        return "配音完成"
    if kind == "video":
        return "免费出片" if engine == "free" else "模型出片"
    if kind == "text":
        return "文本就绪"
    return ""


def _assert_batch_room() -> None:
    active = sum(1 for t in RUN_TASKS.values() if not t.done())
    if active >= MAX_ACTIVE_RUNS:
        raise HTTPException(429, "同时执行的批次过多，请等待完成后再试")


async def _run_plan_batch(cid: str, run_id: str, api_key: str, model: str,
                          owner: str, autosave: bool) -> None:
    """批次执行器：按计划步骤顺序逐节点执行，每步落盘，全部结束后由状态机定终态。"""
    d, p = _runs_path(cid)
    if not d or not p:
        RUN_TASKS.pop(run_id, None)
        return
    try:
        while True:
            if run_id in RUN_CANCEL:
                store = _load_runs(p, cid)
                store, _ = executor.cancel_run(store, run_id)
                _save_runs(d, p, store)
                return
            store = _load_runs(p, cid)
            run = executor.get_run(store, run_id)
            if not run or run.get("status") in executor.RUN_FINAL:
                return
            nid = executor.next_pending(run)
            if not nid:
                store, _ = executor.cancel_run(store, run_id)
                _save_runs(d, p, store)
                return
            store, run = executor.start_step(store, run_id, nid)
            _save_runs(d, p, store)

            step = next((s for s in (run.get("steps") or []) if s.get("node_id") == nid), {}) or {}
            kind = str(step.get("kind") or "image")
            ok = False
            res: dict = {}
            err = ""
            note = ""
            try:
                state = _canvas_state_read(d)
                node = _state_node(state, nid)
                if not node:
                    raise RuntimeError("节点不存在（可能已被删除）")
                ntype = str(node.get("type") or kind).strip().lower()
                if ntype == "text":
                    txt = str((node.get("data") or {}).get("text") or _state_upstream_text(state, nid) or "")
                    out = {"kind": "text", "text": txt[:4000]}
                    _apply_out_to_state(d, nid, out, note="文本就绪")
                    kind, res, ok = "text", out, True
                elif ntype == "out":
                    out = _pick_out_from_upstream(state, nid)
                    if not out:
                        raise RuntimeError("输出节点还没有接上画面、视频或配音")
                    note = {"video": "成片就绪", "image": "画面就绪",
                            "audio": "配音就绪"}.get(str(out.get("kind")), "已连接上游产物")
                    _apply_out_to_state(d, nid, out, note=note)
                    kind = str(out.get("kind") or "image")
                    res, ok = out, True
                else:
                    req = _node_req_from_state(state, node, api_key=api_key, model=model)
                    if req is None:
                        raise RuntimeError("节点缺少提示词，无法重生成")
                    key = normalize_api_key(api_key)
                    cfg = _canvas_cfg(req, key)

                    def _save(path: Path, prompt_: str, meta: dict) -> None:
                        _lib_save_job(d, owner, autosave, path, prompt=prompt_,
                                      category=meta.get("category", "canvas"),
                                      label=meta.get("label", "画布"),
                                      engine=meta.get("engine", ""), model=meta.get("model", ""),
                                      ratio=cfg.ratio, source="画布", media=meta.get("media", ""))

                    async with CANVAS_GATE:
                        res = await _canvas_exec_node(d, req, cfg, key, save=_save)
                    kind = req.kind
                    engine = str(res.get("engine") or "")
                    out = {"kind": kind, "url": res.get("url"), "file": res.get("file"),
                           "duration": res.get("duration"), "candidates": res.get("candidates")}
                    note = _canvas_result_note(kind, engine, node)
                    if not _apply_out_to_state(d, nid, out, note=note):
                        raise RuntimeError("画布节点在生成期间被删除，结果未能回写")
                    ok = True
            except asyncio.CancelledError:
                store = _load_runs(p, cid)
                store, _ = executor.cancel_run(store, run_id)
                _save_runs(d, p, store)
                raise
            except HTTPException as exc:
                err = str(exc.detail)[:240]
            except pipeline.PipelineError as exc:
                err = str(exc)[:240]
            except Exception as exc:  # noqa: BLE001
                err = (str(exc) or exc.__class__.__name__)[:240]
                logger.warning("批次 %s 节点 %s 执行异常", run_id, nid, exc_info=True)

            store = _load_runs(p, cid)
            store, run = executor.finish_step(
                store, run_id, nid, ok,
                url=str(res.get("url") or ""), file=str(res.get("file") or ""),
                duration=res.get("duration"),
                candidates=res.get("candidates") if isinstance(res.get("candidates"), list) else None,
                engine=str(res.get("engine") or ""), note=note, error=err)
            _save_runs(d, p, store)

            # 账本联动：仅当步骤真正落为 done 才记账（取消/终态批次不扣额度）
            step_now = next((s for s in (run.get("steps") or []) if s.get("node_id") == nid), {}) or {}
            if step_now.get("status") != executor.STEP_DONE:
                continue
            try:
                bp = d / "budget.json"
                cfg_b = _load_budget(bp, cid)
                plan_b = next((x for x in (cfg_b.get("plans") or [])
                               if x.get("id") == run.get("plan_id")), None)
                if plan_b:
                    cfg_b, _ = budget.advance_plan(cfg_b, plan_b, nid, "done" if ok else "failed")
                    _save_budget(d, bp, cfg_b)
            except Exception:  # noqa: BLE001
                logger.warning("批次 %s 同步账本失败", run_id, exc_info=True)
    except asyncio.CancelledError:
        try:
            store = _load_runs(p, cid)
            store, _ = executor.cancel_run(store, run_id)
            _save_runs(d, p, store)
        except Exception:  # noqa: BLE001
            pass
    finally:
        RUN_TASKS.pop(run_id, None)
        RUN_CANCEL.discard(run_id)


class BudgetExecuteIn(BaseModel):
    plan_id: str = ""
    name: str = ""
    api_key: str = ""
    model: str = ""


@app.post("/api/canvas/budget/{cid}/execute")
async def canvas_budget_execute(cid: str, req: BudgetExecuteIn, request: Request):
    """把预算计划真正执行成一批重生成：按计划步骤顺序逐节点执行，成功才记账。"""
    d, p = _budget_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    cfg = _load_budget(p, cid)
    plans = cfg.get("plans") or []
    plan = None
    if req.plan_id:
        plan = next((x for x in plans if x.get("id") == req.plan_id), None)
    elif plans:
        plan = plans[-1]
    if not plan:
        raise HTTPException(404, "执行计划不存在，请先生成增量计划")
    if not (plan.get("steps") or []):
        raise HTTPException(400, "计划里没有可执行节点（可能都超出了预算）")
    rp = d / "runs.json"
    store = _load_runs(rp, cid)
    active = next((r for r in store["runs"] if r.get("plan_id") == plan.get("id")
                   and r.get("status") in (executor.RUN_QUEUED, executor.RUN_RUNNING)
                   and r.get("id") in RUN_TASKS), None)
    if active:
        raise HTTPException(409, "该计划正在执行中，请等待完成或取消")
    _assert_batch_room()
    store, run = executor.create_run(store, plan, name=req.name)
    _save_runs(d, rp, store)
    task = asyncio.create_task(_run_plan_batch(cid, run["id"], req.api_key, req.model,
                                               _owner_id(request), _lib_autosave(request)))
    RUN_TASKS[run["id"]] = task
    return {"ok": True, "run": run, "progress": executor.progress(run)}


@app.get("/api/canvas/runs/{cid}")
async def canvas_runs_list(cid: str, request: Request):
    """批次运行记录（新→旧）：前端轮询执行进度用；服务重启遗留的批次自动复位为可重试。"""
    d, p = _runs_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    store = _load_runs(p, cid)
    fixed = executor.recover_stale(store, set(RUN_TASKS))
    if fixed is not store:
        _save_runs(d, p, fixed)
        store = fixed
    runs = [{**r, "progress": executor.progress(r)} for r in reversed(store["runs"])]
    return {"runs": runs, "total": len(runs)}


@app.post("/api/canvas/runs/{cid}/{run_id}/cancel")
async def canvas_run_cancel(cid: str, run_id: str, request: Request):
    """取消批次：中断当前生成，未完成步骤标 cancelled；已完成的结果保留。"""
    d, p = _runs_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    store = _load_runs(p, cid)
    run = executor.get_run(store, run_id)
    if not run:
        raise HTTPException(404, "批次不存在或已过期")
    if run.get("status") in executor.RUN_FINAL:
        return {"ok": True, "run": run, "progress": executor.progress(run)}
    RUN_CANCEL.add(run_id)
    task = RUN_TASKS.get(run_id)
    if task and not task.done():
        task.cancel()
    store, run = executor.cancel_run(store, run_id)
    _save_runs(d, p, store)
    return {"ok": True, "run": run, "progress": executor.progress(run)}


@app.post("/api/canvas/runs/{cid}/{run_id}/retry")
async def canvas_run_retry(cid: str, run_id: str, request: Request):
    """只重试失败步骤：failed → pending，已完成步骤不再重跑、已花额度不重复扣。"""
    d, p = _runs_path(cid)
    if not d or not p:
        raise HTTPException(404, "画布不存在或无权访问")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    store = _load_runs(p, cid)
    run = executor.get_run(store, run_id)
    if not run:
        raise HTTPException(404, "批次不存在或已过期")
    if run.get("status") in (executor.RUN_QUEUED, executor.RUN_RUNNING):
        raise HTTPException(409, "批次正在执行中")
    if not any(s.get("status") == executor.STEP_FAILED for s in (run.get("steps") or [])):
        raise HTTPException(400, "没有可重试的失败节点")
    _assert_batch_room()
    store, run = executor.retry_run(store, run_id)
    _save_runs(d, p, store)
    task = asyncio.create_task(_run_plan_batch(cid, run_id, str(body.get("api_key") or ""),
                                               str(body.get("model") or ""),
                                               _owner_id(request), _lib_autosave(request)))
    RUN_TASKS[run_id] = task
    return {"ok": True, "run": run, "progress": executor.progress(run)}


@app.get("/api/canvas/history/{cid}")
async def canvas_history(cid: str, request: Request):
    """画布云端历史版本列表（不含完整节点，只给摘要；取单个版本用 history/get）。"""
    d, p = _canvas_state_path(cid)
    if not d or not p or not p.is_file():
        raise HTTPException(404, "画布尚未保存到云端")
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "画布数据损坏")
    if cur.get("owner") and cur.get("owner") != _owner_id(request):
        raise HTTPException(403, "这张画布属于其他账号，无法查看")
    items = []
    hd = d / "history"
    for fp in sorted(hd.glob("h-*.json"), reverse=True) if hd.is_dir() else []:
        try:
            snap = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        st = snap.get("state") or {}
        items.append({"id": fp.stem, "saved_at": snap.get("saved_at") or 0,
                      "title": st.get("title") or "未命名画布",
                      "node_count": len(st.get("nodes") or []),
                      "edge_count": len(st.get("edges") or []),
                      "updated_at": st.get("updated_at") or 0})
    items.sort(key=lambda x: x["saved_at"], reverse=True)
    return {"items": items, "total": len(items), "max": CANVAS_HISTORY_MAX}


class CanvasHistoryIn(BaseModel):
    canvas_id: str = ""
    id: str = ""


@app.post("/api/canvas/history/restore")
async def canvas_history_restore(req: CanvasHistoryIn, request: Request):
    """一键回到某个历史版本（当前版本也会先留一份快照，可再切回来）。"""
    d, p = _canvas_state_path(req.canvas_id)
    if not d or not p or not p.is_file():
        raise HTTPException(404, "画布尚未保存到云端")
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "画布数据损坏")
    owner = _owner_id(request)
    if cur.get("owner") and cur.get("owner") != owner:
        raise HTTPException(403, "这张画布属于其他账号，无法操作")
    hid = re.sub(r"[^A-Za-z0-9_-]", "", req.id or "")[:60]
    if not hid or not hid.startswith("h-"):
        raise HTTPException(400, "缺少历史版本 id")
    fp = d / "history" / (hid + ".json")
    if not fp.is_file():
        raise HTTPException(404, "历史版本不存在或已清理")
    try:
        snap = json.loads(fp.read_text(encoding="utf-8"))
        st = snap.get("state") or {}
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "历史版本已损坏")
    if not isinstance(st.get("nodes"), list):
        raise HTTPException(404, "历史版本内容无效")
    raw_old = json.dumps(cur, ensure_ascii=False)
    new_state = {
        "canvas_id": req.canvas_id, "owner": owner,
        "title": str(st.get("title") or "未命名画布")[:40] or "未命名画布",
        "nodes": _canvas_norm_nodes(st.get("nodes") or []), "edges": st.get("edges") or [],
        "seq": int(st.get("seq") or 0), "view": st.get("view") or {},
        "timeline": st.get("timeline") or {}, "updated_at": time.time(),
    }
    p.write_text(json.dumps(new_state, ensure_ascii=False), encoding="utf-8")
    _canvas_keep_history(d, raw_old)
    return {"ok": True, "state": new_state, "restored": hid}


@app.get("/api/canvas/list")
async def canvas_list(request: Request):
    """我（当前账号）保存过的画布列表，按最近更新排序。"""
    owner = _owner_id(request)
    items: list[dict] = []
    for d in WORK_ROOT.glob("canvas-*"):
        p = d / "canvas.json"
        if not d.is_dir() or not p.is_file():
            continue
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (st.get("owner") or "") != owner:
            continue
        nodes = st.get("nodes") or []
        cover = ""
        for n in nodes:
            o = (n or {}).get("out") or {}
            if isinstance(o, dict) and o.get("url"):
                cover = o["url"]
                break
        items.append({"canvas_id": d.name, "title": st.get("title") or "未命名画布",
                      "updated_at": st.get("updated_at") or 0, "node_count": len(nodes),
                      "cover": cover})
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return {"items": items[:60], "total": len(items)}


# ---------------------------------------------------------------- 我的模板（按账号存云端，复用画布结构）

CANVAS_NODE_TYPES = {"text", "image", "video", "audio", "out"}
CANVAS_TPL_MAX = 30


class CanvasTemplateIn(BaseModel):
    id: str = ""
    name: str = ""
    nodes: list = Field(default_factory=list)
    edges: list = Field(default_factory=list)


class CanvasTemplateDelIn(BaseModel):
    id: str = ""


class CanvasTemplateRenameIn(BaseModel):
    id: str = ""
    name: str = ""


def _tpl_path(owner: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "", owner or "local")[:64] or "local"
    return WORK_ROOT / "_canvas_templates" / (safe + ".json")


def _tpl_read(owner: str) -> list[dict]:
    p = _tpl_path(owner)
    if not p.is_file():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    return [t for t in d if isinstance(t, dict)] if isinstance(d, list) else []


def _tpl_write(owner: str, items: list[dict]) -> None:
    p = _tpl_path(owner)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _tpl_num(v: object) -> float:
    try:
        n = float(v)  # type: ignore[arg-type]
    except Exception:
        return 0.0
    if n != n or n in (float("inf"), float("-inf")):
        return 0.0
    return round(max(-10000.0, min(10000.0, n)), 1)


def _tpl_clean(nodes: list, edges: list) -> tuple[list[dict], list[dict]]:
    """只保留节点结构、位置与参数；产物（out/vers/status）不进模板，套用后重新生成。"""
    out_nodes: list[dict] = []
    ids: set[str] = set()
    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        ty = n.get("type")
        nid = str(n.get("id") or "")
        if ty not in CANVAS_NODE_TYPES or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", nid) or nid in ids:
            continue
        raw = n.get("data") if isinstance(n.get("data"), dict) else {}
        try:
            data = json.loads(json.dumps(raw, ensure_ascii=False))
        except Exception:
            data = {}
        out_nodes.append({"id": nid, "type": ty,
                          "x": _tpl_num(n.get("x")), "y": _tpl_num(n.get("y")),
                          "data": data if isinstance(data, dict) else {}})
        ids.add(nid)
    out_edges: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for e in edges or []:
        if not isinstance(e, dict):
            continue
        a, b = str(e.get("from") or ""), str(e.get("to") or "")
        if a not in ids or b not in ids or a == b or (a, b) in seen:
            continue
        seen.add((a, b))
        eid = str(e.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", eid):
            eid = "e-" + uuid.uuid4().hex[:8]
        out_edges.append({"id": eid, "from": a, "to": b})
    return out_nodes, out_edges


@app.get("/api/canvas/templates")
async def canvas_templates(request: Request):
    """当前账号保存的「我的模板」列表（按最近更新排序）。"""
    items = _tpl_read(_owner_id(request))
    items.sort(key=lambda t: t.get("updated_at") or 0, reverse=True)
    return {"items": items[:50], "total": len(items)}


@app.post("/api/canvas/templates/save")
async def canvas_template_save(req: CanvasTemplateIn, request: Request):
    """把当前画布存成模板（同名不合并；带 id 则更新已有模板）。"""
    owner = _owner_id(request)
    name = re.sub(r"\s+", " ", (req.name or "").strip())[:24].strip()
    if not name:
        raise HTTPException(400, "模板名称不能为空")
    nodes, edges = _tpl_clean(req.nodes, req.edges)
    if not nodes:
        raise HTTPException(400, "画布还没有可保存的节点")
    if len(nodes) > 60 or len(edges) > 150:
        raise HTTPException(400, "模板过大（上限 60 个节点 / 150 条连线）")
    items = _tpl_read(owner)
    now = time.time()
    rid = re.sub(r"[^A-Za-z0-9_-]", "", req.id or "")[:40]
    tpl = next((t for t in items if t.get("id") == rid), None) if rid else None
    if tpl:
        tpl.update({"name": name, "nodes": nodes, "edges": edges, "updated_at": now})
    else:
        if len(items) >= CANVAS_TPL_MAX:
            raise HTTPException(400, f"模板太多了（上限 {CANVAS_TPL_MAX} 个），请先删除不用的模板")
        tpl = {"id": "tpl-" + uuid.uuid4().hex[:10], "name": name, "nodes": nodes, "edges": edges,
               "created_at": now, "updated_at": now}
        items.append(tpl)
    if len(json.dumps(tpl, ensure_ascii=False).encode("utf-8")) > 512 * 1024:
        raise HTTPException(400, "模板数据过大（上限 512KB）")
    _tpl_write(owner, items)
    return {"ok": True, "item": tpl, "total": len(items)}


@app.post("/api/canvas/templates/rename")
async def canvas_template_rename(req: CanvasTemplateRenameIn, request: Request):
    """给已保存的模板改名（不改变节点内容与创建时间）。"""
    owner = _owner_id(request)
    name = re.sub(r"\s+", " ", (req.name or "").strip())[:24].strip()
    if not name:
        raise HTTPException(400, "模板名称不能为空")
    rid = re.sub(r"[^A-Za-z0-9_-]", "", req.id or "")[:40]
    if not rid:
        raise HTTPException(400, "缺少模板 id")
    items = _tpl_read(owner)
    tpl = next((t for t in items if t.get("id") == rid), None)
    if not tpl:
        raise HTTPException(404, "模板不存在或已删除")
    tpl["name"] = name
    tpl["updated_at"] = time.time()
    _tpl_write(owner, items)
    return {"ok": True, "item": tpl, "total": len(items)}


@app.post("/api/canvas/templates/delete")
async def canvas_template_delete(req: CanvasTemplateDelIn, request: Request):
    owner = _owner_id(request)
    rid = (req.id or "").strip()
    items = _tpl_read(owner)
    left = [t for t in items if t.get("id") != rid]
    if not rid or len(left) == len(items):
        raise HTTPException(404, "模板不存在或已删除")
    _tpl_write(owner, left)
    return {"ok": True, "total": len(left)}


class CanvasSubIn(BaseModel):
    start: float = 0.0
    end: float = 0.0
    text: str = ""


class CanvasClipIn(BaseModel):
    node_id: str = ""
    file: str = ""               # 画布目录内的文件名（可用 node_id 兜底解析）
    start: float = 0.0           # 裁剪起点（秒）
    end: float = 0.0             # 裁剪终点（秒，0 = 到结尾）
    audio: str = ""              # 这一段的配音/旁白文件（画布目录内）
    narration: str = ""          # 旁白文案（未给自定义字幕时自动生成字幕）


class CanvasComposeIn(BaseModel):
    canvas_id: str = ""
    node_ids: list[str] | None = None
    clips: list[CanvasClipIn] | None = None   # 时间线精剪：给了就按它合成
    ratio: str = "16:9"
    resolution: str = "720p"
    transition: str = "cut"      # cut / fade
    subtitle: str = "zh"         # zh / none
    subtitle_style: str = "classic"
    subtitle_items: list[CanvasSubIn] | None = None  # 自定义逐句字幕时间轴
    bgm: str = ""                # 背景音乐（画布目录内）
    bgm_volume: float = 0.22
    label: bool = True
    clean_export: bool = False
    subtitle_pos: str = "bottom"     # bottom / middle / top
    subtitle_size: float = 1.0
    subtitle_bi: bool = False        # 中英双语字幕
    duck: bool = True                # 有旁白时自动压低 BGM
    voice_volume: float = 0.0        # 旁白统一音量倍率（0=不调整）


def _canvas_compose_timeline(d: Path, req: "CanvasComposeIn") -> dict:
    """时间线精剪导出：按 clips 顺序拼接，支持裁剪/配音/BGM/转场/字幕样式/自定义字幕。"""
    by_id: dict[str, dict] = {}
    sp = d / "canvas.json"
    if sp.is_file():
        try:
            for n in (json.loads(sp.read_text(encoding="utf-8")).get("nodes") or []):
                if isinstance(n, dict) and n.get("id"):
                    by_id[str(n["id"])] = n
        except Exception:
            by_id = {}
    clips: list[media.Clip] = []
    skipped = 0
    for item in (req.clips or []):
        fname = Path(item.file or "").name
        if not fname and item.node_id and item.node_id in by_id:
            out = by_id[item.node_id].get("out") or {}
            fname = Path(str(out.get("file") or "")).name
        fp = (d / fname) if fname else None
        if not fp or not fp.is_file():
            skipped += 1
            continue
        info = media.probe(fp)
        dur = float(info.get("duration") or 0)
        if dur <= 0.05:
            skipped += 1
            continue
        st = max(0.0, min(float(item.start or 0), max(0.0, dur - 0.2)))
        en = float(item.end or 0)
        if en <= 0:
            en = dur
        en = min(en, dur)
        if en - st < 0.15:
            skipped += 1
            continue
        audio = None
        if item.audio:
            af = d / Path(item.audio).name
            if af.is_file():
                audio = af
        clips.append(media.Clip(
            video=fp, audio=audio, narration=(item.narration or "").strip()[:300],
            duration=round(en - st, 3), index=len(clips) + 1,
            trim_start=round(st, 3), trim_end=round(en, 3),
        ))
    if not clips:
        raise media.MediaError("COMPOSING", "时间线上没有可导出的镜头：先运行出视频节点，或替换/恢复片段")
    bgm = None
    if req.bgm:
        bf = d / Path(req.bgm).name
        if bf.is_file():
            bgm = bf
    subs = None
    if req.subtitle_items is not None:
        subs = [(float(x.start or 0), float(x.end or 0), (x.text or "").strip())
                for x in req.subtitle_items]
        subs = [x for x in subs if x[2]]
    opts = media.ComposeOptions(
        ratio=req.ratio if req.ratio in media.TARGET else "16:9",
        resolution="1080p" if (req.resolution or "").lower() == "1080p" else "720p",
        subtitle="zh" if (req.subtitle or "zh") != "none" else "none",
        subtitle_style=req.subtitle_style if req.subtitle_style in media.SUBTITLE_THEMES else "classic",
        label=bool(req.label),
        transition="fade" if (req.transition or "").lower() == "fade" else "cut",
        fit_audio=True,
        bgm=bgm,
        bgm_volume=max(0.0, min(1.0, float(req.bgm_volume))),
        clean_export=bool(req.clean_export),
        subtitle_items=subs,
        subtitle_pos=req.subtitle_pos if req.subtitle_pos in ("bottom", "middle", "top") else "bottom",
        subtitle_size=max(0.6, min(2.0, float(req.subtitle_size or 1.0))),
        subtitle_bi=bool(req.subtitle_bi),
        duck=bool(req.duck),
        voice_volume=max(0.0, min(3.0, float(req.voice_volume or 0.0))),
    )
    wd = d / f"_timeline_{uuid.uuid4().hex[:8]}"
    # 每次导出用独立干净工作目录，避免并发导出互相覆盖、也避免残留中间文件污染画布目录
    try:
        out = media.compose(clips, opts, wd, FONT)
        final = d / "canvas-final.mp4"
        shutil.copyfile(Path(out["path"]), final)
        srt_dst = d / "canvas-subs.srt"
        srt_src = Path(out.get("srt") or "")
        has_srt = False
        if srt_src.is_file() and srt_src.stat().st_size > 0:
            shutil.copyfile(srt_src, srt_dst)
            has_srt = True
        else:
            srt_dst.unlink(missing_ok=True)
        ass_src = wd / "subs.ass"
        ass_dst = d / "canvas-subs.ass"
        if ass_src.is_file():
            shutil.copyfile(ass_src, ass_dst)
        else:
            ass_dst.unlink(missing_ok=True)
        clean_name = None
        clean_dst = d / "canvas-final-clean.mp4"
        if out.get("clean") and Path(out["clean"]).is_file():
            shutil.copyfile(Path(out["clean"]), clean_dst)
            clean_name = "canvas-final-clean.mp4"
        else:
            clean_dst.unlink(missing_ok=True)
    finally:
        shutil.rmtree(wd, ignore_errors=True)
    return {"out": out, "final": final, "srt": (srt_dst if has_srt else None),
            "clean": clean_name, "skipped": skipped, "clip_count": len(clips), "bgm": bgm is not None}


def _canvas_compose_sync(d: Path, vids: list[Path], out: Path) -> float:
    """把多个视频节点按顺序拼成一条成片：统一分辨率/帧率后 concat（无声，纯画面拼接）。"""
    first = media.probe(vids[0])
    w0 = int(first.get("width") or 1280) or 1280
    h0 = int(first.get("height") or 720) or 720
    if w0 >= h0:
        W = 1280
        H = max(2, int(round(W * h0 / w0 / 2) * 2))
    else:
        H = 1280
        W = max(2, int(round(H * w0 / h0 / 2) * 2))
    cmd = [media.FFMPEG, "-nostdin", "-y", "-hide_banner"]
    for p in vids:
        cmd += ["-i", str(p)]
    parts = []
    for i in range(len(vids)):
        parts.append(f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                     f"setsar=1,fps=24,format=yuv420p[v{i}]")
    if len(vids) == 1:
        fc = parts[0].replace("[v0]", "[v]")
    else:
        fc = ";".join(parts) + ";" + "".join(f"[v{i}]" for i in range(len(vids))) + \
             f"concat=n={len(vids)}:v=1:a=0[v]"
    cmd += ["-filter_complex", fc, "-map", "[v]", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-movflags", "+faststart", str(out)]
    r = media._run(cmd, timeout=420)
    if r.returncode != 0 or not out.is_file():
        tail = " | ".join((r.stderr or "").strip().splitlines()[-4:])
        raise RuntimeError("画布成片合成失败" + ("：" + tail if tail else ""))
    return round(media.duration_of(out, 0.0), 2)


@app.post("/api/canvas/compose")
async def canvas_compose(req: CanvasComposeIn, request: Request):
    """导出画布成片：带 clips 走时间线精剪（裁剪/排序/配音/BGM/字幕）；否则按视频节点从左到右直拼。"""
    d, p = _canvas_state_path(req.canvas_id)
    if not d:
        raise HTTPException(404, "画布不存在或已过期，请新建画布")
    if req.clips is not None:
        try:
            r = await asyncio.to_thread(_canvas_compose_timeline, d, req)
        except media.MediaError as exc:
            raise HTTPException(400, str(exc)[:400])
        except Exception as exc:  # noqa: BLE001
            logger.warning("画布时间线导出失败：%s", exc, exc_info=True)
            raise HTTPException(400, ("导出失败：" + str(exc))[:300])
        out = r["out"]
        try:
            _lib_save_generated(d, request, r["final"], prompt="画布时间线成片", category="final",
                                label="画布成片", source="画布时间线", engine="ffmpeg", model="",
                                ratio=req.ratio, media="video")
        except Exception:  # noqa: BLE001
            logger.warning("画布成片入库失败", exc_info=True)
        return {"ok": True, "url": _asset_url(d.name, "canvas-final.mp4"),
                "file": "canvas-final.mp4", "count": r["clip_count"], "skipped": r["skipped"],
                "duration": out["duration"], "mode": out["mode"], "note": out["note"],
                "size": out["size"], "width": out["width"], "height": out["height"],
                "bgm": r["bgm"],
                "srt_url": (_asset_url(d.name, r["srt"].name) if r["srt"] else None),
                "clean_url": (_asset_url(d.name, r["clean"]) if r["clean"] else None)}
    nodes: list = []
    if p and p.is_file():
        try:
            nodes = json.loads(p.read_text(encoding="utf-8")).get("nodes") or []
        except Exception:
            nodes = []
    vids: list[dict] = []
    seen: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict):
            continue
        out = n.get("out") or {}
        if not isinstance(out, dict) or out.get("kind") != "video":
            continue
        fname = Path(str(out.get("file") or "")).name
        fp = d / fname
        if not fname or not fp.is_file() or fname in seen:
            continue
        seen.add(fname)
        vids.append({"id": n.get("id") or "", "x": float(n.get("x") or 0),
                     "y": float(n.get("y") or 0), "path": fp})
    if req.node_ids:
        order = [str(x) for x in req.node_ids]
        picked = [v for v in vids if v["id"] in order]
        picked.sort(key=lambda v: order.index(v["id"]))
        if picked:
            vids = picked
        else:
            vids.sort(key=lambda v: (round(v["x"]), round(v["y"])))
    else:
        vids.sort(key=lambda v: (round(v["x"]), round(v["y"])))
    if not vids:
        raise HTTPException(400, "画布里还没有可导出的视频：先运行视频节点，或从创作台导入已有镜头")
    out = d / "canvas-final.mp4"
    try:
        dur = await asyncio.to_thread(_canvas_compose_sync, d, [v["path"] for v in vids], out)
    except Exception as exc:
        logger.warning("画布成片合成失败：%s", exc)
        raise HTTPException(400, str(exc)[:300])
    return {"ok": True, "url": f"/api/asset/{d.name}/{out.name}?v={int(time.time())}",
            "file": out.name, "count": len(vids), "duration": dur}


_CANVAS_UPLOAD_EXTS = {
    "video": {".mp4", ".webm", ".mov", ".m4v"},
    "audio": {".mp3", ".wav", ".m4a", ".aac", ".ogg"},
}


@app.post("/api/canvas/upload")
async def canvas_upload(request: Request, file: UploadFile = File(...), canvas_id: str = "",
                        kind: str = "video"):
    """时间线精剪：上传素材视频（替换镜头）或音频（配音/BGM）到画布目录。"""
    d = _session_dir(canvas_id)
    if not d:
        raise HTTPException(404, "画布不存在或已过期，请先新建画布")
    kind = "audio" if (kind or "").lower() == "audio" else "video"
    limit = 40 * 1024 * 1024 if kind == "audio" else 150 * 1024 * 1024
    ext = Path(file.filename or "").suffix.lower()
    allowed = _CANVAS_UPLOAD_EXTS[kind]
    if ext not in allowed:
        raise HTTPException(400, "只支持 " + " / ".join(sorted(allowed)) + (" 视频" if kind == "video" else " 音频"))
    data = await _read_limited(file, limit, f"文件过大（上限 {limit // 1048576}MB）")
    if not data:
        raise HTTPException(400, "文件是空的")
    sniff = _sniff_media(data)
    if _MEDIA_KIND_BY_SNIFF.get(sniff) != kind:
        raise HTTPException(400, "文件内容与扩展名不符，请上传真实的视频/音频文件")
    owner = _owner_id(request)
    _check_upload_quota(owner, len(data))
    name = f"up-{uuid.uuid4().hex[:10]}{ext}"
    dest = d / name
    dest.write_bytes(data)
    _record_upload(owner, len(data))
    return {"ok": True, "file": name, "url": _asset_url(d.name, name), "kind": kind,
            "media": kind, "duration": round(media.duration_of(dest, 0.0), 2)}


class CanvasImportIn(BaseModel):
    session_id: str = ""
    title: str = ""
    scenes: list[dict] | None = None  # 可选：创作台当前分镜（含旁白/画面/运镜提示词），优先于会话 meta


@app.post("/api/canvas/import-session")
async def canvas_import_session(req: CanvasImportIn, request: Request):
    """把创作台当前会话的镜头/首帧一键导入成一张新画布，用来在画布上精修、拼接、重生成。"""
    sd = _session_dir(req.session_id)
    if not sd:
        raise HTTPException(404, "会话不存在或已过期")
    info = _scan_assets(sd)
    idxs = sorted({int(k) for k in list(info["images"].keys()) + list(info["videos"].keys())
                   if str(k).isdigit()})
    if not idxs:
        raise HTTPException(400, "当前会话还没有可导入的画面或镜头，先生成几幕再来")
    owner = _owner_id(request)
    _check_owner_dir_quota(owner, "canvas")
    cid = "canvas-" + uuid.uuid4().hex[:10]
    cd = WORK_ROOT / cid
    cd.mkdir(parents=True, exist_ok=True)
    (cd / ".owner").write_text(owner, encoding="utf-8")
    nodes: list[dict] = []
    edges: list[dict] = []
    seq = 0
    n_vid = 0
    col_w = 350
    default_data = {"prompt": "", "text": "", "model": "", "ratio": "16:9", "duration": 5,
                    "resolution": "720p", "voice": "", "camera": "push"}
    try:
        scene_meta = (_load_meta(sd).get("scene") or {})
    except Exception:  # noqa: BLE001
        scene_meta = {}
    req_scenes: dict[str, dict] = {}
    for sc in (req.scenes or []):
        if not isinstance(sc, dict):
            continue
        try:
            si = int(sc.get("index") or 0)
        except (TypeError, ValueError):
            si = 0
        if si > 0:
            req_scenes[str(si)] = sc
    for i, idx in enumerate(idxs):
        vid = info["videos"].get(str(idx))
        img = info["images"].get(str(idx))
        seq += 1
        x = 70 + i * col_w
        y = 190
        sc_meta = req_scenes.get(str(idx)) or ((scene_meta.get(str(idx)) or {}) if isinstance(scene_meta, dict) else {})
        sc_prompt = str(sc_meta.get("image_prompt") or "").strip()[:600]
        sc_motion = str(sc_meta.get("motion_prompt") or "").strip()[:600]
        lead = None
        if vid and (sd / vid["name"]).is_file():
            dst = cd / f"src-{idx}.mp4"
            shutil.copyfile(sd / vid["name"], dst)
            nid = "v" + uuid.uuid4().hex[:6]
            nodes.append({"id": nid, "type": "video", "x": x, "y": y,
                          "data": dict(default_data, prompt=sc_motion or sc_prompt),
                          "out": {"kind": "video", "url": f"/api/asset/{cid}/{dst.name}",
                                  "file": dst.name, "duration": vid.get("duration") or 5},
                          "status": "ok", "note": f"创作台 · 第 {idx} 幕"})
            n_vid += 1
        elif img and (sd / img["name"]).is_file():
            dst = cd / f"src-{idx}.png"
            shutil.copyfile(sd / img["name"], dst)
            nid = "i" + uuid.uuid4().hex[:6]
            nodes.append({"id": nid, "type": "image", "x": x, "y": y,
                          "data": dict(default_data, ratio=info.get("ratio") or "16:9", prompt=sc_prompt),
                          "out": {"kind": "image", "url": f"/api/asset/{cid}/{dst.name}",
                                  "file": dst.name},
                          "status": "ok", "note": f"创作台 · 第 {idx} 幕首帧"})
        else:
            seq -= 1
            continue
        # 把这一幕的旁白/提示词也带到画布上（文本节点 → 画面/视频节点 → 输出）
        t_txt = str(sc_meta.get("narration") or sc_meta.get("image_prompt") or "").strip()[:300]
        if t_txt:
            tid = "t" + uuid.uuid4().hex[:6]
            first_next = x
            # 文本节点放在这一列左侧一点，避免和已有节点完全重叠
            nodes.append({"id": tid, "type": "text", "x": first_next, "y": y - 156,
                          "data": dict(default_data, text=t_txt),
                          "out": {"kind": "text", "text": t_txt},
                          "status": "ok", "note": f"创作台 · 第 {idx} 幕文案"})
            edges.append({"id": "e" + uuid.uuid4().hex[:6], "from": tid, "to": nid})
            lead = tid
        edges.append({"id": "e" + uuid.uuid4().hex[:6], "from": nid, "to": "out0"})
    if not nodes:
        raise HTTPException(400, "当前会话还没有可导入的画面或镜头，先生成几幕再来")
    out_node = {"id": "out0", "type": "out", "x": 70 + len(nodes) * col_w + 40, "y": 210,
                "data": dict(default_data), "out": None, "status": "idle", "note": ""}
    nodes.append(out_node)
    title = (req.title or f"创作台 · {len(nodes) - 1} 幕").strip()[:40]
    state = {"canvas_id": cid, "owner": _owner_id(request), "title": title,
             "nodes": nodes, "edges": edges, "seq": seq + 10, "view": {},
             "updated_at": time.time()}
    (cd / "canvas.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    # 播种初始意图图谱：从会话风格 / 各幕情绪·运镜抽出语义节点并做初步绑定。
    # 失败不影响导入本身（意图图谱是增量能力，旧数据没有也照常用）。
    seed_count = 0
    try:
        sm = _load_meta(sd)
        chars: list[str] = []
        for sc in (req.scenes or []):
            if isinstance(sc, dict):
                for ch in (sc.get("characters") or []):
                    if isinstance(ch, str) and ch.strip():
                        chars.append(ch.strip())
        seed = intents.seed_graph(cid, scene_meta, nodes, characters=chars,
                                  style=str(sm.get("style") or ""))
        if seed["intents"]:
            _save_intents(cd, cd / "intents.json", seed)
            seed_count = len(seed["intents"])
    except Exception:  # noqa: BLE001
        logger.warning("导入画布时播种意图图谱失败", exc_info=True)
    # 同步播种风格 DNA：从会话风格 / 分镜语义抽取一份可人工修正的风格基线。
    dna_seed_count = 0
    try:
        sm = _load_meta(sd)
        dseed = style_dna.seed_dna(cid, seed, scene_meta, style=str(sm.get("style") or ""))
        # 从节点提示词里补抽取显性关键词（色调/质感/运镜等）
        texts = []
        for n in nodes[:40]:
            if not isinstance(n, dict):
                continue
            texts.append(str(n.get("note") or ""))
            nd = n.get("data") or {}
            if isinstance(nd, dict):
                texts.append(str(nd.get("prompt") or nd.get("image_prompt") or ""))
        for key, val in style_dna.extract_from_text(" ".join(texts)).items():
            if not dseed["fields"].get(key):
                dseed["fields"][key] = val
        dseed["version"] = 1 if any(dseed["fields"].values()) else 0
        dseed["updated_at"] = time.time() if dseed["version"] else 0
        if dseed["version"]:
            _save_dna(cd, cd / "style_dna.json", dseed)
            dna_seed_count = sum(1 for v in dseed["fields"].values() if v)
    except Exception:  # noqa: BLE001
        logger.warning("导入画布时播种风格 DNA 失败", exc_info=True)
    return {"ok": True, "canvas_id": cid, "url": f"/canvas?c={cid}",
            "nodes": len(nodes), "videos": n_vid,
            "intents": seed_count, "style_dna": dna_seed_count}


def _canvas_nid(req: "CanvasNodeIn") -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", req.node_id or "")[:32] or uuid.uuid4().hex[:8]


def _canvas_ref_file(d: Path, name: str) -> Path | None:
    base = Path(str(name or "")).name
    if not base:
        return None
    p = _resolve_ref(d, base)
    if p:
        return p
    cand = (d / base).resolve()
    try:
        if cand.is_file() and cand.parent == d.resolve():
            return cand
    except OSError:
        return None
    return None


def _canvas_local_file(d: Path, name: str) -> Path | None:
    base = Path(str(name or "")).name
    if not base:
        return None
    cand = (d / base).resolve()
    try:
        if cand.is_file() and cand.parent == d.resolve():
            return cand
    except OSError:
        return None
    return None


def _canvas_ref_plan(d: Path, req: "CanvasNodeIn") -> tuple[Path | None, str]:
    """多图参考：按权重从高到低挑最多 4 张存在的图，拼成一张参考图。

    返回 (参考图路径, 提示词前缀)。权重越高越靠前，主参考图（角色）排最前，
    让免费引擎的铺底与厂商的 reference_image 都以主参考为准。
    """
    ROLE_LABEL = {"character": "角色形象", "style": "画风风格", "scene": "场景", "pose": "姿势动作"}
    picked: list[tuple[float, str, Path]] = []
    for r in (req.refs or [])[:4]:
        try:
            w = max(0.2, min(1.0, float(getattr(r, "weight", 0.8) or 0.8)))
        except (TypeError, ValueError):
            w = 0.8
        role = (getattr(r, "role", "") or "character").strip().lower()
        if role not in ROLE_LABEL:
            role = "character"
        p = _canvas_ref_file(d, getattr(r, "file", ""))
        if p and p.is_file():
            picked.append((w, role, p))
    if not picked:
        single = _canvas_ref_file(d, req.ref)
        return (single, "")
    # 主参考（character 且权重高）优先，其余按权重降序
    picked.sort(key=lambda x: (0 if x[1] == "character" else 1, -x[0]))
    picked = picked[:4]
    prefix = "多图参考（权重 0.2–1.0，越高越需保持一致）：" + "；".join(
        f"{ROLE_LABEL[role]} 权重 {w:.1f}" for w, role, _ in picked) + "。\n"
    main = picked[0][2]
    if len(picked) == 1:
        return main, prefix
    # 把多张拼成一张：等宽横排，稳定文件名（由文件名与权重决定，可复用）
    tag = "-".join(f"{p.stem}-{w:.1f}" for w, _, p in picked)
    tag = re.sub(r"[^A-Za-z0-9_.-]", "", tag)[:100]
    out = d / f"node-{_canvas_nid(req)}-mref-{tag}.png"
    try:
        if not out.is_file():
            w0, h0 = 512, 288
            chunks = []
            for _, _, p in picked:
                chunks += ["-i", str(p)]
            scale = ";".join(
                f"[{i}:v]scale={w0}:{h0}:force_original_aspect_ratio=increase,crop={w0}:{h0}[r{i}]"
                for i in range(len(picked)))
            stack = "".join(f"[r{i}]" for i in range(len(picked))) + f"hstack=inputs={len(picked)}[v]"
            cmd = [media.FFMPEG, "-nostdin", "-y", "-hide_banner", "-loglevel", "error"]
            cmd += chunks + ["-filter_complex", scale + ";" + stack,
                             "-map", "[v]", "-frames:v", "1", str(out)]
            r = media._run(cmd, timeout=30)
            if r.returncode != 0 or not out.is_file():
                out = main
    except Exception:  # noqa: BLE001
        out = main
    return out, prefix


def _canvas_seed(req: "CanvasNodeIn", k: int, total: int) -> int | None:
    if req.seed is not None:
        try:
            return int(req.seed) + k * 101
        except (TypeError, ValueError):
            pass
    if total <= 1:
        return None
    return (int(time.time() * 1000) % 9973) + k * 101 + 7


async def _canvas_exec_node(d: Path, req: "CanvasNodeIn", cfg: PipelineConfig, key: str,
                            progress=None, save=None) -> dict:
    """画布节点统一执行体（同步/异步共用）。progress(pct,msg)、save(path,prompt,meta)。"""
    kind = (req.kind or "image").lower()
    prompt = (req.prompt or req.text or "").strip()[:1800]
    if kind not in ("image", "audio", "video"):
        raise HTTPException(400, f"未知节点类型：{req.kind}")
    if not prompt:
        raise HTTPException(400, "请先写提示词")
    n_cands = max(1, min(4, int(req.candidates or 1)))
    nid = _canvas_nid(req)

    def prog(pct: int, msg: str) -> None:
        if progress:
            try:
                progress(pct, msg)
            except Exception:  # noqa: BLE001
                pass

    if kind == "image":
        ref_file, ref_prefix = _canvas_ref_plan(d, req)
        if ref_prefix:
            prompt = ref_prefix + (prompt or "")
        base = _node_name(req, "png")
        files: list[Path] = []
        eng = pipeline.engine_of(cfg, "image")
        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
            for k in range(n_cands):
                dest = d / (base if k == 0 else f"{Path(base).stem}-c{k + 1}.png")
                prog(int(10 + 70 * k / n_cands), f"正在生成画面 {k + 1}/{n_cands}…")
                try:
                    await pipeline._fetch_image(client, cfg, prompt, dest,
                                                seed=_canvas_seed(req, k, n_cands), ref=ref_file)
                except pipeline.PipelineError as exc:
                    raise HTTPException(400, str(exc))
                files.append(dest)
                if save:
                    save(dest, prompt, {"category": "canvas", "label": "画布出图",
                                        "engine": eng, "model": cfg.image_model, "media": "image"})
        prog(95, "画面已完成")
        out = {"url": _asset_url(d.name, files[0].name), "file": files[0].name,
               "engine": eng, "model": cfg.image_model}
        if n_cands > 1:
            out["candidates"] = [{"url": _asset_url(d.name, f.name), "file": f.name} for f in files]
        return out

    if kind == "audio":
        dest = d / _node_name(req, "mp3")
        text = (req.text or req.prompt or "").strip()[:600]
        try:
            speed = max(0.5, min(2.0, float(req.speed or 1.0)))
        except (TypeError, ValueError):
            speed = 1.0
        prog(20, "正在合成配音…")
        try:
            if pipeline.use_free(cfg.api_key, cfg.tts_model):
                await asyncio.to_thread(free_media.make_voice, dest, text, speed)
            else:
                payload = {"model": cfg.tts_model, "input": text,
                           "voice": req.voice or cfg.voice, "response_format": "mp3"}
                if abs(speed - 1.0) > 0.01:
                    payload["speed"] = round(speed, 2)
                async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
                    resp = await client.post(pipeline.SF_BASE + "/audio/speech", json=payload,
                                             headers=pipeline._auth(cfg.api_key))
                if not resp.is_success:
                    raise pipeline.PipelineError("GENERATING_AUDIO", f"配音失败（{resp.status_code}）")
                dest.write_bytes(resp.content)
        except pipeline.PipelineError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"配音失败：{exc}")
        eng_a = pipeline.engine_of(cfg, "audio")
        if save:
            save(dest, text[:200], {"category": "audio", "label": "画布配音",
                                    "engine": eng_a, "model": cfg.tts_model, "media": "audio"})
        prog(95, "配音已完成")
        return {"url": _asset_url(d.name, dest.name), "file": dest.name,
                "duration": round(media.duration_of(dest, max(1.0, req.duration)), 2),
                "engine": eng_a, "model": cfg.tts_model}

    # ---- video
    first = _canvas_local_file(d, req.first)
    last = _canvas_local_file(d, req.last)
    ref_file, ref_prefix = _canvas_ref_plan(d, req)
    if ref_prefix:
        prompt = ref_prefix + (prompt or "")
    dur = max(1.0, min(15.0, float(req.duration or 5)))
    base = _node_name(req, "mp4")
    files = []
    eng_v = pipeline.engine_of(cfg, "video")
    free_v = pipeline.use_free(cfg.api_key, cfg.video_model)
    video_prompt = pipeline.camera_hint(req.camera or "", 0, prompt or "slow cinematic camera move")
    for k in range(n_cands):
        dest = d / (base if k == 0 else f"{Path(base).stem}-c{k + 1}.mp4")
        seed = _canvas_seed(req, k, n_cands)
        scene = pipeline.Scene(
            index=1, narration="", image_prompt="", motion_prompt=prompt, duration=dur,
            image_path=first, end_image=last, ref_image=None, camera=req.camera or "", seed=seed,
        )
        prog(int(12 + 65 * k / n_cands), f"正在生成镜头 {k + 1}/{n_cands}…")
        try:
            async with VIDEO_GATE:
                if free_v:
                    # 免费引擎没有独立参考图通道：把参考图当首帧驱动画面，保持主体一致
                    if not first and ref_file:
                        scene.image_path = ref_file
                    await pipeline.render_video_free(cfg, scene, dest, video_prompt)
                else:
                    if ref_file:
                        scene.ref_image = ref_file
                    tmp_first = None
                    if not first and not ref_file:
                        tmp_first = d / f"node-{nid}-first.png"
                        async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
                            await pipeline._fetch_image(client, cfg, prompt, tmp_first, seed=seed)
                        scene.image_path = tmp_first
                    async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
                        try:
                            rid = await pipeline.submit_video(client, cfg, scene, video_prompt)
                        except pipeline.PipelineError as exc:
                            # 参考图降级后仍失败且没有首帧时，补一张首帧再试一次
                            if ref_file and not first and "images" not in str(exc).lower():
                                tmp_first = d / f"node-{nid}-first.png"
                                await pipeline._fetch_image(client, cfg, prompt, tmp_first, seed=seed)
                                scene.image_path = tmp_first
                                scene.ref_image = None
                                rid = await pipeline.submit_video(client, cfg, scene, video_prompt)
                            else:
                                raise
                        remote = await pipeline.poll_video(
                            client, cfg.api_key, rid, 1,
                            lambda s, m: prog(45, m or "厂商出片中…"), 1, 1)
                        await pipeline.download_video(client, cfg, scene, remote, dest)
        except pipeline.PipelineError as exc:
            raise HTTPException(400, str(exc))
        if not dest.is_file():
            raise HTTPException(500, "镜头生成失败：未产出文件")
        files.append(dest)
        if save:
            save(dest, prompt[:200], {"category": "canvas_video", "label": "画布视频",
                                      "engine": eng_v, "model": cfg.video_model, "media": "video"})
    prog(95, "镜头已完成")
    out = {"url": _asset_url(d.name, files[0].name), "file": files[0].name,
           "duration": round(media.duration_of(files[0], dur), 2),
           "engine": eng_v, "model": cfg.video_model}
    if n_cands > 1:
        out["candidates"] = [{"url": _asset_url(d.name, f.name), "file": f.name,
                              "duration": round(media.duration_of(f, dur), 2)} for f in files]
    return out


async def _run_canvas_job(job_id: str, d: Path, req: "CanvasNodeIn", cfg: PipelineConfig,
                          key: str, owner: str, autosave: bool) -> None:
    job = JOBS.get(job_id)
    if not job:
        return
    _CANVAS_CANCEL.discard(job_id)

    def save(path: Path, prompt: str, meta: dict) -> None:
        _lib_save_job(d, owner, autosave, path, prompt=prompt,
                      category=meta.get("category", "canvas"), label=meta.get("label", "画布"),
                      engine=meta.get("engine", ""), model=meta.get("model", ""),
                      ratio=cfg.ratio, source="画布", media=meta.get("media", ""))

    try:
        if job.get("status") == "cancelled" or job_id in _CANVAS_CANCEL:
            raise asyncio.CancelledError()
        job.update(status="queued", message="排队中，等待并发位…", progress=3)
        async with CANVAS_GATE:
            if job.get("status") == "cancelled" or job_id in _CANVAS_CANCEL:
                raise asyncio.CancelledError()
            job.update(status="running", message="生成中…", progress=8)
            _persist_jobs()
            res = await _canvas_exec_node(
                d, req, cfg, key,
                progress=lambda pct, msg: job.update(progress=max(0, min(99, int(pct))), message=msg),
                save=save)
        job.update(status="completed", message="完成", progress=100,
                   url=res.get("url"), file=res.get("file"), duration=res.get("duration"),
                   engine=res.get("engine"), model=res.get("model"),
                   candidates=res.get("candidates"))
        logger.info("画布任务 %s 完成（%s · %s）", job_id, req.kind, res.get("file"))
    except asyncio.CancelledError:
        job.update(status="cancelled", message="已取消", error="已取消")
    except HTTPException as exc:
        job.update(status="failed", error=str(exc.detail)[:300], message="生成失败")
        logger.warning("画布任务 %s 失败：%s", job_id, exc.detail)
    except pipeline.PipelineError as exc:
        job.update(status="failed", error=str(exc)[:300], message="生成失败")
        logger.warning("画布任务 %s 失败：%s", job_id, exc)
    except Exception as exc:  # noqa: BLE001
        job.update(status="failed", error=f"未知错误：{exc}"[:300], message="生成失败")
        logger.exception("画布任务 %s 未预期异常", job_id)
    finally:
        _CANVAS_CANCEL.discard(job_id)
        CANVAS_TASKS.pop(job_id, None)
        _persist_jobs()


@app.post("/api/canvas/node")
async def canvas_node(req: CanvasNodeIn, request: Request):
    """执行画布里的一个节点：同步兼容旧调用；background=True 时异步任务化（可取消/轮询/落盘恢复）。"""
    d = _session_dir(req.canvas_id)
    if not d:
        raise HTTPException(404, "画布不存在或已过期，请新建画布")
    key = normalize_api_key(req.api_key)
    cfg = _canvas_cfg(req, key)
    kind = (req.kind or "image").lower()
    prompt = (req.prompt or req.text or "").strip()[:1800]
    if kind in ("image", "video", "audio") and not prompt:
        raise HTTPException(400, "请先写提示词")

    if req.background:
        _assert_job_queue_room()
        job_id = uuid.uuid4().hex[:10]
        JOBS[job_id] = {
            "status": "queued", "message": "排队中…", "progress": 0, "index": 0,
            "canvas_id": d.name, "node_id": req.node_id, "kind": "canvas_" + kind,
            "created_at": int(time.time()), "url": None, "error": None, "duration": None,
            "engine": pipeline.engine_of(cfg, kind),
            "model": cfg.image_model if kind == "image" else (
                cfg.video_model if kind == "video" else cfg.tts_model),
            "owner": _owner_id(request), "autosave": _lib_autosave(request),
        }
        task = asyncio.create_task(_run_canvas_job(
            job_id, d, req, cfg, key, _owner_id(request), _lib_autosave(request)))
        CANVAS_TASKS[job_id] = task
        _persist_jobs()
        return {"job_id": job_id, "status": "queued", "canvas_id": d.name,
                "node_id": req.node_id, "kind": "canvas_" + kind,
                "engine": JOBS[job_id]["engine"], "model": JOBS[job_id]["model"]}

    def save_now(path: Path, prompt_: str, meta: dict) -> None:
        _lib_save_generated(d, request, path, prompt=prompt_,
                            category=meta.get("category", "canvas"), label=meta.get("label", "画布"),
                            source="画布", engine=meta.get("engine", ""), model=meta.get("model", ""),
                            ratio=cfg.ratio, media=meta.get("media", ""))

    return await _canvas_exec_node(d, req, cfg, key, save=save_now)


@app.post("/api/job/{job_id}/cancel")
async def job_cancel(job_id: str, request: Request):
    """取消画布异步任务（排队中直接取消；生成中打断任务并标记已取消）。"""
    job = JOBS.get(job_id)
    if not job or (auth.mode() != "dev" and (job.get("owner") or "") != _owner_id(request)):
        raise HTTPException(404, "任务不存在或已过期")
    if job.get("status") in ("completed", "failed", "cancelled"):
        return {"ok": True, "job_id": job_id, "status": job.get("status")}
    _CANVAS_CANCEL.add(job_id)
    if job.get("status") == "queued":
        job.update(status="cancelled", message="已取消", error="已取消")
    task = CANVAS_TASKS.get(job_id)
    if task and not task.done():
        task.cancel()
    else:
        job.update(status="cancelled", message="已取消", error="已取消")
    _persist_jobs()
    return {"ok": True, "job_id": job_id, "status": job.get("status")}


@app.get("/api/canvas/jobs/{cid}")
async def canvas_jobs(cid: str, request: Request):
    """画布最近的任务列表：刷新页面后接续轮询未完成任务 / 展示最近失败原因。"""
    # 不存在的画布（或已过期）返回空列表，保持旧行为；存在但不属于当前账号时 _session_dir 仍 404
    if not _session_dir(cid):
        return {"jobs": [], "total": 0}
    now = time.time()
    out = []
    for jid, job in JOBS.items():
        if job.get("canvas_id") != cid:
            continue
        if now - float(job.get("created_at") or 0) > RETENTION_SECONDS:
            continue
        out.append({"job_id": jid, **{k: job.get(k) for k in (
            "status", "message", "progress", "kind", "node_id", "url", "file", "duration",
            "error", "engine", "model", "candidates", "created_at")}})
    out.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return {"jobs": out[:80], "total": len(out)}


class CanvasExtendIn(BaseModel):
    canvas_id: str = ""
    node_id: str = ""
    file: str = ""               # 可选：直接指定画布里的视频文件
    prompt: str = ""
    model: str = ""
    ratio: str = "16:9"
    resolution: str = "720p"
    duration: float = 5.0
    camera: str = ""
    api_key: str = ""


@app.post("/api/canvas/extend")
async def canvas_extend(req: CanvasExtendIn, request: Request):
    """画布视频续写延长：抽当前视频末帧当首帧再生成一段，与原片无缝合成为新版本。"""
    d = _session_dir(req.canvas_id)
    if not d:
        raise HTTPException(404, "画布不存在或已过期")
    src = _canvas_local_file(d, req.file)
    if not src:
        sp = d / "canvas.json"
        if sp.is_file():
            try:
                for n in json.loads(sp.read_text(encoding="utf-8")).get("nodes") or []:
                    if isinstance(n, dict) and n.get("id") == req.node_id:
                        out = n.get("out") or {}
                        if out.get("kind") == "video":
                            src = _canvas_local_file(d, out.get("file") or "")
                        break
            except Exception:  # noqa: BLE001
                src = None
    if not src or not src.is_file():
        raise HTTPException(400, "当前节点还没有视频，先生成一段再续写")
    nid = re.sub(r"[^A-Za-z0-9_-]", "", req.node_id or "")[:32] or uuid.uuid4().hex[:8]
    tail = d / f"node-{nid}-tail.png"
    try:
        await asyncio.to_thread(media.last_frame, src, tail)
    except media.MediaError as exc:
        raise HTTPException(400, f"抽末帧失败：{exc}")
    key = normalize_api_key(req.api_key)
    dummy = CanvasNodeIn(canvas_id=req.canvas_id, node_id=nid, kind="video",
                         model=req.model, ratio=req.ratio or "16:9",
                         resolution=req.resolution or "720p", duration=req.duration or 5)
    cfg = _canvas_cfg(dummy, key)
    dur = max(1.0, min(12.0, float(req.duration or 5)))
    scene = pipeline.Scene(
        index=1, narration="", image_prompt="",
        motion_prompt=(req.prompt or "continue the motion smoothly, same subject and style"),
        duration=dur, image_path=tail, camera=req.camera or "")
    ts = int(time.time() * 1000)
    ext = d / f"node-{nid}-ext-{ts}.mp4"
    vprompt = pipeline.camera_hint(req.camera or "", 0,
                                   req.prompt or "continue the motion smoothly, same subject and style")
    eng = pipeline.engine_of(cfg, "video")
    try:
        async with VIDEO_GATE:
            if pipeline.use_free(cfg.api_key, cfg.video_model):
                await pipeline.render_video_free(cfg, scene, ext, vprompt)
            else:
                async with httpx.AsyncClient(timeout=pipeline.HTTP_TIMEOUT) as client:
                    rid = await pipeline.submit_video(client, cfg, scene, vprompt)
                    remote = await pipeline.poll_video(client, cfg.api_key, rid, 1,
                                                       lambda *_: None, 1, 1)
                    await pipeline.download_video(client, cfg, scene, remote, ext)
    except pipeline.PipelineError as exc:
        raise HTTPException(400, str(exc))
    if not ext.is_file():
        raise HTTPException(500, "续写失败：未产出文件")
    combined = d / f"node-{nid}-ext-{ts}-full.mp4"
    try:
        await asyncio.to_thread(_canvas_compose_sync, d, [src, ext], combined)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"续写拼接失败：{exc}")
    base_dur = round(media.duration_of(src, 0.0), 2)
    total = round(media.duration_of(combined, 0.0), 2)
    _lib_save_generated(d, request, combined, prompt=(req.prompt or "")[:200],
                        category="canvas_video", label="画布续写", source="画布",
                        engine=eng, model=cfg.video_model, ratio=cfg.ratio, media="video")
    return {"ok": True, "url": _asset_url(d.name, combined.name), "file": combined.name,
            "ext_url": _asset_url(d.name, ext.name), "ext_file": ext.name,
            "duration": total, "base_duration": base_dur, "engine": eng, "model": cfg.video_model,
            "canvas_id": d.name, "node_id": req.node_id}


@app.post("/api/subtitle/align")
async def subtitle_align(req: dict = None, request: Request = None):
    """按配音真实时长/静音检测生成字幕时间轴。请求：{canvas_id?, session_id?, entries:[{audio,text,start,duration}]}"""
    body = req or {}
    d = None
    for key in ("canvas_id", "session_id"):
        if body.get(key):
            d = _session_dir(str(body.get(key)))
            if d:
                break
    if not d:
        raise HTTPException(404, "画布/会话不存在或已过期")
    entries = body.get("entries") or []
    if not isinstance(entries, list) or not entries:
        raise HTTPException(400, "缺少要识别的字幕片段")
    items: list[dict] = []
    cursor = 0.0
    method = "proportional"
    for i, e in enumerate(entries[:60]):
        if not isinstance(e, dict):
            continue
        text = str(e.get("text") or "").strip()
        if not text:
            continue
        try:
            start = max(0.0, float(e.get("start") if e.get("start") is not None else cursor))
            dur = max(0.4, float(e.get("duration") or 0) or 0)
        except (TypeError, ValueError):
            start, dur = max(0.0, cursor), 0.0
        audio = _canvas_local_file(d, e.get("audio") or "") if e.get("audio") else None
        if audio and audio.is_file():
            tl = await asyncio.to_thread(media.speech_timeline, audio, text, start)
            if tl.get("method") == "silence":
                method = "silence"
            for it in tl.get("items") or []:
                items.append({"start": round(float(it["start"]), 2),
                              "end": round(float(it["end"]), 2), "text": it["text"]})
            cursor = max([it["end"] for it in items] + [start + dur])
            continue
        # 没有配音文件：按标点拆句并在片段时长内按字数分配
        chunks = media.split_subtitle_text(text) or [text]
        span = dur if dur > 0 else max(1.2, len(text) * 0.18)
        total_w = sum(max(1, len(c)) for c in chunks)
        cur = start
        for c in chunks:
            cd = span * max(1, len(c)) / total_w
            items.append({"start": round(cur, 2), "end": round(cur + max(0.25, cd), 2), "text": c})
            cur += cd
        cursor = max(cursor, cur)
    return {"ok": True, "items": items, "total": len(items), "method": method,
            "duration": round(cursor, 2)}


@app.post("/api/translate")
async def translate_api(req: dict = None, request: Request = None):
    """多语言版本：把文案/字幕翻译成目标语言（配置 LLM 走模型，否则离线轻量词表）。"""
    body = req or {}
    target = str(body.get("target") or "en").strip()[:12] or "en"
    lines_in = body.get("lines")
    if isinstance(lines_in, list):
        lines = [str(x or "") for x in lines_in][:60]
    else:
        text = str(body.get("text") or "")
        lines = [text] if text else []
    if not any(x.strip() for x in lines):
        raise HTTPException(400, "缺少要翻译的文案")
    out_lines: list[str] = []
    engine = "内置翻译"
    llm_req = body.get("llm")
    key = normalize_api_key(body.get("api_key") or "")
    try:
        cfg = resolve_llm(LLMIn(**(llm_req or {})), key) if llm_req else None
    except Exception:  # noqa: BLE001
        cfg = None
    if cfg:
        try:
            sysmsg = ("你是专业影视本地化译者。把用户给的每行文本翻译成目标语言，"
                      "只输出 JSON 字符串数组，顺序和行数保持一致，不要解释。")
            user = json.dumps({"target": target, "lines": lines}, ensure_ascii=False)
            resp = await llm_chat(cfg, [{"role": "system", "content": sysmsg},
                                        {"role": "user", "content": user}],
                                  temperature=0.2, max_tokens=1600)
            m = re.search(r"\[[\s\S]*\]", str(resp or ""))
            parsed = json.loads(m.group(0)) if m else None
            if isinstance(parsed, list) and len(parsed) >= len(lines):
                got = [str(x) for x in parsed[:len(lines)]]
                if all(got):
                    out_lines, engine = got, "模型翻译"
        except Exception as exc:  # noqa: BLE001
            logger.warning("模型翻译失败，回退离线词表：%s", exc)
    if not out_lines:
        out_lines = media.translate_lines(lines, target)
    return {"ok": True, "target": target, "lines": out_lines, "engine": engine,
            "source": lines, "total": len(out_lines)}


# ---------------------------------------------------------------- 角色库（形象/音色/语速绑定）
ROLES_DIR = WORK_ROOT / "_roles"
ROLE_MAX = 40


class RoleIn(BaseModel):
    id: str = ""
    name: str = ""
    voice: str = ""
    speed: float = 1.0
    prompt: str = ""
    ref_asset: str = ""          # 可选：资产库图片 id，复制为角色形象参考图（兼容旧单张）
    ref_assets: list[str] = []   # 多形象图：资产库图片 id 列表（最多 4 张）
    ref_weights: list[float] = []  # 与 ref_assets 对应的权重 0.2–1.0


class RoleIdIn(BaseModel):
    id: str = ""


def _roles_path(owner: str) -> Path:
    ROLES_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]", "", owner or "local")[:64] or "local"
    return ROLES_DIR / (safe + ".json")


def _roles_read(owner: str) -> list[dict]:
    p = _roles_path(owner)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _roles_write(owner: str, items: list[dict]) -> None:
    p = _roles_path(owner)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _role_public(r: dict) -> dict:
    return {"id": r.get("id"), "name": r.get("name") or "", "voice": r.get("voice") or "",
            "speed": float(r.get("speed") or 1.0), "prompt": r.get("prompt") or "",
            "ref": r.get("ref") or "", "refs": r.get("refs") or [],
            "created_at": r.get("created_at") or 0, "updated_at": r.get("updated_at") or 0}


@app.get("/api/roles")
async def roles_list(request: Request):
    owner = _owner_id(request)
    items = sorted(_roles_read(owner), key=lambda x: x.get("updated_at") or 0, reverse=True)
    return {"items": [_role_public(x) for x in items], "total": len(items), "max": ROLE_MAX}


@app.post("/api/roles/save")
async def role_save(req: RoleIn, request: Request):
    owner = _owner_id(request)
    name = re.sub(r"\s+", " ", str(req.name or "")).strip()[:16]
    if not name:
        raise HTTPException(400, "角色名称不能为空")
    voice = str(req.voice or "").strip()[:100]
    if not voice:
        raise HTTPException(400, "请选择角色的音色")
    try:
        speed = max(0.5, min(2.0, float(req.speed or 1.0)))
    except (TypeError, ValueError):
        speed = 1.0
    prompt = str(req.prompt or "").strip()[:400]
    with _lib_lock:
        items = _roles_read(owner)
        now = time.time()
        rid = re.sub(r"[^A-Za-z0-9_-]", "", req.id or "")[:24]
        hit = next((r for r in items if r.get("id") == rid), None) if rid else None
        if hit is None:
            if len(items) >= ROLE_MAX:
                raise HTTPException(400, f"角色库最多保存 {ROLE_MAX} 个角色")
            rid = "rl-" + uuid.uuid4().hex[:10]
            hit = {"id": rid, "created_at": now, "ref": ""}
            items.append(hit)
        elif any(r.get("name") == name and r.get("id") != rid for r in items):
            raise HTTPException(400, f"已有同名角色「{name}」")
        hit.update(name=name, voice=voice, speed=round(speed, 2), prompt=prompt, updated_at=now)
        # 可选形象参考图：从资产库复制（兼容旧单张 ref_asset，同时支持多张 ref_assets）
        ra = str(req.ref_asset or "").strip()
        ids: list[str] = [x for x in (list(req.ref_assets or []) + ([ra] if ra else []))
                          if isinstance(x, str) and x.strip()][:4]
        refs_new: list[dict] = []
        if ids:
            lib = _lib_read()
            ROLES_DIR.mkdir(parents=True, exist_ok=True)
            for i, aid in enumerate(ids):
                asset = next((e for e in lib if e.get("id") == aid.strip()
                              and e.get("owner") == owner), None)
                if not asset:
                    continue
                src = LIB_DIR / Path(asset.get("file", "")).name
                if not src.is_file():
                    continue
                ext = src.suffix.lower() or ".png"
                # 单张沿用旧文件名（向后兼容），多张才带序号
                suffix = "" if len(ids) == 1 else f"-{i}"
                dst = ROLES_DIR / f"{rid}{suffix}{ext}"
                shutil.copyfile(src, dst)
                try:
                    wt = max(0.2, min(1.0, float(req.ref_weights[i]))) if i < len(req.ref_weights) else 0.8
                except (TypeError, ValueError, IndexError):
                    wt = 0.8
                refs_new.append({"url": f"/api/roles/file/{rid}{suffix}{ext}",
                                 "file": dst.name, "weight": round(wt, 2)})
        if refs_new:
            refs_new.sort(key=lambda x: -x["weight"])
            hit["refs"] = refs_new
            hit["ref"] = refs_new[0]["url"]
        elif ids:
            hit["refs"] = []
        # 同名不允许（新建后检查）
        same = [r for r in items if r.get("name") == name]
        if len(same) > 1:
            if hit in items and hit is same[-1]:
                items.remove(hit)
            raise HTTPException(400, f"已有同名角色「{name}」")
        _roles_write(owner, items)
        return {"ok": True, "item": _role_public(hit), "total": len(items)}


@app.post("/api/roles/delete")
async def role_delete(req: RoleIdIn, request: Request):
    owner = _owner_id(request)
    rid = re.sub(r"[^A-Za-z0-9_-]", "", req.id or "")[:24]
    with _lib_lock:
        items = _roles_read(owner)
        hit = next((r for r in items if r.get("id") == rid), None)
        if not hit:
            raise HTTPException(404, "角色不存在或已删除")
        items = [r for r in items if r.get("id") != rid]
        _roles_write(owner, items)
        for fp in list(ROLES_DIR.glob(rid + ".*")) + list(ROLES_DIR.glob(rid + "-*.*")):
            if fp.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                try:
                    fp.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass
    return {"ok": True, "id": rid, "total": len(items)}


@app.get("/api/roles/file/{name}")
async def role_file(name: str):
    if not re.fullmatch(r"rl-[a-f0-9]{4,16}(?:-[0-3])?\.(?:png|jpg|jpeg|webp)", name or ""):
        raise HTTPException(404, "角色形象不存在")
    fp = ROLES_DIR / name
    if not fp.is_file():
        raise HTTPException(404, "角色形象不存在")
    mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "webp": "image/webp"}.get(fp.suffix.lower().lstrip("."), "application/octet-stream")
    return FileResponse(fp, media_type=mime, headers={"Cache-Control": "public, max-age=600"})


# ---------------------------------------------------------------- 分镜 AI 助手
class StoryboardIn(BaseModel):
    topic: str = Field(..., min_length=1, max_length=300)
    brief: str = ""
    purpose: str = "brand"
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: int = Field(3, ge=1, le=8)
    tone: str = "warm"
    roles: list[str] | None = None
    llm: LLMIn | None = None
    api_key: str = ""
    rewrite_index: int = 0
    existing: list[dict] = Field(default_factory=list)


_STORY_VARIANTS = [
    ("dramatic rim light, low angle composition", "换个角度，故事从这里展开。"),
    ("soft diffused daylight, close-up framing", "镜头拉近，细节浮现在眼前。"),
    ("over-the-shoulder view, warm golden tones", "光影一转，情绪有了新的方向。"),
    ("high angle wide shot, cool cinematic palette", "画面定格，余味留在最后一秒。"),
]


def _clean_scene_out(s: dict, idx: int) -> dict:
    return {
        "index": idx,
        "narration": str(s.get("narration") or "")[:300],
        "image_prompt": str(s.get("image_prompt") or "")[:600],
        "motion_prompt": str(s.get("motion_prompt") or "")[:600],
        "duration_seconds": float(s.get("duration_seconds") or s.get("duration") or 5),
        "camera": str(s.get("camera") or "缓慢推近")[:60],
        "shot": str(s.get("shot") or "中景")[:20],
    }


@app.post("/api/storyboard/assist")
async def storyboard_assist(req: StoryboardIn):
    """分镜 AI 助手：输入主题自动出分镜脚本/画面描述/台词；rewrite_index>0 时只重写这一镜。"""
    ctx = {"topic": req.topic.strip(), "brief": req.brief, "purpose": req.purpose,
           "style": req.style, "ratio": req.ratio, "scenes": req.scenes, "tone": req.tone,
           "roles": req.roles or []}
    n = int(req.scenes)
    llm_cfg = resolve_llm(req.llm, normalize_api_key(req.api_key))
    plan = None
    engine = "内置模板"
    if llm_cfg:
        try:
            plan = await agents.build_plan(
                ctx, llm_cfg,
                [r for r in ("director", "screenwriter", "storyboard")
                 if not req.roles or r in req.roles] or ["screenwriter", "storyboard"])
            engine = "模型生成"
        except Exception as exc:  # noqa: BLE001
            logger.warning("分镜助手模型调用失败，回退内置模板：%s", exc)
            plan = None
    if not plan or not plan.get("scenes"):
        plan = agents.fallback_plan(ctx)
        engine = "内置模板"
    src_scenes = list(plan.get("scenes") or [])
    if req.rewrite_index and 1 <= req.rewrite_index <= max(n, req.rewrite_index):
        idx = int(req.rewrite_index)
        existing = []
        for i, e in enumerate(req.existing or []):
            if isinstance(e, dict):
                existing.append(_clean_scene_out(e, i + 1))
        base = None
        if len(existing) >= idx and existing[idx - 1].get("image_prompt"):
            base = dict(existing[idx - 1])
        else:
            fb = agents.fallback_plan(ctx)
            sc = fb.get("scenes") or []
            if sc:
                pick = sc[(idx - 1) % len(sc)]
                base = _clean_scene_out(pick, idx)
        if base is None:
            base = {"index": idx, "narration": "", "image_prompt": req.topic,
                    "motion_prompt": "slow cinematic camera move", "duration_seconds": 5,
                    "camera": "缓慢推近", "shot": "中景"}
        # 重写：换一个视角的构图/光线描述与台词，并保证和原镜不同
        desc, line = _STORY_VARIANTS[(idx + int(time.time())) % len(_STORY_VARIANTS)]
        for attempt in range(len(_STORY_VARIANTS)):
            d2, l2 = _STORY_VARIANTS[(idx + attempt) % len(_STORY_VARIANTS)]
            if d2 != desc or l2 != base.get("narration"):
                desc, line = d2, l2
                break
        base["image_prompt"] = (str(base.get("image_prompt") or req.topic).rstrip(" ,") +
                                ", " + desc)[:600]
        base["motion_prompt"] = (str(base.get("motion_prompt") or "slow cinematic camera move") +
                                 ", gentle variation in movement and framing")[:600]
        base["narration"] = (line if line != base.get("narration") else line + "（新）")[:300]
        base["shot"] = ["特写", "近景", "中景", "全景"][idx % 4]
        base["camera"] = ["缓慢推近", "缓慢拉远", "横向跟拍", "轻微环绕"][idx % 4]
        base["index"] = idx
        if len(existing) >= n:
            scenes = existing[:n]
            scenes[idx - 1] = base
        else:
            scenes = [base]
        return {"ok": True, "engine": engine, "scenes": scenes, "rewritten": idx,
                "total": len(scenes)}
    scenes = [_clean_scene_out(s, i + 1) for i, s in enumerate(src_scenes[:max(n, len(src_scenes))])]
    # 模型少给时用模板补齐到用户要求的幕数
    while len(scenes) < n:
        fb = agents.fallback_plan({**ctx, "scenes": n})
        add = fb["scenes"][len(scenes) % len(fb["scenes"])]
        scenes.append(_clean_scene_out(add, len(scenes) + 1))
    scenes = scenes[:n]
    return {"ok": True, "engine": engine, "scenes": scenes, "total": len(scenes),
            "director": plan.get("director") or {}}



# ---------------------------------------------------------------- 剧本级 Agent（P13）
class ScriptIn(BaseModel):
    script: str = Field(..., min_length=1, max_length=8000)
    title: str = ""
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: int = Field(3, ge=1, le=8)
    tone: str = "warm"
    auto_roles: bool = False      # 缺失角色自动建角色卡（默认音色）
    llm: LLMIn | None = None
    api_key: str = ""


class ScriptCanvasIn(BaseModel):
    title: str = "未命名剧本"
    style: str = "cinematic"
    ratio: str = "16:9"
    scenes: list[dict] = Field(default_factory=list)
    characters: list[dict] = Field(default_factory=list)


def _script_role_match(roles: list[dict], name: str) -> dict | None:
    nm = str(name or "").strip()
    if not nm:
        return None
    for r in roles:
        if r.get("name") == nm:
            return r
    for r in roles:
        rn = str(r.get("name") or "")
        if rn and len(rn) >= 2 and (rn in nm or nm in rn):
            return r
    return None


def _script_char_public(c: dict, role: dict | None, idx: int) -> dict:
    out = dict(c)
    hint = str(out.get("voice_hint") or "")
    voice = (role or {}).get("voice") or out.get("suggested_voice") or agents._voice_for_hint(hint, idx)
    out["voice"] = voice
    out["suggested_voice"] = voice
    out["matched"] = bool(role)
    out["created"] = False
    out["role_id"] = (role or {}).get("id") or ""
    out["role_name"] = (role or {}).get("name") or ""
    out["speed"] = float((role or {}).get("speed") or 1.0)
    out["role_prompt"] = str((role or {}).get("prompt") or "")[:200]
    refs = []
    for x in ((role or {}).get("refs") or []):
        u = str(x.get("url") or "")
        if u:
            refs.append({"url": u, "file": str(x.get("file") or Path(u).name),
                         "weight": float(x.get("weight") or 0.8), "role": "character"})
    if not refs and (role or {}).get("ref"):
        refs.append({"url": role["ref"], "file": Path(role["ref"]).name,
                     "weight": 0.9, "role": "character"})
    out["refs"] = refs
    out["ref"] = refs[0]["url"] if refs else ""
    return out


def _script_attach_roles(chars: list[dict], owner: str, auto_create: bool) -> tuple[list[dict], int, int]:
    """把角色表与角色库对齐；auto_create 时缺的自动建卡（无形象图，用建议音色）。"""
    with _lib_lock:
        roles = _roles_read(owner)
        matched = created = 0
        out: list[dict] = []
        for i, c in enumerate(chars or []):
            nm = str(c.get("name") or "").strip()[:16]
            if not nm:
                continue
            made = False
            role = _script_role_match(roles, nm)
            if role is None and auto_create and len(roles) < ROLE_MAX:
                voice = c.get("suggested_voice") or agents._voice_for_hint(c.get("voice_hint") or "", i)
                now = time.time()
                role = {"id": "rl-" + uuid.uuid4().hex[:10], "name": nm, "voice": voice,
                        "speed": 1.0, "prompt": str(c.get("appearance") or c.get("description") or "")[:400],
                        "ref": "", "refs": [], "created_at": now, "updated_at": now}
                roles.append(role)
                created += 1
                made = True
            if role is not None:
                matched += 1
            pub = _script_char_public(c, role, i)
            pub["created"] = made
            out.append(pub)
        if created:
            _roles_write(owner, roles)
        return out, matched, created


@app.post("/api/script/breakdown")
async def script_breakdown(req: ScriptIn, request: Request):
    """剧本级 Agent：长文本/脚本 → 标题、人物表、逐幕分镜（对白自动保留角色）。"""
    text = str(req.script or "").strip()
    if not text:
        raise HTTPException(400, "请先粘贴剧本或文案")
    owner = _owner_id(request)
    cfg = resolve_llm(req.llm, normalize_api_key(req.api_key))
    ctx = {"title": req.title.strip()[:20], "style": req.style or "cinematic",
           "ratio": req.ratio or "16:9", "scenes": req.scenes, "tone": req.tone or "warm"}
    try:
        data = await agents.breakdown_script(text, ctx, cfg)
    except Exception as exc:  # noqa: BLE001
        logger.warning("剧本拆解异常，回退规则拆解：%s", exc)
        data = agents.fallback_script(text, ctx)
    chars, matched, created = _script_attach_roles(data.get("characters") or [], owner, bool(req.auto_roles))
    data["characters"] = chars
    by_name = {c["name"]: c for c in chars}
    for sc in data.get("scenes") or []:
        names = [n for n in (sc.get("characters") or []) if n in by_name]
        if not names and sc.get("dialogue"):
            names = []
            for d in sc["dialogue"]:
                if d.get("speaker") in by_name and d["speaker"] not in names:
                    names.append(d["speaker"])
        sc["characters"] = names[:4]
        primary = by_name.get(names[0]) if names else None
        sc["voice"] = (primary or {}).get("voice") or ""
        sc["role"] = primary["name"] if primary else ""
    data.update(ok=True, roles_matched=matched, roles_created=created, auto_roles=bool(req.auto_roles),
                total=len(data.get("scenes") or []))
    return data


class ScriptSceneRewriteIn(BaseModel):
    scene: dict = Field(default_factory=dict)
    script: str = ""
    style: str = "cinematic"
    ratio: str = "16:9"
    tone: str = "warm"
    instruction: str = ""
    llm: LLMIn | None = None
    api_key: str = ""


_SCRIPT_ALT_LOOKS = [
    ("dramatic rim light, low angle composition, stronger depth", "slow orbit around the subject, rim light shifting, ends on a heroic low angle"),
    ("soft diffused daylight, close-up framing, shallow focus", "slow push in toward the subject, soft light bloom, ends on a tight close-up"),
    ("over-the-shoulder view, warm golden tones, layered foreground", "lateral tracking shot, warm highlights drifting, ends on a balanced two-shot"),
    ("high angle wide shot, cool cinematic palette, negative space", "camera tilts up slowly revealing the environment, cool haze, ends on a wide hold"),
    ("mirror reflection composition, neon accent light, moody contrast", "handheld drift around the subject, neon reflections flicker, ends on a steady medium frame"),
    ("backlit silhouette, volumetric haze, epic scale", "crane shot rising from low to high, backlight flaring, ends on a distant wide frame"),
]
_SCRIPT_ALT_CAMS = [("环绕主体", "orbit"), ("缓慢推近", "push"), ("向右横摇", "pan_r"), ("上摇跟拍", "tilt_up"), ("手持轻晃", "handheld"), ("升降", "crane")]


@app.post("/api/script/rewrite-scene")
async def script_rewrite_scene(req: ScriptSceneRewriteIn):
    """剧本分镜精修：只换这一幕的画面方案（构图/光线/运镜），保留台词、对白与出场角色。"""
    src = req.scene if isinstance(req.scene, dict) else {}
    narration = str(src.get("narration") or "").strip()
    old_prompt = str(src.get("image_prompt") or "").strip()
    old_motion = str(src.get("motion_prompt") or "").strip()
    if not narration and not old_prompt:
        raise HTTPException(400, "这一幕缺少旁白与画面提示词，无法重写")
    base_prompt = re.split(r", alternate take \d+:", old_prompt)[0].strip(" ,") or "cinematic film still"
    result = None
    engine = "内置模板"
    cfg = resolve_llm(req.llm, normalize_api_key(req.api_key))
    if cfg is not None:
        try:
            sysmsg = "你是电影分镜师，只输出 JSON，不要解释。保留原台词与出场角色，只给同一幕换一个明显不同的画面方案。"
            user = (f"风格：{req.style}；画幅：{req.ratio}。\n原画面提示词：{base_prompt}\n"
                    f"原运镜：{old_motion}\n补充要求：{req.instruction or '（无）'}\n"
                    "只输出 JSON：{\"image_prompt\":\"english prompt\",\"motion_prompt\":\"english prompt with one camera move\","
                    "\"shot\":\"远景/全景/中景/近景/特写\",\"camera\":\"运镜中文简述\",\"camera_key\":\"push/pull/pan_l/pan_r/tilt_up/tilt_down/orbit/follow/handheld/zoom_in/crane/static 之一\",\"emotion\":\"情绪\"}")
            raw = await llm_chat(cfg, [{"role": "system", "content": sysmsg}, {"role": "user", "content": user}],
                                 temperature=0.8, max_tokens=900)
            m = re.search(r"\{[\s\S]*\}", str(raw or ""))
            j = json.loads(m.group(0)) if m else None
            if isinstance(j, dict) and str(j.get("image_prompt") or "").strip():
                result = j
                engine = "模型重写"
        except Exception as exc:  # noqa: BLE001
            logger.warning("单幕重写模型失败，回退模板：%s", exc)
    if result is None:
        # 从当前 alternate take 序号换成另一个（take 号是 1 起，idx 是 0 起），保证每次点「换个画面」都不一样
        n_alt = len(_SCRIPT_ALT_LOOKS)
        m = re.search(r", alternate take (\d+):", old_prompt)
        cur_take = int(m.group(1)) if m else 0
        idx = int(time.time() * 1000) % n_alt
        if cur_take and idx == cur_take - 1:
            idx = (idx + 1) % n_alt
        look, motion = _SCRIPT_ALT_LOOKS[idx]
        cam_cn, cam_key = _SCRIPT_ALT_CAMS[idx]
        result = {
            "image_prompt": f"{base_prompt}, alternate take {idx + 1}: {look}",
            "motion_prompt": motion,
            "shot": ["中景", "近景", "全景", "远景", "特写", "中景"][idx],
            "camera": cam_cn, "camera_key": cam_key, "emotion": "换一种画面方案",
        }
    out = dict(src)
    out.update({
        "image_prompt": str(result.get("image_prompt") or base_prompt)[:600],
        "motion_prompt": str(result.get("motion_prompt") or old_motion or "slow push in, gentle light, quiet ending")[:600],
        "shot": str(result.get("shot") or src.get("shot") or "中景")[:20],
        "camera": str(result.get("camera") or src.get("camera") or "缓慢推近")[:40],
        "camera_key": str(result.get("camera_key") or src.get("camera_key") or "push")[:20],
        "emotion": str(result.get("emotion") or src.get("emotion") or "")[:40],
        "narration": narration,
        "dialogue": src.get("dialogue") or [],
        "characters": src.get("characters") or [],
        "index": src.get("index") or 1,
    })
    return {"ok": True, "scene": out, "engine": engine, "rewritten": True}


@app.post("/api/script/to-canvas")
async def script_to_canvas(req: ScriptCanvasIn, request: Request):
    """把剧本拆解结果落成一张新画布：文本 → 画面 → 镜头，旁白配音独立节点，角色参考图自动绑定。"""
    owner = _owner_id(request)
    scenes = [s for s in (req.scenes or []) if isinstance(s, dict)]
    if not scenes:
        raise HTTPException(400, "缺少分镜，请先拆解剧本")
    scenes = scenes[:8]
    _check_owner_dir_quota(owner, "canvas")
    cid = "canvas-" + uuid.uuid4().hex[:10]
    cd = WORK_ROOT / cid
    cd.mkdir(parents=True, exist_ok=True)
    (cd / ".owner").write_text(owner, encoding="utf-8")
    # 角色形象参考图复制进画布目录，节点 refs 直接可执行
    role_refs: dict[str, list[dict]] = {}
    refs_bound = 0
    for c in (req.characters or []):
        if not isinstance(c, dict):
            continue
        nm = str(c.get("name") or "").strip()
        rid = re.sub(r"[^A-Za-z0-9_-]", "", str(c.get("role_id") or ""))[:24]
        if not nm or not rid:
            continue
        role = next((r for r in _roles_read(owner) if r.get("id") == rid), None)
        if not role:
            continue
        items = []
        for i, x in enumerate((role.get("refs") or [])[:4]):
            fname = Path(str(x.get("file") or "")).name
            src = ROLES_DIR / fname
            if not fname or not src.is_file():
                continue
            ext = src.suffix.lower() if src.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") else ".png"
            dst = cd / f"ref-{rid}-{i}{ext}"
            try:
                shutil.copyfile(src, dst)
            except Exception:  # noqa: BLE001
                continue
            items.append({"file": dst.name, "url": f"/api/asset/{cid}/{dst.name}",
                          "role": "character", "weight": float(x.get("weight") or 0.8)})
        if not items and role.get("ref"):
            fname = Path(role["ref"]).name
            src = ROLES_DIR / fname
            if src.is_file():
                dst = cd / f"ref-{rid}{src.suffix.lower() or '.png'}"
                try:
                    shutil.copyfile(src, dst)
                    items.append({"file": dst.name, "url": f"/api/asset/{cid}/{dst.name}",
                                  "role": "character", "weight": 0.9})
                except Exception:  # noqa: BLE001
                    pass
        if items:
            role_refs[nm] = items
            refs_bound += len(items)

    default_data = {"prompt": "", "text": "", "model": "", "ratio": req.ratio or "16:9",
                    "duration": 5, "resolution": "720p", "voice": "", "camera": "push",
                    "speed": 1, "refs": []}
    nodes: list[dict] = []
    edges: list[dict] = []
    for i, sc in enumerate(scenes):
        x = 70 + i * 380
        speech = str(sc.get("narration") or "").strip()[:300]
        dlg = [d for d in (sc.get("dialogue") or []) if isinstance(d, dict)]
        if not speech and dlg:
            speech = "\n".join(f"{d.get('speaker', '')}：{d.get('line', '')}" for d in dlg)
        prompt = str(sc.get("image_prompt") or speech or req.title)[:600]
        motion = str(sc.get("motion_prompt") or "slow push in, gentle light, quiet ending")[:600]
        names = [n for n in (sc.get("characters") or []) if n in role_refs]
        refs: list[dict] = []
        for nm in names[:2]:
            refs.extend(role_refs[nm])
        refs = refs[:4]
        cam = str(sc.get("camera_key") or "")
        if cam not in pipeline.CAMERAS:
            cam = {"缓慢推近": "push", "缓慢拉远": "pull", "横向跟拍": "pan_r", "向右横摇": "pan_r",
                   "环绕主体": "orbit", "轻微环绕": "orbit", "跟随": "follow", "手持轻晃": "handheld",
                   "上摇跟拍": "tilt_up", "下摇": "tilt_down", "固定机位": "static"}.get(str(sc.get("camera") or ""), "push")
        dur = max(1.0, min(15.0, float(sc.get("duration_seconds") or 5)))
        tid, iid, vid, aid = f"t{i + 1}", f"i{i + 1}", f"v{i + 1}", f"a{i + 1}"
        nodes.append({"id": tid, "type": "text", "x": x, "y": 30,
                      "data": dict(default_data, text=speech or prompt),
                      "out": {"kind": "text", "text": speech or prompt}, "status": "ok",
                      "note": f"剧本 · 第 {i + 1} 幕 台词"})
        nodes.append({"id": iid, "type": "image", "x": x, "y": 200,
                      "data": dict(default_data, prompt=prompt, ratio=req.ratio or "16:9", refs=refs),
                      "out": None, "status": "idle", "note": f"剧本 · 第 {i + 1} 幕 画面"})
        nodes.append({"id": vid, "type": "video", "x": x, "y": 540,
                      "data": dict(default_data, prompt=motion, camera=cam, duration=dur,
                                   resolution="720p", refs=refs),
                      "out": None, "status": "idle", "note": f"剧本 · 第 {i + 1} 幕 镜头"})
        nodes.append({"id": aid, "type": "audio", "x": x + 200, "y": 40,
                      "data": dict(default_data, text=speech, voice=str(sc.get("voice") or ""), speed=1),
                      "out": None, "status": "idle", "note": f"剧本 · 第 {i + 1} 幕 配音"})
        edges.append({"id": "e" + uuid.uuid4().hex[:6], "from": tid, "to": aid})
        edges.append({"id": "e" + uuid.uuid4().hex[:6], "from": iid, "to": vid})
        edges.append({"id": "e" + uuid.uuid4().hex[:6], "from": vid, "to": "out0"})
    out_x = 70 + len(scenes) * 380 + 40
    nodes.append({"id": "out0", "type": "out", "x": out_x, "y": 560,
                  "data": dict(default_data), "out": None, "status": "idle", "note": ""})
    state = {"canvas_id": cid, "owner": owner, "title": (req.title or "剧本分镜").strip()[:40],
             "nodes": nodes, "edges": edges, "seq": len(nodes) + 10, "view": {},
             "timeline": {}, "updated_at": time.time()}
    (cd / "canvas.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "canvas_id": cid, "url": f"/canvas?c={cid}", "nodes": len(nodes),
            "edges": len(edges), "scenes": len(scenes), "refs_bound": refs_bound}


# ---------------------------------------------------------------- BGM / 音效素材库
AUDIO_LIB_DIR = WORK_ROOT / "_audio"
AUDIO_BGM_ITEMS = [
    {"key": "calm", "name": "舒缓 Calm", "desc": "柔和和弦，适合叙事/口播垫乐"},
    {"key": "upbeat", "name": "活力 Upbeat", "desc": "明亮节奏，适合产品/社媒"},
    {"key": "ambient", "name": "氛围 Ambient", "desc": "低沉空间感，适合空镜/转场"},
    {"key": "warm", "name": "温暖 Warm", "desc": "暖色和声，适合情感/品牌"},
]
AUDIO_SFX_ITEMS = [
    {"key": "ding", "name": "提示音 Ding", "desc": "轻快提示音，适合字幕/要点出现"},
    {"key": "pop", "name": "弹跳 Pop", "desc": "短促弹跳，适合转场点缀"},
    {"key": "whoosh", "name": "嗖声 Whoosh", "desc": "掠过声，适合镜头切换"},
    {"key": "boom", "name": "重音 Boom", "desc": "低沉重击，适合强调开场"},
]


class AudioGenIn(BaseModel):
    kind: str = "bgm"             # bgm / sfx
    style: str = "calm"
    duration: float = 12.0
    save: bool = False            # 是否同时存入我的资产库


class CanvasAudioIn(BaseModel):
    canvas_id: str = ""
    session_id: str = ""
    kind: str = "bgm"             # bgm / sfx
    style: str = "calm"
    duration: float = 12.0
    target: str = ""              # 可选：直接指定目标文件名


def _audio_lib_name(kind: str, style: str, duration: float = 12.0) -> tuple[str, str]:
    if kind == "sfx":
        k = style if style in {x["key"] for x in AUDIO_SFX_ITEMS} else "ding"
        return k, f"sfx-{k}.mp3"
    k = style if style in {x["key"] for x in AUDIO_BGM_ITEMS} else "calm"
    d = max(6, min(30, int(float(duration or 12))))
    return k, f"bgm-{k}-{d}s.mp3"


async def _audio_lib_ensure(kind: str, style: str, duration: float = 12.0) -> tuple[Path, str, str, float]:
    AUDIO_LIB_DIR.mkdir(parents=True, exist_ok=True)
    k, fname = _audio_lib_name(kind, style, duration)
    fp = AUDIO_LIB_DIR / fname
    if not fp.is_file():
        try:
            if kind == "sfx":
                await asyncio.to_thread(free_media.make_sfx, fp, k)
            else:
                await asyncio.to_thread(free_media.make_bgm, fp, k, float(duration or 12))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"生成音频素材失败：{exc}")
    return fp, k, fname, round(media.duration_of(fp, 0.0), 2)


@app.get("/api/audio/library")
async def audio_library_list():
    return {"bgm": AUDIO_BGM_ITEMS, "sfx": AUDIO_SFX_ITEMS,
            "note": "内置免版权素材：本地合成，不花额度；可用于时间线 BGM 或镜头音效"}


@app.get("/api/audio/file/{name}")
async def audio_library_file(name: str):
    if not re.fullmatch(r"(?:bgm|sfx)-[a-z0-9]+(?:-\d+s)?\.mp3", name or ""):
        raise HTTPException(404, "音频素材不存在")
    fp = AUDIO_LIB_DIR / name
    if not fp.is_file():
        raise HTTPException(404, "音频素材不存在")
    return FileResponse(fp, media_type="audio/mpeg",
                        headers={"Cache-Control": "public, max-age=86400", "Accept-Ranges": "bytes"})


@app.post("/api/audio/library/generate")
async def audio_library_generate(req: AudioGenIn, request: Request):
    kind = "sfx" if (req.kind or "").lower() == "sfx" else "bgm"
    fp, k, fname, dur = await _audio_lib_ensure(kind, req.style, req.duration)
    item = None
    if req.save:
        label = next((x["name"] for x in (AUDIO_SFX_ITEMS if kind == "sfx" else AUDIO_BGM_ITEMS)
                      if x["key"] == k), k)
        item = _lib_add_owner(fp, _owner_id(request),
                              prompt=("音效" if kind == "sfx" else "背景音乐") + " · " + label,
                              category="audio", label=label, source="素材库",
                              engine="free", model="", media="audio",
                              origin=f"audio-lib/{fname}")
    return {"ok": True, "kind": kind, "style": k, "file": fname,
            "url": f"/api/audio/file/{fname}", "duration": dur, "name": fname,
            "item": item}


@app.post("/api/canvas/apply-audio")
async def canvas_apply_audio(req: CanvasAudioIn, request: Request):
    """把内置 BGM / 音效复制到画布（或会话）目录：BGM 存为 bgm.mp3，音效存为 sfx-*.mp3。"""
    d = _session_dir(req.canvas_id) or _session_dir(req.session_id)
    if not d:
        raise HTTPException(404, "画布/会话不存在或已过期")
    kind = "sfx" if (req.kind or "").lower() == "sfx" else "bgm"
    fp, k, fname, dur = await _audio_lib_ensure(kind, req.style, req.duration)
    if kind == "bgm":
        dst = d / "bgm.mp3"
        shutil.copyfile(fp, dst)
        if req.session_id and not req.canvas_id:
            _remember(d, 0, bgm=dst.name)
    else:
        dst = d / f"sfx-{k}-{int(time.time() * 1000) % 1000000}.mp3"
        shutil.copyfile(fp, dst)
    return {"ok": True, "kind": kind, "style": k, "file": dst.name,
            "url": _asset_url(d.name, dst.name), "duration": round(media.duration_of(dst, dur), 2)}


# ---------------------------------------------------------------- 只读分享链接
SHARE_DIR = WORK_ROOT / "_shares"
SHARE_MAX = 100


class ShareCreateIn(BaseModel):
    kind: str = "canvas"         # canvas / final / template
    canvas_id: str = ""
    session_id: str = ""
    template_id: str = ""
    file: str = ""               # final 时可指定成片文件名（默认 final.mp4 / canvas-final.mp4）


class ShareDelIn(BaseModel):
    token: str = ""


def _share_path(token: str) -> Path | None:
    tok = re.sub(r"[^a-z0-9-]", "", (token or "").lower())
    if not re.fullmatch(r"sh-[a-f0-9]{8,16}", tok):
        return None
    return SHARE_DIR / (tok + ".json")


def _share_public(data: dict) -> dict:
    out = {"token": data.get("token"), "kind": data.get("kind"),
           "title": data.get("title") or "未命名分享", "created_at": data.get("created_at") or 0}
    for k in ("state", "template", "url", "duration", "file", "canvas_id", "session_id"):
        if k in data and data.get(k) not in (None, ""):
            out[k] = data[k]
    tok = str(out.get("token") or "")
    if out.get("kind") == "final" and out.get("file"):
        # 成片只通过分享 token 的只读媒体路由访问，不再暴露受保护的 /api/asset
        out["url"] = f"/api/share/{tok}/asset/{out['file']}"
    if out.get("kind") == "canvas" and isinstance(out.get("state"), dict):
        state = dict(out["state"])
        nodes = []
        for n in state.get("nodes") or []:
            if not isinstance(n, dict):
                continue
            n = dict(n)
            o = n.get("out")
            if isinstance(o, dict) and o.get("url"):
                m = re.match(r"/api/asset/[^/]+/([A-Za-z0-9_.-]{1,80})", str(o.get("url")))
                if m:
                    o = dict(o)
                    o["url"] = f"/api/share/{tok}/asset/{m.group(1)}"
                    n["out"] = o
            nodes.append(n)
        state["nodes"] = nodes
        out["state"] = state
    return out


def _share_asset_names(data: dict) -> set[str]:
    """分享画布允许公开读取的文件集合：只放行节点产出里引用到的媒体文件名。"""
    names: set[str] = set()
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    for n in state.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        outs = [n.get("out")] + list(n.get("vers") or [])
        for o in outs:
            if not isinstance(o, dict):
                continue
            for u in (o.get("url"),):
                if u:
                    m = re.search(r"/api/asset/[^/]+/([A-Za-z0-9_.-]{1,80})", str(u))
                    if m:
                        names.add(m.group(1))
            f = o.get("file")
            if isinstance(f, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", f):
                names.add(f)
    return names


@app.post("/api/share/create")
async def share_create(req: ShareCreateIn, request: Request):
    owner = _owner_id(request)
    SHARE_DIR.mkdir(parents=True, exist_ok=True)
    kind = (req.kind or "canvas").lower()
    token = "sh-" + uuid.uuid4().hex[:10]
    data: dict = {"token": token, "kind": kind, "owner": owner, "created_at": time.time()}
    if kind == "canvas":
        d, p = _canvas_state_path(req.canvas_id)
        if not d or not p or not p.is_file():
            raise HTTPException(404, "画布尚未保存到云端")
        st = json.loads(p.read_text(encoding="utf-8"))
        if st.get("owner") and st.get("owner") != owner:
            raise HTTPException(403, "只能分享自己的画布")
        data.update(title=st.get("title") or "未命名画布", canvas_id=req.canvas_id,
                    state={"title": st.get("title") or "未命名画布",
                           "nodes": st.get("nodes") or [], "edges": st.get("edges") or [],
                           "seq": st.get("seq") or 0, "view": st.get("view") or {},
                           "timeline": st.get("timeline") or {}})
    elif kind == "final":
        d = _session_dir(req.session_id)
        if not d:
            raise HTTPException(404, "会话不存在或已过期")
        meta = _load_meta(d)
        if meta.get("owner") and meta.get("owner") != owner:
            raise HTTPException(403, "只能分享自己的成片")
        cand = _canvas_local_file(d, req.file) if req.file else None
        if not cand:
            for nm in ("final.mp4", "canvas-final.mp4"):
                f = d / nm
                if f.is_file():
                    cand = f
                    break
        if not cand or not cand.is_file():
            raise HTTPException(400, "还没有可分享的成片，先合成一次")
        data.update(title=(meta.get("topic") or "创作成片").strip()[:60], session_id=d.name,
                    file=cand.name, url=f"/api/asset/{d.name}/{cand.name}",
                    duration=round(media.duration_of(cand, 0.0), 2))
    elif kind == "template":
        owner_tpls = _tpl_read(owner)
        tid = str(req.template_id or "").strip()
        hit = next((t for t in owner_tpls if t.get("id") == tid), None)
        if not hit:
            raise HTTPException(404, "模板不存在或不属于当前账号")
        data.update(title=hit.get("name") or "我的模板",
                    template={"name": hit.get("name") or "我的模板",
                              "nodes": hit.get("nodes") or [], "edges": hit.get("edges") or []})
    else:
        raise HTTPException(400, "不支持的分享类型")
    existing = list(SHARE_DIR.glob("*.json"))
    if len(existing) >= SHARE_MAX:
        # 清掉最旧分享，避免无限增长
        old = sorted(existing, key=lambda x: x.stat().st_mtime)[:max(1, len(existing) - SHARE_MAX + 1)]
        for fp in old:
            fp.unlink(missing_ok=True)
    (_share_path(token)).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "token": token, "kind": kind, "title": data["title"],
            "url": f"/share?t={token}"}


@app.get("/api/share/list")
async def share_list(request: Request):
    owner = _owner_id(request)
    items = []
    if SHARE_DIR.is_dir():
        for fp in SHARE_DIR.glob("sh-*.json"):
            try:
                d = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if d.get("owner") != owner:
                continue
            items.append({"token": d.get("token"), "kind": d.get("kind"),
                          "title": d.get("title") or "未命名分享",
                          "created_at": d.get("created_at") or 0,
                          "url": f"/share?t={d.get('token')}"})
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return {"items": items[:60], "total": len(items)}


@app.get("/api/share/{token}/asset/{name}")
async def share_asset(token: str, name: str):
    """公开只读分享媒体：仅放行该分享实际引用的媒体文件，不暴露会话内其他内容。"""
    fp = _share_path(token)
    if not fp or not fp.is_file():
        raise HTTPException(404, "分享链接不存在或已取消")
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "分享内容已损坏")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name) or ".." in name:
        raise HTTPException(400, "非法文件名")
    kind = data.get("kind")
    if kind == "final":
        if name != data.get("file"):
            raise HTTPException(404, "文件不存在")
        dir_name = str(data.get("session_id") or "")
    elif kind == "canvas":
        if name not in _share_asset_names(data):
            raise HTTPException(404, "文件不存在")
        dir_name = str(data.get("canvas_id") or "")
    else:
        raise HTTPException(404, "文件不存在")
    d = _session_dir(dir_name)
    if not d:
        raise HTTPException(404, "共享内容已过期")
    p = (d / name).resolve()
    if d.resolve() not in p.parents or not p.is_file() or p.suffix.lower() not in _ASSET_EXTS:
        raise HTTPException(404, "文件不存在")
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".mp3": "audio/mpeg", ".wav": "audio/wav",
            ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
            ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
            ".srt": "text/plain; charset=utf-8"}.get(p.suffix.lower(), "application/octet-stream")
    return FileResponse(p, media_type=mime, headers={"Accept-Ranges": "bytes",
                                                    "Cache-Control": "public, max-age=600"})


@app.get("/api/share/{token}")
async def share_get(token: str):
    fp = _share_path(token)
    if not fp or not fp.is_file():
        raise HTTPException(404, "分享链接不存在或已取消")
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "分享内容已损坏")
    return {"ok": True, **_share_public(data)}


@app.post("/api/share/delete")
async def share_delete(req: ShareDelIn, request: Request):
    fp = _share_path(req.token)
    if not fp or not fp.is_file():
        raise HTTPException(404, "分享链接不存在或已取消")
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    if data.get("owner") != _owner_id(request):
        raise HTTPException(403, "只能取消自己的分享")
    fp.unlink(missing_ok=True)
    return {"ok": True, "token": req.token}


# 静态资源与首页：放在最后，避免覆盖 API 路由
app.mount("/assets", StaticFiles(directory=str(STATIC / "assets")), name="assets")
app.mount("/vendor", StaticFiles(directory=str(STATIC / "vendor")), name="vendor")

NO_STORE = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}


@app.get("/app.js")
async def app_js():
    return FileResponse(STATIC / "app.js", media_type="application/javascript", headers=NO_STORE)


@app.get("/cloud.js")
async def cloud_js():
    return FileResponse(STATIC / "cloud.js", media_type="application/javascript", headers=NO_STORE)


@app.get("/styles.css")
async def styles_css():
    return FileResponse(STATIC / "styles.css", media_type="text/css", headers=NO_STORE)


@app.get("/canvas")
async def canvas_page():
    return FileResponse(STATIC / "canvas.html", headers=NO_STORE)


@app.get("/canvas.js")
async def canvas_js():
    return FileResponse(STATIC / "canvas.js", media_type="application/javascript", headers=NO_STORE)


@app.get("/canvas.css")
async def canvas_css():
    return FileResponse(STATIC / "canvas.css", media_type="text/css", headers=NO_STORE)


@app.get("/share")
async def share_page():
    return FileResponse(STATIC / "share.html", headers=NO_STORE)


@app.get("/legal")
async def legal_page():
    return FileResponse(STATIC / "legal.html", headers=NO_STORE)


@app.get("/share.js")
async def share_js():
    return FileResponse(STATIC / "share.js", media_type="application/javascript", headers=NO_STORE)


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers=NO_STORE)


@app.on_event("startup")
async def startup():
    logger.info("服务启动，工作目录 %s，字体 %s，ffmpeg %s",
                WORK_ROOT, FONT, media.FFMPEG)
