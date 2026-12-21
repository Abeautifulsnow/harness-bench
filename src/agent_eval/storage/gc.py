"""残留 iteration workspace 的扫描与回收（Spec §29.2）。

为什么只回收 ``workspace``：它是 fixture 的一次性草稿，真正的产物落在同级的
``iter<N>/artifacts/`` 下（Spec §21.2 的"产物必须活得比 workspace 久"）。
因此删除 workspace 不会让任何已索引的产物失效——判据是"索引里的 path 还解析得
出文件"，不是"目录树长得像草稿"。

为什么 gc 要单独存在：Runner 的 cleanup 失败只能记账（Spec §29.1 不允许它改判定），
而 Windows 上被占用的可执行文件当场删不掉是常态。记账回答"漏了"，gc 回答
"现在能不能收"，两件事不能合成一件——自动后台删除会让"现场可复原"变成
"现场随机消失"。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from agent_eval.errors import WorkspaceCleanupError
from agent_eval.fsops import measure_tree, remove_tree

# 这些状态下的 run 可能正在写 workspace，gc 一律不碰。
ACTIVE_STATUSES = frozenset({"queued", "running"})
_WORKSPACE_GLOB = "artifacts/*/iter*/workspace"


@dataclass(frozen=True)
class WorkspaceTarget:
    """一个待回收的 workspace 目录。"""

    run_id: str
    path: Path
    files: int
    bytes: int

    def as_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "path": self.path.as_posix(),
            "files": self.files,
            "bytes": self.bytes,
        }


@dataclass
class GcPlan:
    """扫描结果：谁可以被回收，谁被跳过、为什么。"""

    runs_root: Path
    targets: list[WorkspaceTarget] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(item.bytes for item in self.targets)

    @property
    def total_files(self) -> int:
        return sum(item.files for item in self.targets)

    def as_dict(self) -> dict[str, object]:
        return {
            "runs_root": self.runs_root.as_posix(),
            "targets": [item.as_dict() for item in self.targets],
            "skipped": [dict(item) for item in self.skipped],
            "totals": {
                "workspaces": len(self.targets),
                "files": self.total_files,
                "bytes": self.total_bytes,
            },
        }


@dataclass
class GcResult:
    """执行结果：删了哪些、失败在哪、释放多少。"""

    removed: list[WorkspaceTarget] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    freed_bytes: int = 0
    freed_files: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "removed": [item.as_dict() for item in self.removed],
            "failures": list(self.failures),
            "freed_bytes": self.freed_bytes,
            "freed_files": self.freed_files,
        }


def is_within(child: Path, root: Path) -> bool:
    """``child`` 解析后必须严格位于 ``root`` 之内（``root`` 自身不算）。

    glob 出来的路径看着都在 runs 下，但 workspace 里可能有指向盘外的 symlink；
    回收是删除操作，边界必须在 resolve 之后判，不能只看字符串前缀。
    """
    try:
        resolved_child = child.resolve()
        resolved_root = root.resolve()
    except OSError:
        return False
    return resolved_child != resolved_root and resolved_root in resolved_child.parents


def _run_status(meta_path: Path) -> str | None:
    """读 run.json 的 status；缺失 / 损坏 / 非字符串一律返回 None（= 不可判定）。"""
    if not meta_path.is_file():
        return None
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    status = payload.get("status")
    return status if isinstance(status, str) else None


def scan_workspaces(runs_root: Path) -> GcPlan:
    """扫描 ``runs/*/artifacts/*/iter*/workspace``。

    跳过规则（每条都带原因进 ``skipped``）：run.json 不可判定、run 仍在跑、
    路径解析到 runs 根之外。不可判定的 run **不按"已结束"处理**——猜错的代价
    是删掉一个正在写的工作区，比多留一份草稿严重。
    """
    plan = GcPlan(runs_root=runs_root)
    if not runs_root.is_dir():
        return plan
    for run_dir in sorted(runs_root.iterdir()):
        if not run_dir.is_dir():
            continue
        run_id = run_dir.name
        status = _run_status(run_dir / "run.json")
        if status is None:
            plan.skipped.append({"run_id": run_id, "reason": "run.json missing or unreadable"})
            continue
        if status in ACTIVE_STATUSES:
            plan.skipped.append({"run_id": run_id, "reason": f"status={status}"})
            continue
        for path in sorted(run_dir.glob(_WORKSPACE_GLOB)):
            if not path.is_dir() and not path.is_symlink():
                continue
            if not is_within(path, runs_root):
                plan.skipped.append(
                    {"run_id": run_id, "reason": f"outside runs root: {path.as_posix()}"}
                )
                continue
            files, size = measure_tree(path)
            plan.targets.append(WorkspaceTarget(run_id=run_id, path=path, files=files, bytes=size))
    return plan


def apply_gc(plan: GcPlan) -> GcResult:
    """按计划删除；单个目标失败不中断其余目标。"""
    result = GcResult()
    for target in plan.targets:
        try:
            remove_tree(target.path)
        except (WorkspaceCleanupError, OSError) as exc:
            result.failures.append(str(exc))
            continue
        result.removed.append(target)
        result.freed_bytes += target.bytes
        result.freed_files += target.files
    return result


__all__ = [
    "ACTIVE_STATUSES",
    "GcPlan",
    "GcResult",
    "WorkspaceTarget",
    "apply_gc",
    "is_within",
    "scan_workspaces",
]
