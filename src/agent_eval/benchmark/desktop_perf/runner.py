"""Desktop SUT launch + isolation evidence collection (the IO half of the preflight).

``isolation.py`` 只做判定；这里负责把判定需要的证据**真的采出来**：起进程、等首屏、
快照真实目录、列 runtime-instance、最后按进程树清理。

一条硬约束：**启动失败也必须回收进程**。一次失败的探测若留下第二个实例，
后续每条断言读到的都是它自己的写入，而报告会指向相反的方向（"没污染"变"污染"）。

另一条：本层不 print（Quality Guidelines #4），结论只以返回值给出。
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from pydantic import BaseModel, Field

from agent_eval.benchmark.desktop_perf.isolation import (
    DEFAULT_USERDATA_MARKS,
    SCHEMA_VERSION,
    DirSnapshot,
    FileStat,
    IsolationEvidence,
    IsolationExpectation,
    IsolationReport,
    evaluate_isolation,
)

LOG_NAME = "sime-desktop.log"
APP_DATA_LINE = "appDataDir="
# terminate_tree 是异步的：不等它退完就快照，会把「退出中写的最后一批文件」记成新增
# （假红）；也会让下一次探测读到半删的目录。
SETTLE_S = 0.4

# 这四个变量是隔离的全部开关；少一个就会有一层目录漏出去（见 isolation.py 模块注释）。
ISOLATION_ENV_KEYS: tuple[str, ...] = (
    "SIACT_CONFIG_DIR",
    "SIACT_DATA_DIR",
    "SIACT_PROJECT_DIR",
    "SIACT_PATHS_FILE",
)


class LaunchSpec(BaseModel):
    """How to start one SUT instance. ``app_path`` set means dev mode (``electron <app>``)."""

    executable: str
    temp_root: str
    app_path: str | None = None
    app_name: str = "si-octo"
    # 要保护的**真实** paths.json（默认 ~/.siact/paths.json）。注意与注入用的
    # <temp_root>/paths.json 是两件事：后者不在任何真实目录里，拿它做断言恒 pass。
    protected_paths_file: str | None = None
    extra_args: list[str] = Field(default_factory=list)
    env_overrides: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = 90.0
    hidden: bool = True


class ProbeResult(BaseModel):
    schema_version: int = SCHEMA_VERSION
    ok: bool
    report: IsolationReport
    evidence: IsolationEvidence
    log_path: str
    temp_root: str
    pid: int | None = None


def build_isolation_env(
    temp_root: str | Path, *, extra: dict[str, str] | None = None
) -> dict[str, str]:
    """The four SIACT_* switches plus update-check off; pure, so callers can assert on it."""
    root = Path(temp_root)
    env = {
        "SIACT_CONFIG_DIR": str(root / "config"),
        "SIACT_DATA_DIR": str(root / "data"),
        "SIACT_PROJECT_DIR": str(root / "project"),
        "SIACT_PATHS_FILE": str(root / "paths.json"),
        # 更新检查会在启动早期拉网络，污染 boot 阶段耗时，也让探测不稳定。
        "SIME_FEATURE_APP_UPDATE": "0",
    }
    if extra:
        env.update(extra)
    return env


def default_protected_paths_file(home: str | Path | None = None) -> str:
    """The real config the SUT would read without isolation — that is what must stay untouched."""
    home_path = Path(home) if home else Path(os.path.expanduser("~"))
    return str(home_path / ".siact" / "paths.json")


def read_declared_dirs(paths_file: str | Path) -> list[str]:
    """dataDir / projectDir declared in a paths.json (missing or malformed -> [])."""
    try:
        payload = json.loads(Path(paths_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    out: list[str] = []
    for key in ("dataDir", "projectDir"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            out.append(value.strip())
    return out


def real_dir_roots(
    *,
    app_name: str,
    paths_file: str | Path,
    home: str | Path | None = None,
    appdata: str | Path | None = None,
) -> list[str]:
    """Every directory a leak could land in: app userData, ~/.siact, and declared data dirs."""
    home_path = Path(home) if home else Path(os.path.expanduser("~"))
    if appdata:
        app_home = Path(appdata) / app_name
    elif sys.platform == "win32":
        roaming = os.environ.get("APPDATA")
        if roaming:
            app_home = Path(roaming) / app_name
        else:
            app_home = home_path / "AppData" / "Roaming" / app_name
    else:
        app_home = home_path / ".config" / app_name
    candidates = [str(app_home), str(home_path / ".siact"), *read_declared_dirs(paths_file)]
    seen: set[str] = set()
    unique: list[str] = []
    for item in candidates:
        key = item.replace("\\", "/").rstrip("/").lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def snapshot_dir(root: str | Path) -> DirSnapshot:
    """size + mtime per file. Unreadable entries are skipped: a transient lock is not a change."""
    root_path = Path(root)
    snapshot = DirSnapshot(root=str(root_path))
    if not root_path.is_dir():
        return snapshot
    for dirpath, _dirnames, filenames in os.walk(root_path):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            snapshot.files[str(path)] = FileStat(size=stat.st_size, mtime_ns=stat.st_mtime_ns)
    return snapshot


def list_runtime_instances(data_dir: str | Path) -> list[str]:
    """Registration files the SUT writes under ``<dataDir>/runtime-instances``."""
    target = Path(data_dir) / "runtime-instances"
    if not target.is_dir():
        return []
    try:
        return sorted(entry.name for entry in target.iterdir() if entry.is_file())
    except OSError:
        return []


def _wait_for_log(log_path: Path, proc: subprocess.Popen[bytes], timeout_s: float) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        text = _read_text(log_path)
        if APP_DATA_LINE in text:
            return text
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    return _read_text(log_path)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def terminate_tree(pid: int) -> None:
    """Kill the whole tree: Electron always has renderer/GPU children."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
        return
    with contextlib.suppress(OSError):
        os.kill(pid, 9)


def probe_launch(spec: LaunchSpec) -> ProbeResult:
    """Start the SUT once, collect evidence, judge it, and always clean the process up."""
    root = Path(spec.temp_root)
    dirs = {name: root / name for name in ("userdata", "config", "data", "project")}
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)

    env = {**os.environ, **build_isolation_env(root), **spec.env_overrides}
    args = [spec.executable]
    if spec.app_path:
        args.append(spec.app_path)
    if spec.hidden:
        args.append("--hidden")
    args.append(f"--user-data-dir={dirs['userdata']}")
    args.extend(spec.extra_args)

    # 监视对象来自**真实** paths.json：壳一旦错读它，dataDir 就会指到真实库；
    # 拿注入用的临时 paths.json 去推声明目录只能得到 []（真实库根本不进快照）。
    protected = spec.protected_paths_file or default_protected_paths_file()
    roots = real_dir_roots(app_name=spec.app_name, paths_file=protected)
    before = {name: snapshot_dir(name) for name in roots}

    proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        log_text = _wait_for_log(dirs["data"] / LOG_NAME, proc, spec.timeout_s)
    finally:
        terminate_tree(proc.pid)
        time.sleep(SETTLE_S)

    after = {name: snapshot_dir(name) for name in roots}
    evidence = IsolationEvidence(
        log_text=log_text,
        userdata_top_level=sorted(entry.name for entry in dirs["userdata"].iterdir()),
        real_dirs_before=before,
        real_dirs_after=after,
        runtime_instance_names=list_runtime_instances(dirs["data"]),
    )
    expectation = IsolationExpectation(
        temp_data_dir=str(dirs["data"]),
        temp_userdata_dir=str(dirs["userdata"]),
        paths_file=protected,
        pid=proc.pid,
        required_userdata_marks=DEFAULT_USERDATA_MARKS,
    )
    report = evaluate_isolation(expectation, evidence)
    return ProbeResult(
        ok=report.ok,
        report=report,
        evidence=evidence,
        log_path=str(dirs["data"] / LOG_NAME),
        temp_root=str(root),
        pid=proc.pid,
    )
