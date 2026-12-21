# Workspace Index - runstone

> Journal tracking for AI development sessions.

---

## Current Status

<!-- @@@auto:current-status -->
- **Active File**: `journal-1.md`
- **Total Sessions**: 23
- **Last Active**: 2026-12-21
<!-- @@@/auto:current-status -->

---

## Active Documents

<!-- @@@auto:active-documents -->
| File | Lines | Status |
|------|-------|--------|
| `journal-1.md` | ~1375 | Active |
<!-- @@@/auto:active-documents -->

---

## Session History

<!-- @@@auto:session-history -->
| # | Date | Title | Commits | Branch |
|---|------|-------|---------|--------|
| 23 | 2026-12-21 | 评审修复：POSIX 只读位 / runs 边界 / 非对象 JSON | `84a4815` | `main` |
| 22 | 2026-12-21 | ruff 格式收口 + 落盘 schema 版本（Spec §30） | `3840377`, `e029e0a` | `main` |
| 21 | 2026-12-21 | 现场清理可见 + storage gc + 逻辑字节数（Spec §29 / §29.4） | `7baf97d`, `e736709` | `main` |
| 20 | 2026-12-08 | 诊断结论层（failure diagnosis）：从失败分类到有证据的根因 | `d1df746` | `main` |
| 19 | 2026-10-29 | 评测版本指纹绑定校准链 + 校准标注升级（Spec §26.8） | `473bf1a`, `6b63f55` | `main` |
| 18 | 2026-10-10 | chatbot-core 1.1.0 评测集扩容（8 条新 case） | `dfca56b` | `main` |
| 17 | 2026-10-10 | Push + CI 首跑修复：fastapi 进 dev 组 | `b7ca8da` | `main` |
| 16 | 2026-10-09 | Review: b7f1427..9b30df8 修复收口（含复审抓出的 C04/C05 丢失） | `3a274fe` | `main` |
| 15 | 2026-10-09 | B1+B3.1-3: CI gate wiring, pass^k, production loop | `fce806a` | `main` |
| 14 | 2026-09-30 | C 类专用评测集落地：三轮真机全量 + 四处接线缺陷回修 | `e06033d`, `9505131`, `b7eb081` | `main` |
| 13 | 2026-09-30 | 审批续跑闭环联调验证（change-plan 未覆盖清单第 1 项关闭） | - | `main` |
| 12 | 2026-09-30 | Mimosa L2 复查定性：3 条 SQL 注入告警是被测 agent 的评测产物，非本轮 diff | - | `main` |
| 11 | 2026-09-30 | 联调实测修复：token usage scope 警告的真实根因链与两个额外缺陷 | `55d3db8`, `407c21e`, `3e4a515`, `a8a6fa9`, `ab9b74a` | `main` |
| 10 | 2026-09-29 | §22.12 两项建议项收口：定义层解析开销与 junit skipped 覆盖 | `d1b3f4b` | `main` |
| 9 | 2026-09-29 | 剩余缺口收口——发现 1、发现 4、§92 | `d20d28a` | `main` |
| 8 | 2026-09-29 | 收尾批次——发现 2 修复、§19 Challenge Set、§40 Nightly Profile | `badfb76` | `main` |
| 7 | 2026-09-28 | ebf408c 评审复核与修复（review-workflow） | `830d191` | `main` |
| 6 | 2026-09-28 | 全量契约审计与修复：judge 链路 / 门禁保真 / 静默丢弃 | `ebf408c` | `main` |
| 5 | 2026-09-28 | case-artifacts 评审修复：记账显式化、无界读与漏判消除 | `f9d4748` | `main` |
| 4 | 2026-09-28 | 批次一~三：8 个缺口任务全部落地（门禁/体量/扩展面） | `ea162a3`, `38f3ad8`, `9baed6a`, `2604520`, `c612c74`, `c1c5707`, `2714f76`, `fa5f79b` | `main` |
| 3 | 2026-09-24 | 缺口任务清单：9 项遗留建为 Trellis 任务 | `2e645a5` | `main` |
| 2 | 2026-09-23 | P0 实现 review 修复 + 双批次提交 | `83be168` | `main` |
| 1 | 2026-09-23 | P0 核心执行链路实现 | wip | `main` |
<!-- @@@/auto:session-history -->

---

## Notes

- Sessions are appended to journal files
- New journal file created when current exceeds 2000 lines
- Use `add_session.py` to record sessions