"""Judgement: first run is undetermined (never pass), and direction flips fps correctly."""

from __future__ import annotations

from agent_eval.benchmark.desktop_perf.metrics import MetricOutcome, MetricValue
from agent_eval.benchmark.desktop_perf.scenario import (
    MetricAgg,
    MetricDirection,
    MetricSource,
    PerfMetric,
    PerfScenario,
    PerfStep,
    PerfThreshold,
)
from agent_eval.benchmark.desktop_perf.thresholds import (
    Verdict,
    evaluate_boot,
    evaluate_scenario,
    judge_metric,
)

LOG = """\
[2026-12-23T03:35:24.967Z] boot-stage: spawn
[2026-12-23T03:35:31.000Z] boot-stage: first-input
"""


def _metric(direction: MetricDirection = MetricDirection.LOWER_IS_BETTER) -> PerfMetric:
    return PerfMetric(
        id="boot_total_ms",
        source=MetricSource.MAIN_PROCESS,
        agg=MetricAgg.P50,
        unit="ms",
        event="perf-boot:first-input",
        direction=direction,
    )


def _value(amount: float) -> MetricValue:
    return MetricValue(metric_id="boot_total_ms", outcome=MetricOutcome.OK, value=amount)


def _threshold(percent: float = 15) -> PerfThreshold:
    return PerfThreshold(max_regression_percent=percent)


def test_first_run_without_baseline_is_undetermined_not_pass() -> None:
    verdict = judge_metric(_metric(), _threshold(), _value(6000), None)
    assert verdict.verdict is Verdict.UNDETERMINED
    assert "no baseline" in verdict.reason


def test_missing_observation_is_undetermined_not_pass() -> None:
    skipped = MetricValue.skipped("boot_total_ms", "no samples")
    verdict = judge_metric(_metric(), _threshold(), skipped, 6000)
    assert verdict.verdict is Verdict.UNDETERMINED


def test_within_threshold_passes_and_over_fails() -> None:
    assert judge_metric(_metric(), _threshold(15), _value(6600), 6000).verdict is Verdict.PASS
    over = judge_metric(_metric(), _threshold(15), _value(7200), 6000)
    assert over.verdict is Verdict.FAIL
    assert over.regression_percent == 20.0


def test_zero_baseline_cannot_be_compared_as_percentage() -> None:
    verdict = judge_metric(_metric(), _threshold(), _value(10), 0.0)
    assert verdict.verdict is Verdict.UNDETERMINED


def test_higher_is_better_flips_the_sign() -> None:
    fps = _metric(MetricDirection.HIGHER_IS_BETTER)
    drop = judge_metric(fps, _threshold(15), _value(48), 60)
    assert drop.verdict is Verdict.FAIL
    assert drop.regression_percent == 20.0
    gain = judge_metric(fps, _threshold(15), _value(66), 60)
    assert gain.verdict is Verdict.PASS


def test_scenario_fails_if_any_threshold_fails() -> None:
    scenario = PerfScenario(
        id="s",
        name="n",
        weight=1.0,
        steps=[PerfStep(action="launch")],
        metrics=[_metric()],
        thresholds={"boot_total_ms": _threshold(10)},
    )
    values = {"boot_total_ms": _value(7000)}
    verdict = evaluate_scenario(scenario, values, {"boot_total_ms": 6000})
    assert verdict.verdict is Verdict.FAIL
    assert verdict.failed_metrics == ["boot_total_ms"]


def test_boot_end_to_end_from_log_text() -> None:
    scenario = PerfScenario(
        id="perf.boot.cold",
        name="n",
        weight=1.0,
        steps=[PerfStep(action="launch")],
        metrics=[_metric()],
        thresholds={"boot_total_ms": _threshold(15)},
    )
    no_baseline = evaluate_boot(scenario, LOG, {})
    assert no_baseline.verdict is Verdict.UNDETERMINED

    # 日志里 spawn→first-input = 6033ms
    # 6033ms vs 5000ms 基线 = +20.7%，超过 15% 阈值
    verdict = evaluate_boot(scenario, LOG, {"boot_total_ms": 5000.0})
    assert verdict.verdict is Verdict.FAIL
    assert round(verdict.metrics[0].value or 0.0) == 6033

    # 同一条日志、宽松基线下应通过：证明结论跟着数据走，不是恒红
    relaxed = evaluate_boot(scenario, LOG, {"boot_total_ms": 6000.0})
    assert relaxed.verdict is Verdict.PASS
