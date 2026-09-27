# P3-02 Context Builder 交付记录

## 范围

按 `PHASE_3_CONTEXT_BUILDER_PLAN.md` 实现 CTX-01～CTX-08。默认策略仍为 `balanced_v1`；`layered_v1` 需显式选择，并要求 append-only 布局和持久化 SQLite Store。五项展示开关进入配置身份，恢复时验证该身份。

## 实现与证据

| 工作项 | 交付 |
| --- | --- |
| CTX-01 | 冻结分层协议、状态与发布模型；`tests/fixtures/context_builder/offline_acceptance.json` 固定 P3-01 的 2081/2048 样本、长循环输入、三档预算和估计器结果。 |
| CTX-02 | SQLite 不可变 Raw History、64 MiB 任务正文配额、2 MiB 双流采集、分页 `read_history`；不可读与采集不全显式标记。 |
| CTX-03 | 单份 Plan 的稳定 TODO ID、revision 检查、取消和重新打开规则；工具结果、Plan 和 checkpoint 中的权威 Plan 在同一事务提交。 |
| CTX-04 | 显式任务笔记的 MemoryRecord/Source 复用、revision、归档、文件依赖失效与旧修订回读；旧 Memory 检索排除该 kind。 |
| CTX-05 | 执行状态、诊断、验证证据与环境投影；五项开关的展示、界限、序列化和恢复测试。验证结果只标记 `observed/not_classified`，后续写入触发 `needs_recheck`。 |
| CTX-06 | 纯 `ContextBuilder` 的分层选入、token 账单和独立发布；同一状态不重复发布，超长笔记不扩大必需状态。 |
| CTX-07 | 程序块索引驱动的本地 rebase、合法压缩请求、新 epoch、持久化整理意图及响应重放；attempt 输入/输出预留、未知 usage 阻止自动继续、无定价付费路径阻止调用。 |
| CTX-08 | CLI、coding runner、SWE-bench runner 和工具注册入口接入；离线参数矩阵记录继续/暂停、追加、重处理和估算输入，真实缓存命中及费用保留 unknown。 |

## 离线验收

运行 `python benchmarks/report_layered_context.py --output tests/fixtures/context_builder/offline_acceptance.json` 可重建固定证据，过程中不调用 Provider。报告覆盖 2400/8000/24000 普通输入预算、状态上限 256/512、陈旧发布比例 10%/20% 及仅受硬上限约束的对照。默认 512/20% 在两组 100 步输入中均完成且视图占用未超过预算。此数据只说明序列化估计与协议正确性，不说明真实 cache hit 或费用下降。

本地 FakeProvider 覆盖正常运行、压缩换 epoch、摘要响应后新 checkpoint 前后恢复、五项开关各自关闭后的恢复、预算不足时不调用 Provider、显式未知 usage 和缺少定价时停止。采集后、工具结果提交前崩溃时沿用 Effect 恢复语义：无持久化结果则进入 `recovery_required`，不猜测工具结果或重复模型请求。全量测试结果为 1139 passed、4 skipped、2 xfailed；Ruff 规则检查、mypy、`git diff --check` 均通过。Linux Docker 的大日志、取消、超时验收仍需在可用 Docker 环境运行；当前 Windows Docker daemon 不可用。真实 Provider 成本和 P3-06 收益评测未执行，也没有调用付费题目。

P3-03 的诊断建议、P3-05 的验证分类仍按各自专项提供；本模块不把 `not_classified` 解释为测试通过。原有 P3-03/P3-04 两项严格 xfail 保持不变。
