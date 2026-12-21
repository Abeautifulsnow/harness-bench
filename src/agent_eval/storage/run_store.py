"""Run 落盘（PRD §79 V1：JSONL + 本地目录；§109.2 增量写入）。

布局::

    <root>/<run_id>/run.json                        RunMetadata + 聚合
    <root>/<run_id>/case_runs/<case>.iter<N>.json   CaseRunResult（完成即写）
    <root>/<run_id>/traces/<case>.iter<N>.events.jsonl  Raw Trace（append-only）
    <root>/<run_id>/report.json / summary.md        终态产物
    <root>/<run_id>/diagnoses.json                 诊断结论（Spec §27.5，显式生成）
"""

from __future__ import annotations

import json
from pathlib import Path

from agent_eval.errors import InvalidCallError
from agent_eval.models.diagnosis import Diagnosis
from agent_eval.models.events import TraceEvent
from agent_eval.models.results import CaseRunResult
from agent_eval.models.run import RunMetadata, RunStatus
from agent_eval.storage.jsonio import read_json, write_json
from agent_eval.storage.schema import upgrade


class RunStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.run_dir: Path | None = None

    # ---------- write side ----------

    def create_run(self, meta: RunMetadata) -> Path:
        self.run_dir = self.root / meta.run_id
        (self.run_dir / "case_runs").mkdir(parents=True, exist_ok=True)
        (self.run_dir / "traces").mkdir(parents=True, exist_ok=True)
        self.save_meta(meta)
        return self.run_dir

    def save_meta(self, meta: RunMetadata) -> None:
        assert self.run_dir is not None
        write_json(self.run_dir / "run.json", meta.model_dump(mode="json"))

    def save_case_run(self, result: CaseRunResult) -> None:
        assert self.run_dir is not None
        path = self.run_dir / "case_runs" / f"{_safe(result.case_id)}.iter{result.iteration}.json"
        write_json(path, result.model_dump(mode="json"))

    def append_events(self, case_file_key: str, events: list[TraceEvent]) -> None:
        assert self.run_dir is not None
        path = self.run_dir / "traces" / f"{_safe(case_file_key)}.events.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            for event in events:
                fh.write(json.dumps(event.model_dump(mode="json"), ensure_ascii=False) + "\n")

    # ---------- read side ----------

    def load_run(self, run_id: str) -> tuple[RunMetadata, list[CaseRunResult]]:
        run_dir = self.root / run_id
        meta_path = run_dir / "run.json"
        if not meta_path.is_file():
            raise InvalidCallError(f"run not found: {run_id}")
        meta = RunMetadata.model_validate(upgrade("run", read_json(meta_path)))
        results: list[CaseRunResult] = []
        case_dir = run_dir / "case_runs"
        if case_dir.is_dir():
            for path in sorted(case_dir.glob("*.json")):
                results.append(CaseRunResult.model_validate(upgrade("case_run", read_json(path))))
        return meta, results

    def run_dir_for(self, run_id: str) -> Path:
        return self.root / run_id

    def load_events(self, run_id: str, case_file_key: str) -> list[TraceEvent]:
        """Raw Trace 回放（PRD §52；Span Tree 可由事件流重建）。"""
        path = self.run_dir_for(run_id) / "traces" / f"{_safe(case_file_key)}.events.jsonl"
        if not path.is_file():
            return []
        events: list[TraceEvent] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(TraceEvent.model_validate(json.loads(line)))
            except Exception:  # 撕裂写：跳过坏行，保留可解析部分
                continue
        return events

    def load_report(self, run_id: str) -> dict:
        path = self.run_dir_for(run_id) / "report.json"
        if not path.is_file():
            raise InvalidCallError(f"report not found for run: {run_id}")
        return read_json(path)

    def report_path(self, run_id: str, name: str) -> Path:
        return self.run_dir_for(run_id) / name

    # ---------- diagnoses (Spec §27.5) ----------

    def save_diagnoses(self, run_id: str, diagnoses: list[Diagnosis]) -> Path:
        """一次写全量（幂等：同一 run 连跑两次逐字节相同，Spec §27.5）。"""
        path = self.run_dir_for(run_id) / "diagnoses.json"
        write_json(
            path,
            {"run_id": run_id, "diagnoses": [d.model_dump(mode="json") for d in diagnoses]},
        )
        return path

    def save_diagnosis_markdown(self, run_id: str, content: str) -> Path:
        """诊断的人读版；与 diagnoses.json 同目录、同为独立文件（Spec §27.6）。"""
        path = self.run_dir_for(run_id) / "diagnoses.md"
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
        return path

    def load_diagnoses(self, run_id: str) -> list[Diagnosis] | None:
        """``None`` = 从未生成；``[]`` = 生成过且无结论。两者不能坍缩（Spec §27.5）。"""
        path = self.run_dir_for(run_id) / "diagnoses.json"
        if not path.is_file():
            return None
        payload = read_json(path)
        return [Diagnosis.model_validate(item) for item in payload.get("diagnoses", [])]

    def list_runs(self) -> list[RunMetadata]:
        metas: list[RunMetadata] = []
        if not self.root.is_dir():
            return metas
        for run_dir in sorted(self.root.iterdir()):
            meta_path = run_dir / "run.json"
            if meta_path.is_file():
                try:
                    payload = read_json(meta_path)
                    if not isinstance(payload, dict):
                        continue  # 非对象根 = 坏文档，与撕裂写同处置
                    metas.append(RunMetadata.model_validate(upgrade("run", payload)))
                except (OSError, ValueError):
                    # 撕裂写 / 坏 JSON：跳过而不是让整个列表失败（既有语义）。
                    # InvalidCallError 刻意**不**在此列：未来版本的数据目录读不了，
                    # 静默跳过会让 run 凭空消失，比报错更难排查（Spec §30）。
                    continue
        return metas

    @staticmethod
    def set_status(meta: RunMetadata, status: RunStatus) -> RunMetadata:
        meta.status = status
        return meta


def _safe(name: str) -> str:
    return name.replace("/", "_").replace("\\", "_").replace(":", "_")
