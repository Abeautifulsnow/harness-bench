"""calibrate 命令族（Judge Calibration，Spec §26）。

标注工作流：``create``（抽样）→ ``label`` / ``import-labels``（人工标注）→
``evaluate``（一致性快照）。校准台账与 Review Queue 互相独立（Spec §26.1：
词汇与粒度都不同，不得混用）。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import typer
import yaml
from rich.table import Table

from agent_eval.calibration.agreement import build_snapshot
from agent_eval.calibration.judge_replay import (
    ReplayStore,
    judge_specs,
    replay_run,
)
from agent_eval.calibration.judge_replay import (
    summarize as summarize_replay,
)
from agent_eval.calibration.sample import (
    collect_production_items,
    collect_replay_items,
    collect_run_items,
    stratified_sample,
)
from agent_eval.calibration.store import CalibrationStore
from agent_eval.cli.commands import DATA_ROOT, EVALS_ROOT, console
from agent_eval.errors import AgentEvalError, InvalidCallError
from agent_eval.evaluators.deepeval_adapter import DeepEvalCapabilityAdapter
from agent_eval.evaluators.online_eval import (
    EvalPair,
    EvalPolicy,
    align_policy_rows,
    evaluate_rows,
    extract_pair,
    load_eval_policies,
    policy_digest,
)
from agent_eval.ids import new_id
from agent_eval.loading.loader import load_dataset, load_profile
from agent_eval.models.calibration import (
    DISAGREEMENT_CAUSES,
    HUMAN_VERDICTS,
    CalibrationItem,
    CalibrationSet,
)
from agent_eval.regression.confidence import sample_size_for_precision
from agent_eval.storage.production_store import ProductionStore
from agent_eval.storage.run_store import RunStore

app = typer.Typer(help="Judge Calibration（Spec §26）", no_args_is_help=True)


def _parse_source(source: str) -> tuple[str, str]:
    kind, _, sid = source.partition(":")
    if kind not in ("run", "production", "replay") or not sid:
        raise InvalidCallError(
            "--source 需为 run:<run_id> / production:<trace_id> / replay:<replay_id>，"
            f"得到 '{source}'"
        )
    return kind, sid


def _store(data_dir: Path) -> CalibrationStore:
    return CalibrationStore(data_dir / "state")


def _production_policy_digest(evaluations: list[dict]) -> tuple[str | None, dict[str, int]]:
    """生产源 policy_digest 三态（Spec §26.9）：同构落账；缺失/异构 → None。

    混合口径的集合不能声称单一判准——与 criteria_version 生产源恒 None 的
    "不猜"先例同源；但"哪几份记录造成不可信"必须可见，份数进 excluded：
    ``policy_digest_missing`` = 旧记录缺字段的份数；``policy_digest_mixed`` =
    异构时携带 digest 的全部份数（没有哪一份可代表集合）。
    """
    present: list[str] = []
    missing = 0
    for evaluation in evaluations:
        value = (evaluation.get("summary") or {}).get("policy_digest")
        if isinstance(value, str) and value:
            present.append(value)
        else:
            missing += 1
    excluded: dict[str, int] = {}
    if missing:
        excluded["policy_digest_missing"] = missing
    if len(set(present)) > 1:
        excluded["policy_digest_mixed"] = len(present)
    if present and missing == 0 and len(set(present)) == 1:
        return present[0], excluded
    return None, excluded


def _exit_with(exc: AgentEvalError) -> None:
    console.print(f"[red]error[/red] {exc.message}")
    raise typer.Exit(exc.exit_code) from exc


def _require_disagreement_for_cause(
    item: CalibrationItem, cause: str | None, pending_verdict: str | None = None
) -> None:
    """归因只能写在分歧上（Spec §26.8）。校验对象是**本次操作生效后**
    的 human_verdict（``pending_verdict`` = 同一命令里正在写入的 round 1 判定）：
    生效后仍未标注、或与 judge 一致 → 没有归因对象。两种拒绝都指名原因
    （exit 3，InvalidCallError 语义），不静默忽略——静默等于让归因分布悄悄说谎。"""
    if cause is None:
        return
    effective = pending_verdict if pending_verdict is not None else item.human_verdict
    if effective is None:
        raise InvalidCallError(
            f"item '{item.item_id}' 尚未标注 human_verdict——分歧还不存在，"
            "--cause 无归因对象（先标 round 1 verdict 再归因）"
        )
    if effective == item.judge_verdict:
        raise InvalidCallError(
            f"item '{item.item_id}' 人工判定与 judge 一致（{item.judge_verdict}）"
            "——一致项无归因对象，--cause 拒绝"
        )


def _agreement_table(title: str, rows) -> Table:
    table = Table(title=title)
    for col in (
        "Metric",
        "N",
        "Accuracy",
        "95% CI",
        "Precision",
        "Recall",
        "Kappa",
        "NearThr",
        "Thr",
    ):
        table.add_column(col)
    for row in rows:
        ci = (
            "-"
            if row.accuracy_ci95 is None
            else f"[{row.accuracy_ci95[0]:.2f}, {row.accuracy_ci95[1]:.2f}]"
        )
        table.add_row(
            row.metric,
            str(row.n),
            f"{row.accuracy:.3f}",
            ci,
            "-" if row.precision is None else f"{row.precision:.3f}",
            "-" if row.recall is None else f"{row.recall:.3f}",
            "-" if row.kappa is None else f"{row.kappa:.3f}",
            "-" if row.near_threshold_accuracy is None else f"{row.near_threshold_accuracy:.3f}",
            "-" if row.threshold is None else f"{row.threshold:g}",
        )
    return table


@app.command("create")
def create(
    source: str = typer.Option(..., "--source", help="run:<run_id> 或 production:<trace_id>"),
    target_n: int = typer.Option(50, "--n", min=1, help="目标样本量（按 metric 分层）"),
    seed: int = typer.Option(42, "--seed", help="抽样种子（同 seed 同样本）"),
    metric: str | None = typer.Option(None, "--metric", help="只抽该 metric"),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """从事实源抽样 judge 判定项，建校准集合。"""
    try:
        kind, sid = _parse_source(source)
        if kind == "run":
            meta, results = RunStore(data_dir / "runs").load_run(sid)
            items, excluded = collect_run_items(meta, results)
            judge_model = meta.judge_model
            # Spec §26.5：run 源的 set 天然单一口径，从 RunMetadata 落账两字段
            criteria_version = meta.criteria_version
            judge_digest = meta.judge_config_digest
        elif kind == "replay":
            replay = ReplayStore(data_dir / "state").load(sid)
            items, excluded = collect_replay_items(replay)
            # 重放的判定由本次判准产出，两个指纹直接取重放记录（不是源 run 的）
            judge_model = replay.judge_model
            criteria_version = replay.criteria_version
            judge_digest = replay.judge_config_digest
        else:
            evaluations = ProductionStore(data_dir).list_evaluations(sid)
            if not evaluations:
                raise InvalidCallError(f"trace '{sid}' 没有在线评测结果（先执行 evaluate）")
            items, excluded = collect_production_items(sid, evaluations)
            # 评测记录不含 judge model（policy 只存名字）——如实为 None，不猜
            judge_model = None
            # 生产评测记录不含判准版本——与 judge_model=None 同一先例：不猜；
            # policy_digest 则从各 evaluation 的 summary 收集（同构落账，缺失/异构 → None）
            criteria_version = None
            judge_digest, digest_excluded = _production_policy_digest(evaluations)
            for key, count in digest_excluded.items():
                excluded[key] = excluded.get(key, 0) + count
        if metric:
            items = [i for i in items if i.metric == metric]
        sampled = stratified_sample(items, target_n, seed)
        cal_set = CalibrationSet(
            cal_id=new_id("calset"),
            source_kind=kind,
            source_ids=[sid],
            seed=seed,
            requested_n=target_n,
            judge_model=judge_model,
            criteria_version=criteria_version,
            judge_config_digest=judge_digest,
            items=sampled,
            excluded=excluded,
        )
        path = _store(data_dir).save_set(cal_set)
    except AgentEvalError as exc:
        _exit_with(exc)
        return
    console.print(f"calibration set [bold]{cal_set.cal_id}[/bold] created: {path}")
    counts: dict[str, int] = {}
    for item in cal_set.items:
        counts[item.metric] = counts.get(item.metric, 0) + 1
    table = Table(title=f"样本 {len(cal_set.items)} 条（seed={seed}）")
    for col in ("Metric", "Items"):
        table.add_column(col)
    for name in sorted(counts):
        table.add_row(name, str(counts[name]))
    console.print(table)
    if excluded:
        console.print(
            f"[yellow]excluded[/yellow] {excluded}（skipped/error/unscored/口径不齐 不进样本）"
        )
    console.print("标注：calibrate label <cal-id> --item <item-id> --verdict pass|fail")
    console.print("或批量：calibrate import-labels <cal-id> labels.yaml")


@app.command("label")
def label(
    cal_id: str = typer.Argument(...),
    item: str = typer.Option(..., "--item", help="item id（calibrate show 可查）"),
    verdict: str = typer.Option(..., "--verdict", help="人工判定：pass|fail"),
    note: str = typer.Option("", "--note"),
    round_num: int = typer.Option(
        1,
        "--round",
        min=1,
        max=2,
        help="1 → human_verdict；2 → human_verdict_2（双盲第二标，互不覆盖）",
    ),
    rater: str = typer.Option("", "--rater", help="标注人 provenance"),
    cause: str | None = typer.Option(
        None, "--cause", help="分歧归因（三分法）：" + "/".join(DISAGREEMENT_CAUSES)
    ),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """标注单条 item（人工判定与 judge 判定同词汇表，Spec §26.2）。"""
    verdict_norm = verdict.strip().lower()
    if verdict_norm not in HUMAN_VERDICTS:
        console.print(f"[red]error[/red] --verdict 需为 {'/'.join(HUMAN_VERDICTS)}")
        raise typer.Exit(3)
    if cause is not None and cause not in DISAGREEMENT_CAUSES:
        console.print(f"[red]error[/red] --cause 需为 {'/'.join(DISAGREEMENT_CAUSES)}")
        raise typer.Exit(3)
    try:
        cal_set = _store(data_dir).load_set(cal_id)
        target = next((i for i in cal_set.items if i.item_id == item), None)
        if target is None:
            raise InvalidCallError(f"set {cal_id} 中不存在 item '{item}'")
        _require_disagreement_for_cause(
            target, cause, pending_verdict=verdict_norm if round_num == 1 else None
        )
        if round_num == 1:
            target.human_verdict = verdict_norm  # type: ignore[assignment]
            target.human_rater = rater
            # 归因与分歧同生共死（Spec §26.8）：改判致一致时旧归因随分歧一起消失；
            # 带 --cause 的改判已在上方被拒，走到这里 cause 必为 None。
            if verdict_norm == target.judge_verdict:
                target.disagreement_cause = None
        else:
            target.human_verdict_2 = verdict_norm  # type: ignore[assignment]
            target.human_rater_2 = rater
        if cause is not None:
            target.disagreement_cause = cause  # type: ignore[assignment]
        target.note = note
        _store(data_dir).save_set(cal_set)
    except AgentEvalError as exc:
        _exit_with(exc)
        return
    labeled = sum(1 for i in cal_set.items if i.human_verdict is not None)
    dual = sum(1 for i in cal_set.items if i.human_verdict_2 is not None)
    console.print(
        f"labeled {labeled}/{len(cal_set.items)}（{cal_id}，round {round_num}，dual {dual}）"
    )


@app.command("import-labels")
def import_labels(
    cal_id: str = typer.Argument(...),
    labels_file: Path = typer.Argument(
        ..., help="YAML：{labels: [{item, verdict, note, round?, rater?, cause?}]}"
    ),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """批量导入标注。全有或全无：任何未知 item / 非法字段都不落盘。"""
    try:
        data = yaml.safe_load(labels_file.read_text(encoding="utf-8"))
    except OSError as exc:
        console.print(f"[red]error[/red] 无法读取 labels 文件：{exc}")
        raise typer.Exit(3) from exc
    except yaml.YAMLError as exc:
        console.print(f"[red]error[/red] labels 文件不是合法 YAML：{exc}")
        raise typer.Exit(3) from exc
    entries = data.get("labels") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        console.print("[red]error[/red] labels 文件需为 {labels: [{item, verdict, note}]} 或裸列表")
        raise typer.Exit(3)
    try:
        cal_set = _store(data_dir).load_set(cal_id)
    except AgentEvalError as exc:
        _exit_with(exc)
        return
    by_id = {i.item_id: i for i in cal_set.items}
    problems: list[str] = []
    updates: list[tuple[CalibrationItem, str, str, int, str, str | None]] = []
    for entry in entries:
        payload = entry if isinstance(entry, dict) else {}
        item_id = str(payload.get("item", ""))
        verdict = str(payload.get("verdict", "")).strip().lower()
        target = by_id.get(item_id)
        round_num = payload.get("round", 1)
        rater = str(payload.get("rater", ""))
        cause = payload.get("cause")
        if target is None or verdict not in HUMAN_VERDICTS or round_num not in (1, 2):
            problems.append(item_id or "<empty>")
            continue
        if cause is not None and cause not in DISAGREEMENT_CAUSES:
            problems.append(f"{item_id}（非法 cause：{cause}）")
            continue
        try:
            _require_disagreement_for_cause(
                target, cause, pending_verdict=verdict if round_num == 1 else None
            )
        except InvalidCallError as exc:
            problems.append(f"{item_id}（{exc.message}）")
            continue
        updates.append((target, verdict, str(payload.get("note", "")), round_num, rater, cause))
    if problems:
        console.print(
            f"[red]error[/red] 未知 item / 非法 verdict / round / cause："
            f"{'; '.join(sorted(problems))}"
        )
        raise typer.Exit(3)
    for target, verdict, note, round_num, rater, cause in updates:
        if round_num == 1:
            target.human_verdict = verdict  # type: ignore[assignment]
            target.human_rater = rater
            # 与 label 同一不变量：改判致一致时旧归因随分歧一起消失（Spec §26.8）。
            if verdict == target.judge_verdict:
                target.disagreement_cause = None
        else:
            target.human_verdict_2 = verdict  # type: ignore[assignment]
            target.human_rater_2 = rater
        if cause is not None:
            target.disagreement_cause = cause  # type: ignore[assignment]
        target.note = note
    _store(data_dir).save_set(cal_set)
    labeled = sum(1 for i in cal_set.items if i.human_verdict is not None)
    console.print(f"imported {len(updates)} 条；labeled {labeled}/{len(cal_set.items)}（{cal_id}）")


@app.command("evaluate")
def evaluate(
    cal_id: str = typer.Argument(...),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """计算一致性快照（正类 = judge FAIL）并追加进集合历史。"""
    try:
        cal_set = _store(data_dir).load_set(cal_id)
        if not any(i.human_verdict is not None for i in cal_set.items):
            raise InvalidCallError(f"set {cal_id} 还没有任何人工标注（先 label / import-labels）")
        snapshot = build_snapshot(cal_set)
        cal_set.snapshots.append(snapshot)
        _store(data_dir).save_set(cal_set)
    except AgentEvalError as exc:
        _exit_with(exc)
        return
    console.print(
        f"snapshot [bold]{snapshot.snapshot_id}[/bold]"
        f"（labeled {snapshot.labeled}/{snapshot.total}，"
        f"judge_model={snapshot.judge_model or '-'}，"
        f"criteria_version={snapshot.criteria_version or '-'}，"
        f"digest={snapshot.judge_config_digest or '-'}，positive class=fail）"
    )
    rows = [snapshot.overall, *snapshot.per_metric]
    console.print(_agreement_table(f"Judge vs Human（{cal_id}）", rows))
    overall = snapshot.overall
    # 人人 κ 是天花板参照（Spec §26.8）：judge κ 显著低于人人 κ 才是
    # judge 的问题；人人 κ 本身低说明 rubric 边界模糊。没有双标数据时整行缺席。
    if overall.human_dual_n:
        kappa = "-" if overall.human_kappa is None else f"{overall.human_kappa:.3f}"
        console.print(
            f"ceiling: 人人 κ={kappa}（dual n={overall.human_dual_n}）——"
            "judge κ 显著低于人人 κ 才是 judge 的问题；人人 κ 本身低说明 rubric 边界模糊"
        )
    # 归因分布行：有分歧才有；未归因数 = total − sum(causes)。
    if overall.disagreement_total:
        attributed = sum(overall.disagreement_causes.values())
        parts = "，".join(
            f"{name}={count}" for name, count in sorted(overall.disagreement_causes.items())
        )
        unattributed = overall.disagreement_total - attributed
        detail = f"（{parts}，未归因 {unattributed}）" if parts else "（全部未归因）"
        console.print(f"disagreement: total={overall.disagreement_total}{detail}")
    if snapshot.labeled < snapshot.total:
        console.print(
            f"[yellow]partial[/yellow] 仅 {snapshot.labeled}/{snapshot.total} 已标注——"
            f"结论只覆盖已标注子集"
        )


@app.command("show")
def show(
    cal_id: str = typer.Argument(...),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """查看校准集合：出处、样本、标注进度与最近一次快照。"""
    try:
        cal_set = _store(data_dir).load_set(cal_id)
    except AgentEvalError as exc:
        _exit_with(exc)
        return
    labeled = sum(1 for i in cal_set.items if i.human_verdict is not None)
    sources = ",".join(cal_set.source_ids)
    console.print(
        f"[bold]{cal_set.cal_id}[/bold] source={cal_set.source_kind}:{sources} "
        f"seed={cal_set.seed} judge_model={cal_set.judge_model or '-'} "
        f"criteria_version={cal_set.criteria_version or '-'} "
        f"digest={cal_set.judge_config_digest or '-'} "
        f"labeled {labeled}/{len(cal_set.items)} snapshots={len(cal_set.snapshots)}"
    )
    if cal_set.excluded:
        console.print(f"[yellow]excluded at sampling[/yellow] {cal_set.excluded}")
    table = Table(title="Items")
    for col in ("Item", "Metric", "Case", "Iter", "Score", "Thr", "Judge", "Human", "Near"):
        table.add_column(col)
    for i in cal_set.items:
        table.add_row(
            i.item_id,
            i.metric,
            i.case_id,
            "-" if i.iteration is None else str(i.iteration),
            f"{i.score:.3f}",
            f"{i.threshold:g}",
            i.judge_verdict,
            i.human_verdict or "-",
            "Y" if i.near_threshold else "",
        )
    console.print(table)
    if cal_set.snapshots:
        latest = cal_set.snapshots[-1]
        console.print(
            _agreement_table(
                f"Latest snapshot {latest.snapshot_id}", [latest.overall, *latest.per_metric]
            )
        )


@app.command("list")
def list_sets(
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """列出全部校准集合。"""
    sets = _store(data_dir).list_sets()
    if not sets:
        console.print("no calibration sets")
        return
    table = Table(title="Calibration Sets")
    for col in ("Cal ID", "Source", "Criteria", "Digest", "Labeled", "Snapshots", "Created"):
        table.add_column(col)
    for cal_set in sets:
        labeled = sum(1 for i in cal_set.items if i.human_verdict is not None)
        table.add_row(
            cal_set.cal_id,
            f"{cal_set.source_kind}:{','.join(cal_set.source_ids)}",
            cal_set.criteria_version or "-",
            cal_set.judge_config_digest or "-",
            f"{labeled}/{len(cal_set.items)}",
            str(len(cal_set.snapshots)),
            cal_set.created_at.isoformat(timespec="seconds"),
        )
    console.print(table)


@app.command("plan")
def plan(
    precision: float = typer.Option(0.05, "--precision", help="CI 半宽上限（如 0.05 = ±5pp）"),
    confidence: float = typer.Option(0.95, "--confidence"),
    rate: float = typer.Option(0.5, "--p", help="预期一致率；0.5 为最坏情形上界"),
) -> None:
    """按 CI 精度反推需要标注的样本量（标注是人力成本，先规划再开标）。"""
    required_n = sample_size_for_precision(precision, rate=rate, confidence=confidence)
    if required_n is None:
        console.print("[red]error[/red] --precision 需为正，--p/--confidence 需在 (0,1) 内")
        raise typer.Exit(3)
    console.print(
        f"precision ±{precision:.0%} @ {confidence:.0%} 置信"
        f"（p={rate:g}）需要标注 [bold]{required_n}[/bold] 条 judge 判定"
    )


async def _evaluate_pairs_with_both(
    pairs: list[EvalPair],
    policy_a: EvalPolicy,
    policy_b: EvalPolicy,
    adapter: Any,
) -> tuple[list[dict], list[dict]]:
    """同一批 pair 分别用两份 policy 各评一遍（对齐比较的前提是同一评测对象集）。"""

    rows_a = await evaluate_rows(pairs, policy_a, adapter)
    rows_b = await evaluate_rows(pairs, policy_b, adapter)
    return rows_a, rows_b


@app.command("policy-compare")
def policy_compare(
    trace: str = typer.Option(..., "--trace", help="production trace id"),
    policy_a: str = typer.Option(..., "--policy-a", help="基线 policy id（旧判准）"),
    policy_b: str = typer.Option(..., "--policy-b", help="候选 policy id（新判准）"),
    root: Path = typer.Option(EVALS_ROOT, "--root", help="evals 根目录（eval-policies/ 所在）"),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """judge 版本回归对比（Spec §26.9）。

    同一批提取 pair 用两份 policy 各评一遍，按 (case_id, metric) 对齐；
    policy-a 基线视角：b 由 pass 转 fail = regression、由 fail 转 pass =
    improvement、其余 same。结果只打印不落盘——历史留痕由调用方截图/重跑获得。
    """
    try:
        policies = {p.id: p for p in load_eval_policies(root)}
        missing = [pid for pid in (policy_a, policy_b) if pid not in policies]
        if missing:
            raise InvalidCallError(
                f"eval policy 不存在：{'、'.join(missing)}（--root 下 eval-policies/ 未找到）"
            )
        pa, pb = policies[policy_a], policies[policy_b]
        store = ProductionStore(data_dir)
        meta = store.get_meta(trace)
        if meta is None:
            raise InvalidCallError(f"production trace 不存在：{trace}")
        pairs: list[EvalPair] = []
        unextractable: list[str] = []
        for case_id, entry in (meta.get("cases") or {}).items():
            pair = extract_pair(case_id, entry, store.load_events(trace, case_id))
            if pair is None:
                # 观测不足 ≠ 编造：如实计数，与 §61 提取语义一致
                unextractable.append(case_id)
            else:
                pairs.append(pair)
        rows_a, rows_b = asyncio.run(
            _evaluate_pairs_with_both(pairs, pa, pb, DeepEvalCapabilityAdapter())
        )
        comparison = align_policy_rows(rows_a, rows_b)
        overall = comparison["overall"]
        if overall["n"] == 0:
            reasons = "，".join(f"{k}={v}" for k, v in sorted(comparison["excluded"].items()))
            if not reasons:
                reasons = "没有提取出可评测对" if not pairs else "全部对被剔除"
            raise InvalidCallError(
                f"policy-compare 无可比判定（{reasons}；unextractable={len(unextractable)}）"
                "——典型原因：DeepEval 缺失导致双侧全 skipped，或事件提取不出评测对"
            )
    except AgentEvalError as exc:
        _exit_with(exc)
        return
    console.print(
        f"policy-compare trace [bold]{trace}[/bold]："
        f"a=[bold]{pa.id}[/bold]（digest {policy_digest(pa)}） → "
        f"b=[bold]{pb.id}[/bold]（digest {policy_digest(pb)}）"
    )
    if unextractable:
        console.print(
            f"[yellow]unextractable[/yellow] {len(unextractable)} case（提取不出评测对，不进比对）"
        )
    delta_overall = comparison["mean_score_delta_overall"]
    table = Table(title=f"判定分布（a={pa.id} 基线视角，n={overall['n']}）")
    for col in ("Metric", "N", "Improvement", "Regression", "Same", "ΔScore(b−a)"):
        table.add_column(col)
    rows = [("overall", overall, delta_overall)]
    rows += [
        (metric, counts, comparison["mean_score_delta"].get(metric))
        for metric, counts in comparison["per_metric"].items()
    ]
    for name, counts, delta in rows:
        table.add_row(
            name,
            str(counts["n"]),
            str(counts["improvement"]),
            str(counts["regression"]),
            str(counts["same"]),
            "-" if delta is None else f"{delta:+.4f}",
        )
    console.print(table)
    if comparison["excluded"]:
        console.print(
            f"[yellow]excluded[/yellow] {comparison['excluded']}"
            "（skipped/error/单侧无 metric 不进判定分母）"
        )
    console.print("结果未落盘（历史留痕由调用方截图/重跑获得）")


@app.command("replay-judge")
def replay_judge(
    run_id: str = typer.Option(
        ..., "--run", help="源 run（需有 case_runs 与 traces/*.events.jsonl）"
    ),
    profile: str = typer.Option("chatbot-judge", "--profile", help="从该 profile 取语义指标"),
    metric: list[str] = typer.Option(None, "--metric", help="只重放指定 metric（可重复）"),
    dataset_ref: str | None = typer.Option(
        None,
        "--dataset-ref",
        help="case 定义版本（如 chatbot-core@1.2.0）；缺省用源 run 的版本，缺失则报错",
    ),
    model: str | None = typer.Option(None, "--model", help="judge 模型名；缺省读 OPENAI_MODEL"),
    base_url: str | None = typer.Option(
        None, "--base-url", help="OpenAI 兼容端点；缺省读 OPENAI_BASE_URL"
    ),
    api_key_env: str = typer.Option(
        "OPENAI_API_KEY", "--api-key-env", help="key 从该环境变量读；不接受明文参数"
    ),
    limit: int | None = typer.Option(None, "--limit", min=1, help="只重放前 N 个 case_run"),
    concurrency: int | None = typer.Option(None, "--concurrency", min=1),
    timeout_s: float = typer.Option(120.0, "--timeout", min=1.0, help="单次判定超时（秒）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只报规模，不调用模型"),
    root: Path = typer.Option(EVALS_ROOT, "--root"),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """Spec §28：对已存 trace 换判准重判，不重跑 agent。

    产出落到 ``state/judge_replays/<replay_id>.json``，再用
    ``calibrate create --source replay:<replay_id>`` 抽样标注。
    """
    try:
        store = RunStore(data_dir / "runs")
        meta, results = store.load_run(run_id)
        metric_profile = load_profile(root, profile)
        specs = judge_specs(metric_profile)
        if metric:
            wanted = set(metric)
            specs = [spec for spec in specs if spec.id in wanted]
        if not specs:
            raise InvalidCallError(f"profile '{profile}' 里没有匹配的语义指标")
        info, cases = load_dataset(root, dataset_ref or f"{meta.dataset_id}@{meta.dataset_version}")
        case_map = {case.id: case for case in cases}
        used_version = info.version
        selected = results[:limit] if limit is not None else list(results)
    except AgentEvalError as exc:
        _exit_with(exc)
        return

    with_trace = sum(
        1
        for result in selected
        if store.load_events(run_id, f"{result.case_id}.iter{result.iteration}")
    )
    mismatch = used_version != meta.dataset_version
    console.print(
        f"run={run_id} case_runs={len(selected)} 有 trace={with_trace} "
        f"metrics={len(specs)} 预计判定={with_trace * len(specs)}"
    )
    if mismatch:
        console.print(
            f"[yellow]warn[/yellow] case 定义版本不一致：源 run={meta.dataset_version}，"
            f"本次使用={used_version}——重判结论按「当前题面」记录，不能当同一道题的历史对比"
        )
    if dry_run:
        console.print("[dim]--dry-run：不调用模型[/dim]")
        return

    endpoint = base_url or os.environ.get("OPENAI_BASE_URL")
    api_key = os.environ.get(api_key_env)
    if not endpoint or not api_key:
        console.print(
            f"[red]error[/red] judge 凭据缺失：需要环境变量 {api_key_env} 与 OPENAI_BASE_URL"
            "（或用 --base-url）；凭据不接受明文命令行参数"
        )
        raise typer.Exit(3)
    os.environ.setdefault("OPENAI_BASE_URL", endpoint)

    judge_model = model or os.environ.get("OPENAI_MODEL")
    replay = asyncio.run(
        replay_run(
            store,
            meta,
            selected,
            case_map,
            specs,
            judge_model=judge_model,
            judge_endpoint=endpoint,
            concurrency=concurrency or metric_profile.judge_concurrency,
            timeout_s=timeout_s,
            dataset_version=used_version,
            dataset_mismatch=mismatch,
        )
    )
    path = ReplayStore(data_dir / "state").save(replay)
    summary = summarize_replay(replay)
    console.print(f"judge replay [bold]{replay.replay_id}[/bold] → {path}")
    console.print(
        f"total={summary['total']} pass={summary['pass']} fail={summary['fail']} "
        f"skipped={summary['skipped']} error={summary['error']} "
        f"skipped_reasons={summary['skipped_reasons']}"
    )
    if summary["fail"] == 0:
        console.print(
            "[yellow]warn[/yellow] 没有 fail 判定：校准的正类是 judge FAIL，"
            "这批判定只能验证 precision 方向，算不出 recall"
        )
    console.print(f"下一步：agent-eval calibrate create --source replay:{replay.replay_id} --n 40")
