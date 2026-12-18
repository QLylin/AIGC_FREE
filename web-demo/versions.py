"""版本 DAG（Version DAG）——分支、回放、并排评选、归档与召回。

设计目标：把"试了 A/B/C 三版，选一个，其余留着可召回"变成一等公民。
不重写 P18 已有的 history/h-*.json 快照机制，而是在其上加一层关系边：
  - 每个版本节点引用一份画布快照（snapshot id）或节点多版本（node_id:vidx）
  - parent → children 构成 DAG；root 为初始版本
  - branch 是命名分支（main / A / B / C ...），每个分支有 head
  - 状态 active / archived；归档不删除，可召回

与 intents.py / style_dna.py 同层：只做数据结构与计算，不依赖 FastAPI / 磁盘，便于单测。
持久化由 server.py 负责，落在画布目录下的 versions.json；旧画布无文件返回空 DAG。
"""
from __future__ import annotations

import time
import uuid

SCHEMA = 1
_ID_PREFIX = "ver-"
STATUSES = {"active", "archived"}
MAX_NODES = 60
MAX_LABEL = 60
MAX_NOTE = 300
MAX_BRANCH = 20
MAX_TAG = 24
MAX_TAGS = 8


def new_id() -> str:
    return _ID_PREFIX + uuid.uuid4().hex[:8]


def empty_graph(canvas_id: str = "") -> dict:
    """空 DAG。旧画布读到这个形状，前端按空分支渲染即可。"""
    return {
        "schema": SCHEMA,
        "canvas_id": canvas_id or "",
        "version": 0,
        "nodes": [],
        "branches": {},
        "current": "",
        "updated_at": 0,
    }


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def normalize_node(raw: dict, now: float) -> dict | None:
    """规范化单个版本节点；非法输入返回 None。"""
    if not isinstance(raw, dict):
        return None
    vid = str(raw.get("id") or "").strip()
    if not (vid.startswith(_ID_PREFIX) and 3 <= len(vid) <= 40):
        vid = new_id()
    parent = str(raw.get("parent") or "").strip()
    if parent == vid:
        parent = ""
    branch = _clean(raw.get("branch"), MAX_BRANCH) or "main"
    status = str(raw.get("status") or "active").strip().lower()
    if status not in STATUSES:
        status = "active"
    snapshot = _clean(raw.get("snapshot"), 80)
    try:
        score = raw.get("score")
        score = None if score in (None, "") else max(0, min(int(score), 100))
    except (TypeError, ValueError):
        score = None
    try:
        created = float(raw.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0
    if created <= 0:
        created = now
    tags = []
    for t in (raw.get("tags") or [])[:MAX_TAGS]:
        tag = _clean(t, MAX_TAG)
        if tag and tag not in tags:
            tags.append(tag)
    # 产物引用：画布快照 + 可选的节点版本锚（node_id:vidx）
    refs = []
    for r in (raw.get("refs") or [])[:20]:
        if isinstance(r, dict):
            refs.append({"node_id": _clean(r.get("node_id"), 64),
                         "vidx": max(0, int(r.get("vidx") or 0)) if str(r.get("vidx") or "0").lstrip("-").isdigit() else 0})
        elif isinstance(r, str):
            refs.append({"node_id": _clean(r, 64), "vidx": 0})
    return {
        "id": vid,
        "parent": parent,
        "branch": branch,
        "label": _clean(raw.get("label"), MAX_LABEL) or "未命名版本",
        "note": _clean(raw.get("note"), MAX_NOTE),
        "snapshot": snapshot,
        "refs": refs,
        "intents_version": _int(raw.get("intents_version")),
        "dna_version": _int(raw.get("dna_version")),
        "score": score,
        "status": status,
        "tags": tags,
        "created_at": created,
    }


def _int(value) -> int:
    try:
        return max(0, min(int(value or 0), 1_000_000))
    except (TypeError, ValueError):
        return 0


def normalize_graph(raw: dict, canvas_id: str = "", now: float | None = None) -> dict:
    """整图规范化：去重 ID、修正断链 parent、重建分支 head。"""
    now = now or time.time()
    g = empty_graph(canvas_id)
    if not isinstance(raw, dict):
        return g
    seen: set[str] = set()
    nodes: list[dict] = []
    for item in (raw.get("nodes") or [])[:MAX_NODES]:
        one = normalize_node(item, now)
        if not one:
            continue
        if one["id"] in seen:
            one["id"] = new_id()
        seen.add(one["id"])
        nodes.append(one)
    # 断链的 parent 置空（root）
    ids = {n["id"] for n in nodes}
    for n in nodes:
        if n["parent"] and n["parent"] not in ids:
            n["parent"] = ""
    g["nodes"] = nodes
    g["branches"] = rebuild_heads(nodes)
    g["current"] = str(raw.get("current") or "").strip() if str(raw.get("current") or "").strip() in ids else ""
    try:
        g["version"] = max(0, min(int(raw.get("version") or 0), 1_000_000))
    except (TypeError, ValueError):
        g["version"] = 0
    try:
        g["updated_at"] = max(0.0, float(raw.get("updated_at") or 0))
    except (TypeError, ValueError):
        g["updated_at"] = 0
    return g


def graph_changed(a: dict, b: dict) -> bool:
    """忽略 version/updated_at 比较核心内容，决定是否递增版本。"""
    def core(g: dict):
        return (
            [(n.get("id"), n.get("parent"), n.get("branch"), n.get("label"), n.get("note"),
              n.get("snapshot"), n.get("status"), n.get("score"), tuple(n.get("tags") or []))
             for n in (g.get("nodes") or [])],
            g.get("current") or "",
        )
    return core(a) != core(b)


def rebuild_heads(nodes: list[dict]) -> dict[str, str]:
    """每条分支的 head = 该分支 created_at 最新（同时间取列表靠后）的节点。"""
    heads: dict[str, dict] = {}
    for n in nodes:
        b = n.get("branch") or "main"
        cur = heads.get(b)
        if cur is None or n.get("created_at", 0) >= cur.get("created_at", 0):
            heads[b] = n
    return {b: n["id"] for b, n in heads.items()}


def children_map(nodes: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for n in nodes:
        p = n.get("parent") or ""
        if p:
            out.setdefault(p, []).append(n["id"])
    return out


def replay_path(graph: dict, node_id: str) -> list[str]:
    """回放：从 root 到该节点的路径（含该节点）。parent 缺失/成环则只返回该节点。"""
    nodes = {n["id"]: n for n in (graph.get("nodes") or [])}
    if node_id not in nodes:
        return []
    path: list[str] = []
    seen: set[str] = set()
    cur = node_id
    while cur and cur in nodes and cur not in seen:
        seen.add(cur)
        path.append(cur)
        cur = nodes[cur].get("parent") or ""
    return list(reversed(path))


def branch_point(graph: dict, a: str, b: str) -> str:
    """两个版本的最近公共祖先（用于"从哪一版开始分叉"）。"""
    pa = set(replay_path(graph, a))
    for node in reversed(replay_path(graph, b)):
        if node in pa:
            return node
    return ""


def lineage(graph: dict, node_id: str) -> list[str]:
    """某版本的全部祖先链（不含自己）。"""
    path = replay_path(graph, node_id)
    return path[:-1] if path else []


def add_branch(graph: dict, parent: str, branch: str, label: str,
               *, snapshot: str = "", refs: list | None = None,
               note: str = "", score: int | None = None,
               intents_version: int = 0, dna_version: int = 0,
               tags: list | None = None, now: float | None = None) -> dict:
    """从 parent 派生一个新版本节点（不修改入参，返回新图）。"""
    now = now or time.time()
    g = normalize_graph(dict(graph), graph.get("canvas_id", ""), now)
    ids = {n["id"] for n in g["nodes"]}
    pid = parent if parent in ids else ""
    node = normalize_node({
        "id": new_id(), "parent": pid, "branch": branch, "label": label, "note": note,
        "snapshot": snapshot, "refs": refs or [], "score": score,
        "intents_version": intents_version, "dna_version": dna_version,
        "status": "active", "created_at": now, "tags": tags or [],
    }, now)
    g["nodes"].append(node)
    g["branches"] = rebuild_heads(g["nodes"])
    g["current"] = node["id"]
    g["version"] = (g.get("version") or 0) + 1
    g["updated_at"] = now
    return g


def set_current(graph: dict, node_id: str, now: float | None = None) -> dict:
    """切换当前版本（回放/评选选中）。"""
    now = now or time.time()
    g = normalize_graph(dict(graph), graph.get("canvas_id", ""), now)
    ids = {n["id"] for n in g["nodes"]}
    if node_id not in ids:
        return g
    if g.get("current") == node_id:
        return g
    g["current"] = node_id
    g["version"] = (g.get("version") or 0) + 1
    g["updated_at"] = now
    return g


def set_status(graph: dict, node_id: str, status: str, now: float | None = None) -> dict:
    """归档 / 召回（archived ↔ active）。归档不删除。"""
    now = now or time.time()
    g = normalize_graph(dict(graph), graph.get("canvas_id", ""), now)
    status = status if status in STATUSES else "active"
    for n in g["nodes"]:
        if n["id"] == node_id:
            if n["status"] == status:
                return g
            n["status"] = status
            break
    else:
        return g
    g["version"] = (g.get("version") or 0) + 1
    g["updated_at"] = now
    return g


def set_score(graph: dict, scores: dict[str, int], now: float | None = None) -> dict:
    """批量评选打分：{node_id: 0..100}。"""
    now = now or time.time()
    g = normalize_graph(dict(graph), graph.get("canvas_id", ""), now)
    changed = False
    for n in g["nodes"]:
        if n["id"] in scores:
            val = scores[n["id"]]
            try:
                val = max(0, min(int(val), 100))
            except (TypeError, ValueError):
                continue
            if n.get("score") != val:
                n["score"] = val
                changed = True
    if changed:
        g["version"] = (g.get("version") or 0) + 1
        g["updated_at"] = now
    return g


def compare(graph: dict, node_ids: list[str], snapshots: dict | None = None) -> dict:
    """并排评选数据：返回每个版本的元信息、快照引用、分支来源与回放路径。"""
    nodes = {n["id"]: n for n in (graph.get("nodes") or [])}
    snapshots = snapshots if isinstance(snapshots, dict) else {}
    rows: list[dict] = []
    for nid in node_ids[:4]:
        n = nodes.get(nid)
        if not n:
            continue
        path = replay_path(graph, nid)
        rows.append({
            "id": n["id"],
            "label": n["label"],
            "branch": n["branch"],
            "note": n["note"],
            "score": n.get("score"),
            "status": n.get("status"),
            "snapshot": n.get("snapshot"),
            "snapshot_state": snapshots.get(n.get("snapshot") or ""),
            "refs": n.get("refs") or [],
            "intents_version": n.get("intents_version", 0),
            "dna_version": n.get("dna_version", 0),
            "path_len": len(path),
            "forked_from": branch_point(graph, nid, graph.get("current") or "") if graph.get("current") else "",
        })
    best = None
    scored = [r for r in rows if r["score"] is not None]
    if scored:
        best = max(scored, key=lambda r: r["score"])["id"]
    return {"rows": rows, "best": best, "current": graph.get("current", "")}


def seed_from_history(canvas_id: str, snapshots: list[dict]) -> dict:
    """把现有 P18 线性历史快照播种成一条 main 分支的初始 DAG（不破坏旧数据）。"""
    g = empty_graph(canvas_id)
    snaps = sorted([s for s in (snapshots or []) if isinstance(s, dict)],
                   key=lambda s: (s.get("saved_at") or s.get("t") or 0))
    if not snaps:
        return g
    now = time.time()
    parent = ""
    for i, s in enumerate(snaps):
        ts = s.get("saved_at") or s.get("t") or now
        node = normalize_node({
            "id": new_id(), "parent": parent, "branch": "main",
            "label": f"历史版本 {i + 1}", "snapshot": str(s.get("id") or s.get("name") or ""),
            "status": "active" if i == len(snaps) - 1 else "archived",
            "created_at": ts, "tags": ["seed"],
        }, now)
        g["nodes"].append(node)
        parent = node["id"]
    g["branches"] = rebuild_heads(g["nodes"])
    g["current"] = parent
    g["version"] = 1
    g["updated_at"] = now
    return g
