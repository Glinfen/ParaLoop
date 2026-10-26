# P3：工具失败反馈、重规划与 TODO 门禁优化方案

日期：2026-10-18；审查修复更新：2026-10-19。状态：TASK-01～TASK-05 本地开发与定向验收完成；批次取消计数与恢复报告已修复，旧策略兼容性对照证据已补齐。未启动真实模型、benchmark 或服务器实验。旧 golden 基线差异见第 7 节，本次修复与可复查证据见第 8 节。

本方案替代 [P3-03 工具恢复方案](PHASE_3_TOOL_RECOVERY_PLAN.md)中面向**新任务**的重复失败终止、强制重规划部分，保留其结构化错误、诊断引用、事务提交和恢复能力。旧任务继续使用冻结的旧行为。

## 1. Goal

将普通工具失败变成模型下一轮可以使用的反馈，不再通过“失败三次”“重规划超过五次”“没有更新 TODO”等规则，提前截断仍可继续的修复过程。是否还有预算由运行预算决定，是否允许执行由权限与副作用安全规则决定，下一步如何修复由模型决定。

本轮修复范围核对实验的六格失败提供了以下依据，原始结果见本地归档 `artifacts/repair-scope-luna-lab-pc-20261018/trajectory-review/`：

| 实验格 | 已观察到的情况 | 本方案解决的机制问题 |
| --- | --- | --- |
| astropy-13977 A | 初次补建 TODO 也消耗重规划计数，后续测试失败又要求更新，最终第六次触发终止 | 不把更新计划当成稀缺执行额度 |
| astropy-13977 B | 修改了实现后重跑同一测试命令，不同失败仍累计到同一组 | 相同命令不等于相同代码状态，更不等于没有进展 |
| pytest-10051 A/B | 有模型理解错误、削弱自写测试和错误 API 等真实问题；第三次错误后均无法继续获取下一轮反馈 | 允许继续纠错，但不承诺模型一定能纠正 |
| sphinx-7590 A | 不同修复阶段的 `replan_required` 累计，已经成功更新 TODO 也未解除旧故障组 | 删除这一工作流门禁，避免门禁自身成为失败原因 |
| sphinx-7590 B | 模型连续抄错 TODO UUID；辅助记录的错误挡住了实际代码修复 | TODO 调用失败只影响该次 TODO 更新 |

这些轨迹不能证明解除限制就能解对题目。模型错误与机制阻碍同时存在；本轮目标是让后续表现评估不再被这些粗糙门禁混淆。

**范围**：失败计数与终止规则、重复调用拦截、TODO/重规划门禁、对应提示词、恢复与报告接线、定向回归。

**不做**：更换模型或 reasoning effort；改动修复范围核对 A/B 提示词；重新设计 TODO ID/数据库；引入第二个模型判定进展；自动修复测试；扩展上下文压缩；自动重启已归档失败任务；本轮直接启动 benchmark。

## 2. Design

### 2.1 成熟实现的调查结论

调研日期为 2026-10-18。Codex 源码固定到 `8c076942cb70fba8e5c4732c23f1faabc4aed484`；本地 DeepSeek Harness 固定到 `5badb15009ae1756c3afe0ae0cef1faafc290ccc`，所查工作区无修改。Claude Code 运行核心未完整开源，下面只把官方文档明确说明的行为作为事实。

| 方面 | Codex | Claude Code / Agent SDK | DeepSeek Harness |
| --- | --- | --- | --- |
| 普通工具错误 | 工具错误区分 `RespondToModel` 与 `Fatal`；前者成为模型可见的失败结果，后者才上传为运行错误。见 [错误类型](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/tools/src/function_call_error.rs)、[结果处理](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/core/src/tools/parallel.rs#L100) | 官方说明工具错误会反馈给模型；`PostToolUseFailure` 能附加上下文。命令非零退出携带退出码和输出。见 [工具失败钩子](https://code.claude.com/docs/en/hooks#posttoolusefailure) | 工具执行异常转换为 `isError: true` 的结果，追加后继续循环。见 [工具执行](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/core/tools/src/index.ts)、[批量结果提交](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/core/agent-loop/src/tool-calls.ts) |
| 反复失败怎么办 | 审阅的普通工具派发、结果处理和主循环中，未发现统一的“三次工具失败/五次改计划就结束”计数器；工具反馈推动后续模型请求。见 [主循环](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/core/src/session/turn.rs) | 官方描述的是观察错误、调整、再验证的循环；SDK 提供 `max_turns`、`max_budget_usd` 等总量限制，不能据此断言内部不存在其他检测。见 [运行方式](https://code.claude.com/docs/en/how-claude-code-works)、[SDK 循环与限制](https://code.claude.com/docs/en/agent-sdk/agent-loop) | 所查循环不按普通工具错误次数停止；无工具调用、明确结束结果、取消、钩子或运行错误等控制结束。工具的 `isError` 与 `concludesTurn` 分开。见 [agent.ts](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/core/agent-loop/src/agent.ts) |
| TODO 是否为执行前提 | `update_plan` 接收步骤与状态，发送计划更新事件；不是写文件/执行命令的授权凭证。这里的 checklist 与权限上的 Plan mode 不同。见 [工具实现](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/core/src/tools/handlers/plan.rs)、[输入类型](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/protocol/src/plan_tool.rs) | 官方文档明确部分模型默认不提供任务工具，也可完成工作；任务列表按任务复杂程度使用，不能理解成所有工具执行的强制前置步骤。见 [任务跟踪](https://code.claude.com/docs/en/agent-sdk/todo-tracking) | `todo_write` 整表替换 `content/status`，服务端保存最新投影；该插件未给代码和测试工具注册 TODO 前置门禁。见 [TODO 插件](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/todo/tool-todo/src/index.ts) |
| 自动重试和权限 | 沙箱拒绝后的重试由专门的审批/沙箱编排负责，可能需要重新审批；不是测试失败后无条件重放。见 [orchestrator.rs](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/core/src/tools/orchestrator.rs) | 权限控制与工具反馈、任务列表各自承担不同职责。可配置钩子增加门禁，不等于产品统一强制 TODO。见 [权限和执行流程](https://code.claude.com/docs/en/how-claude-code-works) | LLM 请求重试有独立插件和策略；工具异常反馈不等同于重发写操作。见 [LLM retry](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/llm/llm-retry/src/types.ts) |

上述“未发现”仅指审阅的公开实现路径，不是对所有产品版本、扩展和隐藏实现的保证。Claude Code 最佳实践中“多次纠正后清理会话”的建议是使用者操作建议，不是可以复用为自动失败计数器的证据。见 [最佳实践](https://code.claude.com/docs/en/best-practices)。

**采用的成熟设计**：普通失败返回模型，致命错误与资源控制独立，TODO 是辅助记录。复用的是控制流设计，直接落在 PatchLoop 已有抽象中；不引入这些项目的整套运行框架或新依赖。

### 2.2 当前实际控制点

检查基于本地 `a26f551` 及当前工作区实现。不能只移除一个 `max_repeated_errors` 判断：

| 位置 | 当前行为 | 新策略行为 |
| --- | --- | --- |
| `execution/tool_recovery.py:observe_committed_result` | 按工具、失败码、资源等分组；默认第三次发出 `retry_limit_reached` | 分组用于诊断统计，不产生失败次数终止事件 |
| `execution/run_policies.py:observe_result` | 旧契约按错误指纹累计；所有契约仍有累计工具失败超过 10 次的限制 | 保留统计，取消这两项终止判断 |
| `execution/run_policies.py:observe_action` | 连续相同工具调用批次默认第三次即在执行前阻止 | 相同调用允许正常校验与执行，由总预算约束 |
| `runtime.py` 正常执行与 `_advance_once` 恢复路径 | 消费恢复计数，达到阈值直接 `_fail`；重规划超过 5 次也终止 | 两条入口一致，不按以上计数结束任务 |
| `tools/gateway.py:ToolPolicy` 及 Gateway 多入口 | 无计划或 `requires_replan` 拦截写入/执行；测试失败可设置该标记 | TODO 不作为代码工具的前置门禁 |
| `execution/tool_execution.py:execute_or_replay` / `block_repeated_effect` | episodic memory 可拦截曾失败的精确调用 | 历史失败可以保留为证据，不授予拦截权 |
| `runtime.py:_supersede_response_for_inputs` | 新用户输入废弃旧响应后设置 `requires_replan` | 继续废弃旧响应、接收新输入，但不强制更新 TODO 才能继续 |

当前恢复分组不等于“连续失败”：读文件或更新计划不会清零，部分控制类失败也不会被后续计划更新解除。继续完善“什么算进展”的判定会引入版本关联、语义比较和状态机复杂度。本轮不修补这套判定来维持硬门禁，直接解除它的终止权限。

### 2.3 采用一个冻结的运行策略

新增 `TaskExecutionConfig.tool_recovery_policy`：

```python
Literal["legacy_limits_v1", "feedback_v1"]
```

- **`legacy_limits_v1`**：保留上述旧计数和门禁，供历史任务恢复与旧实验复现。
- **`feedback_v1`**：普通失败仅反馈，取消失败次数、重复调用和重规划额度终止；TODO 不门禁。

复用 `TaskExecutionConfig.for_new_task()` 的现有“新任务默认值与历史 JSON 默认值分离”设计：新产品任务默认 `feedback_v1`；反序列化缺失字段的旧任务默认 `legacy_limits_v1`，且序列化省略旧默认值。字段冻结，一次 Task 内不能切换。

`tool_contract_version` 继续决定参数/错误结构，`todo_policy` 继续决定 TODO 展示与原有局部规则；新增字段只决定运行恢复控制。在 `feedback_v1` 下，TODO 门禁统一关闭，不能让 `todo_policy=legacy_v1` 又把它打开。新策略适用于两个现有工具契约，不要求借此切换工具 schema 或上下文布局。

增加这一个策略字段是为保护已有检查点、审批指纹和实验身份。不得再引入独立的“第三次提醒”“第五次强制反思”“第 N 次换模型”等开关。

### 2.4 反馈、停止与重试的边界

| 情况 | `feedback_v1` 行为 |
| --- | --- |
| 测试断言失败、命令非零退出、语法错误 | 失败结果入历史，保留退出码、诊断和验证事实；模型可阅读、修改、重测 |
| 参数错误、路径不存在、精确编辑失配、TODO ID/版本错误 | 本次调用失败且不产生非法修改；给已有的纠正信息，下一轮可修正该调用或先做其他合法工作 |
| 多次相同命令/相同错误 | 计数用于分析；仍须经过每次正常参数、权限、审批和文件状态检查。没有程序自动重试 |
| 权限拒绝、路径越界、审批拒绝 | 该操作保持拒绝，不自动提权或重发；模型可以继续允许范围内的工作 |
| 待审批、用户暂停/取消 | 继续遵循既有暂停/取消流程；不按“普通反馈”偷偷继续执行 |
| 副作用结果未知、租约丢失、持久化不一致、未结算请求 | 继续由现有恢复与安全状态机处理；不能把不确定的写操作当成普通失败重发 |
| 总步数、运行时间、已配置的逻辑工具数、累计输入/输出/费用预算耗尽 | 保留既有预算控制和终态/暂停语义，不额外赠送修复额度 |
| 单次命令超时 | 先由已有执行器停止/确认该次执行结果；确认结束的超时可以反馈。结果未知时走恢复规则 |
| Provider 网络失败 | 保持现有传输重试配置，包括本实验使用的间隔 60 秒、最多重试 2 次；不能挪用成逻辑工具重试次数 |

本轮不调高总步数、时长或其他真实资源额度。允许同一个测试失败三次后继续，不等于无限循环。总预算可能在最后一条失败反馈后耗尽，此时仍可停止；正确的停止原因应是实际预算耗尽。

### 2.5 修改后的流程

```text
模型提出工具调用
  → 参数 / 权限 / 审批 / 文件前置条件检查
  → 执行或产生明确的拒绝、参数失败结果
  → 按既有事务提交结果、Effect、诊断与必要状态
  → 统计已提交的逻辑调用；普通失败不触发任务终止
  → 按既有批处理规则发布配对完整的工具消息
  → 保存原有 checkpoint
  → 总预算与恢复安全检查允许时，发起下一轮模型请求
  → 模型选择继续诊断、修改、验证、更新 TODO 或报告无法完成
```

这是沿用现有提交边界的控制流调整，不是把执行、落库和发布重新排列。安全暂停和资源耗尽仍可以在各自已有边界中断；本轮移除的是普通失败阈值造成的提前返回。

TODO 更新始终是可选辅助动作。TODO 全部完成不自动结束任务，TODO 未完成也不禁止最终回答；保留已经实现的“模型最终回答 + 原有验证/完成策略”路径，不再增加新的 TODO 完成门禁。模型结束与官方测试是否通过仍是两个指标。

## 3. Implementation Tasks

### TASK-01：冻结策略并接入创建、工具绑定与实验配置

**Goal**：新任务选择新行为，旧记录和旧实验继续保持原样。

**Files / Symbols**

```text
src/patchloop/domain.py
  TaskExecutionConfig / for_new_task
src/patchloop/tools/base.py
  ToolContext
src/patchloop/tools/gateway.py
  ToolPolicy.version
src/patchloop/execution/bootstrap.py
  reset_tool_context / restore_tool_context
src/patchloop/runtime.py
  新任务与恢复入口的 Gateway / Policy 绑定
src/patchloop/cli.py
  run / session start / benchmark-code / tools 的配置入口
benchmarks/run_swebench.py
benchmarks/run_component_ablation.py
tests/acceptance/run_real_sandbox_matrix.py
```

**Changes**

1. 实现 2.3 节的枚举、历史默认值、冻结字段与新任务默认值；不复用 `tool_contract_version` 来隐式切换控制流。
2. 将冻结值从 Task 绑定到 ToolContext 与 ToolPolicy；正常执行、恢复、直接 Gateway 执行和配置预览必须看到同一个值。供无 Task 的低层调用使用的默认值保持 legacy，避免悄悄改变旧接口语义。
3. `ToolPolicy.version` 仅在非 legacy 策略下加入该字段；旧策略哈希输入保持不变。沿用已有配置/Policy 指纹绑定 Effect 的机制，不另建审批系统。
4. CLI 产品任务增加 `--tool-recovery-policy` 可选覆盖，省略时走 `for_new_task()`。恢复入口不得提供中途覆盖。工具列表预览应展示所选策略下的提示词/工具说明。
5. SWE-bench 和已有实验 runner 保持旧默认/旧协议为 legacy；新实验必须显式指定 `--tool-recovery-policy feedback_v1`，写入配置快照、命令和运行身份。旧协议缺字段明确解析为 legacy，不受产品默认值变化影响。验收 runner 也显式绑定策略，不依赖偶然默认值。
6. 不修改已归档的 `repair-scope-v1` 协议、source manifest 或 A/B 文本。新策略的真实验证另建运行身份，不能用原目录覆盖旧失败格。

**Tests / Done When**

- 扩展 `tests/unit/test_domain.py`：历史 JSON 往返不多字段；新任务为 feedback；显式 legacy 生效；非法值拒绝，字段不可修改。
- 在现有 CLI、component ablation 测试增加代表性用例：配置从 CLI 到 Task/Policy 一致；旧协议 dry-run 仍为 legacy，新运行显式携带 feedback；旧哈希不变，新策略哈希不同。
- 不必给每个 CLI 参数重复写整套端到端用例；共用解析路径以单测覆盖，保留产品入口和 runner 各一个接线用例。

### TASK-02：将普通工具失败和重复调用控制降为观测

**Goal**：所有普通失败阈值失去终止权，保留已有诊断和真实预算约束。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/execution/run_policies.py
  observe_action / observe_result
src/patchloop/execution/tool_recovery.py
  observe_committed_result / ToolRecoveryStateV1
src/patchloop/execution/tool_execution.py
  observe_recovery_result / replay_recovery_results
  execute_or_replay / block_repeated_effect
src/patchloop/runtime.py
  _advance_once / 工具结果循环 / 重规划预算检查
tests/unit/test_tool_recovery.py
tests/e2e/test_tool_recovery_runtime.py
tests/e2e/test_episodic_memory_runtime.py
```

**Changes**

1. `observe_action` 在 feedback 下仍计算 fingerprint/repeated 统计，但不因相同调用返回错误。`observe_result` 仍记录失败数量与旧契约错误指纹，但不执行重复错误和 `max_tool_failures` 终止。
2. 恢复状态 observer 接受“是否执行旧重复上限”的显式输入，可将现有 `max_repeated_errors` 扩为 `int | None`，`None` 表示仅观测。不得用一个极大整数模拟禁用。
3. feedback 下保留 `failure_observed`、证据与资源变化等已有事实事件；不生成 `retry_limit_reached`。`issue_resolved` 仍只代表原规则识别到的局部条件解除，不能在报告中解释成补丁正确。
4. `observe_recovery_result` 与 `replay_recovery_results` 对 feedback 都不返回“重复上限已到”；Runtime 两条消费路径一致。legacy 的阈值、事件和停止位置保持不变。
5. Runtime 的 `max_replans` 检查只对 legacy 生效。`max_repeated_actions / max_repeated_errors / max_tool_failures / max_replans` 四个旧配置保留可读，在 feedback 报告中明确为未执行的旧限制，不能继续显示成活动预算。
6. 在 feedback 下跳过 `_memory.is_known_failed_action` 对调用的拦截，保留历史记录和正常的 Effect 去重。区分“新的调用参数恰好相同”与“同一个已提交调用的重放”：后者仍消费原收据，不能重复写入。
7. 不增加按失败次数注入的强制反思、自动重规划或第二模型审核。工具原有错误说明、实际输出、完整日志引用已足以提供纠正入口。本轮不把分组改造成补丁版本/语义进展判断系统。
8. 不对所有 `success=False` 一概放行：任务控制、真实预算、租约和不确定副作用由原来的拥有者处理。也不根据工具输出里的自然语言猜测是否需要停机。

**Tests / Done When**

- 在同一测试命令下，三个不同实现产生三次失败，第四轮能收到第三次结果并修复；调用与结果配对完整。
- 连续相同的合法只读调用超过原阈值仍能执行；三个同类参数错误之后第四个正确参数可以成功。
- 累计普通失败超过 10 次仍可继续，直到脚本的明确完成或实际总预算停止。
- 启用 episodic memory 时，修改代码后可以重跑曾失败的命令；同一已提交写调用恢复时仍不重写。
- 旧 `test_changed_query_cannot_evade_empty_path_retry_limit` 等用例显式选 legacy，旧结果保持；新增 feedback 的行为断言，不能把旧预期直接改成全部放行。

### TASK-03：解除 TODO 工作流门禁并统一提示词

**Goal**：计划和 TODO 帮助模型组织工作，失败的辅助记录不阻断合法修复。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/tools/gateway.py
  ToolPolicy.plan_required / failure_requires_replan / evaluate
  prepare_call / execute / 拒绝与失败后的状态处理
src/patchloop/tools/plan.py
  PlanRevisionService / UpdatePlanTool / TODO 工具说明
src/patchloop/execution/tool_execution.py
  结果重放 / prepared mutation 提交后的状态同步
src/patchloop/runtime.py
  _supersede_response_for_inputs
src/patchloop/context/prompts.py
  SYSTEM_PROMPT / layered_system_prompt
src/patchloop/context/presentation.py
  build_execution_state
src/patchloop/execution/context_bridge.py
src/patchloop/execution/bootstrap.py
```

**Changes**

1. feedback 下 `plan_required` 返回 false，普通失败不设置 `requires_replan`。Gateway 中直接判断 `context.requires_replan` 的旧分支也必须按策略关闭，不能只改 `ToolPolicy.evaluate` 而遗漏 prepare、direct execute 等入口。
2. 在反馈策略的新任务中 `requires_replan` 保持 false，`replan_count` 不再作为运行条件。更新 TODO、重放结果、用户追加输入三个路径不得重新激活门禁。保留新输入的 revision 检查、旧响应/未执行 Effect 作废和审批失效机制；删除强制改 TODO 不等于继续执行旧输入下的工具调用。
3. 保留 TODO 的 ID、revision/CAS、唯一状态及已有变更事务。`unknown_todo_id`、`revision_conflict` 只拒绝本次 TODO 修改，仍反馈当前 revision、已有 ID 和 `plan_ref`。模型可从 `read_history` 读取正确值，也可先执行不依赖 TODO 的修复；不自动猜测 UUID，不在错误时悄悄改写计划。
4. 保留当前一次模型回合内计划修订的既有限制，它只保护计划事务，不能升级为代码工具门禁。保留 no-op 不推进 revision、丢失更新防护，以及每次提交后 Task/ToolContext/Checkpoint 中的权威计划同步。
5. 为 feedback 提供独立选择的基础提示词段；legacy 仍返回原字节内容。不得在旧的“必须更新 TODO”文本后简单追加“可以不更新”来制造冲突。统一要求：复杂工作建议简短计划；只在方向或进度变化时更新；工具失败先检查实际错误，允许直接纠正；反复失败应重新检查假设或换有证据的办法；无法继续时说明具体阻碍；TODO 不代表验证结论。
6. 新基础提示词表达如下语义，按当前实际工具名渲染：

   ```text
   Use a short plan when it helps organize complex work. A plan update is not a
   prerequisite for editing or testing. After a tool failure, inspect the error
   and relevant evidence, then correct the call or implementation. If an approach
   keeps failing, reassess the cause rather than blindly repeating it. Update the
   plan when the direction or progress changes. TODO status is not verification
   evidence and does not decide whether the task is complete. Respect permissions
   and report a concrete blocker when you cannot continue.
   ```

7. `layered_system_prompt` 增加策略输入，统一贯穿 Runtime、CLI 和 benchmark 提示词构造；非 layered 的基础提示词也要选择对应版本。`REPAIR_SCOPE_CHECK_V1` 本体保持原字节，A/B 两组只共同改变基础恢复策略。
8. Execution State 不再因普通失败发布 `blocker=requires_replan`；真实等待审批、暂停和恢复阻塞继续显示。错误细节留在工具观察和日志引用中，不把状态栏变成另一份错误摘要。

**Tests / Done When**

- 新策略下无 TODO 的多文件修改、通用执行和测试均可通过其原本的权限检查；有 TODO 与无 TODO 的安全权限相同。
- 测试失败后直接修改，再运行测试，无需插入计划更新。
- 三次无效 TODO ID 后可以执行合法代码修复；原计划内容与 revision 不变，错误中仍有可读的纠正信息。
- 超过五次合法计划更新不结束任务；TODO 全完成后仍能继续核验，TODO 未完成不阻止原有最终回答路径。
- 新用户输入后不能执行旧响应的未执行工具；新响应的合法工具无需先改 TODO。
- 在 `tests/unit/test_todo_tools.py` 参数化代表性 Gateway 入口；已有 CAS/审批/非法路径测试仅补上直接受影响的策略分支。

### TASK-04：确保断点恢复、计数和报告语义一致

**Goal**：崩溃与恢复不恢复旧门禁，不重复计数，也不破坏副作用安全。

**Depends on**：TASK-02、TASK-03。

**Files / Symbols**

```text
src/patchloop/persistence/checkpoint_models.py
  RuntimeCheckpoint
src/patchloop/execution/checkpointing.py
src/patchloop/execution/bootstrap.py
src/patchloop/execution/tool_execution.py
src/patchloop/execution/reporting.py
src/patchloop/domain.py
  TaskReport
src/patchloop/runtime.py
  恢复校验 / 工具批次结算 / checkpoint 边界
src/patchloop/persistence/task_mutations.py
  仅核对计划提交后的 checkpoint 同步，不重写事务实现
```

**Changes**

1. Checkpoint 新增同名冻结策略字段，缺失按 legacy，省略旧默认值。恢复时与 Task 的值一致；不一致时在新请求/工具执行前拒绝恢复。只扩展现有 JSON，不新增表或复制检查点系统。
2. feedback 检查点不生成工作流型 `requires_replan=true`。恢复普通失败、恢复计划提交、复用同一个 Gateway 切换 Task 都必须重新绑定正确策略，不能继承前一任务的门禁标记。策略不一致的旧记录不能靠清零计数自动升级。
3. 统计单位是已提交的逻辑调用 ID：同一调用收据重放不再计数；不同调用即使参数相同也各计一次。沿用 `ToolRecoveryStateV1.counted_call_ids` 与提交记录；恢复时从已有提交事实校准普通失败总数，不新增一套“模型是否有进展”持久状态。排除已有的恢复占位收据，Provider 传输重试不计作工具调用失败。
4. 当第三次普通错误出现在同批工具的中间时，feedback 不提前 `_fail`。其余调用继续按原顺序与审批/安全规则处理，最终保持完整的 tool-call/tool-result 配对及批次容量处理。不能为了“完整批次”继续执行已被取消、待审批或被新输入作废的操作。
5. 报告输出 `tool_recovery_policy` 及 `legacy_limits_enforced`；保留 `failed_tool_calls`、失败码和已有诊断事件。旧 `replans` 保留旧含义，feedback 为 0，不能将其解释成模型从未调整思路。
6. 增加 `plan_revision_updates`，定义为已提交计划从初始版本之后实际推进 revision 的次数；不包括首次创建、无效调用、不推进 revision 的 no-op 和重放。由权威计划 revision 减 1 得出，无计划时为 0，不另存计数器。旧 `update_plan` 若提交内容相同但推进了 revision，仍计一次；该指标表示版本提交，不推断是否实质重规划。新增报告字段使用可省略的历史默认值，旧记录及旧报告序列化保持兼容。
7. 最终停止原因沿用已有 Task error、RuntimeAdvance 和预算事件来源；报告明确区分模型结束、实际预算耗尽、权限/审批等待、Provider 失败与恢复阻塞。feedback 下不能出现由上述旧计数产生的 `retry_limit_reached`、`replan budget exceeded` 或 `tool failure budget exceeded`。不删除仍被 legacy 使用的错误类型。

**Tests / Done When**

- 复用 `test_crash_after_result_commit_replays_and_counts_once`，增加 feedback 分支：第三次失败提交后、checkpoint 前中断，恢复后模型收到反馈并继续，计数恰好三次。
- 在计划事务已有故障注入测试中增加一个代表性反馈策略场景：提交后的 TODO 不丢、不重复推进 revision，不激活门禁。
- 未知副作用、租约、已提交写操作去重和精确审批绑定的直接受影响用例保持通过。
- 一次多工具响应中出现普通失败后，所有合法结果有对应消息；中途需要审批/用户控制时仍走既有暂停和恢复行为。
- 旧检查点 golden/等价性用例保持旧字节和旧行为；新策略错配必须在 Provider 或 backend 被调用前失败。

### TASK-05：用轨迹中的失败形态做定向验收，准备后续单因素验证

**Goal**：先证明机制允许继续且仍有边界，再讨论真实模型能否用好这些机会。

**Depends on**：TASK-04。

**Changes / Tests**

优先在现有 FakeProvider、真实 Gateway 和 SQLite 的测试中扩展，不搭建新测试框架。以下是验收场景，不要求为每一格再建一套独立工具实现：

| 编号 | 输入序列/故障注入 | 关键断言 |
| --- | --- | --- |
| R1 | 同一测试命令：红 → 改文件 → 红 → 改文件 → 红 → 改文件 → 绿 | 第三次红灯后仍有下一轮请求；第四次合法执行成功 |
| R2 | 三次相同参数错误后给出正确参数；另一个序列一直犯错 | 前者可恢复，后者最终由配置的总步数/时间停止；不会无限赠送请求 |
| R3 | 三次 TODO UUID 错误后直接修复代码 | TODO 未被误改，代码工具不要求先修好 TODO |
| R4 | 无计划开始、多文件修改、多轮测试失败、超过五次有效计划更新 | 没有 plan/replan 门禁或额度终止；真实权限校验仍执行 |
| R5 | 普通失败累计超过十次；连续相同合法只读调用超过三次 | 旧计数均不截停；失败事实仍完整统计 |
| R6 | 同批工具含失败；失败提交后崩溃恢复；存在已提交写入 | 批次配对完整，结果恰好消费一次，无重复写入、重复计数 |
| R7 | 权限拒绝、审批等待、文件前置条件变化、未知副作用 | 分别保持拒绝/等待/重新验证/安全恢复，不被 feedback 绕过 |
| R8 | TODO 全完成后继续核验；TODO 未完成时模型正常返回；新输入废弃旧调用 | 完成语义与输入 revision 安全边界保持原样 |

通过本地定向回归后才进入真实验证，真实调用仍需用户明确要求：

1. 先用六格失败涉及的三道题和原 A/B 提示词跑新的运行身份。A/B 都用相同的 feedback 策略；模型、reasoning effort、任务内容和真实资源预算保持一致。不重跑其余已通过且未受影响的格。
2. 此时 A/B 仍比较修复范围核对提示词，**不是**恢复策略 A/B。旧六格和新六格可比较“旧门禁是否再次出现、越过原停止点后发生什么”，正确率差异只作为探索性结果；不能将跨运行随机性归因于新策略。
3. 每格记录：普通失败数与失败码、TODO 修订数、Provider 请求/传输重试、真实预算消耗、最终停止原因、官方评分及最后一次失败是否进入后续模型输入。
4. 若最后仍做错，但模型确实收到错误并继续修复，归为后续模型/提示词/任务理解分析；不据此重新引入三次错误硬停止。若循环耗尽资源，如实记录预算终止；是否需要额外干预应由轨迹证据另行决定。
5. 旧失败终态、评分与轨迹不变；新运行不能冒充原失败任务的断点续跑。不修改原报告来制造已恢复的结果。

## 4. Execution Order

```text
TASK-01
  → TASK-02 与 TASK-03
  → TASK-04
  → TASK-05 的本地验收
  → 用户授权后的定向真实验证
```

实现时把策略决策留在 `execution/run_policies.py` 与 `ToolPolicy`，提交与收据留在 ToolExecutionService/Store，提示词和展示留在 context。Runtime 只消费决策和推进边界；不重新把复杂规则堆回 `runtime.py`。

## 5. Final Verification

每个 Task 先运行其新增/修改用例。全部完成后，只补尚未覆盖的跨模块检查；已通过且未受后续改动影响的用例不用重复跑。

建议根据实际修改用例选择以下现有文件或 node id，不把下面列表当成每次都必须全跑的矩阵：

```powershell
uv run --frozen pytest tests/unit/test_domain.py tests/unit/test_tool_recovery.py tests/unit/test_todo_tools.py
uv run --frozen pytest tests/e2e/test_tool_recovery_runtime.py
uv run --frozen pytest tests/integration/test_runtime_reliability.py -k "plan_transaction or internal_plan or consecutive_rewrites"
uv run --frozen pytest tests/unit/test_component_ablation.py
```

另外按实际触及的边界，选择 `test_effect_recovery.py`、`test_approval_recovery.py`、`test_episodic_memory_runtime.py`、CLI 和旧检查点等价性中的具体用例。只对变更文件做 lint/format 检查，全量测试交给 CI，不为文档任务运行测试。

最终交付记录须列出：

- 新旧策略的默认与兼容验证，以及正常执行和恢复入口的接线结果。
- R1～R8 对应的测试 node id 和结果；所有继续行为均在权限与总预算范围内。
- 基础提示词变更及 `REPAIR_SCOPE_CHECK_V1` 原文未变的校验。
- 旧失败结果保留情况，新运行的配置身份；没有真实验证时明确写“尚未验证对解题率的影响”。

**完成标准**：模型不会因为普通失败次数或 TODO 工作流被提前阻断；模型错误仍如实反馈；真实资源、安全与事务边界不退化。无需先证明 SWE-bench 正确率提升，也不承诺因此解决六格全部模型错误。

## 6. Blockers

None。实现决策已确定；Claude Code 未公开的内部细节不是阻塞条件。本方案依据公开可确认的反馈循环与可选任务跟踪设计，且可由本地确定性回归验证。


## 7. 开发交付与本地验收（2026-10-18）

### 实现结果

- `TaskExecutionConfig.for_new_task()` 默认选择 `feedback_v1`；历史 JSON、无 Task 的 ToolContext/ToolPolicy 和实验 runner 默认保留 `legacy_limits_v1`。新字段冻结，历史默认序列化省略。产品 `run`、`session start`、`benchmark-code` 和 `tools` 提供显式覆盖；恢复不接受策略覆盖。
- 正常执行、Gateway prepare/direct/claimed 路径、恢复重放、提示词、检查点与报告读取同一策略。检查点与 Task 策略不一致时，在新 Provider 请求和工具执行前拒绝恢复。复用 Gateway 会重新绑定策略并清理前一任务的工作流状态。
- feedback 保留失败、错误指纹及恢复分组事实，取消四项旧上限和历史失败拦截；相同参数的新调用仍经过正常检查并执行。同一调用 ID 的持久收据继续去重。旧契约的 feedback 调用也登记已有逻辑调用序号，恢复时从提交事实校准失败总数和错误指纹；恢复占位收据不计入普通失败统计或报告调用数。
- feedback 不要求先创建或更新 TODO。计划的 ID、revision/CAS、同回合修订限制、no-op 与事务提交规则保留。报告输出所选策略与 `legacy_limits_enforced`，容量配置把四项旧限制列为 `inactive_legacy_limits`；`replans` 为 0，`plan_revision_updates` 从权威计划 revision 推导。
- feedback 采用独立基础提示词，旧基础提示词原文保持不变。`REPAIR_SCOPE_CHECK_V1` SHA-256 仍为 `20a401eab3df5b3b9d6d674cf19f23651cafa125d33976a3bc241279dc2188a1`。A/B 的范围核对文本没有修改。
- SWE-bench/component runner 只有显式传入 `--tool-recovery-policy feedback_v1` 才改变恢复策略；配置快照、命令、基础提示词哈希和运行身份携带新值。旧协议缺字段按 legacy 解析；旧运行目录的身份检查继续拒绝混用。未创建真实运行身份，未修改已归档失败结果、协议或 source manifest。

### R1～R8 验收映射

下表 node id 的公共文件前缀为 `tests/e2e/test_tool_recovery_runtime.py::`，另有说明的除外。全部使用 FakeProvider、真实 Gateway 与 SQLite；执行器为确定性模拟，未调用真实模型。

| 场景 | 测试 node id | 结果 |
| --- | --- | --- |
| R1 | `test_feedback_red_edit_red_edit_red_edit_green_with_memory[legacy_v1]`、`[recovery_v1]` | 通过；四次相同测试命令读取四种实现，第三次失败进入下一轮输入，第四次成功；episodic memory 开启 |
| R2 | `test_feedback_repeated_failures_and_reads_continue_until_completion`、`test_feedback_persistent_errors_stop_at_real_step_budget` | 两契约通过；错误后可纠正，持续错误由真实步数预算终止 |
| R3 | `test_feedback_invalid_todos_do_not_block_code_or_change_plan` | 通过；三次错误 ID 不改变计划和 revision，纠正信息保留，后续写入成功 |
| R4 | `tests/unit/test_todo_tools.py::test_feedback_gateway_has_no_todo_gate_but_preserves_permissions`；`test_feedback_more_than_five_plan_revisions_do_not_control_completion` | 通过；两种 TODO 策略和 prepare/direct 入口允许无计划多文件写入；八次计划提交不触发重规划额度，报告七次 revision 更新 |
| R5 | `test_feedback_repeated_failures_and_reads_continue_until_completion[legacy_v1]`、`[recovery_v1]` | 通过；累计十一项普通失败后继续，四次相同读取实际返回文件证据，批次消息配对完整 |
| R6 | `test_feedback_crash_after_third_failure_replays_batch_and_write_once`；`tests/integration/test_runtime_reliability.py::test_plan_transaction_crash_keeps_authoritative_revision_and_replays_once` | 通过；第三项失败提交后崩溃，恢复计数恰好三次，已提交写入不重做；计划事务三个故障边界的新旧策略均通过 |
| R7 | `test_protected_read_stays_denied_and_next_safe_read_succeeds`、`test_file_change_cancels_old_effect_then_new_edit_succeeds`、`test_approval_denial_keeps_typed_reason_and_does_not_write`；`tests/e2e/test_approval_recovery.py::test_runtime_persists_approval_and_yields_without_tool_failure`；`tests/e2e/test_effect_recovery.py::test_resume_marks_unverifiable_executing_effect_unknown`、`test_explicit_approved_retry_executes_new_effect_once` | 新旧策略通过；拒绝、等待、文件前置条件和未知副作用边界保留；显式授权重试只执行一次，feedback 报告排除恢复占位收据 |
| R8 | `test_feedback_more_than_five_plan_revisions_do_not_control_completion[True]`、`[False]`；`test_feedback_new_input_invalidates_old_write_without_requiring_todo` | 通过；TODO 完成后继续核验、未完成时正常回答。2026-10-19 扩展新输入用例：两种工具契约 × 正常执行/取消提交后中断，共四格；同批两个旧调用均被取消且后端未执行，收据、报告与恢复计数一致，新响应只执行一次合法写入 |

另已通过：策略默认值/冻结/序列化、旧 Policy 哈希、新策略错配拒绝、Gateway 复用、CLI run/session/工具预览、component ablation 离线配置、原有 legacy 重复失败上限、旧 episodic memory 拦截/已提交写去重、无法确认清理时的租约恢复阻塞、验收 runner 单测。仅运行明确相关的文件和用例，未运行全量测试。修改的生产模块通过严格 mypy 检查；修改文件通过 Ruff lint/format 检查。

### 旧 golden 基线说明

`tests/integration/test_runtime_equivalence.py` 的两条 runtime golden 与五条 boundary golden 在现有工作区仍失败。未更新或重新生成这些 fixture。对比显示其差异涉及本次开发前已有的 `provider.timeout_budget` 事件、`context_diagnostics` 等基线变化。

2026-10-18 曾用临时副本恢复本次修改前的生产代码，同时保留用户原有的 Runtime/Provider 修改，对照上述七条轨迹。当时记录为 Task、Checkpoint、请求、工具结果及事件一致，仅归一化 `provider.timeout_budget.data.task_remaining_seconds` 的实际运行耗时，轨迹集合 SHA-256 为 `890fd674a0a2ea3d49d6ca3ab83203f2fe23bfb247c7b358e148447707f55e8e`。该临时对照未留存可复查产物，不能仅凭哈希闭环验收；现以第 8 节 REVIEW-02 保存的明确基线、完整轨迹和复跑命令为准。原 golden fixture 未更新。

### 真实验证边界

本次只完成开发与确定性本地验收。保留所有旧失败终态、评分、轨迹和实验归档。真实三题六格验证仍需另行明确要求并使用新目录、新配置身份。**尚未验证对解题率的影响。**

## 8. 交付审查与修复跟踪（2026-10-19）

审查重跑策略、TODO、失败恢复、事务、审批、CLI 和实验配置相关用例，123 项通过；另确认第 7 节列出的七条旧 golden 仍失败。未运行真实模型、benchmark 或服务器实验。

### REVIEW-01：新输入作废同批多个调用时漏计收据

- **已复现**：旧响应包含两个写调用；第一个调用 claim 前收到新用户输入，两个旧调用都被取消，新响应随后合法写入。报告 `failed_tool_calls=2`，检查点 `tool_failures=1`，`failure_observed=1`。旧写入均未执行，问题在统计与恢复记录的一致性。
- **原因**：`ToolExecutionService.settle_for_inputs()` 结算尚未执行的后续调用时没有注册逻辑调用序号；`list_committed_tool_calls()` 通过注册表内连接读取收据，因此漏掉该调用。现有 R8 只有一个旧调用，没有覆盖批次取消。
- **修复要求**：feedback 的取消结算沿用既有幂等调用注册，确保所有已结算收据可被恢复统计读取；保留 legacy 的行为与字节兼容。扩展现有 R8，覆盖多个旧调用及取消提交后中断恢复，核对配对、失败总数、事件和收据去重。
- **修复**：从 `execute_or_replay()` 提取原有注册逻辑为 `_register_call()`，feedback 的 `settle_for_inputs()` 在结算或重放前复用。进一步注入“第二条取消收据提交后、checkpoint 前中断”，发现重放分支只返回收据，未补回 `gateway.history`，导致恢复后检查点记 2 次而报告记 0 次；该分支现按调用 ID 幂等补回历史。两个新增行为均限于 feedback，legacy 保持原路径。
- **统计口径**：沿用现有 `success=False` 收据口径，取消结果计入失败收据总数，但不表示后端曾执行；未知副作用的恢复重试占位仍按既有规则排除。
- **状态**：已修复。先用新增批次用例复现 `2 != 1`，再通过两个契约的正常/中断恢复四格。报告与 checkpoint 均计 2 条失败收据，`failure_observed=2`，三条调用均已注册且消息配对完整；后端只执行一次 `fresh`。

### REVIEW-02：旧策略兼容性对照缺少可复查产物

- **已确认**：七条 golden 仍失败；第 7 节只有临时对照说明和轨迹哈希，没有可复跑命令、明确基线和对照产物链接，无法独立复核全部差异的来源。
- **修复要求**：复用现有七个轨迹场景，明确基线来源及保留的既有修改，保存对照方式、完整轨迹和摘要；仅归一化已有规则允许的非确定性耗时。不得修改旧 fixture 或覆盖实验归档来掩盖差异。
- **明确基线**：[优化前源码归档](../artifacts/repair-scope-luna-lab-pc-20261018/trajectory-review/evidence/source/)及其 [source-manifest.json](../artifacts/repair-scope-luna-lab-pc-20261018/trajectory-review/evidence/source-manifest.json)。185 个生产文件逐一通过原清单校验，清单 SHA-256 为 `2b6380c8139e072c28f596d9488b5d5a2d199a8af9546745262a2a7e04c5ae52`；该归档本身已包含既有 Runtime/Provider 重试修改，本次不需要重建或猜测补丁。
- **验证方式**：[离线对照脚本](../tests/acceptance/check_tool_recovery_compatibility.py)复用 `capture_runtime_trace()` 与已有 `boundary_trace()`，在独立进程中分别导入归档源码和本次源码快照。保留既有 `trace()` 的临时路径/耗时归一化，只额外归一化 `provider.timeout_budget.data.task_remaining_seconds`；不删除请求、ID、错误、报告或 checkpoint 差异。脚本拒绝覆盖已有输出目录，原 fixture 与实验归档只读。
- **保存产物**：[summary.json](../artifacts/tool-recovery-compatibility-20261019/summary.json)、[源码和验证程序清单](../artifacts/tool-recovery-compatibility-20261019/source-manifest.json)、[基线轨迹](../artifacts/tool-recovery-compatibility-20261019/baseline/)、[当前轨迹](../artifacts/tool-recovery-compatibility-20261019/current/)和[可独立复跑的当前源码及验证程序快照](../artifacts/tool-recovery-compatibility-20261019/current-source/)。每个场景保存额外耗时归一化之前的 `.raw.json` 和最终 `.json`，摘要列出逐场景哈希及相对旧 golden 的差异路径。摘要 SHA-256 为 `ce03b01a2cfbbe95c18a76191a138eae8438ca960365b84c052e4dbdad9e9b5b`。
- **状态**：七个场景的 Task、Checkpoint、请求、工具结果、事件及边界记录全部一致。使用保存的源码及验证程序快照独立复跑，仍为七场景全部一致。旧 golden 的七项差异在明确基线上同样存在，兼容性对照证据缺口已补齐。此结论限于这些场景；包括既有失败或恢复等待终态，不等于七条旧 golden 已通过，也不代表所有历史任务都已穷尽验证。

从仓库根目录复跑当前实现与归档对照（使用新的输出目录）：

```powershell
uv run --frozen python tests/acceptance/check_tool_recovery_compatibility.py --baseline artifacts/repair-scope-luna-lab-pc-20261018/trajectory-review/evidence --output .tmp/tool-recovery-compatibility-rerun
```

即使以后工作区源码变化，也可使用已保存快照复跑本次结果：

```powershell
uv run --frozen python artifacts/tool-recovery-compatibility-20261019/current-source/tests/acceptance/check_tool_recovery_compatibility.py --baseline artifacts/repair-scope-luna-lab-pc-20261018/trajectory-review/evidence --output .tmp/tool-recovery-compatibility-snapshot-rerun
```

### 本次修复的定向验证与已知限制

- R8 的四个新增/扩展参数用例通过；另通过失败提交恢复、显式授权重试、已完成调用与待审批调用的输入作废配对，共五个相关用例。未重复运行此前已通过且未受影响的 123 项检查，也未运行全量测试。
- 五个相关用例对应：`tests/e2e/test_tool_recovery_runtime.py::test_feedback_crash_after_third_failure_replays_batch_and_write_once`、`::test_crash_after_result_commit_replays_and_counts_once`；`tests/e2e/test_effect_recovery.py::test_explicit_approved_retry_executes_new_effect_once` 的两种策略；`tests/integration/test_session_runtime.py::test_new_input_pairs_completed_calls_before_cancelling_pending_approval`。
- 生产变更模块严格 mypy 通过，四个变更 Python 文件 Ruff lint/format 检查通过。
- 扩展检查发现 `tests/integration/test_session_runtime.py::test_new_input_during_provider_call_cancels_stale_write` 和 `::test_checkpoint_replays_committed_observation_and_keeps_pending_batch` 仍失败，分别停在 `provider.started.wait(5)` 与 `memory_manager is not None`。将同一测试文件切换到上述优化前归档源码后，两项在相同断言再次失败，确认不是本次取消计数修复引入；未修改这些既有测试及相关生产行为。
- 原七条 golden fixture 保持不变，基线维护仍是独立遗留事项。本次新增的是可复查的优化前后兼容性对照，不把已知失败改报为通过。未进行真实解题率验证。
