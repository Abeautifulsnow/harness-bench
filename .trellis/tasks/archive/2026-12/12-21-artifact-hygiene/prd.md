# PRD：Case 现场与工作区卫生（Artifact Hygiene）

- 任务目录：`.trellis/tasks/12-21-artifact-hygiene/`
- 需求源：2026-12-21 外部评估（本仓磁盘与现场链路核查）。实测证据：
  `.agent-eval` 69 个 run 共 272.5 MB，其中 **单条 case 的一个 iteration 残留
  262.13 MB**（`artifacts/chatbot.context.turn_constraint.negative/iter1/workspace/`，
  1645 个文件，含 88 MB 的 `node_modules/.../node.exe`）；
  `FilesystemFixture.cleanup` 用 `shutil.rmtree(..., ignore_errors=True)`（无任何记账）；
  全仓另有 3 个 0 MB 的残留 workspace；无 retention / prune / 回收命令。
- 契约基线：Spec 新增 §29（本批回写，版本头 V2.8 → V2.9）；§21 的采集时机、
  索引单一事实源、只读暴露三条不推翻。

## 定位与边界

**只做"让清理失败可见 + 让残留可审计地回收"，不改判定。**

1. **不改 run 结论**：cleanup 失败 / 残留再大，也不改 case status、verdict、gate 或
   exit code。先例：§21.2 的快照失败只进 `artifact_notes`、§26.4 的统计块只进呈现。
   理由是三类结局（agent 失败 / 评测器失败 / 环境没清干净）在报告上必须分得开。
2. **gc 只删现场草稿**：只回收 `runs/<run>/artifacts/<case>/iter<N>/workspace/`。
   `run.json`、`case_runs/`、`traces/`、`artifacts/<case>/iter<N>/artifacts/**`
   （真正的产物）**一律不动**。跑着的 run（`status in {queued, running}`）与
   `run.json` 不可解析的 run 一律跳过并说明原因。
3. **显式、可预演、可审计**：默认 dry-run（`--apply` 才删）；`--json` 机读；
   失败进 stderr/退出码，不吞。不做后台自动清理（自动删现场与"现场可复原"冲突）。
4. **不引依赖、不动调度**：纯 stdlib；不进 Runner 热路径；gc 是一次性维护命令。

## 交付范围

### A. 清理失败可见（`fixtures/` + `runner/`）

| 落点 | 内容 |
| --- | --- |
| `errors.py` | `WorkspaceCleanupError(Exception)`——**刻意不继承** `AgentEvalError`：它不是 CLI 错误，不改 exit code |
| `fsops.py`（新） | `remove_tree(path)`：`rmtree(onexc=...)` + 清只读位重试一次；仍失败则统计剩余条目与字节，抛 `WorkspaceCleanupError`（带路径 / 剩余数 / 首条错误）。`measure_tree(path)` 返回 `(files, bytes)`，供 gc 复用 |
| `filesystem_fixture.cleanup` | 换成 `remove_tree`，不再 `ignore_errors=True` |
| `runner` finally | `provider.cleanup` 包 `try/except`：`WorkspaceCleanupError` → `artifact_notes.append("workspace cleanup incomplete: ...")`；其他 `Exception` → `"fixture cleanup failed: ..."`。**不重抛**（结果已定，收尾不得覆盖主结果） |

### B. 报告可见（呈现层）

`CaseRunResult.artifact_notes` 目前只出现在 REST 与诊断证据里，report.json /
summary.md / report.html 看不到。补：

- `CaseAggregate.artifact_notes`（跨 iteration 归并、去重、保序）+ `as_dict()` 键；
- `summary.md`：`## Case Artifact Notes (现场缺口)` 小节；
- `report.html`：Cases 表「现场」列加一条警示（title 带全部 note）。

### C. 回收命令（`storage gc`）

- 新模块 `storage/gc.py`：`scan_workspaces(runs_root) -> GcPlan`、
  `apply_gc(plan) -> GcResult`、`is_within(child, root)`。
  - 只匹配 `runs/*/artifacts/*/iter*/workspace`；
  - 路径 `resolve()` 后必须仍在 `runs_root` 内（symlink/构造逃逸 → 跳过并记原因）；
  - 目录大小按 `st_size` 汇总（仅信息量，删除决策不依赖它）；
  - 幂等：删除后再跑，targets 为空。
- CLI `agent-eval storage gc [--data-dir] [--apply] [--json]`：
  - 缺省 dry-run，表格列 Run / Dirs / Size，末尾给 `--apply` 提示；
  - `--apply` 后打印回收字节与失败清单；任一删除失败 → **exit 2**（基础设施失败）；
  - 无残留 → 明确 "nothing to reclaim"，exit 0。

## 测试（新增约 10 条，追加到既有文件或新文件）

1. `remove_tree` 失败时抛 `WorkspaceCleanupError`，消息含路径与剩余条目
   （monkeypatch `shutil.rmtree` 制造失败）；
2. 清理成功不留目录；只读位重试路径不误报；
3. Runner：provider cleanup 抛错 → case 仍 PASS、`artifact_notes` 有
   `workspace cleanup incomplete:`（与 snapshot 失败的既有语义并列）；
4. report.json / summary.md / report.html 三处都能看到该 note；
5. gc：dry-run 不删；`--apply` 删 workspace 但保留 `iter*/artifacts/files.changes.txt`；
6. gc：`queued/running` 跳过；`run.json` 损坏跳过；越界路径跳过（`is_within` 单测）；
7. gc：重复执行幂等；CLI exit 0 / 2（删除失败用 monkeypatch 制造）；
8. 新增 20 条全绿；既有 912 条在本机全绿，其余 4 条为 `st_size` 环境问题
   （见"明确不做"，非本批引入）；改动文件的 `ruff check` / `ruff format --check` 干净。

## 契约回写与记账

- `docs/agent-eval-engineering-spec-v2.1.md`：新增 §29「现场生命周期与工作区回收」，
  版本头 V2.9；写明"清理失败是记账不是判定""gc 只删 workspace 草稿""默认 dry-run"。
- `.trellis/tasks/ROADMAP.md`：本批补记 + 剩余项（容量配额 / 忽略名单 /
  `st_size` 在透明加密下不可信，见下）。

## 明确不做（后续独立增量）

- **workspace 容量配额与快照忽略名单**（`node_modules` / `.git` / `.venv` /
  `target`）：改变 `file_state` 的语义（"没改"与"没看"必须可分），要先定口径，
  不能顺手开。
- **`st_size` 可移植性**：本机透明加密让 `python.exe` 看到 `st_size = 实际 + 4096`
  （实测 11 字节文件报 4107），导致 4 条既有测试恒红、报告里的字节数偏大。
  修法是"字节数取自已读内容长度"，牵动 preview / changes 清单 / 测试口径，
  单独一个增量。
- **按保留策略删整个 run**（会动 baseline 候选与趋势）。
- **僵尸 `running` run 的草稿**：`run.json` 停在 `running` 的崩溃 run 永远不会被 gc
  回收（本机实测 1 个）。放行需要"进程已死"的判据（如 `run.json` mtime 超过 N 小时 +
  显式 `--stale-hours`），属独立增量；本批选择"宁可多留一份草稿，也不猜"。
