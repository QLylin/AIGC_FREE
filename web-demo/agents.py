"""多角色策划 Agent：导演 → 编剧 → 分镜设计 → 抽卡 → 音频设计。

每个角色都是一次独立的模型调用，输出结构化 JSON；角色之间通过"上一环节的产出"
串起来，而不是让模型自由发挥。这样每一步都可单测、可重跑、可人工改写。

未配置模型密钥时走内置模板（fallback），保证没有 Key 也能看到完整方案结构。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Callable

import httpx

from llm import LLMConfig, chat_json

ROLES = [
    {"key": "director",     "name": "导演",     "desc": "定创意方向、视觉基调与叙事结构"},
    {"key": "screenwriter", "name": "编剧",     "desc": "写逐幕旁白与情绪节奏"},
    {"key": "storyboard",   "name": "分镜设计", "desc": "拆镜头、写画面与运镜提示词"},
    {"key": "casting",      "name": "抽卡",     "desc": "每幕给多个视觉候选，你来挑"},
    {"key": "audio",        "name": "音频设计", "desc": "定音色、语速与字幕策略"},
]

VOICES = [
    {"id": "FunAudioLLM/CosyVoice2-0.5B:anna",     "label": "Anna · 女声自然", "gender": "女"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:bella",    "label": "Bella · 女声温柔", "gender": "女"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:claire",   "label": "Claire · 女声沉稳", "gender": "女"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:diana",    "label": "Diana · 女声活力", "gender": "女"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:david",    "label": "David · 男声磁性", "gender": "男"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:benjamin", "label": "Benjamin · 男声播报", "gender": "男"},
]

STYLE_EN = {
    "cinematic": "cinematic film still", "anime": "anime key visual",
    "realistic": "photorealistic", "pixel": "pixel art",
    "watercolor": "watercolor painting",
}
TONE_CN = {
    "professional": "专业沉稳", "friendly": "活泼亲和", "warm": "温情叙事",
    "hype": "激昂促销", "none": "无旁白",
}
PURPOSE_CN = {
    "brand": "品牌宣传", "product": "产品带货", "edu": "知识科普",
    "story": "故事短片", "social": "社媒日常",
}

ProgressCB = Callable[[str, str], None]


class AgentError(Exception):
    def __init__(self, role: str, message: str):
        self.role = role
        super().__init__(message)


def _ctx_text(ctx: dict) -> str:
    lines = [
        f"创意主题：{ctx.get('topic', '')}",
        f"用户补充描述：{ctx.get('brief') or '（无）'}",
        f"用途：{PURPOSE_CN.get(ctx.get('purpose', ''), ctx.get('purpose', ''))}",
        f"视觉风格：{ctx.get('style', '')}",
        f"画幅：{ctx.get('ratio', '16:9')}",
        f"分镜数量：{int(ctx.get('scenes') or 3)} 幕",
        f"旁白语气：{TONE_CN.get(ctx.get('tone', ''), ctx.get('tone', ''))}",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ 五个角色的提示词
DIRECTOR_SYS = "你是资深短片导演，负责定创意方向。只输出 JSON，不要任何解释文字。"
DIRECTOR_USER = """{ctx}

请给出导演层面的创意方案，只输出 JSON：
{{"logline":"一句话故事内核（中文，30 字内）","visual_tone":"视觉基调，写清色温、光影、质感","structure":["开场：…","推进：…","收束：…"],"audience_hook":"前三秒抓住观众的钩子"}}"""

SCRIPT_SYS = "你是短视频编剧，只写能直接配音的中文旁白。只输出 JSON，不要解释。"
SCRIPT_USER = """{ctx}

导演阐述：
logline：{logline}
结构：{structure}

请按 {n} 幕写旁白，只输出 JSON：
{{"scenes":[{{"index":1,"narration":"中文旁白，1~2 句，口语化，不要出现『第一幕』这类词","emotion":"这一幕的情绪"}}]}}
共 {n} 幕，index 从 1 连续编号。若旁白语气是「无旁白」，narration 写空字符串。"""

STORYBOARD_SYS = "你是电影分镜师，只输出 JSON，不要解释。image_prompt 与 motion_prompt 必须是英文。"
STORYBOARD_USER = """{ctx}

导演视觉基调：{visual_tone}
各幕旁白：
{script_lines}

请为每一幕设计镜头，只输出 JSON：
{{"scenes":[{{"index":1,"shot":"远景/全景/中景/近景/特写","camera":"运镜方式，中文简述","image_prompt":"english prompt: subject, action, setting, composition, lighting, color temperature, style keywords","motion_prompt":"english prompt: subject motion + one camera move + lighting + ending state","duration_seconds":5}}]}}
要求：
1. 画面风格统一为 {style}，每幕出现相同的风格关键词，保证主体一致。
2. image_prompt 只描述静态画面，不写运镜；motion_prompt 必须含一个明确运镜。
3. 共 {n} 幕，index 从 1 连续编号。"""

CASTING_SYS = "你是视觉抽卡师，为同一幕设计多个差异明显的画面方案。只输出 JSON，不要解释。"
CASTING_USER = """{ctx}

各幕基础画面提示词：
{image_lines}

请为每一幕给出 2 个差异明显的候选方案（构图、光线、色调、镜头焦段至少两项不同），只输出 JSON：
{{"scenes":[{{"index":1,"variants":[{{"label":"A · 冷调雨夜","image_prompt":"english prompt"}},{{"label":"B · 暖调霓虹","image_prompt":"english prompt"}}]}}]}}
每幕 2 个候选，label 用中文短语点明差异，image_prompt 为英文。"""

AUDIO_SYS = "你是声音设计师，只输出 JSON，不要解释。"
AUDIO_USER = """{ctx}

各幕旁白：
{script_lines}

可选音色（voice_id 只能从中选一个）：
{voice_list}

请给出声音方案，只输出 JSON：
{{"voice_id":"从候选里选一个","voice_reason":"为什么选这个音色","pace":"语速与停顿建议","bgm":"配乐氛围建议","subtitle":"字幕策略","note":"混音注意事项"}}"""


def _as_list(value) -> list:
    return value if isinstance(value, list) else []


def _pick(d: dict, *keys, default=""):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", []):
            return v
    return default


# ------------------------------------------------------------------ 单角色执行
async def run_role(role: str, ctx: dict, plan: dict, cfg: LLMConfig | None,
                   client: httpx.AsyncClient | None) -> dict:
    """执行一个角色，返回该角色的原始结构化输出。"""
    n = int(ctx.get("scenes") or 3)
    base = dict(ctx=ctx, n=n, style=STYLE_EN.get(ctx.get("style", ""), ctx.get("style", "")),
                ratio=ctx.get("ratio", "16:9"))

    if cfg is None:
        raise AgentError(role, "未配置模型密钥，无法运行策划 Agent")

    if role == "director":
        return await chat_json(cfg, DIRECTOR_SYS, DIRECTOR_USER.format(**base), client=client)

    if role == "screenwriter":
        director = plan.get("director") or {}
        return await chat_json(cfg, SCRIPT_SYS, SCRIPT_USER.format(
            **base,
            logline=director.get("logline", ctx.get("topic", "")),
            structure=" / ".join(_as_list(director.get("structure")))[:300],
        ), client=client)

    if role == "storyboard":
        script = plan.get("screenwriter") or {}
        lines = "\n".join(
            f"{i}. {s.get('narration', '')}" for i, s in enumerate(_as_list(script.get("scenes")), 1)
        ) or "（无旁白，按主题叙事推进）"
        return await chat_json(cfg, STORYBOARD_SYS, STORYBOARD_USER.format(
            **base,
            visual_tone=(plan.get("director") or {}).get("visual_tone", ""),
            script_lines=lines,
        ), client=client)

    if role == "casting":
        scenes = plan.get("scenes") or []
        image_lines = "\n".join(f"{i}. {s.get('image_prompt', '')}" for i, s in enumerate(scenes, 1))
        return await chat_json(cfg, CASTING_SYS, CASTING_USER.format(
            **base, image_lines=image_lines or ctx.get("topic", ""),
        ), client=client)

    if role == "audio":
        script = plan.get("screenwriter") or {}
        lines = "\n".join(
            f"{i}. {s.get('narration', '')}" for i, s in enumerate(_as_list(script.get("scenes")), 1)
        ) or "（无旁白）"
        voice_list = " / ".join(f"{v['id']}（{v['label']}）" for v in VOICES)
        return await chat_json(cfg, AUDIO_SYS, AUDIO_USER.format(
            **base, script_lines=lines, voice_list=voice_list,
        ), client=client)

    raise AgentError(role, f"未知角色：{role}")


# ------------------------------------------------------------------ 归一化与合并
def _normalize_scene(index: int, src: dict, narration: str = "") -> dict:
    return {
        "index": index,
        "narration": str(narration or src.get("narration") or "")[:300],
        "emotion": str(src.get("emotion") or "")[:40],
        "shot": str(src.get("shot") or "中景")[:20],
        "camera": str(src.get("camera") or "缓慢推近")[:60],
        "image_prompt": str(src.get("image_prompt") or "")[:600],
        "motion_prompt": str(src.get("motion_prompt") or "")[:600],
        "duration_seconds": float(src.get("duration_seconds") or src.get("duration") or 5),
        "variants": [],
        "variant": 0,
    }


def _pad_scenes(plan: dict, scenes: list, want: int) -> list:
    """模型少给分镜时，用编剧旁白 + 通用英文提示词补齐到目标幕数。"""
    src = (plan.get("screenwriter") or {}).get("scenes") or []
    tone = (plan.get("director") or {}).get("visual_tone") or "cinematic, warm light"
    out = list(scenes)
    for i in range(len(out), want):
        narration = src[i]["narration"] if i < len(src) else ""
        out.append(_normalize_scene(i + 1, {
            "shot": "中景",
            "camera": "缓慢推近",
            "image_prompt": (
                f"cinematic film still, {narration or plan.get('director', {}).get('logline', 'mood shot')}, "
                f"{tone}, soft natural lighting, 35mm, shallow depth of field"
            ),
            "motion_prompt": "slow push in, gentle light shift, quiet ending frame",
            "duration_seconds": 5,
        }, narration))
    return out


def merge_role(plan: dict, role: str, out: dict) -> dict:
    """把角色输出合并进 plan，返回用于前端展示的 trace 条目。"""
    n = len(plan.get("scenes") or [])
    if role == "director":
        plan["director"] = {
            "logline": str(_pick(out, "logline", "concept", default=""))[:200],
            "visual_tone": str(_pick(out, "visual_tone", "tone", default=""))[:200],
            "structure": [str(x)[:120] for x in _as_list(_pick(out, "structure", "beats", default=[]))][:6],
            "audience_hook": str(_pick(out, "audience_hook", "hook", default=""))[:200],
        }
        d = plan["director"]
        text = f"内核：{d['logline']}\n视觉基调：{d['visual_tone']}\n结构：{' → '.join(d['structure'])}\n钩子：{d['audience_hook']}"
        return {"role": role, "title": "导演阐述", "text": text, "data": d}

    if role == "screenwriter":
        raw = _as_list(_pick(out, "scenes", "script", default=[]))
        plan["screenwriter"] = {"scenes": [
            {"index": i + 1, "narration": str(s.get("narration") or "")[:300],
             "emotion": str(s.get("emotion") or "")[:40]}
            for i, s in enumerate(raw) if isinstance(s, dict)
        ]}
        # 合并进主 scenes（若分镜还没跑，先按编剧结果建骨架）
        if not plan.get("scenes"):
            plan["scenes"] = [
                _normalize_scene(i + 1, s, s.get("narration", ""))
                for i, s in enumerate(plan["screenwriter"]["scenes"])
            ]
        else:
            for i, s in enumerate(plan["scenes"]):
                if i < len(plan["screenwriter"]["scenes"]):
                    s["narration"] = plan["screenwriter"]["scenes"][i]["narration"]
                    s["emotion"] = plan["screenwriter"]["scenes"][i]["emotion"]
        lines = "\n".join(f"{s['index']}. {s['narration']}" for s in plan["screenwriter"]["scenes"])
        return {"role": role, "title": "编剧脚本", "text": lines, "data": plan["screenwriter"]}

    if role == "storyboard":
        raw = _as_list(_pick(out, "scenes", "shots", default=[]))
        scenes = []
        for i, s in enumerate(raw):
            if not isinstance(s, dict):
                continue
            narration = ""
            if i < len(plan.get("screenwriter", {}).get("scenes", [])):
                narration = plan["screenwriter"]["scenes"][i]["narration"]
            scenes.append(_normalize_scene(i + 1, s, narration))
        if not scenes:
            raise AgentError(role, "分镜结果为空")
        if not any(s.get("image_prompt") for s in scenes):
            # 只有空壳镜头（无 prompt）时宁可用模板重来，也不要生成一堆纯色画面
            raise AgentError(role, "分镜结果缺少 image_prompt")
        # 模型少给幕数时，用内置模板补齐，保证幕数符合用户设定
        want = len((plan.get("screenwriter") or {}).get("scenes") or [])
        if want and len(scenes) < want:
            scenes = _pad_scenes(plan, scenes, want)
        plan["scenes"] = scenes
        lines = "\n".join(
            f"{s['index']}. [{s['shot']}·{s['camera']}] {s['image_prompt'][:90]}…"
            for s in scenes
        )
        return {"role": role, "title": f"分镜设计（{len(scenes)} 幕）", "text": lines, "data": {"scenes": scenes}}

    if role == "casting":
        raw = _as_list(_pick(out, "scenes", "variants", default=[]))
        by_index: dict[int, list] = {}
        for i, s in enumerate(raw):
            if not isinstance(s, dict):
                continue
            idx = int(s.get("index") or i + 1)
            variants = []
            for j, v in enumerate(_as_list(s.get("variants"))):
                if isinstance(v, dict) and v.get("image_prompt"):
                    variants.append({
                        "id": chr(65 + j),
                        "label": str(v.get("label") or f"方案 {chr(65 + j)}")[:40],
                        "image_prompt": str(v["image_prompt"])[:600],
                    })
            if variants:
                by_index[idx] = variants
        for s in plan.get("scenes", []):
            if s["index"] in by_index:
                s["variants"] = by_index[s["index"]]
                s["variant"] = 0
        plan["casting"] = {"scenes": by_index}
        count = sum(len(v) for v in by_index.values())
        return {"role": role, "title": f"抽卡候选（{count} 个方案）",
                "text": "已为每幕生成多个视觉候选，可在下方分镜卡片里点选替换。",
                "data": {"scenes": by_index}}

    if role == "audio":
        voice_id = str(_pick(out, "voice_id", default=""))
        allowed = {v["id"] for v in VOICES}
        if voice_id not in allowed:
            voice_id = VOICES[0]["id"]
        plan["audio"] = {
            "voice_id": voice_id,
            "voice_reason": str(_pick(out, "voice_reason", "voice", default=""))[:200],
            "pace": str(_pick(out, "pace", default=""))[:160],
            "bgm": str(_pick(out, "bgm", default=""))[:160],
            "subtitle": str(_pick(out, "subtitle", default=""))[:160],
            "note": str(_pick(out, "note", default=""))[:200],
        }
        a = plan["audio"]
        voice_label = next((v["label"] for v in VOICES if v["id"] == voice_id), voice_id)
        text = f"音色：{voice_label}（{a['voice_reason']}）\n语速：{a['pace']}\n配乐：{a['bgm']}\n字幕：{a['subtitle']}"
        return {"role": role, "title": "音频设计", "text": text, "data": a}

    raise AgentError(role, f"未知角色：{role}")


def trace_title(role: str) -> str:
    return {
        "director": "导演阐述", "screenwriter": "编剧脚本",
        "storyboard": "分镜设计", "casting": "抽卡候选", "audio": "音频设计",
    }.get(role, role)


# 单个角色的硬上限：httpx 超时是 120s，这里再兜一层，避免「看起来卡死」
ROLE_DEADLINE = 170.0


async def _with_deadline(coro, role: str):
    """给单个角色加硬超时，超时抛 AgentError 让上层降级，而不是无限等。"""
    try:
        return await asyncio.wait_for(coro, timeout=ROLE_DEADLINE)
    except asyncio.TimeoutError:
        raise AgentError(role, f"{trace_title(role)} 超过 {int(ROLE_DEADLINE)} 秒未完成，已自动跳过")


def init_plan(ctx: dict) -> dict:
    return {
        "topic": ctx.get("topic", ""),
        "brief": ctx.get("brief", ""),
        "style": ctx.get("style", "cinematic"),
        "ratio": ctx.get("ratio", "16:9"),
        "scenes": [],
        "director": {}, "screenwriter": {}, "casting": {}, "audio": {},
        "trace": [],
        "fallback": False,
    }


async def build_plan(ctx: dict, cfg: LLMConfig | None, roles: list[str],
                     cb: Callable[..., None] = lambda *_: None) -> dict:
    """串行跑完启用的角色；casting 与 audio 在分镜之后并行，节省一次往返。"""
    plan = init_plan(ctx)
    enabled = [r for r in ("director", "screenwriter", "storyboard", "casting", "audio") if r in roles]

    async with httpx.AsyncClient(timeout=150.0) as client:
        for role in ("director", "screenwriter", "storyboard"):
            if role not in enabled:
                continue
            cb(role, f"{trace_title(role)} 正在工作…")
            t0 = time.perf_counter()
            out = await _with_deadline(run_role(role, ctx, plan, cfg, client), role)
            entry = merge_role(plan, role, out)
            entry["elapsed"] = round(time.perf_counter() - t0, 1)
            plan["trace"].append(entry)
            cb(role, f"{trace_title(role)} 完成（{entry['elapsed']:.0f}s）", entry)

        tail = [r for r in ("casting", "audio") if r in enabled]

        # 未启用分镜 Agent 时，用内置模板补齐镜头，保证后续仍能生成
        if "storyboard" not in enabled:
            fb = fallback_plan(ctx)
            plan["scenes"] = fb["scenes"]
            plan["trace"].append({
                "role": "storyboard",
                "title": f"分镜设计（模板 {len(fb['scenes'])} 幕）",
                "text": "未启用分镜 Agent，已用内置模板补齐镜头与提示词。",
                "data": {"scenes": fb["scenes"]},
            })
        if tail:
            cb("casting", "抽卡与音频设计并行进行…")

            async def one(role: str):
                t0 = time.perf_counter()
                out = await _with_deadline(run_role(role, ctx, plan, cfg, client), role)
                entry = merge_role(plan, role, out)
                entry["elapsed"] = round(time.perf_counter() - t0, 1)
                return role, entry

            results = await asyncio.gather(*[one(r) for r in tail])
            for role, entry in results:
                plan["trace"].append(entry)
                cb(role, f"{trace_title(role)} 完成（{entry['elapsed']:.0f}s）" if entry.get("elapsed")
                   else f"{trace_title(role)} 完成", entry)
    return plan


# ------------------------------------------------------------------ 无模型时的内置方案
def fallback_plan(ctx: dict) -> dict:
    """没配模型也能得到一份结构完整、可直接生成的方案。"""
    plan = init_plan(ctx)
    plan["fallback"] = True
    topic = ctx.get("topic") or "一段主题短片"
    n = int(ctx.get("scenes") or 3)
    style = STYLE_EN.get(ctx.get("style", ""), ctx.get("style", "cinematic"))
    tone = TONE_CN.get(ctx.get("tone", ""), "自然平实")

    plan["director"] = {
        "logline": f"用{n}个镜头讲清「{topic}」",
        "visual_tone": f"{style}；统一色温与光影，保持主体一致",
        "structure": ["开场：建立环境与主体", "推进：动作与情绪递进", "收束：定格收尾"],
        "audience_hook": "第一秒给出最具辨识度的画面",
    }
    narration_pool = [
        f"{topic}，从这一刻开始。",
        "画面推进，情绪也随之铺开。",
        "最后一帧定格，留下余味。",
        "细节被放大，故事继续。",
        "光影流动，节奏渐强。",
        "收束于一个安静的瞬间。",
    ]
    prompts = [
        f"{style}, {topic}, wide establishing shot, dramatic lighting, rich color grade, highly detailed, no text",
        f"{style}, {topic}, medium shot, subject in motion, soft rim light, shallow depth of field, no text",
        f"{style}, {topic}, close-up detail, warm key light, cinematic bokeh, no text",
        f"{style}, {topic}, low angle shot, dynamic composition, cool tone, atmospheric haze, no text",
        f"{style}, {topic}, tracking view, motion blur accents, vivid contrast, no text",
        f"{style}, {topic}, final still frame, balanced composition, gentle light falloff, no text",
    ]
    motions = [
        "slow push-in, subject steady, light gradually revealing the scene, ends on a wide hold",
        "lateral tracking shot, subject moving naturally, soft highlights, ends on a medium frame",
        "slow orbit around the subject, gentle parallax, warm light, ends on a close detail",
        "handheld-style drift, subtle camera shake, cool atmosphere, ends on a balanced frame",
        "upward tilt following the motion, crisp focus, ends on a wide composition",
        "static frame with slight zoom out, quiet ending, soft light, ends on the final still",
    ]
    scenes = []
    for i in range(n):
        variants = [
            {"id": "A", "label": "A · 冷调电影感", "image_prompt": prompts[i % 6]},
            {"id": "B", "label": "B · 暖调氛围", "image_prompt": prompts[i % 6].replace("cool tone", "warm tone").replace("dramatic lighting", "golden hour lighting")},
        ]
        scenes.append({
            "index": i + 1,
            "narration": "" if ctx.get("tone") == "none" else narration_pool[i % 6],
            "emotion": "平稳推进" if i == 0 else ("情绪上扬" if i < n - 1 else "收束余韵"),
            "shot": ["全景", "中景", "特写", "中景", "近景", "全景"][i % 6],
            "camera": ["缓慢推近", "横向跟移", "环绕主体", "手持轻晃", "上摇跟拍", "轻微拉远"][i % 6],
            "image_prompt": prompts[i % 6],
            "motion_prompt": motions[i % 6],
            "duration_seconds": 5,
            "variants": variants,
            "variant": 0,
        })
    plan["scenes"] = scenes
    plan["screenwriter"] = {"scenes": [{"index": s["index"], "narration": s["narration"], "emotion": s["emotion"]} for s in scenes]}
    plan["casting"] = {"scenes": {s["index"]: s["variants"] for s in scenes}}
    plan["audio"] = {
        "voice_id": VOICES[0]["id"], "voice_reason": "自然女声，适合大多数叙事",
        "pace": f"{tone}，每幕 1~2 句，句间留 0.3 秒停顿",
        "bgm": "舒缓氛围铺底（BGM 混音暂未启用）",
        "subtitle": "中文字幕，底部居中，跟随旁白",
        "note": "旁白与画面对齐，避免字幕压住主体",
    }
    plan["trace"] = [
        {"role": "director", "title": "导演阐述", "text": f"内核：{plan['director']['logline']}\n视觉基调：{plan['director']['visual_tone']}", "data": plan["director"]},
        {"role": "screenwriter", "title": "编剧脚本", "text": "\n".join(f"{s['index']}. {s['narration']}" for s in scenes), "data": plan["screenwriter"]},
        {"role": "storyboard", "title": f"分镜设计（{n} 幕）", "text": "\n".join(f"{s['index']}. [{s['shot']}·{s['camera']}]" for s in scenes), "data": {"scenes": scenes}},
        {"role": "casting", "title": f"抽卡候选（{n * 2} 个方案）", "text": "内置模板已为每幕生成 2 个候选。", "data": plan["casting"]},
        {"role": "audio", "title": "音频设计", "text": f"音色：{VOICES[0]['label']}\n字幕：{plan['audio']['subtitle']}", "data": plan["audio"]},
    ]
    return plan


# ------------------------------------------------------------------ 剧本级拆解（P13）
# 输入一段小说/脚本/口播稿，输出可直接用于创作台与画布的：标题、人物表、逐幕分镜。
# 配了模型走模型拆解；没配或模型失败时走下方规则拆解，保证离线也能用。
SCRIPT_SYS = "你是短剧剧本统筹与分镜师，负责把长文本拆成可拍摄的分镜。只输出 JSON，不要任何解释文字。"
SCRIPT_USER = """{ctx}

剧本原文（可能包含旁白与「角色：台词」对白）：
\"\"\"
{script}
\"\"\"

请把剧本拆成 {n} 幕（可少于 {n} 幕，但不要硬凑空镜），只输出 JSON：
{{"title":"短片标题，12 字内","logline":"一句话故事内核","characters":[{{"name":"角色名","description":"性格与身份，40 字内","appearance":"外貌与服装，英文或中文均可","voice_hint":"男/女/童/旁白"}}],"scenes":[{{"index":1,"narration":"这一幕的旁白与对白，每句对白单独一行写成『角色名：台词』；没有旁白可留空","dialogue":[{{"speaker":"角色名","line":"台词"}}],"characters":["本幕出场角色"],"image_prompt":"english prompt: subject, action, setting, composition, lighting, color temperature, style keywords","motion_prompt":"english prompt: subject motion + one camera move + lighting + ending state","duration_seconds":5,"shot":"远景/全景/中景/近景/特写","camera":"运镜中文简述","emotion":"情绪"}}]}}
要求：
1. 最大限度保留原文的对白与关键情节，不要自行改写人物关系。
2. 对白必须进入 narration，格式严格为「角色名：台词」，角色名与 characters 里一致；旁白可直接写。
3. 画面风格统一为 {style}，同一角色每幕的外貌关键词保持一致。
4. image_prompt 只写静态画面，motion_prompt 必须含一个明确运镜；共不超过 {n} 幕，index 从 1 连续编号。"""

_SCRIPT_LABELS = {
    "旁白", "画面", "镜头", "场景", "时间", "地点", "备注", "标题", "字幕", "人物",
    "角色", "内容", "简介", "梗概", "片名", "出品", "画外音", "独白", "音效", "音乐",
    "背景", "转场", "道具", "服装", "动作", "提示", "说明", "作者", "来源",
}
_DIALOGUE_RE = re.compile(r"^\s*([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9·._-]{0,9})\s*[:：]\s*(.+?)\s*$")
_STAGE_RE = re.compile(r"^\s*[（(\[【].*?[）)\]】]\s*$")
_SENT_END_RE = re.compile(r"(?<=[。！？!?…；;])")
_NAME_CUE_RE = re.compile(r"([\u4e00-\u9fa5]{2,3})(?:说|问|答|喊|叫|笑|哭|道|低声道|轻声说)")

_STYLE_EN_SCRIPT = {
    "cinematic": "cinematic film still, anamorphic lens, shallow depth of field",
    "realistic": "photorealistic, natural lighting, 50mm lens",
    "anime": "anime key visual, clean line art, vibrant colors",
    "ink": "chinese ink wash painting, rice paper texture",
    "3d": "stylized 3D render, soft global illumination, octane",
    "product": "commercial product photography, seamless studio backdrop, rim light",
    "pixel": "pixel art, 8-bit palette, crisp pixels",
    "watercolor": "watercolor painting, wet-on-wet, paper grain",
}
_SCRIPT_MOTIONS = [
    "slow push in, subject steady, light gradually revealing the scene, ends on a medium hold",
    "lateral tracking shot, subject moving naturally, soft highlights, ends on a balanced frame",
    "slow orbit around the subject, gentle parallax, warm light, ends on a close detail",
    "handheld-style drift, subtle camera shake, cool atmosphere, ends on a balanced frame",
    "upward tilt following the motion, crisp focus, ends on a wide composition",
    "static frame with slight zoom out, quiet ending, soft light, ends on the final still",
]
_SCRIPT_CAMS = [("缓慢推近", "push"), ("横向跟拍", "pan_r"), ("环绕主体", "orbit"),
                ("手持轻晃", "handheld"), ("上摇跟拍", "tilt_up"), ("缓慢拉远", "pull")]


def _clean_script_text(script: str) -> str:
    s = str(script or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", " ")
    s = re.sub(r"[\u200b-\u200f\ufeff]", "", s)
    return s.strip()


def _speaker_of(line: str) -> tuple[str, str]:
    m = _DIALOGUE_RE.match(line or "")
    if not m:
        return "", ""
    name, text = m.group(1).strip("　 .、"), m.group(2).strip()
    if not name or not text or name in _SCRIPT_LABELS:
        return "", ""
    return name[:12], text[:200]


def _voice_for_hint(hint: str, idx: int) -> str:
    females = [v["id"] for v in VOICES if v.get("gender") == "女"]
    males = [v["id"] for v in VOICES if v.get("gender") == "男"]
    h = str(hint or "")
    if "女" in h or "童" in h:
        return females[idx % max(1, len(females))]
    if "男" in h:
        return males[idx % max(1, len(males))]
    if "旁白" in h:
        return VOICES[0]["id"]
    return (females if idx % 2 == 0 else males)[idx % max(1, len(females if idx % 2 == 0 else males))]


def fallback_script(script: str, ctx: dict) -> dict:
    """无模型时的剧本拆解：识别「角色：台词」、按文本节奏切幕、生成统一风格提示词。"""
    text = _clean_script_text(script)
    raw_lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    # 长段落（没有换行的一整段小说/口播稿）按句末标点再切成句群，保证能拆成多幕
    lines: list[str] = []
    for ln in raw_lines:
        if not _speaker_of(ln)[0] and len(ln) > 48:
            parts = [p.strip() for p in _SENT_END_RE.split(ln) if p.strip()]
            lines.extend(parts if len(parts) > 1 else [ln])
        else:
            lines.append(ln)
    want = max(1, min(8, int(ctx.get("scenes") or 3)))
    style_key = ctx.get("style", "cinematic")
    style_en = _STYLE_EN_SCRIPT.get(style_key, style_key)

    title = str(ctx.get("title") or "").strip()[:20]
    # 首行是短标题（没有对白冒号、长度不超过 20）时当作片名，且不参与分镜；
    # 即使调用方传了 title，也把原文首行片名剥掉，避免片名被念进旁白。
    detected = ""
    if lines:
        first = lines[0].strip("《》 ")
        if 2 <= len(first) <= 20 and not _speaker_of(first)[0] and not re.search(r"[。！？!?，,;；]", first):
            if len(lines) > 1:
                detected = first
                lines = lines[1:]
            elif len(lines) == 1 and len(text) <= 20:
                detected = first
    if not title:
        if detected:
            title = detected
        else:
            cand = re.split(r"[。！？!?\n]", lines[0] if lines else text)[0].strip()
            title = (cand or "未命名剧本")[:16]

    # 角色统计：对白说话人 + 叙述中「某某说」提示
    speakers: dict[str, int] = {}
    dialogue_lines: list[tuple[str, str]] = []
    for ln in lines:
        sp, tx = _speaker_of(ln)
        if sp:
            speakers[sp] = speakers.get(sp, 0) + 1
            dialogue_lines.append((sp, tx))
    if not speakers:
        for m in _NAME_CUE_RE.finditer(text):
            nm = m.group(1)
            if nm not in _SCRIPT_LABELS:
                speakers[nm] = speakers.get(nm, 0) + 1

    # 角色表（最多 6 个）
    names = [n for n, _ in sorted(speakers.items(), key=lambda kv: (-kv[1], kv[0]))][:6]
    chars: list[dict] = []
    for i, nm in enumerate(names):
        desc = ""
        for ln in lines:
            if nm in ln and not _speaker_of(ln)[0]:
                desc = re.sub(r"\s+", " ", ln)[:60]
                break
        if not desc:
            desc = "剧本中的主要角色，负责推动对白与情节。"
        female = ("她" in desc or "女" in desc or "姐" in desc or "妹" in desc or "妈" in desc
                  or "少女" in desc or "姑" in desc or "妻" in desc)
        male = ("他" in desc or "男" in desc or "哥" in desc or "弟" in desc or "爸" in desc
                or "叔" in desc or "少年" in desc)
        hint = "女" if female and not male else ("男" if male and not female else ("女" if i % 2 == 0 else "男"))
        chars.append({"name": nm, "description": desc, "appearance": desc,
                      "voice_hint": hint, "suggested_voice": _voice_for_hint(hint, i),
                      "lines": speakers.get(nm, 0)})

    # 切幕：按行权重（字数 + 对白加成）均匀切成 want 组，保留整行与对白归属
    units = [(ln, max(6, len(ln) + (18 if _speaker_of(ln)[0] else 0))) for ln in lines]
    n = min(want, max(1, len(units)))
    total_w = sum(w for _, w in units)
    groups: list[list[str]] = []
    cur: list[str] = []
    acc = 0
    for i, (ln, w) in enumerate(units):
        cur.append(ln)
        acc += w
        left_lines = len(units) - i - 1
        left_groups = n - len(groups) - 1
        if left_groups > 0 and acc >= total_w / n * (len(groups) + 1) - total_w / n * 0.25:
            if left_lines >= left_groups:
                groups.append(cur)
                cur = []
    if cur:
        groups.append(cur)
    while len(groups) > n:
        groups[-2].extend(groups.pop())
    while len(groups) < n:
        groups.append([])

    scenes: list[dict] = []
    for gi, glines in enumerate(groups):
        dlg: list[dict] = []
        narr_parts: list[str] = []
        for ln in glines:
            sp, tx = _speaker_of(ln)
            if sp:
                dlg.append({"speaker": sp, "line": tx})
            elif not _STAGE_RE.match(ln):
                narr_parts.append(ln[:180])
        narr_only = " ".join(narr_parts).strip()[:240]
        speech_parts: list[str] = []
        if narr_only:
            speech_parts.append(narr_only)
        for d in dlg:
            speech_parts.append(f"{d['speaker']}：{d['line']}")
        speech = "\n".join(speech_parts).strip()[:300]
        present = []
        for d in dlg:
            if d["speaker"] not in present:
                present.append(d["speaker"])
        for c in chars:
            if c["name"] in speech and c["name"] not in present:
                present.append(c["name"])
        cam_cn, cam_key = _SCRIPT_CAMS[gi % len(_SCRIPT_CAMS)]
        summary = (narr_only or "；".join(d["line"] for d in dlg) or title)[:120]
        who_en = (" Characters: " + ", ".join(present) + ".") if present else ""
        scenes.append({
            "index": gi + 1,
            "narration": speech,
            "dialogue": dlg,
            "characters": present[:4],
            "image_prompt": (f"{style_en}, {summary}, {('wide establishing shot' if gi == 0 else ('close-up detail' if gi == len(groups) - 1 else 'medium cinematic shot'))}, "
                             f"dramatic lighting, rich color grade, highly detailed, no text.{who_en}")[:600],
            "motion_prompt": _SCRIPT_MOTIONS[gi % len(_SCRIPT_MOTIONS)],
            "duration_seconds": 5,
            "shot": ["全景", "中景", "近景", "特写"][gi % 4],
            "camera": cam_cn,
            "camera_key": cam_key,
            "emotion": "开场铺垫" if gi == 0 else ("情绪递进" if gi < len(groups) - 1 else "收束余韵"),
        })

    logline = re.split(r"[。！？!?\n]", next((ln for ln in lines if not _speaker_of(ln)[0]), text))[0].strip()[:40]
    return {
        "title": title or "未命名剧本",
        "logline": logline or f"把《{title or '剧本'}》拆成 {len(scenes)} 幕短片",
        "characters": chars,
        "scenes": scenes,
        "style": style_key,
        "ratio": ctx.get("ratio", "16:9"),
        "engine": "内置模板",
        "chars": len(text),
    }


def _clean_breakdown(raw: dict, ctx: dict, script: str) -> dict:
    """把模型输出归一化成前端可直接消费的结构；字段缺失时能补则补。"""
    text = _clean_script_text(script)
    style_key = ctx.get("style", "cinematic")
    style_en = _STYLE_EN_SCRIPT.get(style_key, style_key)
    want = max(1, min(8, int(ctx.get("scenes") or 3)))
    raw = raw if isinstance(raw, dict) else {}
    chars_out: list[dict] = []
    seen: set[str] = set()
    for c in _as_list(raw.get("characters")):
        if isinstance(c, dict):
            nm = str(c.get("name") or "").strip()[:12]
            desc = str(c.get("description") or c.get("desc") or "")[:120]
            appearance = str(c.get("appearance") or c.get("look") or desc)[:160]
            hint = str(c.get("voice_hint") or c.get("gender") or "")
        else:
            nm, desc, appearance, hint = str(c or "").strip()[:12], "", "", ""
        if not nm or nm in seen or nm in _SCRIPT_LABELS:
            continue
        seen.add(nm)
        chars_out.append({"name": nm, "description": desc, "appearance": appearance,
                          "voice_hint": hint, "suggested_voice": _voice_for_hint(hint, len(chars_out))})
        if len(chars_out) >= 6:
            break
    scenes_out: list[dict] = []
    for i, s in enumerate(_as_list(raw.get("scenes"))):
        if not isinstance(s, dict):
            continue
        dlg: list[dict] = []
        for d in _as_list(s.get("dialogue")):
            if isinstance(d, dict):
                sp = str(d.get("speaker") or d.get("name") or "").strip()[:12]
                ln = str(d.get("line") or d.get("text") or "").strip()[:200]
                if sp and ln:
                    dlg.append({"speaker": sp, "line": ln})
        narration = str(s.get("narration") or s.get("speech") or "").strip()
        if not narration and dlg:
            narration = "\n".join(f"{d['speaker']}：{d['line']}" for d in dlg)
        elif dlg:
            have = {_speaker_of(x)[1] for x in narration.split("\n") if _speaker_of(x)[0]}
            for d in dlg:
                if d["line"] not in have and f"{d['speaker']}：{d['line']}" not in narration:
                    narration = (narration + "\n" if narration else "") + f"{d['speaker']}：{d['line']}"
        cam_cn, cam_key = _SCRIPT_CAMS[i % len(_SCRIPT_CAMS)]
        scenes_out.append({
            "index": len(scenes_out) + 1,
            "narration": narration[:300],
            "dialogue": dlg[:8],
            "characters": [str(x)[:12] for x in _as_list(s.get("characters")) if str(x).strip()][:4],
            "image_prompt": str(s.get("image_prompt") or f"{style_en}, {narration or 'scene'}, cinematic lighting, no text")[:600],
            "motion_prompt": str(s.get("motion_prompt") or _SCRIPT_MOTIONS[i % len(_SCRIPT_MOTIONS)])[:600],
            "duration_seconds": float(s.get("duration_seconds") or s.get("duration") or 5),
            "shot": str(s.get("shot") or "中景")[:20],
            "camera": str(s.get("camera") or cam_cn)[:40],
            "camera_key": str(s.get("camera_key") or cam_key)[:20],
            "emotion": str(s.get("emotion") or "")[:40],
        })
        if len(scenes_out) >= want:
            break
    if not scenes_out:
        raise AgentError("screenwriter", "剧本拆解结果为空")
    # 补齐角色表：模型漏掉的人物从对白说话人里补
    for s in scenes_out:
        for d in s["dialogue"]:
            nm = d["speaker"]
            if nm and nm not in seen and nm not in _SCRIPT_LABELS:
                seen.add(nm)
                hint = "女" if len(chars_out) % 2 == 0 else "男"
                chars_out.append({"name": nm, "description": "剧本对白角色", "appearance": "剧本对白角色",
                                  "voice_hint": hint, "suggested_voice": _voice_for_hint(hint, len(chars_out))})
    title = str(raw.get("title") or ctx.get("title") or "").strip()[:20]
    if not title:
        first = next((ln for ln in text.split("\n") if ln.strip() and not _speaker_of(ln)[0]), "")
        title = (re.split(r"[。！？!?\n]", first)[0].strip() or "未命名剧本")[:16]
    return {
        "title": title, "logline": str(raw.get("logline") or "")[:120],
        "characters": chars_out[:6], "scenes": scenes_out, "style": style_key,
        "ratio": ctx.get("ratio", "16:9"), "engine": "模型拆解", "chars": len(text),
    }


async def breakdown_script(script: str, ctx: dict, cfg: LLMConfig | None) -> dict:
    """剧本拆解入口：有模型走模型，失败/无模型走规则拆解，永不因缺 Key 阻断。"""
    text = _clean_script_text(script)
    ctx = dict(ctx or {})
    ctx.setdefault("scenes", 3)
    ctx.setdefault("style", "cinematic")
    n = max(1, min(8, int(ctx.get("scenes") or 3)))
    base = dict(ctx=ctx, n=n, script=text[:5000],
                style=STYLE_EN_SCRIPT.get(ctx.get("style", ""), ctx.get("style", "cinematic")))
    if cfg is not None:
        try:
            raw = await chat_json(cfg, SCRIPT_SYS, SCRIPT_USER.format(**base))
            out = _clean_breakdown(raw, ctx, text)
            if out["scenes"]:
                return out
        except Exception:  # noqa: BLE001
            pass
    return fallback_script(text, ctx)
