"""Boot stage timeline parsed from the desktop log.

日志行形态（ai-chatbot c0d3ef82a 起）：``[2026-12-23T03:35:24.967Z] boot-stage: spawn``。

口径（必须如实标注，否则会被当成精确值用）：
- 数值是**相对首个可见阶段的累计毫秒**，不是各阶段自身的耗时；首阶段之前的部分
  （endpoint）在日志文件就绪前上报，采不到，因此整体读数偏乐观。
- ``first-input`` 是主进程侧「真实界面 did-finish-load」，早于 React 挂载，同样偏乐观。
  要精确到「可以打字」需要渲染层上报首帧可输入——当前未实现，不在此假装有。
- 缺失的阶段不产生样本（由 metrics.collect 判 skipped），**不得补 0**。
"""

from __future__ import annotations

import re
from datetime import datetime

from agent_eval.benchmark.desktop_perf.scenario import MetricSource, PerfScenario

_STAGE_RE = re.compile(
    r"^\[(?P<ts>[^\]]+)\]\s+boot-stage:\s*(?P<stage>[A-Za-z][\w-]*)\s*$",
    re.MULTILINE,
)
_EVENT_PREFIX = "perf-boot:"


def parse_boot_stages(log_text: str) -> dict[str, datetime]:
    """stage → first occurrence. Later repeats (restart/reload) are ignored."""
    stages: dict[str, datetime] = {}
    for match in _STAGE_RE.finditer(log_text):
        stage = match.group("stage")
        if stage in stages:
            continue
        try:
            stamp = datetime.fromisoformat(match.group("ts").strip())
        except ValueError:
            # 坏行不终止解析：一行时间戳损坏不该让整次采集变成「没数据」。
            continue
        stages[stage] = stamp
    return stages


def boot_samples(scenario: PerfScenario, log_text: str) -> dict[str, list[float]]:
    """metric id → [cumulative ms]. Only main_process metrics with a perf-boot event."""
    stages = parse_boot_stages(log_text)
    if not stages:
        return {}
    origin = next(iter(stages.values()))
    by_event = {
        f"{_EVENT_PREFIX}{stage}": [(when - origin).total_seconds() * 1000.0]
        for stage, when in stages.items()
    }
    return {
        metric.id: by_event[metric.event]
        for metric in scenario.metrics
        if metric.source is MetricSource.MAIN_PROCESS and metric.event in by_event
    }
