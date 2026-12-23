"""Desktop perf preflight: hard assertions must actually be able to go red.

Per project rules, a rule that can never fail is worse than a missing rule — so every
硬断言 here has a case that makes it红, plus one that shows观察项 does not fail the run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_eval.benchmark.desktop_perf import (
    DirSnapshot,
    FileStat,
    IsolationEvidence,
    IsolationExpectation,
    ensure_isolated,
    evaluate_isolation,
)
from agent_eval.errors import InvalidCallError

TEMP_DATA = r"E:\work\iso\data"
TEMP_USERDATA = r"E:\work\iso\userdata"
PATHS_FILE = r"C:\Users\dev\.siact\paths.json"
SIACT_DIR = r"C:\Users\dev\.siact"
REAL_DATA = r"E:\software_cache\si-octo\db"


def _stat(size: int = 10, mtime_ns: int = 1) -> FileStat:
    return FileStat(size=size, mtime_ns=mtime_ns)


def _snapshot(root: str, files: dict[str, FileStat] | None = None) -> DirSnapshot:
    return DirSnapshot(root=root, files=files or {})


def _expectation(**overrides: object) -> IsolationExpectation:
    base: dict[str, object] = {
        "temp_data_dir": TEMP_DATA,
        "temp_userdata_dir": TEMP_USERDATA,
        "paths_file": PATHS_FILE,
        "pid": 4242,
        "required_userdata_marks": (".env", "client-device-id"),
    }
    base.update(overrides)
    return IsolationExpectation(**base)


def _evidence(
    *,
    log_text: str | None = None,
    userdata_top_level: list[str] | None = None,
    real_before: dict[str, DirSnapshot] | None = None,
    real_after: dict[str, DirSnapshot] | None = None,
    runtime_instance_names: list[str] | None = None,
) -> IsolationEvidence:
    baseline = {
        REAL_DATA: _snapshot(REAL_DATA),
        SIACT_DIR: _snapshot(SIACT_DIR, {PATHS_FILE: _stat()}),
    }
    return IsolationEvidence(
        log_text=f"appDataDir={TEMP_DATA}\n" if log_text is None else log_text,
        userdata_top_level=[".env", "Cache"] if userdata_top_level is None else userdata_top_level,
        real_dirs_before=baseline if real_before is None else real_before,
        real_dirs_after=baseline if real_after is None else real_after,
        runtime_instance_names=(
            ["desktop-host-9999-x.json"]
            if runtime_instance_names is None
            else runtime_instance_names
        ),
    )


def _failed_ids(report) -> set[str]:
    return {item.id for item in report.assertions if not item.passed}


def test_all_green() -> None:
    report = evaluate_isolation(_expectation(), _evidence())
    assert report.ok
    assert _failed_ids(report) == set()


def test_app_data_dir_pointing_at_real_dir_goes_red() -> None:
    evidence = _evidence(log_text=f"appDataDir={REAL_DATA}\n")
    report = evaluate_isolation(_expectation(), evidence)
    assert not report.ok
    assert "A" in _failed_ids(report)


def test_timestamped_log_line_is_parsed() -> None:
    """Real logs prefix each line with [ISO-8601]; anchoring ^ silently never matched."""
    evidence = _evidence(log_text=f"[2026-12-23T03:11:15.169Z] appDataDir={TEMP_DATA}\n")
    assert evaluate_isolation(_expectation(), evidence).ok


def test_missing_app_data_dir_line_goes_red() -> None:
    report = evaluate_isolation(_expectation(), _evidence(log_text=""))
    assert "A" in _failed_ids(report)


def test_path_normalization_accepts_slashes_and_case() -> None:
    expectation = _expectation(temp_data_dir="e:/WORK/iso/data/")
    evidence = _evidence(log_text=f"appDataDir={TEMP_DATA}\n")
    assert evaluate_isolation(expectation, evidence).ok


def test_runtime_instance_of_own_pid_goes_red() -> None:
    evidence = _evidence(runtime_instance_names=["desktop-host-4242-x.json"])
    report = evaluate_isolation(_expectation(), evidence)
    assert not report.ok
    assert "B1" in _failed_ids(report)


def test_runtime_instance_needs_pid_to_be_judged() -> None:
    report = evaluate_isolation(_expectation(pid=None), _evidence())
    assert "B1" in _failed_ids(report)


def test_paths_file_modified_goes_red() -> None:
    before = {SIACT_DIR: _snapshot(SIACT_DIR, {PATHS_FILE: _stat(mtime_ns=1)})}
    after = {SIACT_DIR: _snapshot(SIACT_DIR, {PATHS_FILE: _stat(mtime_ns=2)})}
    report = evaluate_isolation(_expectation(), _evidence(real_before=before, real_after=after))
    assert not report.ok
    assert "B2" in _failed_ids(report)


def test_new_file_under_real_dir_goes_red() -> None:
    before = {REAL_DATA: _snapshot(REAL_DATA)}
    after = {REAL_DATA: _snapshot(REAL_DATA, {f"{REAL_DATA}\\desktop-host-4242-x.json": _stat()})}
    report = evaluate_isolation(_expectation(), _evidence(real_before=before, real_after=after))
    assert not report.ok
    assert "B3" in _failed_ids(report)


def test_userdata_marks_missing_goes_red() -> None:
    report = evaluate_isolation(_expectation(), _evidence(userdata_top_level=["Cache", "GPUCache"]))
    assert "C" in _failed_ids(report)


def test_new_file_in_runtime_noise_dir_does_not_fail() -> None:
    """Registered runtime dirs (logs/cache/...) belong to the running production instance."""
    before = {REAL_DATA: _snapshot(REAL_DATA)}
    rotated = str(Path(REAL_DATA) / "logs" / "today.log")
    after = {REAL_DATA: _snapshot(REAL_DATA, {rotated: _stat()})}
    report = evaluate_isolation(_expectation(), _evidence(real_before=before, real_after=after))
    assert report.ok
    assert any(change.kind == "new" for change in report.observed_changes)


def test_cache_noise_is_observed_but_not_failing() -> None:
    """The running production instance keeps writing Cache/cookies; that must not fail the run."""
    before = {REAL_DATA: _snapshot(REAL_DATA, {"cache.bin": _stat(mtime_ns=1)})}
    after = {REAL_DATA: _snapshot(REAL_DATA, {"cache.bin": _stat(mtime_ns=2)})}
    report = evaluate_isolation(_expectation(), _evidence(real_before=before, real_after=after))
    assert report.ok
    assert any(change.kind == "modified" for change in report.observed_changes)


def test_ensure_isolated_raises_with_actionable_ids() -> None:
    evidence = _evidence(
        log_text=f"appDataDir={REAL_DATA}\n",
        runtime_instance_names=["d-4242-x.json"],
    )
    with pytest.raises(InvalidCallError) as excinfo:
        ensure_isolated(_expectation(), evidence)
    message = str(excinfo.value)
    assert "[A]" in message
    assert "[B1]" in message
