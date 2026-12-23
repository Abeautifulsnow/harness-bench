"""Perf dataset definitions: every declared threshold must be evaluable.

反向用例是重点：这三种形态（阈值指向不存在的 metric / 没有阈值 / 权重不归一）
在报告里都表现为「跑了但没结论」，比缺场景更难查。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agent_eval.benchmark.desktop_perf import load_perf_dataset
from agent_eval.errors import InvalidCallError

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASET_ID = "chatbot-desktop"


def test_dataset_loads_all_scenarios() -> None:
    dataset = load_perf_dataset(REPO_ROOT, DATASET_ID)
    assert dataset.id == "chatbot-desktop"
    assert len(dataset.scenarios) == 8
    assert len({scenario.id for scenario in dataset.scenarios}) == 8


def test_weights_sum_to_one() -> None:
    dataset = load_perf_dataset(REPO_ROOT, DATASET_ID)
    assert abs(sum(scenario.weight for scenario in dataset.scenarios) - 1.0) < 0.001


def test_every_threshold_maps_to_a_declared_metric() -> None:
    dataset = load_perf_dataset(REPO_ROOT, DATASET_ID)
    for scenario in dataset.scenarios:
        metric_ids = {metric.id for metric in scenario.metrics}
        assert scenario.thresholds, f"{scenario.id} declares no threshold"
        assert set(scenario.thresholds) <= metric_ids, scenario.id


def test_every_metric_source_is_a_known_channel() -> None:
    """新增 source 必须先有采集实现，否则就是「声明了却求不了值」。"""
    dataset = load_perf_dataset(REPO_ROOT, DATASET_ID)
    known = {"cdp_tracing", "cdp_performance", "main_process", "wall_clock"}
    for scenario in dataset.scenarios:
        for metric in scenario.metrics:
            assert metric.source in known


def _write_dataset(root: Path, scenarios: list[dict]) -> None:
    base = root / "evals" / "perf" / "mini"
    (base / "scenarios").mkdir(parents=True)
    (base / "dataset.yaml").write_text(
        yaml.safe_dump({"id": "mini", "version": "0.0.1"}), encoding="utf-8"
    )
    for index, payload in enumerate(scenarios):
        target = base / "scenarios" / f"s{index}.yaml"
        target.write_text(yaml.safe_dump(payload), encoding="utf-8")


def _scenario(**overrides: object) -> dict:
    base: dict[str, object] = {
        "id": "s",
        "name": "n",
        "weight": 1.0,
        "steps": [{"action": "launch"}],
        "metrics": [{"id": "m", "source": "wall_clock", "agg": "p50", "unit": "ms"}],
        "thresholds": {"m": {"max_regression_percent": 10}},
    }
    base.update(overrides)
    return base


def test_threshold_for_unknown_metric_is_rejected(tmp_path: Path) -> None:
    _write_dataset(
        tmp_path,
        [_scenario(thresholds={"missing": {"max_regression_percent": 10}})],
    )
    with pytest.raises(InvalidCallError, match="unknown metrics"):
        load_perf_dataset(tmp_path, "mini")


def test_scenario_without_threshold_is_rejected(tmp_path: Path) -> None:
    _write_dataset(tmp_path, [_scenario(thresholds={})])
    with pytest.raises(InvalidCallError, match="no threshold"):
        load_perf_dataset(tmp_path, "mini")


def test_weights_not_summing_to_one_is_rejected(tmp_path: Path) -> None:
    _write_dataset(
        tmp_path,
        [_scenario(id="a", weight=0.5), _scenario(id="b", weight=0.3)],
    )
    with pytest.raises(InvalidCallError, match="sum to 1.0"):
        load_perf_dataset(tmp_path, "mini")


def test_duplicate_scenario_id_is_rejected(tmp_path: Path) -> None:
    _write_dataset(
        tmp_path,
        [_scenario(id="dup", weight=0.5), _scenario(id="dup", weight=0.5)],
    )
    with pytest.raises(InvalidCallError, match="duplicate scenario id"):
        load_perf_dataset(tmp_path, "mini")
