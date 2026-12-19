"""预算感知调度（Budget-aware Scheduling）——增量重生成的执行计划层。

设计目标：把「意图图谱的影响闭包」真正接到执行上。前三步解决了
"改一处影响哪些镜头"（intents）、"所有镜头该长成什么样"（style_dna）、
"哪个方案被选中"（versions），本模块解决"在预算内先重生成哪些、按什么顺序、
花多少、还剩多少"——让一次改动只重生成受影响的节点，且花费可控、可预览、
可分批。

与 intents.py / style_dna.py / versions.py 同层：只做数据结构与计算，
不依赖 FastAPI / 磁盘，便于单测。持久化由 server.py 负责，落在画布目录
的 budget.json；旧画布无该文件返回默认配置，零破坏兼容。

核心概念：
  - cost：单节点成本估算（按 kind / candidates / duration / resolution 加权），
    单位是与厂商无关的"信用点"，仅用于相对比较与预算约束，不等于真实账单。
  - plan：一次增量重生成的执行计划，由影响闭包节点 + 预算上限生成：
      * 按优先级排序（依赖先、镜头顺序其次）
      * 在预算内切出可执行的批次，超预算的节点标为 deferred（延后）
      * 给出总成本、剩余预算、被跳过的节点
  - ledger：画布级执行账本，记录已花费信用点（按天重置），防止反复重生成失控。
"""
from __future__ import annotations

import time
import uuid

SCHEMA = 1
_ID_PREFIX = "plan-"

# 单节点基础成本（信用点）。视频 >> 图像 > 音频，符合真实相对开销。
BASE_COST = {
    "image": 3,
    "video": 20,
    "audio": 2,
    "text": 0,
    "note": 0,
    "out": 0,     # 输出/汇总节点直接取上游产物，不触发生成，成本必须为 0
}
DEFAULT_BASE = 3

# 分辨率权重：更高清更贵。
RES_FACTOR = {"480p": 0.6, "720p": 1.0, "1080p": 1.8, "4k": 3.0}
# 时长（秒）按每超出 5 秒加一档，向下取整。
DURATION_STEP = 5.0

# 优先级：值越小越先执行（文本先产出提示词，汇总节点只取上游产物排最后）。
PRIORITY = {"text": 5, "image": 10, "audio": 20, "video": 30, "out": 40}

DEFAULT_BUDGET = 100          # 单次计划默认预算上限
DEFAULT_DAILY_LIMIT = 500     # 画布每日默认额度
MAX_NODES = 120
MAX_NAME = 60
MAX_PLANS = 30


def new_id() -> str:
    return _ID_PREFIX + uuid.uuid4().hex[:8]


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def empty_config(canvas_id: str = "") -> dict:
    """默认预算配置。旧画布读到这个形状，前端按默认值渲染即可。"""
    return {
        "schema": SCHEMA,
        "canvas_id": canvas_id or "",
        "budget": DEFAULT_BUDGET,
        "daily_limit": DEFAULT_DAILY_LIMIT,
        "strategy": "dependency_first",     # dependency_first | cheapest_first | scene_order
        "ledger": {},                        # {YYYYMMDD: spent}
        "plans": [],
        "version": 0,
        "updated_at": 0,
    }


def normalize_config(raw: dict, canvas_id: str = "") -> dict:
    """规范化预算配置：夹紧阈值、去重计划、保留账本。"""
    cfg = empty_config(canvas_id)
    if not isinstance(raw, dict):
        return cfg
    for key, default in (("budget", DEFAULT_BUDGET), ("daily_limit", DEFAULT_DAILY_LIMIT)):
        value = raw.get(key)
        if value is None or value == "":
            cfg[key] = default
            continue
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            cfg[key] = default
            continue
        cfg[key] = parsed if 1 <= parsed <= 1_000_000 else default
    strategy = str(raw.get("strategy") or "").strip().lower()
    cfg["strategy"] = strategy if strategy in (
        "dependency_first", "cheapest_first", "scene_order") else "dependency_first"
    ledger = {}
    for day, spent in (raw.get("ledger") or {}).items():
        try:
            v = max(0.0, min(_num(spent), 1_000_000.0))
        except Exception:  # noqa: BLE001
            v = 0.0
        if v > 0:
            ledger[str(day)[:8]] = round(v, 2)
    cfg["ledger"] = ledger
    plans = []
    seen = set()
    for p in (raw.get("plans") or [])[:MAX_PLANS]:
        one = normalize_plan(p)
        if one and one["id"] not in seen:
            seen.add(one["id"])
            plans.append(one)
    cfg["plans"] = plans
    try:
        cfg["version"] = max(0, min(int(raw.get("version") or 0), 1_000_000))
    except (TypeError, ValueError):
        cfg["version"] = 0
    cfg["updated_at"] = max(0.0, _num(raw.get("updated_at")))
    return cfg


def config_changed(a: dict, b: dict) -> bool:
    """比较核心配置（忽略账本/版本/时间），用于决定是否递增版本。"""
    keys = ("budget", "daily_limit", "strategy")
    return any(a.get(k) != b.get(k) for k in keys)


# ------------------------------------------------------------------ 成本估算

def estimate_cost(node: dict) -> int:
    """估算单个画布节点的成本（信用点，向上取整到整数）。

    规则（保守，宁可高估便于约束）：
      base(kind) × resolution × (1 + 时长档 × 0.5) × candidates
    text / note 等不消耗生成额度的节点成本为 0。
    """
    if not isinstance(node, dict):
        return 0
    kind = str(node.get("kind") or node.get("type") or "").strip().lower()
    base = BASE_COST.get(kind, DEFAULT_BASE)
    if base <= 0:
        return 0
    out = node.get("out") if isinstance(node.get("out"), dict) else {}
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    resolution = str(out.get("resolution") or data.get("resolution") or "720p").strip().lower()
    factor = RES_FACTOR.get(resolution, 1.0)
    duration = _num(out.get("duration") or data.get("duration") or 0)
    duration_factor = 1.0 + max(0, int(duration // DURATION_STEP)) * 0.5
    try:
        candidates = max(1, min(int(out.get("candidates") or data.get("candidates") or 1), 4))
    except (TypeError, ValueError):
        candidates = 1
    cost = base * factor * duration_factor * candidates
    return max(1, int(cost + 0.9999))


def estimate_nodes(nodes: list) -> dict:
    """批量估算：返回逐节点成本、总额与按 kind 的小计。"""
    rows = []
    total = 0
    by_kind: dict[str, int] = {}
    for n in nodes or []:
        nid = str((n or {}).get("id") or "") if isinstance(n, dict) else ""
        kind = str((n or {}).get("kind") or (n or {}).get("type") or "image") if isinstance(n, dict) else "image"
        c = estimate_cost(n)
        rows.append({"node_id": nid, "kind": kind, "cost": c})
        total += c
        by_kind[kind] = by_kind.get(kind, 0) + c
    return {"rows": rows, "total": total, "by_kind": by_kind, "count": len(rows)}


# ------------------------------------------------------------------ 账本

def spent_today(cfg: dict, day: str | None = None) -> float:
    day = day or time.strftime("%Y%m%d")
    return round(max(0.0, _num((cfg.get("ledger") or {}).get(day))), 2)


def remaining_today(cfg: dict, day: str | None = None) -> int:
    return max(0, int(_num(cfg.get("daily_limit"), DEFAULT_DAILY_LIMIT) - spent_today(cfg, day)))


def record_spend(cfg: dict, amount: float, day: str | None = None) -> dict:
    """在账本里记一笔花费，返回新配置（不修改入参）。"""
    day = day or time.strftime("%Y%m%d")
    out = dict(cfg)
    ledger = dict(cfg.get("ledger") or {})
    ledger[day] = round(max(0.0, _num(ledger.get(day))) + max(0.0, _num(amount)), 2)
    # 只保留最近 30 天，避免账本无限膨胀
    if len(ledger) > 30:
        keep = sorted(ledger)[-30:]
        ledger = {k: ledger[k] for k in keep}
    out["ledger"] = ledger
    return out


# ------------------------------------------------------------------ 执行计划

def normalize_plan(raw: dict) -> dict | None:
    """规范化单个执行计划；非法输入返回 None。"""
    if not isinstance(raw, dict):
        return None
    pid = str(raw.get("id") or "").strip()
    if not (pid.startswith(_ID_PREFIX) and 3 <= len(pid) <= 40):
        pid = new_id()
    try:
        created = float(raw.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0
    if created <= 0:
        created = time.time()
    steps = []
    for s in (raw.get("steps") or [])[:MAX_NODES]:
        if not isinstance(s, dict):
            continue
        nid = _clean(s.get("node_id"), 64)
        if not nid:
            continue
        try:
            cost = max(0, int(s.get("cost") or 0))
        except (TypeError, ValueError):
            cost = 0
        try:
            priority = int(s.get("priority") or 99)
        except (TypeError, ValueError):
            priority = 99
        steps.append({
            "node_id": nid,
            "kind": _clean(s.get("kind"), 20) or "image",
            "cost": cost,
            "priority": priority,
            "status": _clean(s.get("status"), 16) or "pending",
        })
    return {
        "id": pid,
        "name": _clean(raw.get("name"), MAX_NAME) or "增量重生成",
        "strategy": _clean(raw.get("strategy"), 24) or "dependency_first",
        "created_at": created,
        "budget": max(0, int(_num(raw.get("budget")))),
        "total_cost": max(0, int(_num(raw.get("total_cost")))),
        "planned_cost": max(0, int(_num(raw.get("planned_cost")))),
        "steps": steps,
        "deferred": [_clean(x, 64) for x in (raw.get("deferred") or []) if str(x).strip()][:MAX_NODES],
        "status": _clean(raw.get("status"), 16) or "draft",
        "source": _clean_source(raw.get("source")),
    }


def _clean_source(value) -> dict:
    """保留计划来源标记（如意图路由的 provider/action/gate），供追溯；仅接受受限 dict。"""
    if not isinstance(value, dict):
        return {}
    out = {}
    for k in ("router", "action", "gate", "name"):
        v = value.get(k)
        if v not in (None, ""):
            out[k] = _clean(v, 40)
    if "confidence" in value:
        try:
            out["confidence"] = max(0.0, min(1.0, float(value["confidence"])))
        except (TypeError, ValueError):
            pass
    return out


def _scene_index(note) -> int:
    """从节点 note 里抽「第 N 幕」的序号，用于 scene_order 策略。"""
    import re
    m = re.search(r"第\s*(\d+)\s*幕", str(note or ""))
    return int(m.group(1)) if m else 10_000


def make_plan(cfg: dict, nodes: list, impact: dict, edges=None,
              budget: int | None = None, name: str = "", now: float | None = None) -> dict:
    """生成本次增量重生成计划。

    - 只纳入影响闭包里的节点（impact.nodes）；其余节点像素级不动。
    - 按 strategy 排序：
        dependency_first：依赖（被指向更少、入度小）优先，其次 kind 优先级
        cheapest_first：成本从低到高，先出便宜的
        scene_order：按「第 N 幕」顺序
    - 在 budget 内切出可执行步骤；超预算节点进 deferred，不执行。
    """
    now = now or time.time()
    impact = impact or {}
    wanted = {str(x) for x in (impact.get("nodes") or [])}
    if not wanted:
        wanted = {str(x) for x in (impact.get("direct") or [])}
    by_id = {str((n or {}).get("id") or ""): n for n in (nodes or []) if isinstance(n, dict)}
    budget = max(1, int(budget if budget is not None else cfg.get("budget") or DEFAULT_BUDGET))
    limit = min(budget, remaining_today(cfg))  # 同时受当日额度约束

    candidates = []
    for nid in wanted:
        node = by_id.get(nid)
        if not node:
            continue
        kind = str(node.get("kind") or node.get("type") or "image").strip().lower()
        cost = estimate_cost(node)
        idx = _scene_index(node.get("note"))
        candidates.append({"node_id": nid, "kind": kind, "cost": cost,
                           "scene": idx, "priority": PRIORITY.get(kind, 99)})

    strategy = cfg.get("strategy") or "dependency_first"
    if strategy == "cheapest_first":
        candidates.sort(key=lambda x: (x["cost"], x["priority"], x["node_id"]))
    elif strategy == "scene_order":
        candidates.sort(key=lambda x: (x["scene"], x["priority"], x["node_id"]))
    else:  # dependency_first：入度小的先；同层按 kind 优先级
        indeg = {}
        for e in (edges or []):
            if isinstance(e, dict):
                src = str(e.get("from") or "").strip()
                dst = str(e.get("to") or "").strip()
                if src and dst:
                    indeg[dst] = indeg.get(dst, 0) + 1
        candidates.sort(key=lambda x: (indeg.get(x["node_id"], 0), x["priority"], x["node_id"]))

    steps = []
    deferred = []
    spent = 0
    for c in candidates:
        if c["cost"] == 0 or spent + c["cost"] <= limit:
            steps.append({"node_id": c["node_id"], "kind": c["kind"],
                          "cost": c["cost"], "priority": c["priority"], "status": "pending"})
            spent += c["cost"]
        else:
            deferred.append(c["node_id"])

    total = sum(c["cost"] for c in candidates)
    return {
        "id": new_id(),
        "name": _clean(name, MAX_NAME) or f"增量重生成（{len(steps)} 节点）",
        "strategy": strategy,
        "created_at": now,
        "budget": budget,
        "total_cost": total,
        "planned_cost": spent,
        "steps": steps,
        "deferred": deferred,
        "status": "draft",
    }


def advance_plan(cfg: dict, plan: dict, node_id: str, status: str = "done") -> tuple[dict, dict]:
    """推进计划里某节点的状态，done 时把其成本记入账本。返回 (新配置, 新计划)。"""
    out = dict(cfg)
    plans = [dict(p) for p in (cfg.get("plans") or [])]
    target = None
    for idx, p in enumerate(plans):
        if p.get("id") == plan.get("id"):
            steps = [dict(s) for s in (p.get("steps") or [])]
            charged = 0
            for s in steps:
                if s.get("node_id") == node_id:
                    s["status"] = status
                    if status == "done":
                        charged = int(s.get("cost") or 0)
                    break
            p["steps"] = steps
            done = sum(1 for s in steps if s.get("status") == "done")
            p["status"] = "completed" if done == len(steps) and steps else (
                "running" if done else "draft")
            plans[idx] = p
            target = p
            if charged:
                out = record_spend(out, charged)
            break
    if target is None:
        return cfg, plan
    out["plans"] = plans[-MAX_PLANS:]
    return out, target


def save_plan(cfg: dict, plan: dict) -> dict:
    """把计划加入配置的 plans 列表（不修改入参）。"""
    out = dict(cfg)
    plans = [dict(p) for p in (cfg.get("plans") or []) if p.get("id") != plan.get("id")]
    plans.append(dict(plan))
    out["plans"] = plans[-MAX_PLANS:]
    return out


def config_changed_full(a: dict, b: dict) -> bool:
    """含账本/计划的完整变化检测，用于决定是否写盘（保存时总调用）。"""
    ka = (a.get("budget"), a.get("daily_limit"), a.get("strategy"),
          len(a.get("plans") or []), sorted((a.get("ledger") or {}).items()))
    kb = (b.get("budget"), b.get("daily_limit"), b.get("strategy"),
          len(b.get("plans") or []), sorted((b.get("ledger") or {}).items()))
    return ka != kb
