"""Runner-side helpers: the four switches, declared dirs, snapshots, runtime instances.

``probe_launch`` itself needs a real Electron binary, so it is exercised by
``scripts/desktop-perf-isolation-probe.py`` rather than by pytest — these cases cover
everything that can be wrong *before* the launch (which is where a silent leak starts).
"""

from __future__ import annotations

import json
from pathlib import Path

from agent_eval.benchmark.desktop_perf.runner import (
    build_isolation_env,
    default_protected_paths_file,
    list_runtime_instances,
    read_declared_dirs,
    real_dir_roots,
    snapshot_dir,
)


def test_build_isolation_env_sets_all_switches(tmp_path: Path) -> None:
    env = build_isolation_env(tmp_path)
    assert env["SIACT_CONFIG_DIR"] == str(tmp_path / "config")
    assert env["SIACT_DATA_DIR"] == str(tmp_path / "data")
    assert env["SIACT_PROJECT_DIR"] == str(tmp_path / "project")
    assert env["SIACT_PATHS_FILE"] == str(tmp_path / "paths.json")
    assert env["SIME_FEATURE_APP_UPDATE"] == "0"


def test_build_isolation_env_extra_wins(tmp_path: Path) -> None:
    env = build_isolation_env(tmp_path, extra={"SIACT_DATA_DIR": "D:/override", "X": "1"})
    assert env["SIACT_DATA_DIR"] == "D:/override"
    assert env["X"] == "1"


def test_default_protected_paths_file_points_at_real_siact(tmp_path: Path) -> None:
    assert default_protected_paths_file(tmp_path) == str(tmp_path / ".siact" / "paths.json")


def test_read_declared_dirs_reads_both_keys(tmp_path: Path) -> None:
    target = tmp_path / "paths.json"
    target.write_text(json.dumps({"dataDir": "D:/db", "projectDir": "D:/proj"}), encoding="utf-8")
    assert read_declared_dirs(target) == ["D:/db", "D:/proj"]


def test_read_declared_dirs_ignores_missing_malformed_and_non_object(tmp_path: Path) -> None:
    assert read_declared_dirs(tmp_path / "absent.json") == []
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert read_declared_dirs(broken) == []
    array = tmp_path / "array.json"
    array.write_text("[1, 2]", encoding="utf-8")
    assert read_declared_dirs(array) == []


def test_real_dir_roots_covers_appdata_siact_and_declared(tmp_path: Path) -> None:
    declared = tmp_path / "declared-db"
    paths_file = tmp_path / "paths.json"
    paths_file.write_text(json.dumps({"dataDir": str(declared)}), encoding="utf-8")
    roots = real_dir_roots(
        app_name="si-octo", paths_file=paths_file, home=tmp_path, appdata=tmp_path
    )
    assert str(tmp_path / "si-octo") in roots
    assert str(tmp_path / ".siact") in roots
    assert str(declared) in roots


def test_real_dir_roots_dedupes_separators_and_case(tmp_path: Path) -> None:
    target = tmp_path / "si-octo"
    paths_file = tmp_path / "paths.json"
    paths_file.write_text(json.dumps({"dataDir": str(target) + "\\"}), encoding="utf-8")
    roots = real_dir_roots(
        app_name="si-octo", paths_file=paths_file, home=tmp_path, appdata=tmp_path
    )
    normalized = [item.replace("\\", "/").rstrip("/").lower() for item in roots]
    assert normalized.count(str(target).replace("\\", "/").lower()) == 1


def test_snapshot_dir_reports_new_modified_and_deleted(tmp_path: Path) -> None:
    root = tmp_path / "watched"
    root.mkdir()
    (root / "keep.txt").write_text("a", encoding="utf-8")
    (root / "gone.txt").write_text("b", encoding="utf-8")
    before = snapshot_dir(root)

    (root / "gone.txt").unlink()
    (root / "new.txt").write_text("c", encoding="utf-8")
    (root / "keep.txt").write_text("changed-content", encoding="utf-8")
    after = snapshot_dir(root)

    assert str(root / "new.txt") in after.files
    assert str(root / "new.txt") not in before.files
    assert str(root / "gone.txt") in before.files
    assert str(root / "gone.txt") not in after.files
    assert before.files[str(root / "keep.txt")] != after.files[str(root / "keep.txt")]


def test_snapshot_dir_missing_root_is_empty(tmp_path: Path) -> None:
    assert snapshot_dir(tmp_path / "absent").files == {}


def test_list_runtime_instances_absent_dir_is_empty(tmp_path: Path) -> None:
    assert list_runtime_instances(tmp_path) == []


def test_list_runtime_instances_sorted(tmp_path: Path) -> None:
    target = tmp_path / "runtime-instances"
    target.mkdir()
    (target / "b.json").write_text("{}", encoding="utf-8")
    (target / "a.json").write_text("{}", encoding="utf-8")
    assert list_runtime_instances(tmp_path) == ["a.json", "b.json"]
