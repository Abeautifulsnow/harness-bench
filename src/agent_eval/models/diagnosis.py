"""诊断结论层（Spec §27）。

`failures/` 已有三层：taxonomy（分类词汇 + 规则）、analysis（分类 + 聚类）、
promote（失败 → Case Draft）。
本模块补最后一层：**结论**——这个失败是谁的问题、改哪里，以及支撑该结论的证据在哪。

三条边界写在模型里，不写在注释里：

1. **无证据不出结论**：``status="concluded"`` 必须同时具备 ``root_cause`` / ``suggested_change`` /
   非空 ``evidence_refs``。证据缺失时只能 ``undetermined``，而 ``undetermined`` 禁止携带
   ``root_cause``——不许"标未定但顺手给个猜测"，那种字段一定会被下游当结论用。
2. **诊断不进 gate**：模型没有 verdict / blocking 字段，也没有任何能改判定结果的入口。
   呈现先例见 Spec §26.4（统计只进呈现）与 §25.2（``UNJUDGED`` 不改 gate/exit code）。
3. **词汇不另起一套**：``component`` / ``category`` 必须落在 ``taxonomy`` 的既有词汇里，
   由 validator 机械校验——新增平行分类会让 Failure Category Diff 静默失效。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from agent_eval.failures.taxonomy import CATEGORIES, SUBCATEGORIES

#: ★闭合取值★：未定原因。新增原因必须同步 Spec §27 与呈现层文案，
#: 否则报告里会出现没有解释的字符串。
UNDETERMINED_REASONS = (
    "judge_uncalibrated",  # judge 类失败：判准未校准，不能当根因输入
    "no_rule",  # 确定性面但本期无规则覆盖
    "evidence_missing",  # 必需证据解析失败
    "evidence_unverified",  # 引用存在但内容为空 / 不可解析
)

#: 证据引用类型。`span` 故意不在其中：当前 trace 事件流按需重放、未持久化为 span 树，
#: 选它等于承诺一个解析不出来的引用（"无证据不出结论"会因此恒假）。
EvidenceKind = Literal[
    "metric_result",
    "tool_call",
    "command_call",
    "mcp_call",
    "artifact",
    "case_field",
    "run_field",
]


class DiagnosisStatus(StrEnum):
    CONCLUDED = "concluded"
    UNDETERMINED = "undetermined"


class DiagnosisSource(StrEnum):
    RULE = "rule"
    LLM = "llm"  # 预留：本期不接线（Spec §27.B4）


class EvidenceRef(BaseModel):
    """一条可解析的证据指针（只存指针，不复制内容）。"""

    kind: EvidenceKind
    ref_id: str
    detail: str | None = None


class Diagnosis(BaseModel):
    """一个 CaseRun 的归并诊断（不是每个 failure 一条，Spec §27.B3）。"""

    id: str
    run_id: str
    case_id: str
    case_run_id: str
    iteration: int

    component: str  # 一级分类（taxonomy CATEGORIES）
    category: str  # 二级分类（taxonomy SUBCATEGORIES；也允许直接是一级）
    failure_ids: list[str] = Field(default_factory=list)  # primary 在首位
    contributing: list[str] = Field(default_factory=list)  # 其余失败分类，仅并列不作为结论

    status: DiagnosisStatus = DiagnosisStatus.UNDETERMINED
    root_cause: str | None = None
    suggested_change: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)

    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    evidence_partial: bool = False

    undetermined_reason: (
        Literal[
            "judge_uncalibrated",
            "no_rule",
            "evidence_missing",
            "evidence_unverified",
        ]
        | None
    ) = None
    reproducible: bool | None = None

    source: DiagnosisSource = DiagnosisSource.RULE
    ruleset_digest: str | None = None

    @model_validator(mode="after")
    def _enforce_contract(self) -> Diagnosis:
        # 边界 3：词汇必须来自 taxonomy
        if self.component not in CATEGORIES:
            raise ValueError(f"component must be a taxonomy L1 category, got {self.component!r}")
        if self.category not in SUBCATEGORIES and self.category not in CATEGORIES:
            raise ValueError(f"category must be a taxonomy L2/L1 category, got {self.category!r}")

        # 边界 1：concluded 的构成条件（缺一不可）
        if self.status is DiagnosisStatus.CONCLUDED:
            missing = [
                name
                for name, value in (
                    ("root_cause", self.root_cause),
                    ("suggested_change", self.suggested_change),
                    ("evidence_refs", self.evidence_refs),
                )
                if not value
            ]
            if missing:
                raise ValueError(
                    "concluded diagnosis requires " + ", ".join(missing) + " (Spec §27)"
                )
            if self.undetermined_reason is not None:
                raise ValueError("concluded diagnosis must not carry undetermined_reason")
        else:
            if not self.undetermined_reason:
                raise ValueError("undetermined diagnosis requires undetermined_reason")
            if self.root_cause or self.suggested_change:
                raise ValueError(
                    "undetermined diagnosis must not carry root_cause/suggested_change "
                    "(a guess next to 'undetermined' is read as a conclusion downstream)"
                )
        return self

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
