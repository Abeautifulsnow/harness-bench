"""Metric aggregation and sample intake for perf scenarios.

三种结局必须可区分（PRD §59 的同一条纪律）：**采到了** / **没采到** / **采到 0**。
把「没采到」记成 0 会让 `max_regression_percent` 对一条不存在的指标恒判通过——
报告上它与「真的测到 0」完全同形，而后者才是好消息。

所以 ``MetricValue.value`` 为 ``None`` 当且仅当 ``outcome=skipped``，由模型校验强制。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from enum import StrEnum

from pydantic import BaseModel, model_validator

from agent_eval.benchmark.desktop_perf.scenario import (
    MetricAgg,
    MetricSource,
    PerfDataset,
    PerfMetric,
    PerfScenario,
)


class MetricOutcome(StrEnum):
    OK = "ok"
    SKIPPED = "skipped"


class MetricValue(BaseModel):
    metric_id: str
    outcome: MetricOutcome
    value: float | None = None
    reason: str = ""

    @model_validator(mode="after")
    def _value_matches_outcome(self) -> MetricValue:
        if self.outcome is MetricOutcome.OK and self.value is None:
            raise ValueError(f"{self.metric_id}: ok outcome requires a value")
        if self.outcome is MetricOutcome.SKIPPED and self.value is not None:
            raise ValueError(f"{self.metric_id}: skipped outcome must not carry a value")
        return self

    @classmethod
    def skipped(cls, metric_id: str, reason: str) -> MetricValue:
        return cls(metric_id=metric_id, outcome=MetricOutcome.SKIPPED, reason=reason)


def percentile(values: Sequence[float], p: float) -> float:
    """Linear-interpolated percentile; ``p`` in [0, 1]."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError("percentile of empty sequence")
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * p
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return float(ordered[low])
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def aggregate(values: Sequence[float], agg: MetricAgg) -> float:
    if not values:
        raise ValueError("aggregate of empty sequence")
    if agg is MetricAgg.SUM:
        return float(sum(values))
    if agg is MetricAgg.MAX:
        return float(max(values))
    if agg is MetricAgg.MIN:
        return float(min(values))
    if agg is MetricAgg.P50:
        return percentile(values, 0.50)
    return percentile(values, 0.95)


def collect(metric: PerfMetric, samples: dict[str, list[float]]) -> MetricValue:
    """``samples``: metric id → raw observations. Missing key and empty list are both skipped."""
    raw = samples.get(metric.id)
    if raw is None:
        return MetricValue.skipped(metric.id, f"no samples for {metric.id}")
    if not raw:
        return MetricValue.skipped(metric.id, f"empty sample set for {metric.id}")
    return MetricValue(
        metric_id=metric.id,
        outcome=MetricOutcome.OK,
        value=aggregate(raw, metric.agg),
    )


def missing_sources(scenario: PerfScenario, available: set[MetricSource]) -> list[str]:
    """Sources a scenario declares but the current runner cannot observe (startup fail-fast)."""
    declared = {metric.source for metric in scenario.metrics}
    return sorted(source.value for source in declared - available)


def capability_gaps(dataset: PerfDataset, available: set[MetricSource]) -> dict[str, list[str]]:
    """Per scenario, the sources it declares but nothing can observe.

    调用方必须用它做启动期拦截（exit 3）：恒 skipped 的指标会让「覆盖了 N 个指标」的 N
    虚高，而报告上与「跑得很稳」同形。
    """
    gaps: dict[str, list[str]] = {}
    for scenario in dataset.scenarios:
        missing = missing_sources(scenario, available)
        if missing:
            gaps[scenario.id] = missing
    return gaps


def collect_scenario(
    scenario: PerfScenario, samples: dict[str, list[float]]
) -> dict[str, MetricValue]:
    return {metric.id: collect(metric, samples) for metric in scenario.metrics}
