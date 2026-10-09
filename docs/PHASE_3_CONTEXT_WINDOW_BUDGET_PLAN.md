# P3-04 实验前置开发：长度预算分离与压缩后运行空间

日期：2026-10-08。状态：TASK-01～06 的离线实现与相关验收完成；真实 profile 启用仍受第 6 节 B-01 阻塞。

开发验收记录：已接入显式 `separated_v2`、冻结预算与请求估算器版本、近期完整交互分区、继承生成额度、净缩短和完整发布准入、事务内复核、恢复兼容、配置准备器与统计。相关单元、Runtime/Provider mock 集成、恢复及端到端测试通过；Ruff 与改动模块的 mypy 检查通过。未运行全量评测、真实模型调用或服务器实验。

三条可审计 mock trace、对应回执数据库及验收摘要保存在本地 [离线验收产物](../.patchloop/context-window-v2-validation/summary.json)：长 thought 后两次发布超限、第三次成功并继续普通任务；回放超过 W 后未发送即停止；三次失败后重启零新增调用。当前配置声明最大输出仍为 8,192，65,536 目标保持待验收，未修改 `providers.toml`。

本文落实讨论确定的方案：分离模型容量、输入窗口、生成额度和摘要发布长度；选档及摘要继承宽裕的 client 生成额度；保留近期完整交互；每次发送校验实际请求；压缩后检查整个上下文能否继续工作。

关联：[三档压缩方案](PHASE_3_TIERED_COMPACTION_PLAN.md)、[压缩保真方案](PHASE_3_COMPACTION_FIDELITY_PLAN.md)、[第三阶段计划](PHASE_3_DEVELOPMENT_PLAN.md)。本文在显式启用的新预算版本中替代旧方案的窗口计算、分阶段生成额度、近期保留和发布容量规则。证据校验、权限、费用账本和有限尝试协议继续沿用。已有实验结论及未提交实现不重写。

## 1. Goal

使一次长度失败能够明确归因于输入窗口、模型容量、生成截断、摘要发布超限或压缩后空间不足，避免通过修改一个 `max_tokens` 同时改变多种不相关的行为。

新策略的目标行为：

1. 普通任务、选档和摘要默认使用同一冻结 client 的生成上限；新实验配置目标为 **65,536 API output tokens**，不按摘要档位缩小生成额度。
2. 普通输入达到触发线后，先压缩再发送；工具结果和本轮新增用户消息都计入完整请求。
3. 摘要只处理选中的旧历史；近期完整交互原样保留，执行状态和笔记保持独立权威。
4. 一次选档、最多三次摘要尝试，每次追加后的请求重新准入；没有可用空间时提前停止。
5. 摘要通过结构、证据和长度验收后，完整下一轮请求仍须留有运行余量，才原子发布新 epoch。

### 1.1 已确认的实现起点

| 当前事实 | 代码位置 | 本轮处理 |
| --- | --- | --- |
| `single_window_tokens` 是上下文预算加固定 32,768，注释包含输出与指令预留 | `providers/contracts.py::single_window_tokens`、`domain.py::TaskBudget` | 新策略明确输入窗口含义；旧会话保持旧语义 |
| `admit_context` 对 single window 比较输入、输出、安全余量之和 | `providers/context_budget.py::admit_context` | 新策略把输入上限与模型容量检查分开 |
| 前缀预算会裁小输出额度，并把选档和三次生成上限求和后校验 | `prompt_cache/coordinator.py::compute_prefix_budget` | 新策略取消这两项耦合，不再把所有生成预算当成必然回放的输入 |
| 选档额度为 2,048，三次摘要额度为 4,096/8,192/8,192 | `compaction_config.py::tiered_experiment_profile` | 新配置继承 client G；旧配置可读取、可复现 |
| 候选响应和 continuation 已按原文追加，准入已包含 continuation 估算 | `context/tiered.py::accept_response`、`providers/continuation.py::estimate_continuation_tokens` | 扩展已有路径，不另建 thought 回放机制 |
| 发布布局主要保留 root 和历史用户输入，未默认保留最近工具交互 | `runtime.py::_compact_tiered_window` | 增加确定性的近期分区 |
| 摘要发布已有完整 request admission，尚无本方案的净缩短与发布后余量要求 | `context/tiered.py::publish_candidate` | 在预检与发布中共用新的验收 |
| 当前仓库 Provider profile 声明 M=128,000、最大输出及默认生成均为 8,192 | `providers.toml` | 这是本地声明，不是已核实的官方或代理能力；不直接改成虚构能力 |

### 1.2 参考依据与边界

已阅读本地 `D:/codes/git/deepseek-harness`，commit `5badb15009`：

- `packages/compaction/compaction-basic/src/config.ts::resolveCompactSpec`：触发线同时考虑比例、普通输出预留与 headroom。
- `packages/compaction/compaction-basic/src/region.ts::selectCompactableRange`：保留近期消息，避免拆开工具配对；发布摘要必须严格短于被替换区域。
- `packages/compaction/compaction-basic/src/index.ts::compactIfNeeded`：压缩后重新测量整个有效上下文。
- `packages/llm/llm-deepseek/src/serialize.ts::assistant`：历史 reasoning 会转成 thinking 回传。

借鉴这些边界和检查点，不复制其 256,000 普通输出默认值、65,536 摘要默认值的绑定方式，也不复制其自动压缩失败后继续普通请求的行为。65,536 是本项目本轮选择的生成目标，不是从另一客户端推导出的本项目端点能力。

本轮不开发跨 session memory、语义审核者、自动升档、自动扩大 M/W、分段摘要、新的 Provider 或独立摘要模型路由；不启动 benchmark、真实调用或服务器实验。

## 2. Design

### 2.1 版本、参数与单位

新增 `TaskExecutionConfig.context_budget_policy`，取值 `legacy_v1 | separated_v2`，缺省为 `legacy_v1`。`separated_v2` 仅允许 `append_only + layered_v1 + tiered_summary_v1`；新实验 profile 显式选择它。本文的所有新公式只适用于 v2。

| 符号 / 配置 | 确定语义与初始值 |
| --- | --- |
| M | 冻结 ProviderBinding 的 `capabilities.context_window_tokens`，输入与输出总容量 |
| G | `generation.max_output_tokens`，新实验目标 65,536；所有普通、选档、摘要请求继承此值 |
| C | v2 下 `TaskBudget.max_context_tokens` 表示压缩触发线；新实验起始建议 32,000，旧版本字段含义保持不变 |
| H | `ceil(C / 4)`，增长余量；是预留，不是对一轮新增长度的硬保证 |
| B | 普通请求输入预算，`C + H` |
| D | 复用 `dialogue_reserve_local_units`，用于压缩对话追加增长，起始保留 16,384，可在新实验锁中显式调大 |
| P | 新增 `compression_instruction_reserve_units`，初始 4,096；为指令、反馈及来源包装增长预留的规划空间 |
| W | 压缩调用最大输入预算，`B + D + P`；只约束发送内容 |
| S | 本轮复用 `context_safety_units(binding)`，其值随 binding 冻结；不得又从 B/W 中重复扣除 |
| L | 压缩后完整输入目标，`C - H`；与触发线之间至少留出 H |
| Q | 选中档位的发布上限；保留 1,024/2,048/4,096 本地发布 units，扩大档位需要新的实验配置 |

输入 I、C/H/B/D/P/W/L 使用统一请求估算器的本地估算 units；M/G 是 Provider token 能力与额度，I 与 M 的比较是带安全余量的近似准入。Q 沿用 `measure_summary` 的发布估算规则。禁止把 Q 当作 API output tokens，或未经明确投影就与另一种计量相加。

公式为：

$$
H=\lceil C/4\rceil,\quad B=C+H,\quad W=B+D+P,\quad L=C-H
$$

每次请求满足：

$$
I\leq B\ \text{（普通请求）},\qquad I\leq W\ \text{（压缩请求）},\qquad I+G+S\leq M
$$

启动时校验正整数、`L > 0`、`G <= capabilities.max_output_tokens`、`W + G + S <= M`。不成立则给出配置错误，不悄悄缩小 G、C 或扩大 M。M 更大时，C 可以仍然很小；配置 M 不意味着每次发送满 M。

**算例仅验证公式，不证明端点能力**：若 M=128,000，C=32,000，G=65,536，D=16,384，P=4,096，则 H=8,000，B=40,000，W=60,480，L=24,000，现有函数给出 S=1,280，总预留为 127,296，数学上能放下。当前 profile 的能力输出上限仍是 8,192，因此这个算例尚不能直接用于真实请求。

D/P 是经验规划值。引用历史的 JSON 转义、重复元数据、必要 continuation 或失败草稿可能超过预留；不截断来源来凑数，最终按完整请求准入。D=16,384 不保证回放长 thought 后还能完成三次尝试。后续可以在已验证的更大 M 内显式提高 D，保持 G 和 Q 不变以分析原因。

### 2.2 生成额度与费用

v2 的 `TieredCompactionConfig` 增加 `generation_policy="inherit_client_v1"`。旧 `selection_max_output_tokens`、`summary_output_token_limits` 仅用于旧配置；v2 禁止携带它们，防止两个来源相互覆盖。旧数据通过判别分支读取，不自动迁移正在执行的 intent。

G=65,536 是生成上限，不要求模型填满。Prompt 继续要求简洁 JSON 和遵守 Q。本轮所有阶段固定 G，不采用逐次抬高额度，也不按剩余上下文静默压低 G。

现阶段“另一个 client”仍是同一冻结 binding 下的独立压缩会话，复用 Gateway、连接、回执和账本。未来引入不同摘要模型时才能拥有不同 binding/G/M，不在本轮预留一套未实现路由。

每次发送继续执行原有任务费用、累计 token、时间和 Provider 预算预留；不得为更大 G 绕过预算或提高用户授权的费用上限。预算不足应与上下文不足分开报告。能力配置、生成配置、任务累计输出预算是三个不同约束。

现有 `bounded_v1` 的专用 finalization 收尾额度仍沿用 `_final_output_reserve`（最多 8,192），属于资源收尾协议，不是普通工作步骤或摘要生成。本轮不重设计该协议：普通工作步骤固定 G，并保留既有收尾预算；剩余预算不足以预留 G 时，走已有显式收尾/停止分支，不能悄悄把普通工作请求的 G 缩小。压缩失败直接停止，不能以收尾调用绕过三次上限或继续执行任务。

### 2.3 正常运行与压缩状态机

```text
保存用户输入 / 完整响应 / 工具结果
→ 对尚未发布的超长工具结果执行现有有界展示
→ 组装本轮完整任务请求并计量
→ I < C 且普通准入通过：正常调用
→ I >= C 或容量准入失败：进入压缩
→ 冻结来源、近期区段、状态/笔记、目标布局与预算
→ 计算可用档位；无档位则停止
→ 选档一次
→ 生成摘要；验证结构/证据/发布长度/完整目标请求
→ 可修复失败：追加原始响应与定量反馈，再次准入
→ 最多三次摘要尝试；不可修复失败立即停止
→ 合格：事务内再次检查冻结条件，原子发布 epoch
→ 组装任务请求，重新执行普通准入后继续工作
```

只在完整工具批次收齐、协议边界闭合后压缩；不把仍待执行的工具调用移走。已有只为状态陈旧而进行的本地 rebase 保持其职责，不应重新使用旧 95%/旧 D 扣减公式触发 LLM 压缩。

H 不限制模型响应接收。即使新增内容令 I 超过 B，也先持久保存，然后尝试对完整压缩请求准入；放不下则有界停止。已有传输字节限制、超时和取消仍有效。

### 2.4 历史、thought 与缓存

普通请求和压缩修复都通过现有 adapter/ContinuationCodec 决定实际回放字段，不另设全局“删 thought”开关。Native reasoning 不得变成普通正文，不为通过协议校验伪造空 reasoning。

压缩旧历史继续使用引用数据和 `tools=()`，不改造成可执行的原始工具会话。分区前的普通历史若包含 reasoning，来源投影按既有可审计规则处理；必须说明哪些内容进入来源，不能声称引用摘要请求与原任务调用共享完整前缀。选档到修复的压缩会话则持续追加，校验 adapter 编码后的前缀不变。

先保存响应，再校验；已发送压缩对话的原文、角色、来源、顺序和 continuation 不回写。发布的 checkpoint 只包含证据校验及渲染后的摘要，不包含新生成的 thought、选档过程或失败草稿。缓存命中仅记录 Provider 实际报告，不由前缀相等推导为命中。

## 3. Implementation Tasks

### TASK-01：统一 v2 预算与共享准入

**Goal**：输入窗口与生成额度分离，所有相关入口使用同一冻结预算解释。

**Files / Symbols**：

- `src/patchloop/domain.py::TaskBudget/TaskExecutionConfig`
- `src/patchloop/providers/contracts.py::single_window_tokens/validate_context_window`
- `src/patchloop/providers/context_budget.py::ContextAdmission/admit_context`
- `src/patchloop/prompt_cache/coordinator.py::PrefixBudget/compute_prefix_budget`
- `src/patchloop/context/builder.py::ContextBuilder`
- `src/patchloop/compaction_config.py::TieredCompactionConfig`

**Changes**：

1. 增加版本选择，在现有 `context_budget.py` 扩展纯预算计算与不可变 `WindowBudgetSnapshot`，保存 policy、估算器版本、M/G/C/H/B/D/P/W/S/L、binding 指纹和摘要档位配置 hash。不建立第二个 Context Builder。
2. 新准入参数命名为 `request_input_limit`，只比较 I；保留旧 `single_window_limit` 供旧分支使用，禁止两个参数同时传入。新 `ContextAdmission` 记录全部失败约束列表，并保留一个稳定的主要失败原因供旧消费者读取。
3. v2 的 `PrefixBudget.ordinary_limit=B`、`soft_limit=C`；LLM 压缩触发不再扣 D 或取旧 95% 线。新分支不裁小 G，不求和四次生成上限来判定输入空间。
4. Builder 的局部层容量检查仍可使用现有 estimator；最终含 tools/schema/continuation 的请求必须走共享准入。同一预算不得在 Builder、Runtime 和 Gateway 重复扣 S。
5. v2 启动校验必须使用 binding 后才能完成；无 binding 的纯 mock 使用显式 fixture budget。调整 CLI/实验参数解释：v2 的 `max_context_tokens` 是 C，在状态输出和实验锁中同时展示 B/W/G。
6. `G <= ProviderCapabilities.max_output_tokens` 的现有 Gateway 检查保留；大 G 不能从固定 single window 的剩余量反向推导。

**Tests / Done When**：扩展 `tests/unit/test_context_window_policy.py`、`test_context_admission.py`、`test_provider_contracts.py`、`test_prompt_prefix_stability.py` 中相关用例。覆盖阈值相等、I 等于/超过 B/W、I+G+S 等于/超过 M、增加 G 不改变 W 但可能使配置无效、旧序列化不变、新旧参数冲突，以及中文/转义/tools/schema/continuation 的计量。不要把公式逐行复制进测试，应断言真实请求是否能发和限制原因。

### TASK-02：完整请求计量、生成继承与普通触发

**Depends on**：TASK-01。

**Goal**：确保新用户消息、工具结果、状态与 thought 都在发送前计入，选档和摘要不再被小额度截断。

**Files / Symbols**：

- `src/patchloop/runtime.py`：`_ordinary_output_limit/_request_model/_layered_token_reservation`、普通请求组装、`_compact_tiered_window`
- `src/patchloop/providers/context_budget.py::projection_units`
- `src/patchloop/providers/continuation.py::estimate_continuation_tokens`
- `src/patchloop/providers/chat.py`、`responses.py`、`gateway.py`
- `src/patchloop/context/tiered.py::prepare_request`
- `src/patchloop/context/tool_batch.py::bound_tool_batch`

**Changes**：

1. 在本轮新增消息、完整工具批次、状态/笔记以及 tools/schema 组装后进行触发检查；发送前再检查精确的已冻结请求对象。触发与实际发送必须共享其 fingerprint，期间有变化则重建普通请求，不发送旧测量对应之外的数据。
2. 扩展现有投影，使 adapter 真正会回放的 continuation 有且只有一次计费估算，特别检查 Responses items 与可见 content 的重叠。支持字段不能精确 token 化时使用带版本的保守估算，不把 JSON 字节长度等同于 API token 数；无需新增 tokenizer 服务。
3. v2 普通、选档、三次摘要 request 的 `max_output_tokens` 均解析为冻结 G；请求回执保存显式解析结果。去掉 `_ordinary_output_limit` 对固定窗口剩余额度及普通工作剩余累计额度的静默 `min` 裁剪；预算不足交给显式收尾/停止。专用 finalization 保持第 2.2 节的边界，并在诊断中标明它的独立用途。任务累计输出/费用限制仍独立执行。
4. 沿用工具结果原始保存、有界展示与历史回读；不改写已经发送的工具内容，不新增通用磁盘 spill 子系统。最小展示仍超限时产生可诊断停止。
5. I 达 C 或模型容量不足，先压缩；I 超 B 本身不阻止尝试压缩，但压缩请求必须满足 W/M。Provider 真实超窗不自动重发，本轮保存事件后停止。

**Tests / Done When**：扩展 `tests/unit/test_provider_chat.py`、`test_provider_responses.py`、`test_context_admission.py`、`test_tiered_compaction.py` 和 `tests/e2e/test_layered_context_runtime.py` 的相关 mock 场景。必须复现“检查后新增长用户消息”“工具结果令窗口跨 C”“reasoning 很长而正文很短”，断言最终请求不会漏检；校验四次压缩逻辑调用的 G 相同，Q 不随 G 改变。

### TASK-03：冻结旧历史与近期完整交互分区

**Depends on**：TASK-01。

**Goal**：降低对摘要的依赖，保留最近可直接用于下一步的原始证据，同时保持来源与工具协议完整。

**Files / Symbols**：

- `src/patchloop/runtime.py::_compact_tiered_window/_tiered_source_history`
- `src/patchloop/context/compaction.py::history_records/project_history_records`
- `src/patchloop/context/summary_evidence.py::freeze_sources/source_records`
- `src/patchloop/context/models.py::TieredCompactionState/ContextCompactionIntent`
- `src/patchloop/context/tiered.py::publication_capacity/publish_candidate`

**Changes**：

1. 在现有历史分组函数旁增加纯分区函数，按稳定消息身份分成 root/必须保留的用户约束、待摘要旧历史、近期原文尾部、程序重建层。完整覆盖原有效消息；旧状态/笔记展示块可由程序当前版本替代，原文仍在 Raw History。
2. 近期尾部以完整交互组为单位：assistant 的全部 tool calls 与各自结果作为一个组，保留原顺序及 continuation。不得在并行工具批次中间切分。最新用户输入不能被其前面的旧摘要覆盖。
3. 初始近期软预算为 `min(8192, floor(0.20 * L))`。从最新完整交互向前保留连续后缀，达到软预算便停止；至少保留最近一个完整交互组。若单组超过软预算仍整体保留，只要最终布局还能容纳至少 small 档；否则 `compaction_retained_tail_unfit`，禁止剪掉 thought、半个工具组或返回空工具结果以适配。
4. 布局预算不足时，选档前可逐个移除最旧的可选尾部组并移入待摘要区，直至只剩最小近期组；不能丢弃内容。必须保留的用户约束仍按现有规则保留，与尾部重叠按身份去重。布局冻结后不再选择、删除或移动这些内容。
5. 发布顺序固定为 root → 新摘要槽位 → 保留交互（保持原相对顺序）→ 当前状态/笔记/环境层。在一次 epoch 切换中重建 publication 的索引、revision、hash；不再简单把摘要 append 到全部近期消息之后。
6. 选档来源只提供待摘要区正文；已在下一轮原样保留的近期内容提供 refs/范围和保留说明，不重复灌入完整正文。证据目录应明确 `summarized`、`retained_verbatim`、`independent_layer`，所有 ref 继续可回读。旧摘要及其引用链保留已有保真规则，不把旧摘要升级成原始证据。
7. intent 冻结旧/近期范围、消息与 continuation digest、历史 cursor、目标槽位、状态/笔记/权限版本和预算 snapshot。新用户输入、TODO/notes 修改等冲突沿用已有停止与恢复规则，不在半轮修复中替换来源。

**Tests / Done When**：复用 `tests/unit/test_context_admission.py` 的历史配对 fixture，扩展 `test_context_builder.py`、`test_compaction_fidelity.py` 以及 `tests/integration/test_compaction_fidelity_runtime.py`。覆盖并行工具配对、超大单组、尾部收缩无丢失、用户后续纠正时序、近期 refs 可回读，以及第二次压缩不会遗漏上次保留的尾部。

### TASK-04：可用档位、三次验收与完整发布预检

**Depends on**：TASK-02、TASK-03。

**Goal**：一次冻结布局贯穿选档、修复与发布，发布长度和可继续运行空间分别验收。

**Files / Symbols**：

- `src/patchloop/context/tiered.py::publication_capacity/prepare_request/accept_response/accept_truncation/publish_candidate`
- `src/patchloop/context/compaction.py::measure_summary/check_publication`
- `src/patchloop/runtime.py::_compact_tiered_window`

**Changes**：

1. `publication_capacity` 在冻结摘要槽位、tools/schema、近期尾部和独立层上逐档判断，要求完整档位满足 L、B 和普通调用的 M/G/S。Q 到请求增量复用当前 `summary_guard_increment`（当前为 Q+128）的明确投影上界，给出包含中文、转义和 context block 包装的边界用例；不得把旧文档的 3Q+128 bytes guard 叙述写回实现。若调整编码使现有上界失效，集中修正该 helper 并版本化。实际候选继续重测。
2. 不直接向模型提供 Q=L-baseline 的临时档位；只提供完整 small/medium/large 档。最小档也放不下时，在调用模型前停止。完整区段已没有可缩短的旧历史时停止，不进行空摘要调用。
3. 每次选档/摘要发送前依次验证来源和前缀、完整 I/W、I+G+S/M、费用/时间/累计 token；任一失败不得发送。P/D 不另设局部硬截断，压缩消息的实际总 I 是最终依据。
4. 一次选档，最多三次摘要尝试。选档失败/截断、模型 `insufficient_capacity`、来源变化、无法安全 continuation、费用或请求空间不足均立即停止。选档成功后冻结档位，不自动升档。
5. 摘要尝试按已发送逻辑请求计数，重启不重置。完整响应原样追加后再验收：结构 → 现有证据校验 → 渲染并测量 Q → 与被替换区严格比较 → 组装完整下一轮请求并验收 L/B/M。结构及证据可修复问题、摘要超限或净缩短不足可在剩余次数内反馈修复。
6. 净缩短比较使用同一请求估算器：比较原有效消息中被摘要替换部分与新摘要槽位增量，不把引用历史外壳或将保留的近期区段计入被替换大小。必须严格小于；完整下一轮 I 必须不超过 L。正常预测范围内 Q 合格而 L 不合格应视为容量预检不一致，记录 `tiered_publication_mismatch` 并停止，不能靠额外随机摘要掩盖。
7. 超限反馈由程序生成实际发布长度、上限、差值、缩减百分比；错误种类明确为“摘要超限”“生成截断”等。返回 `length/max_tokens` 时部分 JSON 不可发布；延用现有 `accept_truncation`：保存失败证据，仅追加程序反馈，不伪造完整 assistant。选档截断立即停止；摘要截断计入三次，可在有空间且有预算时继续相同 G。
8. 保持摘要简洁和语言冻结为 zh-CN，字段名/符号/路径不翻译。不得要求模型自行精确计数。对 evidence profile 更新版本化模板，其他协议保持兼容。
9. 发布前再验证 refs/渲染 hash/权限与状态 snapshot、完整 admission；成功后才原子切换 epoch。失败不覆盖旧窗口。成功后普通请求仍走 TASK-02 的最终检查，避免新到用户消息绕过判断。

**Tests / Done When**：扩展 `tests/unit/test_tiered_compaction.py`、`test_compaction_fidelity.py`；集成复用 `test_tiered_compaction_recovery.py` 和 `test_compaction_fidelity_runtime.py`。必须覆盖：Q 合格但完整请求不合格、包装后超限、thought 占用修复输入、前两次超限第三次成功、第三次失败后无第四次、截断不是摘要超限、已发送前缀不变、成功摘要一次发布和随后至少一个正常任务步骤。

### TASK-05：持久化、兼容与可解释停止

**Depends on**：TASK-04。

**Goal**：新旧会话可识别，恢复不会改变预算或重复计费，失败能定位到具体约束。

**Files / Symbols**：

- `src/patchloop/context/models.py`
- `src/patchloop/persistence.py`、`persistence_contracts.py`
- `src/patchloop/runtime.py` 的 intent、checkpoint、回执恢复路径
- `src/patchloop/providers/gateway.py`、`continuation.py`

**Changes**：

1. 新字段只在 v2 序列化；缺失版本按 legacy 解释，旧 intent、fixture hash 和请求 fingerprint 不因默认补字段改变。v2 intent 持久保存解析后的 G 和全部预算，不从重启后可能变化的 providers.toml 重算。
2. 禁止在进行中的 legacy intent 上原地切换 v2。启用新版本必须启动新任务/明确的新实验 case；既有任务继续冻结配置。无关旧策略不重构。
3. 沿用 Gateway/回执/账本，已结算响应先恢复验收，不重发；sent-but-unknown 保持原不确定状态处理，不当作尚未发送。自动 transport retries 仍为 0，不叠加 DeepSeek Harness 式 overflow 恢复。
4. 新停止原因至少区分：`context_budget_configuration_invalid`、`compaction_retained_tail_unfit`、`compaction_no_reducible_history`、`tiered_dialogue_overflow`、`tiered_generation_truncated`、`tiered_no_available_tier`、`tiered_publication_mismatch`、`tiered_attempts_exhausted`。已存在的容量不足、证据失败、来源冲突和费用原因复用原码。
5. 停止事件保存阶段、I/G/M/B/W/S/L、selected Q、失败约束列表、剩余尝试和 receipt refs；用户摘要说明“需要调哪个预算/为何停止”，不输出完整 thought 或密钥。
6. 保持任务安全停止可审计，不把压缩失败降级为普通调用继续运行，也不在下一步自动创建新 intent 重置三次上限。

**Tests / Done When**：在现有恢复测试里覆盖选档后、响应已落库未验收、accepted 未发布、发布事务边界四个崩溃点；改动重启时的 profile 不改变冻结 G/W；旧 checkpoint 可以读取且旧分支行为不变。相关测试通过后不重复扩大测试范围。

### TASK-06：实验 profile、统计与后续验收入口

**Depends on**：TASK-05。

**Goal**：让后续实验能独立观察生成额度、档位、回放增长与压缩效果，不把能力配置错误算成模型失败。

**Files / Symbols**：

- `src/patchloop/compaction_config.py::tiered_experiment_profile`
- `benchmarks/tiered_compaction_experiment.py`
- `benchmarks/prepare_post_stability_experiment.py`、`post_stability_common.py`
- `benchmarks/compaction_statistics.py`
- `providers.toml`、README 的相关配置说明（开发时只改相关片段）

**Changes**：

1. 新增独立实验 profile 名称，例如 `tiers-1024-2048-4096-evidence-window-v2`，冻结预算版本、档位、G、D/P、近期保留算法版本、模板与 estimator hash；不得改变旧实验名称下的参数。旧结果继续可解释。
2. 新 profile 的生成目标为 65,536。配置准备器检查实际 binding 能力，低于目标时明确失败，不静默回落为 8,192。真实端点尚未核实前只生成待验收配置/报告，不覆盖当前可用 profile。不能根据模型名字直接推断能力。
3. 统计延用逻辑 request_id/intent_id 去重，保留已有“选档次数、摘要调用次数、选档后有发布超限的 cycle 数”。新增：实际选档成功数、各次 I 与 continuation 估算增量、生成截断数、因 W/M 拒绝未发送数、尾部大小、旧区段与摘要大小、发布前后总 I、距离 C 的余量、发布后第一个普通请求是否成功。
4. 同时记录 requested G、Provider 实际 output/reasoning usage（未报告则 null）、真实 cache hit/miss、实际费用与耗时。禁止以 G 代替实际输出量，以正文长度反推隐藏 thought 数量，或把没有候选测量的调用归为长度成功。
5. 第一轮真实复验应固定 Q/C/D，先观察提高 G 后生成截断是否减少、对话增长是否成为新瓶颈。若主要因 thought 回放超窗，下一实验仅提高 D（且满足 M），不能同轮同时扩大档位并归因于 G。语义审核仍单列，不纳入结构校验通过率。

**Tests / Done When**：扩展 `tests/unit/test_compaction_statistics.py`、`test_compaction_fidelity_experiment.py` 和 `tests/integration/test_tiered_compaction_diagnostics.py`。用已有 mock traces 验证重复回放不重复计数、未发送不计模型尝试、截断与发布超限分开、未知 usage 保持未知。

## 4. Execution Order

```text
TASK-01
→ TASK-02、TASK-03（可独立实现，统一后进入下一步）
→ TASK-04
→ TASK-05
→ TASK-06
```

所有任务以现有未提交实现为起点，不回滚保真校验或统计模块。开发者先检查工作区差异，限制修改范围。

## 5. Final Verification

### 5.1 离线验收

按 Task 运行直接相关测试；全套完成后只补尚未覆盖的集成路径，不重复已通过且未受后续修改影响的用例。以下为相关测试文件清单式命令，可分 Task 选取：

```powershell
uv run --frozen pytest tests/unit/test_context_window_policy.py tests/unit/test_context_admission.py tests/unit/test_context_builder.py tests/unit/test_tiered_compaction.py tests/unit/test_compaction_fidelity.py
uv run --frozen pytest tests/integration/test_tiered_compaction_recovery.py tests/integration/test_compaction_fidelity_runtime.py tests/integration/test_tiered_compaction_diagnostics.py
uv run --frozen pytest tests/unit/test_compaction_statistics.py tests/unit/test_compaction_fidelity_experiment.py
```

Provider 编码与旧配置兼容改动按 TASK-01/02 增补对应文件/用例。默认排除 `full_evaluation`；不运行全量 benchmark。上述命令是实施后的验证要求，本次编写文档没有执行代码测试。

必须交付至少三条可审计 mock trace：

1. 较长 thought + 简短选档 → 候选超 Q → 反馈修复 → 发布 → 正常下一步；生成请求均使用冻结 G。
2. 第一份候选虽然可回放，但导致下一次输入超过 W → 未发送即停止，回执和完整历史仍在，尝试计数不伪增。
3. 三次候选均失败 → terminal → 重启 → 零新增模型调用，旧 epoch 未被部分发布。

“成功”同时要求摘要合格、净缩短、完整输入不超过 L、恢复一致和可以继续任务；仅 JSON 合法或停止逻辑正确不等于实验目标达成。

### 5.2 真实验收门槛

本次文档编写和后续纯代码实现均不自动授权真实调用。待能力确认与用户明确启动实验后，先复验已有暴露问题的 case，再继续原检索实验；不新增数据集扩散问题。

启动前必须记录实际端点/协议的 M、最大输出能力、G=65,536 是否接受、reasoning 回放方式、费用单位与现有授权上限。若提供方真实最大输出低于 65,536，形成显式配置决策，不能靠篡改 `capabilities` 解除校验。沿用已授权费用上限，不因更大 G 自动增加。

## 6. Blockers

**B-01：实际评测端点的 65,536 生成能力尚未确认。** 当前仓库配置只声明 8,192。该项阻塞 TASK-06 的真实 profile 启用和真实验收，不阻塞 TASK-01～05、mock 测试、配置准备器和统计开发。解除条件是取得该实际端点/协议的可靠能力依据；需要试调用时必须在另行授权的真实验收中执行并计费。

更大 G 会占用更多模型容量预留，并可能令费用预留提前失败；这两类失败必须如实报告。本文没有宣称 65,536 已被当前端点接受，也没有将 M 改成未经核验的 1M。
