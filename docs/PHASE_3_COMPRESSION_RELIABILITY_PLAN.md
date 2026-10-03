# P3-04 实验前置优化：压缩可靠性与检索续评方案

日期：2026-10-02。状态：待开发、待验证。本文交付开发与实验设计，不表示修复已完成，也不启动真实模型调用。

执行进展（2026-10-02）：CPR-01～CPR-06 及 E0 已实现并验证，本地／远程各 200 项回归通过；E1a-v2 清单已冻结、零费用预检通过。真实实验启动被自动审批审核拒绝，待对应新清单明确授权，新增 LLM 费用为零。详见[压缩可靠性交付记录](PHASE_3_COMPRESSION_RELIABILITY_DELIVERY.md)；上句保留为方案编写时状态。

关联：[P3-04 改进方案](PHASE_3_RETRIEVAL_IMPROVEMENT_PLAN.md)、[实现交付记录](PHASE_3_RETRIEVAL_IMPROVEMENT_DELIVERY.md)、[DeepSeek E1a 结果](PHASE_3_RETRIEVAL_DEEPSEEK_E1A_RESULT.md)、[第三阶段计划](PHASE_3_DEVELOPMENT_PLAN.md)。本文补充现有方案的压缩可靠性前置条件，不替代原检索效果验收标准。

## 1. Goal

让 Agent 在长上下文压缩时，能够识别“结构正确但本地预算装不下”的摘要，在明确的费用和调用上限内修复一次；仍无法继续时，准确暂停、保留历史，并让实验门槛如实反映失败。修复后重新冻结 E1a，可靠性通过后才进入 E1b。

本轮不修改检索排序、片段选择、TODO 语义、工具预算或模型，不扩大摘要硬上限，不开发跨 Session memory，也不启动 P3-05/P3-06。B1 在 `agent-p01` 漏掉两个证据组仍需分析，但不能同时修改检索策略，否则无法区分本轮运行时修复的效果。

### 1.1 已确认事实与判断边界

| 事实 | 证据及含义 |
| --- | --- |
| 原 E1a 执行 9 次，7 次正常结束、2 次压缩失败暂停 | A/B0 的 `agent-p01` 没有最终答案；不是网络断开或未知用量导致 |
| API 输出量与本地摘要估算量不同 | A：API 输出 1,601，本地估算 2,167；B0：API 输出 1,935，本地估算 2,667；本地摘要上限为 2,048。不能说成模型突破了 API 的 2,048 输出上限 |
| 本地估算包含序列化开销 | `ContextEngine.estimate_message` 对消息 JSON 的 UTF-8 bytes 做保守估算，另计消息／continuation 开销；它不是 Provider tokenizer |
| 摘要校验与发布计量对象不一致 | `validate_compression_summary` 测量 assistant 消息；`ContextBuilder.build` 测量带 kind、epoch、revision 和 text 包装的 context block。裸摘要通过不保证发布通过 |
| 失败分类漏掉本次故障 | `runtime_failure_attribution` 将普通 paused 归为 `capacity_pause`；runner 的 `reliability_gate` 仅检查 `stop_batch`。原始 true 不能作为完整可靠性验收 |
| 检索收益尚未确立 | 三组各 2/3 完整覆盖并引用必要证据；B1 的 `agent-p01` 虽完成但仅 2/4，且尚无独立盲评 |

原始回执位于 `.patchloop/retrieval-improvement-deepseek-cny-v1/E1a/`。两次失败的压缩请求分别为 `provider-request-871cd5edc6cc293374f863d7d68504941b2d52be501a94eae0c52dca38f1d176` 和 `provider-request-f390407bc5ccc07264a0ef454fcfe93c5163a5fd43ebd95edd212a7c33d5d42c`。原历史只读。

尚未证明“修复摘要长度后两个任务就能答对”，也未证明单次修复一定足够。新协议验证的是运行时是否恢复可用，以及修复后的检索质量；不能把前者自动换算为后者。

## 2. Design

### 2.1 统一预算契约，不混用计量单位

区分三项：Provider 输出 tokens（用于 API 输出限制和费用）、本地估算 units（用于保守 admission）、实际发布块的本地估算 units（包含包装）。日志及新分析使用明确字段，不再统称为 `summary_tokens`。

保留当前保守估算器，不为两条样本修改全局估算系数。摘要软目标沿用最多 1,024 本地 units，最终发布硬上限沿用冻结的 `summary_limit`（当前实验为 2,048）；API `max_output_tokens` 独立沿用绑定与压缩预算的较小值。软目标是生成指导，不能当作硬保证。

在现有 `context/compaction.py` 中增加共享的摘要测量／发布容量接口，避免新建另一套 Context Builder。JSON 结构清洗仍归 `prompt_cache/epoch.py`，上下文组合仍归 Builder，Runtime 负责请求、恢复和提交。新策略必须使用实际目标 epoch、revision 和相同的 context block 构造器测量；最终仍需用完整请求做共享 admission。

### 2.2 修复策略与生命周期

增加冻结配置 `compression_policy = legacy_v1 | summary_repair_v1`。默认 legacy，默认字段不进入旧序列化；候选实验三组统一显式选择新策略。新策略仅支持 `append_only + layered_v1`，启动前校验，不能恢复时偷偷切换策略或重写 pending 请求。

一次 compaction 最多追加 **一次**语义压缩修复请求，full、segment、merge 共用该额度。现有 full 路径最多由 1 次变 2 次；bounded 路径仍最多 4 个 segment 加 1 个 merge，另最多 1 次 repair，共 6 次。Provider 传输自动重试仍为 0，不能把修复当作网络重发。

只修复已获得已知用量、无 tool call、未截断且满足七字段 JSON 契约，但本地容量不合格的摘要。非法 JSON、未知用量、Provider 故障和状态一致性错误不进入这条修复路径。强制上下文本身已装不下时直接返回容量原因，不浪费一次摘要修复。

```text
冻结 compaction intent 和来源
→ 请求摘要／复用已提交回执，结算用量
→ 结构校验 + 本地计量 + 候选发布 admission
→ 通过：原子提交新 epoch
→ 可修复超限且额度允许：冻结独立 repair 请求并持久化
  → 请求更短摘要／复用回执，结算用量，再次执行同一校验
  → 通过：原子提交新 epoch
  → 不通过：记录明确失败；硬压缩暂停，软压缩仅在原窗口仍可 admission 时延后
```

修复是新的请求身份，引用原摘要及来源指纹；不是修改原响应或原请求。原始历史、Task Notes、TODO／执行状态仍归原有权威存储，不能被摘要中的说法覆盖。只有成功提交时才推进 compaction cursor、publication 和 epoch；校验失败不丢弃原窗口。

## 3. Implementation Tasks

### CPR-01：冻结两次失败的无模型复现

**Goal**：在本地稳定复现预算不一致，并建立后续修复的可重复输入。

**Files / Symbols**：`tests/e2e/test_layered_context_runtime.py`、`tests/unit/test_context_builder.py`；新增 `tests/fixtures/context_builder/compression_overflow/`、`tests/unit/test_compression_contract.py`。读取原 E1a SQLite／Provider 回执的现有接口，不新建执行 runner。

**Changes**：

1. 从 A/B0 的已提交压缩响应抽取摘要、冻结的压缩配置、目标 epoch 和来源摘要。夹具只保存复现需要的内容，去掉凭据、无关用户信息和机器绝对路径；建立原 request ID、原内容 SHA、fixture SHA 的映射。脱敏后影响长度的部分不能冒充原始精确测量，原始值单列。
2. Fake Provider 返回原模型响应与原 usage，重放结构校验、构建和 admission。分别记录 API 输出量、归一化 JSON bytes、旧 assistant 估算量、新发布块估算量、实际请求容量。
3. 增加“裸摘要通过、包装后失败”的边界夹具，以及中文、多行转义、长路径、空字段、不同 epoch 长度的参数化样例。

**Tests / Done When**：无网络、无密钥即可重现两个原失败；用量 1,601／1,935 不能被当成本地容量证明；旧逻辑失败被断言而不是篡改为通过。夹具不足时先补齐本地回执提取，不调用真实模型制造相似失败。

### CPR-02：统一摘要结构校验与发布预算

**Goal**：所有新策略压缩路径遵循同一套结构和容量契约。

**Files / Symbols**：`src/patchloop/prompt_cache/epoch.py::validate_compression_summary`、`src/patchloop/context/compaction.py`、`context/builder.py::ContextBuilder.build`、`context/models.py`、`runtime.py::_compact_layered_window`／`_summarize_bounded_history`；CPR-01 测试。

**Changes**：

- 保留现有 validator 的 legacy 调用行为；新策略把 JSON 结构清洗与容量判断分开，复用同一归一化结果。仍要求六个字符串数组加 `next_step` 字符串，不接受额外字段，不靠切字符串修复 JSON。
- 新建类型化测量结果，至少包含 `normalized_summary`、`summary_bytes`、`content_estimated_units`、`published_estimated_units`、`allowed_estimated_units`、`reason_code`。Provider 实际 usage 单独从回执关联，不能由本地估算填充。
- 提供无副作用的候选发布检查：输入当前冻结的 mandatory messages、执行状态、笔记、环境、tools、目标 epoch、publication 与摘要；返回实际候选 build 和共享 admission。与正式提交调用相同构建逻辑，不复制一套包装／取舍算法；检查不能提前写 publication 或消费用户消息。
- 最终摘要同时满足发布硬上限、Builder 的 ordinary limit 和完整 Provider admission。Builder 因摘要返回 `summary_space_unavailable` 时，先检查不含摘要的强制内容；只有仍有可用摘要空间才认定可修复。
- bounded 中间 segment 按归一化消息的本地预算校验；进入 merge 前另做 merge 请求 admission。单 segment 直接作为最终结果、merge 最终结果均必须补做发布检查。明确区分 `segment_capacity` 与 `publication_capacity`，不能把中间结果冒充已可发布。
- 诊断事件新增 `context.compression.validation`，记录阶段、来源指纹、请求 ID、策略版本、各计量值、允许空间和原因码，不把完整摘要再复制进普通日志。

**Tests / Done When**：full、单 segment、多个 segment＋merge 覆盖；同一候选在预检查与正式构建得到相同预算结论；包装超限可被提前识别；mandatory 已满与可缩短摘要明确区分；legacy 请求和序列化回归不变。

### CPR-03：一次有界修复与失败传播

**Goal**：结构正确的超限摘要有一次恢复机会，且不会无限压缩或静默丢失状态。

**Depends on**：CPR-02。

**Files / Symbols**：`src/patchloop/runtime.py` 的两条 layered 压缩路径、`prompt_cache/epoch.py` 的压缩提示词、`context/compaction.py`、`domain.py::TaskExecutionConfig`；`tests/e2e/test_layered_context_runtime.py`、`tests/integration/test_runtime_reliability.py`。

**Changes**：

1. 新策略初次压缩提示词明确“本地估算预算”和“API 输出上限”不同，要求压缩冗长表述、保留未完成事项与不确定性；不嵌入动态时间戳。冻结提示词及其版本，不能恢复时重新生成。
2. Repair 为独立、无 tools 的 `EPOCH_COMPRESSION` 请求，输入为超限摘要、其来源 refs／指纹、测量结果和缩短要求。摘要作为引用数据，不提升为系统指令，不重新发送整个原始上下文。目标为最多 512 本地 units，且不超过剩余可发布容量；目标容量连空结构都放不下时不发请求。API 输出上限仍取冻结压缩上限，不把 512 本地 units 假装成 512 Provider tokens。
3. 提示模型删重复叙述、压缩路径说明，保留关键约束、失败／测试的真实状态和下一步；不得把“待验证”改成“已通过”。禁止任意截断、直接删除尾部字段或制造空摘要来强行通过。结构检查不等于语义保真，原始 refs 保持可回读，人工审查另验。
4. 每个 intent 共用一个 repair 额度；修复 segment 后用修复后的归一化摘要参与 merge，并保存来源映射。若后续另一段／merge 再超限，不追加第二次 repair。最后一次发布校验失败也受同一额度限制。
5. 发送前复用共享 admission、TaskBudget、剩余时间和人民币 Provider guard；修复用量计入同一 trial。保持 bounded exploration 已有最终回答预留，不借修复重置 Agent 步骤、工具次数、时间或总用量。预算不足不发送，单列 `repair_budget_unavailable`；新请求不是重复 trial。
6. 原有宽泛 `ValueError` 捕获改为结构化结果传播，区分 `summary_schema_invalid`、`summary_capacity_exceeded`、`summary_repair_exhausted`、`mandatory_context_overflow`、`merge_input_overflow`、`repair_budget_unavailable`、`compression_usage_unknown`。底层网络／状态错误继续保留原类型，不包成普通容量暂停。
7. 硬压缩失败保持原 checkpoint 并暂停；软压缩失败仅在原窗口通过完整共享 admission 时可延后。同一来源指纹的失败不能每轮再试一次；来源变化后才能进入新的 compaction intent。保留现有 backoff，并记录失败原因。

**Tests / Done When**：两条真实夹具首次失败后由 Fake Provider 提供短摘要可继续；第二次仍超限明确停止；先 segment 修复、后 merge 再超限总调用不超过 6；非法 JSON、tool calls、截断及未知用量不触发 repair。原始 TODO、用户约束、笔记、历史 refs 和失败测试状态不会因发布被改写；软失败无合法继续窗口时必须暂停。

### CPR-04：修复请求持久化与计费幂等

**Goal**：在任意 repair 崩溃点恢复，都不能重发已完成请求、重复结算或覆盖旧账本。

**Depends on**：CPR-03 的状态接口；与 CPR-03 一起完成后才算运行时修复交付。

**Files / Symbols**：`context/models.py::ContextCompactionIntent`、`providers/base.py::ProviderRequest`、`persistence_contracts.py`、`persistence.py`、Runtime 请求冻结／回执提交／checkpoint；`evaluation/retrieval_cny.py::CnyTrialProvider`；`tests/integration/test_provider_persistence.py`、`tests/integration/test_context_recovery.py`、`tests/unit/test_retrieval_cny.py`。

**Changes**：

- Intent 增加向后兼容的策略版本、repair 状态（unused/prepared/committed/failed）、原响应 ref、完整冻结 repair request、输入指纹、测量结果、被替换阶段及最终接受响应 ref。新字段默认按 legacy 解释并从旧序列化排除；旧 pending 按旧协议恢复，新策略不得应用于旧 request ID。
- `compression_part` 在 ProviderRequest 和持久化契约两处共同支持 `repair`。请求身份由 intent 加阶段生成，满足 ID 长度上限；同一 intent 仅一个 repair 身份。SQLite 现有该字段为文本，优先复用现有唯一键；若需要迁移必须有迁移测试，不能仅改 Python 正则而漏掉回执身份校验。
- 持久化顺序：冻结来源与原响应 → 持久化 repair 请求 → 调用 → 提交回执 → 按 request ID 结算 → 记录接受结果 → 原子发布新窗口。中间失败不能先清 intent 再构造新请求。已提交结果先走现有回执读取，不能再次经过网络发送。
- CnyTrialProvider 当前构造时 `spent=0`、请求列表为空，直接恢复写入可能覆盖同路径 receipts。恢复时须加载并校验既有 receipts 的 trial／binding／价格协议／cap，重建已结算占用；写入沿用原子落盘，不能以新实例清零费用。
- `reserved/unknown` 请求无可信完成回执时不自动重发；保留保守占用。若 CNY 已结算而 Runtime 缺响应正文，不仅凭 usage 伪造成功，标记恢复不确定并暂停该 trial。批次能否运行尚未开始的 trial，继续服从冻结的未知用量策略。
- Runtime usage、CNY receipts 和批次 ledger 通过请求／trial 身份对账。receipt 重读可重复，费用结算和 epoch 提交只生效一次。不得修改原实验目录来测试恢复。

**Tests / Done When**：在请求冻结后、网络响应后、回执提交后、费用记录后、epoch 提交前后分别注入中断；重复恢复无额外已知请求发送、无重复扣费、无原账本覆盖。未知用量仍保守占用；旧 checkpoint 和旧 request 身份回归通过。

### CPR-05：统一失败分类与实验门槛

**Goal**：runner、summary、诊断报告对同一个 trial 得到一致的可靠性结论。

**Depends on**：CPR-03 的结构化事件。

**Files / Symbols**：`evaluation/retrieval_scoring.py::runtime_failure_attribution`、`evaluation/retrieval_improvement.py::batch_gate`、`benchmarks/run_retrieval_improvement_agent.py`、现有交付审计生成逻辑；`tests/unit/test_retrieval_scoring.py`、`test_retrieval_improvement.py`、`test_retrieval_runner.py`。

**Changes**：

- 增加共享的版本化 `TrialAssessment`，至少区分 `failure_category`、`runtime_reliability_ok`（true/false/unknown）、`scorable`、`stop_batch`、`reason_code`。报告与批次门槛消费同一结果，不各写字符串判断。
- 判定以完整请求／compaction 生命周期为单位：第一次超限但 repair 成功属于已恢复事件，不按内部失败停止；必须能关联到成功发布，不能仅因出现一条超限事件就判失败，也不能仅因最终有答案就抹去尚未解决的故障。
- 内部压缩失败包括无效摘要、修复耗尽、预检查与最终 admission 不一致；与状态一致性、证据身份损坏、语料漂移、评分泄漏一样，立即停止本修订剩余试验。模型最终答案缺失／错误属于质量问题，不自动等于内部故障。
- 明确允许的容量／费用停止与内部故障分开。`repair_budget_unavailable` 可为受控资源停止，但报告同时保留超限次因，不能宣称“压缩修复已验证”。`mandatory_context_overflow` 必须有强制内容无法 admission 的计量证据。无法归因的 paused 为 unknown，不能默认为可靠。
- 继续使用原基础设施门槛：连续三次基础设施／未知用量故障停止；至少十次后故障率超过 10% 停止。统一 `infrastructure`／`infrastructure_failure` 等名称的映射，避免命名不一致漏算。
- 总结分别输出 `schedule_complete`、`runtime_reliability_gate`、`scorable_gate`、`quality_gate`；最终 `stage_gate` 取当前阶段全部必要条件。缺行、重复 trial、缺回执／无法分类均不能显示完整通过。E1a 不要求有检索收益，但要求压缩修复已可验证且没有未解决的压缩暂停。
- 保留原始 v1 summary。对旧九次仅输出单独的 v2 诊断视图：依现有事件／回执将两次超限识别为内部压缩失败；旧记录证据不足则 unknown，不改写历史状态和分数。

**Tests / Done When**：原九条数据新诊断门槛为 false；各组仍为 2/3、2/3、3/3 可评分，不能因此覆盖可靠性失败；只有一条成功结果、缺回执、重复 trial、普通资源停止、修复成功、修复耗尽都有测试。检查 `stop_batch` 与最终阶段通过不再是同一概念。

### CPR-06：冻结新实验协议与预算连续性

**Goal**：让新的 E1a/E1b 可以按固定规则执行，费用不因换输出目录或修订号而重置。

**Depends on**：CPR-01 至 CPR-05。

**Files / Symbols**：`benchmarks/run_retrieval_improvement_agent.py::verify`／`_run_locked`、`evaluation/retrieval_improvement.py`、`evaluation/retrieval_cny.py`、既有 lock／ledger 接口；`tests/unit/test_retrieval_runner.py`、`test_retrieval_cny.py`。

**Changes**：

1. 增加 `retrieval-improvement-deepseek-cny-v2` 协议分支，保留 v1 校验；不全局放松授权检查。冻结源码、策略、提示词、schema、评分版本、完整 Provider binding、语料／题目摘要、三组工具配置和预算。策略在 A/B0/B1 中完全相同。
2. runner 从合法阶段白名单生成固定清单。E1a 为 `agent-d01/p01/r01` 各 A/B0/B1 一次；E1b 为原方案其余三个开发题各 A/B0/B1 一次，启动前解析确切题目 ID 并冻结。禁止通过任意传入 schedule 扩大题量。
3. 输出写到 `.patchloop/retrieval-improvement-deepseek-cny-v2/E1a/`、`E1b/`；trial 身份带修订／阶段。旧试验永不覆盖；改变代码后另建修订，不在同一九次清单里替换失败样本。
4. 为同一个 25 CNY 预算建立连续账本。新账本导入 v1 已占用金额及其文件哈希／来源身份，防止重复导入；后续阶段复用同一总账或通过可校验 parent snapshot 承接。禁止每个目录重新获得 25 CNY。
5. `--check-only` 验证配置、回归报告、来源账本、剩余预算和清单，不读取模型密钥、不发送请求、不写付款授权。真实执行所需的新授权记录必须对应修订后的确切源码与清单，不能复制 v1 的 approved 字段绕过冻结。
6. 导出统一逐例表：正常／修复请求次数、segment/merge/repair、软失败延后、容量与可靠性原因、实际 API 用量、本地预算、各类成本、可见证据组、最终引用、可评分性。费用和调用次数必须包括失败压缩及 repair。

**Tests / Done When**：v1 可只读审计；v2 三组策略一致；未经冻结的代码／模型／题目更改被拒绝；新旧阶段费用连续；预算不足时停在未开始 trial 前；离线 `--check-only` 零网络调用。

## 4. 后续实验

### 4.1 E0：本地、零模型费用

先完成上述单元／集成回归及两条失败响应重放，再做一次全流程 dry run：九个模拟 trial、至少一个成功 repair、一个 repair 耗尽、一次未知用量、一次恢复。分别核对停止位置、summary、receipts 和 ledger；故障场景使用独立夹具，不要求单个批次忽略门槛执行到底。

对原 B1 `agent-p01` 做只读链路诊断：缺少的两个 gold 证据组是否进入候选、被呈现、被实际请求送入模型、在 compaction 后仍可回读、最终是否被引用。gold 只用于离线评分。证据不足记 unknown，不将问题预先归为检索或压缩；本轮不据此改排序。

E0 必须通过后才冻结 E1a。离线重放证明机制成立，不能证明真实模型会生成足够短且保真的摘要。

### 4.2 E1a-v2：复验运行时并保留三组对照

| 项目 | 冻结要求 |
| --- | --- |
| 样本 | 同三个已暴露开发题，A/B0/B1 各一次，共 9 次；串行，不单独追加失败题 |
| 检索配置 | A 基础工具；B0 原增强检索；B1 evidence_v1；呈现与 bounded_v1 探索策略保持一致 |
| 模型 | 沿用本次已冻结的 DeepSeek binding；确切版本和 generation 配置以新 lock 为准，不与旧 local-openai 成绩混算 |
| 执行预算 | 每 trial 16 Agent steps、600 秒、40 次逻辑工具调用、64,000 上下文、1,100,000 累计输入、32,000 累计输出、16,000 工具输出字符；不因 repair 增加预算 |
| 重试 | 传输自动重试 0；每 compaction 最多 1 次语义 repair；压缩请求均进入调用和成本统计 |
| 可靠性门槛 | 9 个计划 trial 齐全、无内部可靠性／证据身份故障、无未解决的压缩暂停、无未知归因；出现内部故障立即停止本修订 |
| 可评分门槛 | A/B0/B1 各至少 2/3 可评分；与可靠性条件同时满足 |

额外逐条审查所有 repair 前后摘要：约束／路径／未完成工作是否丢失，失败测试是否被说成通过，不确定结论是否被改成事实。保存原响应、修复响应、最终发布块和原历史 refs；不得只凭 JSON 合法宣布保真。

E1a 报告比较 v1/v2 的完成情况、压缩失败数、修复次数、成本和证据覆盖；样本少且经过暴露，只作诊断，不宣称统计显著。v1/v2 差异仍包含模型随机性，不能把全部差值归因于补丁。

如果九次均未实际触发 repair：如实标记真实 repair 路径未覆盖；E0 可证明边界处理，但不能声称已真实验证。是否另设针对性试验需要形成单独清单和预算，不偷偷追加或调低阈值逼出 repair。

### 4.3 E1b 与 E2 的推进条件

E1a 全部门槛通过，且新阶段清单与费用范围已获得相应授权后，才执行 E1b 的另外九次。同一个 v2、同一模型与预算合并六个开发题；不得拿 v1 的成功结果拼接为 v2 样本。

沿用原方案的 E1b 门槛：三组各至少 5/6 可评分；由独立盲评确认 B1 完整成功数不低于 A 和 B0，且相对至少一组多成功一题，或在至少三个共同成功题上输入 token 中位比不大于 0.80、质量不退化。机械证据覆盖不能替代盲评成功数，评审冲突和未决项须保留。

E1b 通过后再准备 E2 的新题、审查及独立冻结；本文不授权运行 E2。开发题和旧 48 次已经暴露，不恢复为保留集。若运行可靠但无检索收益，先依据缺失证据链设计下一轮检索改进，不能通过扩大预算或反复抽样寻找正结果。

### 4.4 费用与执行边界

- 沿用当前实验 **每 trial 2.75 CNY、累计 25 CNY** 的上限。旧 Runtime 的美元辅助字段保持原单位，不与人民币相加，不用旧美元授权扩大本轮预算。
- 截至原 E1a，占用为 **0.49045772 CNY**（含先前预检的保守占用），剩余 **24.50954228 CNY**。这些是冻结协议估算，非账单核销或未来价格承诺。
- 九次上限合计为 24.75 CNY，已经略高于当前剩余，因此不能预先保证新九次在最坏情况下全部可运行。按既有规则逐 trial 预留 2.75、结算后再检查下一例；不足即停止并标记阶段未完成，不挪用未知用量占用或自动提高总额。E1b 同样承接实际剩余。
- 运行前核验本次价格协议和适用时段；不适用则停止更新协议，不静默使用旧价。预检、segment、merge、repair 和失败请求都计费；用量未知继续按冻结策略保守占用，不重发同一 trial。
- 本文编写不消耗服务器或模型。后续密钥沿用加密 SSH stdin 进入进程内存的方式，不将认证内容写入回执。SSH 连接遵守仓库的有限重试规则。

## 5. Final Verification

开发顺序：CPR-01 → CPR-02 → CPR-03／CPR-04 → CPR-05 → CPR-06 → E0 → 冻结并执行经授权的 E1a。CPR-03／04 是同一完整交付，不能只实现内存里的修复循环就进入真实实验。

使用仓库 Python 3.12+ 开发环境，最终针对性回归命令：

```powershell
python -m pytest tests/unit/test_compression_contract.py tests/unit/test_context_builder.py tests/unit/test_context_admission.py tests/unit/test_prompt_cache_coordinator.py tests/unit/test_persistence_contracts.py tests/unit/test_retrieval_scoring.py tests/unit/test_retrieval_improvement.py tests/unit/test_retrieval_runner.py tests/unit/test_retrieval_cny.py tests/integration/test_provider_persistence.py tests/integration/test_context_recovery.py tests/integration/test_runtime_reliability.py tests/integration/test_retrieval_experiment_runtime.py tests/e2e/test_layered_context_runtime.py
```

`test_compression_contract.py` 由 CPR-01 新增，其余为现有测试路径。再运行仓库既有 lint／类型检查，对修改范围消除新增问题；旧失败须记录，不以跳过测试代替验收。

最终交付：代码与回归结果、两次原失败的重放记录、类型化预算／失败事件、恢复及费用幂等证据、新冻结清单与零费用预检结果。真实试验完成后另交逐例分析和门槛结论；未执行或被预算／连接阻塞的阶段明确写未执行，不预填通过。

开发与 E0 当前无阻塞。真实 E1a/E1b 依赖通过回归、修订后精确冻结及对应执行授权、服务与预算条件；这些不阻塞本地实现。
