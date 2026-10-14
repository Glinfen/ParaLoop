# P3：批量工具结果预算与任务结束机制修复方案

日期：2026-10-14。状态：TASK-01 至 TASK-06 已实施；交付复核发现的分页回读、来源截断标记问题已修复并通过专项回归；真实模型 smoke 未执行。本轮只处理 P3-06 暴露的两个运行时问题及其交付复核缺口，不调整摘要策略、Jedi 或 benchmark 评分规则。

## 1. Goal

1. 多个工具在同一轮返回大量内容时，先保存观察，再按整批预算发布可恢复的结果；可通过缩减工具正文解决的压力，不应直接阻塞上下文压缩。
2. 计划全部完成、测试命令成功，只更新执行事实。正常任务由模型读取结果后提交最终回答，运行时不再代替模型生成完成结论。

本方案提高任务继续执行的可靠性，并消除提前结束的控制流。它不承诺解决隐藏测试、需求范围判断、摘要语义保真或自编测试与实现共享错误假设的问题。

### 1.1 已确认的问题

依据：本地归档 `.patchloop/p306-20261013/analysis/evidence/manifest.json`、对应原始 trace、冻结的 `source-retry-v3`，以及当前工作区实现。

| 问题 | 已确认事实 | 本轮修复边界 |
| --- | --- | --- |
| Xarray-3095 的 A/B 空补丁 | 使用 `append_only/harness_v1/recovery_v1`；A 一批 8 次读取、B 一批 6 次读取后，未发送结果成为重建必须保留的尾部，触发 `insufficient_rebase_headroom`；没有开始摘要请求 | 整批发布限长接入 harness 路径，并在请求准备阶段校验重建容量 |
| 批量保护接入缺失 | `context/tool_batch.py::bound_tool_batch` 已有整批 4,000 本地单位、16,000 字符限制，但 Runtime 调用只在 `layered_v1` 分支 | 扩展现有抽象，不新建第二套输出裁剪器 |
| 自动结束过早 | `_verified_plan_completion_summary` 在所有计划项完成、存在修改且修改后最后一次测试成功时，直接 `_complete(..., completion_reason="verified_plan")` | 删除这个自动完成分支，保留模型最终回答路径 |
| 验证事实与正确性混淆 | 现有 `verification_summary` 已保留 `coverage/task_correctness=not_assessed`，但自动结束路径没有据此区分证据强度 | 复用已有报告，不新增正确性裁判或“测试通过即已解决”的字段 |

A 的观察值为：候选输入 26,785、必须保留内容 20,608、摘要预留 5,913、普通输入上限 23,653，均为 PatchLoop 本地估算单位，不是 Provider 实测 tokens。B 的软选档没有改变这类故障的根因。

## 2. Design

### 2.1 成熟设计的取舍与来源

调研日期同文档日期。Codex、Claude Code 依据官方公开说明；DeepSeek Harness 依据本地 `D:/codes/git/deepseek-harness` 的提交 `5badb15009`。未运行三个外部 agent 的同题对照，不把其机制写成已验证的解题优势。

| 来源 | 可确认的机制 | PatchLoop 采用方式 |
| --- | --- | --- |
| [Codex 官方工具输出指南](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide#tool-response-truncation) | 工具结果有独立输出上限，超出时保留部分内容并标明省略；指南给出 10k tokens 和头尾截取示例 | 采用“先限工具观察，再交给模型”的原则；复用本项目已有 4,000 单位批量上限，不照搬其数值或对所有结构化结果切中间 |
| [Codex agent loop](https://openai.com/index/unrolling-the-codex-agent-loop/) | 工具结果进入下一次推理；由模型产生最终回复结束正常 turn | 取消计划/测试触发的自动成功出口，回到既有 `provider_final` 路径 |
| [Claude Code 上下文管理](https://code.claude.com/docs/en/how-claude-code-works#when-context-fills-up) | 先清理旧工具输出，需要时再摘要；反复压缩仍迅速填满时停止，避免无限循环 | 本轮采用“确定性缩减后重新计量”和有限恢复；不直接照搬旧消息清理，以免破坏 PatchLoop 已提交前缀 |
| [Claude Code Stop hooks](https://code.claude.com/docs/en/hooks#stop) | 模型结束与外部停止检查是不同环节；停止检查可以要求继续，并有防循环控制 | 区分最终回复与验证事实。本轮不引入 Stop hook 系统、强制复审轮次或审核模型；已有预算/检索复审约束继续有效 |
| [DeepSeek Harness 工具裁剪](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009/packages/compaction/compaction-tool-result-pruner/src/index.ts)、[spill-policy](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009/packages/spill/spill-policy/src/index.ts) | 模型可见结果与持久来源分离，过长结果可以缩减并通过保存的来源恢复 | 复用 SQLite Raw History、`read_history`、工具结果 envelope，不引入文件旁路存储或新的数据库 |
| [DeepSeek Harness 压缩入口](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009/packages/compaction/compaction-basic/src/index.ts)、[结束条件](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009/packages/core/agent-loop/src/agent.ts) | 通用配置先裁剪再计量；主循环允许模型无工具调用的回复结束 | 复用确定性降载和模型结束机制，不新增压缩算法 |

DeepSeek Harness 的 [sdk-minimal](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009/packages/bundle/sdk-minimal/README.md) 明确不含压缩。上表的通用配置能力不能当成其 benchmark 成绩的归因。Claude Code 没有公开足够源码来确认整批工具预算算法，本方案的批量容量分配是对 PatchLoop 现有能力的扩展。

### 2.2 固定决策

- 输出修复覆盖 `harness_v1` 的直接摘要和软选档两种模式；与 `layered_v1` 共用分配器，保持后者的证据编号、分页与工具契约。其他历史优化模式不主动迁移。
- 不通过开启 `layered_context`、切换 `exploration_policy` 或强制 `bounded_evidence_v2` 来接入：这些开关还控制 TODO、只读探索和证据协议，不能作为预算修复捷径。
- 保留当前单工具限制及整批 4,000 本地单位/16,000 字符上限；动态剩余空间可以降低额度。单位仍使用 `ContextEngine`，不新增 tokenizer，不改变 Provider 生成额度。
- `uncompressed_v1` 对照仍只使用统一的单工具/静态批量限制，不因累计历史接近窗口而进一步缩减新结果，不触发摘要；到硬边界按原规则停止，避免改变无压缩对照的含义。
- 正文可缩减，调用身份、结果成功/失败、关键诊断、执行事实与来源可恢复性不能伪造或静默丢弃。`capture_incomplete` 与“模型可见内容被缩减”必须区分。
- 同一 epoch 中只调整尚未提交的工具结果。已提交前缀、assistant 工具参数、用户消息和 reasoning/replay 信息不变。历史压缩仍走现有 epoch 切换。
- 去掉 `verified_plan` 自动结束，不增加新默认开关或旧行为回退。旧日志仍可读取；旧任务已完成的事实不被改写。
- 不把测试覆盖率、隐藏测试成功率或“模型一定继续检查”作为工程验收条件。不新增自动判定语义正确性的流程。

### 2.3 修改后的流程

```text
执行工具组 → 按现有事务提交实际结果/Raw History
           → 共用批量分配器生成有界观察
           → 更新执行状态与计划事实，不自动完成
           → 保存 checkpoint

准备下一次请求
  → 正常请求与压缩重建空间预检
  → 若压力来自未提交工具正文，执行一次确定性重新分配
  → 重新计算候选、重建预算和压缩决策
  → 可以直接发送：正常发送
  → 需要压缩且可重建：沿用已有压缩流程，再发送
  → 最小回执仍放不下：记录具体不可缩减项，按既有预算暂停路径退出

模型读取观察
  → 继续调用工具：继续 loop
  → 有效最终回答：沿用 provider_final 完成
  → 预算耗尽/中断/错误：沿用已有非成功出口
```

本轮不在失败后扩大窗口、不重新执行已完成工具、不偷偷缩小摘要硬上限，也不循环请求 LLM 来解决确定性的容量问题。

## 3. Implementation Tasks

### TASK-01：把既有整批结果限长接入 harness

**Goal**

让 harness 的普通工具组也经过统一的批量保护，保证裁剪之后仍能理解结果与恢复来源。

**Files / Symbols**

```text
src/patchloop/context/tool_batch.py
  bound_tool_batch、现有 envelope 构造与分配逻辑
src/patchloop/runtime.py
  _advance_once 工具执行循环、_execute_or_replay、_commit_claimed_effect
src/patchloop/persistence.py
  commit_tool_result、commit_effect、list_task_history、read_history
src/patchloop/tools/history.py
src/patchloop/evaluation/coding.py、src/patchloop/cli.py
  仅核对相关工具注册，必要时补齐恢复入口
tests/unit/test_tools.py
tests/integration/test_context_history.py
```

**Changes**

1. 将 Runtime 中只对 `layered_v1` 生效的批量发布入口提取成共享步骤，接入 `harness_v1`。复用 `bound_tool_batch`；调用和返回的 tool result 必须一一配对、顺序不变。
2. 将批量函数内部的“结果归一化/保护字段提取”和“正文额度分配”分开为可复用的纯函数。保留现有公开调用方式及默认上限；允许请求准备阶段对已发布但未提交的 envelope 再次分配正文预算。不要创建第二份工具类别限额表。
3. harness 也按完整行/完整列表项分配正文；来源行号、分页游标、引用 ID、验证事实不得用递归字符串截断破坏。对于已有 `bounded_v1`，保持当前连续文件页与不可分割证据片段规则。没有可容纳的正文单元时返回完整回执，明确正文省略。
4. 优先复用已经持久化的工具结果。`recovery_v1` 的普通调用与 effect 提交路径都必须能够兑现 `history_ref`；只补齐确实缺失的归档参数传递，不改变 effect 确认和重放语义。不能为了归档把 harness 设置成 layered。
5. 返回可读引用前检查记录可读且 `read_history` 可用。存储配额耗尽或兼容模式没有存储时，保留实际可见输出，标记来源不可恢复/采集不完整，不宣称完整内容已保存，不输出假可读链接。恢复不了的内容也不能绕过输入硬上限。
6. 保护 `_tool_contract`、verification 和诊断字段。`run_tests` 保留命令执行结果及输出归档入口；失败结果保留错误码与下一步信息。对超长不可缩减元数据，继续使用明确的 envelope-unfit 错误，不伪造成功或空结果。
7. 单工具规范化和整批发布不能重复统计同一次省略；截断计数以最终可见结果为准。保留 `context.tool_batch`，增加策略、预算、原始/发布长度和省略调用数等标量；不重复写入完整 Raw History。

**Tests / Done When**

- 用同一 FakeProvider 场景分别测试 harness 直接摘要、软选档及 layered：一次 8 个大 `read_file` 结果，完整回执可容纳时，整批限制生效。
- 所有结果保留 call ID；合法 JSON、脱敏、失败契约和测试命令事实不变；能从真实 `read_history` 回读被省略的已采集内容。
- 混合读文件/失败结果/测试结果时，成功与失败不能因正文省略而改变；不可读归档不能伪装成可恢复。
- 已有连续文件页、来源哈希、超长保护字段拒绝用例继续通过。

### TASK-02：在请求准备时补齐重建容量预检与一次性降载

**Goal**

同时约束普通请求与压缩后重建请求，修复“发送限制通过、重建预留不足”的落差。

Depends on: TASK-01。

**Files / Symbols**

```text
src/patchloop/runtime.py
  _prepare_append_only_window、checkpoint、工具批量发布步骤
src/patchloop/prompt_cache/coordinator.py
  PrefixBudget、observe_append_only_rebase
  estimate_append_only_mandatory_rebase_tokens
  decide_append_only_compression、_retained_compression_tail
  _prepare_append_only_compression、complete_append_only_compression
src/patchloop/context/tool_batch.py
src/patchloop/providers/context_budget.py
  admit_context（复用，不新增预算算法）
tests/unit/test_prompt_cache_coordinator.py
tests/unit/test_failure_evidence.py
tests/integration/test_harness_baseline_smoke.py
```

**Changes**

1. 保留工具执行后的静态整批限制；最终动态判断放在 `_prepare_append_only_window` 已得到实际工具 schemas、publication candidate 和 `PrefixBudget` 之后。不得仅用 Provider 最大窗口作为 `fits` 条件。
2. 将重建容量的计算提取为 Coordinator 中的纯预览，供 Runtime 预检和 Coordinator 的最终校验共同调用。计算必须包含：固定 root、工具 schemas、完整未提交非工具消息、工具回执、实际内存快照、摘要硬上限、摘要包装，以及会被保留的旧历史尾部。
3. `_retained_compression_tail` 当前至多保留 ordinary limit 的 16%，但旧预检没有单独计入它。提取其选取逻辑，在预览和实际重建中使用同一函数、相同来源边界和完整工具组规则。不得同时重复计入已包含在 root/摘要中的消息；epoch ID 的包装计量沿用现有保守长度约定。
4. 容量约束采用当前严格边界：上述完整重建估算必须小于 `ordinary_limit`。摘要预留使用 `budget.summary_limit`，不是软档位；普通发送、摘要请求本身仍分别通过现有 `admit_context` 和 Provider 容量校验。不得新增第二套 M/C/W/G 换算。
5. 若候选未达到压缩触发条件且可发送，不因假设中的远期压力额外缩减。若需要压缩且未提交正文占用导致预留不足，允许在 `last_submitted_message_count` 之后进行一次有界再分配，然后重新计量并重新调用原有决策器。
6. 处理范围是完整 unsent suffix，不只最后一个工具结果：按 call ID 映射待缩减 tool message，保留夹在其中的 assistant/user 消息与调用次序。复用 TASK-01 的分配器，按 round-robin 分配正文；重新分配不得恢复此前已省略的正文或扩大结果。
7. 若重建空间本来充足而只是旧历史累计过长，直接沿用压缩，不把新结果一律降为最小回执。与“把全部旧历史计入新工具 fits 后只剩空回执”的行为区分。
8. 若最小回执仍不能满足预览，按既有 `ContextBudgetError` 暂停，并细分诊断：固定 root/schema/publication、工具参数/非工具尾部、最小回执，哪部分不可容纳。单独的快照超限不能误报成工具正文问题。分配器返回 minimum 不表示预算已经通过，调用方必须再次确认。
9. 只运行一次确定性降载流程；没有体积减少或仍不满足容量时直接明确退出。不新增 LLM 重试循环，不用上下文清空或丢掉某个 tool result 来继续。

**Tests / Done When**

- 从 Xarray-3095 的失败结构构造可提交的小型合成回归：24,000 本地窗口、8 次读取、固定内容占用与未提交尾部压力接近原记录；直接摘要与软选档都能继续到下一次普通模型请求。允许裁剪后直接发送，或成功压缩后发送，不强求固定摘要次数。
- 断言普通请求及最终重建请求均满足真实预算，不能只断言 helper 的布尔值。
- 覆盖“普通发送装得下但重建加摘要装不下”“正文可缩减”“只有旧历史过大”“最小回执/工具参数已超限”“快照单独超限”五类不同原因。
- 保留尾部接近 16% 上限时，预检通过不能因为漏算尾部或包装而在重建阶段再次超限。
- 无正文可降载时不发无意义摘要调用；先前已提交前缀 fingerprint 完全不变。

### TASK-03：让降载遵守 checkpoint、请求重放与原始证据边界

**Goal**

确保断点恢复不会重复执行工具、改写已发送输入，或把模型可见裁剪伪装成历史原文。

Depends on: TASK-02。

**Files / Symbols**

```text
src/patchloop/runtime.py
  _prepare_append_only_window、_checkpoint、_persist_checkpoint、恢复入口
src/patchloop/prompt_cache/coordinator.py
  AppendOnlyPromptState、请求边界与 fingerprint 校验
src/patchloop/persistence.py
  RuntimeCheckpoint、现有 Provider 请求持久化
tests/e2e/test_checkpoint_resume.py
tests/integration/test_harness_baseline_smoke.py
```

**Changes**

- 在冻结新的普通请求或压缩 preparation 之前完成降载，将最终候选消息写入 checkpoint。复用已有请求幂等 ID、事务与 fingerprint 机制，不另建降载状态机。
- `replay=True` 且已有请求、或 `compression_request_id` 已存在时，先按原请求恢复，不对在途输入重新裁剪。请求结果未知时继续沿用现有不确定性处理。
- 旧 checkpoint 若只含尚未提交的大工具结果，可以从保存的消息/结果迁入有界展示；不重跑工具。已经冻结的旧压缩请求按旧 preparation 完成，不追加新的预算断言导致历史请求无法重放；新准备的请求使用新预检。
- Raw History、tool execution result、ValidationRecord 保持原义。降载只更新模型输入视图；审计事件记录其来源与前后长度。相同输入恢复后应得到相同发布消息，不能每次恢复继续裁掉一半。
- 新增可选审计字段提供旧数据默认值；不改写已归档实验。若内部 preparation 需要记录新的计量字段，读取旧 preparation 时必须保留原算法版本/旧值语义，禁止静默重算在途请求。

**Tests / Done When**

- 故障点覆盖：工具结果已提交但批量发布未完成、降载 checkpoint 已保存但模型请求未发出、压缩请求已冻结但任务被中断。
- 每个工具的外部执行次数为一次；恢复后的来源可读；已发送请求内容一致；同一 checkpoint 重复恢复不继续缩减。
- 原有写入去重与摘要复用用例保持通过。用本地 FakeProvider/故障注入验收，不需要服务器。

### TASK-04：移除计划与测试触发的自动结束

**Goal**

让模型有机会消费最后的观察并自行决定继续或给出最终回答。

**Files / Symbols**

```text
src/patchloop/runtime.py
  _verified_plan_completion_summary、工具循环结束分支
  SYSTEM_PROMPT、provider_final 分支、_complete
src/patchloop/verification.py
  复用 verification_summary / REVIEW_NOTE，不新增正确性判定
tests/e2e/test_calculator_repair.py
tests/integration/test_verification_runtime.py
tests/e2e/test_checkpoint_resume.py
```

**Changes**

1. 删除 `_verified_plan_completion_summary` 及其自动 `_complete` 调用；计划工具只维护状态。全部计划项完成后，仍按正常 loop 保存观察并请求模型。最终回复与工具调用同批出现时，先按已有工具路径处理，不能提前完成。
2. 复用当前有效、非空、无工具调用回复的 `provider_final` 分支及已有响应错误处理，不新增 `finish_task` 工具。保留现有检索实验的有限 completion review，不把它扩展成所有编码任务的强制二次审核。
3. 正常最终回复仍可报告未解决事项或验证限制。`TaskStatus.COMPLETED` 表示本次正常执行结束；官方 `resolved`、测试事实、任务正确性仍分别记录，不由最终回答的自我声明推导。
4. 调整 SYSTEM_PROMPT 中“相关测试一通过就收尾”的表述，明确测试证据只覆盖实际执行范围。要求结束前对照原始请求、变更 diff 和已有验证证据，发现具体缺口才补充检查；无缺口即可回答，避免强制加测或无限自我质疑。
5. 不延长步数/时间/token 预算。如果完成计划恰好用尽预算而模型尚未提供最终回答，沿用现有预算退出，不能用旧自动完成分支兜底。用户中断、审批等待与失败处理不变。
6. 历史 `completion_reason="verified_plan"` 仍可显示和分析，新运行不再生成该原因。更新依赖此快捷出口的 FakeProvider 脚本，提供真实的最终回复，不使用“脚本耗尽自动返回成功”掩盖控制流。

**Tests / Done When**

- 修改代码→测试成功→计划完成后，下一次请求确实包含最后观察；模型还能再读文件、修改代码或补测试，而不是已经完成。
- 最后返回明确回答时，`task.completed` 只出现一次且原因为 `provider_final`；最终文本来自模型。
- 测试成功后再次修改代码，报告仍显示需要重新验证；最终回复不把 `coverage/task_correctness` 改成已验证。
- 无测试的只读/说明任务可以正常结束；没有计划不意味着必须新建计划才能回答。
- 在原自动结束位置中断后恢复，不重跑已确认测试/写入；预算不足、中断、空响应不被转换成成功。

### TASK-05：保证历史分页经过批量限长后仍可回读

**背景 / Goal**

交付复核已复现：`harness_v1 + recovery_v1` 下，合法的 `read_history(limit=8000)` 返回 8,000 字符正文，但整个分页 JSON 超过单工具展示上限，分配器将其作为不可拆分对象省略，模型只收到 `success=true, output=null`。归档可读不等于模型能够回读，原有直接调用 Store 的检查不足以覆盖这条路径。

**Files / Symbols**

`src/patchloop/tools/history.py::ReadHistoryTool.run`、`src/patchloop/context/tool_batch.py::allocate_tool_bodies`；回归放在 `tests/integration/test_context_history.py`。

**Changes**

- 扩展现有自适应分页，所有 `read_history` 输出均提供实际 offset、页哈希和有效 limit；不要求切换到 `bounded_evidence_v2`。保留原有任务隔离、来源哈希和不可读归档错误语义。
- 分配器识别历史页，对可见 `content` 按现有减半规则缩小连续前缀；保留 `ref/hash/offset/capture_incomplete`，同步计算 `next_offset/page_sha256/complete`。只处理已读取的页，不重新执行工具或恢复此前省略的内容。
- 页身份和续读游标属于最低回执。正文空间不足时明确保留原 offset 作为续读位置，不能返回无游标的 `output=null`；最低回执也无法容纳时沿用现有预算拒绝。裁小页面后不得保留指向原整页的 `visible_source_output` 派生映射。
- 单工具上限、整批上限和动态重新分配共用同一逻辑；不递归截断任意 JSON 字段，不修改持久化的原始页和来源。

**Tests / Done When**

- 经 Runtime/FakeProvider 实际发送的 `limit=8000` 回读结果是合法非空页，模型按返回游标可读至 EOF；拼接内容与原归档一致，覆盖中文、引号、反斜线等序列化开销。
- 多页同批返回、动态重新分配仍保留来源、正确游标和页哈希；再次对同一视图分配不继续缩小。EOF 和采集不完整不能被误标为完整。
- 既有 framework 分页、证据消费者和缺失引用错误回归保持通过。

### TASK-06：保留来源已有的输出截断事实

**背景 / Goal**

交付复核已复现：`run_tests/run_command` 原始输出的 `output_truncated=true` 被批量入口统一覆盖成 `false`；本轮没有额外裁剪时，模型会误认为日志完整。

**Files / Symbols**

`src/patchloop/context/tool_batch.py::bound_tool_batch/allocate_tool_bodies/rebound_tool_batch`；回归放在 `tests/unit/test_tools.py`。

**Changes**

- 最终标记采用“来源已有截断或本轮正文省略”。初始普通回执默认为未截断，但命令输出中的原始标记不得重置；后续重新分配继续保留该事实。
- 不改变 `success/exit_code`、原始 ToolResult、ValidationRecord 或 `capture_incomplete`，不把展示截断等同于归档缺失。

**Tests / Done When**

- 覆盖命令来源已截断但本轮未裁剪、来源完整但本轮裁剪、两者同时发生、两者均未发生；验证再次分配后标记仍正确，原始对象不变。

## 4. Execution Order

TASK-01 → TASK-02 → TASK-03；TASK-04 可独立实施。最后组合验证两条修复路径。

交付复核后，TASK-05 与 TASK-06 在现有实现上局部修复；仅补跑分页、批量分配及其直接消费者，不重跑已通过且未受影响的结束机制或服务器实验。

不修改第三阶段其他组件默认值，不覆盖正在工作的未提交文件。实现时以当前工作区为基线增量修改，不回退到实验源码快照。

## 5. Final Verification

### 5.1 本地工程验收

优先在已有测试文件增加关键行为用例。按 Task 运行相关节点，最终组合检查仅补跑尚未覆盖的组合场景；全量测试留给 CI。

```powershell
uv run --frozen pytest tests/unit/test_tools.py tests/integration/test_context_history.py
uv run --frozen pytest tests/unit/test_prompt_cache_coordinator.py tests/unit/test_failure_evidence.py tests/integration/test_harness_baseline_smoke.py
uv run --frozen pytest tests/e2e/test_calculator_repair.py tests/integration/test_verification_runtime.py tests/e2e/test_checkpoint_resume.py
```

以上是文件级范围；执行时可用节点选择避免重跑未受影响用例。`pyproject.toml` 默认排除 `full_evaluation`，本轮不新增全量评测要求。

组合场景：一次大读取组之后，能够继续模型调用、修改、验证、更新计划并给出最终回复。断言原始证据可恢复、所有请求通过预算校验、计划工具没有触发任务完成、已有 effect 没有重复执行。至少参数化直接摘要与软选档；layered 运行已有兼容回归。

### 5.2 后续真实模型 smoke（需用户另行授权）

本方案不自动启动服务器、真实模型或 benchmark。实现完成并通过本地验收后，申请一次受影响范围的 smoke：

- 批量上下文：优先使用固定大读取的工程场景，保证命中故障条件；再视需要重跑 Xarray-3095 的 A/B，使用新目录和新源码标识。自然轨迹未出现大批量读取不能算该机制已被验证。
- 结束机制：一个可快速验证的小型修复任务，观察“测试/计划完成→模型继续收到结果→最终回答”的完整过程。
- 新源码、prompt 和最终回复请求次数都会改变成本/轨迹，结果单独归档，不能回填原 P3-06 对照结果。

验收指标是预算阻塞消失、真实请求成功、结果可恢复和结束原因正确；不要求 Xarray 必须通过隐藏测试，也不将两处工程修复解释为组件解题率提升。

## 6. Blockers

None。现有代码、持久化层和本地测试条件足以实施。服务器与模型凭据只影响后续真实 smoke，不阻塞开发或本地工程验收。


## 7. 实施记录（2026-10-14）

- harness 与 layered 共用完整行、列表项和证据片段分配器；保留静态整批上限、验证事实、失败契约和可读来源检查。recovery 的普通结果及命令 effect 归档已接通，命令采集不依赖 layered 开关。
- 请求准备和 Coordinator 使用同一重建预览，计入摘要包装与完整旧历史尾部；未提交正文不足时只重新分配一次。固定内容、非工具尾部和最小回执不足分别报告，快照超限仍单独诊断。
- 降载保存模型视图，原始结果不变。新增八次读取回归覆盖直接摘要、软选档，以及结果提交后、降载 checkpoint 后、请求发送前的中断恢复；已有冻结摘要复用和写入去重用例通过。
- 已删除 `verified_plan` 自动完成入口。组合回归覆盖大读取后修改、测试、更新计划、模型最终回答；计划完成后可继续修改，步数耗尽不会自动成功。
- 分批执行了第 5.1 节相关测试文件，并补充无压缩对照、分配器属性和证据消费者兼容回归；最终相关用例通过。Windows 主机不支持符号链接，跳过对应 1 个既有用例。Ruff 与 diff 空白检查通过。
- 本轮仅使用本地 FakeProvider 和既有本地测试，未调用真实模型、服务器或 benchmark。第 5.2 节仍需单独授权。
- 交付复核：相关回归累计 143 通过、1 个 Windows 符号链接用例跳过；另行本地复现发现历史页被整体省略、原始截断标记被覆盖，补充为 TASK-05、TASK-06。既有回归通过不能替代这两项新增验收。

### 7.1 复核问题修复交付（2026-10-14）

- TASK-05 已完成。`ReadHistoryTool` 各输出策略共用自适应分页；批量分配及再次分配只缩小当前页的连续正文，保留来源、offset、采集状态，并更新页哈希、续读位置和完整性。零正文回执仍可定位原页，原始 ToolResult 与归档不变。
- TASK-06 已完成。移除批量入口对命令截断标记的重置；来源已截断、本轮额外裁剪及后续重新分配按逻辑或累计，完整输出仍为 `false`，不改变执行成功与归档采集事实。
- 新增 13 个参数化回归实例：命令截断组合 8 个、Runtime/FakeProvider 实际输入分页至 EOF 1 个、两种输出策略与两种来源长度的批量分页 4 个。修复前 7 失败、6 通过，修复后 13 全部通过。
- 兼容检查覆盖 `test_context_history.py`、`test_missing_history_recovery.py`，以及既有批量分配、连续文件页属性、分页证据计分和 `test_reduction_only_commits_without_provider_receipt` 节点，38 通过、1 个已通过 Runtime 分页用例按选择条件排除。其中 4 个新增批量分页实例在补充派生映射断言后重跑；本次合计 47 个不同用例通过。
- 已通过修改文件的 Ruff 检查及 `git diff --check`。Windows 使用 `uv run --frozen python -X utf8 -m pytest`，`--basetemp` 指向工作区 `.patchloop/` 下独立目录；不依赖此前有权限问题的系统临时目录。
- 仅运行本地工程回归，没有重跑未受影响的结束机制测试、真实模型、服务器或 benchmark。第 5.2 节 smoke 仍未执行。

新增缺陷回归可单独执行：

```powershell
uv run --frozen python -X utf8 -m pytest -q -p no:cacheprovider --basetemp .patchloop/tool-batch-followup-tests tests/unit/test_tools.py::test_command_batch_preserves_source_truncation tests/integration/test_context_history.py::test_harness_model_can_page_through_bounded_history tests/integration/test_context_history.py::test_history_batch_reallocation_preserves_page_cursors
```
