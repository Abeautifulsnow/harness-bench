"""诊断结论的落盘、投影与"不改判定"（Spec §27.5 / §27.1 边界 2）。

`test_diagnosis.py` 管规则与契约，这里管**它对外部世界做了什么**：
只写自己的文件、派生表读文件不重算、有无诊断都不影响其他产物。
"""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from agent_eval.cli.app import app
from agent_eval.models.results import (
    CaseRunResult,
    CaseStatus,
    MetricResultModel,
    ToolCallRecord,
)
from agent_eval.models.run import RunMetadata
from agent_eval.storage.analytics import Analytics
from agent_eval.storage.run_store import RunStore

cli = CliRunner()


def _meta(run_id: str = "run1") -> RunMetadata:
    return RunMetadata(
        run_id=run_id,
        benchmark_id="b1",
        dataset_id="d1",
        dataset_version="v1",
        dataset_hash="h1",
        profile="smoke",
    )


def _failed_case() -> CaseRunResult:
    reason = "tool 'bash' argument cmd (call #1): path 'cmd' missing"
    return CaseRunResult(
        id="cr1",
        run_id="run1",
        case_id="c1",
        case_version=1,
        iteration=1,
        status=CaseStatus.FAIL,
        trace_path="run1/traces/c1.iter1.events.jsonl",
        tool_calls=[ToolCallRecord(name="bash", arguments={})],
        metric_results=[
            MetricResultModel(
                id="mr1",
                case_run_id="cr1",
                metric="native.argument_checks",
                evaluator="native",
                score=0.0,
                threshold=1.0,
                verdict="fail",
                blocking=True,
                reason=reason,
            )
        ],
    )


def _seed(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    store = RunStore(data / "runs")
    store.create_run(_meta())
    store.save_case_run(_failed_case())
    return data


def test_cli_diagnose_writes_diagnoses_json(tmp_path: Path) -> None:
    data = _seed(tmp_path)

    result = cli.invoke(app, ["failures", "diagnose", "run1", "--data-dir", str(data)])

    assert result.exit_code == 0, result.stdout
    path = data / "runs" / "run1" / "diagnoses.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    (item,) = payload["diagnoses"]
    assert item["status"] == "concluded"
    assert item["category"] == "tool.argument"
    assert item["evidence_refs"]


def test_cli_diagnose_touches_no_other_file(tmp_path: Path) -> None:
    """边界 2 的直接证据：诊断不改任何判定产物。"""
    data = _seed(tmp_path)
    run_dir = data / "runs" / "run1"
    before = {
        p.relative_to(run_dir).as_posix(): p.read_bytes() for p in run_dir.rglob("*") if p.is_file()
    }

    cli.invoke(app, ["failures", "diagnose", "run1", "--data-dir", str(data)])

    after = {
        p.relative_to(run_dir).as_posix(): p.read_bytes() for p in run_dir.rglob("*") if p.is_file()
    }
    assert set(after) - set(before) == {"diagnoses.json", "diagnoses.md"}
    assert all(after[name] == before[name] for name in before)


def test_markdown_separates_concluded_from_undetermined(tmp_path: Path) -> None:
    data = _seed(tmp_path)
    judge = CaseRunResult(
        id="cr2",
        run_id="run1",
        case_id="c2",
        case_version=1,
        iteration=1,
        status=CaseStatus.FAIL,
        metric_results=[
            MetricResultModel(
                id="mr2",
                case_run_id="cr2",
                metric="agent.task_completion",
                evaluator="deepeval",
                score=0.2,
                verdict="fail",
                blocking=True,
                reason="答案未使用工具返回的能耗数据",
            )
        ],
    )
    case_file = data / "runs" / "run1" / "case_runs" / "c2.iter1.json"
    case_file.write_text(json.dumps(judge.model_dump(mode="json"), ensure_ascii=False), "utf-8")

    cli.invoke(app, ["failures", "diagnose", "run1", "--data-dir", str(data)])

    text = (data / "runs" / "run1" / "diagnoses.md").read_text(encoding="utf-8")
    assert "## 结论" in text
    assert "## 未定" in text
    assert "judge_uncalibrated" in text
    # 未定不得携带根因：judge 的 reason 不能以“结论”形式出现在人读版
    assert "答案未使用工具返回的能耗数据" not in text


def test_cli_diagnose_is_byte_idempotent(tmp_path: Path) -> None:
    data = _seed(tmp_path)
    path = data / "runs" / "run1" / "diagnoses.json"

    cli.invoke(app, ["failures", "diagnose", "run1", "--data-dir", str(data)])
    first = path.read_bytes()
    cli.invoke(app, ["failures", "diagnose", "run1", "--data-dir", str(data)])

    assert path.read_bytes() == first


def test_analytics_projects_diagnoses_from_file(tmp_path: Path) -> None:
    data = _seed(tmp_path)
    cli.invoke(app, ["failures", "diagnose", "run1", "--data-dir", str(data)])

    with Analytics(tmp_path / "a.duckdb") as analytics:
        counts = analytics.rebuild(data / "runs")

    assert counts["failure_diagnoses"] == 1


def test_rebuild_never_invents_diagnoses(tmp_path: Path) -> None:
    """没落盘就没有结论：rebuild 不重算（重算 = 第二个事实源，Spec §27.5）。"""
    data = _seed(tmp_path)

    with Analytics(tmp_path / "b.duckdb") as analytics:
        counts = analytics.rebuild(data / "runs")

    assert counts["failure_diagnoses"] == 0


def test_load_diagnoses_distinguishes_never_generated_from_empty(tmp_path: Path) -> None:
    data = _seed(tmp_path)
    store = RunStore(data / "runs")

    assert store.load_diagnoses("run1") is None

    store.save_diagnoses("run1", [])
    assert store.load_diagnoses("run1") == []
