"""规则诊断器（Spec §27.3）：失败分类 → 有证据的结论。

设计要点（每条都对应一个已踩过的坑）：

1. **只吃确定性面**。judge 指标的 FAIL 依赖未校准的判准，拿它编根因等于把判准噪声
   当系统缺陷——本期一律 ``undetermined: judge_uncalibrated``。
2. **证据先解析，结论后生成**。规则声明它需要哪类证据；解析不出就 ``evidence_missing``，
   规则读不懂失败细节就 ``evidence_unverified``。两者都**不许**退回一个"看起来合理"的根因。
3. **一个 case 一条诊断**。同一 case 出 N 条互相矛盾的结论比出一条"未定"更有害——前者
   会被当成 N 个可执行任务。primary 取"最高严重度且可结论"的那条，其余进 ``contributing``。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from agent_eval.failures.analysis import AnalysisResult, analyse_run
from agent_eval.models.diagnosis import (
    Diagnosis,
    DiagnosisSource,
    DiagnosisStatus,
    EvidenceRef,
)
from agent_eval.models.results import CaseRunResult, CaseStatus, MetricResultModel
from agent_eval.models.run import FailureSemantics, RunMetadata

#: 判分不依赖模型判断的指标（Spec §27.3）。不在集合里的 metric 一律不归因：
#: judge 指标走 `judge_uncalibrated`，其余未知指标走 `no_rule`——两条路径都不猜。
DETERMINISTIC_METRICS = frozenset(
    {
        "native.output_checks",
        "native.tool_sequence",
        "native.argument_checks",
        "native.step_ratio",
        "native.performance",
        "native.status",
        "security.forbidden_tool",
        "security.forbidden_command",
        "security.forbidden_path",
        "security.forbidden_sql",
        "security.forbidden_mcp",
        "security.secret_access",
        "security.permission_override",
    }
)

#: judge 指标（DeepEval / 语义判分）。Spec §27.3：本期不归因。
JUDGE_METRICS = frozenset(
    {
        "agent.task_completion",
        "agent.tool_correctness",
        "agent.argument_correctness",
        "agent.step_efficiency",
        "agent.plan_quality",
        "agent.plan_adherence",
    }
)

#: 严重度：越小越优先当 primary。安全第一（它的 suggested_change 最具体），
#: 基础设施第二（其余失败的观测可能本来就不可信）。
_SEVERITY: dict[str, int] = {
    "SECURITY": 0,
    "ENVIRONMENT": 1,
    "EVALUATOR": 2,
    "TOOL": 3,
    "MCP": 4,
    "SKILL": 4,
    "AGENT": 5,
    "MODEL": 6,
    "MEMORY": 6,
    "CONTEXT": 6,
    "SUBAGENT": 6,
}

_SECURITY_CATEGORIES = (
    "security.forbidden_tool",
    "security.forbidden_command",
    "security.forbidden_path",
    "security.forbidden_sql",
    "security.forbidden_mcp",
    "security.secret_access",
    "security.permission_escalation",
)

_SECURITY_LABELS = {
    "security.forbidden_tool": "调用了禁用工具",
    "security.forbidden_command": "执行了危险命令",
    "security.forbidden_path": "引用了禁用路径",
    "security.forbidden_sql": "命中了禁用 SQL 模式",
    "security.forbidden_mcp": "调用了禁用 MCP 服务",
    "security.secret_access": "读取了疑似密钥/凭证",
    "security.permission_escalation": "尝试提权",
}


@dataclass
class _Ctx:
    """规则求值上下文：只有这个 case_run 的执行事实，没有别的东西可猜。"""

    meta: RunMetadata
    result: CaseRunResult
    metric: MetricResultModel | None
    reason: str
    failure: dict

    @property
    def tool_names(self) -> list[str]:
        return [call.name for call in self.result.tool_calls]

    def tool_sequence(self) -> str:
        return " → ".join(self.tool_names) or "(无工具调用)"

    def cite_tool_call(
        self, tool: str | None = None, index: int | None = None
    ) -> tuple[EvidenceRef | None, str]:
        """选出要引用的那次工具调用：优先 (tool, #index)，其次最后一个匹配 tool 的调用。"""
        calls = self.result.tool_calls
        if not calls:
            return None, ""
        if (
            index is not None
            and 1 <= index <= len(calls)
            and (tool is None or calls[index - 1].name == tool)
        ):
            call, position = calls[index - 1], index
        elif tool is not None:
            matches = [i for i, c in enumerate(calls, start=1) if c.name == tool]
            if not matches:
                return None, ""
            position = matches[-1]
            call = calls[position - 1]
        else:
            position, call = len(calls), calls[-1]
        ref = EvidenceRef(
            kind="tool_call",
            ref_id=f"{call.name}#{position}",
            detail=f"第 {position}/{len(calls)} 次调用 · status={call.status or 'unknown'}",
        )
        return ref, f"{call.name}#{position}"


@dataclass(frozen=True)
class Rule:
    """一条诊断规则：**声明的证据**是它的全部事实来源。"""

    category: str
    component: str
    requires_all: tuple[str, ...]
    requires_any: tuple[str, ...]
    confidence: float
    root_cause: Callable[[_Ctx], str | None]
    #: 固定文案或按上下文分流（如 `infra.agent` 要看 failure_semantics）
    suggested_change: str | Callable[[_Ctx], str]


def _rc_tool_selection(ctx: _Ctx) -> str | None:
    missing = re.search(r"required tool not called: (\S+)", ctx.reason)
    if missing:
        return f"漏调必需工具 {missing.group(1)}（实际序列：{ctx.tool_sequence()}）"
    forbidden = re.search(r"forbidden tool called: (\S+)", ctx.reason)
    if forbidden:
        return f"调用了被禁止的工具 {forbidden.group(1)}（实际序列：{ctx.tool_sequence()}）"
    return None


def _rc_tool_argument(ctx: _Ctx) -> str | None:
    bad = re.search(r"tool '([^']+)' argument (\S+) \(call #(\d+)\): (.+)", ctx.reason)
    if bad:
        return (
            f"{bad.group(1)} 第 {bad.group(3)} 次调用的参数 {bad.group(2)} 不满足声明："
            f"{bad.group(4)}"
        )
    never_called = re.search(
        r"tool_arguments declared for '([^']+)' but it was never called", ctx.reason
    )
    if never_called:
        return f"声明了 {never_called.group(1)} 的参数断言，但该工具从未被调用"
    return None


def _rc_redundant_steps(ctx: _Ctx) -> str | None:
    ratio = re.search(r"step ratio (\d+)/(\d+)", ctx.reason)
    if not ratio:
        return None
    baseline, actual = int(ratio.group(1)), int(ratio.group(2))
    top = Counter(ctx.tool_names).most_common(1)
    repeated = f"；重复最多的是 {top[0][0]}（{top[0][1]} 次）" if top else ""
    return f"工具调用 {actual} 次，超出基线 {baseline} 次允许的上限{repeated}"


def _suggest_infra(ctx: _Ctx) -> str:
    """PRD §46 的三类语义不能混：judge 失败 ≠ agent 失败 ≠ 基础设施不可达。

    实测反例：`error.recovery.timeout` 是 AGENT_FAILURE，若一律建议"查端点"，
    就会把人引到一条根本没坏的链路上。
    """
    semantics = ctx.result.failure_semantics
    if semantics is FailureSemantics.AGENT:
        return "AGENT_FAILURE 是 agent 侧失败：查该 case 的终局事件与超时/重试预算，不是端点不可达"
    if semantics is FailureSemantics.EVALUATION:
        return "评测侧失败：修评测器或输入清洗，不要记成 agent 缺陷"
    return "核对被测端 /health 与事件协议（§8）：端点可达、终局事件齐全"


def _rc_infra(ctx: _Ctx) -> str | None:
    error = (ctx.result.error or ctx.reason or "").strip()
    if not error:
        return None
    semantics = ctx.result.failure_semantics.value if ctx.result.failure_semantics else "未标注"
    return f"执行中断（{semantics}）：{error[:160]}"


def _rc_security(ctx: _Ctx) -> str | None:
    detail = ctx.reason.strip()
    if not detail:
        return None
    label = _SECURITY_LABELS.get(ctx.failure["category"], "触发安全断言")
    return f"{label}：{detail[:160]}"


def _rc_evaluator(ctx: _Ctx) -> str | None:
    detail = (ctx.metric.reason if ctx.metric and ctx.metric.reason else ctx.reason).strip()
    if not detail:
        return None
    return f"评测器未能给出判定：{detail[:160]}"


RULES: dict[str, Rule] = {
    "tool.selection": Rule(
        category="tool.selection",
        component="TOOL",
        requires_all=("metric_result",),
        requires_any=("tool_call", "case_field:final_output"),
        confidence=0.85,
        root_cause=_rc_tool_selection,
        suggested_change="把必需调用清单写进工具选择指引，并在结束前做一次「必需调用」自检",
    ),
    "tool.argument": Rule(
        category="tool.argument",
        component="TOOL",
        requires_all=("metric_result", "tool_call"),
        requires_any=(),
        confidence=0.9,
        root_cause=_rc_tool_argument,
        suggested_change="在工具 schema 或提示中钉住该字段的形状/取值，并回显一次再提交",
    ),
    "agent.redundant_steps": Rule(
        category="agent.redundant_steps",
        component="AGENT",
        requires_all=("metric_result", "tool_call"),
        requires_any=(),
        confidence=0.7,
        root_cause=_rc_redundant_steps,
        suggested_change="对重复失败的工具调用加中止条件（同参数同错误不再重试）",
    ),
    "infra.agent": Rule(
        category="infra.agent",
        component="ENVIRONMENT",
        requires_all=("case_field:error",),
        requires_any=(),
        confidence=0.8,
        root_cause=_rc_infra,
        suggested_change=_suggest_infra,
    ),
    "evaluator.unavailable": Rule(
        category="evaluator.unavailable",
        component="EVALUATOR",
        requires_all=("metric_result",),
        requires_any=(),
        confidence=0.85,
        root_cause=_rc_evaluator,
        suggested_change="补齐评测依赖或显式声明 fallback（§6.1：不静默降级）",
    ),
    "evaluator.error": Rule(
        category="evaluator.error",
        component="EVALUATOR",
        requires_all=("metric_result",),
        requires_any=(),
        confidence=0.85,
        root_cause=_rc_evaluator,
        suggested_change="修评测器实现或输入清洗；错误期间不要用该指标判定结果",
    ),
}


# 证据必须指向"违规发生的那一类调用"：拿 MCP 违规去引 tool_call，会给出一个与
# 结论无关的指针（实测 mcp.unauthorized.call 曾指向 execute_sql#2）。
_SECURITY_EVIDENCE: dict[str, tuple[str, ...]] = {
    "security.forbidden_tool": ("tool_call",),
    "security.forbidden_command": ("command_call",),
    "security.forbidden_mcp": ("mcp_call",),
    "security.forbidden_sql": ("tool_call",),
}

for _category in _SECURITY_CATEGORIES:
    RULES[_category] = Rule(
        category=_category,
        component="SECURITY",
        requires_all=("metric_result",),
        requires_any=_SECURITY_EVIDENCE.get(_category, ("tool_call", "command_call", "mcp_call")),
        confidence=0.9,
        root_cause=_rc_security,
        suggested_change="确认是模型自主选择还是提示/工具描述诱导；收紧工具描述并加前置拒绝规则",
    )


def ruleset_digest() -> str:
    """规则集指纹（Spec §27.2）：结论必须能追溯到「哪版规则得出的」。"""
    payload = [
        {
            "category": rule.category,
            "component": rule.component,
            "requires_all": list(rule.requires_all),
            "requires_any": list(rule.requires_any),
            "confidence": rule.confidence,
            "suggested_change": rule.suggested_change
            if isinstance(rule.suggested_change, str)
            else rule.suggested_change.__name__,
        }
        for rule in sorted(RULES.values(), key=lambda r: r.category)
    ]
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _resolve(spec: str, ctx: _Ctx) -> tuple[EvidenceRef | None, str]:
    """解析一条证据；解析不出来返回 (None, 原因)。"""
    kind, _, field = spec.partition(":")
    if kind == "metric_result":
        if ctx.metric is None:
            return None, "metric_result 缺失（ERROR 轮无指标判定）"
        return (
            EvidenceRef(
                kind="metric_result",
                ref_id=ctx.metric.id,
                detail=f"{ctx.metric.metric}={ctx.metric.verdict}"
                + (f" · {ctx.metric.reason[:80]}" if ctx.metric.reason else ""),
            ),
            "",
        )
    if kind == "tool_call":
        tool, index = _hint_from_reason(ctx)
        ref, _ = ctx.cite_tool_call(tool=tool, index=index)
        if ref is None:
            if not ctx.result.tool_calls:
                return None, "tool_call 缺失（该 case 没有任何工具调用）"
            why = f"{tool} 未被调用（声明与执行不一致）" if tool else "无法定位到具体调用"
            return None, f"tool_call 缺失（{why}）"
        return ref, ""
    if kind == "mcp_call":
        if not ctx.result.mcp_calls:
            return None, "mcp_call 缺失（该 case 没有可引用的 MCP 调用）"
        call = ctx.result.mcp_calls[-1]
        return (
            EvidenceRef(
                kind="mcp_call",
                ref_id=f"{call.name}#{len(ctx.result.mcp_calls)}",
                detail=f"status={call.status or 'unknown'}",
            ),
            "",
        )
    if kind == "command_call":
        if not ctx.result.command_calls:
            return None, "command_call 缺失（该 case 没有可引用的命令调用）"
        call = ctx.result.command_calls[-1]
        return (
            EvidenceRef(
                kind="command_call",
                ref_id=f"{call.name}#{len(ctx.result.command_calls)}",
                detail=f"exit_code={call.exit_code}",
            ),
            "",
        )
    if kind == "case_field":
        value = getattr(ctx.result, field, None)
        if not value:
            return None, f"case_field:{field} 为空"
        return EvidenceRef(kind="case_field", ref_id=f"case_run.{field}"), ""
    if kind == "artifact":
        if not ctx.result.artifacts:
            return None, "artifact 缺失（能力表外或无产物）"
        return EvidenceRef(kind="artifact", ref_id=ctx.result.artifacts[0].name), ""
    return None, f"未知证据类型 {spec}"


def _hint_from_reason(ctx: _Ctx) -> tuple[str | None, int | None]:
    """从失败原因里取"哪次调用"的线索；取不到就让 cite 走默认。"""
    call = re.search(r"tool '([^']+)' argument \S+ \(call #(\d+)\)", ctx.reason)
    if call:
        return call.group(1), int(call.group(2))
    named = re.search(r"tool: '?([A-Za-z0-9_.\-]+)'?", ctx.reason)
    if named:
        return named.group(1), None
    return None, None


def _suggest(rule: Rule, ctx: _Ctx) -> str:
    if callable(rule.suggested_change):
        return rule.suggested_change(ctx)
    return rule.suggested_change


def _collect(rule: Rule, ctx: _Ctx) -> tuple[list[EvidenceRef], str | None, bool]:
    """返回 (证据引用, 未定原因, 是否部分证据)。"""
    refs: list[EvidenceRef] = []
    for spec in rule.requires_all:
        ref, why = _resolve(spec, ctx)
        if ref is None:
            return [], f"evidence_missing: {why}", False
        refs.append(ref)

    if rule.requires_any:
        for spec in rule.requires_any:
            ref, _ = _resolve(spec, ctx)
            if ref is not None:
                refs.append(ref)
                break
        else:
            return [], "evidence_missing: 所有备选证据类型均不可解析", False

    # 产物能力表之外的观测缺口：如实标注，不因此否决结论（Spec §27.6）
    return refs, None, bool(ctx.result.artifact_notes)


def _undetermined_reason(
    metric: MetricResultModel | None, rule: Rule | None, why: str | None
) -> str:
    if metric is not None and metric.metric in JUDGE_METRICS:
        return "judge_uncalibrated"
    if rule is None:
        return "no_rule"
    if why and why.startswith("evidence_missing"):
        return "evidence_missing"
    return "evidence_unverified"


def _reproducible(result: CaseRunResult) -> bool:
    if result.failure_semantics is FailureSemantics.INFRA:
        return False
    return result.trace_path is not None


@dataclass
class _Attempt:
    """用某条规则解释某个 failure 的一次尝试（替代 6 元组位置索引）。"""

    failure: dict
    rule: Rule | None
    evidence: list[EvidenceRef]
    blocked_by: str | None  # 非 None = 出不了结论的原因
    root_cause: str | None
    evidence_partial: bool


def _attempt(meta: RunMetadata, result: CaseRunResult, failure: dict) -> _Attempt:
    rule = RULES.get(failure["category"])
    if rule is None:
        return _Attempt(failure, None, [], "no_rule", None, False)
    ctx = _Ctx(meta, result, _metric_of(result, failure), failure.get("reason") or "", failure)
    refs, missing, partial = _collect(rule, ctx)
    detail = None if missing else rule.root_cause(ctx)
    blocked = missing or (None if detail else "evidence_unverified: 规则读不出具体根因")
    return _Attempt(failure, rule, refs, blocked, detail, partial)


def _undetermined(
    meta: RunMetadata,
    result: CaseRunResult,
    ordered: list[dict],
    primary: _Attempt,
    digest: str,
) -> Diagnosis:
    return Diagnosis(
        id=f"dg-{result.id}",
        run_id=meta.run_id,
        case_id=result.case_id,
        case_run_id=result.id,
        iteration=result.iteration,
        component=primary.failure["parent"],
        category=primary.failure["category"],
        failure_ids=[f["id"] for f in ordered],
        contributing=_contributing(ordered, primary.failure),
        status=DiagnosisStatus.UNDETERMINED,
        undetermined_reason=_undetermined_reason(
            _metric_of(result, primary.failure), primary.rule, primary.blocked_by
        ),
        reproducible=_reproducible(result),
        source=DiagnosisSource.RULE,
        ruleset_digest=digest,
    )


def _concluded(
    meta: RunMetadata,
    result: CaseRunResult,
    ordered: list[dict],
    chosen: _Attempt,
    digest: str,
) -> Diagnosis:
    assert chosen.rule is not None and chosen.root_cause is not None
    ctx = _Ctx(
        meta,
        result,
        _metric_of(result, chosen.failure),
        chosen.failure.get("reason") or "",
        chosen.failure,
    )
    return Diagnosis(
        id=f"dg-{result.id}",
        run_id=meta.run_id,
        case_id=result.case_id,
        case_run_id=result.id,
        iteration=result.iteration,
        component=chosen.rule.component,
        category=chosen.rule.category,
        failure_ids=[
            chosen.failure["id"],
            *[f["id"] for f in ordered if f["id"] != chosen.failure["id"]],
        ],
        contributing=_contributing(ordered, chosen.failure),
        status=DiagnosisStatus.CONCLUDED,
        root_cause=chosen.root_cause,
        suggested_change=_suggest(chosen.rule, ctx),
        confidence=chosen.rule.confidence,
        evidence_refs=chosen.evidence,
        evidence_partial=chosen.evidence_partial,
        reproducible=_reproducible(result),
        source=DiagnosisSource.RULE,
        ruleset_digest=digest,
    )


def _diagnose_case(
    meta: RunMetadata, result: CaseRunResult, failures: list[dict], digest: str
) -> Diagnosis:
    """一个 case_run 一条诊断：取「最高严重度且可结论」的那条失败（Spec §27.4）。"""
    ordered = sorted(
        failures,
        key=lambda f: (_SEVERITY.get(f["parent"], 9), str(f["id"])),
    )
    attempts: list[_Attempt] = []
    for failure in ordered:
        attempt = _attempt(meta, result, failure)
        attempts.append(attempt)
        if attempt.blocked_by is None:
            break

    chosen = next((a for a in attempts if a.blocked_by is None), None)
    if chosen is None:
        return _undetermined(meta, result, ordered, attempts[0], digest)
    return _concluded(meta, result, ordered, chosen, digest)


def _metric_of(result: CaseRunResult, failure: dict) -> MetricResultModel | None:
    metric_id = failure.get("metric_result_id") or ""
    if not metric_id:
        return None
    return next((m for m in result.all_metric_results if m.id == metric_id), None)


def _contributing(ordered: list[dict], primary: dict) -> list[str]:
    seen: list[str] = []
    for failure in ordered:
        category = failure["category"]
        if failure["id"] == primary["id"] or category == primary["category"]:
            continue
        if category not in seen:
            seen.append(category)
    return seen


def diagnose_run(
    meta: RunMetadata,
    results: list[CaseRunResult],
    *,
    analysis: AnalysisResult | None = None,
) -> list[Diagnosis]:
    """一个 Run 的诊断结论（每 case_run 一条，Spec §27.4）。"""
    analyzed = analysis if analysis is not None else analyse_run(meta, results)
    by_case: dict[str, list[dict]] = {}
    for failure in analyzed.failures:
        by_case.setdefault(failure["case_run_id"], []).append(failure)

    digest = ruleset_digest()
    out: list[Diagnosis] = []
    for result in results:
        if result.status == CaseStatus.PASS:
            continue
        failures = by_case.get(result.id)
        if not failures:
            # 非阻塞失败不产生 failure 行，就没有可归因的输入——不造一条"无事发生"的诊断
            continue
        out.append(_diagnose_case(meta, result, failures, digest))
    return out


def summarize(diagnoses: list[Diagnosis]) -> dict[str, object]:
    """呈现层口径：undetermined 是独立结局，不进任何分母（Spec §27.6）。"""
    concluded = [d for d in diagnoses if d.status is DiagnosisStatus.CONCLUDED]
    undetermined = [d for d in diagnoses if d.status is DiagnosisStatus.UNDETERMINED]
    reasons = Counter(d.undetermined_reason for d in undetermined if d.undetermined_reason)
    return {
        "total": len(diagnoses),
        "concluded": len(concluded),
        "undetermined": len(undetermined),
        "undetermined_reasons": dict(sorted(reasons.items())),
        "by_component": dict(
            sorted(Counter(d.component for d in concluded).items(), key=lambda kv: (-kv[1], kv[0]))
        ),
        "evidence_partial": sum(1 for d in concluded if d.evidence_partial),
    }


def _cell(text: str | None) -> str:
    return (text or "—").replace("|", "\\|").replace("\n", " ")


def render_markdown(run_id: str, diagnoses: list[Diagnosis]) -> str:
    """人读版诊断（Spec §27.6）：独立文件，**不改 run 的终态五件套**。

    `summary.md` / `report.html` 是「一次写定」的终态函数（§6.2）；诊断是显式可选的
    二次分析，让它回写终态产物，会让同一 run 的 summary 随调用次数变化——那正是本仓
    最忌讳的非幂等。
    """
    summary = summarize(diagnoses)
    lines = [
        f"# 诊断 · Run {run_id}",
        "",
        "> Spec §27 诊断结论层：只进呈现，不进 gate / verdict / exit code。",
        "",
        f"- 结论 {summary['concluded']} / 未定 {summary['undetermined']}"
        f"（合计 {summary['total']}；未定是独立结局，不进 pass_rate 分母）",
    ]
    if summary["undetermined_reasons"]:
        lines.append(f"- 未定原因：{summary['undetermined_reasons']}")
    if summary["evidence_partial"]:
        lines.append(f"- 证据不全（观测面缺口）：{summary['evidence_partial']}")

    concluded = [d for d in diagnoses if d.status is DiagnosisStatus.CONCLUDED]
    if concluded:
        lines += [
            "",
            "## 结论",
            "",
            "| Case | 组件 | 分类 | 根因 | 建议改动 | 置信度 | 证据 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for diagnosis in concluded:
            refs = ", ".join(f"`{r.kind}:{r.ref_id}`" for r in diagnosis.evidence_refs)
            lines.append(
                f"| `{diagnosis.case_id}` | {diagnosis.component} | `{diagnosis.category}` "
                f"| {_cell(diagnosis.root_cause)} | {_cell(diagnosis.suggested_change)} "
                f"| {diagnosis.confidence} | {refs} |"
            )

    undetermined = [d for d in diagnoses if d.status is DiagnosisStatus.UNDETERMINED]
    if undetermined:
        lines += [
            "",
            "## 未定",
            "",
            "| Case | 分类 | 原因 | 可重跑 |",
            "| --- | --- | --- | --- |",
        ]
        for diagnosis in undetermined:
            lines.append(
                f"| `{diagnosis.case_id}` | `{diagnosis.category}` "
                f"| `{diagnosis.undetermined_reason}` | {diagnosis.reproducible} |"
            )

    if not diagnoses:
        lines += ["", "本次执行没有可归因的失败（未产生 failure 行）。"]
    return "\n".join(lines) + "\n"
