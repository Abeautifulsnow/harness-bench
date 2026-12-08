"""judge 重放（Spec §28）：对已存 case trace 换判准配置重判，**不重跑 agent**。

为什么需要它：金标标注的前置是"先有 judge 判定"，而重新跑一轮评测要付 agent 的成本。
exact 的做法是把 `runs/<run_id>/case_runs` + `traces` 重建回 `LLMTestCase`，只换判分侧
（模型 / 阈值 / 指标集）。这也是 §26.9.5 裁决过的独立增量——与 §62 的 agent 重放是两件事：
那个重放的是被测行为，这个重放的是判分行为。

三条边界：

1. **不伪造 run**。重放记录落在 `state/judge_replays/<replay_id>.json`，不写进 runs/——
   一个"agent 没跑过"的 run 会污染基线候选、趋势与套件覆盖统计。
2. **缺分量就是 skipped**，不是 pass 也不是 error（Spec §19.1.1 第三结局）：judge 要
   `expected_output` / `tools`，案例没声明就不判，理由如实记在 items 里。
3. **凭据只进环境，不落盘**。记录里存 `judge_endpoint`（判分地址）与 `judge_config_digest`，
   绝不写 api key。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from agent_eval.errors import (
    EvaluationInfraError,
    InvalidCallError,
    JudgeInputUnavailableError,
)
from agent_eval.evaluators.deepeval_adapter import DeepEvalCapabilityAdapter
from agent_eval.evaluators.fingerprint import compute_judge_config_digest
from agent_eval.evaluators.registry import DEEPEVAL_AGENT_METRICS
from agent_eval.ids import new_id
from agent_eval.models.case import Case
from agent_eval.models.profile import MetricProfile, MetricSpec
from agent_eval.models.results import CaseRunResult
from agent_eval.models.run import RunMetadata
from agent_eval.storage.run_store import RunStore
from agent_eval.trace.builder import TraceBuilder

_REPLAY_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


class ReplayItem(BaseModel):
    """一条重放判定（粒度 = case_run × metric，与 CalibrationItem 对齐）。"""

    case_id: str
    iteration: int
    metric: str
    threshold: float | None = None
    score: float | None = None
    verdict: str  # pass | fail | skipped | error
    reason: str = ""
    skipped_reason: str | None = None
    duration_ms: int = 0


class JudgeReplay(BaseModel):
    replay_id: str
    source_run_id: str
    dataset_id: str
    dataset_version: str  # 重判时**实际使用**的 case 定义版本
    # 定义版本与源 run 不一致：case 文本/期望可能已变，这批判定不能当作“同一题”的
    # 历史对比依据。如实标出，不静默跨版本。
    dataset_mismatch: bool = False
    judge_model: str | None = None
    # 判准版本：重放沿用的是源 run 声明的 rubric 版本（源未声明就如实为 None）
    criteria_version: str | None = None
    judge_endpoint: str | None = None
    judge_config_digest: str | None = None
    metrics: list[MetricSpec] = Field(default_factory=list)
    items: list[ReplayItem] = Field(default_factory=list)
    excluded: dict[str, int] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def judge_specs(profile: MetricProfile) -> list[MetricSpec]:
    """只取语义判定：确定性指标（native./harness./security.）不受判准变化影响。"""
    return [
        spec
        for spec in profile.metrics
        if spec.provider == "deepeval" or spec.id in DEEPEVAL_AGENT_METRICS
    ]


def _deepeval_version() -> str | None:
    try:
        return metadata.version("deepeval")
    except metadata.PackageNotFoundError:  # 未装 judge 引擎：digest 如实降级为声明面
        return None


def _build_trace(
    adapter: DeepEvalCapabilityAdapter,
    store: RunStore,
    meta: RunMetadata,
    result: CaseRunResult,
    case: Case | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """返回 (trace, 跳过原因)。跳过原因是**事实**，不编造 trace 兜底。"""
    if case is None:
        return None, "case_not_in_dataset"
    events = store.load_events(meta.run_id, f"{result.case_id}.iter{result.iteration}")
    if not events:
        # 没有原始事件就没有工具序列与检索上下文；拿空树充数会让 tool_correctness
        # 从"观测不足"变成"工具用错了"——两件事不能混。
        return None, "no_trace"
    builder = TraceBuilder(trace_id=result.id)
    for event in events:
        builder.feed(event)
    tree = builder.build()
    trace = adapter.convert(
        case,
        tree,
        final_output=result.final_output,
        latency_ms=result.latency_ms,
        cost=result.cost if result.cost_known else None,
        turn_outputs=[turn.output for turn in result.turn_results],
    )
    return trace, None


async def _one_metric(
    adapter: DeepEvalCapabilityAdapter,
    spec: MetricSpec,
    trace: dict[str, Any],
    *,
    result: CaseRunResult,
    judge_model: str | None,
    semaphore: asyncio.Semaphore,
    timeout_s: float,
) -> ReplayItem:
    started = time.perf_counter()

    def _item(**kwargs: Any) -> ReplayItem:
        return ReplayItem(
            case_id=result.case_id,
            iteration=result.iteration,
            metric=spec.id,
            threshold=spec.threshold,
            duration_ms=int((time.perf_counter() - started) * 1000),
            **kwargs,
        )

    if spec.threshold is None:
        # 没阈值就判不出 pass/fail；校准也只接受双侧可观测的判定（Spec §26.1）
        return _item(verdict="skipped", skipped_reason="no_threshold", reason="profile 未声明阈值")
    async with semaphore:
        try:
            score, reason = await asyncio.wait_for(
                adapter.evaluate(spec.id, spec.threshold, trace, model=judge_model),
                timeout=timeout_s,
            )
        except TimeoutError:
            return _item(verdict="error", reason=f"judge timeout after {timeout_s:g}s")
        except JudgeInputUnavailableError as exc:
            return _item(
                verdict="skipped",
                skipped_reason="judge_input_unavailable",
                reason=str(exc)[:200],
            )
        except EvaluationInfraError as exc:
            return _item(verdict="error", reason=str(exc)[:200])
    verdict = "pass" if score >= spec.threshold else "fail"
    return _item(verdict=verdict, score=score, reason=reason)


async def replay_run(
    store: RunStore,
    meta: RunMetadata,
    results: list[CaseRunResult],
    cases: dict[str, Case],
    specs: list[MetricSpec],
    *,
    judge_model: str | None,
    judge_endpoint: str | None,
    concurrency: int = 2,
    timeout_s: float = 120.0,
    limit: int | None = None,
    dataset_version: str | None = None,
    dataset_mismatch: bool = False,
    adapter: DeepEvalCapabilityAdapter | None = None,
) -> JudgeReplay:
    """对一批 case_run 重判；返回可落盘的记录（不写文件，调用方决定）。"""
    if not specs:
        raise InvalidCallError("profile 里没有语义判定指标（provider=deepeval），无法重放")
    judge = adapter or DeepEvalCapabilityAdapter()
    unavailable = [spec.id for spec in specs if not judge.probe().get(spec.id, False)]
    if unavailable:
        raise InvalidCallError(
            "judge 不可用（deepeval 未安装或 SDK 形状不兼容）：" + ", ".join(sorted(unavailable))
        )

    selected = results[:limit] if limit is not None else list(results)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    items: list[ReplayItem] = []
    tasks: list[asyncio.Task[ReplayItem]] = []
    placeholders: list[ReplayItem] = []

    for result in selected:
        trace, skip = _build_trace(judge, store, meta, result, cases.get(result.case_id))
        if trace is None:
            placeholders.extend(
                ReplayItem(
                    case_id=result.case_id,
                    iteration=result.iteration,
                    metric=spec.id,
                    threshold=spec.threshold,
                    verdict="skipped",
                    skipped_reason=skip,
                    reason="没有可用于重放的现场（见 skipped_reason）",
                )
                for spec in specs
            )
            continue
        tasks.extend(
            asyncio.create_task(
                _one_metric(
                    judge,
                    spec,
                    trace,
                    result=result,
                    judge_model=judge_model,
                    semaphore=semaphore,
                    timeout_s=timeout_s,
                ),
                name=f"replay:{result.case_id}:{spec.id}",
            )
            for spec in specs
        )

    if tasks:
        items.extend(await asyncio.gather(*tasks))
    items.extend(placeholders)
    items.sort(key=lambda item: (item.case_id, item.iteration, item.metric))

    excluded = Counter[str]()
    for item in items:
        if item.verdict == "skipped":
            excluded["skipped"] += 1
        elif item.verdict == "error":
            excluded["error"] += 1

    return JudgeReplay(
        replay_id=new_id("jreplay"),
        source_run_id=meta.run_id,
        dataset_id=meta.dataset_id,
        dataset_version=dataset_version or meta.dataset_version,
        dataset_mismatch=dataset_mismatch,
        judge_model=judge_model,
        criteria_version=meta.criteria_version,
        judge_endpoint=judge_endpoint,
        judge_config_digest=compute_judge_config_digest(
            criteria_version=meta.criteria_version,
            judge_model=judge_model,
            deepeval_version=_deepeval_version(),
            judge_specs=specs,
        ),
        metrics=specs,
        items=items,
        excluded=dict(sorted(excluded.items())),
    )


class ReplayStore:
    """重放记录台账：``<state_root>/judge_replays/<replay_id>.json``。

    与 CalibrationStore 同纪律：一记录一文件、tmp + replace 原子写、id 白名单校验。
    """

    def __init__(self, state_root: Path) -> None:
        self.root = state_root / "judge_replays"

    def save(self, replay: JudgeReplay) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{_safe(replay.replay_id)}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(replay.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(path)
        return path

    def load(self, replay_id: str) -> JudgeReplay:
        path = self.root / f"{_safe(replay_id)}.json"
        if not path.is_file():
            raise InvalidCallError(
                f"judge 重放记录 '{replay_id}' 不存在（先跑 calibrate replay-judge）"
            )
        return JudgeReplay.model_validate_json(path.read_text(encoding="utf-8"))

    def list(self) -> list[JudgeReplay]:
        if not self.root.is_dir():
            return []
        out: list[JudgeReplay] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                out.append(JudgeReplay.model_validate_json(path.read_text(encoding="utf-8")))
            except ValueError:
                continue
        return sorted(out, key=lambda replay: replay.created_at, reverse=True)


def _safe(replay_id: str) -> str:
    if not _REPLAY_ID.fullmatch(replay_id):
        raise InvalidCallError(f"invalid replay id '{replay_id}'")
    return replay_id


def summarize(replay: JudgeReplay) -> dict[str, Any]:
    """呈现口径：pass/fail 进判定统计，skipped/error 单列（与 §26.1 同源）。"""
    verdicts = Counter(item.verdict for item in replay.items)
    skipped_reasons = Counter(
        item.skipped_reason for item in replay.items if item.verdict == "skipped"
    )
    return {
        "total": len(replay.items),
        "pass": verdicts.get("pass", 0),
        "fail": verdicts.get("fail", 0),
        "skipped": verdicts.get("skipped", 0),
        "error": verdicts.get("error", 0),
        "skipped_reasons": dict(sorted(skipped_reasons.items())),
        "by_metric": dict(
            sorted(
                Counter(
                    item.metric for item in replay.items if item.verdict in {"pass", "fail"}
                ).items()
            )
        ),
    }
