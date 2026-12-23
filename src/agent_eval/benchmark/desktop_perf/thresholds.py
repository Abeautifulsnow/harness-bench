"""Threshold judgement: current vs baseline, plus the third outcome when there is no baseline.

``max_regression_percent`` 只在**有基线**时才有意义。首次跑没有基线时判 ``undetermined``，
不是 ``pass`` —— 与 gates 的 NO_BASELINE 语义一致：不知道不等于通过。

方向（``MetricDirection``）必须参与计算：帧率从 60 掉到 54 是回归，用「越大越好」的
公式会得到 -10% 然后判通过，这是方向错误的断言，比没有断言更危险。
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from agent_eval.benchmark.desktop_perf.boot import boot_samples
from agent_eval.benchmark.desktop_perf.metrics import MetricOutcome, MetricValue, collect_scenario
from agent_eval.benchmark.desktop_perf.scenario import (
    MetricDirection,
    PerfMetric,
    PerfScenario,
    PerfThreshold,
)


class Verdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNDETERMINED = "undetermined"


class MetricVerdict(BaseModel):
    metric_id: str
    verdict: Verdict
    value: float | None = None
    baseline: float | None = None
    regression_percent: float | None = None
    reason: str = ""


class ScenarioVerdict(BaseModel):
    scenario_id: str
    verdict: Verdict
    metrics: list[MetricVerdict] = Field(default_factory=list)

    @property
    def failed_metrics(self) -> list[str]:
        return [item.metric_id for item in self.metrics if item.verdict is Verdict.FAIL]


def judge_metric(
    metric: PerfMetric,
    threshold: PerfThreshold,
    value: MetricValue,
    baseline: float | None,
) -> MetricVerdict:
    if value.outcome is MetricOutcome.SKIPPED:
        return MetricVerdict(metric_id=metric.id, verdict=Verdict.UNDETERMINED, reason=value.reason)
    if baseline is None:
        return MetricVerdict(
            metric_id=metric.id,
            verdict=Verdict.UNDETERMINED,
            value=value.value,
            reason="no baseline: a relative threshold cannot judge the first run",
        )
    if baseline <= 0:
        return MetricVerdict(
            metric_id=metric.id,
            verdict=Verdict.UNDETERMINED,
            value=value.value,
            baseline=baseline,
            reason="baseline must be positive for a percentage comparison",
        )
    measured = value.value if value.value is not None else 0.0
    delta = (measured - baseline) / baseline * 100.0
    if metric.direction is MetricDirection.HIGHER_IS_BETTER:
        delta = -delta
    passed = delta <= threshold.max_regression_percent
    return MetricVerdict(
        metric_id=metric.id,
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        value=measured,
        baseline=baseline,
        regression_percent=round(delta, 2),
    )


def evaluate_scenario(
    scenario: PerfScenario,
    values: dict[str, MetricValue],
    baselines: dict[str, float],
) -> ScenarioVerdict:
    """Only threshold-constrained metrics are judged; the rest are observations."""
    verdicts = [
        judge_metric(
            metric,
            scenario.thresholds[metric.id],
            values[metric.id],
            baselines.get(metric.id),
        )
        for metric in scenario.metrics
        if metric.id in scenario.thresholds
    ]
    if any(item.verdict is Verdict.FAIL for item in verdicts):
        overall = Verdict.FAIL
    elif verdicts and all(item.verdict is Verdict.PASS for item in verdicts):
        overall = Verdict.PASS
    else:
        overall = Verdict.UNDETERMINED
    return ScenarioVerdict(scenario_id=scenario.id, verdict=overall, metrics=verdicts)


def evaluate_boot(
    scenario: PerfScenario, log_text: str, baselines: dict[str, float]
) -> ScenarioVerdict:
    """End-to-end for boot-style scenarios: log text in, verdict out (no IO)."""
    samples = boot_samples(scenario, log_text)
    return evaluate_scenario(scenario, collect_scenario(scenario, samples), baselines)
