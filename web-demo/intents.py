"""意图图谱（Intent Graph）数据结构与纯逻辑。

设计目标：把角色/场景/风格/情绪/节奏/镜头语言从"提示词里的词"提升为
有稳定 ID、有版本、有绑定关系的一等公民节点。改一个意图时，能算出
受影响的画布节点闭包（只重生成相关镜头，其余保持像素级一致）。

本模块只处理数据结构与计算，不依赖 FastAPI / 磁盘，便于单测。
持久化由 server.py 负责，落在画布目录下的 intents.json。
旧画布没有该文件时视为空图，完全兼容。
"""
from __future__ import annotations

import re
import time
import uuid

SCHEMA = 1

# 意图类型：与创作台语义字段对齐，前端用它决定图标与颜色
TYPES = {
    "character": {"label": "角色", "hint": "人物/主体的稳定外观"},
    "scene": {"label": "场景", "hint": "环境/地点/时间"},
    "style": {"label": "风格", "hint": "画风/色调/质感，全片统一"},
    "emotion": {"label": "情绪", "hint": "这一幕的情绪基调"},
    "pacing": {"label": "节奏", "hint": "镜头时长与剪辑快慢"},
    "camera": {"label": "镜头", "hint": "景别与运镜语言"},
}

MAX_INTENTS = 60
MAX_BINDINGS = 200
MAX_VALUE = 600
MAX_NAME = 40
_ID_PREFIX = "in-"


def new_id() -> str:
    return _ID_PREFIX + uuid.uuid4().hex[:8]


def empty_graph(canvas_id: str = "") -> dict:
    """空图谱。旧画布读到的是这个形状，前端按空数组渲染即可。"""
    return {
        "schema": SCHEMA,
        "canvas_id": canvas_id or "",
        "version": 0,
        "intents": [],
        "updated_at": 0,
    }


def _clean_text(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def normalize_intent(raw: dict, now: float) -> dict | None:
    """把单条意图规范化；非法输入返回 None。不修改入参。"""
    if not isinstance(raw, dict):
        return None
    ty = str(raw.get("type") or "").strip().lower()
    if ty not in TYPES:
        return None
    value = _clean_text(raw.get("value"), MAX_VALUE)
    if not value:
        return None
    iid = str(raw.get("id") or "").strip()
    if not (iid.startswith(_ID_PREFIX) and 3 <= len(iid) <= 40):
        iid = new_id()
    try:
        version = int(raw.get("version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version < 1 or version > 10_000:
        version = 1
    try:
        updated = float(raw.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated = 0
    if updated <= 0:
        updated = now
    source = str(raw.get("source") or "manual").strip().lower()
    if source not in ("manual", "seed", "extracted"):
        source = "manual"
    bindings = []
    seen = set()
    for b in (raw.get("bindings") or [])[:MAX_BINDINGS]:
        nid = str(b if isinstance(b, str) else (b.get("node_id") or b.get("node") or "")).strip()
        if nid and nid not in seen and len(nid) <= 64:
            seen.add(nid)
            bindings.append(nid)
    return {
        "id": iid,
        "type": ty,
        "name": _clean_text(raw.get("name"), MAX_NAME) or TYPES[ty]["label"],
        "value": value,
        "source": source,
        "enabled": bool(raw.get("enabled", True)),
        "version": version,
        "updated_at": updated,
        "bindings": bindings,
    }


def normalize_graph(raw: dict, canvas_id: str = "", now: float | None = None) -> dict:
    """整图规范化：去重 ID、限数量、保留版本。用于保存前校验。"""
    now = now or time.time()
    graph = empty_graph(canvas_id)
    if not isinstance(raw, dict):
        return graph
    seen: set[str] = set()
    intents: list[dict] = []
    for item in (raw.get("intents") or [])[:MAX_INTENTS]:
        one = normalize_intent(item, now)
        if not one:
            continue
        if one["id"] in seen:
            one["id"] = new_id()  # 重复 ID 自动改派，避免绑定错乱
        seen.add(one["id"])
        intents.append(one)
    graph["intents"] = intents
    try:
        graph["version"] = max(0, min(int(raw.get("version") or 0), 1_000_000))
    except (TypeError, ValueError):
        graph["version"] = 0
    return graph


def carry_over_ids(raw_intents, prev_graph: dict) -> list:
    """给没有稳定 id 的意图复用上一版 id（按 type+value 匹配）。

    前端可能只提交 type/value/bindings 而不带 id；若不复用，每次保存都会
    生成新 id，导致 graph_changed 误判为内容变化、版本虚涨、绑定错乱。
    返回补齐 id 后的新列表，不修改入参。
    """
    pool: dict[tuple[str, str], list[str]] = {}
    for i in (prev_graph.get("intents") or []):
        if not isinstance(i, dict):
            continue
        key = (str(i.get("type") or ""), str(i.get("value") or ""))
        pool.setdefault(key, []).append(str(i.get("id") or ""))

    out: list = []
    for raw in (raw_intents or []):
        item = dict(raw) if isinstance(raw, dict) else raw
        if isinstance(item, dict):
            iid = str(item.get("id") or "").strip()
            valid = iid.startswith(_ID_PREFIX) and 3 <= len(iid) <= 40
            if not valid:
                key = (str(item.get("type") or ""), str(item.get("value") or "").strip())
                bucket = pool.get(key) or []
                if bucket:
                    item["id"] = bucket.pop(0)
        out.append(item)
    return out


def graph_changed(a: dict, b: dict) -> bool:
    """比较两张图的核心内容（忽略 version/updated_at），用于决定是否递增版本。"""
    key_a = [(i["id"], i["type"], i["value"], i["enabled"], tuple(i["bindings"]))
             for i in a.get("intents") or []]
    key_b = [(i["id"], i["type"], i["value"], i["enabled"], tuple(i["bindings"]))
             for i in b.get("intents") or []]
    return key_a != key_b


def _edge_map(edges) -> dict[str, list[str]]:
    """from -> [to]，只保留合法 id。"""
    m: dict[str, list[str]] = {}
    for e in edges or []:
        if not isinstance(e, dict):
            continue
        src = str(e.get("from") or "").strip()
        dst = str(e.get("to") or "").strip()
        if src and dst:
            m.setdefault(src, []).append(dst)
    return m


def impact_closure(graph: dict, changed_ids, edges) -> dict:
    """给定变更的意图 ID，算出需要重生成的画布节点闭包。

    规则：
      1. 命中意图所绑定的画布节点 = 直接影响（direct）
      2. 沿 edges 向下游传播（a->b 表示 b 依赖 a）= 间接影响（downstream）
      3. 未绑定任何节点的意图只返回空闭包

    返回 {direct:[...], downstream:[...], nodes:[...], intents:[...]}
    """
    wanted = {str(x) for x in (changed_ids or [])}
    by_id = {i["id"]: i for i in (graph.get("intents") or []) if isinstance(i, dict)}
    matched = [i for i in wanted if i in by_id and by_id[i].get("enabled")]
    direct: set[str] = set()
    for iid in matched:
        direct.update(by_id[iid].get("bindings") or [])

    adjacency = _edge_map(edges)
    downstream: set[str] = set()
    stack = list(direct)
    while stack:
        cur = stack.pop()
        for nxt in adjacency.get(cur, []):
            if nxt in direct or nxt in downstream:
                continue
            downstream.add(nxt)
            stack.append(nxt)

    nodes = sorted(direct | downstream)
    return {
        "intents": sorted(matched),
        "direct": sorted(direct),
        "downstream": sorted(downstream),
        "nodes": nodes,
    }


def _dedupe(items: list[str], limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in items:
        x = str(x or "").strip()
        if x and x not in seen:
            seen.add(x)
            out.append(x)
        if len(out) >= limit:
            break
    return out


def seed_from_scenes(scene_meta: dict, characters=None, style: str = "") -> list[dict]:
    """从创作台会话的语义字段播种初始意图（仅 seed，不猜测太多）。

    - 每个角色的名字 → character 意图
    - 会话风格 → style 意图
    - 各幕的 emotion / camera 去重 → emotion / camera 意图
    绑定暂为空：导入画布后由前端/用户把意图绑到具体节点。
    """
    now = time.time()
    seeds: list[dict] = []

    def add(ty: str, value: str, name: str = ""):
        value = _clean_text(value, MAX_VALUE)
        if not value:
            return
        seeds.append({
            "id": new_id(), "type": ty, "name": _clean_text(name, MAX_NAME) or TYPES[ty]["label"],
            "value": value, "source": "seed", "enabled": True, "version": 1,
            "updated_at": now, "bindings": [],
        })

    if style:
        add("style", style)
    for c in _dedupe([x if isinstance(x, str) else (x or {}).get("name", "") for x in (characters or [])], 8):
        add("character", c, c)

    scenes = scene_meta if isinstance(scene_meta, dict) else {}
    emotions: list[str] = []
    cameras: list[str] = []
    for key in sorted(scenes, key=lambda k: (str(k).isdigit(), str(k))):
        sc = scenes.get(key)
        if not isinstance(sc, dict):
            continue
        emotions.append(_clean_text(sc.get("emotion"), MAX_VALUE))
        cameras.append(_clean_text(sc.get("camera"), MAX_VALUE))
    for e in _dedupe(emotions, 8):
        add("emotion", e)
    for c in _dedupe(cameras, 8):
        add("camera", c)
    return seeds[:MAX_INTENTS]


def seed_graph(canvas_id: str, scene_meta: dict, nodes: list,
               characters=None, style: str = "", now: float | None = None) -> dict:
    """导入画布时播种一张带初步绑定的意图图。

    绑定规则（保守，只绑能明确匹配的）：
      - style：绑到所有图像/视频节点（全片统一风格）
      - emotion / camera：按节点 note 里的「第 N 幕」绑到该幕的画面节点
      - character：暂不自动绑定，交给用户在画布上关联（避免误绑）
    """
    now = now or time.time()
    graph = empty_graph(canvas_id)
    seeds = seed_from_scenes(scene_meta, characters, style)

    # 解析每个节点的幕号与类型
    by_scene: dict[str, list[str]] = {}
    visual_nodes: list[str] = []
    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "").strip()
        ty = str(n.get("type") or "")
        if not nid:
            continue
        if ty in ("image", "video"):
            visual_nodes.append(nid)
        m = re.search(r"第\s*(\d+)\s*幕", str(n.get("note") or ""))
        if m:
            by_scene.setdefault(m.group(1), []).append(nid)

    # scene_meta 的键 → 每条 emotion/camera 的原文，用于找到对应意图
    scene_emotion: dict[str, str] = {}
    scene_camera: dict[str, str] = {}
    if isinstance(scene_meta, dict):
        for k, v in scene_meta.items():
            if not isinstance(v, dict):
                continue
            scene_emotion[str(k)] = _clean_text(v.get("emotion"), MAX_VALUE)
            scene_camera[str(k)] = _clean_text(v.get("camera"), MAX_VALUE)

    for intent in seeds:
        if intent["type"] == "style":
            intent["bindings"] = list(visual_nodes)
        elif intent["type"] in ("emotion", "camera"):
            table = scene_emotion if intent["type"] == "emotion" else scene_camera
            if intent["value"] not in table.values():
                continue
            for key, val in table.items():
                if val == intent["value"]:
                    for nid in by_scene.get(key, []):
                        if nid not in intent["bindings"]:
                            intent["bindings"].append(nid)

    graph["intents"] = seeds[:MAX_INTENTS]
    graph["version"] = 1 if graph["intents"] else 0
    graph["updated_at"] = now if graph["intents"] else 0
    return graph
