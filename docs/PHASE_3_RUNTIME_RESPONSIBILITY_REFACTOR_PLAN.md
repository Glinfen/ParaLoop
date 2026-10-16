# P3：Runtime 职责收缩与行为等价开发方案

日期：2026-10-16。状态：设计完成，待实施。

实现基线：`fd172de`（持久化整理已提交）。前置成果见[模块隔离与渐进重构方案](PHASE_3_MODULE_ISOLATION_REFACTOR_PLAN.md)、[持久化模块整理方案及交付记录](PHASE_3_PERSISTENCE_REFACTOR_PLAN.md)。本文安排下一轮开发，不代表已修改 Runtime。

## 1. Goal

将 `AgentRuntime` 收缩为执行顺序和任务状态转移的协调层，让工具执行、所有权、输入处理、记忆接入、checkpoint 映射、探索策略和报告能够在各自边界内理解、修改和测试。

验收目标不是把 `runtime.py` 从约 4,450 行降到某个数字，而是：

- 阅读一个模块的入口、依赖、状态和结果，就能判断它会做什么、能修改什么、失败后留下什么。
- 修改一个职责时，不需要先理解整个 Runtime，也不需要模拟其他模块全部私有字段。
- 原有模型输入、工具顺序、审批、预算、持久化、恢复和任务结束行为保持；拆分前后的差异可用确定性证据识别。

本轮只实施职责迁移和必要的契约、组装、测试调整。保留 `AgentRuntime` 的导入位置、构造参数、`run/resume`、`model_accounting` 和 `RuntimeDriver`。不修改 schema、checkpoint 格式、默认策略、提示词内容、预算阈值、重试次数或完成标准；不引入新 agent 框架、通用工作流引擎、消息总线、动态插件、并行工具执行或跨 session 记忆。

## 2. Design

### 2.1 当前实现与需要处理的边界

以下结论来自基线代码，不把“文件较长”直接等同于设计错误。

| 当前符号 | 实际职责与问题 | 本轮处理 |
| --- | --- | --- |
| `runtime.py::_advance_once`，约 1,160 行 | 一轮中混合输入修订、探索提醒、请求准备、账本推进、完成复核、工具批次及异常映射 | 保留执行顺序，迁出算法、数据采集和工具处理细节；不得整体搬成另一个大函数 |
| `_run_owned/_resume_owned` | 初始化/恢复 context、memory、工具状态和模型账本，顺序影响恢复 | 保留短协调流程，拆出校验与状态映射，不顺手统一原有不同分支 |
| `_execute_or_replay` 及 effect/approval/recovery helpers | 审批、claim、工具副作用、结果提交与恢复交织 | 复用 `execution/effects.py` 的准备/校验算法，增加有边界的应用服务 |
| `_with_execution_ownership` 及 sandbox callbacks | acquire、heartbeat、workspace writer、命令登记、清理和 release | 形成一次 run/resume 的资源作用域，继续复用现有 ownership/sandbox 实现 |
| `_checkpoint/_persist_checkpoint` | 多个模块快照组装，保存后更新 context 的提交基准和消息视图 | 形成唯一 checkpoint 映射/写入适配器，保留保存成功后才通知的顺序 |
| `_observe_memory/_apply_memory_update` 等 | 管理器接入、兼容别名、统计、日志占据 Runtime | 将接入与统计迁出，不重写 MemoryManager |
| `_build_report/_verification_summary` | 从工具记录、归档、cache、模型账本和 memory 构建报告 | 分离事实采集与报告投影，报告不决定任务是否完成 |
| 探索和完成复核分支 | 当前 Runtime 会读事件、查 `gateway._tools`，并动态导入 `evaluation.retrieval_scoring` | 生产策略与评测解耦，只迁出已有无 gold 的引用检查，不增加检查强度 |

沿用前两轮已确认的成熟设计原则：复用现有服务、采用明确的应用协调层和存储提交点。Codex 的 history/rollout/state 分工及 DeepSeek Harness 的 session/持久性边界提供了参考；本轮继续使用当前 Python 单体和 SQLite，不照搬其包数量、事件总线或异步写入方式。直接复用依据是现有 `ContextService`、`ModelCallService`、`RuntimeDriver`、`ExecutionOwnershipManager`、`ToolGateway`、`MemoryManager` 及 Store 原子方法。

### 2.2 最终职责与目录

`runtime.py` 保留为文件。新执行服务放入已有 `execution/`；不建立一个装下所有业务的 `runtime_context`，也不增加 Runtime mixin 链。

| 文件/组件 | 负责 | 不负责 |
| --- | --- | --- |
| `runtime.py::AgentRuntime` | run/resume、单步阶段排序、输入打断和终止分支协调、Task 状态转移 | SQL、审批匹配、工具执行内部、memory 统计算法、报告字段拼装、探索提示词生成 |
| `execution/bootstrap.py` | Provider 适配/绑定校验、初始消息和恢复前校验、服务组装、工具状态 reset/restore | 驱动下一轮、执行工具、决定失败/暂停/完成 |
| `execution/scope.py::RuntimeExecutionScope` | 租约/heartbeat、workspace 绑定、managed command callbacks、control 查询/确认/settle、清理/release | 模型重试、工具结果提交、正常 Task 结束判断 |
| `execution/tool_execution.py::ToolExecutionService` | response→effect 准备、批次加载、execute/replay、结果提交、effect reconciliation、显式 retry、失败组状态 | 组装 LLM 输入、推进下一 step、生成完整报告 |
| `execution/approval_flow.py::EffectApprovalFlow` | 既有 approval 等待、条件变更后替换、grant 再检查 | 审批算法重写、网络调用、独立抢先消费 grant |
| `execution/session_inputs.py::SessionInputService` | session 历史、pending turns、时间戳呈现、请求失效与消费水位 | 决定是否在冻结请求中插入输入、直接执行或取消工具 |
| `execution/checkpointing.py::ExecutionStateWriter` | task/step 写入薄适配、checkpoint 组装和提交、保存后的 context 通知 | 扩大事务、重算策略、持有第二份权威业务状态 |
| `execution/context_bridge.py::ExecutionContextBridge` | execution→context 事实适配、现有 preparation generator 的输入边界对接、工具观察所需数据采集 | 压缩算法、cache 前缀规则、独立结束 Task |
| `execution/memory_runtime.py::RuntimeMemoryAdapter` | 初始化/恢复 MemoryManager、事件 ingest、检索统计、快照、兼容去重查询 | 新 memory 检索/压缩算法、TODO/Task Notes 事务 |
| `execution/run_policies.py` | 现有探索/完成复核、重复动作/错误及预算判断，返回决定和更新后的策略状态 | 直接 I/O、保存 checkpoint、调用模型或工具、Task.transition |
| `execution/reporting.py` | 采集验证证据；由明确快照生成原有 TaskReport | 写数据库、更新统计、决定状态转移 |
| `execution/runtime_contracts.py` | 本轮共享的有限数据契约、窄端口 | 全量 Store 镜像、包含所有组件的万能依赖对象 |
| `execution/runtime_events.py` | 复用 EventLogger；维持 task id、原事件内容和 fragment prompt_version 标注 | 新事件总线、事务日志替代品 |
| `intelligence/answer_evidence.py` | 从已提交可见观察检查既有答案引用，复用原算法 | gold/corpus 评分、仓库补读、语义裁判或新完成门槛 |

已有 `ContextService`、`ModelCallService`、`execution/context_commit.py`、`context_memory.py`、`effects.py`、`tool_recovery.py` 保留并复用。新文件与这些实现是应用编排和算法的分工，不另建平行实现。

### 2.3 依赖与独立理解的要求

```mermaid
flowchart TD
    R[AgentRuntime / RuntimeDriver] --> B[bootstrap / scope]
    R --> P[run_policies]
    R --> I[session_inputs]
    R --> T[tool_execution / approval_flow]
    R --> C[context_bridge]
    R --> W[checkpointing]
    R --> F[reporting]
    C --> CS[现有 ContextService]
    R --> M[现有 ModelCallService]
    C --> MA[memory_runtime / ContextMemoryAdapter]
    T --> TG[现有 ToolGateway / effects 算法]
    MA --> MM[现有 MemoryManager]
    P --> E[answer_evidence 纯检查]
    W --> S[现有 Store 原子接口]
    T --> S
    I --> S
    M --> S
    B --> S
```

具体限制：

1. 新服务不能接收 `AgentRuntime`、`Runtime.__dict__` 或一个转发 Runtime 全部方法的 Protocol；不能通过 `getattr`/`Any` 或 closures 读取任意 Runtime 私有字段。
2. `bootstrap` 是组装点，可以看到组件集合；集合不向业务服务下发。各服务只接收实际需要的 Store 端口、gateway、只读快照和明确能力。
3. 复用 `ModelCallStore`、context 已有端口；确实缺少的 Store 能力在消费者旁声明窄 Protocol，只列实际调用的方法，保持原签名，包括 mutation/history_capture。不要为本轮重写 `persistence_contracts.RuntimeStore` 或复制一份大 Store 接口。
4. `run_policies` 与 `answer_evidence` 是无 I/O 的决定函数。`reporting` 分成证据读取函数与无副作用 builder；报告构建不能借机刷新 memory 或补做验证。
5. ToolGateway 仍拥有工具校验和执行能力，ContextService 仍拥有输入呈现/压缩，ModelCallService 仍拥有请求账本。Runtime 只通过公开接口访问；不得读取 `gateway._tools`、context/cache 私有状态或 memory manager 内部缓存。
6. 允许保留具有具体语义的回调：事件 sink、lease probe、clock、context preparation 的“消费待处理输入”操作。不得用十几个绑定 Runtime 方法给新服务提供隐式运行环境。
7. 每个新增模块的 docstring 写清：入口、读取/写入的数据、状态生命周期、会传播的主要异常及事务归属。无需为每个 helper 再写独立设计文档。

### 2.4 状态归属和关键接口

业务状态保持单一 owner，快照跨边界时复制；不把现有全部字段集中到一个共享可变 dataclass。

| 状态 | 唯一 owner | 对外形式 |
| --- | --- | --- |
| Task outcome/runtime_condition | Runtime 协调；审批/恢复 Store 返回的已提交变化按现有路径同步 | Task 与明确的等待/恢复结果 |
| 租约、heartbeat、command 绑定、deadline | RuntimeExecutionScope；deadline 由每次 advance 按原剩余时间设定 | `lease_guard()`、`assert_owned()`、control probe、只读时间值 |
| 当前 advance 的 messages、step、输入序号、重复动作/错误数、tool_failures | Runtime 持有的 `StepProgress` | 阶段函数显式输入输出；不复制到每个服务 |
| epoch、publication、压缩状态和 cache 统计 | ContextService | 现有 ContextRuntimeSnapshot 和公开方法 |
| usage、request/attempt、费用预留 | ModelCallService | ModelAccountingState 快照 |
| exploration_state | `RunPolicyState`，由 Runtime 在阶段边界替换 | 保持 checkpoint 现有字典键及默认行为 |
| tool_recovery_state、已观察结果去重 | ToolExecutionService | 现有 ToolRecoveryStateV1 快照 |
| MemoryManager 及 memory 指标 | RuntimeMemoryAdapter | `snapshot()/checkpoint_fields()/report_facts()`，不暴露三个可变别名 |
| 真实工具结果、plan/change 投影 | Store 与现有 ToolGateway/ToolContext | 事务成功后同步投影；失败时不得留下成功的内存投影 |
| 已提交 checkpoint | Store；无 Store 时保持现有内存路径 | Writer 不缓存第二份；ContextCommitAdapter 保留原提交合并基准 |

新增数据契约限定为内存结构，不写进数据库：

- `StepProgress`：当前 step index、messages/specifications、consumed input sequence、pending request/effect 身份、重复与失败计数、elapsed 起点。替换原长参数列表，不新增进度计算规则。
- `PreparedStep`：AgentStep、已持久化的 response（若有）、按 batch position 排序的 effects、replay 标记。恢复阶段不能按查询结果顺序重排。
- `RunPolicyDecision`：`continue/review/complete/fail` 等当前分支所需的明确结果、待追加消息、策略状态、错误类型/原因；不要创造可执行任意动作的 command 列表。
- `ToolExecutionReceipt`：已提交/已回放的 ToolResult、call/effect 身份及来源标记。工具尚未提交时不能返回“已提交”回执；审批、输入修订、失去租约按原异常/等待语义传播。
- `ExecutionFacts`、`MemoryRuntimeSnapshot`、`ReportInputs`：只包含对应快照和原报告需要的事实；尽量复用现有 Pydantic 类型，新增容器优先 frozen dataclass。未知信息仍为 unknown/None。

组件最小接口方向固定如下；精确参数类型沿用上述现有类型及迁出方法，不能转成无类型字典传递所有参数：

| 组件 | 必要入口 |
| --- | --- |
| Scope | acquire/close、lease/assert、pending/acknowledge/settle control、cleanup、managed command callbacks |
| ToolExecutionService | load/prepare step、prepare/commit batch、execute_or_replay、settle_unexecuted、cancel_pending、reconcile、snapshot/restore |
| SessionInputService | history、pending、consume、append_completion_turn；consume 接收消息追加与 checkpoint 保存的窄能力 |
| StateWriter | build_checkpoint、save_checkpoint、persist_task、record_step、current_event_sequence；build 不落盘 |
| ContextBridge | facts、bind_preparation、prepare_window、present_tool、verification_facts、accept_committed |
| MemoryAdapter | initialize/restore、observe_tool/checkpoint、observe_retrieval、is_known_failed_action/has_read_call、snapshot/report_facts |
| Policies | before_request、after_budget_preview、review_final、observe_action/result；返回更新后的策略/计数，不修改 Task |

`AgentRuntime._supersede_response_for_inputs` 可以保留为短协调流程：InputService 获取 turns → ToolExecutionService 配对已完成调用并 settle 未执行 effects → ContextBridge 追加观察及输入 → Writer 保存新水位/step → 返回 RuntimeAdvance。不能把这一段塞进纯输入解析器，也不能只更新水位而遗漏工具消息配对。

### 2.5 单步流程与不可移动的边界

重构后的 `_advance_once` 应能直接读出下列顺序；异常映射和 Task 最终状态转移仍可在 Runtime 中集中表达。

1. 从 checkpoint 建立 StepProgress，恢复工具失败组，检查时间、control 和既有 terminal compaction 状态。
2. 加载持久 step/显式 retry；判断 replay 和是否可消费新输入。只在当前允许的边界消费。
3. 应用探索提醒和最终输出预算策略，交给 ContextService 准备窗口；保留可能再次压缩后重新生成 request identity 的路径。
4. freeze request → 保存 pending request checkpoint → 调用 ModelCallService。已有 response 时走回放，不能重发。
5. 计算 effect 准备结果 → 提交 Provider response → 必要时按实际保存的 response 重新准备 → 原 `prepare_effect_batch` → 保存 pending effects checkpoint。
6. 对 response usage 和 cache usage 去重记账，并在原边界保存。追加 assistant，检查期间到达的新输入，再做完成/复核决定。
7. 按顺序逐工具检查 control/输入 → claim/replay/execute → 原子提交结果 → 生成观察 → memory ingest/失败计数。保留批量结果展示再分配的现有时点。
8. 记录 step 完成；按原逻辑更新 memory/stable epoch；保存下一步 checkpoint 和 Task；返回一次 RuntimeAdvance。

| 边界 | 必须保持 |
| --- | --- |
| 请求登记/冻结/发送 | pending checkpoint 先落盘，已登记请求的身份、完整消息、工具 schema、continuation 不变 |
| Provider response → effects | 保留两次提交间的可恢复空隙，不合成跨网络事务 |
| claim → 外部操作 → 结果提交 | claim 内仍复核最新输入/control/approval；外部操作不进 SQL 事务；未证实结果进入 UNKNOWN，不直接重做 |
| 工具结果与 mutation | call/result、plan/note、history/diagnostic/journal 的既有原子性；失败撤销 gateway 暂存结果和 mutation |
| checkpoint 保存 | Store 保存成功 → ContextCommitAdapter.accept_committed → ContextService.accept_messages；失败不能推进内存提交基准 |
| 新输入覆盖旧 response | 已完成调用回放并配对，未 claim 调用 settle/cancel；保留原 `requires_replan` 与下一 step 推进 |
| pause/cancel | acknowledge、清理进程、Task 状态更新、control settle、ownership release 的原顺序与各自提交点 |
| cleanup 失败 | 保持 CLEANUP_FAILED/RECOVERY_REQUIRED，不 falsely settle，不释放尚需保护的租约；继续抛原错误 |
| 完成 | 模型 final 与既有 review 分支决定完成；TODO 全完成不自动结束，报告没有证据时不声称已验证 |

`RuntimeDriver` 继续每次跨一个原有运行边界。完成状态、等待审批、暂停和 recovery-required 都必须立即返回。拆分不能延长 step 预算、额外调用一次模型或在重试时重置总时限。

### 2.6 兼容范围与已知基线问题

- 所有已支持配置路径保留：legacy/stable/append-only，layered/harness 信息路径及直接/选档压缩、uncompressed，legacy/recovery 工具契约，bounded exploration 各 completion policy，以及允许的无 Store 路径。测试选代表组合及已有风险用例，不做全部配置笛卡尔积。
- Provider 适配、binding fingerprint、pricing 校验保持；新任务与同一 session 后续任务的 reset 规则按原实现迁移。尤其 `_run_owned` 和 `_resume_owned` 的初始化参数不凭“看起来应该一致”而统一。
- 新服务每次 run/resume 按当前 Task 创建/恢复；同一个 AgentRuntime 连续运行两个 Task 时不携带上一任务的 plan、失败计数、审批、工具 history、memory 指标或 callback。session 对话历史按原规则保留。
- Runtime 公共属性的已有使用点先核对；私有测试注入点允许迁移到新 owner。不能为保留所有旧私有 monkeypatch 反向调用 Runtime，否则独立边界无法成立。
- 当前 `test_retry_reservation_releases_only_a_confirmed_unsent_attempt[True]` 在拆分前已失败：测试期望完成，现实现遇到已发送但用量未知时暂停。前一轮已对旧/new persistence 独立复现。本轮不改其断言、加 xfail 或修改未知用量政策来取得“全绿”；验收时明确报告是否仍为同一失败。

## 3. Implementation Tasks

### TASK-01：建立执行边界清单与可比较基线

**Goal**：先记录行为和恢复契约，使拆分后的正确性有独立参照。

**Files / Symbols**

```text
src/patchloop/runtime.py、execution/driver.py
tests/support/session_faults.py、session_fault_matrix.py
tests/unit/test_runtime_module_contracts.py、test_runtime_module_boundaries.py
tests/support/runtime_equivalence.py                       按需新增
tests/integration/test_runtime_equivalence.py               按需新增
```

**Changes**

1. 记录每个迁出方法的新 owner、状态读取/写入、异常和原提交点；给下列功能/风险矩阵定位现有测试。不为每个私有 helper 编写镜像测试。
2. 用现有 FakeProvider、脚本式 gateway、临时 SQLite 和可控工具建立最小“旧实现→期望轨迹”样本：普通多工具、layered+harness 压缩、工具事务失败恢复、输入覆盖旧 response、审批等待后恢复、bounded final/review。复用已有 fixture，只补其未覆盖的比较入口。
3. 固定 task/call 身份、时钟与故障触发位置，记录模型输入、实际调用次数/参数/顺序、数据库业务快照、最终 Task/report。生产随机 ID 仅可做保持引用关系的双射替换；不删除请求身份差异、消息内容、事件种类、版本/序号、水位或错误信息。
4. 只规范化已列明的非行为字段，如 wall duration、进程号及测试根路径。消息中的时间戳须固定生成时钟后比较，不能把整条动态消息抹去。显式列表纳入测试代码，新增忽略项需说明。
5. 复用 `session_faults` 的独立 fsync 外部动作审计。数据库行数为 1 不能证明工具只执行一次；动作次数与恢复证据必须分别检查。

**Tests / Done When**

- 基线入口至少执行 `tests/integration/test_runtime.py`、`test_session_runtime.py`、`tests/unit/test_runtime_module_contracts.py`；其它矩阵在对应 Task 迁移前/后运行，避免基线阶段先跑一遍全部测试。
- 基线 fixture 在原实现通过；保留不可变期望，迁移后不得仅重生成期望绕过差异。已知失败单独记录。
- 静态检查原 Runtime 的现有问题，区别新增类型错误与基线债务。不得把整个仓库 lint/type 整理加入本轮。

### TASK-02：提取 memory 接入和报告投影

**Depends on**：TASK-01。

**Goal**：先移出不决定执行顺序的统计与投影，减少 Runtime 可变字段。

**Files / Symbols**

```text
execution/memory_runtime.py、reporting.py、runtime_events.py、runtime_contracts.py
runtime.py::_record_memory_retrieval/_apply_memory_update/_observe_memory
runtime.py::_record_semantic_batch/_observe_checkpoint/_emit_episode
runtime.py::_working_snapshot_data/_episodic_snapshot_data/_memory_inventory_data
runtime.py::_sync_memory_aliases/_emit_pending_memory_fallback/_emit_memory_fallback
runtime.py::_build_report/_verification_summary
execution/context_memory.py
```

**Changes**

- MemoryAdapter 持有唯一 MemoryManager 和原统计值；working/episodic/semantic 从 manager 获取，不在 Runtime 保留第二套可变别名。仅提供原来重复读取/已失败动作查询所需的窄方法。
- 原 `ingest_initial/ingest_tool/ingest_checkpoint` 调用次序、去重 cursor、fallback、错误传播和事件内容保持。layered 路径仍按当前实现不创建旧 MemoryManager；不得因统一 adapter 重新发布工作记忆。
- ReportInputs 从工具事实、验证 summary、模型/context/memory 快照构造；builder 复用 `verification_summary`，保留归档可读性判断、unknown、验证范围及现有所有统计字段。不因工具名叫 run_tests 就把执行成功变成验证通过。
- `ContextMemoryAdapter` 继续复用 manager 检索，把 observe/fallback 接到 MemoryAdapter；不引入第二条 ingest 通路。

**Tests / Done When**

- 运行 `tests/e2e/test_memory_manager_runtime.py`、`test_working_memory_runtime.py`、`test_episodic_memory_runtime.py`、`test_semantic_memory_runtime.py` 和 `tests/integration/test_task_local_memory_runtime.py`。
- 运行 `tests/integration/test_verification_runtime.py` 与 `tests/unit/test_failure_evidence.py` 中 report/预算证据用例；不重跑无关检索索引测试。
- 新增独立测试仅补快照脱离源对象、report 构建不更新计数、第二 Task reset 等缺口。MemoryAdapter/report builder 的单测无需构造 AgentRuntime。

### TASK-03：提取运行作用域与启动/恢复适配

**Depends on**：TASK-02。

**Goal**：把资源生命周期从执行循环移出，保留 cleanup、fencing 与恢复先后关系。

**Files / Symbols**

```text
execution/scope.py、bootstrap.py
runtime.py::_with_execution_ownership/_bind_workspace/_bind_or_validate_provider
runtime.py::_adapt_provider/_binding_for_provider/_display_name_for_provider
runtime.py::_lease_guard/_assert_ownership/_assert_tool_ownership
runtime.py::_register_managed_command/_finish_managed_command
runtime.py::_sandbox_interruption_reason/_record_cleanup_failure
runtime.py::_reset_task_runtime_state
```

**Changes**

1. Scope 包装原 manager/heartbeat/sandbox；不另实现锁、线程或 supervisor。无 Store 路径保留原适配/沙箱行为。
2. `run/resume` 仍在作用域内调用短 `_run_owned/_resume_owned`。发生 Provider 绑定错误时，Runtime 按原流程生成暂停状态；Scope 只负责资源及原 cleanup-failed 持久化。
3. 恢复顺序明确为：原配置/plan/checkpoint 校验 → 恢复 ToolContext/history → effect reconciliation → recovery-required/control 提前返回 → pending model request 对账 → model/context 恢复 → 原 context 一致性检查 → memory 恢复 → advance。迁移不把 memory 或新网络请求提前。
4. 同一次 run 的服务共用一个 monotonic clock；deadline 每次 advance 按 `elapsed_before` 计算，pause/resume 不重置总耗时。UTC 事件时间保持原生成位置。
5. callbacks 在原位置绑定/解绑；即使暂停、审批等待、Provider 错误或工具异常也走原 finally。清理失败分支不得无条件 release/unbind。

**Tests / Done When**

- 运行 `tests/integration/test_runtime_ownership.py`、`test_managed_command_runtime.py`、`tests/e2e/test_workspace_ownership.py`，及 session runtime 中 pause/resume、第二 Task reset、pending request unknown 对应用例。
- 现有沙箱/操作系统限制按实际结果报告；不修改测试跳过条件来伪造通过，不启动服务器实验。
- Scope 可用 fake manager/sandbox 独立验证 acquire/stop/terminate/release 次序；关键 cleanup 失败仍以现有持久化集成测试验收。

### TASK-04：提取工具、审批和 effect 恢复服务

**Depends on**：TASK-03。

**Goal**：让“一个调用如何执行或恢复”能在工具执行模块内完整理解。

**Files / Symbols**

```text
execution/tool_execution.py、approval_flow.py
execution/effects.py、tool_recovery.py                    复用现有算法
runtime.py::_execute_or_replay/_commit_claimed_effect/_settle_unexecuted_effect
runtime.py::_cancel_pending_effects/_reconcile_effects/_validate_claimed_call
runtime.py::_yield_for_effect_approval/_renew_effect_approval/_effect_config_version
runtime.py::_replay_recovery_results/_observe_recovery_result/_block_repeated_effect
runtime.py::_persisted_response_step/_prepare_model_response/_effects_for_step
runtime.py::_materialize_recovery_retry_step/_is_recovery_retry_placeholder
```

**Changes**

- ToolExecutionService 依赖现有 gateway、有限 Store 能力、scope lease/assert、memory 去重查询及事件 sink；不持有 ContextService、ModelCallService 或 Runtime。
- 审批流程独立为 EffectApprovalFlow，保留审批版本、descriptor、policy/config、grant、条件变化与 supersedes chain。等待分支按原顺序，把 Store 返回的已提交 `version/runtime_condition` 同步到传入 Task，再抛原 ApprovalPending；这是服务可写 Task 的明确例外，不能自行推导其它状态或等 Runtime 捕获后重新查询才同步。
- 工具 service 仍先查已提交回执，再判断新执行；prepared rejection、denied/cancelled 的配对、输入修订竞态、claim 后再次校验、mutation/原始 capture 清理均保留。
- 执行结果成功提交后才返回 receipt；失败撤销 gateway 中该次暂存结果，不掩盖数据库已提交而后续观察失败的恢复差异。保留 UNKNOWN 与明确批准 retry 的独立身份。
- ModelCallService 不迁入工具服务。Runtime 继续显式调用 response commit 和 effect batch commit，service 只提供批次准备/提交入口。

**Tests / Done When**

- 运行 `tests/e2e/test_effect_recovery.py`、`test_approval_recovery.py`、`test_tool_recovery_runtime.py`、`test_policy_runtime.py`；配合 `tests/integration/test_provider_persistence.py` 验证 response/effect 分阶段恢复。
- 新输入和 cancel 竞态复用 `test_session_runtime.py::test_effect_claim_atomically_rejects_a_newer_input_revision`、`::test_effect_claim_atomically_honors_a_racing_cancel_request`。
- 既有 `_execute_or_replay`/approval 私有注入迁到服务真实入口。独立审计证明已提交结果只回放、UNKNOWN 不自动再次执行；不以多次调用返回同值冒充“只执行一次”。

### TASK-05：收拢 checkpoint、输入与 context 接入边界

**Depends on**：TASK-04。

**Goal**：消除散落的快照字段拼装，同时保持提交后同步和输入打断时点。

**Files / Symbols**

```text
execution/checkpointing.py、session_inputs.py、context_bridge.py
execution/context_commit.py、context_memory.py
runtime.py::_checkpoint/_context_snapshot/_persist_checkpoint/_persist_task/_record_step
runtime.py::_refresh_context_execution/_bind_context_preparation/_prepare_append_only_window
runtime.py::_context_facts/_context_authority/_context_dependency_matches
runtime.py::_pending_input_turns/_consume_pending_inputs/_session_history
runtime.py::_present_user_content/_append_session_assistant_turn
runtime.py::_tool_observation* / _layered_tool_observation / _recovery_tool_observation
runtime.py::_reconcile_pending_model_request
```

**Changes**

1. Writer 从 StepProgress 和各 owner 的快照构造原 RuntimeCheckpoint；集中字段映射，不另定义存储格式。只有 Writer 的正式保存入口执行 Store.save_checkpoint。
2. Writer 通过窄 `CheckpointAcceptedPort` 通知 bridge；bridge 更新当前 ContextCommitAdapter 和 ContextService。ContextCommitAdapter 的保存 callback 指向 Writer；保留已有“先保存、后接受”的语义，不新增可变 checkpoint 副本，不在失败 finally 中接受候选。
3. `_refresh_context_execution` 保留原执行观察字段白名单，不能用整个快照覆盖 compaction 的 request、输入水位、pending effects 或已接受收据。
4. SessionInputService 保留 session 历史选择、user 时间戳和完成 turn 的 idempotent submission id。consume 的失效账本、消息追加、保存和事件先后不变；supersede 的原 user 呈现行为也原样迁移，不借机统一。
5. preparation generator 仍通过同一输入边界消费 turns；bridge 不在后台轮询或提前修改冻结前缀。工具展示只读取注册序号/诊断/验证事实，调用现有 context presentation，不重复裁剪。
6. pending model request 的恢复判断由 bootstrap 的明确函数复用 ModelCallService 查询和 step 存在性，返回原 checkpoint 更新；由 Writer 保存。未知用量不变成零，已保存 response 不重新请求。

**Tests / Done When**

- 运行 `tests/integration/test_context_recovery.py`、`test_layered_harness_runtime.py`、`tests/unit/test_checkpoint_publication_atomicity.py`；覆盖 commit 失败不推进内存 merge base。
- 运行 session runtime 中新输入、冻结前缀、input watermark、completed/pending 工具配对及 usage 恰好一次的用例；运行 `tests/integration/test_prompt_prefix_recovery.py` 中被注入位置迁移直接影响的恢复场景。
- 旧 checkpoint fixture 可继续 restore；跨模块字段互不覆盖。可以用真实临时 Store 和 fake snapshot providers 独立测试 Writer，无需完整 Runtime/真实模型。

### TASK-06：提取运行策略并移除生产对 evaluation 的依赖

**Depends on**：TASK-05。

**Goal**：探索预算、完成复核和停机判断可以在无模型/无数据库的输入上验证。

**Files / Symbols**

```text
execution/run_policies.py、runtime_contracts.py
runtime.py::_advance_once 中 bounded/reminder/finalization/review/重复计数分支
runtime.py::_model_budget_error/_model_call_policy
intelligence/answer_evidence.py
evaluation/retrieval_scoring.py
tools/gateway.py                                      只补必要的公开观察规范化入口
```

**Changes**

1. 把现有提醒、finalization、review 文本逐字迁出，保持阈值、计数、水位、留给复核的步数条件以及 cost-reserve 决策。不新增重试、不优化措辞、不改“无 tools 的非空回复”判定。
2. 使用只读 PolicyFacts：step/预算、账本快照、已提交逻辑调用数、pending effects、原事件提取出的 paths/refs/normalized identities、draft feedback。I/O 采集在执行适配层，决定函数不能读 EventLogger 或文件。
3. 新增 `ToolGateway.normalize_observed_arguments(call)` 一类有限公开入口，承接原工具查找/输入 schema 校验；返回 None 表示原 unknown-tool 跳过，其余错误保留原传播。路径规范化仍由原 ToolContext 完成。策略不查 `_tools`，也不额外 `prepare_call` 触发策略检查。
4. 将 `EvidenceRef/Finding/ExplorationAnswer`、`parse_answer`、`committed_visibility`、`draft_reference_feedback` 的必要依赖闭包迁到 `intelligence/answer_evidence.py`。evaluation 从新 owner 显式重导出原符号，保留外部测试和评分入口。gold/corpus、`automatically_check/assess_trial` 留在 evaluation；检查算法及“引用匹配不等于语义正确”的范围不变。
5. `RunPolicyDecision` 返回结果，由 Runtime 在原位置追加消息、更新策略状态和 checkpoint，或决定 Task 状态。model admission/output reserve 继续调用 ContextService/ModelCallService，不复制窗口和费用计算。

**Tests / Done When**

- 执行 `tests/integration/test_retrieval_experiment_runtime.py` 中 bounded finalization、跨批次限额、reminder cursor、cost reserve、review/resume 和 unknown usage 用例；不执行其对应 benchmark。
- 执行 `tests/unit/test_retrieval_scoring.py` 的解析/visibility/draft feedback 用例；对迁移闭包做结构或固定输出比较。
- 策略独立测试覆盖边界相等/刚超限、已有 pending effects、unknown usage、恢复后提醒/复核不重复；Runtime/新执行服务不再导入 evaluation 或 experiments。

### TASK-07：收缩协调层并固定异常/终止映射

**Depends on**：TASK-02 至 TASK-06。

**Goal**：Runtime 只表达单步流程与跨模块状态决定，模块之间不依赖其内部布局。

**Files / Symbols**

```text
runtime.py::__init__/_run_owned/_resume_owned/_advance_once/_execute
runtime.py::_complete/_fail/_fail_state_consistency/_pause/_cancel
runtime.py::_pause_for_provider_error/_apply_pending_control
execution/bootstrap.py、runtime_contracts.py
tests/unit/test_runtime_module_boundaries.py
```

**Changes**

- 按 2.5 用有业务名称的阶段调用缩短 `_advance_once`；保留输入覆盖、usage/cache 记账、completion/review 和逐工具检查的顺序。禁止把整段循环搬入 `workflow.py` 或把每行换成一层委托。
- Runtime 保留 Task 状态转移与异常映射。`ApprovalPending` 返回等待；`InputRevisionConflict` 转输入 supersede；`ControlRequested` 处理控制；Provider 配置/连接/截断等按原规则暂停；StateConsistencyError 用 Store 失败路径；LeaseLost/SandboxCleanupError 继续向外传播；其它原分类不变。
- `_complete` 仍保留 step、assistant turn、Task 与原事件次序。cancel/pause 的清理及 settle 通过 scope/tools 执行，不把失败清理当作正常完成。
- 当前 transport interruption 的 elapsed 更新、最新 checkpoint 重载以及 context budget 的模式相关 pause/fail 分支显式保留，不能统一成一个 catch-all failed。
- 删除不再使用的私有方法/别名；逐个迁移测试 hooks。公共 facade 不变，必要的少数兼容 helper 可以短期保留，但应列出调用方和移除条件，不能让新服务通过它们回调 Runtime。

**Tests / Done When**

- TASK-01 的轨迹样本完全等价；差异必须逐条解释，不能靠同样最终答案通过。
- 运行 `tests/integration/test_session_runtime.py`、`test_runtime.py` 及既有模块门禁。直接覆盖 `tests/integration/test_verification_runtime.py::test_completed_plan_does_not_finish_or_extend_budget` 和 `::test_large_batch_then_change_test_plan_and_model_final`。
- 对 pause/fail/wait/recovery/complete 的原关键分支做定向回归；模型调用次数、实际工具次数、input cursor、report 和 checkpoint 相符。

### TASK-08：补齐模块独立性与交付验收

**Depends on**：TASK-07。

**Goal**：证明边界可以独立使用、行为没有因拆分产生新增回归。

**Changes / Tests**

1. 扩展现有 AST/import 门禁：新服务不导入 Runtime/CLI/evaluation；纯 policies/evidence 不依赖 I/O；存储实现依赖只允许在明确的执行适配层；组件不能读取其它 owner 私有字段。门禁覆盖直接、别名和实际使用的动态 import。
2. 检查构造函数依赖与模块单测：不能以构造完整 AgentRuntime 作为所有服务的唯一测试方式。现有端到端用例继续验证组合关系，不用大量 mock 替代真实事务测试。
3. 按下表执行尚未覆盖/后续改动影响的用例，报告 node id、结果、环境限制和基线失败。恢复 fault test 保留真实外部动作审计，不能改成只在 facade 抛错。
4. 在本文追加交付记录：方法 owner、状态 owner、依赖图、兼容入口、实际删除的 Runtime 状态、迁移的测试 hooks、行为比较差异、测试与静态检查结果。提供最终单步流程，说明仍留在 Runtime 的分支为什么属于协调职责。

## 4. 防退化验收矩阵

不以新增测试数量或文件变短作为成功标准；每行至少有现有用例或必要的缺口回归。

| 风险 | 必须比较的事实 | 主要已有入口 |
| --- | --- | --- |
| 普通执行/无 Store | 模型消息和 tools schema、顺序、结果、最终 Task/report | `integration/test_runtime.py`、`test_runtime_reliability.py::test_legacy_plan_without_store_syncs_at_the_ordinary_step_boundary` |
| 会话输入与第二 Task | 输入只消费一次；旧 write 不执行；工具观察完整配对；状态重置 | `integration/test_session_runtime.py` |
| response/effect 恢复 | response commit 后不重发；有序 effect 身份；usage/cache 各记一次 | `integration/test_provider_runtime.py`、`test_provider_persistence.py`、session runtime |
| 工具副作用/审批 | 外部动作次数、UNKNOWN、不自动重试、approval/grant 条件 | `e2e/test_effect_recovery.py`、`test_approval_recovery.py`、`test_policy_runtime.py` |
| 事务提交失败 | 结果、plan/note/history/checkpoint 原子性；内存不提前确认 | `unit/test_session_store_transactions.py`、`test_checkpoint_publication_atomicity.py` |
| 控制/所有权 | lease loss 不写回，pause/cancel 清理后 settle，cleanup 失败不 release | `integration/test_runtime_ownership.py`、`test_managed_command_runtime.py` |
| context/cache | default layered+harness、soft-tier、旧 stable/append-only、uncompressed 的请求/恢复不变 | `integration/test_layered_harness_runtime.py`、`test_context_recovery.py`、`test_prompt_prefix_recovery.py`、`test_uncompressed_context_runtime.py` |
| 故障阶段 | dispatch、外部操作前后、result commit、checkpoint commit 的差异保持 | `e2e/test_session_runtime_baseline.py` 的 fault matrix/barrier 用例及现有 `tests/support/session_faults.py` |
| memory 与验证 | ingest 去重、fallback、任务隔离；改动后测试需重验；不虚报成功 | TASK-02 用例、`integration/test_verification_runtime.py` |
| 探索/完成 | 预算不延长、强制 final 不执行额外工具、review 恢复不多跑 | TASK-06 用例、TASK-07 的 TODO/批量结果回归 |

选择代表配置时，沿用对应文件已参数化的支持组合。若最终步骤动了多个 owner 共有的状态/保存路径，复验其直接依赖用例属于必要范围；未变更且无依赖的场景不重复跑。真实模型输出的不确定性不能用于证明这一轮行为等价。

## 5. Final Verification

每完成一个 Task 即做对应定向测试；通过后进入下一 Task。没有新修改或未解决问题不扩大测试范围；全量交给 CI。本方案不授权 benchmark、真实模型、服务器或 Docker 验收。

仓库根目录的命令形式：

```powershell
uv run --frozen pytest tests/unit/test_runtime_module_contracts.py tests/unit/test_runtime_module_boundaries.py tests/integration/test_runtime_equivalence.py
uv run --frozen ruff check src/patchloop/runtime.py <实际新增或修改的模块和测试文件>
uv run --frozen ruff format --check src/patchloop/runtime.py <实际新增或修改的模块和测试文件>
uv run --frozen mypy src/patchloop/runtime.py <实际新增或修改的生产模块>
git diff --check
```

尖括号是实施时需要替换成显式路径的占位符；`test_runtime_equivalence.py` 若由已有测试完整承担，使用实际承载文件。pytest 沿用默认排除 `full_evaluation`。保留原类型能力，不以整文件 ignore、无界 `Any`、删除 Protocol 或放宽错误处理换取通过。

最终满足以下条件才标记完成：Runtime 可读地表达单步时序；各模块有明确的数据和失败契约；请求/副作用/提交/恢复证据等价；旧 checkpoint 可恢复；未产生新的业务失败；已知基线失败明确保留；交付记录可核对。文件行数、单次真实任务成功或 benchmark 分数都不是本轮完成条件。

目前没有需要真实模型实验才能解除的设计阻塞。若迁移暴露独立业务缺陷，记录并隔离其修复，不偷偷改变基线；只有该缺陷使某项迁移无法保持原语义时，阻塞对应 Task。

## 6. 实现交付记录（2026-10-16）

### 6.1 基线与实现范围

基线提交为 `fd172de8490958b7b77a584ca03da0ef8be746af`。开始修改前保留原 Runtime 源文件并执行基线测试；冻结轨迹来源和规范化规则见 `tests/fixtures/runtime_equivalence/provenance.json`。后补的恢复轨迹也通过加载该原始 Runtime 生成，未使用新实现生成期望。

Runtime 从 4,450 行、107 个方法收缩到约 1,720 行、36 个方法。保留 `AgentRuntime` 导入路径、构造参数、`run/resume/model_accounting` 和 RuntimeDriver；未修改 checkpoint schema、模型未知用量政策、工具重试政策或持久化事务实现。所有生产新模块均在模块文档说明入口、生命周期、数据边界及异常责任。

### 6.2 方法与状态 owner

| Owner | 原 Runtime 方法族 / 当前入口 | 唯一状态及边界 |
| --- | --- | --- |
| `execution/bootstrap.py` | provider adapt/binding/display、绑定校验、pending model request 对账、窗口校验、ToolContext reset/restore | 不缓存执行状态；绑定写入复用原 Store guarded update；request 对账返回候选，由 Writer 保存 |
| `execution/scope.py` | ownership/lease/assert、workspace、managed command、deadline、cleanup | ownership、heartbeat、managed sandbox、deadline；清理失败保留 recovery/lease 保护并传播原异常 |
| `execution/memory_runtime.py` | 初始化/恢复、initial/tool/checkpoint ingest、update、fallback、episode/semantic 观察、去重查询 | 唯一 MemoryManager 与原 11 个统计量；snapshot 深拷贝；layered 路径不构造旧 manager；保留 run/resume 的原参数差异 |
| `execution/tool_execution.py` | prepare/commit batch、execute/replay、settle/cancel、reconcile、retry materialization、failure group 观察 | tool recovery state 与 call labels；按原 batch 顺序恢复；提交结果后返回 ToolExecutionReceipt；输入抢占逐个 yield receipt，呈现失败不会提前结算后续调用 |
| `execution/approval_flow.py` | approval wait/renew/config version | 无额外审批真相副本；等待时同步 Store 已提交的 Task version/runtime_condition 后抛 ApprovalPending |
| `execution/checkpointing.py` | checkpoint/initial 构建、usage 映射、task/step/checkpoint 保存、event sequence | 无 checkpoint 缓存；保存成功后才调用 CheckpointAcceptedPort；执行观察白名单不覆盖 context intent、输入水位或 pending effects |
| `execution/session_inputs.py` | pending/history/consume、用户时间戳、完成 assistant Turn | 无额外输入游标；先失效旧 request，再追加输入、保存 checkpoint、发事件；supersede 保留原 raw user 呈现 |
| `execution/context_bridge.py` | turn input、facts/authority/dependency、tool 呈现、preparation generator 接入、snapshot、accept | 持有当前 ContextService/ContextCommitAdapter；不复制 context 算法；accepted 顺序为 commit adapter 后 context messages |
| `execution/run_policies.py` | budget、reminder/finalization、review、重复动作/错误决定 | RunPolicyState 持有 exploration state；PolicyFacts 是脱离 Task 的配置副本；纯函数不访问 Store/EventLogger/文件，不改变 Task |
| `execution/reporting.py` | verification 收集、ReportInputs、build_report | 只读事实和各 owner 快照；保留归档可读性、unknown 和验证范围，不增加统计计数 |
| `execution/runtime_events.py` | `_emit` 的事件封装 | EventLogger 接入及原 fragment prompt-version 标签 |
| `intelligence/answer_evidence.py` | EvidenceRef/Finding/ExplorationAnswer、parse_answer、committed_visibility、draft_reference_feedback | 纯解析/引用匹配；evaluation 显式重导出；gold/corpus/评分仍在 evaluation |
| `runtime.py` | 启动/恢复、单步协调、Task 状态转移、异常分类、完成/暂停/取消 | task scope identity 和服务引用；StepProgress 实际承载单步消息、schema、重复/失败/耗时进度；PreparedStep 与 ToolExecutionReceipt 明确回放和提交结果 |

Runtime 实际删除的可变字段为：`_context_commit`、`_exploration_state`、`_heartbeat`、`_ownership`、`_task_deadline_monotonic`、`_tool_call_labels`、`_tool_recovery_state`、`_memory_manager`、`_working_memory`、`_episodic_memory`、`_semantic_memory`，以及 `_memory_retrievals/_memory_retrieval_hits/_memory_retrieval_tokens/_memory_stale_hits/_memory_security_filters/_max_memory_context_tokens_used/_max_memory_context_occupancy/_semantic_facts_created/_semantic_facts_superseded/_semantic_duplicates_suppressed/_semantic_conflicts_rejected`。

### 6.3 依赖与提交关系

```text
AgentRuntime → bootstrap / scope / inputs / tools / writer / context bridge / memory / policies / report
scope → ownership manager / managed sandbox / workspace adapter / 窄 Store port
tools → gateway / approval flow / recovery algorithms / memory 去重 port / scope lease port
inputs → session Store port / bridge append / checkpoint save port
writer → checkpoint Store port → 成功后 bridge.accept_committed
bridge → ContextService + ContextCommitAdapter / model calls / inputs / owner snapshot callbacks
memory → MemoryManager + ContextMemoryAdapter / memory Store port
policies → PolicyFacts + ledger/evidence snapshots → RunPolicyDecision
report → facts + context/model/memory/recovery snapshots
answer_evidence ← evaluation 显式重导出
```

新服务不接收 AgentRuntime，也不通过回调访问其私有布局。Memory 的 plan 回调只闭包引用 ToolContext。持久化仍使用现有事务；模型 response commit、effect batch commit 和工具 claim/执行/result commit 之间的边界保持分离。未添加 workflow 巨型替代类或通用 services 字典。

### 6.4 最终单步流程与异常责任

1. 恢复 policy/tool recovery state，建立 StepProgress，恢复 context，设置包含已耗时的 deadline。
2. 检查 terminal compaction、时间与 control，加载持久 step/明确批准的 retry，在允许的边界消费输入。
3. 收集只读探索事实，应用策略，准备 context window；预算不足时仍允许原来的再次准备和 request identity 重建。
4. freeze request，保存 pending request checkpoint；无 response 才请求模型；已有 response 通过 PreparedStep 读取有序 effects/preconditions。
5. 准备 effects，明确提交 Provider response，必要时重新准备，再提交 effect batch，保存 pending effects。
6. usage/cache 去重记账并保存，追加 assistant，优先处理新输入，之后才做 completion/review。
7. 逐工具检查 control/输入，交 ToolExecutionService claim/replay/execute/commit，呈现 observation，摄取 memory，更新失败计数；保留工具批次呈现时点。
8. 记录 step，更新 memory/stable epoch，保存下一 checkpoint 和 Task，返回一个 RuntimeAdvance。

输入抢占和 exception mapping 留在 Runtime，因为它们决定跨模块 Task/step 的状态与推进时点。ApprovalPending 返回等待；InputRevisionConflict 进入输入抢占；ControlRequested 处理既有 control；Provider 配置/连接/截断等保持 pause 分类；StateConsistencyError 保持专用失败路径；LeaseLost/SandboxCleanupError 继续传播。transport interruption 的 elapsed 更新、持久 checkpoint 重载、不同 context 模式的 pause/fail 差异均保留。

### 6.5 兼容入口与测试注入迁移

保留的少量 Runtime helper：

- `_adapt_provider/_binding_for_provider`：既有 model-call/provider fixture 使用的静态适配入口；新生产代码直接调用 bootstrap。fixture 改为 bootstrap 后可删除别名。
- `_new_context_service/_new_context_memory`：现有 compaction、memory/prefix fixture 的工厂接缝；不被新服务反向调用。所有 fixture 改为直接注入 ContextService/ContextMemoryAdapter 后可收缩。
- `_request_model`：verification、checkpoint-resume、episodic 与 Docker acceptance 的既有请求中断接缝；其内部只构造调用策略并调用 ModelCallService。调用方迁移到 model-call 服务入口后可合并。
- `_context_identity`：uncompressed checkpoint fixture 使用；该 fixture 改为 ContextService.context_identity 后可删除。

`_persist_checkpoint/_persist_task` 不在生产 Runtime 保留。`tests/support/runtime_hooks.py` 中的 WriterHookRuntime 仅供测试，将原故障注入接到真实 Writer 保存入口，覆盖 context publication 和输入消费触发的保存。直接 `_execute_or_replay/_prepare_model_response` 注入已迁到工具服务；`_context_commit/_context_turn_input/_context_dependency_matches/_append_prompt_messages` 调用已迁到 bridge。评测及两个 benchmark 脚本的旧引用同步更新，但未运行 benchmark。评测中的历史 `_retrieve_memory` helper 通过现有 memory adapter 取得结果，未新增生产回调。

### 6.6 行为比较与验证结果

七份冻结轨迹逐字段一致：ordinary、layered_harness、transaction_before、transaction_after、input_supersede、approval_resume、bounded_review。比较完整模型消息/schema、事件顺序和载荷、Task/report、checkpoint、step/effect/approval 边界状态及独立 fsync 外部动作审计。

仅规范化明确列出的 wall duration 和临时根路径；UUID/UTC 在生成点固定。bounded 的环境观察在源头固定，审批身份先验证原 effect fingerprint/ID，再根据规范化根路径重新计算，未删除任意 hash 或 request 身份。外部审计只移除测试 harness 的时间戳。事务提交前中断保留 recovery-required，提交后中断回放结果，两者外部动作均恰好一次；输入抢占不执行旧动作；审批后恰好执行一次；bounded review 恰好一次并进入原 finalization 提醒。

测试默认 `uv run --frozen pytest -p no:cacheprovider --basetemp <独立仓库内目录> --tb=short <明确文件或 node id>`，使用仓库内 UV cache，避免当前沙箱的默认临时目录权限错误。没有修改断言、添加 xfail 或改变跳过条件。

| 定向范围 | 结果 |
| --- | --- |
| 核心 `test_runtime`、session、module contracts 修改前基线 | 27 passed / 13 failed，失败均在 session，见下文 |
| memory manager/working/episodic/semantic、task-local memory、verification、failure evidence | 修改前后均 45 passed / 相同 2 failed |
| scope/ownership/managed command/workspace + effect/approval/tool recovery/policy/provider persistence 最终回归 | 60 passed |
| context recovery、layered harness、checkpoint publication atomicity、prompt prefix recovery、冻结轨迹 | 74 passed / 1 个旧私有入口调用失败；入口迁移后该失败用例在后续 62 passed 的回归中通过 |
| StepProgress/PreparedStep 调整后的 core/context/approval/module contracts | 52 passed；另两份冻结轨迹捕获到诊断事件名迁移错误，修复后七份轨迹全部通过 |
| 最终 policies/retrieval scoring、所有独立 service/owner contracts、AST gates、七份冻结轨迹 | 104 passed |
| plan mutation、合法 rewrite、before/after commit 与 checkpoint crash、state consistency | 6 passed |
| 最终 session、verification、provider runtime、无 Store plan boundary | 28 passed / 14 个基线失败（session 13 + unknown-usage 1） |
| layered context、fragment、compaction fidelity、tiered recovery、uncompressed、harness mock runner 故障注入迁移 | 126 passed；另 3 个受 Windows GBK 默认解码影响，以 `uv run --frozen python -X utf8 -m pytest` 定向复跑后全部通过，共 129 passed |
| Ruff check / format | 37 个修改或新增 Python 文件全部通过 |
| mypy | 17 个修改或新增生产 Python 文件全部通过，无新增 ignore |
| git diff --check | 通过 |

新增独立用例无需构造 AgentRuntime：Memory snapshot 脱离源对象与第二 Task reset；report 只读且保留 unknown；Writer 使用真实临时 SQLite 验证提交后接受；Scope fake manager/sandbox 验证 acquire/start/stop/terminate/unbind/release 和 cleanup failure 的租约保护；ToolExecutionService 回放真实已提交结果且无额外外部动作；纯策略验证等于/超出预算、pending effects、unknown usage 和提醒/review cursor 恢复。AST 门禁覆盖直接/别名/实际动态 import、owner 私有字段、Runtime 状态回流和保存绕过。

### 6.7 保留的基线失败与验证限制

会话基线的 13 个 node（均为 `tests/integration/test_session_runtime.py`）在重构前后相同：

- `test_session_service_resume_runs_new_task_and_allows_close`
- `test_new_input_during_provider_call_cancels_stale_write`
- `test_effect_claim_atomically_rejects_a_newer_input_revision`
- `test_effect_claim_atomically_honors_a_racing_cancel_request`
- `test_recovery_uses_persisted_request_watermark_for_stale_response`
- `test_pause_settles_before_release_and_resume_continues_persisted_step`
- `test_ordinary_session_resume_stops_at_existing_recovery_requirement`
- `test_checkpoint_replays_committed_observation_and_keeps_pending_batch`
- `test_replayed_model_response_usage_is_accounted_exactly_once`
- `test_in_flight_unpersisted_response_marks_remote_usage_unknown`
- `test_second_task_inherits_session_dialogue_but_resets_task_state`
- `test_second_task_requires_a_new_one_time_approval`
- `test_new_input_pairs_completed_calls_before_cancelling_pending_approval`

这些 fixture 的旧 FakeProvider output limit 与新任务默认 context 配置不匹配，代表路径在发送模型请求前即以 `context_budget_configuration_invalid: no checkpoint headroom` 暂停，导致后续预期不成立。未修改默认配置或放宽预算来使这些原测试通过；新增独立边界轨迹使用有效配置验证实际抢占/审批/恢复。

另有三个已知失败：

- `tests/e2e/test_working_memory_runtime.py::test_runtime_persists_completed_phase_promotions`
- `tests/e2e/test_semantic_memory_runtime.py::test_runtime_replaces_stale_fact_and_promotes_test_verified_value`
- `tests/integration/test_provider_runtime.py::test_retry_reservation_releases_only_a_confirmed_unsent_attempt[True]`

前两项重构前后均缺少测试预期的 semantic promotion；后一项保持已发送且用量未知时暂停，不改为零用量或自动完成。

两个耗时测试批次被中断，不能记为通过：基线 `test_runtime_reliability.py::test_r2_r3_batch_and_local_capacity_recover_with_real_gateway[14000]` 长时间未结束；`test_tiered_compaction_diagnostics.py::test_real_adapter_receipts_and_append_prefix[first-4-None]` 长时间停留在首个 pending request，检查 SQLite 时尚无 provider attempt。未修改测试超时/skip 或运行真实模型；其余脚本式故障注入测试另行执行并记录。未运行全量、full_evaluation、benchmark 命令、真实模型、Docker 或服务器实验；harness runner 仅通过既有 FakeProvider pytest 用例验证。


### 6.8 交付结论

TASK-01 至 TASK-08 已完成主体实现和上述定向验证。首次交付后审查确认两项遗漏，现已修复并完成 6.9 记录的定向回归；收尾结论以补充记录为准。16 个既有业务失败和两个长时间未结束的测试仍作为验证限制保留，不因本次修复而视为通过。七份冻结轨迹及独立外部动作审计、模块门禁和静态检查的既有结果不变；本次只复验其中直接受影响的轨迹。工作区保留实现、测试和本记录，未创建提交或运行远程实验。

### 6.9 审查发现与修复任务（2026-10-16）

#### FIX-01：禁用旧记忆时不提前计算观察参数

- **背景与问题**：原 `_observe_memory` 在 MemoryManager 未启用时直接返回。拆分后 Runtime 在调用 `RuntimeMemoryAdapter.observe_tool` 前就求值 `changed_paths()` 和 `diff()`，适配器内的提前返回已无法避免文件读取和完整 diff 计算。默认 layered 信息管理路径没有旧 MemoryManager，却在每个工具后重复计算并丢弃这些结果。相同的三次读取，审查对照中旧版只在最终报告计算一次 diff，新版计算四次。checkpoint 观察参数也存在同类的提前求值。
- **修复范围**：在 Runtime 的 tool/checkpoint memory 观察入口，先通过已有 `initialized` 能力判断是否有 MemoryManager，再收集参数并调用适配器。保留适配器自身的防御性检查，不新增 manager 副本或反向 Runtime 回调。
- **行为边界**：启用记忆的历史配置继续摄取所有原有 tool/checkpoint 事件；报告、上下文和工具呈现确实需要的文件观察不跳过；工具提交、消息追加、失败计数和 checkpoint 保存顺序不变。
- **回归要求**：在真实临时 SQLite + FakeProvider 的 Runtime 场景中覆盖 layered 禁用记忆与 harness 启用记忆。三次读取后，layered 只在报告阶段计算一次 diff，报告仍包含真实修改；启用记忆时保留三次 tool 摄取、checkpoint 摄取及报告 diff。

#### FIX-02：迁移硬退出恢复测试的租约时钟注入

- **背景与问题**：`test_hard_process_exit_releases_locks_and_resumes_without_resending` 仍替换 `patchloop.runtime.ExecutionOwnershipManager`，实际创建点已移到 `patchloop.execution.scope`。测试设定的过期时间未生效，恢复继续等待租约，`results` 为空，`response` 场景最终在索引结果时失败。审查中仅更正临时脚本的注入位置后，同一场景通过。
- **修复范围**：将测试时钟注入迁到 Scope 实际使用的 manager 创建点；保留真实进程退出、持久化租约、已提交 response 和记账恢复，不修改生产租约期限，不直接清空数据库锁或租约。
- **回归要求**：复用该测试的 `response`、`terminate` 两个受影响参数，验证租约有效时阻止接管，模拟过期后恢复完成，恢复不重发模型请求且账本只结算一次。补充结果非空的断言，使未来注入失效时直接显示恢复状态。`ledger` 参数未使用此注入，本轮不重跑。

#### 修复验证记录

两项修复均已完成：

- FIX-01：Runtime 的工具观察和 checkpoint 观察均先判断 `self._memory.initialized`，再计算工作区观察参数。适配器接口、状态归属和持久化边界不变。
- FIX-02：既有硬退出测试改为向 `patchloop.execution.scope.ExecutionOwnershipManager` 注入时钟，并在读取恢复结果前断言恰好有一个结果，失败时输出完整恢复状态。
- 新增 `test_memory_observation_collects_diff_only_when_enabled`，覆盖默认 layered 与历史 harness 信息管理配置。修复前定向执行 layered 参数，明确失败于 `diff.call_count == 1`（实际为 4）；修复后 layered 仅计算一次，harness 保留三次摄取加最终报告共四次。两种配置都核对报告的真实文件修改、工具历史、任务完成和模型请求次数；启用记忆时还核对每个 tool 事件及 checkpoint 事件恰好摄取一次。

本次定向 pytest 命令（PowerShell，沿用现有 `.venv`；仓库内临时目录已存在）：

```powershell
$env:TEMP = (Resolve-Path .tmp-review-runtime).Path
$env:TMP = $env:TEMP
$env:PYTHONUTF8 = '1'
.venv/Scripts/python.exe -X utf8 -m pytest -p no:cacheprovider --basetemp .tmp-review-runtime/fixes-green --tb=short -q tests/integration/test_runtime_equivalence.py::test_memory_observation_collects_diff_only_when_enabled tests/integration/test_runtime_equivalence.py::test_frozen_runtime_trace 'tests/integration/test_framework_execution.py::test_hard_process_exit_releases_locks_and_resumes_without_resending[response]' 'tests/integration/test_framework_execution.py::test_hard_process_exit_releases_locks_and_resumes_without_resending[terminate]'
```

| 本次范围 | 结果 |
| --- | --- |
| 新增 memory 观察回归：layered / harness | 2 passed；未启用记忆时不再重复生成 diff，启用时保留摄取与报告 |
| 直接受影响的冻结轨迹：ordinary / layered_harness | 2 passed；消息、事件、checkpoint 和报告仍与原基线一致，未重生成期望 |
| 硬退出恢复：response / terminate | 2 passed；租约到期前拒绝接管、到期后恢复、不重发请求、只结算一次 |
| pytest 合计 | **6 passed，19.61 秒** |
| `ruff check` / `ruff format --check`：`src/patchloop/runtime.py`、`tests/integration/test_runtime_equivalence.py` | 通过，2 个文件已符合格式 |
| `mypy src/patchloop/runtime.py` | 通过，1 个生产文件无问题 |
| 修改文件空白检查 | 通过；未跟踪的新测试和原开发文档另行检查尾随空白 |

仅运行新增回归、直接受影响的旧用例和改动文件的静态检查。其余五份冻结边界轨迹、`ledger` 参数、此前通过且未受影响的测试均未重跑；未运行全量、benchmark 命令、真实模型或服务器实验。16 项基线失败和两个未完成测试仍按 6.7 单独保留，本次不修改或扩大其验证范围。
