"""计划执行器（Plan Executor）——把预算调度产出的计划真正落成一批「按序重出图/视频」的运行记录。

前四步：意图图谱管「改一处影响哪些镜头」、风格 DNA 管「长成什么样」、版本 DAG 管
「选哪一版」、预算调度管「在预算内先做哪些、花多少」。本模块补上最后一段：
把计划（plan）接成批次运行（run）——逐节点推进 pending → running → done/failed，
成功才记入账本，失败可只重试失败项，运行中随时可取消。

与 intents.py / style_dna.py / versions.py / budget.py 同层：纯状态机，不依赖
FastAPI / 磁盘 / 生成调用，便于单测。真正的生成调用、结果回写 canvas.json 与
账本同步由 server.py 的批次执行器负责；运行记录独立存画布目录的 runs.json，
旧画布无该文件返回空列表，零破坏兼容。
"""
from __future__ import annotations

import time
import uuid

SCHEMA = 1
_ID_PREFIX = "run-"
MAX_RUNS = 20
MAX_STEPS = 120
MAX_ERROR = 240

# 步骤状态
STEP_PENDING = "pending"
STEP_RUNNING = "running"
STEP_DONE = "done"
STEP_FAILED = "failed"
STEP_CANCELLED = "cancelled"
STEP_FINAL = {STEP_DONE, STEP_FAILED, STEP_CANCELLED}

# 批次状态
RUN_QUEUED = "queued"
RUN_RUNNING = "running"
RUN_COMPLETED = "completed"   # 全部成功
RUN_PARTIAL = "partial"       # 部分成功、部分失败
RUN_FAILED = "failed"         # 全部失败
RUN_CANCELLED = "cancelled"   # 被取消
RUN_FINAL = {RUN_COMPLETED, RUN_PARTIAL, RUN_FAILED, RUN_CANCELLED}


def new_id() -> str:
    return _ID_PREFIX + uuid.uuid4().hex[:8]


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default=0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _ts(value, default: float = 0.0) -> float:
    v = _num(value, default)
    return max(0.0, v) if v > 0 else default


def _clamp_candidates(value) -> list:
    """候选结果列表规范化：最多 4 项，每项含 url/file。"""
    out = []
    for item in (value if isinstance(value, list) else [])[:4]:
        if not isinstance(item, dict):
            continue
        url = _clean(item.get("url"), 400)
        file = _clean(item.get("file"), 200)
        if url or file:
            out.append({"url": url, "file": file})
    return out


# ------------------------------------------------------------------ 结构规范化

def empty_store(canvas_id: str = "") -> dict:
    """默认运行记录库（旧画布没有 runs.json 时前端拿到的就是这个）。"""
    return {
        "schema": SCHEMA,
        "canvas_id": canvas_id or "",
        "runs": [],
        "version": 0,
        "updated_at": 0,
    }


def normalize_step(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    nid = _clean(raw.get("node_id"), 64)
    if not nid:
        return None
    status = _clean(raw.get("status"), 16) or STEP_PENDING
    if status not in (STEP_PENDING, STEP_RUNNING, STEP_DONE, STEP_FAILED, STEP_CANCELLED):
        status = STEP_PENDING
    duration = raw.get("duration")
    try:
        duration = round(float(duration), 2) if duration is not None else None
    except (TypeError, ValueError):
        duration = None
    out = {
        "node_id": nid,
        "kind": _clean(raw.get("kind"), 20) or "image",
        "cost": max(0, _int(raw.get("cost"), 0)),
        "status": status,
        "url": _clean(raw.get("url"), 400),
        "file": _clean(raw.get("file"), 200),
        "duration": duration,
        "candidates": _clamp_candidates(raw.get("candidates")),
        "engine": _clean(raw.get("engine"), 20),
        "note": _clean(raw.get("note"), 80),
        "error": _clean(raw.get("error"), MAX_ERROR),
        "started_at": _ts(raw.get("started_at")),
        "finished_at": _ts(raw.get("finished_at")),
    }
    return out


def normalize_run(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    rid = _clean(raw.get("id"), 40)
    if not (rid.startswith(_ID_PREFIX) and 3 <= len(rid) <= 40):
        rid = new_id()
    steps = []
    seen = set()
    for s in (raw.get("steps") or [])[:MAX_STEPS]:
        one = normalize_step(s)
        if one and one["node_id"] not in seen:
            seen.add(one["node_id"])
            steps.append(one)
    status = _clean(raw.get("status"), 16) or RUN_QUEUED
    if status not in (RUN_QUEUED, RUN_RUNNING, RUN_COMPLETED, RUN_PARTIAL, RUN_FAILED, RUN_CANCELLED):
        status = RUN_QUEUED
    created = _ts(raw.get("created_at")) or time.time()
    return {
        "id": rid,
        "plan_id": _clean(raw.get("plan_id"), 40),
        "plan_name": _clean(raw.get("plan_name"), 60),
        "name": _clean(raw.get("name"), 60) or "增量重生成批次",
        "strategy": _clean(raw.get("strategy"), 24) or "dependency_first",
        "budget": max(0, _int(raw.get("budget"), 0)),
        "total_cost": max(0, _int(raw.get("total_cost"), 0)),
        "planned_cost": max(0, _int(raw.get("planned_cost"), 0)),
        "spent": max(0, _int(raw.get("spent"), 0)),
        "deferred": [_clean(x, 64) for x in (raw.get("deferred") or []) if str(x).strip()][:MAX_STEPS],
        "status": status,
        "current": _clean(raw.get("current"), 64),
        "error": _clean(raw.get("error"), MAX_ERROR),
        "steps": steps,
        "created_at": created,
        "started_at": _ts(raw.get("started_at")),
        "finished_at": _ts(raw.get("finished_at")),
        "updated_at": _ts(raw.get("updated_at")),
    }


def normalize_store(raw: dict, canvas_id: str = "") -> dict:
    store = empty_store(canvas_id)
    if not isinstance(raw, dict):
        return store
    runs = []
    seen = set()
    for r in (raw.get("runs") or [])[:MAX_RUNS * 2]:
        one = normalize_run(r)
        if one and one["id"] not in seen:
            seen.add(one["id"])
            runs.append(one)
    runs.sort(key=lambda x: x.get("created_at") or 0)
    store["runs"] = runs[-MAX_RUNS:]
    store["version"] = max(0, _int(raw.get("version"), 0))
    store["updated_at"] = _ts(raw.get("updated_at"))
    return store


def store_changed(a: dict, b: dict) -> bool:
    """比较运行库是否有实质变化（忽略 version / updated_at）。"""
    return (a.get("runs") or []) != (b.get("runs") or [])


def get_run(store: dict, run_id: str) -> dict | None:
    for r in (store.get("runs") or []):
        if r.get("id") == run_id:
            return r
    return None


def _put_run(store: dict, run: dict) -> None:
    runs = [dict(r) for r in (store.get("runs") or []) if r.get("id") != run.get("id")]
    runs.append(run)
    runs.sort(key=lambda x: x.get("created_at") or 0)
    store["runs"] = runs[-MAX_RUNS:]


def _clone(run: dict) -> dict:
    return {
        **run,
        "deferred": list(run.get("deferred") or []),
        "steps": [dict(s) for s in (run.get("steps") or [])],
    }


# ------------------------------------------------------------------ 状态机

def progress(run: dict) -> dict:
    """批次进度统计：总数、已完成/失败/取消/待执行与百分比。"""
    steps = run.get("steps") or []
    total = len(steps)
    done = sum(1 for s in steps if s.get("status") == STEP_DONE)
    failed = sum(1 for s in steps if s.get("status") == STEP_FAILED)
    cancelled = sum(1 for s in steps if s.get("status") == STEP_CANCELLED)
    running = sum(1 for s in steps if s.get("status") == STEP_RUNNING)
    pending = sum(1 for s in steps if s.get("status") == STEP_PENDING)
    settled = done + failed + cancelled
    if total and run.get("status") in RUN_FINAL:
        percent = 100
    else:
        percent = int(round(100.0 * settled / total)) if total else 0
    return {
        "total": total, "done": done, "failed": failed, "cancelled": cancelled,
        "running": running, "pending": pending, "percent": percent,
    }


def _finalize(run: dict, now: float) -> None:
    """所有步骤都结束后，依据各步结果定批次终态。"""
    p = progress(run)
    if p["pending"] or p["running"]:
        return
    if p["done"] == p["total"] and p["total"] > 0:
        run["status"] = RUN_COMPLETED
    elif p["cancelled"] and not p["failed"] and not p["done"]:
        run["status"] = RUN_CANCELLED
    elif p["failed"] and p["done"]:
        run["status"] = RUN_PARTIAL
    elif p["failed"]:
        run["status"] = RUN_FAILED
    elif p["cancelled"]:
        run["status"] = RUN_CANCELLED
    else:
        run["status"] = RUN_COMPLETED if p["total"] else RUN_FAILED
    run["current"] = ""
    run["finished_at"] = run.get("finished_at") or now
    run["updated_at"] = now


def create_run(store: dict, plan: dict, name: str = "", now: float | None = None) -> tuple[dict, dict]:
    """从预算计划创建一个待执行批次（步骤全部 pending，复制计划的预算与延后项）。"""
    now = now or time.time()
    plan = plan or {}
    steps = []
    seen = set()
    for s in (plan.get("steps") or [])[:MAX_STEPS]:
        if not isinstance(s, dict):
            continue
        nid = _clean(s.get("node_id"), 64)
        if not nid or nid in seen:
            continue
        seen.add(nid)
        steps.append({
            "node_id": nid,
            "kind": _clean(s.get("kind"), 20) or "image",
            "cost": max(0, _int(s.get("cost"), 0)),
            "status": STEP_PENDING,
            "url": "", "file": "", "duration": None, "candidates": [], "engine": "",
            "note": "", "error": "", "started_at": 0.0, "finished_at": 0.0,
        })
    run = {
        "id": new_id(),
        "plan_id": _clean(plan.get("id"), 40),
        "plan_name": _clean(plan.get("name"), 60),
        "name": _clean(name, 60) or _clean(plan.get("name"), 60) or "增量重生成批次",
        "strategy": _clean(plan.get("strategy"), 24) or "dependency_first",
        "budget": max(0, _int(plan.get("budget"), 0)),
        "total_cost": max(0, _int(plan.get("total_cost"), 0)),
        "planned_cost": max(0, _int(plan.get("planned_cost"), 0)),
        "spent": 0,
        "deferred": [_clean(x, 64) for x in (plan.get("deferred") or []) if str(x).strip()][:MAX_STEPS],
        "status": RUN_QUEUED,
        "current": "",
        "error": "",
        "steps": steps,
        "created_at": now,
        "started_at": 0.0,
        "finished_at": 0.0,
        "updated_at": now,
    }
    out = dict(store)
    out["runs"] = list(store.get("runs") or [])
    out["updated_at"] = now
    _put_run(out, run)
    return out, run


def next_pending(run: dict) -> str:
    """下一个待执行节点（按计划步骤顺序）。"""
    for s in (run.get("steps") or []):
        if s.get("status") == STEP_PENDING:
            return str(s.get("node_id") or "")
    return ""


def start_step(store: dict, run_id: str, node_id: str, now: float | None = None) -> tuple[dict, dict]:
    """把某个待执行步骤标为 running；批次进入 running。"""
    now = now or time.time()
    out = dict(store)
    out["runs"] = list(store.get("runs") or [])
    run = get_run(out, run_id)
    if not run:
        return store, {}
    run = _clone(run)
    hit = False
    for s in run["steps"]:
        if s.get("node_id") == node_id and s.get("status") == STEP_PENDING:
            s["status"] = STEP_RUNNING
            s["started_at"] = now
            s["error"] = ""
            hit = True
            break
    if not hit:
        return store, run
    run["status"] = RUN_RUNNING
    run["current"] = node_id
    run["started_at"] = run.get("started_at") or now
    run["updated_at"] = now
    _put_run(out, run)
    out["updated_at"] = now
    return out, run


def finish_step(store: dict, run_id: str, node_id: str, ok: bool, *,
                url: str = "", file: str = "", duration=None, candidates=None,
                engine: str = "", note: str = "", error: str = "",
                now: float | None = None) -> tuple[dict, dict]:
    """结束某个 running 步骤：成功记 spent 与结果字段，失败记 error；全部结束后定终态。"""
    now = now or time.time()
    out = dict(store)
    out["runs"] = list(store.get("runs") or [])
    run = get_run(out, run_id)
    if not run:
        return store, {}
    run = _clone(run)
    hit = False
    for s in run["steps"]:
        if s.get("node_id") != node_id or s.get("status") != STEP_RUNNING:
            continue
        hit = True
        s["finished_at"] = now
        if ok:
            s["status"] = STEP_DONE
            s["url"] = _clean(url, 400)
            s["file"] = _clean(file, 200)
            s["duration"] = round(float(duration), 2) if duration is not None else None
            s["candidates"] = _clamp_candidates(candidates)
            s["engine"] = _clean(engine, 20)
            s["note"] = _clean(note, 80)
            s["error"] = ""
            run["spent"] = max(0, _int(run.get("spent"), 0)) + max(0, _int(s.get("cost"), 0))
        else:
            s["status"] = STEP_FAILED
            s["error"] = _clean(error, MAX_ERROR) or "生成失败"
        run["current"] = ""
        run["updated_at"] = now
        break
    if not hit:
        return store, run
    _finalize(run, now)
    _put_run(out, run)
    out["updated_at"] = now
    return out, run


def cancel_run(store: dict, run_id: str, now: float | None = None) -> tuple[dict, dict]:
    """取消批次：未完成的步骤（pending / running）标为 cancelled，批次终态 cancelled。"""
    now = now or time.time()
    out = dict(store)
    out["runs"] = list(store.get("runs") or [])
    run = get_run(out, run_id)
    if not run:
        return store, {}
    if run.get("status") in RUN_FINAL:
        return store, run
    run = _clone(run)
    for s in run["steps"]:
        if s.get("status") in (STEP_PENDING, STEP_RUNNING):
            s["status"] = STEP_CANCELLED
            s["finished_at"] = now
    run["status"] = RUN_CANCELLED
    run["current"] = ""
    run["finished_at"] = run.get("finished_at") or now
    run["updated_at"] = now
    _put_run(out, run)
    out["updated_at"] = now
    return out, run


def retry_run(store: dict, run_id: str, now: float | None = None) -> tuple[dict, dict]:
    """只重试失败的步骤：failed → pending，批次重新排队；已完成/已取消步骤保持不动。"""
    now = now or time.time()
    out = dict(store)
    out["runs"] = list(store.get("runs") or [])
    run = get_run(out, run_id)
    if not run:
        return store, {}
    if run.get("status") in (RUN_QUEUED, RUN_RUNNING):
        return store, run
    run = _clone(run)
    hit = False
    for s in run["steps"]:
        if s.get("status") == STEP_FAILED:
            s["status"] = STEP_PENDING
            s["error"] = ""
            s["started_at"] = 0.0
            s["finished_at"] = 0.0
            hit = True
    if not hit:
        return store, run
    run["status"] = RUN_QUEUED
    run["current"] = ""
    run["error"] = ""
    run["finished_at"] = 0.0
    run["updated_at"] = now
    _put_run(out, run)
    out["updated_at"] = now
    return out, run


def recover_stale(store: dict, active_ids: set, now: float | None = None) -> dict:
    """服务重启后复位遗留批次：queued/running 但没有活跃任务的，未完成步骤标 failed，可重试。"""
    now = now or time.time()
    active = {str(x) for x in (active_ids or set())}
    out = dict(store)
    out["runs"] = list(store.get("runs") or [])
    changed = False
    for idx, r in enumerate(out["runs"]):
        if r.get("status") not in (RUN_QUEUED, RUN_RUNNING) or r.get("id") in active:
            continue
        run = _clone(r)
        for s in run["steps"]:
            if s.get("status") in (STEP_PENDING, STEP_RUNNING):
                s["status"] = STEP_FAILED
                s["error"] = "服务重启导致批次中断，可点重试"
                s["finished_at"] = now
        run["current"] = ""
        run["error"] = "服务重启导致批次中断"
        run["updated_at"] = now
        _finalize(run, now)
        if run.get("status") in (RUN_QUEUED, RUN_RUNNING):
            run["status"] = RUN_FAILED
            run["finished_at"] = now
        out["runs"][idx] = run
        changed = True
    if changed:
        out["updated_at"] = now
        return out
    return store
