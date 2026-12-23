"""Boot timeline: cumulative ms per stage, missing stages stay missing (never 0)."""

from __future__ import annotations

from agent_eval.benchmark.desktop_perf.boot import boot_samples, parse_boot_stages
from agent_eval.benchmark.desktop_perf.metrics import MetricOutcome, collect
from agent_eval.benchmark.desktop_perf.scenario import (
    MetricAgg,
    MetricSource,
    PerfMetric,
    PerfScenario,
    PerfStep,
    PerfThreshold,
)

LOG = """\
[2026-12-23T03:35:24.967Z] boot-stage: spawn
[2026-12-23T03:35:26.639Z] boot-stage: waiting
[2026-12-23T03:35:31.000Z] boot-stage: first-input
"""


def _scenario() -> PerfScenario:
    return PerfScenario(
        id="perf.boot.cold",
        name="boot",
        weight=1.0,
        steps=[PerfStep(action="launch")],
        metrics=[
            PerfMetric(
                id="boot_total_ms",
                source=MetricSource.MAIN_PROCESS,
                agg=MetricAgg.P50,
                unit="ms",
                event="perf-boot:first-input",
            ),
            PerfMetric(
                id="boot_spawn_ms",
                source=MetricSource.MAIN_PROCESS,
                agg=MetricAgg.P50,
                unit="ms",
                event="perf-boot:spawn",
            ),
            PerfMetric(
                id="boot_missing_ms",
                source=MetricSource.MAIN_PROCESS,
                agg=MetricAgg.P50,
                unit="ms",
                event="perf-boot:no-such-stage",
            ),
        ],
        thresholds={"boot_total_ms": PerfThreshold(max_regression_percent=10)},
    )


def test_parse_stages_keeps_first_occurrence() -> None:
    text = LOG + "[2026-12-23T03:40:00.000Z] boot-stage: spawn\n"
    stages = parse_boot_stages(text)
    assert list(stages) == ["spawn", "waiting", "first-input"]
    assert stages["spawn"].second == 24


def test_cumulative_milliseconds_relative_to_first_stage() -> None:
    samples = boot_samples(_scenario(), LOG)
    assert samples["boot_spawn_ms"] == [0.0]
    assert round(samples["boot_total_ms"][0]) == 6033  # 03:35:24.967 → 03:35:31.000


def test_missing_stage_produces_no_sample_and_reads_as_skipped() -> None:
    scenario = _scenario()
    samples = boot_samples(scenario, LOG)
    assert "boot_missing_ms" not in samples
    value = collect(scenario.metrics[2], samples)
    assert value.outcome is MetricOutcome.SKIPPED
    assert value.value is None


def test_broken_timestamp_does_not_kill_the_parse() -> None:
    text = "[not-a-date] boot-stage: spawn\n" + LOG
    stages = parse_boot_stages(text)
    assert "spawn" in stages


def test_no_boot_lines_yields_no_samples() -> None:
    assert boot_samples(_scenario(), "[2026-12-23T03:00:00.000Z] appDataDir=C:/tmp\n") == {}
