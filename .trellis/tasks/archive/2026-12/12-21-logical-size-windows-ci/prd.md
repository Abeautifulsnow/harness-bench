# PRD：快照字节数取逻辑长度 + Windows CI

- 任务目录：`.trellis/tasks/12-21-logical-size-windows-ci/`
- 需求源：2026-12-21 审计实测（承接 `12-21-artifact-hygiene` 的"明确不做 #2"）。
  本机透明加密（DLP）让 `python.exe` 看到 `st_size = 实际 + 4096`（11 字节文件报 4107）：
  `test_artifacts.py` 的 4 条 size 断言恒红；`files.changes.txt` 里的字节数与
  截断说明偏大 4 KB/文件。
- 契约基线：Spec 新增 §29.4（本批回写，版本头 V2.9 不变——同一批次内顺延小节）。

## 定位与边界

1. **只改"字节数怎么来"，不改比对语义**：摘要仍是全文件 sha256[:16]，
   added / modified / deleted 判定不变；
2. **不为了报尺寸全读大文件**：`_manifest` 本来就要全文件读一遍算摘要，计数搭车，
   IO 不增加；preview 端点的 `cap+1` 约束不动；
3. **preview 的 `bytes` 有已知边界**：文件大于 `cap+1` 时只能取 `st_size`（不可能为了
   报尺寸再全读一遍），DLP 主机上仍偏大。这一条写进契约，**不**用"把偏移写进断言"
   的方式掩盖；
4. 不引依赖、不改报告 schema、不动 API 响应字段。

## 交付范围

### A. `filesystem_fixture._signature`

```python
def _signature(path: Path) -> Signature | None:
    """(逻辑字节数, 摘要)：一次流式读取同时计数与摘要。"""
```

- 逐块 `read` + `update`，`size += len(chunk)`；
- 读失败（OSError）退回 `st_size` + 摘要 `"unreadable"`（与既有的"读不到但存在"
  语义一致）；`st_size` 也失败（并发删除）返回 `None`，`_manifest` 跳过该条目
  （与旧行为一致，避免把消失的文件记成 0 字节的"modified"）。

### B. `_manifest` 改用它

`_changes_artifact` / 截断说明的字节数随之变成逻辑长度；`_size_for` 无需改动。

### C. preview：读全时按内容长度报 `bytes`

`routers/runs.py` 的预览端点：`len(raw) <= cap` 时 `bytes = len(raw)`（整份文件已读到，
没有理由再信 `st_size`）；只有 `len(raw) > cap`（只读了 cap+1 字节）才退回 `st_size`。
API 字段与语义不变，只让"读全"这一分支在 DLP 主机上也准确。

### D. Windows CI

`.github/workflows/ci.yml` 新增 `checks-windows`（`windows-latest`，`uv sync` +
`uv run pytest -q`，timeout 30）。理由：开发机是 Windows，路径分隔、只读位、
目录清理的差异只有同平台才暴露——2026-12-21 的 262 MB 残留就是 Linux CI 全绿、
Windows 上删不掉的形态。

### E. 测试

- 单测：monkeypatch `Path.stat` 返回 `st_size + 4096`，断言 `_manifest` 的尺寸
  仍等于内容长度（"stat 撒谎时也取逻辑长度"）；
- 既有 `test_reports_added_modified_and_deleted` / `test_large_file_is_truncated_and_says_so`
  在本机 DLP 下转绿；
- 两条 preview size 断言：`exact-cap` 转为绿（cap 内读了全文件），`cap-plus-one` 仍红
  ——那是"文件大于 cap+1 只能信 stat"的已知边界，保持红并登记。

## 验收

- `tests/test_artifacts.py` 本机从 4 红降到 1 红（仅 `cap-plus-one`）；
- 新增单测在"stat 多 4096"下为绿，把 `_signature` 换回 `st_size` 立刻变红；
- 全量 pytest（本机）与改动文件 ruff 干净；CI 配置人工核对（jobs/steps 语法与缩进）。

## 明确不做

- preview `bytes` 的契约变更（要回答"大文件的真实尺寸怎么拿"——全读或引入
  受限探测，属独立增量）；
- 把 DLP 的 +4096 偏移写进产品代码或测试断言（那是把一台机器的环境烧死进契约）。
