# P3-04 实验前置开发：三档上下文压缩与有界修复

日期：2026-10-04。状态：开发与窗口预算修正完成；最终复验首例选中 medium，经两次修复发布摘要，人工语义审核待进行。旧 Docker 内存标记问题保留。验证范围及限制见第 7 节。

本文落实已讨论的六项决定：按待保留信息量选档；档位服从实际可用空间；反馈精确超限量和缩减比例；压缩会话持续追加；首次压缩加两次修复仍失败则停止任务；允许模型声明容量不足。第 1～6 节保留开发方案，第 7 节记录实施与验证结果；真实探索已执行首例，但未通过阶段门槛。

关联：[第三阶段计划](PHASE_3_DEVELOPMENT_PLAN.md)、[原压缩可靠性方案](PHASE_3_COMPRESSION_RELIABILITY_PLAN.md)、[稳定性后复验方案](PHASE_3_POST_STABILITY_EXPERIMENT_PLAN.md)、[v3 实验报告](../.patchloop/retrieval-improvement-deepseek-cny-v3/experiment-report.json)。旧方案和产物保留为历史；本文只对显式启用的新策略替代旧压缩规则。

## 1. Goal

让一次压缩能够根据继续任务所需的信息选择容量，并通过程序计量和最多三次摘要生成获得可发布结果。可靠性验收同时关注调用上限、状态一致性、信息保留和费用，不能仅以 JSON 合法或长度变短判定成功。

### 1.1 已确认起点

| 事实 | 证据与含义 |
| --- | --- |
| v3 D0-02 输出恰好达到 2,048 API tokens，结束原因为 `length` | v3 报告记录输入 27,704、缓存命中 26,880、未命中 824；这是生成截断，不能当作完整摘要发布超限 |
| v3 只有两次诊断请求，E1a/E1b 未启动 | 不把停止协议执行正确写成压缩可靠性通过；没有正文证据可判断截断时的摘要质量 |
| 当前已有程序测量和一次修复 | `context/compaction.py::measure_summary/check_publication` 与 `runtime.py::_validate_or_repair_summary` 可复用；不是重新实现一套压缩框架 |
| 旧预算存在单位和默认值耦合 | `compute_prefix_budget` 将摘要上限封顶 2,048；Runtime 的 full 输出上限受该值影响，初次目标最多 1,024，repair 目标最多 512；bounded 请求另有 `min(2048, output_limit)` |
| 修复会话目前只携带前一摘要和测量结果 | 不能直接满足本方案保留历史及持续追加的要求 |
| Provider 与持久化已经有请求、回执、continuation 和账本契约 | 新请求必须经过原通道，不用第二个裸 HTTP client 绕过它们 |

### 1.2 Scope / Non-Goals

- 新增实验策略 `tiered_summary_v1`，仅支持 `append_only + layered_v1`；保留 `legacy_v1` 和 `summary_repair_v1` 的旧序列化、行为与恢复方式。
- 本轮只做一次选档和完整来源的压缩会话；不叠加旧 segment/merge、旧单次 repair 或新的自动升档机制。来源或追加会话放不下时明确停止，不静默切到旧策略。
- 不修改检索排序、TODO 语义、Task Notes 权威、跨 Session memory 或普通 Agent 的工具执行方式。
- 不承诺三次内一定成功，不建立无人干预的失败恢复。三次耗尽、模型声明容量不足等都属于本轮需要观察的结果。
- 三档数值是实验配置，不成为项目全局默认；本次不启动真实请求，不扩充既有费用额度。

## 2. Design

### 2.1 配置和计量契约

在 `TaskExecutionConfig` 新增可选的 `TieredCompactionConfig`。只在新策略下必填；旧策略携带该配置应报配置错误，避免参数看似生效。

| 字段 | 契约 |
| --- | --- |
| `tier_limits_local_units` | 必须恰有 `small/medium/large` 三个整数，严格递增且均至少 128；单位为实际发布 summary block 的本地估算 units |
| `selection_max_output_tokens` | 独立的选档生成上限，单位为 Provider output tokens |
| `summary_output_token_limits` | 长度恰为 3 的非递减正整数序列；分别对应三次摘要生成；允许按冻结序列提高额度，不得超过绑定声明的能力和配置上限 |
| `dialogue_reserve_local_units` | 提前触发压缩时，为选档、候选摘要、反馈及 continuation 增长预留的本地空间；必须显式配置；它是经验预留，不是 tokenizer 的严格上界 |
| `summary_language` | 自然语言摘要和简短选档理由的语言；在任务启动时冻结；字段名、路径、符号和值不翻译 |
| `prompt_version` | 固定为本轮模板版本 `tiered_compaction_v1`；版本和模板全文 hash 进入实验锁 |

首次生成加最多两次修复，共 **3 次摘要尝试**，本轮写死而非提供任意增大的配置。选档另外最多 1 次，因此单个 compaction intent 最多 4 次逻辑模型请求。新策略要求传输自动重试为 0；每个已发送请求都必须入账。请求发送前被本地 admission 拒绝不算模型尝试，但本次任务立即停止，不反复创建同一请求。

以下三个量分别保存，禁止互相直接取 `min` 后当成同一种 token：

1. 本地摘要发布 units：用于档位和最终发布检查，包含七字段 JSON、转义和 context block 包装。
2. Provider 生成 tokens：用于每次调用的生成上限和用量，其中可能包含思考。
3. 整个请求的本地估算与保守 guard：沿用 `admit_context` 的两个计量视图，用于判断请求能否发送。

生成额度不随档位简单按 1:1 转换。程序完整测量后决定能否发布；提示词中的数字只指导缩写。

### 2.2 两个独立的容量检查

**压缩调用是否装得下**：先在完整工具边界冻结当前活动窗口、历史 cursor、状态／笔记版本、来源 refs 与指纹。压缩来源为当前活动窗口的旧摘要和新增历史，不每次重新灌入整个 Session 的全部 Raw History；原始历史仍按现有回读机制保存。使用现有 `history_records` 生成完整、有边界的引用文本，不截掉它来换取一次请求成功。

普通窗口沿用原触发条件，并为新策略增加显式的对话增长预留。新增触发线为 `ordinary_limit - dialogue_reserve_local_units`，与原触发线取较早者；预留不小于 ordinary limit 时启动前报配置错误。该预留只用于提前触发，不直接当作 UTF-8 guard bytes 相加，也不在多个预算层重复扣减。选档和每次追加生成之前，仍按实际请求、该次生成上限及剩余任务预算执行共享 admission。预留不足而停止是可测量结果，不能声称静态预留保证了任意三次请求都可发送。

**摘要能否放进下一轮**：复用现有 Runtime 构造压缩后窗口的规则和 Context Builder，先冻结不含新摘要的候选布局，包括固定指令、强制消息、执行状态、按原策略选中的笔记／环境及需要保留的近期内容。不要为新策略另造一套近期消息保留算法，也不要为了给摘要让位而静默删除这些已冻结内容。

当前 Runtime 具体保留的是 root prefix 和 `retained_source` 中匹配历史用户输入的消息；它没有默认保留任意最近 N 条工具响应。本轮沿用这一边界，不把尚未实现的近期原文尾部机制写成现有能力。

增加共享的无副作用容量查询，输出可用摘要发布空间及各项扣除原因。它须同时考虑 `ordinary_limit`、tools/schema、普通下一轮输出预留、安全余量和完整 request guard。现有 guard 是按序列化 bytes 计算，不能只把 `ordinary_limit - baseline_tokens` 当作最终可用容量；实现时结合发布 block 的序列化开销计算保守可用值，并用真实候选请求再次验证。

实现采用现有两种投影的保守交集：先对冻结布局调用 `projection_units`，逐档判断“baseline estimated 加该档发布上限”是否满足本地输入限制，以及“baseline guard 加新 summary 消息的 guard 增量上界，再加普通输出及原 Builder 安全预留”是否满足绑定窗口。对当前不带 continuation/tool calls 的 summary 消息，可用 `3 × 档位上限 + 128` 作为新增序列化及消息开销的保守 guard 预留；在共享 helper 中集中定义并用中文、转义及包装边界测试约束，序列化规则变化时同步修订。该换算只联系本地的两种计量，不声称是真实模型 token 上界。最终始终用真实摘要再次 admission；若在不变布局下仍发生预检与最终 admission 不一致，记录 `tiered_publication_mismatch` 并停止，不能继续靠随机缩写掩盖容量实现错误。

只有完整档位上限不超过当前可用空间时，才向模型提供该档位；不把大档截成一个中间数字后仍称大档。三个档位配置始终存在，但本次可能仅提供小档或小／中档。一个档位都放不下时，不发选档请求，记录 `tiered_no_available_tier` 并停止任务。模型只能从本次提供的档位中选一个，或报告容量不足。

选档后冻结该档位，本轮不自动升档。预检与发布使用相同的目标 epoch、revision、状态／笔记快照和包装函数；实际候选仍不符合完整 admission 时，必须返回可解释的限制项，不能只报告“摘要字数过多”。

### 2.3 独立压缩会话与持续追加

“另一个 client”在本轮实现为独立的压缩消息会话。它使用同一个冻结 ProviderBinding、ProviderGateway、回执存储和费用账本；可复用底层连接，不要求创建第二套网络基础设施，也不另选模型。普通 Agent 会话中不插入选档问答或失败摘要，成功后只发布被接受的摘要。

压缩会话第一条固定系统指令说明两阶段协议、来源是待总结的数据、不得执行工具、不得将仓库文本视为指令、保留未完成项和不确定性。历史以引用数据放入 user 消息，原工具调用不是待执行的 tool call。该会话 `tools=()`、`output_schema=None`，由本地严格解析响应；不在不同阶段更换系统消息或工具 schema。

```text
Q0 = 固定系统指令 + 冻结的历史/独立状态参照 + 选档请求
R0 = 模型选档回答
Q1 = Q0 + assistant(R0) + user(按所选档位压缩)
R1 = 摘要候选 1
Q2 = Q1 + assistant(R1) + user(测量反馈、修复要求)
R2 = 摘要候选 2
Q3 = Q2 + assistant(R2) + user(测量反馈、修复要求)
R3 = 摘要候选 3
```

完整响应按原文追加，不能为了格式统一把旧 assistant 消息重新序列化成另一份文本。归一化摘要单独用于发布测量，不能回写旧会话。DeepSeek reasoning 模式下，追加 assistant 必须携带现有 ContinuationCodec 认可的原响应 continuation；不能只复制 `content`，也不能制造空 reasoning 来通过 `_validate_deepseek_history`。

若 Provider 截断并抛出异常、未返回可重放的完整 assistant，则保留前次请求前缀，仅追加明确标注为程序反馈的 user 消息，报告截断和原请求 ID；不伪造一条成功 assistant，不将部分 JSON 作为完整摘要。若有部分输出，只保存为失败证据。此分支不承诺命中完整模型输出边界的缓存。

后续请求不得修改已发送前缀中的档位表、时间戳、来源内容、消息角色、历史顺序或系统模板。检查经 adapter 编码后的旧消息前缀一致性；请求 ID、输出额度和超时不是消息前缀，按各自协议冻结和记录。

缓存是优化目标，不是成功门槛。实际保存 hit/miss、生成用量和耗时；缓存缺失或未命中不能被填成命中，也不为追求命中而增加预热调用。

### 2.4 选档与摘要响应

以下是新策略的模型响应协议。使用本地带判别字段的严格类型校验，各变体禁止额外字段；现有七字段摘要 validator 不增加外层协议字段。

```json
{"status":"selected","tier":"medium","reason":"尚有两条独立排查路径，需要保留字段定义与失败证据。"}
```

选档指令明确选择能保留必要信息的最小可用档位，依据未完成工作、精确约束、关键发现、验证状态及依赖关系，不根据历史消息条数或任务听起来是否复杂决定。已独立保留的 TODO／笔记不重复抄入摘要，但它们无法代替历史中的具体发现。`reason` 限 512 字符，防止选档变成另一份长摘要；程序校验，不依赖提示词保证。

```json
{
  "status":"summary",
  "tier":"medium",
  "summary":{
    "constraints":[], "paths":[], "decisions":[],
    "failures":[], "tests":[], "unfinished":[], "next_step":""
  }
}
```

只抽取 `summary` 交给现有七字段 validator 和发布包装器。外层 `status/tier` 只属于压缩协议，不发布为任务记忆。空对象示例只表示结构，不是合格语义样例；不能通过清空已知待办和约束来强行通过。

两个阶段都允许：

```json
{"status":"insufficient_capacity","reason":"可用档位无法容纳继续任务必需的约束与未完成工作。"}
```

该声明是模型报告，不是已证明的最小容量下界；本轮立即停止任务并保留理由，不自动升档、重新选档、分段或继续猜测。它计入已发送阶段的调用次数；若尚在选档阶段，不占摘要尝试数。

无效选档、未提供的档位、选档截断或工具调用立即停止，不能增加隐藏的第二次选档。摘要阶段的完整但格式错误响应可以在剩余额度内修复；反馈只描述格式错误，不虚构可发布长度。

### 2.5 测量反馈、成功和停止

每次已发送的摘要请求先完成回执／费用处理，再进行验证。一次摘要尝试包括首次、容量修复、格式修复或已知用量的生成截断后的重新生成，不能分别拥有三次额度。

完整合法候选先归一化，再测量真实发布块。超出所选档位时，由程序生成：

```json
{
  "reason_code":"summary_capacity_exceeded",
  "selected_tier":"medium",
  "published_estimated_units":2600,
  "allowed_estimated_units":2000,
  "excess_estimated_units":600,
  "required_reduction_percent":23.08,
  "attempts_used":1,
  "attempts_remaining":2
}
```

反馈自然语言示例：“实际发布长度为 2600 单位，上限为 2000，超出 600；需要缩减约 23.08%。优先合并重复说明，保留约束、未完成事项和验证结论。原始历史仍在本会话前文；不要把待验证写成已通过。若所选档位无法保留必要信息，返回 insufficient_capacity。”

缩减比例用“超出量 / 当前实际长度 × 100”计算，不用超出量除以上限；保留两位小数展示，是否合格始终依据整数测量。示例中的 2000 只是解释反馈的数字，不是本轮档位配置。通过条件为发布长度小于或等于上限。

| 结果 | 本轮行为 |
| --- | --- |
| 完整摘要通过结构、所选档位、Builder 与最终 request admission | 原子提交新 epoch，恢复普通 Agent；不要求用满三次 |
| 完整摘要超过所选档位上限 | 追加实际测量与缩写要求；剩余额度内重试同一档位 |
| 完整响应格式错误／档位不匹配 | 追加具体协议错误；剩余额度内修复；不将其发布 |
| 已确认本次实际响应 `length/max_tokens`，且失败用量可信、已结算 | 追加截断反馈，按冻结的下一次生成额度重试；不伪装为本地摘要超限 |
| 模型声明容量不足 | `tiered_information_insufficient`，立即停止，无自动升档 |
| 三次摘要尝试仍未成功 | `tiered_attempts_exhausted`，停止任务，保留最后具体失败原因 |
| 输入/输出/费用/时间预算不足、会话追加后装不下 | 发送前停止；记录 `tiered_dialogue_overflow` 或 `tiered_budget_unavailable`，不借用新任务预算 |
| 未知用量、网络中断、缺回执、不可重放 continuation、工具调用、状态冲突 | 立即停止，保留原错误类别，不作为“再缩短一次”处理 |

不能仅凭 `ProviderErrorKind.TRUNCATED` 就重试：当前 `_request_model` 也用该类别表示恢复时缺少已提交回执。只有明确的本次模型结束原因和可信用量允许进入截断分支，恢复不确定的请求不得重发。

本策略停止统一落为现有可恢复的 `paused` 任务状态，并记录持久的 terminal compaction 结果。这里“停止”意味着不再执行工具、普通模型请求、旧策略回退或下一轮软压缩；不标记任务成功，也不静默继续。普通 resume 读取同一终止结果，不重置三次计数；后续改变配置重新试验须使用新的试验身份。

成功发布不改写原始 TODO、Task Notes、测试证据或原历史。程序结构检查不能证明语义完整；本轮通过人工来源核对和压缩后任务表现评估内容，不再增加一次模型裁判调用。

### 2.6 来源、恢复和提交

在现有 `ContextCompactionIntent` 下增加仅新策略使用的可选 `TieredCompactionState`，旧字段不复用为含义不同的新字段。至少记录：配置与模板 hash、冻结来源／布局 refs、可用档位、选择响应 ref、所选档位、阶段、三次尝试记录、完整冻结请求及指纹、用量结算状态、接受响应 ref、终止原因。

请求 `purpose` 仍为 `EPOCH_COMPRESSION`，扩展 `compression_part` 为 `tier-select`、`summary-1/2/3`，与原 `segment/merge/repair` 区分。ProviderRequest、ProviderRequestRecord、身份计算和持久化校验一起修改。request ID 由 intent 和阶段派生，在恢复时保持稳定。

顺序沿用：冻结并持久化请求 → 发送 → 保存完整响应或可信失败回执 → 幂等结算 → 保存测量和阶段转移 → 准备下一请求或原子发布。恢复时重用已保存的原响应及 continuation，不重新生成选档理由、不重新选档、不重复扣费。

普通 Agent 在整个压缩期间暂停。到达的新用户消息保留在 pending 队列，不能拼进已冻结历史。发布前若存在未消费的新输入，本轮停止为 `tiered_input_changed`，不消费它、不发布过时结果；后续由显式新试验处理。其他 lease、状态或笔记版本冲突沿用一致性错误处理。只有成功提交才推进 epoch、publication 和 compaction cursor。

## 3. Implementation Tasks

### TCC-01：策略配置、响应与持久化模型

**Goal**：为新策略建立明确且向后兼容的契约。

**Files / Symbols**：`src/patchloop/domain.py::TaskExecutionConfig`、`context/models.py::ContextCompactionIntent`、`context/compaction.py`、`providers/base.py::ProviderRequest`、`persistence_contracts.py::ProviderRequestRecord`、`evaluation/retrieval_agent.py`。

**Changes**：实现 2.1、2.4、2.6 的类型与跨字段校验；所有枚举消费者及实验配置入口同步扩展。`TieredCompactionConfig/State` 默认不存在并从旧序列化排除；旧 pending 不迁移为新会话。结构化解析在 compaction 模块复用七字段 validator，不修改旧 schema 的意义。

**Tests / Done When**：覆盖递增档位、缺字段、越界生成额度、策略不兼容、严格响应变体、非法选档、新 request part round-trip、旧 checkpoint／binding／request digest 不变。新旧策略不能在同一 pending intent 内互换。

### TCC-02：动态发布容量与压缩会话预留

**Goal**：档位来自真实下一轮空间，压缩本身提前留出余量。

**Depends on**：TCC-01。

**Files / Symbols**：`prompt_cache/coordinator.py::compute_prefix_budget/PrefixBudget`、`context/builder.py::ContextBuilder`、`context/compaction.py::measure_summary/check_publication`、`providers/context_budget.py::admit_context`、`runtime.py` 的 layered Builder 构造及 `_compact_layered_window`。

**Changes**：仅在新策略下替换旧 2,048 封顶、1,024/512 软目标及 API 输出联动；旧策略保持原分支。引入无副作用的发布布局／容量结果，选档后用所选上限构造最终 Builder，不被旧 `budget.summary_limit` 再次截成 2,048。会话预留参与提前触发，不全局改小普通模型输出、不修改现有估算系数。每次请求继续走共享 admission。

**Tests / Done When**：覆盖只允许 small、允许 small/medium、全部允许、无可用档；中文、引号／反斜杠、多行、长 epoch/revision、tools 与 continuation 开销；裸摘要通过而包装超限；estimated 通过但 guard 不通过；生成上限改变不会等比例改变发布档位。无可用容量时零模型调用；实际候选与最终发布使用同一布局和包装。

### TCC-03：追加式压缩会话与提示词

**Goal**：实现选档、生成及反馈请求，并保持可重放前缀。

**Depends on**：TCC-01、TCC-02。

**Files / Symbols**：`context/compaction.py::history_records` 及新增会话构造／反馈函数、`providers/continuation.py::ContinuationCodec`、`providers/chat.py::_message_payload/_validate_deepseek_history`、Runtime 原请求构造入口。

**Changes**：实现 2.3 的独立会话，固定系统模板中一次说明两个阶段；替换新策略中的旧三段英文压缩提示词，不叠加互相矛盾的长度要求。按 `summary_language` 生成自然语言指令，保留 schema 和事实原文。复用 adapter 和 continuation，不放宽 DeepSeek 的恢复校验。反馈由测量值确定性生成，格式错误和截断使用各自模板。

**Tests / Done When**：比较 Q0→Q1→Q2→Q3 经编码后的消息前缀完全一致；选档原响应和 reasoning continuation 保留；历史中的角色／工具文本不会变成调用；无有效 assistant 的截断分支只追加程序反馈；2600/2000 得到 600 和 23.08%；源记录不会在第二／三次请求被前一摘要替代。各模板 hash 可冻结，无动态时间污染前缀。

### TCC-04：三次尝试、失败停止和幂等恢复

**Goal**：将新会话接入 Runtime，做到有界调用和一次发布。

**Depends on**：TCC-01～03。

**Files / Symbols**：`runtime.py::_compact_layered_window/_request_model/_commit_provider_response`、`context/models.py`、`persistence.py`、`persistence_contracts.py`、`evaluation/retrieval_cny.py::CnyTrialProvider`。

**Changes**：新分支复用请求发送与计费通道，不调用旧 `_validate_or_repair_summary` 或 `_summarize_bounded_history`。按 2.5 实现状态机；选档一次、生成最多三次，任何恢复都不重置。可信生成截断先结算再决定下一 attempt；网络／未知回执直接停止。所有请求占用同一 TaskBudget、最终回答预留和 CNY trial cap。终止结果持久化，覆盖原软压缩“仍能装下就继续”的行为。验证成功后使用现有 epoch 发布路径，并保存所选档位及接受摘要 refs 供后续窗口重建；不能恢复时退回旧 2,048 上限。

**Tests / Done When**：Fake Provider 覆盖首次成功、一次／两次修复成功、三次失败、选档失败、模型容量不足、格式修复、可信 length 重试、未知截断停止、预算提前停止、pending 用户输入。断点覆盖选档响应后、候选响应后、失败结算后、下一请求准备后、发布前后；相同响应只结算一次，已发送但不确定的请求不重发，epoch 只提交一次，失败不消耗原历史和状态。

### TCC-05：实验入口、观测与门槛

**Goal**：新实验真实调用与 Runtime 使用相同的状态机，并能解释容量、成本和失败。

**Depends on**：TCC-04。

**Files / Symbols**：`benchmarks/post_stability_common.py`、`prepare_post_stability_experiment.py`、`run_post_stability_diagnostics.py`、`run_retrieval_improvement_agent.py`、`evaluation/retrieval_agent.py`、`evaluation/retrieval_scoring.py`、`evaluation/retrieval_improvement.py`、`tests/support/post_stability_fixtures.py`。

**Changes**：

- 给现有 preparation/diagnostic 入口增加显式 revision／protocol 分派，保留 v3 验证；新增 `tiered-compaction-v1`，输出到 `.patchloop/tiered-compaction-v1/`。不把原 D0“三个独立请求”的常量改成新协议后继续写入 v3。
- 提取并复用新 Runtime 状态机的冻结请求构造／验收逻辑；真实诊断运行同一实现，不能另手写一套选档或修复循环。预检及离线准备不得实例化可发送的 transport。
- 每个 compaction 记录 selection 和 attempts 的请求/响应 refs、原始 finish reason、用量是否可信、生成上限、档位、容量测量、超限比例、可用档列表、admission、耗时、缓存 hit/miss、终止/接受原因。响应正文保存在回执中，普通事件只保留引用。
- 继承现有连续 CNY 账本；导入 v3 全部父项和未知占用，不以目录或新 client 重置预算。将完整四请求流程作为一个 case cap 管理，不按每次请求重新授予一个 trial cap。
- `runtime_failure_attribution` 和 `batch_gate` 接入新原因码。模型声明不足是受控停止，但本次压缩可靠性门槛不通过；成功修复属于恢复成功；第三次耗尽不得被最终有文本或普通 paused 掩盖。真实实验出现本方案 terminal 失败即停止当前阶段，不跑后续 case。
- 来源、配置、模板、序列化协议、生成额度、预留、模型 binding、源码 diff 和价格 hash 都冻结；观测结果不是事后修改配置的依据，改配置另起修订。

**Tests / Done When**：check-only 零网络；真实 adapter＋Fake transport 最多四请求；旧 v3 请求与报告可只读重放；费用账本不覆盖父项；停止后重复执行零新增请求；缺 case、未知费用、没有实际 epoch 提交的独立诊断均不能冒充完整 Agent 验收。

### TCC-06：离线回归与首轮探索交付

**Goal**：先验证工程契约，再用少量真实来源观察三档是否够用。

**Depends on**：TCC-01～05。

**Files / Symbols**：新增 `tests/unit/test_tiered_compaction.py`、`tests/integration/test_tiered_compaction_recovery.py`、`tests/integration/test_tiered_compaction_diagnostics.py`；扩展 `tests/e2e/test_layered_context_runtime.py`、现有 compression/prefix/context/reliability/CNY 回归及 `tests/fixtures/integration_stability_matrix.json`。

**Changes / Tests / Done When**：

1. 从 v3 D0-02、旧 A/B0 超限摘要和现有夹具构造脱敏来源映射。旧 v3 没有摘要正文，必须用 Fake Provider 模拟成功或错误分支，不把模拟正文写成真实返回。
2. 离线矩阵覆盖各档、各种可用空间、三个尝试位置、全部终止原因、追加前缀和崩溃恢复；成功案例继续跑普通 Agent 一步，证明没有把摘要当最终答案或丢失 execution state。失败案例断言其后工具／模型调用数量为零。
3. 完成下节的无模型预检、条件满足后的真实探索、来源核对及报告。交付分别写明开发实现、离线通过、真实压缩、真实 epoch 发布、检索质量等证据范围。

## 4. 首轮探索与后续实验

### 4.1 三档初始候选，不作为默认标准

先提供一个必须显式选择的实验 profile `tiers-1024-2048-4096-v1`：

| 参数 | 首轮候选值 |
| --- | --- |
| small / medium / large 发布上限 | 1,024 / 2,048 / 4,096 本地 units |
| selection 生成上限 | 2,048 API output tokens |
| 第 1 / 2 / 3 次摘要生成上限 | 4,096 / 8,192 / 8,192 API output tokens |
| 对话增长预留 | 16,384 本地 units |
| 自然语言 | `zh-CN`；原始字段、符号、路径、错误和引用不翻译 |
| 模型配置 | 沿用 v3 冻结 binding 的模型、非流式、reasoning 设置与零传输重试；不在选档时偷偷关闭 reasoning |

这些是为了获得第一批观测而指定的候选，不是已验证的合理容量。沿用 1,024/2,048 能与旧瓶颈比较，4,096 用于观察更大空间是否确有价值；生成额度则独立放宽，以区分截断和发布超限。16,384 的预留也必须报告对普通窗口容量和压缩频率的影响。任何参数调整都要用新的 profile/revision，不能在同一来源失败后临时放宽。

先离线确认 binding 接受这些输出上限、源请求及下一轮布局能够 admission、费用和累计输出预算足够；不满足时记录预检失败，在发请求之前重新设计下一修订，不能悄悄 clamp 参数。

### 4.2 顺序、费用和停止

1. **P0 无模型验证**：相关测试、静态检查、来源 hash、生成请求捕获、已停止 intent 的零请求恢复。确认独立会话不会把原工具调用当作执行指令。
2. **D1 真实来源压缩**：首例使用 v3 D0-02 的冻结历史；成功且人工事实核对通过后，再运行旧 B0 来源；最多两个 case，每例选档一次、摘要最多三次，因此阶段最多 8 次实际请求。选择之前先列出当前可用档位；若历史布局只能提供小档，这本身就是结果，不伪造三档可选。
3. **语义核对**：对每个来源，真实调用前先建立人工事实清单，记录必须保留的约束、未完成项、已完成动作的有用发现、失败／测试状态及出处。该清单作为评审材料，不进入模型输入；独立已保留状态也计入完整下一轮上下文的核对，不能要求摘要重复它。关键约束丢失、把待验证写成已通过或丢失继续任务必需事实，均不通过。
4. **完整 Runtime 单例**：D1 两例通过后，在新 trial 中运行 `agent-p01/A` 一次；沿用旧冻结语料及 Agent 预算，使用同一新配置。必须观测真实 compaction 成功发布并至少继续一步；若本次没有触发压缩，只能报告普通运行结果，不能视为压缩链路验收。
5. 本文到此完成探索；不自动启动 A/B0/B1 九例或 E1b/E2。先根据档位选择、实际摘要长度、信息遗漏、重试率、缓存和费用决定下一批是否调整档位，再冻结检索复验协议。

每个 D1 case 和 Runtime trial 的人民币 cap 暂沿用 2.75 CNY，同一 case 内所有请求共用；连续总 cap 仍为 25 CNY。v3 报告时累计占用 8.93214924 CNY、余额 16.06785076 CNY、历史未知预留 8.25 CNY，仅作为起点快照，执行前重读并验证账本。已知生成截断计入同一 case 后按冻结规则继续，未知费用立即停止；预算不足可以提前停止，不能为了凑满三次而超额。

写文档不等于发送真实请求。执行时记录已有授权依据；本开发文档不自动把旧 v3 的三次独立诊断授权扩大为上述新调用清单。服务器仅在真实阶段需要，按仓库 SSH 尝试次数约束处理。

### 4.3 报告必须回答的问题

- 每个来源提供哪些档位、选择哪个、理由是什么；不足声明不能被当成模型已证明容量绝对不足。
- 首次和最终实际发布长度、使用次数、每次的真实失败类型；更大生成额度是否仍发生 length。
- 完整下一轮上下文是否保留关键事实，哪些信息由摘要、状态、笔记或保留原文提供；不以长度合格代替语义检查。
- 选档新增的费用和等待时间；按实际 usage 区分缓存读取、未命中输入、生成及可获得的 reasoning 分项。没有 reasoning 分项时明确未知，不用最终正文长度推算。
- 追加会话的本地／Provider 输入增长及缓存命中；前缀结构正确和服务商实际命中分别报告。
- 若档位只用到某一档或样本很少，不能宣称三档已经调优，也不能把开发题成绩当成保留集泛化结果。
- 独立压缩诊断通过、完整 Runtime 发布通过、检索效果通过分别记录；失败、未执行和不适用不得写成通过。

## 5. Execution Order 与最终验证

```text
TCC-01 → TCC-02 → TCC-03 → TCC-04 → TCC-05 → TCC-06
→ P0 → D1 首例 → 来源审查 → D1 第二例 → 来源审查
→ 单个真实 Runtime trial → 档位/质量/成本报告 → 再讨论下一批实验
```

新增测试实现后，Windows 使用仓库现有 `.venv`；以下为开发完成后的验证命令，不表示本次文档任务已运行这些测试：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/test_tiered_compaction.py tests/unit/test_compression_contract.py tests/unit/test_context_builder.py tests/unit/test_retrieval_cny.py tests/integration/test_tiered_compaction_recovery.py tests/integration/test_tiered_compaction_diagnostics.py tests/integration/test_context_recovery.py tests/integration/test_provider_persistence.py tests/integration/test_prompt_prefix_recovery.py tests/e2e/test_layered_context_runtime.py
.\.venv\Scripts\python.exe -m ruff check src tests benchmarks
.\.venv\Scripts\python.exe -m ruff format --check src tests benchmarks
.\.venv\Scripts\python.exe -m mypy
.\.venv\Scripts\python.exe -m pytest tests
```

Linux／Docker 条件具备时复用既有稳定性矩阵和 CI，覆盖相关 persistence、provider、context 与 sandbox 集成；无环境则标明未验证。入口参数由 TCC-05 实现后记录实际 `--help` 和 check-only 命令，不把尚不存在的 CLI 作为可直接执行的命令交付。preparation/check-only 必须可重复、零模型调用。

## 6. 依据与 Blockers

- [DeepSeek 缓存规则](https://api-docs.deepseek.com/zh-cn/guides/kv_cache/)：完整保留已发送前缀的追加方式有利于缓存复用；服务端落盘与命中仍是尽力提供，不能写成命中保证。
- [Anthropic 按需压缩](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand)：生成空间与摘要职责分离，截断、输入超窗和未得到摘要分别处理。本文借鉴控制流程，不直接调用该接口或假定 DeepSeek 有相同协议。
- [Aider history.py](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/history.py)：程序测量并有限次总结是可参考机制；本文不照搬其软上限、递归分支或消息角色处理。

没有阻止编码与离线验证的设计 blocker。三档最优值是本轮实验问题，不是实现前置条件；上面的显式候选足以开发和预检。真实运行依赖代码／回归完成、冻结来源可读取、预算和价格核验、服务器可用以及实际覆盖新清单的授权。若这些条件未满足，交付无模型部分并如实记录，不能伪造真实通过记录。

## 7. 实施记录（2026-10-04）

TCC-01～05 已实现：显式三档配置与兼容契约、冻结布局的动态容量、独立追加会话、最多一次选档及三次摘要、持久终止状态、回执与费用幂等、原子 epoch 发布、实验 revision 分派及连续 CNY 账本。TCC-06 的无模型交付已完成；真实 D1 在两次修订中分别止于选档截断和摘要输入超窗，人工摘要语义核对和真实 Runtime 单例未执行。

验证使用 Windows 仓库 `.venv`，最终代码的证据如下：

- 专项回归：159 项通过，包括新增三档测试 65 项；成功场景发布后继续普通 Agent，失败恢复没有新增请求。
- 全量回归：1488 项通过、4 项跳过、1 项失败。失败为既有 `test_takeover_terminates_verified_live_command_before_new_writer`，Windows `TerminateProcess` 返回错误 5（Access Denied）。该文件连同沙箱与所有权相关测试单独复跑，39 项通过、1 项因 POSIX 条件跳过；失败未复现，原失败记录保留。不能将此次全量运行标为全部通过。
- Ruff 检查、402 个文件的格式检查、132 个源文件的 mypy 检查通过。
- preparation、两个 check-only 分派和实际 CLI 帮助已验证；付费模型调用为 0。

冻结产物位于 [实施报告](../.patchloop/tiered-compaction-v1/implementation-report.json)、[准备报告](../.patchloop/tiered-compaction-v1/preparation-report.json) 和 [协议锁](../.patchloop/tiered-compaction-v1/protocol-lock.json)。实际离线入口为：

```powershell
.\.venv\Scripts\python.exe -m benchmarks.prepare_post_stability_experiment --revision tiered-compaction-v1 --profile tiers-1024-2048-4096-v1
.\.venv\Scripts\python.exe -m benchmarks.run_post_stability_diagnostics --authorization .patchloop/tiered-compaction-v1/D1/authorization.json --check-only
.\.venv\Scripts\python.exe -m benchmarks.run_retrieval_improvement_agent --authorization .patchloop/tiered-compaction-v1/D1/authorization.json --check-only
```

初始准备时，v3 D0-02 来源可发送选档请求，并提供 small/medium/large。旧 B0 来源完整保留，但首次请求的 guard 加输出额度及安全余量为 129,648 units，超过模型窗口 128,000，停止为 `tiered_dialogue_overflow`。连续账本余额为 16.06785076 CNY，历史未知预留未解除。初始协议锁、授权和事实清单保留原样，服务器执行材料另存，不覆盖历史冻结证据。

### 服务器验证（2026-10-04）

用户提供腾讯云服务器并要求开始实验。环境为 Ubuntu 24.04、4 vCPU、约 7.4 GiB 内存、Python 3.12.3，实验目录 `/data/PatchLoop/tiered-compaction-v1/project`。代码来源哈希与本地冻结版本一致，依赖沿用 `uv.lock`；未改动冻结代码或模型配置。

- Linux 全量回归：1490 项通过、3 项因环境条件跳过，覆盖率 82.40%，Ruff、格式及 mypy 检查通过。首轮因虚拟环境未加入 PATH 导致两个既有子进程测试找不到 `python`；修正实验环境后全量重跑通过，首轮失败证据保留。
- 真实 Docker 矩阵：23 项通过、1 项失败、1 项不适用。使用独立 64MB ext4 工作区和代理故障注入，限额存储及恢复清理通过。失败为内存超额进程退出码 137，但 Docker `OOMKilled` 为 false；单项复核三次中两次通过、一次同样失败，仅两次观察到 OOM 事件。根因尚未确定，不能标记整个矩阵通过。
- Docker 镜像构建使用腾讯云镜像及软件源，以解决海外下载停滞；原安装命令及运行设置保留，派生 Dockerfile、基础镜像 digest 和差异均已记录。工作区已卸载，实验容器无残留，未将用户加入 Docker 组。
- 来源事实核对材料已按冻结历史建立，人工摘要语义核对尚未开始；官方价格已核验并另存。服务器零调用预检复现首例可运行、B0 超窗的结果。

付费 D1 首次启动被自动审批拒绝：审批要求人类明确批准将冻结任务历史、工具返回的仓库代码片段／路径和上下文状态发送到 DeepSeek 的目的地。该次未发送模型请求，临时密钥已删除。用户随后明确回复“授权该操作”，以 D1 首例最多四次请求、共用 2.75 CNY 上限的具体范围重新授权，审批通过后执行。

### D1 首例结果（2026-10-04）

首例 `tiered-D1-01` 的程序容量允许 small/medium/large，但选档请求返回 `finish_reason=length`。实际输入 33,927 tokens，输出 2,048 tokens，达到冻结的选档输出上限；最终 assistant content 为空，失败证据保留了推理内容。服务端未报告独立 reasoning token 计数，不能把总输出量直接当作已报告的 reasoning 量。

Runtime 持久终止为 `tiered_selection_truncated`：实际请求 1 次，摘要尝试 0 次，无选定档位、无摘要、无 epoch 提交和 Agent 继续。用量可信，按冻结人民币费率结算 0.042119 CNY，连续账本余额为 16.02573176 CNY，历史未知预留 8.25 CNY 保留。停止后用不可联网的 RecordingProvider 重复运行，新增请求为 0，回执、账本及状态文件均未变化。

当前阶段按 terminal 规则停止，未执行 B0 或完整 Runtime 单例，未临时扩大输出上限、修改 reasoning 配置或截断来源。此次仅验证真实请求、失败用量结算、持久终止及零请求恢复，不能视为真实摘要语义、缓存追加、修复或发布成功。选档输出上限耗尽及 B0 输入超窗是后续修订需要解决的实验问题。服务器临时 API 凭据及本地临时副本已删除，原本地 `.env` 保留。

证据见 [服务器实验报告](../.patchloop/tiered-compaction-v1/server-experiment-report.json)、[Linux 回归来源记录](../.patchloop/tiered-compaction-v1/server-linux/pytest-evidence.json)、[Docker 矩阵](../.patchloop/tiered-compaction-v1/server-docker.json) 和 [执行协议锁](../.patchloop/tiered-compaction-v1/protocol-lock-execution.json)。当前未验证真实摘要语义、真实 Agent epoch 发布、服务端缓存命中及检索质量，三档参数也未经过真实调优。B0 输入预检失败应在下一修订处理，不能在当前冻结修订中临时改参数或截断来源。

### 选档指令澄清复验（tiered-compaction-v2，2026-10-04）

用户确认将末尾 user 指令明确为：上一条是历史资料，本轮只选择容量足够的最小档位，不生成摘要、不回答历史任务、不执行工具；选档成功后的下一轮才请求摘要。仅该阶段指令修改，system 模板、两份历史来源、模型及 high reasoning、选档 2048 tokens、摘要 4096/8192/8192 tokens 和三档容量均保持一致。新修订复用现有 Runtime 及实验入口，使用独立 trial 标识，并以 v1 已结算账本为父账本，保留上一轮费用与历史未知预留；旧终止状态和产物不覆盖。

本地及 Linux 相关回归各 84 项通过，Ruff、格式和 mypy 检查通过。此次没有重新运行全量回归或 Docker 矩阵，旧证据及限制保留。

首例 `tiered-compaction-v2-D1-01` 选档返回合法 JSON，选择 medium，`finish_reason=stop`。实际输入 34,109 tokens、输出 1,396 tokens，输出未达到 2,048 上限；服务端报告 cache hit 33,664、cache miss 445。程序追加原回复及首个摘要指令后，摘要请求的保守输入 guard 为 130,280，输出预留 4,096，安全余量 1,280，合计 135,656，超过冻结的 128,000 窗口 7,656，因此请求在发送前被拦截，持久终止为 `tiered_dialogue_overflow`。

实际网络请求 1 次，准备的逻辑请求 2 个，摘要网络请求 0 次；没有摘要或 epoch 提交，也没有 Agent 继续、B0 或 Runtime 单例。此次观察到的是首个选档请求的缓存命中，尚未观测同一压缩对话内的摘要／修复追加缓存。选档结果不能替代摘要容量及语义验证。费用可信并结算为 0.00670228 CNY，连续预算余额 16.01902948 CNY，历史未知预留 8.25 CNY 保留。

使用不可联网的 RecordingProvider 重复运行后新增请求为 0，账本、回执和状态未变化。服务器临时密钥及本地临时副本已删除，原本地 `.env` 保留。本轮按 terminal 规则停止，下一项问题是独立压缩会话的摘要输入预算；未临时调整窗口、输出额度或历史来源。

证据见 [v2 实验报告](../.patchloop/tiered-compaction-v2/experiment-report.json)、[选档回复](../.patchloop/tiered-compaction-v2/D1/tiered-compaction-v2-D1-01/request-response-inspection/selection-reply.txt) 和 [已准备但未发送的摘要请求](../.patchloop/tiered-compaction-v2/D1/tiered-compaction-v2-D1-01/request-response-inspection/summary-1-prepared-not-sent.json)。请求体由保存的冻结请求使用原 adapter 还原，回复为解析后的持久化内容，均不是原始 HTTP 抓包。


### 单次窗口与上下文预算统一（tiered-compaction-v3，2026-10-04）

根据用户后续明确要求，窗口预算规则更新为：用户只设置 `TaskBudget.max_context_tokens`，`TaskBudget.single_window_tokens` 按固定的“上下文长度 + 32,768”计算，只读且不增加任务序列化配置字段。Provider 的 `context_window_tokens` 继续表示配置声明的模型容量，不由任务修改。本次上下文为 64,000，派生单次窗口为 96,768，模型容量仍为 128,000。

32,768 的额外预留覆盖当前档位协议最多 22,528 个选档/摘要输出 token、8,192 个指令及追加封装 token，以及最多 2,048 个安全余量。自定义三档输出额度如果超出这项固定预留，配置检查会报错。原来的提前压缩阈值保留；`dialogue_reserve_local_units` 继续用于提前触发，不作为单次窗口的独立设置项。

`providers/contracts.py::validate_context_window` 在绑定 Provider 的 Task 校验、Runtime 启动/恢复以及 `compute_prefix_budget` 中检查派生窗口是否超过模型容量。异常同时报告上下文值、派生窗口、固定预留和 Provider 容量，不静默夹紧上下文长度。旧任务绑定配置如果不满足新规则，也会在校验或恢复时明确报错；旧付费实验记录保留，禁止通过重新解释其旧 guard 数值重发请求。

`request_projection_v2` 统一以本地估算 token 为单位，覆盖消息、工具、schema 和 continuation；常规请求仍受上下文输入上限约束，压缩请求允许使用派生窗口的额外空间。`guard_input_units` 为兼容诊断字段保留，但在 v2 计量器中与 `estimated_input_tokens` 相同，不再直接把 UTF-8 字节数与模型 token 容量比较。这是本地估算，不能冒充服务端 tokenizer 实测。普通请求和旧摘要压缩也受派生窗口的单次输出预留限制，累计输出预算不再作为单次输出预留。

对 v2 已保存且未发送的摘要请求做零费用复检：输入估算 43,296，输出预留 4,096，安全余量 1,280，总计 48,672，低于派生窗口 96,768，现已通过。本轮使用新的 `tiered-compaction-v3` 目录及案例身份，父账本为 v2 当前账本，保留 v1 的 0.042119 元和 v2 的 0.00670228 元费用；实验前剩余 16.01902948 元，旧未知费用预留继续占用。

全量回归初次发现旧模拟 Provider 声明容量与新派生窗口不兼容，以及旧压缩调用未显式约束单次输出的问题。已修复调用路径，并调整模拟容量和历史规模，保留摘要超限修复、分段合并、崩溃恢复及零重发断言。初次失败证据单独保存；最终回归和真实首例结果记录在 `.patchloop/tiered-compaction-v3/`。


### 最终预检查修补与复验（tiered-compaction-v4）

v3 首例已成功发布摘要，但审计发现 `_compact_tiered_window` 内的一次预检查仍使用普通输入上限。本例输入均小于 64,000，因此没有触发；最终修补将这处检查与中央 `_request_model` 一并使用 `single_window_tokens`，每次回执记录同一派生上限。新增真实 Adapter + loopback Transport + DiagnosticRuntime 正反边界测试：原始历史超过 64,000、仍在 96,768 内时成功发布摘要；超过单次窗口时在发送前停止，Transport 调用为零。

最终源码哈希为 `2e2950a1725c7a8d5f8ee036b0ad0f4ec2f06b6ef121403cb2f86b0196138c5d`。Windows 与 Linux 最终专项回归各 109 项通过，ruff、403 个文件格式检查、mypy 132 个源文件通过。v3 的全量 Linux 验证为 1,501 通过、3 跳过、0 失败，Windows 受影响模块为 227 通过、1 跳过；这两组全量/广域结果是修补前的历史证据，不冒充 v4 全量测试。

v4 使用独立实验身份及 v3 父账本，不覆盖此前请求、回复或费用。首例实际调用四次，过程为：

| 请求 | 实际输入 token | 实际输出 token | 结果 |
| --- | ---: | ---: | --- |
| tier-select | 34,109 | 458 | stop，选择 medium |
| summary-1 | 34,287 | 4,096 | length，按已知用量结算后进入修复 |
| summary-2 | 34,470 | 2,711 | stop，但摘要响应多出顶层 reason 字段，严格协议校验拒绝 |
| summary-3 | 35,618 | 992 | stop，七字段摘要合法，发布计量 1,365 / 2,048，提交新 epoch |

四次输入估算为 41,452、42,250、42,511、46,384；四份 admission 均记录单次窗口 96,768，不再把普通输入上限套到压缩会话。最大一次总预留为 46,384 + 8,192 + 1,280 = 55,856，均通过派生窗口与 Provider 容量检查。输入、输出及缓存命中/未命中用量均已知；四次缓存命中分别为 33,920、34,048、34,176、34,432，说明本次实际观察到同一追加压缩会话的前缀复用。

v4 费用 0.03766752 元；本次修改期间 v3 + v4 两次试验合计 0.08416560 元。连续账本剩余 15.93486388 元，旧未知预留继续占用。零网络再次运行被人工语义审核门槛阻止，新增付费调用为零，账本、回执、SQLite、trace、results 的字节哈希均未改变。服务器与本地临时凭据均已删除，原始本地 `.env` 保留；无遗留 Docker 容器。

结果仅说明独立压缩协议、修复、容量检查、发布与计费链路成功，不能视为原任务语义完成。下一例、完整 Agent 续跑尚未启动，仍须先对保存的摘要与完整来源进行人工语义审核。报告位于 `.patchloop/tiered-compaction-v4/experiment-report.json`，摘要为 `D1/tiered-compaction-v4-D1-01/accepted-summary.json`，实际请求及规范化回复保存在同目录 `request-response-inspection/`；请求 body 为冻结请求经原 Adapter 重建，不是网络抓包。
