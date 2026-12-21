"""落盘 JSON 的读写（原子替换）。

写侧统一 tmp + ``Path.replace``（error-handling §3）：崩溃不会留下半写的 JSON。
存储层多个模块共用这一份实现，避免每处各写一遍"看起来一样"的原子写入。
"""

from __future__ import annotations

import json
from pathlib import Path


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


__all__ = ["read_json", "write_json"]
