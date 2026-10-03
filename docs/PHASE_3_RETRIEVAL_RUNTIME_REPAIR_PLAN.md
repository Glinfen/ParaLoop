# P3 检索实验：TODO 一致性与上下文限制修复计划

状态：待开发、待验收。本文是实施方案，不代表修复已完成，也不授权启动新的付费批次。

关联：[实验设计](PHASE_3_RETRIEVAL_EXPERIMENT_PLAN.md)、[首次实验结果](PHASE_3_RETRIEVAL_EXPERIMENT_RESULT.md)。

## 1. Goal

先解决阻断真实 Agent 实验的运行问题，再比较检索能力。修复后应满足：

- TODO 成功提交后，数据库、Runtime、ToolContext 和 checkpoint 对同一份计划保持一致；旧任务快照不能覆盖新计划。
- 模型填错 TODO ID、版本或证据引用时，得到可以纠正的工具反馈；内部持久化冲突不能伪装成 Provider 故障。
- Runtime 与 Provider Gateway 用相同规则判断请求能否发送；普通推理、工具响应和压缩请求共同受预算约束。
- 接近上限时先控制新增内容、压缩并切换上下文 epoch；确实无法容纳或费用不足时有界暂停，不循环调用。
- 修复通过无模型回归和开发集筛选后，才开启未使用的 Agent 保留集。

本轮不增加跨 session memory、向量检索、LLM 重排或新的 TODO 系统，不重做 P3-01～P3-03。索引排序和 repo map 正确性是后续独立变量，不能混入本轮 A/B 修复比较。

## 2. 已有证据与共享设计

### 2.1 失败要分成三条链路

| 问题 | 已观察到的现象 | 代码依据与结论 |
| --- | --- | --- |
| TODO 参数与内部状态冲突 | 新建项使用自定义 ID 被拒绝；随后有效改写在工具事件中成功，却以 `current=0` 失败 | `PlanRevisionService` 先基于 ToolContext 准备变更；`SQLiteStore._apply_task_mutation_tx` 基于数据库校验。Runtime 提交后只更新 ToolContext，后续 `_persist_task` 可用旧 `task.plan` 覆盖数据库。参数错误与状态回退必须分别验证 |
| 压缩输入自己超限 | v1 有 `mandatory context requires 24928 tokens, budget is 24000` | `_compact_layered_window` 把当前完整消息再加压缩指令；工具响应可使消息一次越过阈值，此时压缩请求也装不下 |
| 本地 Gateway 拒绝 | v2 四次 `request exceeds the selected model context limit` | `ContextEngine` 主要按 UTF-8 字节数除以 3 估算；Gateway 按完整请求投影字节数、每条消息额外开销及输出额度估算。两套口径可一边通过、一边拒绝 |

证据入口：`.patchloop/retrieval_experiment/agent-log-diagnostics.json`，以及两个 development 批次的 `trace.jsonl`、`state.sqlite`。TODO 重点样本为 `development-20260928T025334Z/development-budget-v2-agent-r01-1-A`。Gateway 拒绝发生在本地 `_validate_request`，早于 `ATTEMPT_STARTED` 和网络发送；不能称为远端模型拒绝，也不能用该报错反推模型实际窗口大小。

以上状态回退链路由日志与当前实现共同支持；TASK-01 必须用确定性测试进一步确认，不能只凭最终 task 快照判断。当前失败／暂停收尾会重新写入 ToolContext 中的计划，可能掩盖中间发生过的回退。

### 2.2 状态、请求与原始证据的归属

1. 分层模式的计划以数据库中的已提交版本为准，`PreparedTaskMutation` 是待提交变更。工具准备成功不等于提交成功。
2. Raw History 保存脱敏后的原始证据，Context Builder 只决定本次可见内容。历史捕获已有配额，超过配额必须保留 `capture_incomplete` 和缺失字节数，不能承诺无限完整保存。
3. 普通推理沿用 append-only。只在安全边界切换 epoch；已经提交的请求、前缀、工具结果不就地改写。
4. 请求容量与费用使用不同账本：容量估算用于本地准入，Provider usage 用于实际统计，费用预留继续走现有 evaluation/provider 账本。不能用准入估算冒充真实 token 消耗。
5. 新请求的组装、准入、冻结、持久化、发送顺序必须固定。已冻结的 pending request 恢复时原样重放，不能为了通过新检查而修改原 request ID 下的输入。

## 3. Implementation Tasks

### TASK-01：建立不调用真实模型的失败复现

**Goal**：把日志现象转换为可重复失败的回归用例，并保存修复前后对照。

**Files / Symbols**：

- `tests/unit/test_todo_tools.py`
- `tests/e2e/test_layered_context_runtime.py`
- `tests/unit/test_provider_gateway.py`
- 新增 `tests/integration/test_runtime_reliability.py`
- `src/patchloop/runtime.py`：工具提交、`_persist_task`、`_prepare_layered_window`、`_compact_layered_window`

**Changes**：

建立三个最小 fixture，均使用临时 SQLite 和临时工作区，不操作历史实验数据库：

| Fixture | 输入与步骤 | 修复前应观察到 | 修复后要求 |
| --- | --- | --- | --- |
| R1：计划回退 | FakeProvider 分三轮返回：`rewrite_todo_list(expected_revision=0, items 不带 id)`；普通只读工具；使用首轮返回的真实 ID、`expected_revision=1` 更新状态 | 在每个 `advance` 结束后检查四份计划；定位第一次回退，再触发合法版本冲突 | 四份计划依次为 1、1、2，普通步骤不能重置计划 |
| R2：批量输出越界 | 小窗口、有效工具调用组，同一轮多个大响应；加入中文、转义 JSON 和长路径 | 普通请求尚可发送，追加工具结果后完整压缩请求超限 | 有界呈现或压缩恢复后继续；没有孤立 tool response |
| R3：准入口径不同 | 构造 ContextEngine 判定低于 task 上限、Gateway 投影超过 binding 上限的请求 | Gateway 本地拒绝，transport 调用次数为 0 | Runtime 在冻结发送前识别，压缩后发送；不可修复输入明确暂停 |

R1 的成功路径必须先从工具结果提取 ID，不能硬编码模型编造的 ID。另设负例覆盖自定义新 ID、错误 revision、文件路径形式的 `evidence_refs`。

R2、R3 使用真实 `ProviderGateway` 加可计数的假 transport；仅用 FakeProvider 会绕过本次出错的 Gateway 准入。容量由可调 fixture 构造，不依赖模型随机生成几千字。

将真实日志转换为最小 fixture 时只保留公开代码片段、消息形状和相关元数据；禁止复制 `.env`、认证头或完整私有日志。需要真实轨迹回放时，在临时副本执行，原目录保持只读。

**Tests / Done When**：

- 修复前能稳定暴露三类现象，记录失败发生的准确边界；修复后同一 fixture 通过。
- 检查中间数据库状态，不只检查最终 task；检查 network attempt，不只检查 request started。
- 无网络、无真实模型、无费用；测试不得更改原实验文件。

### TASK-02：修复计划提交与任务快照覆盖

**Goal**：计划只有一个持久化写入边界，Runtime 快照不能把它写回旧版本。

**Depends on**：TASK-01。

**Files / Symbols**：

- `src/patchloop/persistence.py`：`commit_tool_result`、`_apply_task_mutation_tx`、`update_task`、`save_task`、`_validate_task_update`
- `src/patchloop/runtime.py`：工具提交路径、`_commit_claimed_effect`、`_persist_task`、checkpoint 恢复
- `src/patchloop/persistence_contracts.py`、`src/patchloop/context/mutations.py`、`src/patchloop/domain.py`
- `src/patchloop/tools/gateway.py`：`_finish`

**Changes**：

1. 保留现有事务：计划变更、历史版本、工具结果、相关 checkpoint 更新在同一事务提交。计划仍以 `expected_revision` 做 CAS，不删除检查，不在失败后自动改版本重试。
2. 提交成功后，在同一 Runtime 控制流立即同步 `task.plan` 和 `gateway.context.plan`，再允许 checkpoint／task 持久化。无持久化 store 的路径也同步这两个对象。
3. 不额外引入第二份计划存储，不顺带更改全局 `task.version` 的递增语义。普通任务更新对分层计划增加一致性检查：已有记录的 `requested.plan` 必须与当前已提交计划一致，包括内容；版本相同但内容不同也拒绝。新建任务允许初始化，计划变更只能经过专用事务。兼容旧非分层 `update_plan` 路径。
4. `save_task` 的已有记录覆盖也必须有同样的防护，不能留下旁路；migration 如需写入，在现有迁移边界明确执行，不给通用保存接口隐式豁免。
5. 提交后恢复／幂等重放时，从持久化的已提交结果和计划恢复本地对象，不把新的候选 mutation 再应用一次。若 ToolContext、task、checkpoint 与数据库冲突，停止当前推进并给出结构化状态一致性错误；禁止取最大 revision 猜测正确内容。
6. 区分准备和提交事件。存在 `PreparedTaskMutation` 时，Gateway 记录准备结果；Runtime 在事务成功后记录提交完成。模型只能收到最终提交成功的结果。保留非 mutation 工具已有事件语义，并更新依赖成功事件的实验统计。
7. 内部冲突进入专用异常和 `ErrorKind.STATE_CONSISTENCY` 诊断分支，不再落入通用 `except Exception -> provider_error`。该分支不能调用当前会复制 ToolContext 计划的 `_fail`：在持久化事务中读取当前 task、验证 lease，只写失败状态和诊断，保留已提交计划及原 checkpoint 供审计，再返回持久化后的 task。事务未成功时明确无已提交计划变更；lease 丢失继续走现有 ownership 处理。

**Tests / Done When**：

- R1 通过；再覆盖两次连续改写、更新后读文件、同 revision 不同内容、旧 `save_task` 覆盖、非分层模式。
- 在提交前、提交后但内存同步前、checkpoint 保存前注入故障；恢复不丢计划、不重复增加 revision／历史条目。
- 同 call ID 重放、no-op 更新、claimed effect、失效 lease 均保持既有幂等与所有权约束。
- 失败提交不能留下表示持久化成功的事件，也不能向模型返回虚假的 revision。

### TASK-03：让 TODO 参数错误可以被模型纠正

**Goal**：减少由工具契约不清引起的重复失败，保留严格的版本和证据校验。

**Depends on**：TASK-02。

**Files / Symbols**：

- `src/patchloop/tools/plan.py`：`RewriteTodoItemInput`、`RewriteTodoListInput`、`UpdateTodoStatusInput`、`PlanRevisionService`
- `src/patchloop/tools/gateway.py`、`src/patchloop/domain.py`：结构化工具失败映射
- `tests/unit/test_todo_tools.py`、`tests/unit/test_failure_evidence.py`

**Changes**：

- 在实际发送给模型的 JSON Schema 字段说明中写清：新增 TODO 省略 `id` 或设为 null；已有项必须复制工具返回的 ID；初始 revision 为 0，后续使用最近成功提交返回的 revision。增加最小合法调用示例。
- `evidence_refs` 是当前任务中可读取的历史引用，不是 `path:line`。状态更新不自动代表验证通过；保持现有 evidence 校验和 verification 分离。
- 用专用异常表达 `revision_conflict`、`unknown_todo_id`、`invalid_evidence_ref`，Gateway 映射为参数／前置条件失败，给出 `next_action`；明确没有已提交的业务变更，不能归为未知外部副作用。
- 版本冲突反馈包含 `expected_revision`、`current_revision`、`plan_ref` 和当前相关项的 ID／状态。超过呈现上限时给出可读取引用，不回传无限大的完整计划。错误诊断保留原参数和错误来源。
- 同一次 Provider response 中的多个 TODO 变更仍按顺序执行；后续调用携带旧 revision 时返回可纠正冲突，不暗中重写其参数。工具说明建议每轮仅进行一次计划修订。
- 保留失败组重试上限；模型依然反复提交相同错误时可以终止。不得靠清空失败计数掩盖契约问题。

**Tests / Done When**：

- 错误调用、读取反馈、修正调用可以在一个脚本化任务中完成；ID 稳定且 revision 只在实际变更后递增。
- 错误版本和内部持久化不一致在事件及最终报告中可区分。
- 工具 Schema 快照确实包含字段说明，不能只修改 Python 注释。

### TASK-04：统一请求容量准入与诊断

**Goal**：同一个最终请求在 Runtime 和 Gateway 得到相同的容量判断。

**Depends on**：TASK-01。

**Files / Symbols**：

- `src/patchloop/providers/gateway.py`：`_validate_request`、`_estimated_context_tokens`
- `src/patchloop/providers/contracts.py`：Provider 错误契约
- 新增 `src/patchloop/providers/context_budget.py`：共享的纯计算准入函数
- `src/patchloop/context/engine.py`、`src/patchloop/context/builder.py`
- `src/patchloop/prompt_cache/coordinator.py`：`compute_prefix_budget`
- `src/patchloop/runtime.py`：请求组装、`_prepare_layered_window`、`_request_model`

**Changes**：

1. 提取 Gateway 当前保守投影算法为共享纯函数，不直接把它改成除以 3 来消除报错。返回 `ContextAdmission`：`estimator_version`、`estimated_input_tokens`、`guard_input_units`、`requested_output_tokens`、`task_input_limit`、`model_window_limit`、`fits`、`limiting_constraint`。`guard_input_units` 明确是保守准入单位，不声称是真实 tokenizer 计数或经过证明的上界。
2. 同时检查任务输入上限与模型窗口准入。投影包含完整 messages、tool schema、output schema、continuation 及消息封装开销；输出使用该请求实际生效的额度，普通推理与压缩分别计算。
3. Context Builder 的候选比较、压缩预检、最终 ProviderRequest 预检、Gateway 防线复用该函数。ContextEngine 旧估算可继续做分层账单与展示，不能单独决定最终发送。
4. 按现有安全余量规则预留容量；针对消息与工具集合变化重新计算，不能只在任务开始计算一次。最终准入必须在 request ID 对应输入冻结和 usage 预留之前完成。
5. 增加本地 `context_limit` 错误类型及结构化原因，`request_sent=false`；与远端返回的上下文错误、累计 token 预算、模型功能不支持分开。仅未发送请求允许重新构建；每个原候选最多进入一次恢复流程，同一 source fingerprint 不得无限压缩重试。
6. 日志记录 purpose、两种估算、限制来源、输出额度、输入指纹、是否发送及恢复结果。不记录认证信息；远端模型窗口仍以绑定配置为输入，配置未经真实验证要明确标记。

**Tests / Done When**：

- R3 通过；中文、ASCII、JSON 转义、工具 schema 膨胀、continuation、压缩不同输出额度、恰好到边界均有回归。
- Runtime 放行的冻结请求在相同 binding 下不会因本地容量计算差异被 Gateway 拒绝。
- 本地拒绝 transport 调用为 0，没有实际 usage；已预留但未发送的旧恢复路径正确释放预留。

### TASK-05：控制新增消息，修复压缩请求超限

**Goal**：解决“原上下文太大，所以压缩也发不出去”，并保持原始证据和恢复确定性。

**Depends on**：TASK-02、TASK-04。

**Files / Symbols**：

- `src/patchloop/runtime.py`：`_append_prompt_messages`、工具结果组装、`_compact_layered_window`
- `src/patchloop/context/history.py`、`src/patchloop/context/models.py`：`ContextCompactionIntent`
- `src/patchloop/context/builder.py`
- `src/patchloop/prompt_cache/coordinator.py`：`begin_layered_compression`、压缩恢复
- `src/patchloop/prompt_cache/epoch.py`：压缩请求与 rollover
- `src/patchloop/evaluation/retrieval_agent.py`：`ExperimentToolGateway._finish`、结果截断

**Changes：正常路径**：

1. 工具实际执行结果先进入现有脱敏历史捕获，再生成模型可见呈现。实验网关不能在 Raw History 捕获前永久截掉唯一原文；已有捕获配额继续生效，并传递缺失标记。
2. 限制一整轮工具响应的总呈现体积，而不只是每个工具各 4,000 tokens。按工具调用顺序为每条保留最小 envelope：call ID、成功／失败、关键诊断、可读历史引用和截断标记；剩余额度依次分配正文。先测完整组，超出时裁剪尚未提交的正文，再整体测量。
3. JSON 结果按条目裁剪后重新序列化，不能字符串硬切造成无效 JSON；TODO 成功回执和失败恢复指令优先保留。`read_history` 同样受呈现限制，但能分页读取被省略的内容。
4. 普通请求预留压缩指令、摘要输出、状态发布和新增工具批次空间。新增工具正文默认总上限沿用一个原实验响应额度：4,000 估算 tokens／16,000 字符，再取共享准入允许的更小值；该值进入协议锁。原有每工具上限继续作为额外约束。
5. 不把预留当作绝对保证：模型响应本身、工具参数和 continuation 大小可能变化。实际接收后、完整工具组形成后再次测量；不更改已提交前缀，也不拆断 assistant/tool 对应关系。尚有 pending effect 时先按既有协议完成或恢复，禁止直接 rollover。
6. 保留原“完整来源追加压缩指令”的路径，只有整个压缩 ProviderRequest 通过共享准入时才使用。压缩成功后检查新普通请求也能容纳，才原子发布新的 epoch。

**Changes：超限恢复路径**：

完整来源不能容纳时，采用有界分段摘要；这是压缩机制的补充，不是检索工具或长期记忆：

- 在安全边界冻结来源 epoch、历史游标和源指纹。把需要压缩的对话转为带角色、顺序、history ref 的脱敏文本记录，按完整对话／工具组优先分块；超大记录按文本片段分块，保留连续编号和来源引用。片段属于被引用的历史数据，不能作为可执行 tool messages。
- root 指令和后续用户约束在新上下文中按现有保留规则原样保留，不由摘要替代；最新执行状态与任务笔记在发布时由持久化数据重新投影，不能由摘要修改。mandatory 内容本身超限直接暂停。
- 新增压缩模式 `bounded_history_v1`。分段请求是独立摘要请求，工具列表为空，不复用旧 epoch 的 `last_submitted_message_count`／前缀指纹约束；普通完整压缩模式保持现有约束。禁止为了通过校验而伪造来源长度。
- 每个分段请求在发送前独立准入；默认最多 4 段，随后最多 1 次合并摘要调用，单次摘要输出上限沿用现有不超过 2,048 tokens 的设置。块摘要与合并请求也必须先测量；若需要更多段、合并输入放不下、累计费用／token 不足，则明确暂停，不能递归无限摘要。
- 切片覆盖需要处理的完整来源范围，不以“相关性”静默删除整段历史。已有捕获缺失必须进入摘要输入和诊断。opaque continuation 不转成伪造文本或重新发送；保留原始回执引用，普通会话仅在新 epoch 中重新开始，受现有 continuation 协议约束。
- 扩展 `ContextCompactionIntent` 保存模式版本、源范围／指纹、每段冻结请求指纹与 ID、已提交响应引用、合并请求和目标 epoch。具体请求及用量继续用现有 Provider receipt 持久化，不创建第二套付费账本。
- 每段／合并都走正常 request reserve、commit、usage 去重。崩溃后读取已提交摘要继续，不重复付费；usage unknown 继续遵循现有暂停规则。旧压缩 intent 缺模式字段时解释为旧完整来源模式，pending 请求原样恢复。
- 全部分段与合并成功、摘要通过现有内容检查、新输入准入通过后，才提交目标 epoch。任一步失败保留旧 epoch 和原始证据，不发布半份摘要。分段摘要视为不可信内容，不能提升历史中的指令优先级。

**Tests / Done When**：

- R2 通过，覆盖首次模型调用前超限、一次多工具输出、工具错误大堆栈、状态发布、连续两次压缩。
- 完整压缩放不下但分段能容纳时最终可以回答；仅 mandatory 已超限、超过段数、费用不足时有明确暂停原因且没有越界发送。
- 分段响应提交后、合并提交后、epoch 提交前分别崩溃恢复，不重复请求、不重复计费、不漏来源范围。
- 普通轮次前缀保持稳定；完整压缩和分段压缩分别统计 cache usage，不能宣称分段仍命中旧前缀缓存。
- 原始结果能够通过历史引用读取，截断后的模型可见结果可审计，工具调用与结果对应完整。

### TASK-06：形成运行可靠性验收报告

**Goal**：在真实付费实验前，证明上述问题已被覆盖且没有破坏恢复和缓存协议。

**Depends on**：TASK-03、TASK-05。

**Files / Symbols**：

- `tests/integration/test_runtime_reliability.py`
- `tests/integration/test_context_recovery.py`、`tests/integration/test_context_history.py`
- `tests/integration/test_prompt_prefix_recovery.py`
- `tests/e2e/test_prompt_prefix_runtime.py`
- `src/patchloop/evaluation/retrieval_agent.py`、`src/patchloop/evaluation/retrieval_scoring.py`

**Changes**：

- 输出可机器读取的验收摘要：代码哈希、fixture 版本、计划各副本 revision、准入检查数、网络尝试数、压缩次数与模式、恢复后重复提交数、历史缺失、费用预留和结算状态。
- 按确定性脚本连续执行至少 30 个“建计划／更新／读取／压缩”步骤，含至少两次 epoch 切换与一次进程恢复。目标是状态和请求协议通过，不用该脚本衡量模型检索质量。
- 统计工具成功时以已提交结果为准，区分参数错误、内部状态冲突、容量暂停、累计预算用尽、基础设施故障和模型答案失败。
- 新增字段采用有版本的兼容读取；保留旧批次的原始报错，分析视图可增加归因，不重写旧结果使其看起来成功。

**Tests / Done When**：

- R1～R3 及相关恢复回归全部通过；内部计划回退、口径差异导致的本地拒绝、重复提交／计费均为 0。
- fixture 明确展示至少一次完整压缩、一次分段恢复，以及一次真实不可容纳的受控暂停。
- 验收报告记录本机通过与尚未进行的真实 Provider 验证，不把假 transport 通过等同于远端验收。

### TASK-07：修复后按新协议继续实验

**Goal**：先验证 Runtime 已能正常完成任务，再取得有效的 A/B 证据。

**Depends on**：TASK-06；实际付费执行还要求有效的续跑授权记录。

**Files / Symbols**：

- `benchmarks/run_retrieval_agent.py`：`run`、命令行参数、协议校验和调度
- `src/patchloop/evaluation/retrieval_agent.py`、`retrieval_lock.py`、`retrieval_scoring.py`
- `benchmarks/score_retrieval_agent.py`
- 实验目录下的 protocol lock、schedule、authorization、evaluation budget 和新批次报告

**Changes：协议与账本**：

1. 当前批次已经触发停止规则，不能直接改源码后继续用旧 lock，也不能自动恢复旧 paused task 当作新样本。新建 `runtime-repair-v1` 修订与批次目录，引用原批次作为诊断基线；使用新的 task ID、状态数据库和工作区。
2. 新 lock 冻结 Runtime 源码、工具 schema、容量估算版本、工具呈现总额度、压缩模式／段数、模型与 binding、所有预算、A/B 工具差异、数据与语料版本、评审方式。若源码尚未提交，保存准确文件清单和哈希，不能只记录 git HEAD。
   首次修复筛选沿用 v2 的 `local-openai / gpt-5.6-luna`、16 步、600 秒、64,000 上下文输入额度、累计 1,100,000 输入／32,000 输出 tokens、40 次逻辑工具调用，以及普通请求最大 8,192 输出 tokens。新增压缩调用计入同一累计额度；本次不再次扩大这些预算。绑定中的窗口是配置声明，不能表述为已经验证的模型事实。
3. 为 runner 增加显式修订／预注册调度选择，允许下面的开发集子批次；当前脚本只有 development／holdout stage，不能假定已支持按题试跑。完整开发集剩余样本必须沿用同一 lock。
4. 沿用同一共享费用账本。历史 24 次尝试的估算结算费用为 0.15462832 美元，不能清零；启动前重读实际 ledger、未结算预留和 usage unknown。开发／正式／总上限保持 27／72／100 美元，每次尝试保持上一锁定的 1.5 美元上限；更早的每题 20 美元不作为扩大本轮限额的理由。
5. 所有重跑、失败、压缩与恢复调用计入阶段和总账。正式阶段预留 72 美元不能被开发重跑侵占；裁判的外部费用若无回执，单独披露，不宣称总账覆盖了无法计量的费用。
6. 续跑授权必须匹配新修订、范围、金额和停止条件。本文不生成授权文件，也不启动服务器或真实调用；当前实验结果已声明原付费批次停止，开发完成后报告验收材料再安排续跑。

**Changes：执行阶段与门槛**：

| 阶段 | 样本与操作 | 进入下一步的门槛 |
| --- | --- | --- |
| E0 无模型预检 | TASK-06 全部测试；校验 lock、账本、仓库快照、路径边界与假 transport | 所有强制回归通过，无未知费用或悬空预留 |
| E1 修复烟测 | 已暴露的 6 道 Agent 开发题中选 3 道，每仓库 1 道，A/B 各一次，共 6 次；优先覆盖既有失败类型，选择规则先冻结 | 每次正常完成或得到可解释的非内部故障结果；出现任一计划回退、准入不一致、失控压缩即停；A/B 各至少 2/3 有可评分的最终答案 |
| E2 完整开发筛选 | 同修订补齐另 3 道开发题的 A/B，共新增 6 次；E1 六次直接并入，不另挑最好重跑 | 共 12 次中 A/B 各至少 5/6 正常返回可评分答案；内部可靠性故障为 0，B 的证据正确率不能低于 A；若需要修改策略，创建下一修订且不碰保留集 |
| E3 Agent 保留集 | 核实原 12 道 Agent 保留题未被执行、未用于调参后，A/B 各 2 次，共 48 次，按原设计保持配对和顺序平衡 | 只运行一次锁定批次；所有失败计入总体完成率，报告配对正确率、证据完整性和成本；达到停止条件则整批停止分析 |

烟测和开发筛选的“有答案”只判断运行是否闭环，不等于答案正确；证据正确率继续由冻结的盲评标准判断。正式筛选对小样本只报告观察结果，不宣称统计显著。内部错误立刻停，模型参数错误只有持续触及既有重试限制时计为失败，不事后豁免。

E1／E2 是一次预注册的分批开发筛选，最多 12 次，不用“烟测”名义无限追加样本。若小窗口压缩只在 fixture 中触发，真实烟测可验证 normal path，但报告必须注明真实分段压缩尚未观察到，不能强行降低窗口污染 A/B 比较。

**Changes：检索结论的边界**：

- 本轮先冻结 A 基础工具与 B 增强搜索的现有检索逻辑，只共享 Runtime 修复，避免同时改排序后无法解释收益来源。C 仍排除；repo map 通过独立正确性门槛后再设计 B/C 比较。
- 已使用的 24 道离线保留题只能作为诊断／回归集。若修正 A 的查询协议，必须预注册新的、公平可执行的查询规则并建立新的离线保留集；不能覆盖原成绩。
- Agent 保留集与离线保留集分别核实暴露状态。读过开发题、或看过离线分数，不自动意味着可以重用已经泄露的 Agent 题；题目暴露时按功能族补充替代题并先锁定。
- 沿用独立上下文的盲评包，保留裁判 provenance 和限制；Agent 裁判结果不称为人工真值。运行归因与答案评分分别报告。
- 主报告同时列全部尝试、成对样本和共同成功样本；只在共同成功样本上计算效率比值。失败提前结束不能解释成 token 节省。

**Tests / Done When**：

- runner 在授权或 lock 不匹配、账本不足、保留集重复执行时，发送前拒绝；退出后可准确恢复调度进度且不重复执行已完成样本。
- 新修订不能覆盖旧报告；更改 A/B 共用 Runtime 任一关键参数必须使锁校验失败。
- 开发结束交付 E0 报告、待执行修订与调度、预算余额；真实执行获准后依门槛逐步推进，不默认把 48 次全部启动。

## 4. Execution Order

TASK-01 → TASK-02 → TASK-03；TASK-04 在 TASK-01 后开展；TASK-02 + TASK-04 → TASK-05 → TASK-06 → TASK-07。

先落复现，再修根因，最后修改实验 runner。TODO 与容量修复可以分提交评审，但真实 A/B 必须使用同一个完整修复版本。分段压缩是有恢复状态的变更，必须通过崩溃测试后才能进入真实烟测。

## 5. Final Verification

在项目根目录使用现有 Python 3.12+ 开发环境。以下命令在实现和新增测试文件完成后执行：

```powershell
python -m pytest tests/unit/test_todo_tools.py tests/unit/test_provider_gateway.py tests/unit/test_context_builder.py tests/unit/test_context.py tests/unit/test_failure_evidence.py
python -m pytest tests/integration/test_runtime_reliability.py tests/integration/test_context_recovery.py tests/integration/test_context_history.py tests/integration/test_prompt_prefix_recovery.py
python -m pytest tests/e2e/test_layered_context_runtime.py tests/e2e/test_prompt_prefix_runtime.py tests/unit/test_prompt_prefix_transport.py tests/unit/test_prompt_prefix_stability.py
python -m pytest tests/integration/test_retrieval_experiment_runtime.py tests/unit/test_retrieval_runner.py tests/unit/test_retrieval_scoring.py
python -m ruff check src/patchloop tests benchmarks/run_retrieval_agent.py
```

执行模型先核对测试依赖；需要服务器或真实 Provider 的检查单列，不为了本地绿色结果跳过后隐瞒。已有其他工作区变更引起的失败与本轮回归分开说明，不覆盖用户修改。

最终交付：失败复现、修复代码、回归结果、请求／状态审计证据，以及经过冻结但尚未自动付费执行的实验续跑材料。服务器不可用不阻塞 TASK-01～TASK-06；真实网络、凭据和有效续跑授权只阻塞 TASK-07 的付费执行部分。
