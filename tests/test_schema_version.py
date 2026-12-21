"""落盘 schema 版本测试（Spec §30）。

四条契约各有一组断言：

1. **缺版本 = v1**：旧文件必须仍能读，且读出来带显式版本；
2. **未来版本拒读**：比本机新的文档抛 `InvalidCallError`，不允许静默按默认值误读；
3. **迁移是逐级纯函数**：`MIGRATIONS` 缺步要指名道姓，链式升级不修改入参；
4. **migrate 命令只补版本**：dry-run 不落盘、apply 幂等、坏文件 exit 2。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_eval.cli.app import app
from agent_eval.errors import InvalidCallError
from agent_eval.models.results import CaseRunResult
from agent_eval.models.run import RunMetadata
from agent_eval.storage import schema as schema_mod
from agent_eval.storage.run_store import RunStore

cli = CliRunner()


def _run_payload(run_id: str = "run_schema") -> dict:
    meta = RunMetadata(
        run_id=run_id,
        benchmark_id="bench",
        dataset_id="dataset",
        dataset_version="1.0.0",
        dataset_hash="hash",
        profile="default",
    )
    payload = meta.model_dump(mode="json")
    payload.pop("schema_version")
    return payload


def _case_payload(run_id: str = "run_schema") -> dict:
    result = CaseRunResult(
        id="cr_schema", run_id=run_id, case_id="case.one", case_version=1, iteration=1
    )
    payload = result.model_dump(mode="json")
    payload.pop("schema_version")
    return payload


def _write_run(data_root: Path, *, run: dict | None = None, case: dict | None = None) -> Path:
    run_dir = data_root / "runs" / "run_schema"
    (run_dir / "case_runs").mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps(run or _run_payload()), encoding="utf-8")
    if case is not None:
        (run_dir / "case_runs" / "case.one.iter1.json").write_text(
            json.dumps(case), encoding="utf-8"
        )
    return run_dir


class TestUpgrade:
    def test_missing_version_is_v1(self) -> None:
        payload = _run_payload()
        upgraded = schema_mod.upgrade("run", payload)
        assert upgraded["schema_version"] == 1
        assert "schema_version" not in payload  # 入参不被修改

    def test_newer_document_is_rejected(self) -> None:
        payload = {**_run_payload(), "schema_version": 2}
        with pytest.raises(InvalidCallError) as excinfo:
            schema_mod.upgrade("run", payload)
        assert "请升级" in excinfo.value.message
        assert "v2" in excinfo.value.message and "v1" in excinfo.value.message

    @pytest.mark.parametrize("version", [0, -1, "1", True])
    def test_invalid_version_is_rejected(self, version: object) -> None:
        payload = {**_run_payload(), "schema_version": version}
        with pytest.raises(InvalidCallError):
            schema_mod.upgrade("run", payload)

    def test_migration_chain_runs_step_by_step(self, monkeypatch) -> None:
        monkeypatch.setitem(schema_mod.CURRENT, "run", 2)
        monkeypatch.setitem(
            schema_mod.MIGRATIONS["run"],
            1,
            lambda payload: {**payload, "migrated_from": 1},
        )
        upgraded = schema_mod.upgrade("run", _run_payload())
        assert upgraded["schema_version"] == 2
        assert upgraded["migrated_from"] == 1

    def test_missing_migration_step_is_named(self, monkeypatch) -> None:
        monkeypatch.setitem(schema_mod.CURRENT, "run", 3)
        with pytest.raises(InvalidCallError) as excinfo:
            schema_mod.upgrade("run", _run_payload())
        assert "v1→v2" in excinfo.value.message

    def test_unknown_kind_is_rejected(self) -> None:
        with pytest.raises(InvalidCallError):
            schema_mod.upgrade("not_a_document", {})

    def test_non_object_payload_is_rejected(self) -> None:
        with pytest.raises(InvalidCallError) as excinfo:
            schema_mod.upgrade("run", ["not", "an", "object"])
        assert "JSON 对象" in excinfo.value.message


class TestStoreReads:
    def test_legacy_run_documents_still_load(self, tmp_path: Path) -> None:
        _write_run(tmp_path, case=_case_payload())
        meta, results = RunStore(tmp_path / "runs").load_run("run_schema")
        assert meta.schema_version == 1
        assert [item.schema_version for item in results] == [1]

    def test_newer_run_document_is_rejected_on_load(self, tmp_path: Path) -> None:
        _write_run(tmp_path, run={**_run_payload(), "schema_version": 9})
        with pytest.raises(InvalidCallError):
            RunStore(tmp_path / "runs").load_run("run_schema")

    def test_newer_run_document_is_rejected_by_listing(self, tmp_path: Path) -> None:
        """未来版本不能像撕裂写一样被静默跳过——那会让 run 凭空消失。"""
        _write_run(tmp_path, run={**_run_payload(), "schema_version": 9})
        with pytest.raises(InvalidCallError):
            RunStore(tmp_path / "runs").list_runs()

    def test_corrupt_run_json_is_still_skipped(self, tmp_path: Path) -> None:
        run_dir = _write_run(tmp_path)
        (run_dir / "run.json").write_text("{not json", encoding="utf-8")
        assert RunStore(tmp_path / "runs").list_runs() == []

    def test_non_object_document_is_rejected_on_load(self, tmp_path: Path) -> None:
        run_dir = _write_run(tmp_path)
        (run_dir / "run.json").write_text("[]", encoding="utf-8")
        with pytest.raises(InvalidCallError) as excinfo:
            RunStore(tmp_path / "runs").load_run("run_schema")
        assert "JSON 对象" in excinfo.value.message

    def test_non_object_document_is_skipped_by_listing(self, tmp_path: Path) -> None:
        """非对象根属于坏文档，与撕裂写同处置；不能退化成 AttributeError。"""
        run_dir = _write_run(tmp_path)
        (run_dir / "run.json").write_text("[]", encoding="utf-8")
        assert RunStore(tmp_path / "runs").list_runs() == []


class TestMigrateCli:
    def test_dry_run_reports_without_writing(self, tmp_path: Path) -> None:
        run_dir = _write_run(tmp_path, case=_case_payload())
        result = cli.invoke(app, ["storage", "migrate", "--data-dir", str(tmp_path)])
        assert result.exit_code == 0
        assert "dry-run" in result.output
        assert "schema_version" not in (run_dir / "run.json").read_text(encoding="utf-8")
        assert "schema_version" not in (run_dir / "case_runs" / "case.one.iter1.json").read_text(
            encoding="utf-8"
        )

    def test_apply_stamps_and_is_idempotent(self, tmp_path: Path) -> None:
        run_dir = _write_run(tmp_path, case=_case_payload())
        first = cli.invoke(app, ["storage", "migrate", "--data-dir", str(tmp_path), "--apply"])
        assert first.exit_code == 0
        assert "stamped" in first.output
        run_payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        assert run_payload["schema_version"] == 1
        assert run_payload["run_id"] == "run_schema"  # 内容不变，只补版本

        second = cli.invoke(app, ["storage", "migrate", "--data-dir", str(tmp_path), "--apply"])
        assert second.exit_code == 0
        assert "stamped 0" in second.output

    def test_future_document_exits_2_and_is_left_alone(self, tmp_path: Path) -> None:
        run_dir = _write_run(tmp_path, run={**_run_payload(), "schema_version": 9})
        result = cli.invoke(app, ["storage", "migrate", "--data-dir", str(tmp_path), "--apply"])
        assert result.exit_code == 2
        assert "unreadable" in result.output
        assert json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["schema_version"] == 9

    def test_json_output(self, tmp_path: Path) -> None:
        _write_run(tmp_path, case=_case_payload())
        result = cli.invoke(
            app, ["storage", "migrate", "--data-dir", str(tmp_path), "--json", "--apply"]
        )
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["ok"] == 0
        assert len(payload["pending"]) == 2
        assert payload["apply"]["stamped"] == 2

    def test_non_object_document_is_reported_not_raised(self, tmp_path: Path) -> None:
        run_dir = _write_run(tmp_path)
        (run_dir / "run.json").write_text("[]", encoding="utf-8")
        result = cli.invoke(app, ["storage", "migrate", "--data-dir", str(tmp_path), "--apply"])
        assert result.exit_code == 2
        assert "unreadable" in result.output
        assert (run_dir / "run.json").read_text(encoding="utf-8") == "[]"

    def test_document_outside_runs_root_is_never_written(self, tmp_path: Path, monkeypatch) -> None:
        outside = tmp_path.parent / f"{tmp_path.name}-outside" / "run.json"
        outside.parent.mkdir()
        outside.write_text(json.dumps(_run_payload()), encoding="utf-8")
        monkeypatch.setattr(
            schema_mod,
            "iter_documents",
            lambda _root: iter([schema_mod.Document(path=outside, kind="run")]),
        )
        scan = schema_mod.scan_documents(tmp_path / "runs")
        assert len(scan.invalid) == 1
        assert "outside runs root" in scan.invalid[0][1]
        result = schema_mod.apply_documents(scan)
        assert result.stamped == 0
        assert "schema_version" not in outside.read_text(encoding="utf-8")
