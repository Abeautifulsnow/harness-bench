"""Run-level models: metadata (PRD §30), status (§29), baseline policy (Spec §4)."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

# Spec §30：落盘文档的 schema 版本。旧文件没有该键 → 读路径按 v1 处理。
RUN_SCHEMA_VERSION = 1


class RunStatus(StrEnum):
    queued = "queued"
    running = "running"
    completed = "completed"
    partial = "partial"  # some iterations hit infra/evaluation failure (Spec §6.1)
    failed = "failed"
    cancelled = "cancelled"


def endpoint_kind(endpoint: str | None) -> str:
    """接入类型（可比性粒度）：``fake``（内置 mock）/ ``http``（真实 SUT）/ 其它原样。

    "两次 run 之间只有被测变更在变"的前提里包含"还是同一个被测对象"。换掉 SUT 本身
    时（内置 mock ↔ 真实平台）通过率/工具调用/延迟全变，回归数字纯属噪声——这与
    跨 dataset 比较同类。粒度取**接入类型**而不是整条 URL：同一个 SUT 在开发机与 CI
    上的 host/port 必然不同，钉死 URL 会让跨机基线永远不可比；模型漂移另有
    ``agent_model`` 守卫负责（Spec §3.3 / §4.3）。

    空串（旧 run 未记录 endpoint）返回空串，两侧都空即相等——无法证伪可比性时不拦。
    """
    if not endpoint:
        return ""
    head = endpoint.split("://", 1)[0].strip().lower()
    if head == "fake":
        return "fake"
    if head in ("http", "https"):
        return "http"
    return head or endpoint


class FailureSemantics(StrEnum):
    """PRD §46: judge failure != agent failure."""

    AGENT = "AGENT_FAILURE"
    EVALUATION = "EVALUATION_FAILURE"
    INFRA = "INFRA_FAILURE"


class RunMetadata(BaseModel):
    """Everything needed to reproduce a run (PRD §30/§109.3 + Spec §7.3/§4.5)."""

    # Spec §30：本机写出的 run.json 由这个默认值带上版本；读路径统一走 storage/schema.py。
    schema_version: int = RUN_SCHEMA_VERSION
    run_id: str
    benchmark_id: str
    dataset_id: str
    dataset_version: str
    dataset_hash: str
    profile: str
    suite: str | None = None
    tag_filter: list[str] = Field(default_factory=list)
    # PRD §108：本次 run 实际覆盖的套件 → 最终选中的 case 数。
    # 是"必跑套件"校验的唯一事实源：被 tag 过滤掉、或套件本身选不出 case 的
    # 套件在这里是 0，而不是"跑过了"。缺省空字典 = 旧 run，按未覆盖处理。
    suites_covered: dict[str, int] = Field(default_factory=dict)
    # PRD §22–§25: an experiment run belongs to exactly one variant (Spec §1.2)
    experiment_id: str | None = None
    variant_id: str | None = None
    variant: str | None = None
    agent_version: str | None = None
    agent_endpoint: str = ""
    git_commit: str | None = None
    git_branch: str | None = None
    git_dirty: bool | None = None
    agent_model: str | None = None
    judge_model: str | None = None
    deepeval_version: str | None = None
    # judge 判准版本（Spec §26.5）：单一 profile 且声明了 criteria_version 时落账；
    # 多 profile 混跑或未声明 → None（缺省不参与基线守卫，避免历史 run 断基线）。
    criteria_version: str | None = None
    # judge 配置自动指纹（Spec §26.8，补充 §26.5 的手工声明面）：由生效 judge 配置（判准版本 /
    # judge_model / deepeval 版本 / 各 metric 阈值）确定性算出，兜住未声明
    # criteria_version 时 threshold / 模型 / SDK 版本漂移的盲区。
    # None = 旧 run 或无生效 judge 口径（--no-judge / probe 全 False），
    # 缺省不参与基线守卫（compare.py 对单侧 None 放行）。
    judge_config_digest: str | None = None
    eval_platform_version: str = ""
    started_at: datetime = Field(default_factory=lambda: datetime.now().astimezone())
    finished_at: datetime | None = None
    environment: str = "local"  # PRD §88: local | docker | remote
    status: RunStatus = RunStatus.queued

    # Baseline policy (Spec §4.5): recorded per run; NO_BASELINE when unresolved.
    baseline_policy: str | None = None
    baseline_run_id: str | None = None
    baseline_mode: str = "NO_BASELINE"
    baseline_reason: str | None = None  # why the baseline is unresolved (§4.3)

    # Capability snapshot for this run (Spec §7.3)。**两类键共存于此字段**，注释即契约：
    #   - 裸 metric id → bool：DeepEval probe() 的能力探测（judge 缺失与否）；
    #   - `event:<PRD §8 事件名>` → bool：外部 SUT 的观测面能力表（E2/A2，health 阶段上报）。
    # 报告上"两个 False"必须能分清是 judge 缺失还是观测面缺失——前缀就是区分手段。
    metric_capability_snapshot: dict[str, bool] = Field(default_factory=dict)
    # metric id -> fallback metric id actually applied (Spec §7.4 degradation record)
    metric_degradations: dict[str, str] = Field(default_factory=dict)
    no_judge: bool = False

    # E1（PRD §8 闭合词汇表）：执行期观测到的未知事件类型 → 次数。计数在执行期累加、
    # 聚合期并入 aggregate.warnings（默认 warn，可见不阻断；显式开关升级为 exit 2）。
    protocol_violations: dict[str, int] = Field(default_factory=dict)
    # A3 修订五：token 用量口径——本 run 的用量观测到了哪些分量。
    #   full = 输入输出双侧都观测到；partial = 存在单侧观测的 case（总量被低估——
    #   外部流上只报输入侧用量的 SUT 都是这种形态）；None = 全程没有任何用量观测。
    # 基线比对时两侧口径不一致 → INVALID（compare.py 守卫，Spec §4.3 禁止不可比比较）。
    token_usage_scope: str | None = None
    # run 级可见性通道（如 A1 workdir 回执缺失）；聚合期并入 aggregate.warnings。
    warnings: list[str] = Field(default_factory=list)

    cli_params: dict[str, Any] = Field(default_factory=dict)
