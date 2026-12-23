"""Desktop perf scenario definitions (data, not code).

与 ``evals/datasets/`` 的 Case 是两类东西：Case 断言「答得对不对」，性能场景记录
「用起来卡不卡」。**不共用 Case 模型** —— Case 对未知字段默认忽略，把 steps/metrics
写进去会被静默丢弃（该仓最忌的「声明了却静默失效」）。

首版阈值只支持**相对基线**（``max_regression_percent``）：绝对分数线要 3~5 个版本的
基线才有意义，现在拍一个「及格分」只会误导。新增阈值类型时同批补求值点。
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator

from agent_eval.errors import InvalidCallError


class MetricSource(StrEnum):
    """观测通道。新增成员时必须同时给出采集实现，否则就是「声明了却求不了值」。"""

    CDP_TRACING = "cdp_tracing"
    CDP_PERFORMANCE = "cdp_performance"
    MAIN_PROCESS = "main_process"
    WALL_CLOCK = "wall_clock"


class MetricAgg(StrEnum):
    SUM = "sum"
    MAX = "max"
    MIN = "min"
    P50 = "p50"
    P95 = "p95"


class MetricDirection(StrEnum):
    """回归的方向。缺省「越小越好」：耗时、内存、阻塞都属这类。

    帧率相反：从 60 掉到 54 是回归，不是改善。没有这个字段就用同一个公式算百分比，
    会让 fps 的回归被记成「-10%」然后判通过——方向上错的断言比没有断言更危险。
    """

    LOWER_IS_BETTER = "lower_is_better"
    HIGHER_IS_BETTER = "higher_is_better"


class PerfMetric(BaseModel):
    model_config = {"extra": "forbid"}

    id: str
    source: MetricSource
    agg: MetricAgg
    unit: str
    event: str | None = None
    direction: MetricDirection = MetricDirection.LOWER_IS_BETTER


class PerfThreshold(BaseModel):
    model_config = {"extra": "forbid"}

    max_regression_percent: float = Field(gt=0)


class PerfStep(BaseModel):
    model_config = {"extra": "forbid"}

    action: str
    params: dict[str, Any] = Field(default_factory=dict)


class PerfScenario(BaseModel):
    model_config = {"extra": "forbid"}

    id: str
    name: str
    weight: float = Field(gt=0, le=1)
    tags: list[str] = Field(default_factory=list)
    fixture: dict[str, Any] = Field(default_factory=dict)
    steps: list[PerfStep]
    metrics: list[PerfMetric]
    thresholds: dict[str, PerfThreshold] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _thresholds_reference_real_metrics(self) -> PerfScenario:
        ids = [metric.id for metric in self.metrics]
        if len(ids) != len(set(ids)):
            raise ValueError(f"duplicate metric id in scenario {self.id}")
        unknown = sorted(set(self.thresholds) - set(ids))
        if unknown:
            # 阈值指向不存在的 metric = 永不求值的声明，最严重的一类缺陷。
            raise ValueError(f"thresholds reference unknown metrics: {unknown}")
        if not self.thresholds:
            raise ValueError(f"scenario {self.id} declares no threshold — nothing can fail")
        return self


class PerfDataset(BaseModel):
    model_config = {"extra": "forbid"}

    id: str
    version: str
    scenarios: list[PerfScenario]

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> PerfDataset:
        ids = [scenario.id for scenario in self.scenarios]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate scenario id")
        total = sum(scenario.weight for scenario in self.scenarios)
        if abs(total - 1.0) > 0.001:
            # 综合分是加权和：权重不等于 1 时「80 分」没有确定含义。
            raise ValueError(f"scenario weights must sum to 1.0, got {total:.4f}")
        return self


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise InvalidCallError(f"definition file not found: {path}")
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise InvalidCallError(f"invalid yaml {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise InvalidCallError(f"definition file must contain a mapping: {path}")
    return payload


def load_perf_dataset(repo_root: str | Path, dataset_id: str) -> PerfDataset:
    """Load ``evals/perf/<dataset_id>/dataset.yaml`` plus its scenario files."""
    base = Path(repo_root) / "evals" / "perf" / dataset_id
    meta = _read_yaml(base / "dataset.yaml")
    scenarios_dir = base / str(meta.get("scenarios_dir", "scenarios"))
    files = sorted(scenarios_dir.glob("*.yaml"))
    if not files:
        raise InvalidCallError(f"perf dataset {dataset_id} has no scenarios under {scenarios_dir}")
    scenarios: list[PerfScenario] = []
    for path in files:
        try:
            scenarios.append(PerfScenario(**_read_yaml(path)))
        except ValueError as exc:
            raise InvalidCallError(f"invalid perf scenario {path.name}: {exc}") from exc
    try:
        return PerfDataset(
            id=str(meta.get("id", dataset_id)),
            version=str(meta.get("version", "")),
            scenarios=scenarios,
        )
    except ValueError as exc:
        raise InvalidCallError(f"invalid perf dataset {dataset_id}: {exc}") from exc
