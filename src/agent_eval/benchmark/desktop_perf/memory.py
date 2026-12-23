"""Memory timeline from ``perf-memory.jsonl`` (written when SIACT_PERF_SAMPLING=1).

每行：``{"ts": "ISO", "processes": [{"type": "Tab", "pid": 49936, "rssMB": 96}]}``

必须做类型别名：Electron 的 ``app.getAppMetrics()`` 把渲染进程报成 ``type="Tab"``（实测），
而场景里写的是 ``renderer``。不映射的话两类内存指标会恒判「没有这个进程」→ 恒 skipped，
报告上表现为「内存测过了、很稳」。
"""

from __future__ import annotations

import json

from agent_eval.benchmark.desktop_perf.scenario import MetricSource, PerfScenario

_TYPE_ALIASES = {
    "tab": "renderer",
    "renderer": "renderer",
    "gpu": "gpu",
}
_EVENT_PREFIX = "app-metrics:"


def parse_memory_series(text: str) -> dict[str, list[float]]:
    """process kind → rssMB samples, in file order. Malformed lines are skipped."""
    series: dict[str, list[float]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        for entry in payload.get("processes") or []:
            if not isinstance(entry, dict):
                continue
            kind = _TYPE_ALIASES.get(str(entry.get("type", "")).lower())
            rss = entry.get("rssMB")
            if kind is None or not isinstance(rss, (int, float)):
                continue
            series.setdefault(kind, []).append(float(rss))
    return series


def memory_samples(scenario: PerfScenario, text: str) -> dict[str, list[float]]:
    """metric id → rss series. Only app-metrics events from main_process metrics."""
    series = parse_memory_series(text)
    samples: dict[str, list[float]] = {}
    for metric in scenario.metrics:
        if metric.source is not MetricSource.MAIN_PROCESS or not metric.event:
            continue
        if not metric.event.startswith(_EVENT_PREFIX):
            continue
        kind = metric.event[len(_EVENT_PREFIX) :].lower()
        if kind in series:
            samples[metric.id] = series[kind]
    return samples
