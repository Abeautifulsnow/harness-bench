"""perf-memory.jsonl parsing, including the Electron Tab→renderer alias."""

from __future__ import annotations

from agent_eval.benchmark.desktop_perf.memory import memory_samples, parse_memory_series
from agent_eval.benchmark.desktop_perf.metrics import MetricAgg, MetricOutcome, collect
from agent_eval.benchmark.desktop_perf.scenario import (
    MetricSource,
    PerfMetric,
    PerfScenario,
    PerfStep,
    PerfThreshold,
)

# 每行必须是一条完整 JSON（JSONL）：折行会让 json.loads 失败，那行数据就整条丢掉。
JSONL = (
    '{"ts":"2026-12-23T03:41:50.608Z","processes":[{"type":"Browser","pid":55320,"rssMB":76}]}\n'
    '{"ts":"2026-12-23T03:42:20.616Z","processes":[{"type":"Browser","pid":55320,"rssMB":131},'
    '{"type":"GPU","pid":19888,"rssMB":129},{"type":"Utility","pid":24508,"rssMB":59},'
    '{"type":"Tab","pid":49936,"rssMB":96}]}\n'
)


def _scenario() -> PerfScenario:
    return PerfScenario(
        id="perf.memory.30min",
        name="memory",
        weight=1.0,
        steps=[PerfStep(action="loop")],
        metrics=[
            PerfMetric(
                id="renderer_rss_peak_mb",
                source=MetricSource.MAIN_PROCESS,
                agg=MetricAgg.MAX,
                unit="MB",
                event="app-metrics:renderer",
            ),
            PerfMetric(
                id="gpu_rss_peak_mb",
                source=MetricSource.MAIN_PROCESS,
                agg=MetricAgg.MAX,
                unit="MB",
                event="app-metrics:gpu",
            ),
        ],
        thresholds={"renderer_rss_peak_mb": PerfThreshold(max_regression_percent=15)},
    )


def test_tab_is_aliased_to_renderer() -> None:
    series = parse_memory_series(JSONL)
    assert series["renderer"] == [96.0]
    assert series["gpu"] == [129.0]


def test_missing_process_kind_produces_no_sample() -> None:
    scenario = _scenario()
    samples = memory_samples(scenario, JSONL)
    assert "renderer_rss_peak_mb" in samples
    # 只有 Browser/Utility 的数据时，两类指标都不得产生样本
    only_browser = '{"ts":"x","processes":[{"type":"Browser","rssMB":80}]}'
    assert memory_samples(scenario, only_browser) == {}
    value = collect(scenario.metrics[0], memory_samples(scenario, only_browser))
    assert value.outcome is MetricOutcome.SKIPPED


def test_peak_is_taken_over_the_series() -> None:
    scenario = _scenario()
    text = (
        '{"ts":"a","processes":[{"type":"Tab","rssMB":100}]}\n'
        '{"ts":"b","processes":[{"type":"Tab","rssMB":180}]}\n'
        '{"ts":"c","processes":[{"type":"Tab","rssMB":120}]}\n'
    )
    value = collect(scenario.metrics[0], memory_samples(scenario, text))
    assert value.outcome is MetricOutcome.OK
    assert value.value == 180.0


def test_malformed_lines_are_skipped() -> None:
    text = "not json\n" + JSONL
    assert parse_memory_series(text)["renderer"] == [96.0]
