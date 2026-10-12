# 默认任务记忆简化方案与交付记录

## Goal

新建默认 `append_only + harness_v1` 任务停止自动构建语义事实库：不再将工具输出中的赋值行识别成长期事实，不判定事实覆盖关系，不收集并向模型回灌全部失效旧值。上下文继续使用原始历史、压缩摘要和有预算的任务内工作记录。

直接问题来自默认 baseline 的离线预检查：8,000 窗口下，重复 `audit-row=...` 日志被当成同一变量反复更新，3 次读取产生 93 条失效值；重建快照达到 2,821 单位，超过 765 的独立上限，压缩请求尚未发出就被暂停。

本轮简化的是自动语义事实生命周期，而非删除历史证据。已有 `layered_v1` 的执行状态、TODO、task notes、历史读取和上下文构建继续使用其原有实现；该路径本来就不创建旧 `MemoryManager`。默认 harness 的任务内工作记录仍不是 layered 状态栏，本轮不将两条上下文协议强行合并。

## Design

### 成熟机制参考

- Claude Code 使用可编辑记忆文件和有界索引，详细记录按需读取，合并或删除过时条目：[官方文档](https://code.claude.com/docs/en/memory#how-it-works)。本轮采用“当前任务只提供有界的有用内容”的原则，不引入跨 session 文件记忆。
- Mem0 将当前记忆更新与修改历史查询分离：[更新](https://docs.mem0.ai/core-concepts/memory-operations/update)、[历史](https://docs.mem0.ai/api-reference/memory/history-memory)。本轮保留审计记录，不将审计历史转成必须完整注入的失效清单。
- Zep / Graphiti 支持事实有效期和按时间过滤：[事实失效](https://help.getzep.com/v2/concepts)、[检索过滤](https://help.getzep.com/searching-the-graph)。这些是未来跨 session 事实管理可复用的能力；当前不安装图数据库或增加事实裁判模型。
- DeepSeek harness 本地 `packages/compaction/compaction-basic/src/region.ts` 以摘要替换历史区间，保留近期完整消息；默认 harness 继续保留已经实现的提前触发、近期原文保留及持久化恢复链路。

上述系统不保证事实判断绝不出错。这里复用职责分离和按需提供上下文的做法，未直接移植其依赖或代码。

### 策略与生命周期

在现有 `MemoryManagerSnapshot` 上增加 `memory_policy`：

| 值 | 适用范围 | 行为 |
| --- | --- | --- |
| `task_local_v1` | 新建默认 harness 任务 | 不创建 SemanticMemoryManager；不进行工作记录向语义事实的自动提升；不召回语义记录；失效清单恒为空 |
| `legacy_v1` | 显式 baseline/balanced 及既有 checkpoint | 保留原有行为，用于兼容及既有实验复现 |

新任务在 `AgentRuntime._run_owned` 选择策略，第一次 checkpoint 即持久化。恢复以 snapshot 中的策略为准，不因程序默认值改变而切换。历史 snapshot 缺少该字段时按 `legacy_v1` 解析，序列化 legacy 时省略该默认字段，保留旧数据形状。不增加用户侧开关或新 CLI 参数。

任务内继续保留：

- 原始请求、工具结果、effect、checkpoint 和事件审计；
- 原有有预算工作记录，包括目标、约束、读取路径、近期结果和错误；
- 有来源的任务内 episode，包括验证结果和恢复信息；
- 现有摘要、近期消息保留和压缩前后长度校验。

Task notes 不走旧自动记忆检索，继续由现有 layered ContextBuilder 管理。简化策略下已有语义记录也不会参与检索或自动压缩；数据不被删除。原始历史可能同时包含新旧观察，时序及摘要仍负责表达更新，这不是严格事实真值保证。

预算不扩大，快照超限保护不移除：本轮消除全量失效值这项不必要负担，不承诺任何窗口都能容纳任意数量的必需信息。

## Implementation Tasks

### TASK-01：冻结任务内记忆策略与恢复语义

**Goal**：默认新任务采用简化路径，既有任务安全恢复。

**Files / Symbols**：

- `src/patchloop/memory/manager.py`：`MemoryManagerSnapshot`、构造函数、`snapshot`。
- `src/patchloop/runtime.py`：新任务初始化和现有恢复调用。

**Changes**：增加上述两个策略值；snapshot 优先于构造默认值；新建 harness 显式选择 `task_local_v1`。不迁移运行中的旧任务，不修改其已发送前缀、publication 或待恢复请求。

**Tests / Done When**：新任务 checkpoint 含 `task_local_v1`；序列化后重建仍使用该策略；无字段旧 snapshot 恢复为 legacy，工具重放不重复写入记录。

### TASK-02：停用默认语义抽取、提升及失效发布

**Goal**：工具日志不再触发独立事实库与无限失效清单。

**Files / Symbols**：

- `src/patchloop/memory/manager.py`：`ingest_initial`、`ingest_tool`、`retrieve`、`inactive_context_values`、`_maybe_compress`。
- `src/patchloop/memory/working.py`：工作记录自动提升入口。

**Changes**：task_local 不实例化语义管理器；跳过初始约束/工具结果的语义写入；关闭验证与已完成计划的自动记忆提升，验证证据仍通过 episode 和原始工具结果保留；检索及记录压缩排除 semantic；不生成失效清单。保留 legacy 实现用于明确选择的旧策略和恢复，不新增平行检索器或压缩器。

**Tests / Done When**：多行同名赋值不会产生 semantic、superseded 或 invalidated 值；运行验证工具仍生成 episode；目标约束仍可召回；legacy 用例继续通过。

### TASK-03：小窗口回归与边界验证

**Goal**：覆盖本次发现的真实阻塞触发条件，验证简化没有破坏压缩恢复。

**Files / Symbols**：

- `tests/unit/test_memory_manager.py`、现有工作记忆单元测试。
- `tests/integration/test_prompt_prefix_recovery.py`、`tests/integration/test_harness_baseline_smoke.py`。
- `README.md` 的默认 baseline 与记忆说明。

**Changes**：使用 8,000 窗口和重复键值审计日志构造离线回归，保留原触发因素；验证任务可压缩继续、无语义失效记录。复用已有恢复测试覆盖摘要保存后重启、新策略持久化及旧策略恢复。更新 README 明确默认行为与兼容模式。

**Tests / Done When**：新回归、直接受影响的记忆/压缩恢复用例通过；不重跑无关 benchmark 或真实模型实验。

## Final Verification

仅运行上述文件及必要的已有 layered 状态/笔记保持用例。检查 Ruff 与 diff；失败后只重跑修复影响的用例。真实模型验收需要单独授权，本轮不调用服务器或模型。此前真实 smoke 结果仍属于修改前代码，不能视作本次修改已通过真实模型验证。

## 交付记录

2026-10-12 已完成 TASK-01 至 TASK-03。

- 新建 harness 任务写入 `memory_manager.memory_policy=task_local_v1`，不实例化语义管理器；旧 snapshot 未增加字段时，恢复和序列化仍维持 legacy 形状。
- 工作记录的自动提升可以由其所属管理器关闭；关闭后不写入计划/验证语义记忆，也不会因为反复遇到已完成计划项而清空近期事件。任务内 episode 和原始证据继续保留。
- task_local 的检索与自动记录压缩排除 semantic，失效清单为空；旧记录保留在数据库中，不进行破坏性迁移。
- README 已说明默认与旧任务的行为边界。`layered_v1` 状态、笔记和历史工具实现没有改变，因此未补测这些不受影响的场景。

验证结果：

```text
pytest tests/unit/test_memory_manager.py
       tests/unit/test_working_memory.py
       tests/integration/test_task_local_memory_runtime.py
       tests/integration/test_harness_baseline_smoke.py
       tests/integration/test_prompt_prefix_recovery.py
48 passed

pytest tests/unit/test_working_memory.py::test_completed_phase_and_verification_are_promoted_once
2 passed（修正关闭提升后的近期事件保留边界，覆盖开启/关闭两种情况）
```

两批共有 49 个不同用例。测试包括旧 snapshot 缺字段兼容、恢复策略冻结、重复事件幂等、验证证据保留、存储语义记录的召回隔离、默认压缩前缀与中断恢复。新增小窗口回归保持 8,000 窗口、12 个文件、每文件 32 行重复 `audit-row=...`：任务完成，12 次读取，3 次压缩，重建长度为 3,274 / 3,340 / 3,023 本地单位，semantic 写入和失效清单均为空，无 `memory_snapshot_limit_exceeded`。

Ruff、diff 检查通过；`mypy --follow-imports=silent` 对修改的两个记忆模块检查通过。原始离线诊断位于 `.patchloop/pytest-task-local-v1/` 和 `.patchloop/pytest-task-local-v2/`。没有运行真实模型、服务器实验或全量测试；尚未提交 Git。

## 后续真实模型验收（2026-10-12）

用户随后授权在 `lab-pc` 运行受本次修改影响的真实测试，并要求不重跑已通过且未修改的场景。本轮仅执行 `task_local` 小窗口场景，复用 `benchmarks/harness_baseline_smoke.py`，没有重跑此前 32,000 窗口 baseline，也没有运行 TODO、task notes、检索、sandbox 或 benchmark 评测。未修改生产代码。

### 配置与验收范围

- 服务器：`glinfen@lab-pc`；OpenAI-compatible `local-openai` / `gpt-6.1-sol`，通过 SSH 回连本地代理。
- 使用当前工作区源码，基于 `3491dc1`，包含尚未提交的改动；610 个源码/测试/配置文件逐项哈希校验通过。准确版本以归档 `source-manifest.json` 为准，不能仅用 HEAD 标识本轮实现。
- 默认 `harness_v1` 与 `task_local_v1`；8,000 本地估算单位窗口，单次生成上限 8,192 provider tokens，无实验选档覆盖。
- 顺序读取 12 个文件，每个文件 32 行重复 `audit-row=...` 日志，保留此前触发语义失效堆积的输入形态；最终回答 owner、更新后的 TTL 和结束标记。
- 首次摘要响应落盘后主动中断一次，随后恢复，验证新记忆策略持久化与已保存摘要复用。这是本轮改动的直接依赖，不另跑一套已通过的恢复场景。
- 真实调用前只运行新增 runner 分支的离线用例：`tests/integration/test_harness_baseline_smoke.py::test_live_runner_requires_compaction_and_reuses_durable_summary[task_local]`，结果 **1 passed**；Ruff、格式与 diff 检查通过。未重复此前 49 个离线用例。

### 结果与边界

`live-v1` 的首次模型请求返回 HTTP 502，尚未读取文件或触发压缩。保留这次失败证据，在源码和配置不变的情况下重试一次；`live-v2` 于北京时间 12:32:34 至 12:35:20 完成。

**本轮 17 项工程检查全部通过。** 12 个文件按顺序各读取一次，工具执行无失败；13 次普通模型请求和 4 次摘要请求，共 17 次。首次摘要保存后的恢复未重新发送该请求，恢复后仍采用 `task_local_v1`。

- semantic 创建与 superseded 计数均为 0，存储中没有 semantic 记录。
- 各压缩决策的失效值数量与最终发布失效清单均为 0；没有 `memory_snapshot_limit_exceeded`。
- 压缩请求保留前次普通请求的消息/工具前缀；下一 epoch 只包含一份当前摘要，生成预算沿用任务配置。

以下长度均为本地估算单位，不是 API 实际计费 tokens。普通发送上限为 7,653，软触发线为 6,122，摘要目标上限为 1,913。

| 压缩次数 | 待处理候选长度 | 重建后长度 | 摘要长度 |
| --- | ---: | ---: | ---: |
| 1 | 6,162 | 4,117 | 780 |
| 2 | 8,410 | 4,345 | 1,144 |
| 3 | 8,510 | 4,340 | 1,259 |
| 4 | 8,281 | 4,538 | 1,421 |

后三次触发前，软压缩退避期间累积的候选上下文超过普通发送上限，系统先压缩再继续；这些数字是待处理候选长度，不代表超限普通请求被发送给 provider。四次重建均回到上限内，没有因此阻塞。

本场景四次压缩均未保留旧 epoch 的完整工具消息组：单组大小超过小窗口下 16% 的近期原文预算。这是既有按完整消息组取舍的边界，运行前就未将“必须保留至少一组”列为此场景通过条件；原始证据仍存储在本地。近期原文保留机制此前已有独立真实验收，本轮没有借此声称重新验证该能力。

答案中要求的三个值正确：`owner=northgate`、`ttl_seconds=211`、`final_marker=BASELINE-END-7429`。模型额外返回 `sources`，因此 `fixture_answer_matches=false`，而 `requested_answer_values_match=true`。这是输出字段约束偏差，不影响本次工程检查，但没有把它改记为严格答案通过。未进行独立语义审核，也不能从三个字段正确推断长任务摘要完全保真。

成功运行报告输入 **80,963 tokens**、输出 **4,162 tokens**，缓存命中 **44,288 tokens（54.70%）**，无用量未知请求。另一次 HTTP 502 请求的用量未知，不能算作零消耗。配置中的价格仅用于预算预留，不是实际账单，因此本轮实际费用仍未知。

### 证据与清理

- 本地：`.patchloop/task-local-live-20261012/results/`，包含两次运行、请求捕获、trace、SQLite、task result、`engineering-checks.json`、源码清单及 `audit.json`。
- 服务器：`/home/glinfen/patchloop-task-local-20261012/`，保留源码和实验结果便于复核。
- 已同步 `results.tar.gz`，两端 SHA-256 一致：`aa45416c3f7c313438506ed1ea711b54dd42a0fb841b9afbddf3a6b1eec30d7c`。
- 归档凭据扫描通过；服务器与本地临时 `credential.env` 均已删除，SSH 代理隧道已关闭，原始项目 `.env` 保留。

本次验收支持“默认新任务不再因重复赋值日志生成全量语义失效清单，并能在该小窗口场景完成压缩及恢复”。它不覆盖任意小窗口、无限日志或摘要语义正确性的普遍保证。相关场景通过后停止测试，没有追加模型调用；尚未提交 Git。
