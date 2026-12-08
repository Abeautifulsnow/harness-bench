"""judge 重放（Spec §28）。

测试重心：**缺分量/缺现场时它必须说 skipped，而不是给一个 pass 或 error**——
这类"看起来有判定"的假数据会直接被校准当正类用，比没有更坏。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from agent_eval.calibration import judge_replay
from agent_eval.calibration.judge_replay import (
    JudgeReplay,
    ReplayItem,
    ReplayStore,
    judge_specs,
    replay_run,
    summarize,
)
from agent_eval.calibration.sample import collect_replay_items
from agent_eval.cli.app import app
from agent_eval.errors import (
    EvaluationInfraError,
    InvalidCallError,
    JudgeInputUnavailableError,
)
from agent_eval.evaluators.registry import DEEPEVAL_AGENT_METRICS
from agent_eval.models.profile import MetricProfile, MetricSpec
from agent_eval.models.results import CaseRunResult, CaseStatus
from agent_eval.models.run import RunMetadata
from agent_eval.storage.run_store import RunStore

cli = CliRunner()


def _meta(
    run_id: str = "run1", dataset: str = "chatbot-core", version: str = "1.2.0"
) -> RunMetadata:
    return RunMetadata(
        run_id=run_id,
        benchmark_id="b1",
        dataset_id=dataset,
        dataset_version=version,
        dataset_hash="h1",
        profile="chatbot-judge",
    )


def _case_run(case_id: str = "c1", iteration: int = 1) -> CaseRunResult:
    return CaseRunResult(
        id=f"cr-{case_id}-{iteration}",
        run_id="run1",
        case_id=case_id,
        case_version=1,
        iteration=iteration,
        status=CaseStatus.FAIL,
        final_output="答案",
    )


class _StubAdapter:
    """只实现重放用到的三个方法；behaviour 决定怎么回话。"""

    def __init__(self, behaviour=None) -> None:
        self._behaviour = behaviour or (lambda metric, threshold: (1.0, "ok"))
        self.calls: list[tuple[str, str | None]] = []

    def probe(self) -> dict[str, bool]:
        return {metric: True for metric in DEEPEVAL_AGENT_METRICS}

    def convert(self, case, tree, **kwargs):  # noqa: ANN001, ANN003, ANN201
        return {"input": "q", "actual_output": kwargs.get("final_output")}

    async def evaluate(self, metric_id, threshold, trace, *, model=None):  # noqa: ANN001, ANN201
        self.calls.append((metric_id, model))
        outcome = self._behaviour(metric_id, threshold)
        if isinstance(outcome, BaseException):
            raise outcome
        if asyncio.iscoroutine(outcome):
            return await outcome
        return outcome


def _specs(*pairs: tuple[str, float | None]) -> list[MetricSpec]:
    return [MetricSpec(id=metric, provider="deepeval", threshold=thr) for metric, thr in pairs]


def _run_replay(  # noqa: ANN001, ANN202
    adapter,
    *,
    specs=None,
    results=None,
    cases=None,
    timeout_s=5.0,
    with_trace=True,
):
    store = RunStore(Path("/nonexistent"))  # load_events 在无 events 时返回 []
    call = lambda: asyncio.run(  # noqa: E731
        replay_run(
            store,
            _meta(),
            results if results is not None else [_case_run()],
            cases if cases is not None else {"c1": object()},
            specs if specs is not None else _specs(("agent.task_completion", 0.7)),
            judge_model="deepseek-flash",
            judge_endpoint="http://127.0.0.1:1/v1",
            adapter=adapter,
            timeout_s=timeout_s,
        )
    )
    if not with_trace:
        return call()
    with patch.object(judge_replay, "_build_trace", return_value=({"input": "q"}, None)):
        return call()


# ---------- 1. 规则 ----------


def test_judge_specs_only_takes_semantic_metrics() -> None:
    profile = MetricProfile(
        name="p",
        metrics=[
            MetricSpec(id="native.output_checks"),
            MetricSpec(id="agent.task_completion", provider="deepeval", threshold=0.7),
            MetricSpec(id="agent.tool_correctness", threshold=0.8),  # 未写 provider 但属 judge
            MetricSpec(id="harness.retry"),
        ],
    )
    assert [spec.id for spec in judge_specs(profile)] == [
        "agent.task_completion",
        "agent.tool_correctness",
    ]


# ---------- 2. 判定路径 ----------


def test_score_maps_to_pass_and_fail_by_threshold() -> None:
    replay = _run_replay(
        _StubAdapter(lambda metric, threshold: (0.9, "ok")),
        specs=_specs(("agent.task_completion", 0.7), ("agent.tool_correctness", 0.95)),
    )
    verdicts = {item.metric: item.verdict for item in replay.items}
    assert verdicts == {"agent.task_completion": "pass", "agent.tool_correctness": "fail"}


def test_missing_input_is_skipped_not_failed() -> None:
    replay = _run_replay(
        _StubAdapter(lambda metric, threshold: JudgeInputUnavailableError("no expected_output"))
    )
    (item,) = replay.items
    assert item.verdict == "skipped"
    assert item.skipped_reason == "judge_input_unavailable"
    assert replay.excluded == {"skipped": 1}


def test_infra_error_is_error_not_fail() -> None:
    replay = _run_replay(_StubAdapter(lambda metric, threshold: EvaluationInfraError("boom")))
    (item,) = replay.items
    assert item.verdict == "error"
    assert replay.excluded == {"error": 1}


def test_threshold_none_is_skipped() -> None:
    adapter = _StubAdapter()
    replay = _run_replay(adapter, specs=_specs(("agent.task_completion", None)))
    (item,) = replay.items
    assert item.skipped_reason == "no_threshold"
    assert adapter.calls == []  # 没阈值就不去调模型


def test_timeout_becomes_error() -> None:
    async def _slow(metric: str, threshold: float) -> tuple[float, str]:
        await asyncio.sleep(1.0)
        return 1.0, "late"

    replay = _run_replay(
        _StubAdapter(lambda metric, threshold: _slow(metric, threshold)), timeout_s=0.05
    )
    (item,) = replay.items
    assert item.verdict == "error"
    assert "timeout" in item.reason


def test_case_missing_from_dataset_is_skipped() -> None:
    replay = _run_replay(_StubAdapter(), cases={}, with_trace=False)
    (item,) = replay.items
    assert item.skipped_reason == "case_not_in_dataset"


def test_no_trace_is_skipped() -> None:
    """没有原始事件就没有工具序列；拿空树充数会把「观测不足」说成「工具用错了」。"""
    replay = _run_replay(_StubAdapter(), cases={"c1": object()}, with_trace=False)
    (item,) = replay.items
    assert item.skipped_reason == "no_trace"


# ---------- 3. 校准抽样 ----------


def _replay_with(items: list[ReplayItem], replay_id: str = "jreplay_1") -> JudgeReplay:
    return JudgeReplay(
        replay_id=replay_id,
        source_run_id="run1",
        dataset_id="chatbot-core",
        dataset_version="1.2.0",
        judge_model="deepseek-flash",
        items=items,
    )


def test_collect_replay_items_excludes_and_keeps_source_provenance() -> None:
    replay = _replay_with(
        [
            ReplayItem(
                case_id="c1",
                iteration=1,
                metric="agent.task_completion",
                threshold=0.7,
                score=0.1,
                verdict="fail",
            ),
            ReplayItem(
                case_id="c2",
                iteration=1,
                metric="agent.task_completion",
                threshold=0.7,
                score=None,
                verdict="skipped",
                skipped_reason="judge_input_unavailable",
            ),
            ReplayItem(
                case_id="c3",
                iteration=1,
                metric="agent.task_completion",
                threshold=0.7,
                score=None,
                verdict="error",
                reason="timeout",
            ),
        ]
    )
    items, excluded = collect_replay_items(replay)

    assert len(items) == 1
    assert excluded == {"skipped": 1, "error": 1}
    assert items[0].source == "replay"
    assert items[0].source_id == "jreplay_1"
    assert items[0].sub_id == "run1"


def test_same_run_replayed_twice_yields_distinct_item_ids() -> None:
    """同一 run 换判准重放两次，item_id 不能撞——否则两次重放会被认成同一条判定。"""
    first = collect_replay_items(
        _replay_with(
            [
                ReplayItem(
                    case_id="c1",
                    iteration=1,
                    metric="agent.task_completion",
                    threshold=0.7,
                    score=0.1,
                    verdict="fail",
                )
            ],
            replay_id="jreplay_a",
        )
    )[0][0]
    second = collect_replay_items(
        _replay_with(
            [
                ReplayItem(
                    case_id="c1",
                    iteration=1,
                    metric="agent.task_completion",
                    threshold=0.7,
                    score=0.1,
                    verdict="fail",
                )
            ],
            replay_id="jreplay_b",
        )
    )[0][0]
    assert first.item_id != second.item_id


def test_summary_separates_undetermined_outcomes() -> None:
    summary = summarize(
        _replay_with(
            [
                ReplayItem(
                    case_id="c1", iteration=1, metric="m", threshold=0.5, score=1.0, verdict="pass"
                ),
                ReplayItem(
                    case_id="c2", iteration=1, metric="m", threshold=0.5, score=0.0, verdict="fail"
                ),
                ReplayItem(
                    case_id="c3",
                    iteration=1,
                    metric="m",
                    verdict="skipped",
                    skipped_reason="no_trace",
                ),
            ]
        )
    )
    assert (summary["pass"], summary["fail"], summary["skipped"]) == (1, 1, 1)
    assert summary["skipped_reasons"] == {"no_trace": 1}
    assert summary["by_metric"] == {"m": 2}


# ---------- 4. 存储 ----------


def test_replay_store_roundtrip_and_id_whitelist(tmp_path: Path) -> None:
    store = ReplayStore(tmp_path)
    replay = _replay_with(
        [
            ReplayItem(
                case_id="c1", iteration=1, metric="m", threshold=0.5, score=1.0, verdict="pass"
            )
        ]
    )
    path = store.save(replay)

    assert path.is_file()
    assert store.load(replay.replay_id).items[0].verdict == "pass"
    assert [item.replay_id for item in store.list()] == [replay.replay_id]

    with pytest.raises(InvalidCallError):
        store.load("../evil")


# ---------- 5. CLI ----------


def _seed_run(tmp_path: Path, *, version: str = "1.2.0") -> Path:
    data = tmp_path / "data"
    store = RunStore(data / "runs")
    store.create_run(_meta(version=version))
    store.save_case_run(_case_run())
    return data


def test_cli_dry_run_needs_no_credentials(tmp_path: Path) -> None:
    data = _seed_run(tmp_path)
    result = cli.invoke(
        app,
        [
            "calibrate",
            "replay-judge",
            "--run",
            "run1",
            "--profile",
            "chatbot-judge",
            "--data-dir",
            str(data),
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.stdout
    assert "预计判定=" in result.stdout


def test_cli_refuses_when_credentials_missing(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    data = _seed_run(tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    result = cli.invoke(
        app,
        [
            "calibrate",
            "replay-judge",
            "--run",
            "run1",
            "--profile",
            "chatbot-judge",
            "--data-dir",
            str(data),
        ],
    )
    assert result.exit_code == 3
    assert "凭据" in result.stdout


def test_create_from_replay_source_binds_judge_digest(tmp_path: Path) -> None:
    data = _seed_run(tmp_path)
    replay = JudgeReplay(
        replay_id="jreplay_x",
        source_run_id="run1",
        dataset_id="chatbot-core",
        dataset_version="1.2.0",
        judge_model="deepseek-flash",
        criteria_version="2026-12",
        judge_config_digest="deadbeefcafe1234",
        items=[
            ReplayItem(
                case_id="c1",
                iteration=1,
                metric="agent.task_completion",
                threshold=0.7,
                score=0.1,
                verdict="fail",
            ),
            ReplayItem(
                case_id="c2",
                iteration=1,
                metric="agent.task_completion",
                threshold=0.7,
                score=0.95,
                verdict="pass",
            ),
        ],
    )
    ReplayStore(data / "state").save(replay)

    result = cli.invoke(
        app,
        [
            "calibrate",
            "create",
            "--source",
            "replay:jreplay_x",
            "--n",
            "5",
            "--data-dir",
            str(data),
        ],
    )
    assert result.exit_code in (0, 1), result.stdout

    path = next((data / "state" / "calibrations").glob("*.json"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["source_kind"] == "replay"
    assert payload["source_ids"] == ["jreplay_x"]
    assert payload["judge_config_digest"] == "deadbeefcafe1234"
    assert payload["criteria_version"] == "2026-12"
    assert payload["judge_model"] == "deepseek-flash"
