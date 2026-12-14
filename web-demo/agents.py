"""多角色策划 Agent：导演 → 编剧 → 分镜设计 → 抽卡 → 音频设计。

每个角色都是一次独立的模型调用，输出结构化 JSON；角色之间通过"上一环节的产出"
串起来，而不是让模型自由发挥。这样每一步都可单测、可重跑、可人工改写。

未配置模型密钥时走内置模板（fallback），保证没有 Key 也能看到完整方案结构。
"""
from __future__ import annotations

import asyncio
import json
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
