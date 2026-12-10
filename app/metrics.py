"""节点耗时 / Token 统计 —— 每个工作流节点的耗时与用量采集.

节点定义(与前端轨迹条一一对应):
  schema_retrieval   Schema 检索
  intent_analysis    意图与口径分析
  sql_generation     SQL 生成
  safety_guard       只读安全护栏
  sandbox_execution  沙盒执行

统计量:
  节点级: 调用次数、平均耗时、最大耗时
  全局:   P50 / P95 延迟、累计 Token、请求数、拒答数、澄清数
"""
from __future__ import annotations

import statistics
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any


@dataclass
class NodeStat:
    name: str
    duration_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = {"name": self.name, "duration_ms": round(self.duration_ms, 3),
             "input_tokens": self.input_tokens, "output_tokens": self.output_tokens}
        d.update(self.extra)
        return d


class Trace:
    """一次请求的节点轨迹。"""

    def __init__(self):
        self.nodes: list[NodeStat] = []
        self._t0 = time.perf_counter()

    def record(self, name: str, duration_ms: float, input_tokens: int = 0,
               output_tokens: int = 0, **extra) -> NodeStat:
        st = NodeStat(name=name, duration_ms=duration_ms, input_tokens=input_tokens,
                      output_tokens=output_tokens, extra=extra)
        self.nodes.append(st)
        return st

    @property
    def total_duration_ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000

    @property
    def total_tokens(self) -> int:
        return sum(n.input_tokens + n.output_tokens for n in self.nodes)

    def to_dict(self) -> dict:
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "total_duration_ms": round(self.total_duration_ms, 3),
            "total_tokens": self.total_tokens,
        }


class MetricsRegistry:
    """进程级指标注册表(线程安全)。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._durations: list[float] = []
        self._nodes: dict[str, list[float]] = defaultdict(list)
        self._tokens = {"input": 0, "output": 0}
        self.counters = {
            "requests": 0, "queries_executed": 0, "queries_refused": 0,
            "clarifications": 0, "errors": 0, "guard_blocks": 0,
        }

    def observe(self, trace: Trace, status: str) -> None:
        with self._lock:
            self.counters["requests"] += 1
            if status == "answered":
                self.counters["queries_executed"] += 1
            elif status == "refused":
                self.counters["queries_refused"] += 1
            elif status == "clarify":
                self.counters["clarifications"] += 1
            elif status == "error":
                self.counters["errors"] += 1
            total = trace.total_duration_ms
            self._durations.append(total)
            for n in trace.nodes:
                self._nodes[n.name].append(n.duration_ms)
                self._tokens["input"] += n.input_tokens
                self._tokens["output"] += n.output_tokens
                if n.extra.get("blocked"):
                    self.counters["guard_blocks"] += 1

    def snapshot(self) -> dict:
        with self._lock:
            durs = sorted(self._durations)
            p50 = statistics.median(durs) if durs else 0.0
            p95 = durs[min(len(durs) - 1, int(len(durs) * 0.95))] if durs else 0.0
            nodes = {}
            for name, vals in self._nodes.items():
                nodes[name] = {
                    "count": len(vals),
                    "avg_ms": round(statistics.fmean(vals), 3) if vals else 0.0,
                    "max_ms": round(max(vals), 3) if vals else 0.0,
                }
            return {
                "requests": self.counters["requests"],
                "queries_executed": self.counters["queries_executed"],
                "queries_refused": self.counters["queries_refused"],
                "clarifications": self.counters["clarifications"],
                "errors": self.counters["errors"],
                "guard_blocks": self.counters["guard_blocks"],
                "total_duration_ms": round(sum(durs), 3),
                "p50_duration_ms": round(p50, 3),
                "p95_duration_ms": round(p95, 3),
                "nodes": nodes,
                "tokens": {
                    "input": self._tokens["input"],
                    "output": self._tokens["output"],
                    "total": self._tokens["input"] + self._tokens["output"],
                },
            }

    def reset(self) -> None:
        with self._lock:
            self._durations.clear()
            self._nodes.clear()
            self._tokens = {"input": 0, "output": 0}
            for k in self.counters:
                self.counters[k] = 0


_REGISTRY = MetricsRegistry()


def get_registry() -> MetricsRegistry:
    return _REGISTRY
