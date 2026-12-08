# PRD：诊断结论层（Failure Diagnosis）

- 任务目录：`.trellis/tasks/12-08-failure-diagnosis/`
- 需求源：ReMe HoMe 评估（`diagnostic.py` / `case_study.py` 的 Diagnoser 机制）→ 本仓落地为通用"结论层"。
  前置判断：`failures/` 已有 taxonomy（11 个一级 / 24 个二级，带可程序判定触发条件）+ 规则优先分类 +
  聚类（`analysis.py`）+ 失败提升为 Case Draft（`promote.py`）。**真正的缺口是最后一步：由证据推出可证伪的
  根因结论**，不是再建一个分类器。
- 契约基线：Spec 新增 §27（本批回写）；PRD §47/§48 不推翻，§51 promote 语义不变。

## 定位与边界

**只做结论层，不做优化层。** 不新建子系统目录树，不引 Optimizer Agent，不改包结构。
诊断落在既有 `failures/` 命名空间内，与 `list / cluster / taxonomy / promote` 并列。

三条边界（本批的实质内容，代码只是它的实现）：

1. **无证据不出结论。** 诊断必须绑定可解析的证据引用；任一必需证据解析失败 →
   `status=undetermined` + 具名原因。禁止用"看起来合理"的推断填空。
2. **诊断不进 gate。** 不改 verdict、不改 exit code、不改 gate 规则；只在报告与 CLI 呈现。
   （先例：§26.4 统计块只进呈现；§25.2 `UNJUDGED` warning 不改 gate/exit code。）
3. **judge 类失败本期不归因。** 判准未校准（κ 未知）时，judge 的 FAIL 不能当根因输入；
   一律 `undetermined: judge_uncalibrated`。金标标注到位后再开，属于独立增量。

## 交付范围

### A. 契约：`models/diagnosis.py`

| 字段 | 含义 |
| --- | --- |
| `id` | `dg-<case_run_id>`（每 case_run 一条归并诊断，不是每 failure 一条） |
| `run_id` / `case_id` / `case_run_id` / `iteration` | 定位 |
| `component` | 一级分类（复用 taxonomy `CATEGORIES`，不新增平行词汇） |
| `category` | 二级分类（复用 taxonomy `SUBCATEGORIES`） |
| `failure_ids` | 归并进来的 failure 行 id（primary 在首位） |
| `contributing` | 其余失败的分类（并列原因，不升级为独立结论） |
| `status` | `concluded` \| `undetermined` |
| `root_cause` | concluded 必填：一句可证伪的结论 |
| `suggested_change` | concluded 必填：改哪个组件、改什么（答不出就不许 concluded） |
| `confidence` | 0–1，规则命中给固定值；不是"模型自信度" |
| `evidence_refs` | `EvidenceRef{kind, ref_id, detail}` 列表，concluded 必填且必须可解析 |
| `evidence_partial` | 观测面缺失导致的证据不全（如无 artifacts），如实标注 |
| `undetermined_reason` | undetermined 必填，封闭取值见 B2 |
| `reproducible` | 该 case 是否具备可重跑条件（有 trace + 无 infra 错误） |
| `source` | `rule` \| `llm`（本期只有 `rule`，预留） |
| `ruleset_digest` | 规则集规范序列化 → sha256 前 16 hex，绑定"哪版规则得出的结论" |

模型层用 validator 机械钉住 1、2 两条边界：`concluded` 必须同时有 `root_cause` +
`suggested_change` + 非空 `evidence_refs`；`undetermined` 必须有 `undetermined_reason`。
契约不靠注释自律，靠构造失败。

### B. 规则诊断器：`failures/diagnose.py`

**B1. 只吃确定性面**（`native.*` 与 `security.*`，判分不依赖模型判断）：

| 失败分类 | component | 结论模板 | 必需证据 |
| --- | --- | --- | --- |
| `tool.selection` | TOOL | 漏调/多调必需工具，列出实际序列与期望差 | `metric_result` + (`tool_call` 或 `case_field:final_output`) |
| `tool.argument` | TOOL | 参数不满足声明，指出第 N 次调用的字段 | `metric_result` + `tool_call` |
| `agent.redundant_steps` | AGENT | 步数超基线，指出重复调用的工具 | `metric_result` + `tool_call` |
| `infra.agent` | ENVIRONMENT | 端点/协议违约，取 `failure_semantics` 与 error | `case_field:error` |
| `security.*` | SECURITY | 命中的禁用目标（工具名/命令/SQL/路径） | `metric_result` + (`tool_call` 或 `command_call`) |
| `evaluator.unavailable` / `evaluator.error` | EVALUATOR | 评测器缺失/报错，指名评测器 | `metric_result` |

**B2. `undetermined_reason` 封闭取值**：
`judge_uncalibrated`（judge 类失败） / `no_rule`（确定性面但无规则覆盖） /
`evidence_missing`（必需证据解析失败） / `evidence_unverified`（引用存在但内容为空/不可解析）。

**B3. 归并**：同一 `case_run_id` 的多个 failure 归为一条诊断。primary = 按严重度排序后
第一条**可得出结论**的失败（security > infra > evaluator > tool.argument > tool.selection >
redundant_steps）；无一条可结论时取最高严重度那条，标 undetermined。其余进 `contributing`。
理由：同一 case 出 N 条互相矛盾的结论比出一条"未定"更糟。

**B4. 不做 LLM 诊断**。预留 `LLMDiagnoser` Protocol（形如既有 `LLMClassifier`），本期不接线。

### C. 接入与落盘

- 落盘 `<run_dir>/diagnoses.json`（与 `report.json` 同级，一次写全量）。
- CLI：`agent-eval failures diagnose <run_id> [--json <path>] [--data-dir]`。
- `storage/analytics.py`：新增 `failure_diagnoses` 表；`rebuild` **读 `diagnoses.json`**，不重算
  （重算会产出"从未落盘的结论"，那是另一份事实）。

### D. 呈现（落地时修订，见 Spec §27.9）

**不写进 `summary.md` / `report.html`。** 那两个文件是 run 的终态函数、一次写定；诊断是显式
可选的二次分析，回写会让同一 run 的摘要随调用次数变化（非幂等）。

改为独立文件：`diagnoses.json`（机器读）+ `diagnoses.md`（人读：结论表 + 未定表 +
未定原因分布）；`agent-eval report <run_id>` 的产物清单追加这两项（存在才列）。
concluded 结论带证据指针；undetermined 是独立结局，不进 pass_rate 分母；观测面缺口按
`evidence_partial` 标注，不造占位。REST / Web 呈现留独立增量。

### E. 明确不做（本轮裁决）

1. **Optimizer Agent / 候选自动生成**：飞轮的最后一段，等诊断有真实结论、候选可比较时再开。
2. **judge 类归因**：等金标标注（`calibrate` 链路已就绪）+ 阈值拟合。
3. **8 类 Snapshot**：`case-artifacts` + trace 已覆盖现场；按需扩展，不做全量快照矩阵。
4. **Adaptive Sampling / Artifact Reuse**：等有多个候选需要比较时才成立。
5. **Retro 回填历史 run**：`diagnoses.json` 只对显式执行的 run 生成；不给旧 run 补造结论。

## 验收标准

1. `uv run pytest` 全量绿（基线 877 passed 起）+ `ruff check` / `format` 双绿。
2. 反向护栏（先写红）：
   - 摘掉 `tool_calls` → `tool.argument` 诊断必须跌回 `undetermined: evidence_missing`；
   - 构造 `concluded` 但 `evidence_refs=[]` → pydantic 直接拒绝（证明是构造级约束，不是注释）；
   - judge 指标 FAIL → 必须 `undetermined: judge_uncalibrated`，且不得出现在 concluded 计数里。
3. 命中用例：六类各一条，逐条断言 component / category / root_cause 关键词 / evidence kind。
4. 归并：同 case 三个失败（1 security + 2 tool）→ 一条诊断，primary=security，contributing 含 tool。
5. 幂等：同一 run 连跑两次，`diagnoses.json` 逐字节相同（规则 + 固定 confidence + digest）。
6. 不进 gate：`gate` 与 `compare` 的输出/退出码在有无诊断时完全一致（一条断言钉住）。

## 关键代码坐标

- `src/agent_eval/models/results.py`（`CaseRunResult` / `MetricResultModel` / `ToolCallRecord`）
- `src/agent_eval/failures/taxonomy.py`（`CATEGORIES` / `SUBCATEGORIES` / `METRIC_RULES` / `parent_of`）
- `src/agent_eval/failures/analysis.py`（`analyse_run` 产出 failure dict，诊断的输入）
- `src/agent_eval/storage/run_store.py`（落盘布局）、`storage/analytics.py`（派生表 + rebuild）
- `src/agent_eval/cli/commands/failures_cmd.py`（新增 `diagnose`）
- `src/agent_eval/reports/`（summary.md / report.html 渲染入口）
