"""进程内指标收集 + Prometheus 文本渲染。

只做计数器与直方图的极简实现——平台的观测重点是「事件吞吐 / 拒绝 / 结算」，
不需要引入完整 SDK。真正的短板指标（CPU、GC）交给运行时层。
"""

from __future__ import annotations

import threading
from collections import defaultdict

_LOCK = threading.Lock()
_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_HIST: dict[tuple[str, tuple[tuple[str, str], ...]], list[float]] = defaultdict(list)
_MAX_SAMPLES = 4096


def inc(name: str, value: float = 1.0, **labels) -> None:
    key = (name, tuple(sorted(labels.items())))
    with _LOCK:
        _COUNTERS[key] += value


def observe(name: str, value: float, **labels) -> None:
    key = (name, tuple(sorted(labels.items())))
    with _LOCK:
        bucket = _HIST[key]
        bucket.append(value)
        if len(bucket) > _MAX_SAMPLES:
            del bucket[: len(bucket) - _MAX_SAMPLES]


def snapshot() -> dict[str, float]:
    with _LOCK:
        return {" ".join([name, _fmt(labels)]): value for (name, labels), value in _COUNTERS.items()}


def reset() -> None:
    """测试用：清空进程内计数。"""
    with _LOCK:
        _COUNTERS.clear()
        _HIST.clear()


def _fmt(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{v}"' for k, v in labels)
    return "{" + inner + "}"


def _quantile(samples: list[float], q: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[idx]


def render(gauges: dict[str, float] | None = None) -> str:
    """输出 Prometheus exposition 文本（无第三方依赖）。"""
    lines: list[str] = []
    with _LOCK:
        counters = dict(_COUNTERS)
        hists = {k: list(v) for k, v in _HIST.items()}
    for (name, labels), value in sorted(counters.items()):
        lines.append(f"# TYPE {name} counter")
        lines.append(f"{name}{_fmt(labels)} {value:.0f}")
    for (name, labels), samples in sorted(hists.items()):
        lines.append(f"# TYPE {name} summary")
        lines.append(f"{name}_count{_fmt(labels)} {len(samples)}")
        total = sum(samples)
        lines.append(f"{name}_sum{_fmt(labels)} {total:.6f}")
        for q in (0.5, 0.95, 0.99):
            tag = dict(labels)
            tag["quantile"] = str(q)
            lines.append(f"{name}{_fmt(tuple(sorted(tag.items())))} {_quantile(samples, q):.6f}")
    for name, value in sorted((gauges or {}).items()):
        lines.append(f"# TYPE {name} gauge")
        lines.append(f"{name} {value}")
    return "\n".join(lines) + "\n"
