"""落盘文档的 schema 版本与读路径升级（Spec §30）。

只做三件事：

1. **声明版本**：模型字段 ``schema_version`` 默认当前版本，本机写出的文件即带版本；
2. **读旧文档**：缺版本按 v1 处理，逐级跑 ``MIGRATIONS`` 升到当前版本；
3. **拒读未来文档**：``schema_version`` 大于本机时抛 ``InvalidCallError``——
   旧代码把新字段当默认值静默误读，比直接报错危险得多。

不做通用迁移框架：表里现在没有迁移（v1 是首版）。下一次破坏性改动必须在这里补一条
``MIGRATIONS[kind][from]`` 并同批给测试，而不是散在读取点各写一段 if。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_eval.errors import InvalidCallError
from agent_eval.fsops import is_within
from agent_eval.models.results import CASE_RUN_SCHEMA_VERSION
from agent_eval.models.run import RUN_SCHEMA_VERSION
from agent_eval.storage.jsonio import read_json, write_json

# kind → 当前版本。新增落盘文档类型时在这里登记，读路径统一走 upgrade()。
CURRENT: dict[str, int] = {
    "run": RUN_SCHEMA_VERSION,
    "case_run": CASE_RUN_SCHEMA_VERSION,
}

# kind → {旧版本: 升级函数}，把 vN 升到 vN+1（纯函数，不得修改入参）。
MIGRATIONS: dict[str, dict[int, Callable[[dict[str, Any]], dict[str, Any]]]] = {
    "run": {},
    "case_run": {},
}


def declared_version(kind: str, payload: dict[str, Any]) -> int:
    """payload 声明的版本；缺失 = 1（首版之前写出的文件）。"""
    if not isinstance(payload, dict):
        raise InvalidCallError(
            f"{kind} 文档必须是 JSON 对象，实际是 {type(payload).__name__}（Spec §30）"
        )
    value = payload.get("schema_version", 1)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise InvalidCallError(f"{kind} 的 schema_version 非法：{value!r}（Spec §30）")
    return value


def upgrade(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """把落盘 payload 升到当前 schema，返回**新字典**（不改调用方入参）。"""
    current = CURRENT.get(kind)
    if current is None:
        raise InvalidCallError(f"未登记的落盘文档类型：{kind!r}（Spec §30）")
    version = declared_version(kind, payload)
    if version > current:
        raise InvalidCallError(
            f"{kind} 由更新版本的平台写入（schema v{version} > 本机 v{current}）："
            "请升级 agent-eval 再读——旧版本会把新字段当默认值静默误读（Spec §30）"
        )
    upgraded = dict(payload)
    steps = MIGRATIONS[kind]
    while version < current:
        step = steps.get(version)
        if step is None:
            raise InvalidCallError(f"{kind} 缺少 v{version}→v{version + 1} 的迁移（Spec §30）")
        upgraded = step(upgraded)
        version += 1
        upgraded["schema_version"] = version
    upgraded.setdefault("schema_version", current)
    return upgraded


def needs_stamp(payload: dict[str, Any]) -> bool:
    """文件里没有显式版本（迁移命令据此决定要不要重写）。"""
    return "schema_version" not in payload


# ------------------------------------------------------------------ migrate


@dataclass(frozen=True)
class Document:
    path: Path
    kind: str


@dataclass
class SchemaScan:
    runs_root: Path
    pending: list[Document] = field(default_factory=list)
    ok: int = 0
    invalid: list[tuple[Path, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "runs_root": self.runs_root.as_posix(),
            "pending": [{"path": item.path.as_posix(), "kind": item.kind} for item in self.pending],
            "ok": self.ok,
            "invalid": [
                {"path": path.as_posix(), "reason": reason} for path, reason in self.invalid
            ],
        }


@dataclass
class SchemaApply:
    stamped: int = 0
    failures: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"stamped": self.stamped, "failures": list(self.failures)}


def iter_documents(runs_root: Path) -> Iterator[Document]:
    """遍历落盘文档：run.json 与 case_runs/*.json（诊断/报告是派生层，不在此列）。"""
    if not runs_root.is_dir():
        return
    for path in sorted(runs_root.glob("*/run.json")):
        yield Document(path=path, kind="run")
    for path in sorted(runs_root.glob("*/case_runs/*.json")):
        yield Document(path=path, kind="case_run")


def scan_documents(runs_root: Path) -> SchemaScan:
    """哪些文件缺显式版本、哪些已经可读、哪些本机读不了（未来版本 / 坏 JSON）。"""
    scan = SchemaScan(runs_root=runs_root)
    for document in iter_documents(runs_root):
        if not is_within(document.path, runs_root):
            # symlink / junction 能 glob 进来，但不在数据目录内：不读也不写
            scan.invalid.append(
                (document.path, "outside runs root（symlink/junction 边界，Spec §30.3）")
            )
            continue
        try:
            payload = read_json(document.path)
            upgrade(document.kind, payload)
        except (OSError, ValueError, InvalidCallError) as exc:
            scan.invalid.append((document.path, str(exc)))
            continue
        if needs_stamp(payload):
            scan.pending.append(document)
        else:
            scan.ok += 1
    return scan


def apply_documents(scan: SchemaScan) -> SchemaApply:
    """把缺版本的文档补上当前版本（内容不变，只是显式化）。单个失败不中断其余。"""
    result = SchemaApply()
    for document in scan.pending:
        try:
            payload = read_json(document.path)
            write_json(document.path, upgrade(document.kind, payload))
        except (OSError, ValueError, InvalidCallError) as exc:
            result.failures.append(f"{document.path}: {exc}")
            continue
        result.stamped += 1
    return result


__all__ = [
    "CURRENT",
    "MIGRATIONS",
    "Document",
    "SchemaApply",
    "SchemaScan",
    "apply_documents",
    "declared_version",
    "iter_documents",
    "needs_stamp",
    "scan_documents",
    "upgrade",
]
