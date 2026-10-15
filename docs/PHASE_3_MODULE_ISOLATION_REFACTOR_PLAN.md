# P3：模块隔离与渐进重构开发方案

日期：2026-10-14。状态：TASK-01 至 TASK-07 主体已实施；复核的 132 项定向功能测试通过，类型契约与新增文件格式仍待收尾，尚未完成最终验收。交付记录见第 8 节，待修复项见 8.6。

原始交付为开发文档，现按本方案实施。实现基线是本方案编写时的当前工作区，包含最近的批量工具结果预算、任务结束机制、历史分页和来源截断标记修复；不能直接以尚未包含这些修改的 HEAD 作为行为基线。

## 1. Goal

将 PatchLoop 逐步整理为模块化单体，先把上下文管理和模型调用生命周期从 `AgentRuntime` 中隔离出来，保持现有模型输入、策略选择、任务行为、持久化格式、事务和恢复边界。

本轮完成后应满足：

- 修改摘要选档、历史降载或上下文发布流程，主要修改 `context/`；不需要修改 Provider attempt、工具 effect 或任务完成机制。
- 修改请求记账、响应回放和网络调用协调，主要修改模型调用服务；不需要在普通请求和各类压缩流程中分别实现。
- 工具执行结果与模型可见展示有明确边界，展示操作不能回写执行事实。
- Runtime 保留任务状态机与跨模块协调；存储层继续执行原有事务内校验和原子提交。
- 任一迁移步骤都可独立验证和回退，不引入同时运行的两套 Runtime 或两份可变状态。

### 1.1 Scope

当前实施范围为 TASK-01 至 TASK-07：行为基线、契约、公共模型调用服务、上下文展示与准备、压缩流程、恢复兼容和依赖门禁。

本轮不改变提示词、默认配置、摘要档位、软硬约束、预算算法、重试次数或等待时间，不增加模型调用，不调整任务完成规则。保留 legacy/stable/append-only、`harness_v1`、`layered_v1` 和 `uncompressed_v1` 的已有语义，不借重构统一它们目前有意不同的行为。

不整体重写工具、记忆、SQLite 或 CLI，不引入微服务、消息队列、插件框架、通用事件总线、新数据库或新 agent 框架。后续模块的隔离方向见第 4 节，不属于本轮必须实现的任务。

## 2. Design

### 2.1 当前实现与复用依据

| 当前位置 | 已确认职责 | 本轮处理 |
| --- | --- | --- |
| `runtime.py::AgentRuntime._advance_once` | 上下文准备、模型调用、响应提交、effect 批次、工具执行、结束判断在同一流程中协调 | 保留执行顺序，迁出上下文与模型调用实现 |
| `runtime.py::_request_model` 及相邻方法 | admission、请求登记、attempt、费用预留、usage、控制检查、响应回放 | 提取公共模型调用服务，继续调用现有 Gateway |
| `runtime.py::_prepare_layered_window/_prepare_append_only_window/_compact_tiered_window` 等 | 上下文发布、记忆投影、预算、压缩、证据、恢复与统计 | 提取上下文服务和策略工作流 |
| `context/builder.py::ContextBuilder` | 无 Provider/数据库副作用的上下文选择和发布预览 | 保持纯逻辑，直接复用 |
| `context/tool_batch.py`、`presentation.py` | 结果展示、批量分配、分页回执和执行状态投影 | 复用算法，集中 Runtime 中的接入逻辑 |
| `prompt_cache/coordinator.py::PromptCacheCoordinator` | 前缀、epoch、冻结工具、发布及缓存统计 | 保持该模块的状态所有权，由上下文服务组合使用 |
| `providers/gateway.py::ProviderGateway` | 协议校验、流式事件、transport 重试和响应规范化 | 不再向其中加入 task/checkpoint/SQLite 协调 |
| `providers/context_budget.py` | 共享的窗口推导和 admission 计量 | 保持为唯一计算实现，不复制公式或引入第二套估算器 |
| `persistence.py::SQLiteStore` | request/attempt/effect/checkpoint 的事务、租约、版本与发布校验 | 保留现有提交方法与事务范围 |
| `execution/driver.py::RuntimeDriver`、`session/service.py::SessionService` | advance 驱动与会话应用入口 | 继续使用，不另起执行循环 |

相关既有方案：[提示缓存架构重构计划](PROMPT_CACHE_ARCHITECTURE_REFACTOR_PLAN.md)、[批量工具结果预算与任务结束机制修复方案](PHASE_3_TOOL_BATCH_AND_COMPLETION_PLAN.md)。本轮沿用已形成的 Coordinator、工具回执与事务设计。

外部资料用于确定边界，不作为“重构后解题能力会提高”的证据：

- [Hexagonal Architecture](https://alistair.cockburn.us/hexagonal-architecture)：应用依赖有明确用途的接口，由适配器连接外部技术。本轮只抽取实际消费者需要的接口。
- [Codex as a platform](https://developers.openai.com/blog/codex-as-a-platform)：客户端与可复用执行能力分离。PatchLoop 沿用共享 Runtime，不为 CLI 和 benchmark 建立不同执行路径。
- [Anthropic Managed Agents 架构](https://www.anthropic.com/engineering/managed-agents)：区分 session 记录、harness 和执行环境；会话日志不等于上下文窗口。本轮采用记录与模型视图分离，不照搬分布式部署。
- 本地 [DeepSeek Harness Agent 接口](../../deepseek-harness/packages/core/agent/README.md)、[执行驱动](../../deepseek-harness/packages/core/agent-loop/src/agent.ts)、[Session](../../deepseek-harness/packages/core/session/src/index.ts) 和 [压缩实现](../../deepseek-harness/packages/compaction/compaction-basic/src/index.ts)：公共接口、具体驱动、历史和压缩分工。依据前述模块讨论中读取的本地文件，未锁定其提交号，也未进行外部 agent 的运行对照。

### 2.2 模块职责与依赖

| 逻辑模块 | 唯一负责的决策或状态 | 本轮边界 |
| --- | --- | --- |
| 会话应用层 | 用户输入、启动/恢复/取消入口 | 保留 SessionService |
| 执行核心 | Task 生命周期、step/effect 顺序、任务预算终止、输入消费、完成判断 | 留在 Runtime/现有 execution 模块 |
| 模型调用服务 | logical request/attempt 协调、响应回放、模型用量和预留账本 | 本轮提取 |
| Provider Gateway/Adapter | 协议、网络重试、流、reasoning/answer 解析 | 原实现保持 |
| 上下文服务 | 模型视图、展示、发布、压缩工作流及相应统计 | 本轮提取 |
| PromptCacheCoordinator | 缓存前缀、epoch、冻结状态与缓存 usage | 保持原实现，由上下文服务独占组合 |
| 工具与动作执行 | 执行、权限、审批、effect 恢复、执行结果 | 不迁移，只提供观察数据 |
| 任务状态/笔记/记忆 | 各自权威状态、版本、检索与失效 | 原维护者不变，通过窄接口读取或调用既有操作 |
| 工作区/Sandbox/检索 | 环境、写入所有权、仓库证据定位 | 不迁移，不让上下文服务执行工具 |
| 持久化适配器 | 原子提交、租约/版本校验、记录读取 | 实现窄存储接口，继续共用 SQLite |

目标依赖关系如下，箭头表示调用或依赖；对存储和控制的依赖通过接口完成：

```text
CLI / SessionService / benchmark adapter
                    ↓
               AgentRuntime
           ┌────────┼───────────┐
           ↓        ↓           ↓
    ContextService  ModelCallService  现有工具/effect 执行
           │        ↓
           │    ProviderGateway → Adapter / Transport
           │
           ├─ ContextBuilder / ContextEngine / 展示与压缩算法
           ├─ PromptCacheCoordinator
           ├─ ModelCallPort ─────→ 同一个 ModelCallService
           └─ History / Notes / Memory / ContextCommit 等窄接口

Runtime 与服务所需存储接口 → 同一个 SQLiteStore
```

依赖约束：

1. 新服务不能导入 `AgentRuntime`、CLI、evaluation 或 benchmarks，不能接收整个 Runtime、ToolGateway、ToolContext 或任意属性访问代理。
2. `ContextBuilder`、预算计算和现有纯压缩函数不能获得数据库、网络或工具执行能力。上下文有副作用的工作流放在独立 service/workflow 文件中。
3. 模型调用实现不导入上下文服务或摘要算法；上下文只依赖模型调用契约。Gateway 不知道 Task 状态机和 checkpoint。
4. Runtime 是组装入口，向服务提供明确的依赖。允许带固定语义的窄回调/适配器，不允许 `runtime=self`、通用 `get/set/call` 或任意 checkpoint 字典更新接口。
5. 当前持久化代码已有对上下文校验算法的依赖。本轮不移动事务校验来追求表面单向依赖；依赖门禁针对新增服务，不追溯改造全部旧模块。

### 2.3 数据所有权与内部契约

以下内部类型可复用已有类型组合，不改变数据库 JSON 格式。名称按本节落地，字段可在文件内部按用途拆组；不能用一个携带所有运行时对象的 Context/Services 容器代替。

| 契约/对象 | 内容与操作 | 所有权 |
| --- | --- | --- |
| `ModelAccountingState` | input/output/cost、request/attempt 计数、已记账 ID、unknown usage、费用预留和 attempt 临时账本；导出/恢复现有 checkpoint 字段 | 仅模型调用服务可写 |
| `ModelCallPolicy` | Provider binding、任务预算的只读副本、当前模式需要的预留规则和单次调用 deadline；保留 layered 与历史模式差异 | Runtime 在 task/advance 边界提供；不允许服务修改任务配置 |
| `RequestAdmissionPolicy` | 本请求使用的输入上限、安全余量、估算版本及冻结窗口；值来自现有预算函数 | 上下文负责选用窗口，模型调用服务负责发送前按同一参数校验 |
| `ModelCallPort` | `execute`、`commit_response`、按 request ID 幂等的响应记账、request/receipt 查询和账本快照 | 普通任务与压缩共用同一实例；commit 与 execute 保持分离 |
| `ContextRuntimeSnapshot` | messages、冻结 tools、Coordinator snapshot、publication、pending/last compaction、reduction、相关计数与诊断展示计数 | ContextService 持有唯一活动状态；外部拿深拷贝快照 |
| `ContextTurnInput` | task/config 的只读投影、step/input revision、重放标志、计划与验证事实、当前环境、工具规格、执行核心生成的控制消息 | Runtime 提供；不包含可修改 Task/ToolContext |
| `PreparedContext` | 选定 window、冻结请求用 messages/tools、request identity 元数据、admission policy 和原有诊断 | ContextService 返回；不执行普通 agent 请求 |
| `ToolPresentationInput/Result` | 已提交 ToolResult 的只读副本、诊断/来源/验证投影，以及生成的 ModelMessage 和展示统计增量 | 执行事实归工具；展示结果归上下文 |
| `ContextCommitPort` | 保存指定上下文快照、读取已提交上下文快照、查询新输入是否出现；不能消费用户输入或修改 effect | Runtime 提供适配器，最后仍调用现有 `save_checkpoint` |

`ModelCallPort.execute` 返回完整响应或抛出现有异常，不隐式提交响应、不生成 effect、不发布摘要、不将 Task 改为完成。`commit_response` 返回存储侧规范化的响应；后续调用必须使用这个返回值，保留脱敏/continuation 校验后的语义。

普通请求的组装分两段：上下文返回候选视图；执行核心完成已有 finalization/预算决策后，由上下文的冻结入口生成最终请求。改变 finalization 标志或插入控制消息后，需要重新走现有 admission 与冻结检查；不能发送先前预览，也不能用新实现省略原有检查。

上下文查询接口按用途划分，复用原方法：

- History：历史列表、cursor、分页、调用顺序、诊断、不可变来源/证据记录及其幂等写入。
- Notes：任务笔记读取及既有 revision 校验下的失效操作。当前 `_prepare_layered_window` 的依赖文件检查保持时机，通过只读路径/摘要能力完成；ContextService 不取得任意文件写权限。
- Memory：既有 MemoryManager 的检索/投影与失效值查询。其 ingest 和权威状态变更仍由原维护者执行；不把记忆数据复制成 ContextService 的第二份权威状态。
- ModelCallStore：提取现有 `RuntimeStore` 中 request/attempt 相关签名，并补齐当前实现实际使用的 failed response 和 task attempt 查询；SQLiteStore 结构化满足接口，不新增通用仓储框架。

### 2.4 行为兼容与事务清单

“保持事务边界”同时包括：保留原子操作内部的校验，以及保留多个原子操作之间的可恢复阶段。不得将下表全部包装为一个跨网络的大事务，也不能把一个原子方法拆成多个独立写入。

| 阶段 | 现有操作 | 必须保留 |
| --- | --- | --- |
| 普通请求准备 | 冻结消息/工具和身份，保存 pending request checkpoint，再登记 request/attempt | request ID、input digest、绑定指纹与重放输入；网络之前的持久化次序 |
| 请求执行 | `begin_provider_request`、`begin_provider_attempt`、usage/失败记录 | lease、预算预留、unknown usage、取消/暂停、失去所有权的处理 |
| 响应保存 | `commit_provider_response` | 响应与 attempt 成功记录、相关 history/journal 同一事务；普通请求进入 RESPONSE_READY，压缩请求按原逻辑完成 |
| 普通响应进入执行 | 规范化 response → `prepare_effect_batch` → pending checkpoint 更新 | step 与有序 effect 的原子建立、task version 校验、request 完成；响应已落库但批次尚未建立时可回放 |
| 工具结果 | `commit_effect` / `commit_tool_result` 等现有路径 | 结果、history、验证/任务变更的既有事务；展示不能参与或改写该事务 |
| 压缩准备与收据 | 保存 intent/请求 → 模型调用 → 保存响应 → 记账/测量/推进 intent | 冻结请求和 source/catalog identity；已支付且已提交的响应复用 |
| 摘要/降载发布 | `save_checkpoint` 内发布校验与更新 | 在事务中再次检查新输入、笔记版本、来源、接受收据与 epoch，不能只在提交前检查一次 |
| 发布冲突 | 加载已提交 checkpoint，恢复 Coordinator/publication/counters，再走原错误路径 | 未提交的新 epoch、摘要和计数不得泄漏到后续请求 |

进一步固定以下约束：

- 保持 `RuntimeCheckpoint.schema_version`、字段名、默认值、`exclude_if`、ID 派生、序列化、digest、event 名与关键业务顺序。内部快照仍映射到原扁平 checkpoint；本轮无数据库迁移。
- `RuntimeCheckpoint` 暂留原位置。新服务通过内部快照和提交接口访问，不能因此导入 `SQLiteStore`；不为移动一个类型扩大持久化重构范围。
- ContextCommit 适配器在当前 advance 内持有最近提交的 checkpoint 基准；合并上下文允许字段、最新模型账本与已有耗时值，保留执行核心的 step、pending effect、输入游标、plan/recovery 状态。不能使用过期副本覆盖这些字段。
- 适配器负责原 `RuntimeCheckpoint` 的构造和存储调用；ContextService 只提供 typed snapshot。提交成功后才能将该版本作为持久基准；冲突按原恢复路径处理。进程在内存更新与持久提交之间中断，重启以已提交 checkpoint 为准。
- `ModelAccountingState` 复用当前 request/attempt 去重规则及旧 `accounted_model_response_steps` 兼容逻辑。普通成功响应、压缩成功响应、失败 attempt、未知费用的处理时机保持不变；不顺手统一当前不同路径的历史计数定义。
- 保留当前异常种类和处理位置：Provider/Gateway 网络重试、压缩内容重试、effect 恢复各自负责。模型调用服务不额外套 retry；内容错误不能变成 transport retry。
- `request_id` 等身份保持稳定；当前 timeout 的剩余时间调整以及其从 input digest 中排除的规则照旧，不把动态 deadline 加入稳定前缀。
- 保留工具组次序、assistant/tool 配对、原始参数、已提交前缀和 reasoning/continuation 处理。只有原实现允许修改的未提交展示或 epoch 切换内容可变。
- Raw History 保存的是实际捕获并按原安全规则归档的记录，并不保证原命令的全部输出都被捕获。来源不完整与展示缩减分开维护；内部拆分不新增模型可见 JSON 字段或改变提示词长度。
- TODO 完成和验证命令成功不自动结束 Task。现有 `provider_final`、finalization、预算和复审规则全部保留。
- 无 SQLite 的 legacy/FakeProvider 路径继续可用；原来要求 SQLite 的 layered/recovery 路径继续拒绝缺失存储。不能给无存储路径宣称新增恢复保证。

### 2.5 生命周期与组装

`AgentRuntime` 的现有构造参数、`run/resume` 和 SessionService 调用方式保持兼容。新增依赖注入参数只能是可选的 keyword-only 参数或内部工厂，默认组装现有 Provider/Store 实现。

每个 task scope 创建/恢复独立的 ContextService 与 ModelCallService，按当前 `run/resume` 的顺序恢复配置、Coordinator、账本及未完成 intent。Runtime 保留 lease/heartbeat、控制处理和执行环境生命周期；向服务提供固定的检查/轮询接口和同一个单调时钟。

服务不能自行启动 heartbeat、消耗用户输入、延长 deadline、重置预算、关闭共享 Store/Gateway 或清理 Sandbox。异常交回 Runtime 原有出口。跨 task 复用 Runtime 时不得残留前一个任务的 request、epoch、诊断和预留状态。

允许旧私有方法短期作为单行委托入口；不能保留第二份活跃计数器或双写 Coordinator。测试不再通过任意修改 Runtime 私有字段驱动新服务。

所有权分步切换：TASK-03 完成模型账本的单一 owner 切换；TASK-04 先迁出展示和候选准备，ContextService 暂以输入快照和返回候选工作，Runtime 仍是上下文提交的唯一协调者；TASK-05 迁完旧压缩分支后，一次性将活动上下文状态移交 ContextService。过渡阶段不在两个对象中各保留一份长期可变状态，也不引入用户可选的重构模式。

## 3. Implementation Tasks

### TASK-01：固定本轮行为基线与恢复断点

**Goal**

在移动实现前，明确可观测的等价性标准，复用已有测试保护最近修复和付费请求恢复。

**Files / Symbols**

```text
tests/integration/test_provider_runtime.py
tests/integration/test_provider_persistence.py
tests/integration/test_harness_baseline_smoke.py
tests/integration/test_context_recovery.py
tests/integration/test_tiered_compaction_recovery.py
tests/integration/test_fragment_compaction_runtime.py
tests/integration/test_verification_runtime.py
tests/integration/test_context_history.py
tests/support/ 下已有 FakeProvider/临时 SQLite/故障注入设施
```

**Changes**

1. 记录实施开始时的 revision 和工作区差异摘要；保护已有未提交实现，禁止以 reset/checkout 回到旧行为来建立基线。
2. 优先给现有代表性用例补充少量观察断言：Provider messages/tools/purpose/output limit、request/digest、tool 执行次数、账本、checkpoint、任务结果和失败分类。避免为每个内部方法建立镜像测试。
3. 如现有断言不足，增加小型确定性契约 fixture：普通请求与响应回放、harness 直接/软选档、layered 压缩/恢复。冻结时钟和身份源；仅排除墙钟耗时等明确非确定字段。不能忽略请求指纹、摘要内容、工具参数或 pending 状态来使比较通过。
4. 列出已有故障注入断点：request/intent 保存后、响应收据后、effect batch 前、测量后、下次请求准备后、发布前/后。后续移动注入点时保持同一提交阶段。

**Tests / Done When**

先运行以下现有关键用例，作为无行为变化的迁移起点；其余相关用例在对应 Task 执行：

```powershell
uv run --frozen pytest tests/integration/test_provider_runtime.py tests/integration/test_provider_persistence.py tests/integration/test_harness_baseline_smoke.py tests/integration/test_verification_runtime.py::test_completed_plan_does_not_finish_or_extend_budget tests/integration/test_context_history.py::test_history_batch_reallocation_preserves_page_cursors
```

若发现既有失败，先记录并定位其是否影响本轮契约；不能把修复行为变化混进纯移动。受影响迁移须有明确处理结论，不得删除断言。

### TASK-02：建立状态快照与窄接口

**Goal**

为模型调用、上下文和 Runtime 的连接定义可测试契约，并保留现有 checkpoint 格式。

**Files / Symbols**

```text
src/patchloop/execution/model_call_contracts.py       新增：调用策略、Port、控制契约
src/patchloop/execution/model_accounting.py          新增：账本及快照映射
src/patchloop/context/runtime_contracts.py           新增：上下文输入/快照/提交与查询契约
src/patchloop/persistence_contracts.py               提取消费者所需存储 Protocol
src/patchloop/runtime.py::_checkpoint、run/resume 组装与恢复
src/patchloop/persistence.py::RuntimeCheckpoint      只核对兼容，原则上不改格式
tests/unit/test_runtime_module_contracts.py          新增：关键往返和所有权约束
```

**Changes**

1. 按 2.3 节落地契约，优先使用现有 `ProviderRequest/ModelResponse`、publication/intent、Coordinator snapshot、HistoryPage 等类型，不另造平行消息协议。
2. 将模型用量/预留状态集中到一个对象；现有 `_checkpoint`、report、budget check 通过快照读取。迁移中的旧属性若必须兼容，只能委托到这个对象。
3. 建立上下文快照与 RuntimeCheckpoint 的单一映射。Coordinator 内部仍维护 cache usage；不要把 cache hit 和总 input/output 再放入另一份活跃账本。
4. ContextCommit 适配器采用明确字段白名单/typed 参数，按 2.4 节合并当前执行状态；禁止向上下文暴露完整可写 checkpoint 或 `save_task/prepare_effect_batch`。
5. 租约、控制轮询、时钟、事件输出均提供固定签名接口。业务事件仍在原阶段产生，事件输出不能承担业务状态提交。

**Tests / Done When**

- 旧 checkpoint 读取→内部快照→原格式输出保持关键字段、默认省略和验证语义；恢复 pending request/compaction 与非空 unknown usage。
- 展示输入深拷贝后修改候选，不影响 ToolResult、计划或已提交历史。
- ContextCommit 不覆盖 pending effect、input revision、tool recovery、plan 等执行状态；恢复后模型记账不重复。
- 运行新增契约测试及 `tests/unit/test_context_window_policy.py` 中序列化相关用例。仅增加这些关键风险测试，不为纯字段搬运逐字段复制测试。

### TASK-03：提取公共模型调用服务

**Goal**

普通请求和所有压缩请求使用同一套请求恢复、attempt、预算预留及记账实现。

**Files / Symbols**

```text
src/patchloop/execution/model_calls.py               新增：ModelCallService
src/patchloop/execution/model_accounting.py
src/patchloop/runtime.py
  _request_model、_commit_provider_response、_finish_provider_attempt
  _account_provider_attempts、_release_succeeded_reservations
  _provider_reservation、_layered_token_reservation、_provider_request_exists
  _provider_request_id、_record_model_usage 及调用点
src/patchloop/providers/gateway.py / context_budget.py / continuation.py
  复用现有接口与规则，不复制实现
```

**Changes**

1. 将上述模型调用协调迁出 Runtime。稳定 request ID 算法保持原样；压缩的 part/suffix、输入 revision 和 epoch generation 不变。
2. `execute` 保留发送前 admission、task/provider binding 一致性、当前模式的 deadline 和预留检查，接着走现有 Gateway。回放仍校验已保存响应的 binding、digest 和 continuation。
3. 保持普通调用点的顺序：准备 step/effects → commit response → 必要时按规范化响应重建 step/effects → `prepare_effect_batch` → checkpoint → 原记账阶段。不要在 `execute` 内提前提交或记账成功响应。
4. 压缩、修复摘要和选档调用点同样使用 `execute/commit_response/记账`，但保留各自原来的收据和状态推进次序。账本接口幂等；调用服务不能决定候选是否可发布。
5. ATTEMPT_STARTED/FAILED/USAGE、failed response、unknown usage、reservation 释放和恢复均整体迁移；保留 legacy response 的 `request_id` 兼容处理及无存储路径。
6. 控制异常按原类型上抛；网络重试仍只由 Gateway/Transport 负责。不调整当前重试配置及其适用范围，不把特定实验配置提升为新的全局默认。
7. `_reconcile_pending_model_request` 中对 request/attempt 的查询改为调用服务接口；是否清理 pending 标记、暂停或转为 recovery 仍由 Runtime 的原恢复逻辑决定。

**Tests / Done When**

```powershell
uv run --frozen pytest tests/integration/test_provider_runtime.py tests/integration/test_provider_persistence.py tests/integration/test_integration_stability_provider.py
```

- RESPONSE_READY 之后中断，恢复不增加网络调用；已发送且未提交完整响应时保持原未知结果处理。
- partial/truncated 输出只留失败证据，不产生 effect 或被接受摘要。
- 重试前后的费用预留、失败 usage、unknown usage、lease 失效和暂停/取消与基线一致。
- 默认不运行真实 Provider 测试。只有实际修改 Gateway/Transport 时才追加相应单元测试文件。

### TASK-04：提取工具展示与上下文准备

**Goal**

集中上下文视图和预算准备，确保展示不修改执行事实，Runtime 不再直接实现窗口选择。

**Files / Symbols**

```text
src/patchloop/context/service.py                    新增：ContextService
src/patchloop/context/observation.py                新增：组合展示与统计
src/patchloop/context/builder.py / engine.py / presentation.py / tool_batch.py
src/patchloop/runtime.py
  _append_prompt_messages、_tool_observation、_verification_observation
  _tool_observation_body、_recovery_tool_observation、_layered_tool_observation
  _window_budget、_admit_request 及 _advance_once 的窗口准备/冻结接入
  _prepare_append_only_window / _prepare_layered_window 的非压缩部分
  _restore_prompt_cache、_context_identity
```

**Changes**

1. 先迁出观察组装：执行核心提供已提交结果、必要的诊断/来源/验证事实和工具组边界；上下文调用现有 envelope/batch/rebound 算法，返回展示与统计。不得重执行工具或补抓实时文件代替原始捕获。
2. 将入口规范化、静态批量保护和动态未提交尾部重分配接入 ContextService；保持 `_history_page_prefix` 的 cursor/hash/complete 语义，来源截断与展示截断保持独立，模型可见格式不变。
3. 将 bootstrap/restore、prepare/freeze、response usage 的缓存观察、checkpoint fields 收到上下文接口之后。本 Task 过渡阶段按 2.5 节由 Runtime 持有唯一活动状态，服务对快照生成候选；不建立第二个长期活动 Coordinator。TASK-05 完成后由 ContextService 独占组合 Coordinator，Runtime 只读取必要报告。
4. 将 append-only 和 layered 的普通准备分支迁入服务；legacy/stable 的现有 ContextEngine 和 MemoryManager 投影通过同一入口分派，但保留各自算法和开关。旧分支不能悄悄升级到 harness/layered。
5. 任务笔记失效检查、执行状态/环境投影继续在原阶段执行，依赖来自窄查询接口。状态栏不是计划权威；不得由摘要恢复/覆盖 TODO 或 verification。
6. Runtime 保留 finalization 与任务级预算决定；输出额度规则由调用策略/账本提供确定值。服务复用 `compute_prefix_budget/window_budget/admit_context`，保持触发、候选预检、最终发送检查的区别，不能合并成一个改变时机的新门禁。
7. `uncompressed_v1` 保留静态单工具/整批保护，到容量上限停止；不因抽取服务而触发动态缩减、选档或压缩。
8. 对需要压缩的候选返回明确的内部工作描述；在 TASK-05 完成前由 Runtime 临时调用原压缩方法，再以其最新上下文快照继续准备。候选通过现有提交点接受后才替换活动状态。这个过渡桥只存在于 Runtime，服务不反向调用 Runtime；下一 Task 删除桥接分支并完成状态所有权切换。

**Tests / Done When**

```powershell
uv run --frozen pytest tests/unit/test_context_builder.py tests/unit/test_context_presentation.py tests/integration/test_context_history.py tests/integration/test_harness_baseline_smoke.py tests/integration/test_uncompressed_context_runtime.py tests/integration/test_integration_stability_context.py
```

- 相同输入得到相同 messages/tools、分页回执、窗口决定与指纹；批量/单工具阈值不变。
- 构建/压缩候选不会修改工具原始结果、Raw History、已有工具参数和已提交前缀。
- 所有 feature 开关维持原语义；旧无存储模式不因服务抽取而被拒绝。

### TASK-05：提取压缩工作流并保留发布事务

**Goal**

ContextService 接管完整压缩生命周期，策略流程通过公共 ModelCallPort 调模型和原事务接口发布。

**Files / Symbols**

```text
src/patchloop/context/harness_workflow.py            新增：既有 append-only/harness/旧 epoch 流程
src/patchloop/context/layered_workflow.py            新增：layered 发布、分段摘要与修复流程
src/patchloop/context/tiered_workflow.py             新增：既有选档/fragment/reduction 编排
src/patchloop/context/service.py / runtime_contracts.py
src/patchloop/context/compaction.py / tiered.py / fragments.py / reduction.py / summary_evidence.py
  原有纯算法继续复用
src/patchloop/runtime.py
  _compact_layered_window、_compact_tiered_window、_commit_history_reduction
  _validate_or_repair_summary、_summarize_bounded_history、_compress_epoch
  _prepare_append_only_window 中的压缩部分
  _tiered_* 辅助方法、_emit_compaction_usage
```

**Changes**

1. 按已有路径划分三个内部工作流，ContextService 统一分派，不增加插件注册器或新策略枚举。工作流使用同一 ContextRuntime 状态和 ports，不各持一份 Coordinator、账本或发布状态。
2. 一次迁移一个分支，保留提示词常量、参数、selection→summary 对话、三次尝试等已有配置、失败分类和 publication policy。harness 的软选档超限继续按原硬约束发布，不变成强制重试。
3. pending intent、frozen request、source/catalog refs、window budget、authority/notes snapshot、accepted receipt 仍使用原类型及原保存时点。恢复中的 intent 不能用当前配置重建或重新选档。
4. 每次调用只通过 ModelCallPort，压缩成功收据与摘要发布分开。成功返回不代表可发布；失败收据不作为 assistant 历史或 accepted candidate。
5. local rebase、规则降载、LLM 压缩沿用当前计数定义与是否调用模型的差异。不能把一次仅降载算成新增摘要调用。
6. 发布通过 ContextCommit 适配器进入原 `save_checkpoint` 事务。新输入、笔记和来源校验保留事务内的最终复核；发生 `TieredPublicationConflict` 时恢复持久版本后执行原 stop/pause 逻辑。
7. 保留压缩耗时、deadline、预算和已记账状态跨恢复传递。中断后不重复已提交响应、epoch 或 history 记录。
8. 删除 TASK-04 的临时桥；Runtime 只调用上下文准备入口并处理既有异常/结果，不再实现 selection、summary repair 或发布算法。

**Tests / Done When**

```powershell
uv run --frozen pytest tests/integration/test_context_recovery.py tests/integration/test_tiered_compaction_recovery.py tests/integration/test_fragment_compaction_runtime.py tests/integration/test_compaction_fidelity_runtime.py
```

重点复用既有断点用例：

- `test_crash_recovery_keeps_identities_accounting_and_single_epoch`：选档/摘要收据、测量、下一请求准备和发布前后。
- `test_uncommitted_sent_response_is_not_resent`：已发送但未形成可信收据的处理不变。
- `test_new_input_race_never_publishes_stale_framework_view`：准备、响应和最终提交之间的新输入竞态。
- `test_reduction_publication_conflict_restores_saved_epoch`：发布冲突不泄漏内存 epoch。
- `test_fragment_resume_reuses_frozen_catalog_and_paid_response`：冻结来源、收据复用与计费去重。

如已有测试已覆盖某断点，迁移其注入位置即可，不再复制一套同义测试。

### TASK-06：收口 Runtime 接入、恢复与兼容入口

**Goal**

消除遗留双写和跨模块私有状态访问，保证 task/advance 生命周期与最近修复完整保留。

**Files / Symbols**

```text
src/patchloop/runtime.py
  __init__、_run_owned、_resume_owned、_advance_once、_checkpoint、_build_report
  _model_budget_error、_ordinary_output_limit、控制/所有权接入
src/patchloop/session/service.py / execution/driver.py    核对调用兼容
tests/integration/test_*recovery.py 中现有故障注入
tests/acceptance/run_validation_docker.py
benchmarks/prepare_post_stability_experiment.py
  仅适配已受影响的私有 hook，不执行真实实验
```

**Changes**

1. 启动与恢复分别建立服务状态；checkpoint/report 从唯一 owner 的快照读取，移除 Runtime 中重复的活跃账本、publication、pending intent 和 Coordinator 写入。
2. 任务级 budget exceeded、finalization、新输入 supersede、暂停/取消、effect 恢复和 `provider_final` 仍由 Runtime 决定。不得为了减少文件行数将这些判断混进上下文服务。
3. 将实际受影响的故障注入改到 ModelCallPort、ContextCommitPort、时钟或 Store 的同阶段操作。尤其保留“响应已提交、effect 尚未准备”和“已接受摘要、尚未发布”的注入位置。
4. 旧私有薄委托若保留，注明兼容用途，且只单向调用服务；在仓库内迁移新代码与测试后清除无使用者的委托。历史实验脚本只做必要适配，保持数据格式，不重跑历史实验。
5. 明确单个 Runtime 跨任务使用时的 reset/restore：新 task 不继承旧任务的计数、pending request、catalog、tool call labels、deadline 或 reservation；恢复 task 保留应恢复的值。
6. 保留现有用户入口、配置和旧数据库读取。CLI 不新增开关，SQLiteStore 不迁移表，不同时做 provider 配置清理或文件系统重构。

**Tests / Done When**

```powershell
uv run --frozen pytest tests/integration/test_verification_runtime.py tests/integration/test_runtime_ownership.py tests/integration/test_session_runtime.py tests/e2e/test_prompt_prefix_runtime.py
```

- 完成计划后仍有原本需要的模型轮次；预算不被延长。
- 大批工具结果→修改→测试→计划→最终回复的链路保持原行为。
- 所有权丢失不能继续写入或发起新调用；新用户输入按原边界进入任务。
- 若现有用例缺少“同一 Runtime 连续两个 task”，只补一组包含账本和 pending 状态的定向回归。

### TASK-07：建立依赖门禁并交付等价性结果

**Goal**

用明确的依赖检查和少量行为契约防止新服务重新耦合，形成可审查的重构交付。

**Files / Symbols**

```text
tests/unit/test_runtime_module_boundaries.py          新增：限定范围的 import 检查
tests/unit/test_runtime_module_contracts.py
docs/PHASE_3_MODULE_ISOLATION_REFACTOR_PLAN.md          回填交付，不另起平行方案
```

**Changes**

1. 使用标准库 AST 检查本轮新增 service/workflow 的直接导入及显式动态导入：禁止 runtime、CLI、evaluation、benchmarks、具体 SQLiteStore；model call 实现禁止依赖上下文 service/workflow。契约文件只依赖数据类型，不通过包级重导出偷偷装载运行时实现。
2. 对 ContextBuilder 等纯逻辑的数据库/网络依赖做小范围检查；不扩展为全仓库复杂架构扫描，不引入新依赖。人工复核构造参数，避免把整个 Runtime 藏在 callback/容器里。
3. 对照 TASK-01 的可观测契约，记录每条代表性路径的输入、调用次数、提交阶段和恢复结果。凡出现非允许差异，先判断并修复；行为变化另立任务，不以“重构顺便改进”解释。
4. 交付中列出迁出的方法与新 owner、原事务方法是否保持、checkpoint/config/event 兼容结果、已运行命令及测试数量、保留的薄委托和后续债务。
5. 验收看职责与调用边界，不设置 Runtime 必须降到某个行数、必须拆成固定文件数量或 benchmark 涨分的指标。

**Tests / Done When**

运行新增依赖/契约测试，并对最终实际修改的 Python 文件分别运行 `ruff check` 和 `ruff format --check`；对新增服务、工作流及其直接调用边界执行严格类型检查，使用 `git diff --check` 检查补丁。三项静态检查分别记录，不能以 lint 通过代替类型或格式通过。已有失败与迁移新增失败分开记录；本轮复核发现的收尾任务见 8.6。前面已经通过且之后未受影响的测试不重复执行，不扩大到全量 suite。

本轮默认不运行 benchmark、真实模型调用、Docker 验收或 lab-pc 实验。源码职责迁移的主要验收是确定性行为、事务与恢复等价；后续真实 smoke 如有需要需另行明确范围。

## 4. 后续模块隔离顺序

下表记录整体方向，不要求在 TASK-01 至 TASK-07 中顺带完成。进入下一批时，应针对当时实现补充具体任务与验收，避免边拆上下文边扩大到整个项目。

| 次序 | 后续边界 | 保留条件 |
| --- | --- | --- |
| 1 | 工具/effect 执行服务：`_execute_or_replay`、claim/commit、审批及未知结果恢复 | 复用现有 execution/effects/recovery 和 ToolGateway；intent→执行→确认的边界、写入租约及权限检查不能弱化 |
| 2 | 持久化内部拆分：schema/migration、codec、request/attempt、effect、history/checkpoint 等实现 | SQLiteStore 可保留兼容门面；跨表业务事务仍由一个协调方法提交，不把事务拆成 repository 各自 commit |
| 3 | CLI 命令组、服务组装和展示拆分 | CLI 与 benchmark 继续调用同一应用服务；运行时不导入评分、图表和命令解析代码 |
| 4 | Task/Notes/Memory 与工具上下文进一步收窄 | 以明确数据 owner 和版本操作替代共享可变 ToolContext；不新增跨 session memory 目标 |

仓库检索/Jedi、Sandbox 和 Workspace 已有独立模块，本轮只维护它们提供证据或环境能力的边界，不因本方案重新开发。

## 5. Execution Order

```text
TASK-01 行为与恢复基线
  → TASK-02 契约和状态所有权
  → TASK-03 模型调用服务
  → TASK-04 展示与上下文准备
  → TASK-05 压缩工作流
  → TASK-06 生命周期与兼容收口
  → TASK-07 依赖门禁与交付
```

每个 Task 保持可验证；TASK-05 的不同历史分支可以拆成小提交，但同一分支不能在旧 Runtime 和新服务里各保留一套执行实现。回退使用对应代码变更的版本回退；本轮没有数据库迁移，不增加运行时“双实现切换”开关。

## 6. Final Verification

验收按影响范围选用第 3 节明确列出的测试，依赖已通过结果，不在结束时机械重跑所有文件。

| 验收项 | 必须满足的结果 |
| --- | --- |
| 请求等价 | 相同输入、配置和脚本化模型响应下，messages/tools、purpose、生成额度、身份与指纹不变；没有额外模型调用 |
| 状态隔离 | 展示不修改执行事实；上下文不修改任务终态/effect；模型调用不发布摘要 |
| 账本等价 | 成功/失败/未知 usage、reservation、旧 checkpoint 恢复与 request/attempt 去重保持 |
| 事务等价 | 原子方法和事务内校验保留；响应→effect、收据→发布的恢复阶段不消失 |
| 中断恢复 | 已提交响应复用、已完成工具不重复执行、旧 owner 被阻止、发布冲突恢复旧 epoch |
| 策略兼容 | harness 直接/软选档、layered/tiered/fragment、legacy/stable 和 uncompressed 的现有分支保持 |
| 最近修复 | 批量结果可降载、分页 cursor 可继续、来源截断不被覆盖、计划完成不自动结束 |
| 对外兼容 | run/resume、SessionService、配置默认值、checkpoint/schema、事件和报告保持 |
| 架构约束 | 新模块不反向依赖 Runtime/CLI/benchmark，不接收整个运行时容器，无重复活跃状态 |
| 静态契约 | workflow 共享成员及跨流程调用有明确类型，ModelCallPort 覆盖真实调用；本轮新增类型错误清零，新增文件通过格式检查；既有债务单列 |

发现依赖既有缺陷才能完成迁移时，只阻塞受影响分支；记录具体失败、来源和影响，不通过改变策略/预算或跳过事务校验绕过。

## 7. Blockers

当前无需要新增设计决策或外部环境才能解除的模块迁移阻塞。8.6 的 REVIEW-01、REVIEW-02 已关闭，TASK-07 的本轮模块隔离验收通过；检查范围与保留问题见 8.6.2。这不代表全仓库 CI 全绿，8.4 的既有记忆提升失败及其他模块的类型/格式债务仍单独跟踪。

另保留与本轮迁移无关、已在原始 Runtime 复现的记忆提升基线失败，以及既有类型/格式债务。记忆提升失败见 8.4；静态检查的基线区分见 8.6，不因此扩大到其他模块的整体清理。

## 8. 实施与交付记录

### 8.1 起点与基线修复

- 起始 revision：`7ea83aca14bd0aa474ae72c6909351f87f17cc5e`；开始时 `git status --short` 为空，无需保留的未提交差异，未执行 reset/checkout。
- TASK-01 指定的 Provider Runtime 7 项、Provider persistence 4 项、harness 14 项、计划完成预算 2 项、历史分页 4 项均通过，共 31 项。
- Windows 默认临时目录不可写；所有测试改用各次独立的项目内 `--basetemp`，并以 `-p no:cacheprovider` 避免既有缓存目录权限问题。harness fixture 读取 UTF-8 JSON 时默认 GBK 解码失败，测试进程设置 `$env:PYTHONUTF8='1'` 后通过；未修改生产编码策略。
- `tests/support/tiered_fixtures.py` 的 24 KB 单行证据被现有整行工具批量预算全部省略，导致原版 Runtime 不再触发压缩。只将 fixture 改为多行证据；通过只读装载 `git show 7ea83aca:src/patchloop/runtime.py` 得到的原版 Runtime 验证，全部 26 项 tiered 恢复测试通过。
- `test_repair_crash_reuses_frozen_request_and_usage` 有同类单行问题。fixture 改为多行、每次读取 6000 字符，保留“两次读取后进入修复”的场景；用量断言改为按已知脚本响应求和，避免把历史中残留的压缩指令误当作新的 overflow 响应。原版 Runtime 上六个断点全部通过。未修改预算、策略或生产重试次数。
- 现有故障注入点继续覆盖：pending request/intent 保存、普通 response 提交后/effect batch 前、selection/summary 收据后、测量、下一请求准备、发布前/后、规则降载冲突、冻结 catalog 和付费响应回放。后续工作流迁移仍须逐个保留这些阶段。

### 8.2 最终职责与接口

| 任务 | 交付结果 |
| --- | --- |
| TASK-01 | 固定请求/收据/用量/发布断点；普通响应回放补充 binding、digest、pending request、attempt 和记账 ID 断言；保留原测试断言 |
| TASK-02 | 建立 `ModelAccountingState`、调用策略/Port、`ContextTurnInput`、展示输入/结果、`ContextRuntimeSnapshot`、`ContextPreparationState`、`PreparedContext` 及 History/Notes/Memory/Commit 窄接口 |
| TASK-03 | `ModelCallService` 独占请求/attempt 生命周期、响应提交/回放、费用预留及成功/失败/未知用量账本；普通和压缩共用实例 |
| TASK-04 | `ContextService` 接管观察展示、窗口与准入参数、消息规范化、legacy/stable 准备、批量展示、冻结请求和缓存响应观察；复用已有算法 |
| TASK-05 | `HarnessWorkflow`、`LayeredWorkflow`、`TieredWorkflow` 共用同一 ContextService 状态，接管 epoch、分段/修复、选档、fragment 和规则降载流程；发布进入 ContextCommitAdapter |
| TASK-06 | run/resume 建立任务级服务，Runtime 无上下文私有状态访问或重复账本；保留任务终态、输入消费、effect、租约和 finalization；迁移本地测试及诊断脚本注入 |
| TASK-07 | AST 门禁和定向行为验证通过；契约测试覆盖白名单、旧序列化、幂等用量、嵌套副本和失败候选；lint、定向严格类型及新增文件格式检查通过；8.6 两项收尾关闭，验证范围见 8.6.2 |

主要迁移对应关系：

- `_request_model` 内的登记、attempt、预留和恢复 → `execution/model_calls.py`；账本 → `execution/model_accounting.py`。`execute`、`commit_response`、`account_response` 仍为独立操作。
- `_prepare_append_only_window`、旧 `_compress_epoch` → `context/harness_workflow.py`。
- `_prepare_layered_window`、`_compact_layered_window`、`_validate_or_repair_summary`、`_summarize_bounded_history`、`_emit_compaction_usage` → `context/layered_workflow.py`。
- `_compact_tiered_window`、`_commit_history_reduction`、`_tiered_*` → `context/tiered_workflow.py`。
- 初始/恢复协调器、legacy/stable 窗口、工具批量展示、freeze/observe 和上下文计数 → `context/service.py`；具体观察渲染 → `context/observation.py`；系统提示常量 → `context/prompts.py`，原 Runtime 导入入口仍兼容。
- `PreparedContext` 返回候选状态、窗口及 debug；冻结阶段直接复用已有 `PromptCachePreparedRequest` 的消息、工具和缓存元数据，没有复制消息协议。

ContextService 独占活动 Coordinator、publication、pending intent 和上下文计数。内部三个 workflow 是同一实例上的流程组合，不维护第二份状态。输入投影及服务返回的状态副本与执行事实分离。

Runtime 的 `_prepare_append_only_window` 只驱动准备生成器和原有输入消费边界：工作流发布完成后通过 `ContextInputBoundary` 交还执行层消费新输入，再继续原阶段。服务不能调用输入消费、工具执行或任务状态迁移。

ContextCommitAdapter 在每次保存前由执行侧刷新工具契约、工具恢复、计划/工作区/记忆观察和事件位置，以最近执行 checkpoint 为基准合并固定上下文字段与最新模型账本，并保留 pending effect、pending request、输入 revision、进度和耗时。适配器再次按基类白名单过滤，即使收到更宽的准备快照也不能覆盖执行坐标。冲突候选不成为新基准；回滚仍读取已持久化版本。

`RuntimeCheckpoint` schema、默认省略规则和数据库表未改。`CheckpointSchemaError` 移至后端无关契约并由原 persistence 入口继续导出同一类型。`save_checkpoint`、request/attempt、响应/effect、工具结果以及发布事务的实现保持原样，租约、版本、来源、笔记及新输入的事务内复核保持。

保留的 Runtime 薄入口包括 `_request_model`（仍有普通请求中断测试使用）、请求身份/准入/额度辅助方法、上下文快照和输入消费驱动；它们只单向调用服务。无消费者的 `_commit_provider_response`、`_restore_prompt_cache`、旧压缩入口、旧记忆渲染/检索入口已删除。诊断脚本的请求截获改用 ModelCallService，压缩前后采集与强制测试边界改到具体上下文流程；这些脚本仍与内部测试阶段相关，未引入生产插件注册器。

### 8.3 fixture 的额外基线对照

本轮未修改生产预算、提示文本、重试或选择策略。以下只修正已在原始 Runtime 上复现的测试输入：

| fixture | 原因、修正与对照 |
| --- | --- |
| tiered 和 repair recovery | 见 8.1；单行证据受整行保护省略，改为多行并恢复预定触发阶段 |
| separated-window 三次读取 | 多行证据后，原每次 16000 字符会在第二次读取后提前压缩，脚本把第三次工具响应当作选档响应；每次改为 9000 字符，原 Runtime 的保留尾部/继续任务用例通过，迁移版全部 10 项 window_v2 用例通过 |
| balanced 缓存软压缩 | 原 2400 窗口在现有系统提示长度下无足够 rebase 空间；测试窗口改为 2800，两处预算断言同步。原 Runtime 保持“balanced 压缩次数较少、触发较晚且不超硬上限”全部断言通过 |
| layered overflow 八个分支 | 原单行证据被省略，未触发修复。改为多行、每次读取 4700 字符，将候选放在原 soft/hard 阈值之间；原 Runtime 上软/硬、成功/耗尽、A/B0 八项全部通过。强制 hard 的测试注入仍在同一流程入口 |

上述基线使用只读 `git show 7ea83aca:src/patchloop/runtime.py` 在独立测试进程装载；没有覆盖工作区或回退代码。基线测试仅适配测试观察入口/强制 hard 钩子，不修改原 Runtime 算法。所有较长提示/错误字符串与迁移前源码的 AST 常量集合对照无遗漏。

### 8.4 验证结果

每次使用独立项目内临时目录、UTF-8 模式和禁用 pytest 缓存；只运行相关文件或用例，未运行全量 suite。

| 最终相关范围 | 已观察结果 |
| --- | --- |
| 模型服务阶段：Provider Runtime/persistence/stability + harness | 57 项通过（工作流迁移前）；最终普通 Provider Runtime 另行复验 |
| 工作流迁移：tiered 恢复、harness、legacy/stable/append-only 前缀 | 48 项通过；另两项旧批量钩子迁移后定向通过；balanced fixture 在原实现校准后定向复验 |
| fragment 与 evidence 保真度 | 57 项通过，覆盖多轮压缩、收据崩溃、输入竞态、冻结来源、规则降载冲突；当次停止于旧 window fixture，修正后其 10 项另行全部通过 |
| 任务完成、所有权、session、普通 Provider、uncompressed、历史分页 | 64 项通过 |
| 上下文恢复、旧 prompt-prefix 恢复及 layered 既有行为 | 53 项通过；之后停于旧 overflow fixture，修正后的八项另行复验 |
| 离线诊断恢复、采集格式和保真度实验单元测试 | 37 项通过；仅使用脚本化 Provider |
| 强制进程退出/杀进程与任务模式响应恢复 | 19 项通过 |
| 已提交工具结果、尚未发布展示的 harness 中断 | 2 项通过 |
| 最终 layered overflow、working memory | 11 项通过（含八个 overflow 分支和 100 步 working-memory 用例）；1 项既有记忆提升失败，原版同样失败 |
| 最终契约/门禁、Provider、balanced | 32 项通过 |

代表性命令（省略每次不同的 `--basetemp`，均附 `-p no:cacheprovider`）：

```powershell
$env:PYTHONUTF8='1'
uv run --frozen pytest tests/integration/test_tiered_compaction_recovery.py tests/integration/test_harness_baseline_smoke.py tests/e2e/test_prompt_prefix_runtime.py -q --tb=short
uv run --frozen pytest tests/integration/test_fragment_compaction_runtime.py tests/integration/test_compaction_fidelity_runtime.py tests/integration/test_framework_capture.py -q --tb=short -x
uv run --frozen pytest tests/integration/test_compaction_fidelity_runtime.py -k window_v2 -q --tb=short
uv run --frozen pytest tests/integration/test_verification_runtime.py tests/integration/test_runtime_ownership.py tests/integration/test_session_runtime.py tests/integration/test_provider_runtime.py tests/integration/test_uncompressed_context_runtime.py tests/integration/test_context_history.py -q --tb=short
uv run --frozen pytest tests/integration/test_context_recovery.py tests/integration/test_prompt_prefix_recovery.py tests/e2e/test_layered_context_runtime.py tests/e2e/test_working_memory_runtime.py -q --tb=short -x
uv run --frozen pytest tests/integration/test_framework_execution.py::test_response_checkpoint_crash_resumes_without_resending tests/integration/test_framework_capture.py tests/unit/test_compaction_fidelity_experiment.py -q --tb=short
uv run --frozen pytest tests/integration/test_framework_execution.py::test_hard_process_exit_releases_locks_and_resumes_without_resending tests/integration/test_framework_execution.py::test_task_mode_uses_real_retrieval_runtime_with_frozen_configuration -q --tb=short
uv run --frozen pytest tests/e2e/test_layered_context_runtime.py::test_real_overflow_repairs_once_or_pauses tests/e2e/test_working_memory_runtime.py tests/e2e/test_prompt_prefix_runtime.py::test_balanced_runtime_delays_soft_compression_without_exceeding_hard_budget tests/unit/test_runtime_module_contracts.py tests/unit/test_runtime_module_boundaries.py tests/integration/test_provider_runtime.py -q --tb=short
```

最初的迁移失败包括未迁移的私有注入点和诊断 checkpoint 的执行字段未刷新。均在原阶段修复，相关失败定向复验；没有删除断言、吞掉发布冲突或增加模型调用来通过测试。

保留的基线失败：`tests/e2e/test_working_memory_runtime.py::test_runtime_persists_completed_phase_promotions` 预期同时检索到 semantic/episodic 记录，实际只有 episodic。用只读装载的 `7ea83aca` 原版 Runtime 运行同一用例，得到相同断言失败。该测试主体与记忆提升生产实现均未修改；不把修改完成计划后的知识提升规则混入本轮模块隔离。此项未标为 xfail，也未删除断言。它是既有记忆语义问题，不代表本轮所有测试全绿。

最终实际修改的 Python 文件已显式运行 `uv run --frozen ruff check`，全部通过；`git diff --check` 通过。测试临时目录、源码迁移脚本及临时基线副本已清理。未创建提交或运行真实实验。

### 8.5 验收矩阵与边界

| 验收项 | 证据与结果 |
| --- | --- |
| 请求与账本 | Provider 回放断言、tiered/fragment 冻结请求、已付费收据复用、attempt/请求记账去重通过；长提示常量无变化 |
| 发布事务 | 原 Store 原子方法未改；新输入/笔记/来源冲突、规则降载恢复、收据后/发布前后的断点通过 |
| 状态隔离 | 服务唯一 owner；嵌套输入副本及提交白名单测试；Runtime 无 ContextService 私有属性访问；单 Runtime 连续任务不继承账本/pending |
| 策略兼容 | harness 直接/软档、layered repair、tiered/fragment/reduction、legacy/stable、uncompressed 均有对应测试 |
| 最近修复 | 批量结果、分页 cursor、来源截断、完成计划后仍有模型轮次、预算不延长相关测试通过 |
| 对外入口 | run/resume、SessionService、用户配置默认值、事件格式与 checkpoint/schema 保持；故障钩子只在测试/诊断适配 |
| 依赖门禁 | service/workflow 无 Runtime/CLI/evaluation/benchmark/具体 SQLiteStore 反向导入；模型调用模块不依赖摘要工作流；纯算法无新增 IO |

未执行真实模型、benchmark 运行、Docker 验收或 lab-pc 实验。相关测试有导入 benchmark runner 的本地脚本化用例，不代表真实模型效果评测。第 4 节工具/effect、持久化内部、CLI 等后续隔离仍在本轮范围之外。

### 8.6 交付复核与待修复项（2026-10-14）

复核结论：主体职责迁移与方案基本一致；已检查范围内未发现本轮拆分引入的运行时行为回归。上下文活动状态、模型请求与账本分别归属 ContextService 和 ModelCallService，Runtime 保留执行协调；原 Store 事务实现及响应提交、effect 批次建立、上下文发布的阶段仍保留。复核当时以下静态契约问题尚未修复，功能测试通过不等于整体验收完成。后续修复已完成，原始发现与证据保留如下，关闭记录见 8.6.2。

#### 8.6.1 本次独立复核证据

| 检查 | 实际结果与范围 |
| --- | --- |
| 模块契约、依赖门禁、Provider Runtime 与 persistence | 35 项通过 |
| context recovery、tiered recovery、fragment runtime、harness baseline | 97 项通过；两组共 132 项，不是全量测试结果 |
| 实际修改的 Python 文件 `ruff check` | 通过 |
| `git diff --check` | 通过 |
| 10 个相关模块的定向 mypy | 使用仓库 strict 配置及 `--follow-imports=silent --no-incremental`，报 263 项错误，集中在三个 workflow 和 ContextService；这是该定向检查的总数，不是相对基线的净新增数，也不是全仓库错误数 |
| 实际修改的 Python 文件 `ruff format --check` | 9 个文件未通过；其中两个为本轮新增文件，其余七个文件的 HEAD 原文在相同 formatter 下也未通过 |

功能复核命令如下；运行时设置 UTF-8，并使用不同的项目内临时目录：

```powershell
$env:PYTHONUTF8='1'
uv run --frozen pytest tests/unit/test_runtime_module_contracts.py tests/unit/test_runtime_module_boundaries.py tests/integration/test_provider_runtime.py tests/integration/test_provider_persistence.py -q --tb=short -p no:cacheprovider --basetemp .tmp-module-review-core
uv run --frozen pytest tests/integration/test_context_recovery.py tests/integration/test_tiered_compaction_recovery.py tests/integration/test_fragment_compaction_runtime.py tests/integration/test_harness_baseline_smoke.py -q --tb=short -p no:cacheprovider --basetemp .tmp-module-review-recovery
```

类型检查对象为 `context/{harness_workflow,layered_workflow,tiered_workflow,service,runtime_contracts}.py` 和 `execution/{model_calls,model_call_contracts,context_commit,context_memory,model_accounting}.py`。定向检查不会检查被静默跟随的其他模块，不能替代 CI 的全仓库 `uv run --frozen mypy`。对照原 Runtime 可确认基线已有类型债务，但 workflow 缺少宿主成员声明的错误由本次拆分引入。CI 的 lint、format 和 mypy 是独立门禁，见 `.github/workflows/ci.yml`；8.4 中的 Ruff 通过仅指 lint。

#### REVIEW-01：补齐工作流与模型调用端口的类型契约

**状态 / 优先级**：已修复并验证，P2；属于 TASK-02、TASK-05、TASK-07 的收尾，见 8.6.2。

**问题与位置**

- `context/service.py::ContextService` 通过多继承组合三个 workflow，但 workflow 未显式声明其读取的 `_model_calls`、`_facts`、`_commits`、`_prompt_cache` 等宿主成员及跨流程方法。静态检查无法证明依赖存在，部分状态还因首次赋值被推断成过窄的非空类型。
- `context/tiered_workflow.py` 的 `except ProviderError` 分支调用 `self._model_calls.account_attempts(request.request_id)`，而 `execution/model_call_contracts.py::ModelCallPort` 没有声明该方法。当前 ModelCallService 有具体实现，因此不能将此问题描述为已复现的生产崩溃；缺口在于按声明实现的端口并不保证能满足真实调用。

**修复要求**

1. 显式声明 workflow 依赖的共享成员和方法类型，复用已有 Context/ModelCall 窄接口；保留 ContextService 作为唯一活动状态 owner，不为各 workflow 复制状态或重新传入 Runtime。
2. 将现有 `ModelCallService.account_attempts(request_id: str) -> None` 补入 ModelCallPort，保留失败 attempt 的记账时机、去重和异常传播行为。
3. 修正迁移造成的 Optional、投影输入及跨模块签名不一致；按真实数据和已有控制流收窄类型。不使用大范围 `Any`、`type: ignore`、降低 strict 配置或排除新模块来消除报错。
4. 对继承自原实现的诊断与本轮新增诊断分别记录。仅修复直接受影响契约所需的问题，不借此重写压缩策略、预算或持久化流程。

**验证 / 完成标准**

- 上述新增模块的定向严格类型检查通过，直接调用边界没有迁移新增错误；既有其他模块债务单独列明，不宣称全仓库 mypy 已通过。
- 复用 `test_runtime_module_contracts.py`、`test_runtime_module_boundaries.py` 验证所有权和依赖方向。若现有用例不能通过声明的端口覆盖失败记账，只补充一项端口契约用例，避免重复实现算法测试。
- 若修复涉及运行时代码，定向复验受影响的 Provider 失败记账、压缩失败/恢复用例；只补类型注解时不机械重跑已通过的 132 项测试。仍须保留失败记账与收据提交原有阶段。

#### REVIEW-02：补齐新增文件的格式验收

**状态 / 优先级**：已修复并验证，P2；属于 TASK-07 的收尾，见 8.6.2。

**修复位置与要求**

- `src/patchloop/context/service.py`。
- `tests/unit/test_runtime_module_boundaries.py`。

使用仓库固定版本的 Ruff 格式化这两个新文件，并在 REVIEW-01 修改后对实际修复文件分别检查 lint 和 format。其余七个格式失败文件已在 HEAD 原文复现；本轮不为清理旧债批量格式化无关代码，新增问题与原有问题分开记录。

**验证 / 完成标准**

```powershell
uv run --frozen ruff check src/patchloop/context/service.py tests/unit/test_runtime_module_boundaries.py
uv run --frozen ruff format --check src/patchloop/context/service.py tests/unit/test_runtime_module_boundaries.py
git diff --check
```

两个新增文件均通过；纯格式修改不要求补充行为测试。交付记录分别列出 lint、format、mypy 的结果与检查范围。REVIEW-01、REVIEW-02 关闭后再更新最终验收状态；8.4 的既有记忆提升失败继续单独跟踪，不以本轮静态修复已完成为由将其标记为解决。


#### 8.6.2 修复与关闭记录（2026-10-14）

REVIEW-01、REVIEW-02 已关闭。本次变更仅补齐直接受影响的契约和类型收窄；不调整压缩策略、预算、失败 attempt 记账/收据提交时机或 Store 事务。

- 新增 `context/workflow_contracts.py::ContextWorkflowHost`，以无初始化、无 IO 的抽象基类声明共享状态、窄端口及跨工作流方法。三个 workflow 继承同一契约，ContextService 仍是唯一活动状态 owner；依赖门禁纳入新文件。
- `ModelCallPort` 补充 `account_attempts(request_id: str) -> None`，具体记账实现未改。新增一项端口契约用例，覆盖有用量/未知用量的失败尝试、重复调用及恢复后的去重与预留保留。
- 为执行展示增加只读 `ExecutionTaskProjection`，让 Task 与 ContextTurnInput 都能满足真实输入要求；用 `ContextAuthoritySnapshot` 明确规则和工具列表类型。按原控制流检查 notes 端口，并声明可空 publication/intent/cache 状态。
- 修正同一作用域中 `prior` 同时表示 tiered 状态和 attempt 列表的问题；摘要渲染常量使用 `Final` 保留字面量类型，哈希入口签名涵盖原本使用的消息映射序列，值及哈希算法不变。
- Runtime 从后端无关契约导入 `CheckpointSchemaError`；上下文与账本快照的合并字典通过 `RuntimeCheckpoint.model_validate` 构建，保持同一模型校验、字段和保存阶段，消除宽字典展开到构造函数造成的调用边界错误。

诊断归因：workflow 缺少宿主声明、任务投影/authority 端口不完整及新快照构造边界属于迁移问题。`prior` 变量复用和部分 Optional 问题可在 HEAD `7ea83ac` 的原 Runtime 中找到；渲染常量及哈希签名也是原有类型约束与调用不一致。本次只修正影响提取模块的部分，不把初始 263 项视为净新增错误。

| 验证 | 结果与范围 |
| --- | --- |
| 严格类型检查 | 仓库 strict 配置，`--follow-imports=silent --no-incremental`：原 10 个模块加 `context/workflow_contracts.py`、`context/presentation.py`，共 12 个模块无错误 |
| 直接调用边界 | 另检 Runtime、presentation、fragments；Runtime 剩余 3 项 draft reference feedback 类型错误，fragments 剩余 27 项既有错误，presentation 无错误。将 HEAD 三个源文件只读导出后按同一配置和当前依赖检查，剩余诊断全部可在基线中复现；未宣称全仓库 mypy 通过 |
| 行为回归 | 下列显式用例共 51 项通过；包括新增失败记账端口用例、所有权/依赖门禁、Provider Runtime、tiered 终止与崩溃恢复、layered repair 恢复、规则降载恢复 |
| Ruff lint | 本次 12 个修复 Python 文件全部通过，使用锁定版本 Ruff 0.16.6 |
| Ruff format | 下列 10 个文件完整检查通过，包含 REVIEW-02 指定的两个新增文件；Runtime 的 `_checkpoint` 修改范围、fragments 的导入/常量范围检查通过 |
| 保留格式债务 | Runtime、fragments 的整文件检查仍失败，HEAD 原文也失败；未批量格式化无关旧代码。presentation 的格式调整仅在此次修改签名的两个投影函数中 |
| 补丁检查 | `git diff --check` 通过 |

本次 lint 文件：`context/{workflow_contracts,harness_workflow,layered_workflow,tiered_workflow,service,runtime_contracts,presentation,fragments}.py`、`execution/model_call_contracts.py`、`runtime.py`、`tests/unit/test_runtime_module_{contracts,boundaries}.py`。整文件 format 通过范围为上述集合去掉 `runtime.py` 和 `context/fragments.py`；两者未通过的整文件结果如实保留。

行为验证命令：

```powershell
$env:PYTHONUTF8='1'
uv run --frozen pytest tests/unit/test_runtime_module_contracts.py tests/unit/test_runtime_module_boundaries.py tests/integration/test_provider_runtime.py tests/integration/test_tiered_compaction_recovery.py::test_terminal_recovery_has_zero_additional_calls tests/integration/test_tiered_compaction_recovery.py::test_crash_recovery_keeps_identities_accounting_and_single_epoch tests/integration/test_context_recovery.py::test_repair_crash_reuses_frozen_request_and_usage tests/integration/test_fragment_compaction_runtime.py::test_reduction_resume_does_not_recommit -q --tb=short -p no:cacheprovider --basetemp .tmp-module-repair-contracts
```

未机械重跑之前的 132 项或全量测试，未运行真实 Provider、benchmark、Docker 或服务器实验。8.4 的 `test_runtime_persists_completed_phase_promotions` 既有失败保持未解决；本次静态契约修复不改变其状态。
