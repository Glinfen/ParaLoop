# P3-04 实验前置复验：长度预算分离与真实压缩续跑

日期：2026-10-08。状态：实验设计完成，尚未执行本轮准备、真实请求或服务器操作。

关联：[开发方案与离线验收](PHASE_3_CONTEXT_WINDOW_BUDGET_PLAN.md)、[保真实验及历史失败](PHASE_3_COMPACTION_FIDELITY_PLAN.md)、[第三阶段计划](PHASE_3_DEVELOPMENT_PLAN.md)。本轮验证 `separated_v2` 在真实模型上的行为，决定何时恢复原仓库检索实验；不新增数据集，不把本轮当作检索收益评测。

## 1. Goal

回答以下问题：

1. 实际端点是否接受 G=65,536，usage、reasoning continuation 和费用统计能否正确工作？
2. 历史失败来源在新预算、新近期保留布局下，能否经过一次选档和最多三次摘要尝试得到可发布 checkpoint？
3. 发布后是否真正继续推进任务，而非只生成一个合法摘要或立即再次压缩？
4. 同一任务连续多次压缩时，近期证据、用户约束、验证结论和未完成事项是否能够延续？
5. 如仍失败，主要限制来自 G、Q、W/M、来源结构、语义保真还是任务累计预算？

这轮同时变更了预算解释、生成额度和近期保留，属于新方案的工程复验。历史结果只作失败对照；不能把前后差异全部归因于提高 G，也不能据此宣称某个检索方案更优。

### 1.1 已有证据与尚未完成项

- [离线摘要](../.patchloop/context-window-v2-validation/summary.json)记录相关测试与静态检查通过，并有修复成功、W 超限拦截、三次耗尽后恢复三个 mock 场景。
- 同一摘要中的 `audit_export_runtime_sha256` 与 `final_runtime_sha256` 不一致。应在最终冻结版本重新导出这三条 trace；不因此重跑全量测试或旧付费实验。
- [端点状态](../.patchloop/context-window-v2-validation/endpoint-readiness.json)显示目标 G=65,536，当前能力声明为 8,192，真实请求为 0。它证明本地配置未就绪，不证明端点实际不支持 65,536。
- 最近实际实验沿用 `deepseek / deepseek-flash`，来源一的旧协议 A 和证据协议 B 均未发布，来源二及 Runtime 未执行。本轮沿用该实际模型路线；不因为更早会话提到 `local-openai` 而静默切换模型。
- 最新历史父账本是 `.patchloop/compaction-fidelity-agent-v2/ledger-cny.json`。报告剩余 15.78172944 CNY，含三个历史 unknown 条目的足额占用；本轮启动必须重新读取并验 hash，不能把这次记录当作实时余额。

### 1.2 当前执行器的实际边界

| 代码事实 | 对本轮的影响 |
| --- | --- |
| `tiered_compaction_experiment.prepare` 的 window-v2 分支只写 pending configuration/report，然后返回 | 目前不会生成可执行 protocol lock、来源清单、授权文件和阶段 schedule |
| `verify` 只识别 D1/runtime-single，非 fidelity 分支固定两个来源 | 新阶段不能只靠手写 authorization 文件直接运行 |
| `run_runtime_single` 固定 agent-p01/A，并从旧来源继承 TaskBudget | 旧累计输出可能小于 65,536；需显式冻结本轮任务预算 |
| `evaluation/retrieval_agent.py::run_agent_trial` 尚无显式 `context_budget_policy` 参数 | 新 Runtime 实验必须补齐 v2 策略传递，不能默认为 legacy |
| 现有 `compaction_fidelity_review` 的 agent 审核分支只覆盖旧 fidelity revisions | 新 revision 要显式登记审核方式，不能降级成人工或省略审核 |

因此，本轮实验先完成 TASK-01 的小范围执行器衔接。生产压缩功能的离线完成，不等于新真实实验已经可以直接启动。

## 2. Design

### 2.1 固定配置与实验身份

| 项目 | 冻结值 |
| --- | --- |
| revision | `context-budget-window-v2` |
| 输出目录 | `.patchloop/context-budget-window-v2/`；旧产物不覆盖 |
| profile | `tiers-1024-2048-4096-evidence-window-v2` |
| 上下文 / 压缩 | `append_only + layered_v1 + separated_v2 + tiered_summary_v1` |
| Provider | 沿用最新实际实验的 deepseek profile，实际模型、协议、端点、reasoning 设置与 binding 指纹冻结 |
| G | 65,536 API output tokens，普通工作、选档、三次摘要统一继承 |
| Q | small=1,024、medium=2,048、large=4,096，本地发布 units；选档后冻结 |
| 常规 C / D / P | C=32,000；D=16,384；P=4,096 |
| 常规 B / W / L | B=40,000；W=60,480；L=24,000 |
| 压力子阶段 | 仅 C 改为 9,000，H=2,250，B=11,250，W=31,730，L=6,750；单列结果 |
| M / S | 使用核实后冻结 binding 及现有 safety 函数；不得从模型名字或另一客户端推断 |
| 近期保留 | 已开发的 `complete_tail_v1`，规则与 hash 一并冻结 |
| 并发 / 重试 | 并发 1；transport retries=0；每 intent 最多 1 次选档＋3 次摘要 |
| 语言 / 检索 | 沿用任务原语言、压缩语言配置；Runtime 固定检索 arm A，不做检索 A/B 比较 |

专用 finalization 额度沿用开发方案的既有例外，单列用途；不得把收尾请求误记为普通工作 G 配置错误。

M/G 能力资料必须来自实际端点/协议。如果只有本地操作性上限 128,000 已得到支持，可保守保留它，不必为了本轮设置成 1M。仍要求 `W + G + S <= M`。端点只支持较小 G 时停止本轮启用，另作显式配置决定，不自动降档或修改 `capabilities` 欺骗校验。

### 2.2 样本与执行顺序

| 阶段 | 固定样本 | 目的 | 上限 |
| --- | --- | --- | --- |
| E0 离线冻结 | 三条已有 mock 场景、配置与执行器 dry-run | 对齐源码与证据、验证零付费门槛 | 0 次真实请求 |
| E1 端点契约 | 一次简短结构响应；一次工具调用＋一次工具结果续答 | 验证 G 参数、usage、continuation 和正确回传 | 共最多 3 次逻辑请求 |
| E2 历史压缩诊断 | 来源一 B → 来源二 B，顺序固定 | 复验截断、空证据、摘要发布和完整下一轮布局 | 每来源最多 4 次请求，共 8 次 |
| E3 常规 Runtime | development `agent-p01`，原 prompt、冻结 corpus，C=32,000 | 验证真实任务执行和可能发生的自然压缩 | 1 个任务，最多 24 步/48 次总请求 |
| E4 连续压缩 | development `agent-p01` → `agent-p02`，原 prompt、冻结 corpus，C=9,000 | 用较小日常上下文观察连续 epoch，近期交互与证据延续 | 2 个任务，各最多 32 步/64 次总请求 |

总请求上限包含普通、选档、摘要和 finalization；同时受任务、阶段费用及时长约束，任何一个先到即停止。独立离线审核子 agent 不计入 PatchLoop Provider 请求，但记录审核调用次数、身份和可得费用；若使用同一计费端点，必须进入同一预算，不能以审核为名免计费。

E2 不重跑旧 A，不自动形成四臂配对实验。来源一以父锁中 `compaction-fidelity-agent-v1-D1-01-B` 的 source/facts 引用为准，来源二以 `compaction-fidelity-agent-v1-D1-02-B` 为准，验证引用 hash；不从当前仓库重新构造旧工具结果。

原始 source.json 保持字节不变；本轮运行覆盖的 binding、任务预算、profile 另写 `source-projection.json` 并冻结，不能把旧 source 的预算字段悄悄当作新预算。使用生产 Runtime 创建新的分区、目录与 Q0，再审核这些实际可见内容。

E3/E4 使用 `benchmarks/retrieval_experiment/agent_tasks.json` 的 development 原任务和 `.patchloop/retrieval_experiment/corpora/patchloop`；冻结完整 task row 与 corpus tree hash。不得拿当前不断修改的 PatchLoop 源码代替旧 corpus，不使用 holdout。

E4 的较小 C 是预登记压力条件，不是失败后临时缩小 C；不得塞无关文本、伪造工具结果、延长已完成任务来制造压缩。若两题均未达到连续压缩覆盖条件，结果为 coverage insufficient，不临时追加第三题。

### 2.3 连续预算与任务资源

继续使用最新父账本的 **25 CNY 累计总上限**，原条目原样承接。更早会话中的美元额度不用于重置这份已冻结实验账本，也不混用币种。对用户已有授权记录与本轮执行范围进行绑定；写本文不表示现在启动真实调用。

| 阶段 | 新增费用封顶 |
| --- | ---: |
| E0 | 0 CNY |
| E1 三次请求合计 | 1.00 CNY |
| E2 来源一 / 来源二 | 各 2.75 CNY |
| E3 agent-p01 | 2.75 CNY |
| E4 agent-p01 / agent-p02 | 各 2.75 CNY |
| 全阶段新增最高占用 | 14.75 CNY，且始终不能超过父账本实时剩余额度 |

每次样本开始前按样本上限预留；样本内部每个请求也按照实际 I、G 和已核实价格准入，不能用“预计回答很短”替代最坏输出预留。完成后按已知费用结算。历史 unknown 保持原占用，不用其参考 cost 释放余额；本轮新出现 usage/费用未知即停止后续真实调用，先做零调用审计。

G 提高后需明确任务累计 token 额度，避免旧 32,000 输出总额让第一次调用就失败：

| 资源 | E2 每来源 | E3 每任务 | E4 每任务 |
| --- | ---: | ---: | ---: |
| `max_context_tokens` | 32,000 | 32,000 | 9,000 |
| `max_input_tokens` | 500,000 | 2,000,000 | 4,000,000 |
| `max_output_tokens`（任务累计） | 262,144 | 524,288 | 1,048,576 |
| `max_seconds` | 600 | 900 | 1,200 |
| `max_steps` | 诊断不执行任务步骤 | 24 | 32 |
| `max_logical_tool_calls` | 不执行任务工具 | 60 | 80 |
| `max_tool_output_chars` | 保持来源原文 | 16,000 | 16,000 |

累计 token 额度不代表可以花完这么多：CNY 样本/总账上限仍优先。`TaskBudget.max_cost_usd` 不填入人民币数值，沿用父来源/旧 Runtime 的美元保护值并单列；如它更早阻止执行，报告双重预算约束，不静默抬高。`max_working_memory_tokens`、工具权限等未列字段沿用冻结旧任务配置。

E1 沿用 Gateway 和费用账本，不用裸 HTTP 绕过计费。若核实后的价格无法在 1 CNY 内为三次请求预留，标记 E1 预算不足，不偷偷减小 G；已完成的探测保存，不为获得完整三次而重跑。

### 2.4 审核与不确定性

继续使用已约定的**不继承主对话的独立子 agent**替代人工审核：`reviewer_type=agent`、`context_inheritance=none`。本轮不增加在线“摘要裁判”或修改 Runtime；审核只发生在实验产物之外，审核意见不得回灌压缩修复。

来源审核在付费压缩前完成：复用两份已有 facts 的内容，仅验证新分区/可见性及 hash 绑定；不因模型后来漏掉某事实而删除清单。候选审核只提供冻结任务、来源及必要回读材料、facts、候选、完整 next-context；不提供主 agent 对成功与否的预期判断或旧候选评分。来源审核者与结果审核者分别新开无上下文会话。

语义检查对象是**完整下一轮上下文**。事实可以留在近期原文、独立层、摘要或规定的可回读 ref 中；只在 Raw History 中存在、下一轮既不可见又无可恢复路径，不能记作已保留。关键条件不能仅靠模糊路径引用算保留。

使用已有逐项 `fact_id / retention / locations / support / source_refs / notes` 格式，并记录 `publication_committed`。未发布时即使旧上下文保留全部事实，也只能记为 `not_comparable_no_published_summary`。真实引用与结构通过不证明解释正确；继续专项观察 `grant is None` 等条件被遗漏的问题。

语义缺陷本轮只诊断，不顺带开发修复。运行机制与语义门槛分别报告；关键语义错误阻止进入后续任务续跑/检索收益判断，但不回头把已通过的长度准入改写成失败，也不自动再叫模型修一次已发布摘要。

## 3. Implementation / Experiment Tasks

### TASK-01：补齐实验入口并冻结最终版本（E0）

**Goal**：从当前 pending-only 配置准备器走到可审计、默认零调用的实验协议。

**Files / Symbols**：`benchmarks/tiered_compaction_experiment.py::prepare/verify/run/run_runtime_single`、`post_stability_common.py`、`prepare_post_stability_experiment.py`、`compaction_fidelity_review.py`、`src/patchloop/evaluation/retrieval_agent.py::run_agent_trial`。

**Changes / Steps**：

1. 在现有 runner 为该 revision 增加显式 `endpoint-contract / source-diagnostics / runtime-single / runtime-pressure` schedule 分支，保存 E1～E4 的数量、顺序、预算和前置门槛。不得放宽旧 revisions 的校验。
2. v2 prepare 继续保留现有 pending 配置输出；补充来源冻结、TaskBudget override、真实 Provider binding、完整预检请求、协议锁和各阶段执行记录。新 binding 来自有能力依据的本轮独立配置文件，文件路径及 hash 入锁；v2 的 verify 使用这个冻结配置，不再硬编码与根目录旧 `providers.toml` 的 8,192 binding 比较。旧 revisions 保持原验证。待能力证据缺失时保持 disabled，不预置审核通过或授权通过。
3. 为 `run_agent_trial` 增加有默认 legacy 值的 `context_budget_policy` 传递，新的 Runtime stages 显式传入 separated_v2，并从锁读取 task id/C/资源预算；不再复用硬编码的 agent-p01 身份来运行 agent-p02。
4. 为独立审核增加该 revision 的明确契约；不把它加入旧四臂 fidelity schedule 就算完成。每个真实样本有独立身份、回执、task ID、state 目录；阶段重启只恢复/读已有结果，不再运行同一付费样本。
5. E1 的工具续答使用生产 Gateway/adapter，但工具仅为程序返回固定无副作用值的测试工具。最多三次请求，无自动重试、无 shell/网络工具执行。
6. 提供冻结校验：缺能力依据、task policy 未传入、source/corpus/hash 漂移、预算不足、缺前阶段 gate、审核身份不符都在创建真实 transport 前失败。v2 从锁读取阶段/样本 cap 和已核实价格，替代旧分支固定 2.75 的假设；继续使用原 CNY 计费 wrapper、低峰时段校验与持续账本，不绕过其单位/时段检查。`--check-only` 保证零请求、零费用占用。
7. 用 mock 复用相关测试，不新增完整评测框架。衔接完成后固定 Git commit（含代码、依赖锁、实验工具），记录源码 inventory、Python/依赖版本；如果保留工作区差异，完整导出 diff 和未跟踪实现，不能仅记录 HEAD。
8. 在该最终版本重新运行三条已有 mock trace 导出测试，写入新的 E0 目录，记录相同的 inventory/runtime hash；不得手改旧 summary 中的 hash 冒充新产物。必要的 Linux 定向回归在目标服务器独立目录完成，仍为零模型调用。

**Tests / Done When**：扩展 `tests/unit/test_compaction_fidelity_experiment.py`、`tests/integration/test_tiered_compaction_diagnostics.py`，增加真实 runner 路径使用 mock Provider 的参数传递检查。再按需运行以下三例（命令只产生离线产物）：

```powershell
uv run --frozen pytest tests/integration/test_compaction_fidelity_runtime.py::test_window_v2_long_thought_overflow_repair_publish_trace tests/integration/test_compaction_fidelity_runtime.py::test_window_v2_reasoning_exceeds_W_before_repair_trace tests/integration/test_compaction_fidelity_runtime.py::test_window_v2_three_failures_terminal_survives_restart --basetemp .patchloop/context-budget-window-v2/E0/tmp-final --junitxml .patchloop/context-budget-window-v2/E0/mock-validation.xml
```

先创建 E0 目录。pytest 会管理 `--basetemp`，仅使用本轮新建临时目录；已有同名产物时换新后缀，不覆盖证据。收集各 case 的 `audit.json`、trace、回执数据库和重启记录，再生成 manifest。

### TASK-02：端点能力核实与契约探测（E1）

**Depends on**：E0 通过；实际模型、费用范围和执行请求已获用户授权。

**Goal**：核实参数和协议可以使用，避免把客户端自报能力当成服务端事实。

**Steps**：

1. 检查实际 endpoint 的文档/代理配置，记录 M、最大输出、reasoning 回放规则和价格依据。官方模型资料不能单独证明某代理没有更低限制；未解决时阻塞，不先改能力声明试着绕过。
2. 有依据后在本轮独立配置中设置生成 G=65,536，保持旧 profile/旧会话冻结记录不变，完成数学预算预检。能力有据但服务端尚未验证时标为 `documented_unprobed`。
3. 三次请求顺序固定：短结构响应；要求调用一次测试工具；回传固定工具结果与必要 continuation 后要求短续答。所有请求显式 G=65,536，保存编码请求的脱敏 hash、finish reason、实际 usage、可见正文与 continuation 分项长度。
4. 服务端拒绝 G、工具/continuation 不兼容、非预期 tool calls、usage/价格无法核实或出现 unknown：停止，不自动更换模型、协议或缩小 G。

**Done When**：最多三次均按协议完成、usage 可结算、编码 continuation 正确、没有需要改写历史才能继续。生成 `endpoint-contract.json`，结论只写“参数与短对话契约通过”；不宣称已验证最大长度输出或填满 M 的长输入。

### TASK-03：原失败来源的两项压缩诊断（E2）

**Depends on**：E1 通过，来源审核和各来源生产 preflight 通过。

**Goal**：验证过去阻塞位置在新方案下能否发布，并识别仍存在的结构/语义问题。

**Steps**：

1. 按来源一 B、来源二 B 顺序，各执行一个新 intent。保持原来源事实，不把空输出补成当前重新读取的内容；TaskBudget override 与分区布局另存。
2. 来源一发布或停止后立即导出并审核，再决定是否进入来源二。每个来源最多一次选档＋三次摘要；未通过门槛时停止，不从头重试获得一次成功。
3. 每次记录 G、选档、finish reason、完整 I、reasoning 回放增量、Q 发布测量、修复反馈、剩余次数、费用与缓存。摘要没进入长度测量时，Q 结果记为未测量。
4. 发布后导出完整 next-context、近期分区、状态/notes、来源目录与引用映射；验证净缩短、I 不超过 L 及普通下一轮 request admission。诊断阶段只做无副作用下一轮预检，不谎称已执行真实任务续跑。
5. 独立结果审核记录关键事实和条件是否仍可用。若 empty quote 结构限制仍导致停止，归入证据表达问题；增大 G 不应被宣称能解决该问题。

**Done When**：两来源均发布、长度/结构/证据准入通过、关键事实审核通过；useful 信息丢失逐项报告，不与旧未发布 A 做虚假的质量分差。失败时交付原因矩阵，E3/E4 不执行。

### TASK-04：常规单任务真实续跑（E3）

**Depends on**：E2 通过。

**Goal**：验证生产 Runtime 在新上下文策略下完成真实开发集任务。

**Steps**：

1. 原 `agent-p01` prompt、冻结 corpus、检索 arm A；C=32,000，其余参数按第 2 节。新任务从头执行，不恢复旧版本未完成 intent。
2. 记录每次 epoch 切换、压缩后第一个普通请求及工具动作，确认不是只有终止/预算收尾，也不是立刻无进展再次压缩。
3. 任务结束后独立审核最终回答中的代码位置、拒绝路径和条件，按原任务证据评分；分别记录任务完成、技术门槛和语义门槛。

**Done When**：任务成功且答案证据可核查；如果发生压缩，要求所有发布通过并在其后有有效工作。若任务正常完成但没有压缩，记为 `task_passed / compression_coverage=none`，允许进入预登记 E4 获取压缩覆盖，不能把 E3 记作压缩通过。

### TASK-05：连续多次压缩（E4）

**Depends on**：E3 的任务/语义通过，无未知费用或未解决运行故障。

**Goal**：检查同一任务跨多个 checkpoint 的信息延续。

**Steps**：

1. 依次运行原 agent-p01、agent-p02，C=9,000。两题分别开始新会话，固定参数运行一次；不在看到效果后改 C/G/D/Q。
2. 检查每个新 checkpoint 的来源是否覆盖前一摘要和后来新增证据，近期工具批次是否完整；记录重复读取、重复 TODO、恢复旧决定、已验证内容变回“未验证”等行为。
3. 对每个已发布 epoch 做离线独立审核，最终回答单独核验。审核不插入模型任务轨迹，不指导其后续行动。
4. 技术覆盖要求：至少一个任务自然产生 **至少两个成功发布的压缩 epoch**，且最后一个之后至少完成一个非收尾的有效步骤；两题最终回答均通过原任务证据要求。重复压缩但没有任务进展不计连续压缩成功。

**Done When**：上述覆盖、运行和语义条件均满足。若正常完成但覆盖不足，记为 `coverage_insufficient`；如某个任务失败则停止后续样本。任何情况都不自动增加样本或反复运行直至成功。

### TASK-06：汇总并决定是否恢复检索实验

**Depends on**：已执行阶段均有产物；失败也必须汇总。

**Goal**：给出分层结论和下一步，避免把运行安全停止当成能力通过。

**Steps / Report**：

- 扩展已有 `compaction_statistics.py` 与阶段报告，不新建平行计数系统。按 task/intent/request 去重，保留已调用与本地拒绝、选档与摘要尝试的区别。
- 汇总实际选档次数、每档数量、发生 Q 超限的 cycles/候选数、生成截断、W/M 拒绝、净缩短、发布前后 I、距 C 余量、压缩后有效步骤、费用、耗时及真实缓存数据。
- `continuation_increment_units` 等缺失值保持 null；可从完整冻结请求重算时，注明估算器版本与重算来源，不能写成服务端报告值。
- 审核记录列出 critical/useful 的保留、部分保留、丢失和不确定项，新增不支持结论单独记录。没有新摘要时保真比较不可用。
- 最终输出独立字段：`endpoint_gate`、`diagnostic_gate`、`runtime_gate`、`multi_compaction_coverage`、`semantic_gate`、`accounting_gate`、`ready_for_retrieval_experiment`。

全部技术及语义门槛通过，才恢复原仓库检索 development A/B 实验；届时两臂都使用本轮冻结上下文机制，重新冻结实验锁，旧付费结果只作历史背景。本文不授权自动接着执行检索实验，也不宣称 P3-04 检索模块已验收。

## 4. Failure Policy

| 观察 | 处理与下一修订方向 |
| --- | --- |
| 端点不接受 G 或 M 能力无依据 | 停在 E1，核实实际能力；不虚增声明 |
| G=65,536 仍出现摘要生成截断 | 按既有最多三次尝试处理；耗尽后停止，分析 thought/正文占比及 Provider 行为 |
| 摘要实际超 Q | 程序定量反馈，同 intent 最多三次；不升档重置次数 |
| thought 回放或草稿使 I 超 W | 未发送即停止；如后续要提高 D，另建冻结修订，G/Q 保持不变以定位影响 |
| I+G+S 超 M | 不发送；排查计量和能力配置，不能只扩大 W |
| empty quote、无效 ref、来源冲突 | 分类为结构/来源问题，不通过扩大 G/Q 掩盖 |
| 摘要合格但发布后 I 超 L，或来源 hash 变化 | 视为预检/实现一致性问题，停止批次并回离线修复 |
| 独立审核发现关键语义错误 | 保留技术结果、semantic gate=false，停止向后推广；本轮不自动开发审核者模型 |
| 新 usage 未知、任务/样本/总费用不足 | 保留占用，停止；不补跑、不清账、不借用其他币种授权 |
| E4 正常完成但不足两个压缩 epoch | 记录覆盖不足，不制造长上下文、不临时追加任务 |

代码、Provider、价格、prompt、预算、样本或审核准则变化都需要新的锁版本和 source inventory；若已发生付费调用，新建输出 revision，旧结果原样保留。本轮没有额外的失败重跑额度。

## 5. Execution and Artifacts

目标服务器沿用 `ssh glinfen@lab-pc`，独立工作目录建议 `/home/glinfen/patchloop-context-window-v2-20261008`；超过 10G 的数据和产物放 `/data/PatchLoop`。SSH 先正常权限尝试，失败后仅在权限允许时沙箱外最多两次；仍失败停止依赖服务器的阶段，不反复轮询。

凭据通过既有安全通道进入进程或临时环境，不写入锁、trace、报告或 Git。若临时传输 `.env`，实验结束删除；优先沿用上一轮 SSH stdin 注入进程内存的方法。不得借用其他占用中的实验目录或删除其产物。

当前已经存在的零调用准备命令：

```powershell
uv run --frozen python -m benchmarks.prepare_post_stability_experiment --revision context-budget-window-v2 --profile tiers-1024-2048-4096-evidence-window-v2
```

现有代码能力不足时会写 blocked report；即使通过，也只写 pending configuration。TASK-01 完成后才会有本方案完整锁和阶段文件。以下是**衔接完成后**沿用现有 CLI 的阶段检查形式，不表示目前已存在对应 authorization：

```powershell
uv run --frozen python -m benchmarks.run_retrieval_improvement_agent --authorization .patchloop/context-budget-window-v2/E1/authorization.json --check-only
```

E2/E3/E4 分别使用其目录中的文件，先 check-only 再按已获授权的执行范围运行；不手工绕过 runner 的 gate。准备时 `authorization=not_granted`，根据真实用户执行指令和授权记录填写 basis，不把本文件或模型自述当作付款授权。

产物目录契约：

```text
.patchloop/context-budget-window-v2/
  source-inventory.json / source.diff / protocol-lock.json
  parent-ledger-ref.json / ledger-cny.json
  capability-evidence.json / pending-configuration.json
  E0/  mock traces、回执、pytest XML、服务器环境与 hash 核验
  E1/  authorization、编码请求摘要、receipt、endpoint-contract.json
  E2/source-01/ 与 source-02/  来源引用、事实清单、分区、preflight、trace、候选、next-context、review
  E3/agent-p01/  task、corpus ref、state、trace、最终答案、review
  E4/agent-p01/ 与 agent-p02/  同上及逐 epoch 审核
  compaction-statistics.json
  experiment-report.json / experiment-report.md
```

所有来源和评测清单仅供实验审核，不能成为被评测模型的额外答案材料。来源引用已冻结在父锁中时可直接引用，避免复制后失去身份关系。

## 6. Blockers and Final Verification

1. **B-01：实际端点的 G=65,536 能力未确认。** 阻塞 E1 真实请求与后续阶段；E0 和纯离线入口衔接可完成。
2. **B-02：真实实验入口目前 pending-only，Runtime v2 参数、阶段锁和审核衔接尚需 TASK-01。** 不应以“生产功能已开发”绕过该缺口。
3. **B-03：最终源码与三条导出 trace 不一致。** 需要最终版本重新导出，不需要重跑全量评测。

执行前由 check-only 检查 source hash、依赖、binding、预算、来源和审核身份；执行后核对请求数、回执、费用、epoch 和统计一致。没有新修改或未解决问题，不重复扩大离线测试。

本文件是实验协议与执行器准备任务，不是执行报告。本次仅创建文档；未开启服务器、调用模型、派出审核子 agent、变更 Provider 配置或增加费用额度。
