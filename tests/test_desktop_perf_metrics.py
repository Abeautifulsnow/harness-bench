"""Aggregation + the null-vs-zero contract (a skipped metric must never read as 0)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_eval.benchmark.desktop_perf import load_perf_dataset
from agent_eval.benchmark.desktop_perf.metrics import (
    MetricOutcome,
    MetricValue,
    aggregate,
    capability_gaps,
    collect,
    collect_scenario,
    missing_sources,
    percentile,
)
from agent_eval.benchmark.desktop_perf.scenario import (
    MetricAgg,
    MetricSource,
    PerfMetric,
    PerfScenario,
    PerfStep,
    PerfThreshold,
)


def _metric(metric_id: str = "m", agg: MetricAgg = MetricAgg.P50) -> PerfMetric:
    return PerfMetric(id=metric_id, source=MetricSource.WALL_CLOCK, agg=agg, unit="ms")


def test_aggregate_sum_max_min() -> None:
    values = [3.0, 1.0, 2.0]
    assert aggregate(values, MetricAgg.SUM) == 6.0
    assert aggregate(values, MetricAgg.MAX) == 3.0
    assert aggregate(values, MetricAgg.MIN) == 1.0


def test_percentile_single_value() -> None:
    assert percentile([7.5], 0.95) == 7.5


def test_percentile_interpolates() -> None:
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.50) == 2.5
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.0) == 1.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 1.0) == 4.0


def test_empty_sequence_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        percentile([], 0.5)
    with pytest.raises(ValueError):
        aggregate([], MetricAgg.SUM)


def test_missing_samples_are_skipped_not_zero() -> None:
    value = collect(_metric(), {})
    assert value.outcome is MetricOutcome.SKIPPED
    assert value.value is None


def test_empty_sample_set_is_skipped_not_zero() -> None:
    value = collect(_metric(), {"m": []})
    assert value.outcome is MetricOutcome.SKIPPED
    assert value.value is None


def test_real_zero_is_ok() -> None:
    """dropped_chars=0 是好消息，必须与「没采到」区分开。"""
    value = collect(_metric(), {"m": [0.0, 0.0]})
    assert value.outcome is MetricOutcome.OK
    assert value.value == 0.0


def test_value_and_outcome_contract_is_enforced() -> None:
    with pytest.raises(ValueError):
        MetricValue(metric_id="m", outcome=MetricOutcome.OK, value=None)
    with pytest.raises(ValueError):
        MetricValue(metric_id="m", outcome=MetricOutcome.SKIPPED, value=1.0)


def test_collect_scenario_keeps_one_entry_per_metric() -> None:
    scenario = PerfScenario(
        id="s",
        name="n",
        weight=1.0,
        steps=[PerfStep(action="launch")],
        metrics=[_metric("a"), _metric("b")],
        thresholds={"a": PerfThreshold(max_regression_percent=10)},
    )
    values = collect_scenario(scenario, {"a": [1.0]})
    assert values["a"].outcome is MetricOutcome.OK
    assert values["b"].outcome is MetricOutcome.SKIPPED


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_capability_gaps_lists_every_unobservable_scenario() -> None:
    """上游零打点时，每个场景都必须被报出来（而不是跑出一堆 skipped）。"""
    dataset = load_perf_dataset(REPO_ROOT, "chatbot-desktop")
    gaps = capability_gaps(dataset, set())
    assert set(gaps) == {scenario.id for scenario in dataset.scenarios}
    assert all(gaps.values())


def test_capability_gaps_empty_when_all_channels_present() -> None:
    dataset = load_perf_dataset(REPO_ROOT, "chatbot-desktop")
    assert capability_gaps(dataset, set(MetricSource)) == {}


def test_missing_sources_reports_unobservable_channels() -> None:
    scenario = PerfScenario(
        id="s",
        name="n",
        weight=1.0,
        steps=[PerfStep(action="launch")],
        metrics=[
            _metric("a"),
            PerfMetric(id="b", source=MetricSource.CDP_TRACING, agg=MetricAgg.SUM, unit="ms"),
        ],
        thresholds={"a": PerfThreshold(max_regression_percent=10)},
    )
    assert missing_sources(scenario, {MetricSource.WALL_CLOCK}) == ["cdp_tracing"]
    assert missing_sources(scenario, {MetricSource.WALL_CLOCK, MetricSource.CDP_TRACING}) == []
