# P3-02：执行状态、任务笔记与 Context Builder 开发步骤

日期：2026-09-27。状态：设计完成，尚未实施。对应[第三阶段模块计划](PHASE_3_DEVELOPMENT_PLAN.md)的 P3-02，使用 [P3-01](PHASE_3_FAILURE_EVIDENCE_PLAN.md) 已交付的失败样本与观测。

## 1. Goal

将模型输入中的执行状态、任务笔记和历史摘要分开管理，解决“完整记忆快照超过独立消息上限，即使总上下文有余也无法继续”的问题。实现小状态按变化追加、按安全边界整理、历史证据回读，以及可重放的五项展示配置。

本模块交付运行机制及离线正确性证据，不开发跨 Session Memory、向量检索、自动知识晋升、独立记忆 Agent 或用户侧状态栏 UI。P3-03 的错误修复建议、P3-05 的验证分类通过本方案定义的接口接入；本模块不冒充已经完成这两项专项，也不启动真实模型评测。

## 2. Design

### 2.1 已确认的实现与需要替换的路径

以下是本次读取代码确认的事实；后文的新类型和接口均为待实现设计。

| 现有入口 | 当前行为 | 本模块处理 |
| --- | --- | --- |
| `domain.py:PlanItem/Plan`、`tools/plan.py:UpdatePlanTool` | PlanItem 有 UUID，但每次整体重写都重新创建；内部状态是 pending/running/completed/failed | 复用唯一 Plan，增加保留 ID 的修订服务与两个新操作 |
| `runtime.py:_observe_memory`、`memory/manager.py:MemoryManager` | 工具结果、Plan、文件变化经过 working/episodic/semantic 管线进入统一检索 | 新策略关闭该自动晋升与混合投影路径；旧策略保留原行为 |
| `prompt_cache/publication.py:MemoryDeltaPublisher` | V2 差异追加，rebase 重新构造完整当前视图 | 复用发布、指纹及 epoch 协调能力，增加分层发布协议，不把全部笔记带入 rebase |
| `context/engine.py:ContextEngine` | 已有 token 估计、工具配对校验、工具结果压缩 | 继续作为编码检查与估计基础；由 Context Builder 决定各层选入 |
| `runtime.py` 工具结果循环、`sandbox_output.py` | Runtime 会压缩 ToolResult；进程采集器本身也只保留有界尾部 | Raw History 在模型侧压缩前保存，进程采集补充独立的有界历史正文 |
| `persistence.py:commit_effect/commit_provider_response/RuntimeCheckpoint` | 已有事务、Effect 结果提交、请求和 checkpoint 恢复 | 历史引用、逻辑计数、Plan/Note 修订和发布游标接入相同事务边界 |
| `runtime.py:_provider_reservation/_model_budget_error` | 每个真实 Provider attempt 已有费用预留；累计输入/输出主要调用后检查 | 扩展已有预留与结算，不另建账本；补充调用前 token 准入 |

源码路径均相对于 `src/patchloop/`。本专项由本地实现及已固定失败样本决定，不依赖新的外部框架或模型 API。

### 2.2 版本、启用与配置

增加 `append_only_optimization="layered_v1"`，只允许与 `prompt_cache_layout="append_only"` 组合。它同时锁定分层上下文协议和整理策略，不复用 `balanced_v1` 标签。本模块期间保持现有默认配置，CLI 和 benchmark 提供显式选择；是否切换全局默认由 P3-06 的复测结论决定。

`TaskExecutionConfig` 增加可选 `context_features`，解析为冻结的 `ContextFeaturesV1`，包含五个 bool：

| 配置 | layered_v1 默认值 | 关闭行为 |
| --- | --- | --- |
| `message_timestamps` | true | 不向模型展示消息时间，历史仍保存事件时间 |
| `tool_call_counter` | true | 不展示编号，底层仍分配逻辑调用序号 |
| `todo_reminders` | true | 不主动发布活动 TODO/计划提醒；两个 TODO 操作仍可调用 |
| `detailed_errors` | true | 关闭时只给失败类型、直接原因、诊断引用；开启时追加已有的有界详情 |
| `execution_environment` | true | 不主动展示环境块；实际执行与验证记录仍携带环境身份 |

时间统一记录 UTC，展示为 `[YYYY-MM-DD HH:mm:ss] UTC`。不引入任务中途修改配置：同一 Task 的恢复必须使用已保存的有效配置，传入不同值明确拒绝。新 Task 可以重新选择。旧策略拒绝非空的新配置，防止看似启用但实际无效。

配置哈希、协议版本、工具集合及策略参数纳入请求和 checkpoint 身份。旧模式序列化省略新增的空字段，不能因默认 null 改变旧请求指纹。只添加静态协议说明到稳定系统前缀；动态状态、时间、环境均进入后续消息。

### 2.3 数据归属与发布契约

| 数据 | 权威来源与落点 | 模型呈现 |
| --- | --- | --- |
| Raw History | 同一 SQLiteStore 内的追加式历史记录及现有请求/Effect/Turn；JSONL 是导出，不是唯一数据源 | 按引用、按页读取 |
| Execution State | Task、唯一 Plan、执行结果和控制记录的派生视图 | 有变化时追加一份完整小状态 |
| Task Notes | 任务内显式修订记录，复用 SQLiteMemoryStore 的来源与修订机制 | 工具返回当前修订；Context Builder 按预算选入 |
| Memory | 接口占位，enabled=false | 不注入，不调用旧自动晋升管线 |
| Context Builder | 无独立事实存储，读取上述权威数据 | 产出 `ContextBuildResult`，由原 Coordinator 校验、提交和恢复 |

`ExecutionStateV1` 固定为 `goal_ref`、可裁剪的 `goal_label`、活动 TODO 的 ID/短描述/声明状态、`current_step`、`verification`、`blocker`、`plan_revision`。`current_step` 是活动计划项或 Runtime 阶段，不是每次递增的 loop 计数。完整 goal 和用户要求独立保留；状态中的缩写不能替代原要求。

- 活动 TODO 最多展示 3 项，优先唯一 in_progress，再取 pending；显示省略数量和 `plan_ref`。完整计划通过 TODO 工具或历史回读取得。
- verification 仅接受程序生成证据，保留 `not_run/observed/needs_recheck`、证据引用与可用分类。`observed` 只表示有执行记录；P3-05 未提供分类时 `assertion_status=not_classified`，绝不根据 TODO 或笔记推断通过。
- blocker 区分 Runtime 的结构化阻塞与模型提出的 open_question。后者属于笔记，不直接成为程序事实。
- 哈希仅涵盖有意义的投影字段，不包含当前时间、历史游标、工具调用总次数等每轮变化的元数据。无变化不发布；无关笔记更新不改变状态哈希。

使用 `PATCHLOOP_CONTEXT_V1` + JSON 的 user 数据消息，静态协议明确其为程序整理的数据、不是新用户命令。每个块包含 `kind`、`epoch_id`、`revision`、`content_hash`、`payload`；kind 为 `execution_state/task_notes/environment/summary`。状态采用完整小快照，最新 revision 替代旧状态；不实现状态字段 delta。笔记使用 note_id/revision 独立定位，不与状态共享发布 revision。

`ContextPublicationSnapshot` 保存当前 epoch 的已发布消息索引、各层 hash/revision、已暴露笔记 ID 和整理游标，复用原发布器的纯 preview/commit 模式。已发送消息不再渲染；工具调用组结束后按“新用户输入 → 必要笔记修订/环境变化 → 当前状态”的顺序追加。状态未变则不重复，即使它不是绝对最后一条消息。

### 2.4 组装、预算与整理决策

新建 `context/builder.py:ContextBuilder`，输入冻结配置、历史边界、Plan、笔记候选及执行证据，输出 `ContextBuildResult`：候选消息、分层 token 账单、发布变更、被选/未选引用及 `continue/rebase/compact/pause` 决策。它不调用 Provider，不直接提交数据库；Runtime 执行动作，Coordinator 继续验证已发送前缀、工具组和 epoch。

继续用 `compute_prefix_budget` 算输入上限、输出安全空间和压缩预留。分层策略不再用 `memory_message_limit` 强制打包整个当前知识视图。按以下顺序分配普通输入预算 O：

1. **必需内容**：冻结根前缀、工具声明、用户原始要求及后续纠正、必须保留的未发送完整交互组、最新状态的必要字段。保留所有用户追加要求，按原始顺序；模型摘要无权删除或替代。无法容纳时返回 `mandatory_context_limit_exceeded`，不截断约束。
2. **摘要**：需要 compaction 时使用现有 summary 预算，目标最多 1024；需要至少 128 个估算 token 的空间。更小则准确暂停，不反复请求更短摘要。
3. **可选内容**：选入笔记及环境详情，再保留最近完整交互组。笔记优先显式引用、当前 TODO 关联、最近修订；同优先级按稳定 ID 排序。超预算保留引用或整条不选，禁止截断 JSON、半条工具组或伪造完整结果。

初始上限：完整状态含封装最多 512 个估算 token；笔记块最多 `min(2048, floor(O×0.10))`；环境块最多 256。实际分配取上限和剩余预算的较小值。状态先省略可选短描述，再缩短标签并保留引用；必要 ID/状态/证据引用仍放不下则暂停。上述数字是可测试的工程起点，不是已证明最优参数；CTX-01 固定测量样本，CTX-08 的参数矩阵负责验证。

正常轮次只追加实质变化。子任务结束或更新次数增多只记 `merge_requested`，不立即作废缓存；不把“超过 8 条”设为固定触发条件。

| 条件 | 确定行为 |
| --- | --- |
| 普通输入低于现有 balanced_v1 的 95% 软线，旧状态/笔记发布累计占用未超过下述维护限额 | 继续追加，合并请求挂起 |
| 旧的、已被替代的状态/笔记发布 token 达到 `min(4096, floor(O×0.20))` | 在安全边界做本地 rebase，仅移除可按消息索引确定的程序发布块并重建当前选入视图；保留用户与完整工具轨迹，不调用摘要模型 |
| 达到上下文软线 | 优先复用既有历史 compaction，同时合并状态；遵循已有 3 步软退避 |
| 候选超过普通输入硬上限 | 先测算本地 rebase 是否足够；不足时尝试一次合法历史 compaction；硬不足不等软退避 |
| 必需内容、压缩输入或摘要空间不足；同一 source fingerprint 的整理已经失败 | 明确暂停并保留候选和账单，不循环重试 |

本地 rebase 同样开启新 epoch、改变请求身份，不能偷偷删除旧消息后继续冒称同一前缀。两类整理均在完整工具组结束、下一次请求创建前执行。新的输入仅保留一份当前状态和当前选入的笔记；Raw History 和旧请求保持不变。

记录整理前后各层 token、被淘汰的发布 token、最长公共前缀长度、预计需要重处理的后缀、是否增加摘要调用及 Provider 实际 cache usage。维护限额是内存占用控制，不声称一定省钱；真实缓存字段缺失时标为 unknown。若全部用户要求或单个必要工具组本身就太大，回读引用不能代替必要要求，只能暂停。

### 2.5 恢复与旧数据兼容原则

旧 `legacy/stable/append_only + baseline_v1/balanced_v1` Task 按原协议恢复；不在运行中转换到 layered_v1。新策略只用于显式创建的新 Task，禁止从另一 Task 自动导入笔记、状态或历史。这样无需猜测旧混合 Memory 到新笔记的分类，也不重写旧模型请求。

数据库按现有迁移链增加表/字段，旧数据保留；checkpoint 增加带独立 schema 版本的可选 context 状态，缺失表示旧模式。旧 Plan 的 UUID 原样保留，缺失的条目时间戳标为 unknown，不用恢复时间伪装创建时间。旧语义/情景记录继续由旧执行路径读取，不进入新策略。未知新 schema 明确报错。

同一逻辑调用按 `(task_id, provider_call_id)` 唯一；遇到同 ID 不同工具/参数拒绝。每工具编号在首次登记调用时事务分配，包含参数校验失败和权限拒绝；恢复读取已分配编号，不再递增，实际执行重试另记 attempt。Plan、笔记这种本地状态变更必须与工具结果/历史记录原子提交，不能只修改 ToolContext 后等待下一轮 checkpoint。

新请求一旦登记，恢复使用保存的消息、工具集合、配置、时间、revision 和请求 ID；不得重新选择笔记、重新探测环境或重新分配编号。整理候选未提交时继续旧 epoch；候选提交后重放该新 epoch。失败状态和恢复操作的语义沿用原 Session/Effect/Provider 生命周期。

## 3. Implementation Tasks

### CTX-01：冻结协议、配置和可比较输入

**Goal：** 给后续步骤建立共同类型、版本和离线基线。

**Files / Symbols：** `domain.py:TaskExecutionConfig/AppendOnlyOptimizationVersion`、`context/models.py`、`prompt_cache/layout.py`、`prompt_cache/coordinator.py:AppendOnlyOptimizationPolicy`、`tests/fixtures/failure_evidence/`。

**Changes：**

- 定义第 2 节的配置、ExecutionState、PublicationSnapshot、ContextBuildResult 及分层 budget decision 类型，配置统一 extra=forbid。增加 layered_v1 静态协议，不改变旧模式序列化默认行为。
- 将 P3-01 的 2081/2048 样本作为旧协议失败输入，另构造长循环样本：无变化、100 次状态修订、100 条笔记、用户纠正、超长单项和多工具并行返回。固定随机种子、工具声明和估计器版本。
- 为 2400/8000/24000 普通任务上下文档位输出只做序列化估计的基线 JSON，记录必需开销、各层占用、旧策略暂停点；小预算无法容纳工具声明时记为合理拒绝。不得调用真实 Provider。

**Tests / Done When：** 旧配置读取与指纹不变，新配置只在合法组合下接受；五项开关有效值可序列化和恢复；样本可独立重放，后续参数修改需要更新对应证据。

### CTX-02：原始历史持久化及有界回读

**Depends on：** CTX-01。

**Goal：** 被压缩或移出输入的信息仍能按当时内容定位，而不是重新读取当前文件。

**Files / Symbols：** 新增 `context/history.py`、`tools/history.py`；扩展 `persistence.py:SQLiteStore/commit_effect/commit_provider_response/commit_tool_result`、`events.py`、`runtime.py` 消息追加及结果提交、`sandbox_output.py`、`sandbox.py`、`tools/execute.py`。

**Changes：**

- 同库增加 `task_history`，键为 `(task_id, history_id)`，带 task 内 sequence、kind、event/call/request ID、固定 UTC、redacted payload/hash、可读标志、截断/缺失说明。唯一 source_key 使重放幂等；同键不同内容拒绝。用户 Turn、模型响应、工具请求/结果和程序发布均建立引用。复用现有请求正文，不再复制一份完整请求到历史表。
- 用户输入在接收时归档；模型返回在响应提交时归档；工具结果在调用结果提交时归档，先于 `compact_tool_result`。对写入工具，在原 `commit_effect` 事务内同时写引用。无 SQLite 的旧运行方式维持兼容，layered_v1 则要求持久化 Store，启动时检查。
- 原始是“脱敏后的当时内容”，不保证保留 secret 字节或无限日志。进程采集保留现有尾部供工具响应，同时增加每次调用 stdout/stderr 合计最多 2 MiB 的历史采集缓冲；任务历史正文初始配额 64 MiB。完整收集到限额内的内容后统一脱敏并保存，避免分块边界漏脱敏；超过限额继续排空进程管道并标明缺失范围/字节数，不阻塞子进程、不暗示全文完整。已有命令时间及终止约束不变。
- 历史核心消息/状态事务写入失败时停止后续模型请求；已发生副作用仍走 Effect 的 unknown/recovery 流程，不因历史存储失败重做。日志正文配额耗尽允许记录明确的 `capture_incomplete` 及既有尾部；核心元数据保留，不能把日志缺失伪装成空输出。旧 trace 没有保留的正文记为 unavailable，不能用当前文件补造。
- 新工具 `read_history(ref, offset=0, limit=4000)`：offset 为脱敏正文字符位置，limit 最大 8000；返回 kind、时间、hash、content、next_offset、complete、capture_incomplete。支持本 Task 的历史、Plan revision、Note revision 引用；不接受任意磁盘路径或 task_id。引用查找先验证归属和允许的证据类别，再读取正文。
- 隐藏评分输入、环境密钥、Provider 私有 continuation 及其他 Task 记录不对模型开放；历史 user 内容在回读中仍作为引用数据，不能冒充新增用户授权。工具工具响应保留结构化 JSON 和历史内容标记。

**Tests / Done When：** 文件修改后回读仍得到旧结果；分页可重组限额内的脱敏正文；越权引用、坏 hash、超界 offset、重复登记及损坏记录有确定错误；大日志、超时、取消仍能排空管道并记录完整性；压缩不修改历史行。

### CTX-03：唯一 Plan、稳定 TODO 和原子修订

**Depends on：** CTX-02。

**Goal：** TODO 操作可追踪、可恢复，完成声明不等于验证通过。

**Files / Symbols：** `domain.py:Plan/PlanItem/StepStatus`、`tools/plan.py`、`tools/base.py:ToolContext`、`persistence.py`、`runtime.py` 工具执行和恢复。

**Changes：**

- 增加 `PlanRevisionService`，两个新工具和旧 `update_plan` 都调用它，只有一份可写 Plan。PlanItem 增加程序时间戳、cancel reason、替代关联；内部保留 running/failed 兼容值并增加 cancelled。
- `rewrite_todo_list(expected_revision, items, removed_items)`：现有项必须携带 ID；新项 ID 由程序生成；items 最多 50、description 最多 500 字符；最多一个 in_progress。移除未完成项必须在 removed_items 指定 ID、取消原因及可选替代 ID，否则拒绝。完整旧 revision 写入历史，不能静默遗失取消或完成记录。
- `update_todo_status(expected_revision, item_id, status, reason?, evidence_refs=[])`：外部只接受 pending/in_progress/completed/cancelled；completed/cancelled 重新打开需要 reason；revision 冲突返回当前 revision/ref，不能覆盖。引用必须属于当前 Task，纯文本 evidence 只标 model_claim。
- 新工具输出把内部 running 映射为 in_progress；历史 failed 映射为 pending 并带 `legacy_status=failed` 和待重查说明，原记录不删除。新工具不能设置 failed。旧 update_plan 仍接受旧 schema：唯一相同描述的旧项复用 ID，重复描述无法确定时拒绝；遗漏未完成项明确取消并记录 `legacy_rewrite` 原因，新模型默认只看到新工具。
- Plan revision、结果、历史、逻辑调用编号与 checkpoint 中的权威 Plan 更新须在同一事务提交。持久化重放使用保存的工具结果，不重新生成 ID/时间。使用现有 lease/version 检查；给内存运行旧路径保留适配器。
- 状态工具通过服务生成 `PreparedTaskMutation(expected_revision, next_state, history_entries, result)`，Tool.run 只暂存候选；Runtime 在既有工具结果提交入口一次落库，提交成功后才替换 ToolContext 中的 Plan/Notes 和 replan 状态。提交失败丢弃候选，不能先污染内存再重试。Gateway JSONL 的完成通知不能被当作该事务已成功的权威证据。
- 保留 Gateway 的失败后 replan 门禁及 replan_count；新工具成功提交有实质变化的 Plan revision 后按原规则解除 requires_replan，失败/冲突/无变化操作不解除。提示文案根据当前可用工具给出名称，不再向新策略要求调用不可见的 update_plan。
- TODO、笔记写入沿用任务内部状态工具的 READ 权限等级，不授予仓库写入权限；read_history 同样经 Gateway。各工具覆盖 policy_descriptor，使用 workspace 资源和 task/ref 参数参与指纹，实际数据库操作再次验证 Task 和 lease；不能把 ref 当作文件路径，也不能绕过已有 deny 规则。

**Tests / Done When：** 覆盖修改文字仍保留 ID、重复描述、遗漏项、撤销完成、取消替代、版本冲突、崩溃前后各一次执行；外部 status 名称准确；工具输入不能写入程序验证结论；关闭 todo_reminders 不删除 Plan 或禁用两个工具。

### CTX-04：有来源、可修订的任务笔记

**Depends on：** CTX-02。

**Goal：** 给长任务保存假设与决定，但不建立事实自动晋升系统。

**Files / Symbols：** 新增 `memory/notes.py`、`tools/notes.py`；扩展 `memory/models.py:MemoryKind/MemoryRecord`、`memory/store.py:SQLiteMemoryStore`、`runtime.py`；旧 `memory/manager.py/retrieval.py` 明确策略分支。

**Changes：**

- 增加 task_note 记录种类和 `TaskNoteContentV1`，复用 MemoryRecord 的 task 隔离、source_ids、hash、supersedes 及事务能力。它是 Layer 3 的物理存储复用，不是 Layer 4 Memory 启用；旧策略显式排除新 kind，不因枚举增加自动参与旧检索/压缩。
- 将 `SQLiteMemoryStore.save_batch` 内部写入抽为接受现有 connection 的事务辅助函数，公共入口保留原行为。笔记工具通过相同 SQLite 事务提交 note revision、source、调用结果和历史引用，禁止先独立 save_batch 再保存工具结果；与 Plan 一样提供版本冲突和幂等校验。
- 笔记包含稳定 note_id、revision、kind（hypothesis/decision/rejected_option/open_question/observation）、text、source_refs、related_todo_ids、文件依赖 hash、environment_ref、作者来源。另设 validity（unverified/needs_recheck/supported）及 archived；MemoryRecord 的 superseded 仅表示被下一修订替代，归档不表示失真。
- 工具 `write_task_note(note_id?, expected_revision?, kind, text, source_refs, related_todo_ids, dependency_paths, archive=false)` 创建/修订。text 最大 2000 字符、引用最多 8 个、未归档笔记最多 100 条；超限要求修订/归档，不默默驱逐。相同调用重放不增加 revision。首次无 source 的模型假设以本次工具调用为来源，validity=unverified。
- 模型不能自行设置 supported。程序仅在明确关联的工具证据和适用依赖吻合时标注支持，含义是“存在对应来源”，不代表一般性真理。文件 hash/environment 变化后标 needs_recheck；无法验证外部或宽泛假设时保持 unverified。新 epoch 前检查当前选入笔记依赖，其余按选入/读取时检查，避免每轮扫描全仓库。
- 当已经向模型展示的笔记被修订/失效，即使新版正文没被选入，也追加最小 revision/失效通知和引用，防止旧内容继续看似有效；通知受总预算约束，容纳不下则触发整理。新 epoch 只选当前修订，不带全部旧失效值。
- layered_v1 不再执行 working → semantic/episodic 自动晋升；执行记录直接用于状态，笔记只由显式操作产生。旧记录及管理器测试保留。

**Tests / Done When：** 修订、归档、过期三者可区分；任务间隔离；模型声明不能洗成验证证据；修改依赖会产生重查标记；不相关笔记变化不会刷新状态块；历史修订仍可回读。

### CTX-05：执行投影、五项展示及共享诊断接口

**Depends on：** CTX-02、CTX-03、CTX-04。

**Goal：** 程序事实与模型声明分离，展示有界且恢复确定。

**Files / Symbols：** 新增 `context/presentation.py`；扩展 `context/models.py`、`tools/gateway.py`、`tools/base.py`、`runtime.py`、`sandbox.py` 与 `workspace` 的已有环境身份入口。

**Changes：**

- 实现第 2.3 节投影和语义 hash。用户消息展示前缀由接收事件时间生成一次。工具响应在现有 JSON observation 外增加版本化 envelope：`metadata`、`result`、`history_ref`；result 保留原结构化对象或文本字符串，不在 JSON 外直接拼接时间/编号。
- metadata 开启时含 `timestamp_label` 和 `toolcall_label`（如 `Toolcall #3 for read_file`）。关闭字段直接省略；原正文存 Raw History。逐条计算展示额外 token，并在 P3-01 报告中记录 enabled/implemented/observed 状态。
- 定义 `ToolDiagnosticV1`：type/message、脱敏 arguments、可用 stack、suggestions、history_ref、producer_version。P3-02 保存现有可取得字段；默认模型详情最多 512 个估算 token，先原因和相关参数，后栈片段/建议，完整内容走引用。无调用栈不编造；P3-03 尚未提供修复规则时 suggestions=[] 并注明能力缺口。关闭详情仍返回失败类型、原因和 ref。
- 定义 `VerificationEvidenceV1`：call_id、command、exit_code、workspace_ref、observed_code_revision、environment_ref、scope、classification、history_ref。代码身份须含实际工作树变化，不能只用 HEAD；无法完整证明作用域未变时保守标 needs_recheck。P3-02 仅生成 observed/not_classified，源码/环境改变则 needs_recheck；P3-05 后续填写 passed/assertion_failed/environment_blocked。run_command 成功不能自动视为测试通过，官方评分从不进入 Agent 状态。
- 定义 `ExecutionEnvironmentV1`：backend、workspace_ref、实际 cwd、OS、Shell、解释器路径/版本、采集时间、availability。优先读取已有 Sandbox/执行结果中的身份；缺失字段以 unknown 表示。需要探测时走同一 Sandbox 的固定只读命令和已有权限，不读取宿主 Python 冒充容器信息。环境初次可用或 hash 改变才发布；当前时间通过上述真实事件展示，不额外每轮造时间消息。

**Tests / Done When：** 五项开关分别开关及组合测试；JSON 仍可解析；编号在未知工具/参数失败/权限拒绝/恢复下不重算；多工具结果组配对不受注入影响；未知环境/验证不会显示为已确认；长错误始终有界。

### CTX-06：Context Builder 与分层发布

**Depends on：** CTX-05。

**Goal：** 用独立层级与选择预算取代完整混合 Memory 快照。

**Files / Symbols：** 新增 `context/builder.py`；扩展 `context/engine.py`、`prompt_cache/publication.py`、`prompt_cache/coordinator.py`、`runtime.py:_prepare_append_only_window`、`evaluation/evidence.py`。

**Changes：**

- 将第 2.4 节算法做成纯 build/preview；复用 ContextEngine 估计、SecretRedactor、ContentGuard 和工具组校验。数据块和历史回读保持非指令语义，不能因为包在 user 消息中而提升笔记权限。
- 新策略以独立 PublicationSnapshot 记录状态、选入笔记、环境、摘要，不调用旧 `MemoryDeltaPublisher.rebase_snapshot` 重建全部混合记录。抽取共享封装/指纹/epoch 校验代码，避免复制整个旧发布器。
- 正常请求只追加新的工具组、输入与变化块；无变化不新增状态，笔记写入工具已返回同一 revision 时不重复发布正文。被替代笔记必要通知仍发送。层级候选先测量完整封装，再决定选入和暂停。
- P3-01 观测增加协议版本、各层输入/展示额外 token、当前/陈旧发布占用、选入/省略引用和不可容纳的必需内容；新模式不用旧 scheduler sentinel，旧报告字段按协议解释，未知不填零。

**Tests / Done When：** 相同输入生成相同消息/hash；长笔记只影响笔记选入，状态不膨胀；2081/2048 样本保持旧模式失败，同时分层模式在相同总预算下可继续且保留所有必要用户要求；真正不足时准确暂停。

### CTX-07：整理事务、请求重放和累计预算

**Depends on：** CTX-06。

**Goal：** 回收陈旧发布占用，同时保证前缀、恢复和资源边界。

**Files / Symbols：** `prompt_cache/coordinator.py:prepare_compression/complete_append_only_compression`、`prompt_cache/epoch.py`、`persistence.py:RuntimeCheckpoint/SQLiteStore`、`runtime.py` 请求准备与 attempt 回调、`providers/usage.py:UsageNormalizer`、`execution/recovery.py`。

**Changes：**

- 本地 rebase 只按保存的程序消息索引去除旧块，不能按正文前缀字符串误删用户/工具内容。保留原始 root 与所有用户补充、必要工具组，加入当前选择视图；使用新 epoch ID 及新 request ID。
- 用户要求按 Raw History 的 user-input 身份识别，不能把所有 role=user 的程序数据块都当作约束；根目标与后续纠正按 history_id 去重后保序。摘要仅覆盖历史交互，不重复复制已单独保留的原始用户要求。
- 历史 compaction 复用现有合法压缩请求和 continuation 处理。摘要只概括历史叙事，执行状态/Plan/约束从权威数据重建，笔记保留 ID/revision；压缩输入不能为塞入新候选而越过 Provider 输入上限。保存 source fingerprint、选入清单、原始历史范围和目标版本，失败按软继续/硬暂停处理。
- checkpoint 增加 context schema/config hash、history cursor、各层 revision、已发布消息索引及待提交整理。与原 `commit_checkpoint`/Provider request 事务校验一起推进；包含未完成 tool group 或已登记 pending request 时不得重组。
- crash matrix：采集后提交前、结果提交后展示前、整理候选生成后、摘要请求登记后、摘要返回后新 epoch 提交前、新 epoch 提交后模型发送前。每个中断点都明确使用旧记录重放或新记录继续，不重复执行副作用或状态工具。
- layered_v1 在既有 attempt 预留中增加输入/输出 token reservation；旧策略保持既有准入规则，避免静默改变旧实验语义。调用前以当前估计器计算输入、以实际请求 max_output_tokens 预留输出；额度不足直接暂停，不自动提高额度或无限缩输出。普通请求、压缩和重试均计入。已知 usage 按 attempt 幂等结算；未知 usage 保留 reservation 并暂停自动继续，重放已完成请求不二次结算。
- 费用继续走 `_provider_reservation`，不能双重预留。输入估计不是严格真实 token 上界：结算超出时记录 overshoot 并立即停止下一调用；Provider max_output 控制单次输出但以真实报告结算。没有 pricing 时费用标 unknown，付费路径不得把 0 reservation 宣称已受美元上限保障。FakeProvider 测试使用显式零费用测试身份。
- 请求/重试 deadline 取剩余任务时间和现有超时的较小值，恢复不重置已消耗时长；未知 attempt 沿用原恢复规则，不能凭预算剩余自动重发。

**Tests / Done When：** 同 epoch 所有请求满足精确前缀关系；整理后明确换 epoch；旧任务恢复消息逐字不变；全部 crash matrix 通过；费用/token 不双计；不足时无 Provider 调用；估计偏差、unknown usage、摘要调用和重试均有可追溯账单。

### CTX-08：入口集成、参数验证与交付

**Depends on：** CTX-07。

**Goal：** 提供可明确选择的完整新策略，交付正确性与成本边界证据。

**Files / Symbols：** `cli.py`、`tools/__init__.py`、`evaluation/coding.py:_coding_tools`、`benchmarks/run_swebench.py`、`evaluation/evidence.py`，以及下节测试入口和阶段文档。

**Changes：**

- 所有工具注册入口按策略提供 TODO、note、history 工具；恢复以持久化 tool specs 为准，不能把新工具自动补进旧 pending request。CLI/runner 输出有效配置、策略、schema 与参数 hash。
- 按策略选择静态系统提示：新提示引用两个 TODO 操作及 read_history，删除对旧 working memory 的 read_files 投影的依赖；旧 SYSTEM_PROMPT 保持原样。工具名称、Gateway 提示和系统提示一并做一致性检查。
- 对 CTX-01 输入执行状态上限 256/512、陈旧发布维护比例 10%/20% 的离线矩阵，并加入“永不软合并，只受硬上下文约束”的对照。固定其余参数，记录继续/暂停、正确性、追加次数、重处理量与估算总输入；Provider cache hit/cost 无真实数据时保留 unknown。
- 默认采用第 2.4 节 512/20% 方案；只有它满足所有正确性与有界性验收才可交付。若失败，先修复算法；确需改参数则同步修改本方案、配置身份及全部基线，不用提高总上下文或单快照限制掩盖问题。离线结果不用于宣称真实费用下降。
- 输出本模块离线验收 JSON 与设计交付记录；新指标取代 P3-01 报告的对应 not_implemented，P3-03/P3-05 尚未提供的部分继续明确标注。

**Tests / Done When：** 三个上下文档位结果可复现；32 种开关组合至少通过序列化/预算检查，每项开关覆盖恢复；已知样本可继续、强制不足正确停止；100 次变化后待发送视图占用受预算约束；不修改默认策略，不运行付费题目。

## 4. Execution Order

CTX-01 → CTX-02 → CTX-03、CTX-04 → CTX-05 → CTX-06 → CTX-07 → CTX-08。

每一步单独完成相关测试后再推进；CTX-03/04 没有相互实现依赖，但共享 CTX-02 的事务与回读契约。第一步从类型、配置和基线开始，随后先打通 Raw History。不要先改发布器再补恢复协议。

## 5. Final Verification

新增测试文件：`tests/unit/test_context_builder.py`、`test_context_presentation.py`、`test_task_notes.py`、`test_todo_tools.py`，`tests/integration/test_context_history.py`、`test_context_recovery.py`，`tests/e2e/test_layered_context_runtime.py`。复用已有 FakeProvider 与 P3-01 fixture，不新增付费依赖。

完成全部实现后运行（本地使用 `.venv/Scripts/python.exe`，Linux 使用对应虚拟环境）：

```text
-m pytest tests/unit/test_context_builder.py tests/unit/test_context_presentation.py tests/unit/test_task_notes.py tests/unit/test_todo_tools.py tests/unit/test_failure_evidence.py
-m pytest tests/integration/test_context_history.py tests/integration/test_context_recovery.py tests/e2e/test_layered_context_runtime.py
-m pytest tests/unit/test_domain.py tests/unit/test_memory_store.py tests/unit/test_memory_publication.py tests/unit/test_prompt_prefix_stability.py tests/unit/test_tools.py tests/unit/test_sandbox_output.py
-m pytest tests/e2e/test_prompt_prefix_runtime.py tests/integration/test_prompt_prefix_recovery.py tests/e2e/test_approval_recovery.py tests/e2e/test_effect_recovery.py tests/integration/test_session_runtime.py
-m ruff check src tests benchmarks
-m mypy
-m pytest
```

最终验收同时检查：用户原始约束无损、历史不可变、状态/笔记变化隔离、工具组完整、五项配置有界、旧策略和旧 checkpoint 兼容、预算准确停止、恢复不重复调用。P3-03 空路径与 P3-04 索引缺陷的严格 xfail 保持原归属，不为让本模块测试全绿而删掉。

本地 FakeProvider 成功只证明协议与恢复。Sandbox 采集修改需在 Linux Docker 环境补充大日志/取消/超时验收；缺少环境时可完成设计和本地开发，但相应交付项记为待环境验收。真实 cache hit、费用和诊断集收益属于 P3-06，不能用估算替代。

## 6. Blockers 与后续接口

当前无阻止开始实施的架构未决项。阶段路线中的 B1/B3 已由本文的消息、状态、配置及兼容契约收敛；B2 的决策规则已确定，数值有效性由 CTX-01/08 验收，不表示已获得性能收益。

P3-03 后续提供 DiagnosticV1 的修复建议/细分类，P3-05 后续提供 VerificationEvidenceV1 的分类与范围证据；本模块通过真实可用字段与 unknown 降级可独立实施，不能把 stub 计为这两个专项完成。Linux Sandbox 验收和 P3-06 正式收益评测是后续执行条件，本设计不请求服务器或新增费用。
