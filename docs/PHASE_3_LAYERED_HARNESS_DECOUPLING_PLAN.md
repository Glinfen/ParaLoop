# P3：Layered 信息管理与 Harness 压缩解耦开发方案

日期：2026-10-15。状态：TASK-01～TASK-08 已完成；阶段 A、TASK-07 和 TASK-08 已依次完成定向验收。

实现基线是当前工作区，包含已进行的上下文/模型调用模块隔离及其修复；不能只以 Git HEAD 为基线覆盖这些未提交内容。实际开发与验收记录见第 7 节。

## 1. Goal

保留 layered 的执行状态、TODO、Task Notes、历史引用和恢复能力，把已验证的 harness 压缩接成其独立压缩策略。新任务使用一套信息管理、一套上下文发布和一种压缩策略，消除计划、状态、笔记与统一工作记忆之间的重复发布。

分两阶段实施：

- **阶段 A，TASK-01～TASK-06：先完成解耦和集成。** 保持现有 TODO/笔记工具语义、状态字段、依赖失效规则、Policy、事务及恢复保障。新默认组合完成定向回归后再启用。
- **阶段 B，TASK-07～TASK-08：随后分别简化 TODO/执行状态、Task Notes。** 两项依次实施和验收，不与阶段 A 混合提交或同时改变行为。

不在本轮引入跨 session 记忆、语义裁判模型、知识图谱、自动笔记生成模型或新的 agent 执行循环。不重做选档实验，不移除旧策略，不启动真实模型、benchmark 或服务器实验。真实模型验证须另获用户明确授权。

### 1.1 完成后的目标行为

```text
Layered 信息管理
  ├─ 原始历史及可读证据引用
  ├─ 单一权威 TODO / 执行事实
  ├─ 任务内 Task Notes
  ├─ ContextBuilder：选择、去重、追加发布
  └─ 历史压缩策略
       ├─ harness_v1：直接生成摘要，默认
       └─ harness_v1 + mid：五档软目标与摘要在一次回复中生成
```

普通轮次追加模型回复、工具结果和必要的程序发布。触发维护时可进行 layered 本地合并；需要历史压缩时调用 harness。压缩成功后保留原始要求、近期完整对话组、未发送消息，并从已提交记录恢复当前状态和必要笔记。

“消除重复发布”指新组合不再运行 `MemoryManager`/`MemoryDeltaPublisher` 形成第二套计划、已读文件、错误和近期结果投影；不要求删除原始工具历史，也不要求摘要绝对不能提到计划或决定。

## 2. Design

### 2.1 当前问题与复用依据

| 已确认的实现 | 问题 / 本轮处理 |
| --- | --- |
| `domain.py::default_append_only_optimization` 当前为 append-only 选择 `harness_v1` | 该选择同时切走 layered 信息管理，不能代表“只替换压缩” |
| `runtime.py` 按 `append_only_optimization` 选择系统提示词、MemoryManager 和 layered 状态处理 | 新组合保持 `layered_v1` 身份，不再通过伪装成 harness 启用压缩 |
| `cli.py::_all_tools`、`evaluation/coding.py::_coding_tools` 依据 layered 分支选择工具 | 工具集必须由信息管理方式决定，不能由摘要是否选档决定 |
| `context/layered_workflow.py` 已有状态/笔记发布、本地合并和压缩事务衔接 | 复用其信息管理及提交入口，接入新的压缩子策略 |
| `context/harness_workflow.py` 同时包含工作记忆发布、预算判断、摘要调用和历史保留 | 复用其中的 harness 压缩规则，不整条调用该工作流来叠加旧记忆 |
| `prompt_cache/epoch.py` 已有 harness 提示词、五档生成和解包函数 | 继续复用；软档位不变成硬长度门槛 |
| `ContextCommitAdapter`、`ModelCallService`、SQLite 提交方法已提供窄接口与恢复保障 | 继续使用，不把网络请求包进数据库事务，不建立第二套账本 |

边界沿用 [模块隔离与渐进重构方案](PHASE_3_MODULE_ISOLATION_REFACTOR_PLAN.md)。该方案要求旧行为不变；本文仅对新增组合和新建任务默认入口明确授权行为变化，旧配置及旧恢复路径继续兼容。

本次设计复用前一轮已核对的一手资料，不为写文档重复检索：

- [Codex Prompting Guide](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide)：计划工具保持简单，简单任务可跳过计划，已有计划在实际进展后更新。用于阶段 B 的使用规则参考。
- [Anthropic 上下文工程](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)：压缩与外部笔记互补，笔记按需读回，不要求全部常驻上下文。
- [Claude Code 上下文机制](https://code.claude.com/docs/en/how-claude-code-works#context-claude-code-adds-on-its-own)、[记忆加载](https://code.claude.com/docs/en/memory#how-it-works)：文件变化提醒、短索引与详细内容按需加载。只借鉴机制，不据此推断其未公开实现。
- 本地 [DeepSeek Harness TODO](../../deepseek-harness/packages/todo/tool-todo/src/index.ts)、[摘要生成](../../deepseek-harness/packages/compaction/compaction-basic/src/summarizer.ts)：计划整表更新且回执简短；摘要生成独立、复用请求前缀、只接收摘要文本。本地副本为调研依据，不宣称与上游最新版本逐行一致。

这些资料用于确定职责和简化方向，不是新组合效果优于已有 baseline 的实验结论。

### 2.2 配置：复用现有轴，不增加一个总开关

为 `TaskExecutionConfig.compression_policy` 增加 `harness_v1`。配置名称沿用现有字段，不在本轮重命名整个 `append_only_optimization`：

```json
{
  "prompt_cache_layout": "append_only",
  "append_only_optimization": "layered_v1",
  "compression_policy": "harness_v1",
  "harness_summary_mid_units": null
}
```

- `append_only_optimization=layered_v1` 决定信息管理、工具集、状态投影和笔记能力。
- `compression_policy=harness_v1` 决定历史摘要、触发与保留规则。
- `harness_summary_mid_units` 非空时启用已实现的五档软目标；仍只有一次摘要回复，超过选档只记录指标，只按实际硬上限验收。
- `context_features` 仍控制已有五类 layered 展示开关；阶段 A 不改开关语义。

兼容矩阵：

| 组合 | 处理 |
| --- | --- |
| append-only + layered + harness | 新组合；direct 或 soft-tier-once |
| append-only + layered + legacy / repair / tiered | 原行为保留 |
| append-only + 原 `append_only_optimization=harness_v1` | 旧 baseline 保留，包括旧工作记忆和 mid；不自动转成新组合 |
| legacy / stable / baseline / balanced | 原行为保留 |
| 非 layered + 新 `compression_policy=harness_v1` | 拒绝，避免同一配置存在两种解释 |
| 新组合 + tiered 配置 / separated_v2 / uncompressed_v1 | 本轮拒绝；不借此集成实验窗口框架 |

#### 新默认与历史反序列化分离

不直接修改 `TaskExecutionConfig` 现有缺省值及旧 JSON 的解析含义。增加唯一的新建入口 `TaskExecutionConfig.for_new_task(...)`，用于公共新建任务入口；普通构造/反序列化继续承担兼容语义。

| 新建输入 | 解析结果 |
| --- | --- |
| 无显式策略，布局为 append-only | layered + harness |
| 只显式选择新的 harness 压缩策略 | layered + harness |
| 显式选择旧 optimization，但未指定压缩策略 | 保留该显式选择原先的默认行为 |
| 显式 layered + harness + mid | 新组合的五档软目标 |
| 显式 legacy / stable | 维持旧布局对应配置 |
| 传入完整 Task / TaskExecutionConfig，或恢复已有任务 | 不补新默认、不重写、不迁移 |

CLI、SessionService 的自然语言新建入口、默认 coding evaluation 使用同一工厂。低层直接构造 `Task(...)` 的兼容行为不偷偷改变；需要新默认的程序调用必须显式使用新建工厂。已命名的 baseline/实验脚本继续冻结自己的原配置，不随产品默认变化。

### 2.3 单一状态归属

| 状态 | 权威来源 | 上下文只允许做什么 |
| --- | --- | --- |
| TODO | 已提交的 Task.plan 与 plan revision | 读取、投影；工具更新仍走既有事务 |
| 执行 / 验证事实 | 已提交 ToolResult、验证记录、workspace 观察 | 生成状态；不从摘要反向覆盖事实 |
| Task Notes | 现有笔记表与版本记录 | 读取、按原规则检查依赖、去重发布 |
| 原始历史 | 历史记录 / 工具回执及来源归档 | 读取、建立引用；不因压缩删除证据 |
| 模型可见历史 | ContextService 的已提交快照 | 追加；在明确 epoch 边界替换 |
| 请求 / 费用 / 响应 | 同一个 ModelCallService 与 Provider request/attempt 记录 | 调用窄接口、幂等记账和回放 |

新组合不创建 `MemoryManager`，不调用旧 memory ingest/retrieve，不生成 `PATCHLOOP_MEMORY_SNAPSHOT_V2` / `PATCHLOOP_MEMORY_DELTA_V2`。可以保留无操作的兼容端口，不允许该端口触发旧记忆的隐式初始化。旧 harness 任务继续使用原端口。

PromptCacheCoordinator 仍由 ContextService 独占组合，负责前缀、工具冻结、epoch、诊断和已有兼容路径；新压缩策略不接管执行事实，不增设第二个 Coordinator。

### 2.4 普通轮次与压缩的顺序

阶段 A 的普通轮次保持已有 layered 顺序：

1. 工具结果及 TODO/笔记修改成功提交。
2. 追加规范化后的 assistant/tool 消息，保留工具配对；共享工具输出限制继续生效。
3. ContextBuilder 从提交事实产生状态，按现有版本/可见性规则发布笔记和环境。
4. 内容不变不追加；已经在工具调用与成功回执中出现的笔记不重复发布。
5. 检查输入预算、前缀及冻结工具，持久化候选后发送普通请求。

发生上下文维护时：先处理已有 layered 的 stale publication 本地合并；重算后仍达到 harness 压缩条件才请求摘要。本地合并也属于新 epoch，不能被宣称为同 epoch 的前缀稳定追加。**合并必须保留已有最新摘要**，不能只移除全部 program publication 后重建状态，导致先前已经被摘要替代的历史丢失。

压缩摘要源采用最近一次已提交模型请求的完整消息前缀；之后新增的 assistant/tool/user 消息是未发送后缀，保留原文，不假定压缩模型已经看过它们。复用已有 harness 的源边界校验，不把整批新工具输出硬塞进摘要请求。

新 epoch 的概念顺序为：

```text
固定 root 指令及原始任务
→ 需要原文保留的已消费用户增补要求
→ 新摘要（仅代表冻结摘要源所覆盖的较早历史）
→ 保留的近期完整对话组
→ 未发送后缀
→ 本轮必要的环境 / Task Notes / 当前执行状态
```

保留用户增补要求时复用现有历史身份，不把所有 user-role 程序消息当成用户指令。按来源索引/ID 去重，不能按相同文本去重。近期历史与后缀中的工具调用、结果、continuation 不可被拆散。旧程序发布块只在新 epoch 中依据已登记身份清理，不能靠内容前缀猜测并删除真实用户输入。

### 2.5 压缩接口、预算与失败规则

不建设通用插件框架。复用 `epoch.py` 的提示词/解包/校验、`retained_compression_tail` 和已有共享计量，提取少量纯函数放在 `context/harness_compaction.py`；由 layered 工作流通过同一个 ModelCallPort 执行压缩。旧 harness 仅在无行为变化可验证时调用共享函数，不搬动整个旧流程。

预算确定如下：

- 复用 harness 的约 80% 软触发、3 step 软失败退避、近期约 16% 完整组保留目标及摘要基础硬上限计算。阈值以实际普通请求预算为基准，不是 Provider 标称窗口的固定比例。
- 摘要 API 生成额度取普通单次调用的实际输出额度；不得用摘要本地长度上限收紧推理/生成额度。
- 新组合的普通请求、摘要请求、发布候选使用同一份冻结预算配置，并按各自用途调用 `admit_context`。摘要请求可用输入上限取以下三者的最小值：任务 `max_context_tokens`、任务 `single_window_tokens` 扣除实际生成额度和安全余量、Provider 模型容量扣除实际生成额度和安全余量；普通请求上限再预留一次摘要指令及既有包装余量。工具定义和消息包装计入输入，不在两个环节重复预扣；不复用 layered 旧分支中与 harness 不相容的 1024 目标。
- 当前 `compute_prefix_budget` 存在压低预算计算中 output reservation 的兼容逻辑。新组合不能照搬这一点，也不能只在计量时缩小生成额度而仍向 Provider 发送更大的额度。使用实际生成额度计算预算，配置无可用空间时提前报配置错误；旧策略保持兼容行为，不在本轮顺带更改。发布后普通请求必须通过普通上限，而非只通过较宽的摘要请求上限。
- 先计算 root、真实用户要求、未发送后缀、当前程序发布等不可丢部分，再分配摘要与近期历史空间。摘要实际硬上限不大于 harness 基础硬上限，也不大于最终可用空间。
- 空间不足时先减少可选近期完整组及可省略的笔记正文，沿用既有笔记索引/失效通知规则；不能删除未发送工具回执、用户要求或必要的状态变更通知。必须内容仍放不下时，在调用摘要模型前停止并报告预算原因。
- 首轮没有已提交摘要源时，不请求一个无法减少历史的摘要。共享工具输出限制只处理尚未发送的展示；不能改写同 epoch 已提交前缀。
- 五档目标仍按 mid 计算，提示词保持软约束。实际摘要连同发布包装的本地计量用于指标；选档超限不重试，整体硬上限和完整请求 admission 仍必须通过。
- 新候选必须比压缩前候选更小，并能在实际单次发送/生成限制内继续。截断、异常结束、工具调用、无效 JSON 或空摘要不可发布。

源请求仍放得下的软压缩失败：保留旧 epoch，记录原因并应用现有退避。旧请求已经放不下：进入现有预算/恢复停止路径。未知 usage、取消、lease 丢失和一致性冲突按现有专门错误处理，不降级为“摘要失败后继续”。不得引入无限重试，也不得把选档超限误记为请求失败。

## 3. Implementation Tasks

### TASK-01：增加独立压缩选择及兼容契约

**Goal**：能显式配置 layered + harness，且旧配置、旧摘要意图仍按原语义加载。

**Files / Symbols**：`domain.py::TaskExecutionConfig`；`context/models.py::ContextCompactionIntent`；`context/service.py::context_identity/admission_policy`；`persistence.py`、`persistence_contracts.py` 中配置不可变校验；`tests/unit/test_domain.py`、`test_compression_contract.py`。

**Changes**：

1. 按 2.2 增加组合校验和新建工厂，工厂尚不接到默认入口，直到 TASK-06。
2. 新组合允许 mid，不要求 tiered 配置；无关组合拒绝 mid，不静默忽略用户参数。
3. 增加 `ContextCompactionIntent.mode=harness_checkpoint_v1` 和独立、强类型的 `harness_state`。与 tiered state、repair request、segment/merge 状态互斥。
4. harness state 至少冻结：完整摘要 ProviderRequest、源 request/epoch/消息数与指纹、源与未发送后缀分区、真实用户消息与近期保留范围、程序状态/笔记版本快照、配置/模板/工具/Provider 指纹、实际输入/输出/摘要预算、发布权威指纹。只使用可序列化数据，不持有 Runtime 或可变服务。
5. 新增 `last_harness_compaction` 保存最近一次发布依据；复用 intent 已有 `accepted_response_ref`，不创建第二份响应账本。新增可选字段为 None 时保持旧序列化省略行为。
6. 新组合的 context identity 必须包含压缩策略、mid、提示词版本/哈希和预算配置；旧组合保持原身份算法。配置保存后不可改变，包括待恢复请求期间。避免“普通恢复通过，但换提示词后重发”漏洞。

**Tests / Done When**：配置矩阵、direct/soft 序列化、非法混搭拒绝；旧无字段 JSON 和 checkpoint 可原样解析；旧 identity 不变；新组合切换压缩策略或 mid 会被一致性检查拒绝。

### TASK-02：提取可复用的 Harness 压缩规则与候选组装

**Goal**：无数据库、网络副作用地得到摘要请求计划、实际预算和新 epoch 候选。

**Depends on**：TASK-01。

**Files / Symbols**：新增 `context/harness_compaction.py`；`prompt_cache/epoch.py`；`prompt_cache/coordinator.py::compute_prefix_budget/retained_compression_tail`；`context/builder.py::ContextBuilder`；`providers/context_budget.py`；新增 `tests/unit/test_layered_harness_compaction.py`。

**Changes**：

1. 拆出 harness 的预算选择、摘要解析和软档位观测，复用已有函数，不通过修改 optimization 身份来选择预算。
2. 为 ContextBuilder 扩展明确的 checkpoint 组装入口，支持 2.4 的摘要位置、近期完整组和未发送后缀；复用现有构块、去重、状态/笔记选择逻辑，不能复制一套 Builder。
3. 新候选的消息顺序、publication 索引、内容哈希和预算报告由同一纯函数产生。数据库发布校验能够重建同样候选，不接受调用方随意提供的“已通过”布尔值。
4. 原始摘要与规范化后的发布摘要分开。harness 七字段结构与 direct/soft 解包规则保持；不要求模型重新输出程序状态、完整 TODO 或笔记库，不新增逐条语义审核。
5. 普通构建、本地合并和压缩候选的摘要保留使用同一明确来源；对新组合扩展当前摘要的恢复方式，不能依赖只存在于 tiered 的 `last_tiered_compaction`。
6. 最终候选统一做完整请求 admission，不只检查正文长度。硬上限、失败理由及各层用量可追踪，普通输出额度与本地摘要长度保持独立。

**Tests / Done When**：固定输入得到稳定候选；真实用户消息、tool pairing、未发送后缀完整；笔记不重复；本地合并不丢最新摘要；soft 超档但硬预算通过时接受；硬超限/截断/无收益拒绝；小窗口在不可能发布时不产生摘要调用计划。额外覆盖实际生成额度大于旧 reservation 的配置，以及仅符合摘要请求上限、却不符合普通请求上限的候选，确保两者不能绕过 admission。

### TASK-03：将 Harness 压缩接入 Layered 工作流

**Goal**：新组合完整经过 layered 信息管理，摘要行为使用 harness，不启动旧工作记忆。

**Depends on**：TASK-02。

**Files / Symbols**：`context/layered_workflow.py::_prepare_layered_window/_compact_layered_window`；`context/service.py`；`context/workflow_contracts.py`；`runtime.py::_run_owned/_resume_owned` 及记忆初始化位置；`execution/context_memory.py`。

**Changes**：

1. 在 layered 压缩入口按 compression policy 分派新路径。保留 tiered、repair、legacy 分支的现有执行规则；禁止调用包含旧 memory publication 的整条 `_prepare_append_only_window` 来完成新路径。
2. 新路径只经 ModelCallPort 请求模型，使用 `EPOCH_COMPRESSION` purpose 和既有 request ID 生成规则；不执行摘要中的工具调用。
3. 先冻结 intent 和候选源，再持久化，再登记/执行请求；收到规范化且已落库的回执后幂等记账，再产生发布候选。
4. 新组合不创建 MemoryManager、不检索或 ingest 旧记忆，memory_publication_state 和旧 memory checkpoint 保持空；metrics 不虚报旧记忆检索。
5. layered 的系统提示词、TODO/笔记工具、状态开关、工具结果包装、计划提交和完成校验保持。第一阶段不把“失败后修改计划”等规则顺便改变。
6. 通过 ContextInputBoundary 交还执行核心消费新用户输入。摘要模型没有看过的工具结果及压缩期间到达的输入不能被摘要覆盖或重复消费。
7. 共享计量、源码分区和实际用量分别记录 `information_mode=layered_v1`、`compression_policy=harness_v1`、direct/soft、源 request、选档/超档/硬限制、保留历史及重建状态用量，避免报告只写一个 harness 名称。

**Tests / Done When**：用 FakeProvider 完成读文件 → TODO/笔记更新 → 压缩 → 继续执行；压缩前后工具和计划身份不变；没有任何旧 Memory snapshot/delta；direct 只有一次摘要请求，soft 在同一次回复返回档位与摘要；未修改的 layered 能力仍生效。

### TASK-04：补齐新组合的原子发布和崩溃恢复

**Goal**：压缩中断后恢复已付费回执，不重复请求/记账/执行工具；失败提交不能污染活动状态。

**Depends on**：TASK-03。该任务完成前，新组合不得作为默认行为交付。

**Files / Symbols**：`context/runtime_contracts.py::ContextRuntimeSnapshot`；`execution/context_commit.py::ContextCommitAdapter`；`context/service.py::restore/snapshot`；`persistence.py::RuntimeCheckpoint/save_checkpoint`；`persistence_contracts.py`；`execution/model_calls.py` 仅在窄接口确需扩展时修改。

**Changes**：

1. 新字段贯穿 snapshot、checkpoint、恢复和兼容适配。恢复先校验冻结请求与源身份，不根据新默认重新选策略、生成提示词或重新估算待执行请求。
2. `last_harness_compaction` 在最终 publication 提交时记录冻结意图和 accepted receipt；与清除 pending、epoch 切换、messages、publication 元数据及程序发布历史处于同一次现有 checkpoint 事务。
3. `save_checkpoint` 对新的发布分支在事务内校验：旧 pending 与完成意图一致、receipt 属于同一 request/task/binding 且已提交、源边界未变、计划和笔记版本仍匹配、工具契约未变、候选可由冻结输入与已接收摘要重建且通过总预算。
4. 权威变化不得由摘要覆盖。计划/笔记或发布依据发生冲突时沿用一致性错误和重建入口；保留已提交响应，不盲目重发模型。压缩期间新用户输入仍由执行核心在发布边界消费；不能把用户输入到达误判为需要重新支付摘要调用。
5. ContextCommitAdapter 继续合并最新执行 checkpoint 与同一个记账快照；不得回写旧 consumed_input_sequence、pending effects、计划或任务状态。写入失败不更新 committed base。
6. Coordinator/发布缓存的内存变更同样遵守提交结果：先构造候选、提交成功才作为下一轮活动状态；若既有接口必须提前变更，则在失败路径恢复到已提交快照。不能出现数据库旧 epoch、内存新 epoch。
7. 不扩大事务到网络调用；`commit_provider_response` 与最终上下文发布保持两个可恢复阶段。TODO/Task Note 与工具结果的原子提交及 effect 批次边界不变。

**Tests / Done When**：参数化现有恢复注入点，至少覆盖下列边界，不重复另造假恢复框架：

| 注入位置 | 恢复后的要求 |
| --- | --- |
| intent 已存、请求尚未登记 | 用同一冻结请求继续，网络仅执行所需的一次 |
| request 已登记、尚未发送 | 沿用既有 request/attempt 恢复规则 |
| response 已存、尚未发布 | 回放响应，Provider 调用和费用不增加 |
| 最终发布事务失败 | 老 epoch、计划、笔记和已提交 base 保持一致 |
| 新 epoch 已存、下一轮未开始 | 不再次压缩、不重复追加状态/笔记或消费输入 |
| 压缩期间新输入、取消、lease 丢失 | 输入恰好消费一次；取消/丢失所有权不越权继续发布 |
| 篡改源、摘要回执、计划/笔记版本、工具或候选 | 在事务内拒绝；没有半提交和静默兼容 |

复用 `tests/integration/test_context_recovery.py`、`test_prompt_prefix_recovery.py` 的场景与 `tests/unit/test_runtime_module_contracts.py` 的 commit adapter 断言。

### TASK-05：建立新组合的定向行为验收

**Goal**：验证信息管理和压缩组合正确，不把模型解题能力当作本轮门槛。

**Depends on**：TASK-04。

**Files / Symbols**：新增 `tests/integration/test_layered_harness_runtime.py`；扩展 `tests/e2e/test_layered_context_runtime.py`、`tests/integration/test_context_recovery.py` 中直接相关用例；`tests/unit/test_runtime_module_boundaries.py`。

**Changes / Tests / Done When**：

- 两次普通请求：第二次以前一次完整输入为前缀；变化的状态按现有规则追加；已可见的笔记不再发布正文；无旧 Memory publication。
- 状态/笔记更新与工具提交失败：失败修改不会进入下次上下文；恢复后的版本与数据库一致。
- 连续两次压缩及其间一次本地合并：上一摘要仍被下一摘要源覆盖，用户修正、未发送工具结果、当前计划及有效笔记不丢失，陈旧状态不会覆盖当前记录。
- 大批量工具结果：继续使用既有有界展示和可读历史引用；摘要源不被未发送大后缀挤爆；确实无解的输入在模型调用前停下并给出原因。
- direct 与五档软目标：用固定摘要回执验证超档正常发布、硬超限拒绝、不完整响应拒绝；断言没有选档专用请求和三次摘要重试。
- 有限预算、未知 usage、provider 错误、取消及恢复按当前契约处理；压缩结束不等于任务完成，既有完成/验证流程继续运行。
- 共享函数修改直接影响的旧 harness、旧 layered、legacy/stable 前缀及旧 checkpoint 保留小范围回归。不得通过批量更新快照掩盖旧请求变化。
- 依赖门禁仍通过；ContextService 不导入 Runtime，不取得 SQLite 写连接，不维护第二份 ModelAccountingState。

测试以行为和故障边界为对象，不断言内部函数调用次数或文件拆分方式。没有新失败或新改动时不扩大到全量套件。

### TASK-06：接通新任务默认入口和交付文档

**Goal**：默认启动的任务具备 layered 信息管理和 harness 压缩，旧任务与实验仍可重现。

**Depends on**：TASK-05。

**Files / Symbols**：`cli.py::_parse_append_only_optimization/_all_tools` 及任务/会话运行入口；`session/service.py::start_task`；`evaluation/coding.py`；`tests/integration/test_prefix_cli.py`、`test_session_cli.py`；本方案交付记录及相关使用说明。

**Changes**：

1. 新建入口统一使用 2.2 的工厂，CLI 增加显式 `--compression-policy`，帮助文本展示信息管理与压缩两个轴。
2. 默认 evaluation 先解析 execution，再按其信息管理构建工具集，避免“配置是 layered，工具仍是 update_plan”。显式实验配置不重写。
3. 原 `--append-only-optimization harness_v1` 继续选择旧 baseline；报告明确标为旧组合，不能悄悄在同名实验里替换成 layered + harness。
4. resume/retry/takeover 使用已保存配置、工具和请求；不套用新工厂，不给旧任务补新 context_features。
5. 交付报告给出新默认的配置、普通轮次和压缩后消息结构、无重复发布证据、定向测试与恢复结果、未执行的真实模型验证。

**Tests / Done When**：CLI/Session 默认创建得到新组合及正确工具；显式旧组合保留原行为；mid 在新默认下可用；非法参数在调用 Provider 前失败；旧任务恢复配置不变；已命名实验不因默认变化而换组。

### TASK-07（阶段 B）：简化 TODO 使用规则与执行状态展示

**Goal**：减少机械维护和重复表达，保留计划与执行事实的独立性。

**Depends on**：阶段 A 独立验收完成。此任务不作为阶段 A 交付的附加前提。

**Files / Symbols**：`tools/plan.py`、`tools/gateway.py`、`context/prompts.py`、`context/presentation.py`、`context/builder.py` 及相关 Policy 配置；`tests/unit/test_todo_tools.py`、`tests/unit/test_context_builder.py`、`tests/e2e/test_failure_recovery.py`。

**安排与约束**：

- 优先保留现有两个 TODO 工具、稳定 ID、revision/CAS、事务与历史。工具返回收敛为必要 ID/状态/版本与简短说明；完整内容已在调用参数中时不重复回显。
- 执行状态收敛为当前计划/活动步骤、验证新鲜度和真实阻塞。普通轮次只在信息变化且未被刚刚的回执充分表达时补充；压缩后重建一次。
- 将“复杂任务需要计划”与权限/审批分离。允许简单任务不建计划，需要显式版本化 Policy；保留旧任务原 Policy，不能直接删除 Gateway 全部前置检查。
- 局部参数/路径纠错不机械要求改计划；影响任务方向或既有前提的失败才要求重规划。按现有结构化 failure 类别定义范围，不让摘要或模型自由文本解除权限门槛。
- TODO completed 仍是模型声明；执行结果、测试范围和任务完成检查不因此放宽。

**验收范围**：简单修改、复杂计划、局部失败纠正、实际需要重规划、计划冲突恢复、压缩后状态恢复。验证计划调用和重复上下文减少，同时审批、工具 effect 和完成判定保持。阶段 B 的 Policy 分类和提示词版本应在此任务实施前写入其交付变更说明，不与 TASK-08 同时切换。

### TASK-08（阶段 B）：简化 Task Notes 维护和加载

**Goal**：笔记保存关键决定和未解决事项，正文按需进入上下文，不发展为自动知识库。

**Depends on**：TASK-07 独立验收完成。

**Files / Symbols**：`tools/notes.py`、`memory/notes.py`、`context/builder.py`、`context/layered_workflow.py`、`tools/history.py`；`tests/unit/test_task_notes.py`、`tests/e2e/test_layered_context_runtime.py`。

**安排与约束**：

- 保留现有数据库、note ID、revision、归档、来源引用和修改事务，不另建文件与数据库双写。
- 笔记用途集中到决定及原因、排除方案、后续仍重要的发现和未解决问题；不记录已由历史/状态覆盖的流水账，不要求每轮写笔记。
- `supported` 在模型展示中改为“有来源引用”，不宣称语义证明。历史存储枚举和引用仍可读取；新的内部命名若调整，须做明确的兼容映射。
- 文件依赖继续可选；仅对相关变化、笔记读取/恢复边界做必要检查。已发布笔记失效时给短通知，不建立累计旧值黑名单。
- 保持已有工具调用可见性去重。压缩后仅恢复小预算内的相关短笔记，其余提供有界索引及可读 note 引用；新增/更新索引不能迫使每轮全文发布。
- 类型可作为可选标签；排序先用当前 TODO 关联、明确的版本/时间，不新增 LLM 打分、向量检索或事实裁判。

**验收范围**：笔记写入与修订、正文不重复发布、压缩后的索引读取、依赖变化通知、归档、预算不足时降级到引用、旧 note 引用恢复。不能把“没有实现语义保真证明”作为停止普通开发的前提。

## 4. Execution Order

```text
TASK-01 配置与兼容契约
→ TASK-02 纯压缩规则与组装
→ TASK-03 Layered 集成
→ TASK-04 原子发布与恢复
→ TASK-05 定向行为验收
→ TASK-06 新默认入口与交付
── 阶段 A 独立结束 ──
→ TASK-07 TODO / 执行状态简化并验收
→ TASK-08 Task Notes 简化并验收
```

阶段 A 不等待阶段 B，也不要求新的 benchmark 证明其解题能力。阶段 A 的目标是恢复用户原先要求的信息管理能力，同时保持已验证压缩机制与工程可靠性。

## 5. Final Verification

以下为实施阶段的命令，不是本次文档编写已经执行的测试。新增文件名对应本方案任务；对现有恢复用例优先参数化并使用明确 node ID 或 `-k` 选择，保持未受影响用例不重跑。

```powershell
uv run --frozen pytest tests/unit/test_layered_harness_compaction.py tests/integration/test_layered_harness_runtime.py
uv run --frozen pytest tests/integration/test_context_recovery.py -k layered_harness
uv run --frozen pytest tests/integration/test_prefix_cli.py -k layered_harness
uv run --frozen pytest tests/unit/test_runtime_module_contracts.py tests/unit/test_runtime_module_boundaries.py
```

另外只运行实际改动直接影响的旧路径：配置解析、旧 harness 软超档与截断拒绝、legacy/stable 前缀、旧 checkpoint 恢复。实现者须在报告列明实际 node ID 和结果，而不是写“全量通过”。按仓库已有工具检查修改文件的类型和格式，不修改无关模块来消除既存问题。

阶段 A 的完成证据必须包含：

1. 两次连续普通请求与一次压缩后请求的脱敏结构，证明 layered 工具/状态/笔记保留且没有旧 Memory 发布。
2. direct 和五档软目标的固定回执结果，以及选档超限但硬预算合格的发布记录。
3. 总预算、源/后缀分区、工具配对、原始用户增补要求和连续摘要保留检查。
4. TASK-04 的崩溃恢复和冲突拒绝结果，证明无重复请求、重复费用和半提交。
5. 默认创建与旧任务恢复的配置对照、实际运行的定向测试；真实模型/benchmark 未运行时明确注明。

## 6. Blockers

阶段 A 无外部环境 BLOCKER，可使用现有 FakeProvider 和本地临时 SQLite 完成开发与验收。已有工作区修改必须作为基线保留；若实施时发现模块隔离的交付问题仍影响这些接口，应先处理直接阻塞本方案的部分，不覆盖或回滚用户已有修改。

阶段 B 已排定职责和验收范围，但其独立 Policy/展示变更不得提前混入阶段 A。真实模型或 benchmark 属于后续单独授权的验证，不是编写或完成本方案代码的先决条件。

## 7. 实施记录（2026-10-15）

### 阶段 A：TASK-01～TASK-06

已实现独立 `compression_policy=harness_v1`、新建工厂、冻结摘要请求与分区、实际生成额度预算、可重建候选、Layered 集成以及 SQLite 原子发布。普通构造与历史 JSON 仍保留旧默认。CLI 的 run/session start、自然语言 Session 新建和默认 coding evaluation 使用同一工厂；显式旧 harness 仍是旧 baseline。CLI 用 `--compression-policy` 选择摘要策略，`--harness-summary-mid-units` 为一次回复中的五档软目标。

阶段 A 独立验收结果：新组合纯规则、运行时和恢复用例 41 passed；模块边界/提交适配、配置、Builder 和压缩契约 64 passed；直接受影响的旧路径 11 passed；默认入口与显式配置对照 26 passed。未运行真实模型、benchmark 或服务器实验。

固定 FakeProvider 的请求结构已由断言验证：

```text
普通请求 1：root / 原始任务 / 环境 / 执行状态
普通请求 2：完整请求 1 前缀 / assistant(read-1) / tool(read-1) / 必要状态
摘要请求：完整请求 2 / harness 指令（单次 direct 或 tier+summary）
压缩后请求：root / 原始任务 / 已消费用户增补 / summary /
            保留完整组 / 未发送 assistant(read-2)+tool(read-2) / 环境、笔记、当前状态
```

两种生成模式均只发一次摘要请求；mid=128、选择 low 的回执超出软档位仍可发布。无 `PATCHLOOP_MEMORY_*` 发布、MemoryManager 或旧记忆检索。连续摘要及中间本地合并保留此前摘要、当前 TODO 和有效笔记。取消、lease 丢失阻止发布；压缩期间新输入在执行边界消费一次。

恢复注入点为 intent、request registered、response committed、accepted、epoch before/after。每个场景总共只有 3 次普通请求和 1 次摘要调用，累计 input=400/output=80（固定模拟 usage）；工具结果仅提交两次。源、receipt、plan hash、notes、tools、候选和预算七类篡改均被拒绝，内存与数据库保持旧 epoch。

### TASK-07 实施前冻结的行为版本

新增 `todo_policy=adaptive_v1` 和 `PATCHLOOP_LAYERED_TODO_V2` 提示词版本，仅由新建工厂为新组合启用；历史任务缺省为 `legacy_v1`。权限和审批继续沿用原网关。无计划时只允许可确定为单文件的局部修改及该范围的测试；累计多文件或无法确定修改范围的操作仍要求计划。复杂任务提示先建计划。

局部纠错限定为白名单内的结构化参数、路径、编辑匹配和 revision 失败：类别为 input/precondition、阶段为 arguments/precondition，且副作用确定性不为 unknown。包含文件预检已调用但确认没有修改的失败；不据自由文本解除重规划要求。验证失败、其他后端失败、不明确副作用或权限/文件前提冲突仍要求重规划。旧 Policy 版本和旧任务提示词保持原语义。TODO 成功回执保留稳定 ID、状态、revision/ref；完整说明已经在调用参数中时不再回显。执行状态只在真实变更且未被成功回执充分表达时追加，压缩后重建。

TASK-07 独立验收：TODO 工具、Builder 和失败恢复 39 passed；包含 legacy 对照、单文件直接修改、多文件计划门槛、权限拒绝、revision 冲突修正、状态去重及压缩后恢复。端到端流程覆盖路径纠错、测试失败、未重规划写入被拒绝、建计划后修复和测试通过。文件 Effect 预检也使用相同结构化失败分类。

### TASK-08 展示版本

新增 `task_notes_policy=on_demand_v1`，新建工厂启用，历史任务缺省 `legacy_v1`。保留存储中的 `supported`，模型展示映射为 `source_referenced`（有来源引用），不代表语义验证。笔记类型可省略；压缩后恢复小预算内的短笔记，其他笔记给有界索引和分页入口。普通轮次不重复正文；相关写入及笔记读取/恢复边界检查依赖，已展示的失效内容给短通知。

TASK-08 独立验收：笔记单测及依赖检查端到端用例 9 passed，崩溃恢复新增用例 1 passed。100 条长笔记的上下文开销受 10% 笔记预算约束，通过 `read_history(ref="notes:current")` 分页发现完整引用；短笔记按活动 TODO 关联、版本和时间排序。模型展示与存储分离，旧 `supported` 正文和旧 note revision 仍可回读。已经可见的工具调用不会重复发布正文；失效或归档只追加简短通知。

最终集成验收：

- `test_layered_harness_compaction.py`、`test_layered_harness_runtime.py` 及 `test_context_recovery.py` 的新组合用例：47 passed、17 deselected，覆盖新产品 Policy 下的直接/软目标压缩、六个恢复边界和配置不可变性。
- `test_prefix_cli.py`、Session sandbox 配置用例、Effect preparation、tool contracts、历史分页及 runtime module contracts/boundaries：80 项通过。修正了旧压缩回归用例的工具工厂 mock 参数后，该用例独立复验通过。
- TODO/Builder/失败恢复：39 passed。Task Notes 及恢复：10 项通过。测试运行使用仓库内独立临时目录，未运行全量测试、真实模型、benchmark 或服务器实验。
- 本次集中修改的 25 个实现/测试文件 Ruff 通过；18 个相关源文件定向 mypy 通过。较宽 mypy 检查仍报告 6 处既有错误：`persistence.py` 的 evidence catalog 返回类型、reduction 事务参数类型及 request purpose 类型；`runtime.py` 的 retrieval completion review 事件类型和可空 feedback。未改动这些既有模块行为。
- README 已更新新默认、显式旧 baseline、压缩参数、TODO Policy 及笔记分页用法。未创建 Git 提交，保留用户原有工作区修改。

## 8. 交付复查修复：按需读回笔记的失效通知（2026-10-15）

**问题与复现**：复查确认一个 P2 缺口。ContextBuilder 只识别 `write_task_note` 的可见版本，没有登记 `read_history(ref="note:…:revision")` 读回的正文。某条低版本笔记原先因索引预算未被发布，模型随后按需读取；依赖变化后该笔记修订为 `needs_recheck`，但较多高版本笔记排在前面，其提醒仍按可选索引被省略。确定性复现中旧正文继续留在上下文，任务继续且没有对应失效提醒。此前通过的 94 项定向复查未覆盖这一组合，不能据此认为 TASK-08 已完全验收。

### TASK-08-R1：登记读取曝光并优先发布失效通知

**Goal**：凡笔记内容已实际进入模型上下文，其后续修订、失效或归档都不能因普通索引预算而静默漏报。

**Files / Symbols**：`src/patchloop/context/builder.py::ContextBuilder.build/build_checkpoint` 及笔记可见性辅助函数；`tests/unit/test_task_notes.py`；`tests/integration/test_context_recovery.py`。

**Changes**：

1. 仅在 `on_demand_v1` 下，从当前消息中的配对 `read_history` 调用与成功回执提取笔记版本。返回的 ref 必须与调用一致，页类型必须为 `note_revision`，且正文非空；分页未结束也算内容已曝光，不表示全文已读或语义已验证。失败、空页、无配对结果、损坏或被展示层截断的回执和 `notes:current` 索引不登记。
2. 合并到既有 `exposed_note_revisions`，不让旧历史版本覆盖已登记的新版本；与当前笔记版本分开判断，不能因为读过旧版就声称最新版已经可见。只读取成功回执，不从模型参数推断读取成功，不重新执行工具。
3. 已曝光笔记的变更通知排在可选正文和索引之前。通知仍受整体输入预算约束，确实放不下时沿用本地合并/停止路径，不通过省略通知继续。已通知版本不重复追加。
4. 沿用现有 checkpoint 原子提交及恢复：提交前失败可由已提交工具消息重建曝光，提交后直接恢复版本。新 epoch 仅从实际保留的消息重建读取曝光；已经移出上下文的旧读取不形成永久失效清单。legacy 笔记策略、工具回执、摘要生成和账本保持原语义。

**Tests / Done When**：覆盖完整页及非首个分页、有效回执与失败/错配/空页/索引的区别、拥挤索引下失效与归档通知、通知去重、重建 epoch、发布事务前后中断恢复。仅运行新增与直接受影响的笔记/Builder 用例；不重跑已通过且无关的默认入口、TODO、模型调用或压缩恢复矩阵，不运行真实模型或 benchmark。

**状态**：已修复，定向回归通过。复现用例在修复前有 8 项失败；修复后新增回归 18 项通过（16 项单元测试、2 项提交边界恢复测试），直接受影响的既有回归 6 项通过，共 24 项。覆盖通知空间不足时返回 `rebase`，而不是静默漏报并继续；恢复测试确认工具读取不重复执行、通知只发布一次。未重跑无关的既有测试，未调用真实模型或服务器实验。

验证命令（PowerShell，仓库根目录执行；临时目录验证后已清理）：

```powershell
$env:UV_CACHE_DIR = Join-Path (Get-Location) '.pytest_tmp/uv-cache-notes-fix'
uv run --offline --frozen pytest tests/unit/test_task_notes.py tests/integration/test_context_recovery.py -k 'on_demand_read or on_demand_invalid_read' --basetemp .pytest_tmp/notes-exposure-final -p no:cacheprovider

$cases = @(
    'tests/unit/test_task_notes.py::test_on_demand_index_is_bounded_and_unchanged_bodies_are_not_republished'
    'tests/unit/test_task_notes.py::test_on_demand_short_related_note_and_invalidation_notice'
    'tests/unit/test_task_notes.py::test_archived_note_publishes_notice_only_when_old_revision_was_exposed'
    'tests/unit/test_context_builder.py::test_note_revision_visible_in_tool_group_is_not_republished'
    'tests/unit/test_context_builder.py::test_unchanged_state_is_not_republished_when_note_changes'
    'tests/e2e/test_layered_context_runtime.py::test_on_demand_notes_check_dependencies_at_changes_and_read_boundaries'
)
uv run --offline --frozen pytest @cases --basetemp .pytest_tmp/notes-exposure-related -p no:cacheprovider
uv run --offline --frozen ruff check src/patchloop/context/builder.py tests/unit/test_task_notes.py tests/integration/test_context_recovery.py
uv run --offline --frozen mypy --follow-imports=silent src/patchloop/context/builder.py
```

Ruff 检查通过，修改源文件的定向 mypy 通过；本次未修改事务或存储结构，也未新增独立曝光账本。上节既有较宽 mypy 的 6 处问题不属于本次修复范围。
