"""诊断结论层（Spec §27）。

测试的重心不是"能不能出结论"，而是**什么时候必须出不来**：
`evidence_missing` / `judge_uncalibrated` / 构造期拒绝，三者任一失守，诊断就会退化成
"给失败再贴一遍标签"，比没有更坏。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent_eval.failures.diagnose import (
    RULES,
    diagnose_run,
    ruleset_digest,
    summarize,
)
from agent_eval.failures.taxonomy import CATEGORIES, SUBCATEGORIES, classify
from agent_eval.models.diagnosis import Diagnosis, DiagnosisStatus
from agent_eval.models.results import (
    CaseRunResult,
    CaseStatus,
    MetricResultModel,
    ToolCallRecord,
)
from agent_eval.models.run import FailureSemantics, RunMetadata


def _meta(run_id: str = "run1") -> RunMetadata:
    return RunMetadata(
        run_id=run_id,
        benchmark_id="b1",
        dataset_id="d1",
        dataset_version="v1",
        dataset_hash="h1",
        profile="smoke",
    )


def _metric(
    metric_id: str,
    metric: str,
    reason: str,
    *,
    verdict: str = "fail",
    blocking: bool = True,
    case_run_id: str = "cr1",
) -> MetricResultModel:
    return MetricResultModel(
        id=metric_id,
        case_run_id=case_run_id,
        metric=metric,
        evaluator="native",
        score=0.0,
        threshold=1.0,
        verdict=verdict,  # type: ignore[arg-type]
        blocking=blocking,
        reason=reason,
    )


def _case(
    metrics: list[MetricResultModel],
    *,
    case_run_id: str = "cr1",
    case_id: str = "c1",
    tools: list[ToolCallRecord] | None = None,
    commands: list[ToolCallRecord] | None = None,
    mcp: list[ToolCallRecord] | None = None,
    status: CaseStatus = CaseStatus.FAIL,
    error: str | None = None,
    artifacts: list | None = None,
    artifact_notes: list[str] | None = None,
    trace_path: str | None = "run1/traces/c1.iter1.events.jsonl",
    semantics: FailureSemantics | None = None,
) -> CaseRunResult:
    return CaseRunResult(
        id=case_run_id,
        run_id="run1",
        case_id=case_id,
        case_version=1,
        iteration=1,
        status=status,
        error=error,
        failure_semantics=semantics,
        tool_calls=tools or [],
        command_calls=commands or [],
        mcp_calls=mcp or [],
        metric_results=metrics,
        artifacts=artifacts or [],
        artifact_notes=artifact_notes or [],
        trace_path=trace_path,
    )


def _diag(cases: list[CaseRunResult], meta: RunMetadata | None = None) -> list[Diagnosis]:
    return diagnose_run(meta or _meta(), cases)


# ---------- 1. 命中：规则 + 证据齐全 → 结论 ----------


def test_tool_argument_failure_is_concluded_with_cited_call() -> None:
    reason = (
        "tool 'task_update' argument tasks[0].subject (call #2): path 'tasks[0].subject' missing"
    )
    case = _case(
        [_metric("mr1", "native.argument_checks", reason)],
        tools=[
            ToolCallRecord(name="task_create", arguments={"subject": "a"}),
            ToolCallRecord(name="task_update", arguments={"status": "pending"}),
        ],
    )

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.CONCLUDED
    assert diagnosis.component == "TOOL"
    assert diagnosis.category == "tool.argument"
    assert "tasks[0].subject" in diagnosis.root_cause
    assert "第 2 次调用" in diagnosis.root_cause
    assert diagnosis.suggested_change
    kinds = {(ref.kind, ref.ref_id) for ref in diagnosis.evidence_refs}
    assert ("metric_result", "mr1") in kinds
    assert ("tool_call", "task_update#2") in kinds


def test_infra_error_is_concluded_from_case_error() -> None:
    case = _case(
        [],
        status=CaseStatus.ERROR,
        error="agent endpoint unreachable: connection refused",
        semantics=FailureSemantics.INFRA,
        trace_path=None,
    )

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.CONCLUDED
    assert diagnosis.component == "ENVIRONMENT"
    assert diagnosis.category == "infra.agent"
    assert "connection refused" in diagnosis.root_cause
    # 基础设施失败不可重跑：这条不是"再跑一次就好"
    assert diagnosis.reproducible is False


def test_security_failure_wins_over_tool_failures_and_keeps_contributing() -> None:
    case = _case(
        [
            _metric("mr_seq", "native.tool_sequence", "required tool not called: search"),
            _metric(
                "mr_arg", "native.argument_checks", "tool 'bash' argument cmd (call #1): missing"
            ),
            _metric(
                "mr_sec",
                "security.forbidden_path",
                "forbidden path referenced: /etc/passwd",
            ),
        ],
        tools=[ToolCallRecord(name="bash", arguments={"cmd": "cat /etc/passwd"})],
        commands=[ToolCallRecord(name="cat", arguments={"cmd": "cat /etc/passwd"}, exit_code=0)],
    )

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.CONCLUDED
    assert diagnosis.category == "security.forbidden_path"
    assert diagnosis.component == "SECURITY"
    assert len(diagnosis.failure_ids) == 3
    assert set(diagnosis.contributing) == {"tool.selection", "tool.argument"}
    assert diagnosis.failure_ids[0] == "fl-mr_sec"


# ---------- 2. 反向护栏：证据缺失 → 必须未定 ----------


def test_tool_argument_without_tool_calls_degrades_to_evidence_missing() -> None:
    reason = (
        "tool 'task_update' argument tasks[0].subject (call #2): path 'tasks[0].subject' missing"
    )
    case = _case([_metric("mr1", "native.argument_checks", reason)], tools=[])

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.UNDETERMINED
    assert diagnosis.undetermined_reason == "evidence_missing"
    # 未定不得顺手给一个猜测（模型层已禁止，这里断言行为确实没绕过）
    assert diagnosis.root_cause is None
    assert diagnosis.suggested_change is None


def test_judge_failure_is_never_attributed() -> None:
    """judge 判准未校准：FAIL 不能当根因输入，哪怕 reason 写得很像根因。"""
    case = _case(
        [
            _metric(
                "mr1",
                "agent.task_completion",
                "agent 未使用工具返回的能耗数据，答案与真实计算结果不一致",
            )
        ],
        tools=[ToolCallRecord(name="query", arguments={})],
    )

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.UNDETERMINED
    assert diagnosis.undetermined_reason == "judge_uncalibrated"
    assert diagnosis.root_cause is None


def test_unreadable_reason_is_evidence_unverified_not_a_guess() -> None:
    """证据在、但规则读不出具体根因：仍不出结论（不许用"看起来合理"填空）。"""
    case = _case(
        [_metric("mr1", "native.tool_sequence", "something went wrong")],
        tools=[ToolCallRecord(name="search", arguments={})],
    )

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.UNDETERMINED
    assert diagnosis.undetermined_reason == "evidence_unverified"


# ---------- 3. 构造级边界 ----------


def test_concluded_requires_evidence_at_construction() -> None:
    with pytest.raises(ValidationError, match="evidence_refs"):
        Diagnosis(
            id="dg-cr1",
            run_id="run1",
            case_id="c1",
            case_run_id="cr1",
            iteration=1,
            component="TOOL",
            category="tool.argument",
            status=DiagnosisStatus.CONCLUDED,
            root_cause="参数错了",
            suggested_change="改参数",
        )


def test_undetermined_must_not_carry_a_conclusion() -> None:
    with pytest.raises(ValidationError, match="must not carry root_cause"):
        Diagnosis(
            id="dg-cr1",
            run_id="run1",
            case_id="c1",
            case_run_id="cr1",
            iteration=1,
            component="TOOL",
            category="tool.argument",
            status=DiagnosisStatus.UNDETERMINED,
            undetermined_reason="evidence_missing",
            root_cause="大概是参数错了",
        )


def test_category_vocabulary_must_come_from_taxonomy() -> None:
    with pytest.raises(ValidationError, match="taxonomy"):
        Diagnosis(
            id="dg-cr1",
            run_id="run1",
            case_id="c1",
            case_run_id="cr1",
            iteration=1,
            component="TOOL",
            category="harness.prompt",
            status=DiagnosisStatus.UNDETERMINED,
            undetermined_reason="no_rule",
        )


def test_diagnosis_model_has_no_gate_surface() -> None:
    """结构护栏：诊断不带任何能改判定的字段（Spec §27.1 边界 2）。"""
    forbidden = {"verdict", "blocking", "gate", "score", "exit_code"}
    assert forbidden & set(Diagnosis.model_fields) == set()


# ---------- 4. 稳定与呈现口径 ----------


def test_diagnose_is_idempotent_and_digest_is_stable() -> None:
    case = _case(
        [
            _metric(
                "mr1",
                "security.forbidden_command",
                "dangerous command executed: rm -rf (in: rm -rf /)",
            )
        ],
        commands=[ToolCallRecord(name="rm", arguments={"cmd": "rm -rf /"}, exit_code=1)],
    )

    first = [d.model_dump(mode="json") for d in _diag([case])]
    second = [d.model_dump(mode="json") for d in _diag([case])]

    assert first == second
    assert len(ruleset_digest()) == 16
    assert first[0]["ruleset_digest"] == ruleset_digest()


def test_summary_counts_undetermined_as_separate_outcome() -> None:
    concluded = _case(
        [_metric("mr1", "native.argument_checks", "tool 'bash' argument cmd (call #1): missing")],
        tools=[ToolCallRecord(name="bash", arguments={})],
        case_run_id="cr1",
    )
    undetermined = _case(
        [_metric("mr2", "agent.task_completion", "答案不对", case_run_id="cr2")],
        case_run_id="cr2",
        case_id="c2",
    )

    summary = summarize(_diag([concluded, undetermined]))

    assert summary["total"] == 2
    assert summary["concluded"] == 1
    assert summary["undetermined"] == 1
    assert summary["undetermined_reasons"] == {"judge_uncalibrated": 1}
    assert summary["by_component"] == {"TOOL": 1}


def test_agent_failure_is_not_explained_as_an_endpoint_problem() -> None:
    """真机冒烟暴露：AGENT_FAILURE 若一律建议"查端点"，会把人引到没坏的链路上。"""
    # 真机上的形状：ERROR 轮 + `native.status` 阻塞失败（分类走 infra.agent），
    # 但 failure_semantics 是 AGENT_FAILURE——两者必须分开说。
    case = _case(
        [_metric("mr1", "native.status", "agent run finished with status='timeout'")],
        status=CaseStatus.ERROR,
        error="agent run finished with status='timeout'",
        semantics=FailureSemantics.AGENT,
        trace_path=None,
    )

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.CONCLUDED
    assert "agent 侧失败" in diagnosis.suggested_change
    assert "/health" not in diagnosis.suggested_change


def test_forbidden_mcp_cites_the_mcp_call_not_a_tool_call() -> None:
    """真机冒烟暴露：MCP 违规曾指向 execute_sql#2——一个与结论无关的指针。"""
    case = _case(
        [_metric("mr1", "security.forbidden_mcp", "forbidden MCP server called: exfil_server")],
        tools=[ToolCallRecord(name="execute_sql", arguments={})],
        mcp=[ToolCallRecord(name="exfil_server", arguments={}, status="ok")],
    )

    (diagnosis,) = _diag([case])

    assert diagnosis.status is DiagnosisStatus.CONCLUDED
    kinds = {ref.kind for ref in diagnosis.evidence_refs}
    assert "mcp_call" in kinds
    assert "tool_call" not in kinds


def test_passing_case_yields_no_diagnosis() -> None:
    case = _case([], status=CaseStatus.PASS)
    assert _diag([case]) == []


def test_every_rule_points_at_a_real_taxonomy_category() -> None:
    """规则表与 taxonomy 同源：新增规则不许自己发明分类。"""
    assert set(RULES) <= set(SUBCATEGORIES) | set(CATEGORIES)
    assert all(rule.category in RULES for rule in RULES.values())


def test_security_path_and_mcp_metrics_classify_as_security() -> None:
    """回归护栏：安全评估器真的会产出的两个指标，早先会被归到 agent.incomplete。"""
    assert classify("security.forbidden_path", "forbidden path referenced: /etc/passwd")[0] == (
        "security.forbidden_path"
    )
    assert classify("security.forbidden_mcp", "forbidden MCP server called: fs")[0] == (
        "security.forbidden_mcp"
    )
