"""风格 DNA（Style DNA）——项目级风格记忆与一致性对比。

设计目标：把"风格"从每段提示词里重复写的词，提升为一份可复用、可人工编辑的
结构化设定（色调/质感/景别/运动/节奏/音色 + 视觉锚点图）。新镜头自动继承，
并可对比现有节点是否遵守了这份设定。

与 intents.py 的分工：
  - intents.py：意图图谱，管"改一处影响哪些镜头"（影响闭包）
  - style_dna.py：风格 DNA，管"所有镜头应该长成什么样"（一致性基线）

原则：自动抽取只给"可人工修正的默认值"，不做黑箱。所有字段用户都能改。
本模块只做数据结构与计算，不依赖 FastAPI / 磁盘，便于单测。
持久化由 server.py 负责，落在画布目录下的 style_dna.json；旧画布无文件返回默认 DNA。
"""
from __future__ import annotations

import re
import time
import uuid

SCHEMA = 1

# 六个可编辑维度 + 视觉锚点。前端按这个顺序渲染，注入提示词也按这个顺序。
FIELDS = {
    "palette": {"label": "色调", "hint": "色温/主色/对比，如 冷调霓虹、暖黄低饱和"},
    "texture": {"label": "质感", "hint": "画风/介质，如 胶片颗粒、3D 写实、水彩"},
    "shot": {"label": "景别", "hint": "惯用景别，如 中近景为主、开场远景"},
    "motion": {"label": "运镜", "hint": "镜头语言，如 缓慢推近、手持跟随"},
    "pace": {"label": "节奏", "hint": "剪辑快慢，如 每幕 5 秒、舒缓留白"},
    "sound": {"label": "音色", "hint": "配乐/人声基调，如 低沉男声、冷电子氛围"},
}
ANCHOR_ROLES = {"style": "风格锚点", "subject": "主体锚点"}
MAX_FIELD = 300
MAX_ANCHORS = 12
MAX_NOTE = 200
MAX_URL = 800
_ID_PREFIX = "sd-"

# 抽取规则：从中文/英文描述里识别维度关键词（保守，只认明确的词）
_EXTRACT = {
    "palette": ["冷调", "暖调", "暖黄", "霓虹", "赛博朋克", "低饱和", "高对比", "莫兰迪",
                "冷色", "暖色", "黑白", "复古色", "cinematic", "neon", "warm", "cool", "teal", "orange"],
    "texture": ["胶片", "颗粒", "写实", "3D", "水彩", "油画", "手绘", "像素", "二次元",
                "超现实", "工笔", "水墨", "cg", "film grain", "watercolor", "anime", "photoreal"],
    "shot": ["远景", "全景", "中景", "近景", "特写", "俯拍", "仰拍", "低角度", "航拍",
             "wide shot", "close up", "close-up", "medium shot"],
    "motion": ["推近", "拉远", "横摇", "跟随", "环绕", "手持", "固定机位", "甩镜", "升降",
               "push in", "pull back", "pan", "tracking", "orbit", "dolly", "handheld"],
    "pace": ["快剪", "慢节奏", "舒缓", "紧凑", "留白", "一镜到底", "每幕", "秒",
             "fast cut", "slow", "steady"],
    "sound": ["男声", "女声", "低沉", "清亮", "旁白", "配乐", "电子", "氛围", "钢琴", "弦乐",
              "voice", "bgm", "ambient", "piano"],
}


def new_id() -> str:
    return _ID_PREFIX + uuid.uuid4().hex[:8]


def empty_dna(canvas_id: str = "") -> dict:
    """默认 DNA。旧画布读到的是这个形状，前端按空值渲染即可。"""
    return {
        "schema": SCHEMA,
        "canvas_id": canvas_id or "",
        "version": 0,
        "fields": {k: "" for k in FIELDS},
        "anchors": [],
        "source": "manual",
        "updated_at": 0,
    }


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def normalize_dna(raw: dict, canvas_id: str = "", now: float | None = None) -> dict:
    """整份规范化：字段截断、锚点去重、来源白名单。用于保存前校验。"""
    now = now or time.time()
    dna = empty_dna(canvas_id)
    if not isinstance(raw, dict):
        return dna

    fields = raw.get("fields") if isinstance(raw.get("fields"), dict) else {}
    for key in FIELDS:
        dna["fields"][key] = _clean(fields.get(key), MAX_FIELD)

    anchors: list[dict] = []
    seen: set[str] = set()
    for a in (raw.get("anchors") or [])[:MAX_ANCHORS]:
        if not isinstance(a, dict):
            continue
        url = _clean(a.get("url"), MAX_URL)
        if not url or url in seen:
            continue
        seen.add(url)
        role = str(a.get("role") or "style").strip().lower()
        if role not in ANCHOR_ROLES:
            role = "style"
        aid = str(a.get("id") or "").strip()
        if not (aid.startswith(_ID_PREFIX) and 3 <= len(aid) <= 40):
            aid = new_id()
        anchors.append({
            "id": aid,
            "url": url,
            "role": role,
            "note": _clean(a.get("note"), MAX_NOTE),
        })
    dna["anchors"] = anchors

    source = str(raw.get("source") or "manual").strip().lower()
    dna["source"] = source if source in ("manual", "seed", "extracted") else "manual"

    try:
        dna["version"] = max(0, min(int(raw.get("version") or 0), 1_000_000))
    except (TypeError, ValueError):
        dna["version"] = 0
    try:
        dna["updated_at"] = max(0.0, float(raw.get("updated_at") or 0))
    except (TypeError, ValueError):
        dna["updated_at"] = 0
    return dna


def dna_changed(a: dict, b: dict) -> bool:
    """比较核心内容（忽略 version/updated_at/id），决定是否递增版本。"""
    fa = {k: str((a.get("fields") or {}).get(k, "")) for k in FIELDS}
    fb = {k: str((b.get("fields") or {}).get(k, "")) for k in FIELDS}
    aa = [(str(x.get("url", "")), str(x.get("role", "")), str(x.get("note", "")))
          for x in (a.get("anchors") or [])]
    ab = [(str(x.get("url", "")), str(x.get("role", "")), str(x.get("note", "")))
          for x in (b.get("anchors") or [])]
    return fa != fb or aa != ab


def extract_from_text(text: str) -> dict:
    """从描述文字里抽取各维度关键词（保守去重，返回可人工修正的默认值）。"""
    src = str(text or "")
    low = src.lower()
    out: dict[str, str] = {}
    for key, words in _EXTRACT.items():
        hits = [w for w in words if w.lower() in low]
        if hits:
            out[key] = "、".join(_dedupe(hits, 4))
    return out


def _dedupe(items, limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in items:
        x = str(x or "").strip()
        if x and x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
        if len(out) >= limit:
            break
    return out


def seed_dna(canvas_id: str, intent_graph: dict | None = None,
             scene_meta: dict | None = None, style: str = "",
             anchors: list | None = None) -> dict:
    """播种初始 DNA：只从明确存在的语义里取，取不到就留空让用户填。

    来源优先级：显式 style > 意图图谱的 style/emotion/camera/pacing 意图 > 场景元数据。
    不做"猜"的填充——宁可空着，也不要给用户一份看似完整其实错的默认值。
    """
    now = time.time()
    dna = empty_dna(canvas_id)
    collected: dict[str, list[str]] = {k: [] for k in FIELDS}

    if style:
        collected["texture"].append(_clean(style, MAX_FIELD))
        collected["palette"].append(_clean(style, MAX_FIELD))

    for it in ((intent_graph or {}).get("intents") or []):
        if not isinstance(it, dict) or it.get("enabled") is False:
            continue
        ty = it.get("type")
        val = _clean(it.get("value"), MAX_FIELD)
        if not val:
            continue
        if ty == "style":
            collected["texture"].append(val)
            collected["palette"].append(val)
        elif ty == "emotion":
            collected["sound"].append(val)
        elif ty == "camera":
            collected["motion"].append(val)
        elif ty == "pacing":
            collected["pace"].append(val)

    scenes = scene_meta if isinstance(scene_meta, dict) else {}
    for v in scenes.values():
        if not isinstance(v, dict):
            continue
        for src_key, dst_key in (("visual_tone", "palette"), ("camera", "motion"),
                                 ("emotion", "sound"), ("duration_seconds", "pace")):
            val = v.get(src_key)
            if val in (None, ""):
                continue
            txt = _clean(f"{val} 秒" if src_key == "duration_seconds" else val, MAX_FIELD)
            collected[dst_key].append(txt)

    for key in FIELDS:
        dna["fields"][key] = "、".join(_dedupe(collected[key], 4))[:MAX_FIELD]

    # 锚点：去重、限数量，缺失字段补默认值
    norm = normalize_dna({"anchors": anchors or [], "source": "seed"}, canvas_id, now)
    dna["anchors"] = norm["anchors"]
    dna["source"] = "seed"
    dna["version"] = 1 if any(dna["fields"].values()) or dna["anchors"] else 0
    dna["updated_at"] = now if dna["version"] else 0
    return dna


def prompt_suffix(dna: dict) -> str:
    """把 DNA 拼成可附加到新幕提示词的一致性约束串（有内容才返回）。"""
    parts: list[str] = []
    fields = dna.get("fields") or {}
    for key, meta in FIELDS.items():
        val = _clean(fields.get(key), MAX_FIELD)
        if val:
            parts.append(f"{meta['label']}：{val}")
    if not parts:
        return ""
    base = "统一风格设定（本项目所有镜头遵守）：" + "；".join(parts)
    anchors = dna.get("anchors") or []
    style_anchors = sum(1 for a in anchors if (a.get("role") or "style") == "style")
    if style_anchors:
        base += f"；并严格参照 {style_anchors} 张风格锚点图。"
    return base


def apply_to_prompt(dna: dict, prompt: str, mode: str = "append") -> str:
    """把 DNA 应用到一段提示词。append=追加约束；prepend=前置；replace 不使用。"""
    suffix = prompt_suffix(dna)
    if not suffix:
        return str(prompt or "")
    base = str(prompt or "").strip()
    if mode == "prepend":
        return suffix + ("\n" + base if base else "")
    return (base + "\n" + suffix).strip()


def consistency_report(dna: dict, nodes: list) -> dict:
    """对比节点提示词是否遵守 DNA。返回每个节点的命中/缺失维度与整体覆盖率。

    只做关键词级的弱检查（可解释、可修正），不做"像不像"的主观判定：
      - 维度值为空 → 不计入分母
      - 节点文本含该维度的任一关键词 → 命中
    """
    fields = {k: _clean((dna.get("fields") or {}).get(k), MAX_FIELD) for k in FIELDS}
    active = {k: _tokenize(v) for k, v in fields.items() if v}
    rows: list[dict] = []
    hit_total = 0
    dim_total = 0

    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "")
        text = _node_text(n).lower()
        hits: list[str] = []
        misses: list[str] = []
        for key in FIELDS:
            words = active.get(key)
            if not words:
                continue
            dim_total += 1
            if any(w.lower() in text for w in words):
                hits.append(key)
                hit_total += 1
            else:
                misses.append(key)
        rate = (len(hits) / (len(hits) + len(misses))) if (hits or misses) else 0.0
        rows.append({
            "node_id": nid,
            "note": _clean(n.get("note"), MAX_NOTE),
            "hits": hits,
            "misses": misses,
            "coverage": round(rate, 2),
        })

    overall = round(hit_total / dim_total, 4) if dim_total else 0.0
    return {
        "version": int(dna.get("version") or 0),
        "dimensions": [k for k in FIELDS if fields.get(k)],
        "nodes": rows,
        "overall": overall,
        "checked_dimensions": dim_total,
    }


def _tokenize(value: str) -> list[str]:
    """把维度值切成可用于弱匹配的词：按分隔符切，保留 2 字以上中文与 3 字以上英文。"""
    parts = re.split(r"[、，,；;/|\s]+", str(value or ""))
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if len(p) >= 2 and not p.lower() in ("and", "with", "the"):
            out.append(p)
    return out[:8]


def _node_text(n: dict) -> str:
    buf: list[str] = []
    for key in ("note", "prompt", "text"):
        if n.get(key):
            buf.append(str(n[key]))
    data = n.get("data")
    if isinstance(data, dict):
        for key in ("prompt", "image_prompt", "motion_prompt", "text", "title"):
            if data.get(key):
                buf.append(str(data[key]))
    out = n.get("out")
    if isinstance(out, dict):
        for key in ("prompt", "note"):
            if out.get(key):
                buf.append(str(out[key]))
    return " ".join(buf)
