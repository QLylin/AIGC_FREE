"""自然语言意图路由（P26 · 第六步：快判层 + 动态规划草案）。

设计原则：
  1. 意图识别是「封闭集合判断」，不是自由生成。输出动作 / 范围 / 高风险三个受限字段。
  2. provider 可插拔：rules（永远可用）→ llm（现有 chat_json）→ jev / nemotron（需外部端点）。
     外部 provider 未配置或失败时逐级降级，绝不成为单点依赖。
  3. 置信度门禁：高置信自动出草案、中置信需要用户确认、低置信回退规则 + 人工。
  4. 草案不直接执行：产出 budget.make_plan 的形状，交给既有预算面板/批次执行器。
  5. 纯函数模块，可单测；画布状态只读，不写任何文件。
"""
from __future__ import annotations

import re
import time
import uuid
from typing import Callable, Awaitable

from llm import LLMConfig, chat_json

# ------------------------------------------------------------------ 常量
SCHEMA = 1
MAX_TEXT = 2000
MAX_NODES = 12
MAX_IDS = 24
MAX_PROMPT = 600

# 动作集合：全部是「已有能力」的入口，不引入新执行器
ACTIONS = {
    "restyle": "统一改变视觉风格（改画风/色调/质感）",
    "revise_scene": "改写某一幕的旁白或画面内容",
    "regenerate_node": "只重生成指定的画布节点",
    "pick_variant": "在已有候选中挑选/切换方案",
    "export": "导出成片或工程",
    "ask": "信息不足，需要向用户追问",
}

# 高风险：会覆盖已有产物、导出成片、或明显超出预算的操作
HIGH_RISK_ACTIONS = {"export", "regenerate_node"}

GATE_AUTO = "auto"
GATE_CONFIRM = "confirm"
GATE_FALLBACK = "fallback"

PROVIDERS = ("auto", "rules", "llm", "jev", "nemotron")

_SCENE_RE = re.compile(r"(?:第\s*([0-9一二三四五六七八九十]+)\s*幕|scene\s*([0-9]+))", re.I)
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_KEEP_RE = re.compile(r"[。！？!?；;，,\s]+$")

_RULES = [
    ("export", ("导出", "下载", "成片", "合成", "打包", "工程文件", "export")),
    ("pick_variant", ("选", "挑", "换成方案", "用 b", "用 a", "候选", "变体", "版本")),
    ("restyle", ("风格", "画风", "色调", "改成", "换成", "水墨", "赛博", "写实", "动漫", "风格统一")),
    ("revise_scene", ("旁白", "台词", "改写", "重写", "这一幕", "这一镜", "文案", "字幕")),
    ("regenerate_node", ("重生成", "重新生成", "重出", "再出一次", "刷新", "重做")),
]


class RouterError(Exception):
    def __init__(self, provider: str, message: str):
        self.provider = provider
        super().__init__(message)


def new_id() -> str:
    return "draft-" + uuid.uuid4().hex[:12]


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _num(value, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return v


def scene_index(note: str) -> int:
    """从节点备注里解析「第 N 幕 / Scene N」，解析不到返回 0。"""
    m = _SCENE_RE.search(str(note or ""))
    if not m:
        return 0
    raw = m.group(1) or m.group(2) or ""
    if raw.isdigit():
        return max(1, min(99, int(raw)))
    if raw in _CN_NUM:
        return _CN_NUM[raw]
    if raw.startswith("十"):
        tail = raw[1:]
        return 10 + (_CN_NUM.get(tail, 0) if tail else 0)
    return 0


# ------------------------------------------------------------------ 候选压缩
def compress_candidates(nodes: list, limit: int = MAX_NODES) -> dict:
    """把画布节点压缩成受限候选集，供 Jev/LLM 在同一次判断里比较。

    先按「有备注/有幕号/类型重要」排序，避免几十个节点把提示词撑爆。
    """
    rows = []
    for n in (nodes or []):
        if not isinstance(n, dict):
            continue
        nid = _clean(n.get("id"), 64)
        if not nid:
            continue
        kind = _clean(n.get("kind") or n.get("type") or "image", 20).lower()
        note = _clean(n.get("note"), 80)
        rows.append({"id": nid, "kind": kind, "note": note,
                     "scene": scene_index(note),
                     "has_out": bool(n.get("out"))})
    rows.sort(key=lambda r: (-int(r["scene"] > 0), -int(bool(r["note"])),
                             -int(r["has_out"]), r["id"]))
    rows = rows[:max(1, min(limit, 255))]
    return {
        "ids": [r["id"] for r in rows],
        "nodes": rows,
        "scenes": sorted({r["scene"] for r in rows if r["scene"]}),
        "truncated": len(nodes or []) > len(rows),
    }


def _candidate_lines(candidates: dict) -> str:
    return "\n".join(
        f"{i}. id={r['id']} type={r['kind']} scene={r['scene'] or '-'} note={r['note'] or '-'}"
        for i, r in enumerate(candidates.get("nodes") or [], 1)
    ) or "(画布暂无节点)"


# ------------------------------------------------------------------ 槽位抽取（规则，永远可用）
def extract_slots(text: str, candidates: dict) -> dict:
    """从用户话里抽受限槽位：幕号、节点 id、新提示词。不负责创作内容。"""
    raw = _clean(text, MAX_TEXT)
    sc = scene_index(raw)
    ids = []
    valid = {r["id"] for r in (candidates.get("nodes") or [])}
    for token in re.findall(r"[A-Za-z0-9_-]{2,40}", raw):
        if token in valid and token not in ids:
            ids.append(token)
        if len(ids) >= MAX_IDS:
            break
    # 「换成/改成/重写成 X」后面的片段作为新提示词候选，交给执行前人工确认
    m = re.search(r"(?:换成|改成|改为|重写成|替换为|变成)\s*(.{2,120})", raw)
    desired = _clean(m.group(1), MAX_PROMPT) if m else ""
    desired = _KEEP_RE.sub("", desired).strip()
    return {"scene": sc, "node_ids": ids, "desired": desired,
            "has_explicit_target": bool(ids or sc)}


# ------------------------------------------------------------------ provider: rules
def decide_rules(text: str, candidates: dict) -> dict:
    """关键词规则兜底。命中即给中高置信；未命中给 ask + 低置信。"""
    low = _clean(text, MAX_TEXT).lower()
    action = ""
    hits = 0
    for key, words in _RULES:
        n = sum(1 for w in words if w in low)
        if n > hits:
            hits, action = n, key
    slots = extract_slots(text, candidates)
    if not action:
        return {"action": "ask", "confidence": 0.35, "high_risk": False,
                "scope": [], "reason": "规则未命中明确动作", "provider": "rules", "slots": slots}
    # 动作清晰且有明确目标 → 0.82（中置信，仍需预览确认）；否则 0.62
    conf = 0.82 if slots["has_explicit_target"] else 0.62
    if action == "ask":
        conf = 0.35
    return {"action": action, "confidence": conf,
            "high_risk": action in HIGH_RISK_ACTIONS or bool(slots["desired"]),
            "scope": slots["node_ids"][:MAX_IDS],
            "reason": f"规则命中 {hits} 个关键词", "provider": "rules", "slots": slots}


# ------------------------------------------------------------------ 提示词（llm / 决策模型共用）
ROUTER_SYS = (
    "你是创作台的意图路由器。只做受限判断，不创作内容。"
    "只输出 JSON，不要解释、不要代码块。"
)

ROUTER_USER = """用户这句话：{text}

画布候选节点（id 只能从这里选）：
{candidates}

动作候选（只能选一个 key）：
{actions}

只输出如下 JSON：
{{"action":"动作key","confidence":0到1的把握,"high_risk":true或false,"scope":["节点id"],"scene":0,"reason":"一句话理由"}}

要求：
1. action 必须是上面列出的 key 之一；无法确定时输出 ask。
2. scope 里的 id 必须来自候选列表，最多 6 个；没有明确目标就填空数组。
3. scene 是「第几幕」，没有就填 0。
4. confidence 是你的真实把握，不确定就说低，不要一律给 0.9。"""


def _normalize_intent(raw: dict, candidates: dict, provider: str, text: str) -> dict:
    """把任意 provider 的输出夹紧成统一意图形状；非法值降级，不抛异常。"""
    raw = raw if isinstance(raw, dict) else {}
    action = _clean(raw.get("action"), 24).lower()
    if action not in ACTIONS:
        action = "ask"
    scope = []
    valid = {r["id"] for r in (candidates.get("nodes") or [])}
    for x in (raw.get("scope") or [])[:MAX_IDS]:
        nid = _clean(x, 64)
        if nid in valid and nid not in scope:
            scope.append(nid)
    try:
        scene = int(raw.get("scene") or 0)
    except (TypeError, ValueError):
        scene = 0
    scene = max(0, min(99, scene))
    slots = extract_slots(text, candidates)
    if scope:
        slots["node_ids"] = scope
    if scene:
        slots["scene"] = scene
    slots["has_explicit_target"] = bool(slots["node_ids"] or slots["scene"])
    conf = _num(raw.get("confidence"), 0.35)
    conf = max(0.0, min(1.0, conf))
    high = bool(raw.get("high_risk")) or action in HIGH_RISK_ACTIONS or bool(slots["desired"])
    return {"action": action, "confidence": round(conf, 3), "high_risk": high,
            "scope": scope, "reason": _clean(raw.get("reason"), 160) or f"{provider} 判定",
            "provider": provider, "slots": slots}


# ------------------------------------------------------------------ provider: llm
async def decide_llm(text: str, candidates: dict, cfg: LLMConfig,
                     client=None) -> dict:
    """用现有 OpenAI 兼容客户端做结构化判断。未配 key 时由上层降级到 rules。"""
    if cfg is None:
        raise RouterError("llm", "未配置模型")
    actions = "\n".join(f"{k}: {v}" for k, v in ACTIONS.items())
    raw = await chat_json(
        cfg, ROUTER_SYS,
        ROUTER_USER.format(text=_clean(text, MAX_TEXT),
                           candidates=_candidate_lines(candidates), actions=actions),
        client=client, temperature=0.1,
    )
    return _normalize_intent(raw, candidates, "llm", text)


# ------------------------------------------------------------------ provider: jev / nemotron
# 两者都是「决策模型」：给定 state + 受限 questions，返回选项概率。
# 外部端点通过 decide_fn 注入，router 本身不认识任何厂商 SDK，也不做网络请求。
DECIDE_QUESTIONS = [
    {"key": "action", "type": "choice", "question": "用户想要执行哪个动作？",
     "options": list(ACTIONS.keys())},
    {"key": "scope", "type": "choice", "question": "目标节点是哪一个？（无明确目标选 none）",
     "options": None},  # 运行时填候选 id + none
    {"key": "high_risk", "type": "noul",
     "question": "该请求会覆盖已有产物、导出成片或明显超额吗？"},
]


def build_questions(candidates: dict) -> list[dict]:
    qs = []
    for q in DECIDE_QUESTIONS:
        item = dict(q)
        if q["key"] == "scope":
            item["options"] = (candidates.get("ids") or [])[:MAX_NODES] + ["none"]
        qs.append(item)
    return qs


DECIDE_SYS = (
    "你是决策模型，只回答给定问题，不创作内容、不输出解释。"
    "只输出一个 JSON 对象，键名就是问题 key。"
)


def build_decide_prompt(state: str, questions: list) -> str:
    """把 state 与问题渲染成 OpenAI 兼容端点的提示词（Jev/Nemotron 通用）。"""
    lines = ["当前情况：", _clean(state, MAX_TEXT), "", "请依次回答下列问题，只输出 JSON：", "{"]
    for q in questions or []:
        key = _clean(q.get("key"), 24)
        typ = q.get("type")
        question = _clean(q.get("question"), 160)
        if typ == "choice":
            opts = [str(x) for x in (q.get("options") or [])][:MAX_NODES]
            lines.append(f'  "{key}": {{"choice":"从这些选项里选一个：' +
                         " / ".join(opts) + '","probabilities":{"选项":0到1}}},')
        elif typ == "noul":
            lines.append(f'  "{key}": {{"noul":0到1的概率}},')
        else:
            lines.append(f'  "{key}": "",')
    lines.append("}")
    lines.append("要求：choice 必须严格来自给定选项；probabilities 总和接近 1；noul 是 0~1 的数值。")
    return "\n".join(lines)


async def decide_via_fn(text: str, candidates: dict, provider: str,
                        decide_fn: Callable[[str, list], Awaitable[dict]]) -> dict:
    """调用注入的决策函数（Jev / Nemotron / 任意兼容实现），失败交由上层降级。"""
    state = "用户请求：" + _clean(text, MAX_TEXT) + "\n" + _candidate_lines(candidates)
    answers = await decide_fn(state, build_questions(candidates))
    if not isinstance(answers, dict):
        raise RouterError(provider, "决策端点返回格式非法")
    action = answers.get("action")
    if isinstance(action, dict):  # 兼容 {choice, probabilities, confidence}
        action = action.get("choice")
    scope = answers.get("scope")
    if isinstance(scope, dict):
        scope = scope.get("choice")
    if scope in (None, "none", ""):
        scope = []
    elif not isinstance(scope, list):
        scope = [scope]
    risk = answers.get("high_risk")
    if isinstance(risk, dict):
        risk = _num(risk.get("noul") or risk.get("probability"), 0.0) >= 0.5
    conf = _num(answers.get("confidence"), 0.0)
    if not conf:
        # 没有整体置信度时取动作选项概率，再夹紧；不把 0 当成确定
        ap = (answers.get("action_probabilities") or {})
        conf = max([_num(v, 0.0) for v in ap.values()] or [0.0])
    return _normalize_intent(
        {"action": action, "scope": scope, "high_risk": risk,
         "confidence": conf or 0.55, "reason": f"{provider} 决策"},
        candidates, provider, text)


# ------------------------------------------------------------------ 统一入口与降级链
async def recognize(text: str, candidates: dict, provider: str = "auto", *,
                    llm_cfg: LLMConfig | None = None, client=None,
                    jev_fn=None, nemotron_fn=None) -> dict:
    """按优先级尝试 provider，失败逐级降级到 rules。绝不因外部服务不可用而中断。"""
    provider = provider if provider in PROVIDERS else "auto"
    degraded = []
    if provider == "rules":
        return decide_rules(text, candidates)

    order = []
    if provider == "auto":
        order = [("jev", jev_fn), ("nemotron", nemotron_fn), ("llm", llm_cfg)]
    elif provider == "jev":
        order = [("jev", jev_fn), ("llm", llm_cfg)]
    elif provider == "nemotron":
        order = [("nemotron", nemotron_fn), ("llm", llm_cfg)]
    else:
        order = [("llm", llm_cfg)]

    for name, dep in order:
        if not dep:
            degraded.append(f"{name} 未配置")
            continue
        try:
            if name == "llm":
                out = await decide_llm(text, candidates, dep, client=client)
            else:
                out = await decide_via_fn(text, candidates, name, dep)
            out["degraded_from"] = degraded or None
            return out
        except Exception as exc:  # noqa: BLE001 - 外部 provider 失败必须降级
            degraded.append(f"{name}: {exc.__class__.__name__}")
    out = decide_rules(text, candidates)
    out["degraded_from"] = degraded or None
    return out


# ------------------------------------------------------------------ 置信度门禁
def gate(intent: dict, *, high: float = 0.85, low: float = 0.6) -> str:
    """高置信自动出草案；中置信必须预览确认；低置信回退人工。高风险一律确认。"""
    conf = _num(intent.get("confidence"), 0.0)
    if intent.get("high_risk"):
        return GATE_CONFIRM
    if conf >= high:
        return GATE_AUTO
    if conf >= low:
        return GATE_CONFIRM
    return GATE_FALLBACK


# ------------------------------------------------------------------ 动态规划草案
def resolve_targets(intent: dict, graph: dict, nodes: list, edges: list) -> dict:
    """把意图变成目标节点集合：显式 scope > 幕号 > 意图图谱闭包。"""
    candidates = {r["id"] for r in (nodes or []) if isinstance(r, dict)}
    slots = intent.get("slots") or {}
    explicit = [x for x in (slots.get("node_ids") or []) if x in candidates]
    if explicit:
        return {"nodes": explicit, "source": "explicit"}

    scene = int(slots.get("scene") or 0)
    if scene:
        by_scene = []
        for n in (nodes or []):
            if not isinstance(n, dict):
                continue
            if scene_index(n.get("note")) == scene:
                by_scene.append(str(n.get("id") or ""))
        by_scene = [x for x in by_scene if x in candidates]
        if by_scene:
            return {"nodes": by_scene, "source": "scene"}

    # 没有显式目标时，从意图图谱里按类型/值模糊匹配，再取闭包
    matched = []
    value = _clean(slots.get("desired") or "", 80)
    for i in (graph.get("intents") or []):
        if not isinstance(i, dict) or not i.get("enabled"):
            continue
        if value and (value in str(i.get("value") or "") or str(i.get("value") or "") in value):
            matched.append(i.get("id"))
    if matched:
        import intents as _intents  # 延迟导入，保持模块职责清晰
        closure = _intents.impact_closure(graph, matched, edges)
        return {"nodes": closure["nodes"], "source": "impact",
                "intents": closure["intents"]}
    return {"nodes": [], "source": "none"}


def build_draft(intent: dict, *, graph: dict, nodes: list, edges: list,
                cfg: dict, budget: int | None = None, name: str = "") -> dict:
    """产出预算计划草案（不落盘、不执行），交给现有面板预览。"""
    import budget as _budget  # 延迟导入，避免循环依赖

    resolved = resolve_targets(intent, graph, nodes, edges)
    impact = {"nodes": resolved["nodes"]}
    plan = _budget.make_plan(cfg, nodes, impact, edges, budget=budget,
                             name=name or ACTIONS.get(intent.get("action"), "增量重生成"))
    confidence = _num(intent.get("confidence"), 0.0)
    g = gate(intent)
    return {
        "id": new_id(),
        "created_at": time.time(),
        "provider": intent.get("provider", "rules"),
        "action": intent.get("action", "ask"),
        "reason": intent.get("reason", ""),
        "confidence": round(confidence, 3),
        "gate": g,
        "high_risk": bool(intent.get("high_risk")),
        "degraded_from": intent.get("degraded_from"),
        "resolved": resolved,
        "slots": intent.get("slots") or {},
        "plan": plan,
        "autorun": g == GATE_AUTO and bool(plan.get("steps")),
    }


def normalize_draft(raw: dict) -> dict | None:
    """从 router.json 读取草案时做容错，非法返回 None。"""
    if not isinstance(raw, dict):
        return None
    action = _clean(raw.get("action"), 24)
    if action not in ACTIONS:
        return None
    return {
        "id": _clean(raw.get("id"), 40) or new_id(),
        "created_at": _num(raw.get("created_at"), time.time()),
        "provider": _clean(raw.get("provider"), 20) or "rules",
        "action": action,
        "reason": _clean(raw.get("reason"), 160),
        "confidence": max(0.0, min(1.0, _num(raw.get("confidence"), 0.0))),
        "gate": raw.get("gate") if raw.get("gate") in (GATE_AUTO, GATE_CONFIRM, GATE_FALLBACK) else GATE_FALLBACK,
        "high_risk": bool(raw.get("high_risk")),
        "degraded_from": raw.get("degraded_from") if isinstance(raw.get("degraded_from"), list) else None,
        "resolved": raw.get("resolved") if isinstance(raw.get("resolved"), dict) else {"nodes": [], "source": "none"},
        "slots": raw.get("slots") if isinstance(raw.get("slots"), dict) else {},
        "plan": raw.get("plan") if isinstance(raw.get("plan"), dict) else {},
        "autorun": bool(raw.get("autorun")),
    }


def draft_changed(a: dict | None, b: dict | None) -> bool:
    if not a or not b:
        return a != b
    keys = ("action", "confidence", "gate", "reason", "provider", "resolved", "plan")
    return any(a.get(k) != b.get(k) for k in keys)
