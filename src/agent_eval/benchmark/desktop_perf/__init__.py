"""Desktop SUT performance benchmarking (ai-chatbot / Si-Octo)."""

from __future__ import annotations

from agent_eval.benchmark.desktop_perf.isolation import (
    DEFAULT_USERDATA_MARKS,
    SCHEMA_VERSION,
    AssertionResult,
    DirSnapshot,
    FileChange,
    FileStat,
    IsolationEvidence,
    IsolationExpectation,
    IsolationReport,
    ensure_isolated,
    evaluate_isolation,
)
from agent_eval.benchmark.desktop_perf.runner import (
    LaunchSpec,
    ProbeResult,
    build_isolation_env,
    default_protected_paths_file,
    list_runtime_instances,
    probe_launch,
    read_declared_dirs,
    real_dir_roots,
    snapshot_dir,
    terminate_tree,
)

__all__ = [
    "DEFAULT_USERDATA_MARKS",
    "SCHEMA_VERSION",
    "AssertionResult",
    "DirSnapshot",
    "FileChange",
    "FileStat",
    "IsolationEvidence",
    "IsolationExpectation",
    "IsolationReport",
    "LaunchSpec",
    "ProbeResult",
    "build_isolation_env",
    "default_protected_paths_file",
    "ensure_isolated",
    "evaluate_isolation",
    "list_runtime_instances",
    "probe_launch",
    "read_declared_dirs",
    "real_dir_roots",
    "snapshot_dir",
    "terminate_tree",
]
