"""storage 命令族：DuckDB 派生层的重建与查看（Spec §1.3，PRD §79）。

派生层永远是"可重建"的：``rebuild`` 只读取 evals/ 与 .agent-eval/runs/，
删表重建不会丢失任何事实数据。
"""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.table import Table

from agent_eval.cli.commands import DATA_ROOT, EVALS_ROOT, console
from agent_eval.errors import EXIT_INFRA, AgentEvalError
from agent_eval.storage.analytics import Analytics
from agent_eval.storage.gc import apply_gc, scan_workspaces
from agent_eval.storage.schema import apply_documents, scan_documents

app = typer.Typer(help="DuckDB 派生层操作（Spec §1.3）", no_args_is_help=True)


def _open(data_dir: Path) -> Analytics:
    return Analytics(data_dir / "analytics.duckdb")


@app.command("rebuild")
def storage_rebuild(
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
    evals_root: Path = typer.Option(EVALS_ROOT, "--root"),
) -> None:
    """从事实层（evals/ + runs/*）重建全部派生表。"""
    with _open(data_dir) as analytics:
        try:
            counts = analytics.rebuild(data_dir / "runs", evals_root)
        except AgentEvalError as exc:
            console.print(f"[red]error[/red] {exc.message}")
            raise typer.Exit(exc.exit_code) from exc
    table = Table(title="Rebuilt Tables")
    for col in ("Table", "Rows"):
        table.add_column(col)
    for name, value in counts.items():
        table.add_row(name, str(value))
    console.print(table)


@app.command("status")
def storage_status(data_dir: Path = typer.Option(DATA_ROOT, "--data-dir")) -> None:
    """查看当前投影行数（不重建）。"""
    with _open(data_dir) as analytics:
        counts = analytics.counts()
    table = Table(title=f"Analytics · {data_dir / 'analytics.duckdb'}")
    for col in ("Table", "Rows"):
        table.add_column(col)
    for name, value in counts.items():
        table.add_row(name, str(value))
    console.print(table)


@app.command("flaky")
def storage_flaky(
    limit: int = typer.Option(50, "--limit"),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """PRD §32 Flaky Detection：同一 run 内 PASS/FAIL 混合的 case。"""
    with _open(data_dir) as analytics:
        rows = analytics.flaky_cases(limit)
    if not rows:
        console.print("[green]no flaky cases in projection[/green]")
        return
    table = Table(title="Flaky Cases")
    for col in ("Run", "Case", "Iterations", "Passes", "Fails", "Errors"):
        table.add_column(col)
    for row in rows:
        table.add_row(
            row["run_id"],
            row["case_id"],
            str(row["iterations"]),
            str(row["passes"]),
            str(row["fails"]),
            str(row["errors"]),
        )
    console.print(table)


@app.command("runs")
def storage_runs(
    benchmark: str | None = typer.Option(None, "--benchmark"),
    dataset_version: str | None = typer.Option(None, "--dataset-version"),
    limit: int = typer.Option(50, "--limit"),
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
) -> None:
    """投影态 run 列表（PRD §81）。"""
    with _open(data_dir) as analytics:
        rows = analytics.list_runs(benchmark, dataset_version, limit)
    table = Table(title="Runs (projected)")
    for col in ("Run", "Benchmark", "Dataset", "Status", "Verdict", "Cases", "Tokens"):
        table.add_column(col)
    for row in rows:
        table.add_row(
            row["run_id"],
            row["benchmark_id"],
            f"{row['dataset_id']}@{row['dataset_version']}",
            row["status"],
            row["verdict"] or "-",
            f"{row['passed_cases']}/{row['total_cases']}",
            str(row["total_tokens"]),
        )
    console.print(table)


def _fmt_mb(value: int) -> str:
    return f"{value / (1024 * 1024):.1f} MB"


@app.command("gc")
def storage_gc(
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
    apply: bool = typer.Option(False, "--apply", help="真正删除；缺省只扫描（dry-run）"),
    as_json: bool = typer.Option(False, "--json", help="输出机读 JSON"),
) -> None:
    """回收残留的 iteration workspace（Spec §29.2）。

    只删 ``runs/*/artifacts/*/iter*/workspace``（fixture 的一次性草稿）；
    ``run.json`` / ``case_runs`` / ``traces`` / 已索引产物一律不动。运行中的
    run 与不可判定的 run 跳过并说明原因。缺省 dry-run；有删除失败时 exit 2。
    """
    runs_root = data_dir / "runs"
    plan = scan_workspaces(runs_root)
    result = apply_gc(plan) if apply else None

    if as_json:
        payload = plan.as_dict()
        if result is not None:
            payload["apply"] = result.as_dict()
        console.print_json(json.dumps(payload, ensure_ascii=False))
    elif not plan.targets and not plan.skipped:
        console.print("[green]nothing to reclaim[/green]")
    else:
        if plan.targets:
            table = Table(title=f"Workspace GC · {runs_root}")
            for col in ("Run", "Workspace", "Files", "Size"):
                table.add_column(col)
            for target in plan.targets:
                table.add_row(
                    target.run_id,
                    target.path.relative_to(runs_root / target.run_id).as_posix(),
                    str(target.files),
                    _fmt_mb(target.bytes),
                )
            console.print(table)
        for item in plan.skipped:
            console.print(f"[yellow]skipped[/yellow] {item['run_id']}: {item['reason']}")
        if result is None:
            console.print(
                f"[yellow]dry-run[/yellow] {len(plan.targets)} workspace(s), "
                f"{_fmt_mb(plan.total_bytes)} reclaimable；加 --apply 执行"
            )
        else:
            console.print(
                f"[green]reclaimed[/green] {len(result.removed)} workspace(s), "
                f"{_fmt_mb(result.freed_bytes)} freed"
            )
    if result is not None and result.failures:
        for failure in result.failures:
            console.print(f"[red]delete failed[/red] {failure}")
        raise typer.Exit(EXIT_INFRA)


@app.command("migrate")
def storage_migrate(
    data_dir: Path = typer.Option(DATA_ROOT, "--data-dir"),
    apply: bool = typer.Option(False, "--apply", help="真正写回；缺省只扫描（dry-run）"),
    as_json: bool = typer.Option(False, "--json", help="输出机读 JSON"),
) -> None:
    """给旧 run 文档补上 schema 版本（Spec §30）。

    只把缺失的 ``schema_version`` 显式写回，不改任何内容；未来版本的文件本机读不了，
    如实列出并以 exit 2 结束。缺省 dry-run。
    """
    runs_root = data_dir / "runs"
    scan = scan_documents(runs_root)
    result = apply_documents(scan) if apply else None

    if as_json:
        payload = scan.as_dict()
        if result is not None:
            payload["apply"] = result.as_dict()
        console.print_json(json.dumps(payload, ensure_ascii=False))
    else:
        if scan.pending:
            table = Table(title=f"Schema Migrate · {runs_root}")
            for col in ("File", "Kind"):
                table.add_column(col)
            for document in scan.pending[:20]:
                table.add_row(document.path.as_posix(), document.kind)
            console.print(table)
            if len(scan.pending) > 20:
                console.print(f"[yellow]… 另有 {len(scan.pending) - 20} 个文件未列出[/yellow]")
        for path, reason in scan.invalid:
            console.print(f"[red]unreadable[/red] {path.as_posix()}: {reason}")
        runs_pending = sum(1 for document in scan.pending if document.kind == "run")
        case_pending = len(scan.pending) - runs_pending
        if result is None:
            console.print(
                f"[yellow]dry-run[/yellow] {len(scan.pending)} file(s) need a version stamp"
                f"（{runs_pending} run / {case_pending} case_run），"
                f"{scan.ok} already current；加 --apply 写回"
            )
        else:
            console.print(
                f"[green]stamped[/green] {result.stamped} file(s)，{scan.ok} already current"
            )
        for failure in result.failures if result is not None else []:
            console.print(f"[red]stamp failed[/red] {failure}")

    if scan.invalid or (result is not None and result.failures):
        raise typer.Exit(EXIT_INFRA)
