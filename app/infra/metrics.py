"""极简 Prometheus 指标：不引第三方依赖，够用即可。

为什么自己写而不是上 prometheus_client：

- 这个项目只跑单进程（内存限流、内存闸门），需要的指标就三类：计数器、
  仪表、直方图，加起来不到 150 行能表达清楚；
- 多一个依赖就多一份版本冲突与镜像体积，对当前规模不划算。

指标选择的原则是「出事时能定位」：
    aigc_http_requests_total          哪个接口在报错
    aigc_http_request_duration_seconds 慢在哪
    aigc_task_total{status}            任务成功率
    aigc_tasks_inflight                现在堆了多少活

标签基数要控制：路径必须用路由模板（`/api/v1/videos/{project_id}`），
不能用真实路径，否则每个项目 id 都会变成一条时间序列，把监控打爆。
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Iterable

# 直方图桶：覆盖「快接口」到「慢接口」的量级（秒）
_BUCKETS: tuple[float, ...] = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)

_HELP: dict[str, str] = {
    "aigc_http_requests_total": "HTTP 请求数（按方法、路由模板、状态码）",
    "aigc_http_request_duration_seconds": "HTTP 请求耗时分布",
    "aigc_task_total": "任务终态计数（按状态）",
    "aigc_tasks_inflight": "当前正在执行的任务数",
    "aigc_video_segments_used_today": "当日已预扣的视频生成段数（最贴近账单）",
    "aigc_ready": "就绪探针结果（1=可接流量，0=依赖不可用）",
    "aigc_guard_fallback_total": "护栏 Redis 不可用而降级到进程内存的次数",
}

_TYPES: dict[str, str] = {
    "aigc_http_requests_total": "counter",
    "aigc_http_request_duration_seconds": "histogram",
    "aigc_task_total": "counter",
    "aigc_tasks_inflight": "gauge",
    "aigc_video_segments_used_today": "gauge",
    "aigc_ready": "gauge",
    "aigc_guard_fallback_total": "counter",
}

LabelSet = tuple[tuple[str, str], ...]


def _key(labels: dict[str, str] | None) -> LabelSet:
    if not labels:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _format_labels(labels: LabelSet) -> str:
    if not labels:
        return ""
    body = ",".join(f'{name}="{value}"' for name, value in labels)
    return "{" + body + "}"


def _escape_help(text: str) -> str:
    """HELP 里的反斜杠与换行必须转义，否则抓取端解析失败。"""
    return text.replace("\\", r"\\").replace("\n", r"\n")


class Metrics:
    """进程内指标注册表。线程安全（worker 与 API 可能在不同线程）。"""

    def __init__(self, buckets: Iterable[float] = _BUCKETS) -> None:
        self._lock = threading.Lock()
        self._buckets: tuple[float, ...] = tuple(sorted(buckets))
        self._counters: dict[tuple[str, LabelSet], float] = defaultdict(float)
        self._gauges: dict[tuple[str, LabelSet], float] = {}
        # histogram: (name, labels) -> [各桶累计计数..., 总和, 总数]
        self._histograms: dict[tuple[str, LabelSet], list[float]] = {}

    # ---- 写入 ----

    def inc(self, name: str, labels: dict[str, str] | None = None, value: float = 1.0) -> None:
        key = (name, _key(labels))
        with self._lock:
            self._counters[key] += value

    def set(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        key = (name, _key(labels))
        with self._lock:
            self._gauges[key] = float(value)

    def observe(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        key = (name, _key(labels))
        with self._lock:
            slot = self._histograms.setdefault(key, [0.0] * (len(self._buckets) + 2))
            # Prometheus 的 bucket 是「小于等于」且累计：所有 bound >= value 的桶都要 +1。
            # 不能 break，否则得到的是非累计分布，rate() 算出来是错的。
            for index, bound in enumerate(self._buckets):
                if value <= bound:
                    slot[index] += 1
            slot[-2] += value  # sum
            slot[-1] += 1  # count

    # ---- 读取 ----

    def counter_value(self, name: str, labels: dict[str, str] | None = None) -> float:
        with self._lock:
            return self._counters.get((name, _key(labels)), 0.0)

    def gauge_value(self, name: str, labels: dict[str, str] | None = None) -> float:
        with self._lock:
            return self._gauges.get((name, _key(labels)), 0.0)

    def render(self) -> str:
        """输出 Prometheus 文本格式（version 0.0.4）。"""
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            histograms = {k: list(v) for k, v in self._histograms.items()}
            buckets = self._buckets

        lines: list[str] = []
        seen_types: set[str] = set()

        def emit_meta(name: str) -> None:
            if name in seen_types:
                return
            seen_types.add(name)
            if name in _HELP:
                lines.append(f"# HELP {name} {_escape_help(_HELP[name])}")
            lines.append(f"# TYPE {name} {_TYPES.get(name, 'gauge')}")

        for (name, labels), value in sorted(counters.items()):
            emit_meta(name)
            lines.append(f"{name}{_format_labels(labels)} {_fmt(value)}")

        for (name, labels), value in sorted(gauges.items()):
            emit_meta(name)
            lines.append(f"{name}{_format_labels(labels)} {_fmt(value)}")

        for (name, labels), slot in sorted(histograms.items()):
            emit_meta(name)
            merged = _format_labels(labels)
            for index, bound in enumerate(buckets):
                le = f'le="{_fmt(bound)}"'
                combined = "{" + le + "}" if not merged else merged[:-1] + "," + le + "}"
                lines.append(f"{name}_bucket{combined} {_fmt(slot[index])}")
            infinite = 'le="+Inf"'
            tail = "{" + infinite + "}" if not merged else merged[:-1] + "," + infinite + "}"
            lines.append(f"{name}_bucket{tail} {_fmt(slot[-1])}")
            lines.append(f"{name}_sum{merged} {_fmt(slot[len(buckets)])}")
            lines.append(f"{name}_count{merged} {_fmt(slot[-1])}")

        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._histograms.clear()


def _fmt(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


metrics = Metrics()
