"""`storage gc` 测试（Spec §29.2）：只回收 workspace 草稿，且有边界。

四条断言各自对应一条安全约束：

1. **范围**：只删 ``artifacts/<case>/iter<N>/workspace``，已索引的产物与
   ``run.json`` 必须还在（否则 gc 会把"现场可复原"删成"现场消失"）；
2. **并发**：``queued`` / ``running`` 与 ``run.json`` 不可判定的 run 一律跳过——
   猜错的代价是删掉一个正在写的工作区；
3. **边界**：解析后跑到 runs 根之外的路径不删（回收是删除操作，不能只看字符串前缀）；
4. **可预演**：缺省 dry-run，``--apply`` 才落盘；重复执行幂等。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_eval.cli.app import app
from agent_eval.cli.commands import storage_cmd
from agent_eval.models.run import RunMetadata, RunStatus
from agent_eval.storage import gc as gc_mod
from agent_eval.storage.gc import GcResult, apply_gc, is_within, scan_workspaces

cli = CliRunner()


def _make_run(
    data_root: Path,
    run_id: str,
    *,
    status: RunStatus = RunStatus.completed,
    meta: bool = True,
) -> Path:
    run_dir = data_root / "runs" / run_id
    iter_dir = run_dir / "artifacts" / "case.one" / "iter1"
    (iter_dir / "workspace" / "node_modules" / "pkg").mkdir(parents=True)
    (iter_dir / "workspace" / "node_modules" / "pkg" / "big.bin").write_bytes(b"x" * 1024)
    (iter_dir / "artifacts").mkdir()
    (iter_dir / "artifacts" / "files.changes.txt").write_bytes(b"changes")
    if meta:
        payload = RunMetadata(
            run_id=run_id,
            benchmark_id="bench",
            dataset_id="dataset",
            dataset_version="1.0.0",
            dataset_hash="hash",
            profile="default",
            status=status,
        )
        (run_dir / "run.json").write_text(payload.model_dump_json(indent=2), encoding="utf-8")
    return run_dir


class TestGcScan:
    def test_finds_only_workspace_drafts(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "run_done")
        plan = scan_workspaces(tmp_path / "runs")
        assert [item.run_id for item in plan.targets] == ["run_done"]
        target = plan.targets[0]
        assert target.path.name == "workspace"
        assert target.files == 1
        assert target.bytes == 1024
        assert plan.total_files == 1

    def test_active_runs_are_skipped_with_a_reason(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "run_live", status=RunStatus.running)
        plan = scan_workspaces(tmp_path / "runs")
        assert plan.targets == []
        assert plan.skipped == [{"run_id": "run_live", "reason": "status=running"}]

    def test_runs_without_readable_meta_are_skipped(self, tmp_path: Path) -> None:
        """不可判定 ≠ 已结束：猜错会删掉一个正在写的工作区。"""
        _make_run(tmp_path, "run_orphan", meta=False)
        plan = scan_workspaces(tmp_path / "runs")
        assert plan.targets == []
        assert plan.skipped == [
            {"run_id": "run_orphan", "reason": "run.json missing or unreadable"}
        ]

    def test_corrupt_meta_is_skipped_not_deleted(self, tmp_path: Path) -> None:
        run_dir = _make_run(tmp_path, "run_corrupt")
        (run_dir / "run.json").write_text("{not json", encoding="utf-8")
        plan = scan_workspaces(tmp_path / "runs")
        assert plan.targets == []
        assert plan.skipped[0]["run_id"] == "run_corrupt"

    def test_missing_runs_root_is_empty_not_an_error(self, tmp_path: Path) -> None:
        plan = scan_workspaces(tmp_path / "nope")
        assert plan.targets == [] and plan.skipped == []


class TestGcBoundary:
    def test_is_within_accepts_children_and_rejects_siblings(self, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        child = root / "run_a" / "artifacts"
        child.mkdir(parents=True)
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        assert is_within(child, root) is True
        assert is_within(outside, root) is False
        assert is_within(root, root) is False  # 根本身不算"之内"


class TestGcApply:
    def test_apply_removes_workspace_but_keeps_artifacts(self, tmp_path: Path) -> None:
        run_dir = _make_run(tmp_path, "run_done")
        plan = scan_workspaces(tmp_path / "runs")
        result = apply_gc(plan)

        assert result.failures == []
        assert result.freed_bytes == 1024
        assert not (run_dir / "artifacts" / "case.one" / "iter1" / "workspace").exists()
        assert (
            run_dir / "artifacts" / "case.one" / "iter1" / "artifacts" / "files.changes.txt"
        ).is_file()
        assert (run_dir / "run.json").is_file()

    def test_second_apply_is_idempotent(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "run_done")
        apply_gc(scan_workspaces(tmp_path / "runs"))
        again = scan_workspaces(tmp_path / "runs")
        assert again.targets == []
        assert apply_gc(again).freed_bytes == 0

    def test_apply_reports_failures_without_stopping(self, tmp_path: Path, monkeypatch) -> None:
        _make_run(tmp_path, "run_a")
        _make_run(tmp_path, "run_b")
        plan = scan_workspaces(tmp_path / "runs")
        target = plan.targets[0]

        real_remove = gc_mod.remove_tree

        def _flaky(path: Path) -> None:
            if path == target.path:
                raise OSError("locked by node.exe")
            real_remove(path)

        monkeypatch.setattr("agent_eval.storage.gc.remove_tree", _flaky)
        result = apply_gc(plan)

        assert len(result.removed) == 1
        assert len(result.failures) == 1 and "locked by node.exe" in result.failures[0]


class TestGcCli:
    def test_default_is_dry_run(self, tmp_path: Path) -> None:
        run_dir = _make_run(tmp_path, "run_done")
        result = cli.invoke(app, ["storage", "gc", "--data-dir", str(tmp_path)])
        assert result.exit_code == 0
        assert "dry-run" in result.output
        assert (run_dir / "artifacts" / "case.one" / "iter1" / "workspace").is_dir()

    def test_apply_reclaims_and_reports(self, tmp_path: Path) -> None:
        run_dir = _make_run(tmp_path, "run_done")
        result = cli.invoke(app, ["storage", "gc", "--data-dir", str(tmp_path), "--apply"])
        assert result.exit_code == 0
        assert "reclaimed" in result.output
        assert not (run_dir / "artifacts" / "case.one" / "iter1" / "workspace").exists()

    def test_json_output_is_machine_readable(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "run_done")
        result = cli.invoke(
            app, ["storage", "gc", "--data-dir", str(tmp_path), "--json", "--apply"]
        )
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["totals"]["workspaces"] == 1
        assert payload["apply"]["freed_bytes"] == 1024
        assert payload["apply"]["removed"][0]["run_id"] == "run_done"

    def test_nothing_to_reclaim(self, tmp_path: Path) -> None:
        (tmp_path / "runs").mkdir()
        result = cli.invoke(app, ["storage", "gc", "--data-dir", str(tmp_path)])
        assert result.exit_code == 0
        assert "nothing to reclaim" in result.output

    def test_delete_failure_exits_2(self, tmp_path: Path, monkeypatch) -> None:
        _make_run(tmp_path, "run_done")
        monkeypatch.setattr(
            storage_cmd,
            "apply_gc",
            lambda plan: GcResult(failures=["workspace not fully removed: locked"]),
        )
        result = cli.invoke(app, ["storage", "gc", "--data-dir", str(tmp_path), "--apply"])
        assert result.exit_code == 2
        assert "delete failed" in result.output


@pytest.mark.parametrize("status", ["queued", "running"])
def test_active_status_strings_match_the_model(tmp_path: Path, status: str) -> None:
    """扫描按 run.json 的字符串判断，枚举值漂移会让并发保护静默失效。"""
    _make_run(tmp_path, "run_live", status=RunStatus(status))
    assert scan_workspaces(tmp_path / "runs").targets == []
