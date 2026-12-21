"""文件树度量与删除（Spec §29.2）。

两处消费方共用同一实现，避免"清理策略"出现第二套：

- ``fixtures/filesystem_fixture.cleanup``：iteration workspace 是一次性草稿；
- ``storage/gc.py``：回收历史遗留的 workspace 草稿。

删除失败必须可见：``shutil.rmtree`` 的 ``ignore_errors=True`` 会让"没删掉"与
"删掉了"在调用方完全同形——实测 262 MB 的残留就是这么留下的（2026-12-21）。
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
from pathlib import Path

from agent_eval.errors import WorkspaceCleanupError


def measure_tree(path: Path) -> tuple[int, int]:
    """返回 ``(文件数, 字节数)``，用于展示与残留量记账，不参与删除决策。

    用 ``st_size`` 而不是读内容：大目录（node_modules / 构建产物）读一遍的
    代价不可接受。注意透明加密（DLP）会让 ``st_size`` 比逻辑长度多一个固定头
    （本机实测 +4096），所以这里的字节数是"操作系统视角"的估算，不承诺等于
    内容长度——判据只用来回答"漏了多少"，不用来断言内容。
    """
    if not path.is_dir():
        return (0, 0)
    files = 0
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:  # 并发删除 / 无权限：这一项不计，删除照常进行
                continue
            files += 1
    return (files, total)


def remove_tree(path: Path) -> None:
    """删除整棵目录树；删不干净就抛 ``WorkspaceCleanupError``。

    Windows 上最常见的两种失败是只读位与被人占用的可执行文件。前者清掉只读位
    重试一次即可；后者重试也不会成功——此时**必须**把残留量报出来：Runner 只会
    把它记进 ``artifact_notes``，再由 ``storage gc`` 回收，静默失败等于把磁盘
    泄漏藏起来。
    """
    if path.is_symlink():  # 只删链接本身，绝不跟到 runs 目录之外
        path.unlink()
        return
    if not path.exists():
        return
    errors: list[str] = []

    def _retry_once(func, target: str, exc: BaseException) -> None:
        errors.append(f"{target}: {exc}")
        with contextlib.suppress(OSError):
            os.chmod(target, stat.S_IWRITE)
        try:
            func(target)
        except OSError as retry_exc:
            errors.append(f"{target}: retry failed: {retry_exc}")

    try:
        shutil.rmtree(path, onexc=_retry_once)
    except OSError as exc:  # 极端情况（链接 / 根目录不可写）：统一走残留记账
        errors.append(f"{path}: {exc}")
    if path.exists():
        files, total = measure_tree(path)
        detail = errors[0] if errors else "unknown error"
        raise WorkspaceCleanupError(
            f"workspace not fully removed: {path} "
            f"({files} files / {total} bytes left; first error: {detail})"
        )


__all__ = ["measure_tree", "remove_tree"]
