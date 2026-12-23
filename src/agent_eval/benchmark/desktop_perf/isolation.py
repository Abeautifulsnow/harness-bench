"""Desktop SUT isolation preflight: prove a perf batch did not touch real user dirs.

A perf run that silently writes the developer's real database is worse than no run at
all: the numbers are measured on a polluted machine, and the pollution outlives the run.
配置对不对不算数，落盘事实才算数 —— 所以这里只判**观测到的证据**，不看 runner 声明了什么。

判据来自 ai-chatbot 侧 2026-12-23 的实测：Electron ``--user-data-dir`` 与四个
``SIACT_*`` 变量能隔离，但仍然踩过两个坑，且两者都表现为「env 看起来配好了」：

1. legacy dataDir 迁移会扫**硬编码**的 ``%APPDATA%/<app>/paths.json`` 与旧 ``.env``，
   把真实 dataDir 写回当前 paths.json，击穿全部 env 隔离；
2. 壳曾只认 paths.json 不认 ``SIACT_DATA_DIR``：agent 换了目录，壳仍写 userData。

因此本模块把判定分两层：**硬断言**只取「不可能由正在运行的正式实例产生」的证据
（带 PID 的 runtime-instance、paths.json 变动、真实目录新增文件）；
**观察项**（Cache / cookies / 插件状态）只报告不判失败 —— 否则在「应用正开着」
的机器上这条前置检查永远红，最后只会被绕过。
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, Field

from agent_eval.errors import InvalidCallError

SCHEMA_VERSION = 1

# 首屏之前 prepareDesktopEnv 就会落的标记文件。desktop-preferences.json 要等 UI 交互，
# 列为必选只会得到 flaky 的前置检查。
DEFAULT_USERDATA_MARKS: tuple[str, ...] = (".env", "client-device-id", ".data-dir-migrated")

# 日志行实际形态：`[2026-12-23T03:11:15.169Z] appDataDir=<path>` —— appendLog 会加时间戳
# 前缀，所以不能锚行首。首版锚了 `^`，单测喂裸行能过、真实探测恒判「没这行」（实测）。
_APP_DATA_DIR_RE = re.compile(r"appDataDir=(.+)$", re.MULTILINE)


class FileStat(BaseModel):
    """One file's identity for change detection: size + mtime in nanoseconds."""

    size: int
    mtime_ns: int


class DirSnapshot(BaseModel):
    """Directory snapshot. IO belongs to the caller; this layer stays pure and testable."""

    root: str
    files: dict[str, FileStat] = Field(default_factory=dict)


class FileChange(BaseModel):
    path: str
    kind: str  # new | modified | deleted
    root: str = ""


class IsolationExpectation(BaseModel):
    """What the runner actually injected into the SUT (source of truth: the runner)."""

    temp_data_dir: str
    temp_userdata_dir: str
    paths_file: str | None = None
    pid: int | None = None
    required_userdata_marks: tuple[str, ...] = DEFAULT_USERDATA_MARKS


class IsolationEvidence(BaseModel):
    """What was observed after one SUT launch."""

    log_text: str = ""
    userdata_top_level: list[str] = Field(default_factory=list)
    real_dirs_before: dict[str, DirSnapshot] = Field(default_factory=dict)
    real_dirs_after: dict[str, DirSnapshot] = Field(default_factory=dict)
    runtime_instance_names: list[str] = Field(default_factory=list)


class AssertionResult(BaseModel):
    id: str
    name: str
    passed: bool
    detail: str = ""


class IsolationReport(BaseModel):
    schema_version: int = SCHEMA_VERSION
    ok: bool
    assertions: list[AssertionResult] = Field(default_factory=list)
    observed_changes: list[FileChange] = Field(default_factory=list)

    def failure_summary(self) -> str:
        failed = [
            f"[{item.id}] {item.name} — {item.detail}"
            for item in self.assertions
            if not item.passed
        ]
        head = "desktop SUT isolation preflight failed (refusing to run a perf batch):"
        return head + "\n" + "\n".join(failed)


def _normalize(path: str | None) -> str:
    return (path or "").replace("\\", "/").rstrip("/").lower()


def _diff(before: DirSnapshot, after: DirSnapshot) -> list[FileChange]:
    changes: list[FileChange] = []
    root = after.root or before.root
    for path, stat in after.files.items():
        prior = before.files.get(path)
        if prior is None:
            changes.append(FileChange(path=path, kind="new", root=root))
        elif prior != stat:
            changes.append(FileChange(path=path, kind="modified", root=root))
    for path in before.files:
        if path not in after.files:
            changes.append(FileChange(path=path, kind="deleted", root=root))
    return changes


def _check_app_data_dir(
    expectation: IsolationExpectation, evidence: IsolationEvidence
) -> AssertionResult:
    match = _APP_DATA_DIR_RE.search(evidence.log_text)
    actual = match.group(1).strip() if match else ""
    passed = bool(actual) and _normalize(actual) == _normalize(expectation.temp_data_dir)
    detail = ""
    if not passed:
        actual_text = actual or "<missing line>"
        detail = f"expected appDataDir={expectation.temp_data_dir}, actual={actual_text}"
    return AssertionResult(
        id="A",
        name="startup log appDataDir points at the temp data dir",
        passed=passed,
        detail=detail,
    )


def _check_runtime_instance(
    expectation: IsolationExpectation, evidence: IsolationEvidence
) -> AssertionResult:
    name = "real dataDir has no runtime-instance for this process"
    if expectation.pid is None:
        # 「看不出来」不能当通过：没有 PID 就无法把注册文件归因到本进程。
        return AssertionResult(
            id="B1",
            name=name,
            passed=False,
            detail="expectation.pid is None — cannot attribute runtime-instance files",
        )
    marker = f"-{expectation.pid}-"
    hits = [entry for entry in evidence.runtime_instance_names if marker in entry]
    return AssertionResult(
        id="B1",
        name=name,
        passed=not hits,
        detail=f"found {hits}" if hits else "",
    )


def _check_paths_file(
    expectation: IsolationExpectation, changes: list[FileChange]
) -> AssertionResult:
    name = "paths.json untouched"
    target = _normalize(expectation.paths_file)
    if not target:
        return AssertionResult(
            id="B2",
            name=name,
            passed=False,
            detail="expectation.paths_file is not set — cannot prove the real config is untouched",
        )
    touched = [change.path for change in changes if _normalize(change.path) == target]
    return AssertionResult(
        id="B2",
        name=name,
        passed=not touched,
        detail=f"paths.json changed: {touched}" if touched else "",
    )


# 正在运行的正式实例会持续往这些目录写（日志轮转、缓存、插件状态）。它们的新增与本次
# 探测无关，但对**未知**目录用通配放过就等于重新打开假绿口子——所以这里逐项登记，
# 命中以外的任何新增都判失败（含 sime-agent.db / 产物目录）。
RUNTIME_NOISE_DIRS: tuple[str, ...] = (
    "cache",
    "code cache",
    "gpucache",
    "dawn",
    "dawnwebgpucache",
    "dawngraphitecache",
    "crashpad",
    "blob_storage",
    "local storage",
    "session storage",
    "network",
    "partitions",
    "logs",
    "plugin-session",
    "plugin-storage",
    "runtime-instances",
)


def _is_runtime_noise(change: FileChange) -> bool:
    if not change.root:
        return False
    try:
        relative = Path(change.path).relative_to(Path(change.root))
    except ValueError:
        return False
    head = relative.parts[0].lower() if relative.parts else ""
    return head in RUNTIME_NOISE_DIRS


def _check_no_new_files(changes: list[FileChange]) -> AssertionResult:
    added = [
        change.path for change in changes if change.kind == "new" and not _is_runtime_noise(change)
    ]
    return AssertionResult(
        id="B3",
        name="no new files under real dirs",
        passed=not added,
        detail=f"new files under real dirs: {added[:5]}" if added else "",
        # 噪声目录里的新增已在 _is_runtime_noise 里登记，不进 detail——报告只见真正的泄漏。
    )


def _check_userdata_marks(
    expectation: IsolationExpectation, evidence: IsolationEvidence
) -> AssertionResult:
    found = [
        mark for mark in expectation.required_userdata_marks if mark in evidence.userdata_top_level
    ]
    detail = ""
    if not found:
        detail = (
            f"temp userData has none of {list(expectation.required_userdata_marks)}; "
            f"top level={evidence.userdata_top_level[:8]}"
        )
    return AssertionResult(
        id="C",
        name="temp userData received business files",
        passed=bool(found),
        detail=detail,
    )


def evaluate_isolation(
    expectation: IsolationExpectation, evidence: IsolationEvidence
) -> IsolationReport:
    """Pure judgement over observed evidence. Raises nothing; callers decide what to do."""
    changes: list[FileChange] = []
    for root, after in evidence.real_dirs_after.items():
        before = evidence.real_dirs_before.get(root) or DirSnapshot(root=root)
        changes.extend(_diff(before, after))
    assertions = [
        _check_app_data_dir(expectation, evidence),
        _check_runtime_instance(expectation, evidence),
        _check_paths_file(expectation, changes),
        _check_no_new_files(changes),
        _check_userdata_marks(expectation, evidence),
    ]
    return IsolationReport(
        ok=all(item.passed for item in assertions),
        assertions=assertions,
        observed_changes=changes,
    )


def ensure_isolated(
    expectation: IsolationExpectation, evidence: IsolationEvidence
) -> IsolationReport:
    """Fail fast with exit 3 when isolation cannot be proven (Spec §6.1: bad config)."""
    report = evaluate_isolation(expectation, evidence)
    if not report.ok:
        raise InvalidCallError(report.failure_summary())
    return report
