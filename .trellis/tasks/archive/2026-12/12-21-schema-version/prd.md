# PRD：落盘文档 schema 版本与读路径升级

- 任务目录：`.trellis/tasks/12-21-schema-version/`
- 需求源：2026-12-21 审计（`12-21-artifact-hygiene` 之后的独立增量）。事实：`run.json`
  与 `case_runs/*.json` 没有任何版本标记，`RunMetadata` 已经 30+ 字段、还在按批增长；
  `list_runs` 的 `except Exception` 会把"读不懂的新文件"当成撕裂写静默跳过。
- 契约基线：Spec 新增 §30（本批回写，文档版本 V2.9 → V2.10）。

## 定位与边界

1. **只解决"读得对不对"，不解决"旧数据长什么样"**：缺版本 = v1（首版之前的文件就是
   v1），不猜、不重写内容；`migrate` 只把版本显式化。
2. **拒读未来版本**：`schema_version > 当前` 抛 `InvalidCallError`（exit 3）。
   旧代码把新字段当默认值是静默误读——比"打不开"危险得多。
3. **不做通用迁移框架**：`MIGRATIONS` 表现在是空的（v1 是首版），它的价值是"下一次
   破坏性改动必须在这里补一步"，而不是现在就编造迁移。
4. **契约为先**：读路径的守卫必须覆盖所有持久化读取点（`RunStore.load_run` /
   `list_runs` / `Analytics.rebuild`），漏一个就等于没做。

## 交付范围

### A. 版本声明

| 落点 | 内容 |
| --- | --- |
| `models/run.py` | `RUN_SCHEMA_VERSION = 1`；`RunMetadata.schema_version: int = RUN_SCHEMA_VERSION` |
| `models/results.py` | `CASE_RUN_SCHEMA_VERSION = 1`；`CaseRunResult.schema_version: int = ...` |
| `storage/schema.py`（新） | `CURRENT` / `MIGRATIONS` / `declared_version` / `upgrade` / `needs_stamp` / 文档扫描与写回 |

### B. 读路径

- `RunStore.load_run` / `list_runs`、`Analytics.rebuild` 的 `model_validate` 前统一
  `upgrade(kind, payload)`；
- `list_runs` 的容错从 `except Exception` 收窄为 `(OSError, ValueError)`：
  撕裂写/坏 JSON 仍跳过，`InvalidCallError` 冒泡——未来版本的数据目录读不了，
  静默跳过会让 run 凭空消失（与 §30.2 同源）。

### C. `storage migrate`

`agent-eval storage migrate [--data-dir] [--apply] [--json]`：扫描
`runs/*/run.json` + `runs/*/case_runs/*.json`，把缺失的 `schema_version` 写回。

- 缺省 dry-run；`--apply` 幂等；只补版本、不改内容；
- 未来版本 / 坏 JSON → `unreadable` 列表 + exit 2；
- `--json` 输出 `pending / ok / invalid / apply{stamped, failures}`。

### D. 原子写复用

新增 `storage/jsonio.py`（`read_json` / `write_json`，tmp + replace），`RunStore`
改用同一实现（原来在模块底部各写一份）；`migrate` 复用它落盘。

## 测试（新增 17 条，`tests/test_schema_version.py`）

1. 缺版本 → 读成 v1 且不修改入参；v2 → 拒读，消息含"请升级"与两侧版本；
2. 非法版本（0/-1/"1"/true）→ 拒读；未知 kind → 拒读；
3. 迁移链：注册 v1→v2 后字段与版本同时前进；缺步骤时消息指名 `v1→v2`；
4. `RunStore`：旧 run + 旧 case_run 能读；v9 在 `load_run` 与 `list_runs` 两处都拒；
   坏 JSON 仍被 `list_runs` 跳过；
5. CLI：dry-run 不写盘；apply 后版本显式且内容不变；重复 apply `stamped 0`；
   未来版本 exit 2 且文件原样；`--json` 可解析。

## 验收

- 新增 17 条全绿；全量 pytest 与改动文件 ruff 干净；
- 用真实 `.agent-eval` 跑一次 `storage migrate` dry-run：应报出全部旧 run 的待补数量，
  且**不写盘**（是否 `--apply` 由使用方决定）。

## 明确不做

- 给 `CalibrationSet` / monitor / replay 等其他台账加版本：它们各自有 `criteria_version`
  或可重建，先跑通 run 数据这条主链；`storage/schema.py::CURRENT` 已预留登记位。
- 自动迁移历史数据：`migrate` 必须显式执行。
