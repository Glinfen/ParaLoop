# 修复范围核对：开发方案

日期：2026-10-18。状态：TASK-01～07 已完成开发与离线验收；交付复核发现的两项 P2 汇总问题已修复，记录见第 6.5 节。已按用户授权改用 `gpt-6-luna` 并完成本地准备；lab-pc SSH 超时，诊断实验尚未启动，连接记录见第 6.6 节；尚无本轮 SWE 成绩结论。

配套：[实验方案](PHASE_3_REPAIR_SCOPE_CHECK_EXPERIMENT.md)。本轮只安排一个行为模块，不同时优化检索、摘要、测试生成或模型选型。

## 1. Goal

让 PatchLoop 在修复任务中，把题目里的复现例子与需要满足的一般行为区分开，结合直接相关的代码路径和已有测试确定修复范围，交付前核对实际修改与验证覆盖。目标是减少“只修一个示例或分支，但模型认为完整需求已经满足”的情况。

采用可开关、固定版本的工作流提示，复用现有工具、TODO、Task Notes、稳定前缀和恢复机制。先验证行为和收益，再决定是否作为默认值。

### 1.1 本地证据与适用边界

[上一轮六道错题复核](../.patchloop/integrated20-20261016/analysis-v2/failure-review.txt)记录：官方 14/20；六道错题均有真实的成功自测和最终回复。主要可观察问题包括：

- Astropy 14365：将大小写处理限定在命令匹配，遗漏其他解析位置。
- Xarray 6992：修复坐标记账症状，没有充分覆盖相关索引结构；新增测试还修改了数据形状以避开原先的预期问题。
- Pytest 7205：只修改原始参数分支，没有覆盖共同显示出口；其中官方对显式 ID 格式的要求与公开问题之间仍需区分。
- Sphinx 7590：实现与测试共用未独立验证的编码假设。它说明范围核对有局限，不是本轮必须解决的目标。
- Pytest 5840、SymPy 13852：存在平台验证不足、内部实现约定或官方测试范围更广的问题，不能都算作可由范围核对避免的错误。

这些记录来自旧配置，不能证明当前版本仍以相同方式失败，也不能证明加入提示一定提分。当前容量与通用执行修改构成新实验的共同基础。

### 1.2 非目标

- 不新增独立审核模型、子 agent、自动生成测试服务、测试预期裁判或全仓库依赖图。
- 不强制每个任务执行固定数量的搜索、测试、TODO 更新或 Task Note 写入。
- 不根据 TODO 完成、退出码为零或模型自述，把任务标记为“范围已证明完整”。
- 不增加结束拦截、额外 review 回合、重试循环或新的完成状态机。
- 不扩大任务以迎合隐藏测试；不把历史错题答案、gold patch、官方 FAIL_TO_PASS 清单写进提示。
- 不改变压缩、Jedi、工具输出、权限、预算、Provider 账本与 Effect 提交事务。

## 2. Design

### 2.1 调研结论与复用选择

调研以 2026-10-18 可读取资料为准。源码、用户工作流建议和本项目推断分开表述。

| 参考 | 实际观察 | 本轮复用及不复用的部分 |
| --- | --- | --- |
| mini-swe-agent，本地提交 `04d809ceab9df28f9adaed044884180159172930`：[SWE 配置](../../mini-swe-agent/src/minisweagent/config/benchmarks/swebench.yaml)、[默认配置](../../mini-swe-agent/src/minisweagent/config/default.yaml)、[DefaultAgent](../../mini-swe-agent/src/minisweagent/agents/default.py) | 在任务模板中指导阅读相关代码、复现、修改、复验与边界检查；SWE 模板还要求通用且符合仓库习惯的修复。核心循环没有在这些步骤之间运行语义范围裁判 | 复用简短工作流和现有命令反馈。其 SWE 模板禁止修改既有测试、限制最终补丁内容属于另一套评测协议，本轮不移植；不移植 THOUGHT 输出格式、shell-only 接口或提交命令 |
| Codex：[官方 Prompting 文档](https://learn.chatgpt.com/docs/prompting)，Fix a bug / Write a test | 建议提供复现与约束、查看相关调用位置、修复后复验并运行最小相关测试，报告命令和结果 | 复用围绕具体问题和可观察结果的核验。该页面是官方使用建议，不据此声称 Codex 内部实现了自动判定需求覆盖的门禁 |
| Claude Code：[官方 Best practices](https://code.claude.com/docs/en/best-practices#give-claude-a-way-to-verify-its-work) | 建议明确验证条件、处理根因、先探索再实施，并保持调查范围有限；文档也列出 Stop hook、goal evaluator 和独立审查等可选增强方式 | 本轮只复用提示与工具反馈这一层。已知判据可用确定性门禁，但未知的修复范围没有现成可执行判据，暂不加入 hook 或第二个模型 |
| DeepSeek Harness，本地提交 `5badb15009ae1756c3afe0ae0cef1faafc290ccc`：[standard preset](../../deepseek-harness/packages/bundle/web-app/presets/standard.patch.yml)、[SystemPrompt](../../deepseek-harness/packages/core/system-prompt/src/index.ts)、[agent loop](../../deepseek-harness/packages/core/agent-loop/src/agent.ts) | 指令由 persona、plan-mode、工具等组合；plan-mode 要求查明代码事实、列出边界及验收，但这是规划模式的要求。核心循环在正常响应无工具调用时可以结束，不执行通用的修复范围证明 | 复用固定指令组合与普通工具循环；不把规划模式要求全部塞进每次修复，不引入其插件系统。旧 snapshot 中的验证措辞不当作当前 preset 的统一默认提示 |

结论：成熟实现提供可借鉴的工作流与工具反馈，但这里没有一个可直接接入、能够证明任意补丁完整性的现成裁判。本轮采用它们已有的轻量方式；“这段提示能否改善 PatchLoop 的修复范围”仍是实验假设。

### 2.2 当前实现与接入点

| 当前位置 | 行为及本轮处理 |
| --- | --- |
| `src/patchloop/context/prompts.py::layered_system_prompt` | 当前组合 TODO 与 Task Notes 提示，只有较概括的交付前核验要求。在这里组合可选的范围核对块 |
| `src/patchloop/runtime.py::AgentRuntime.run` | 初始请求通过该函数建立固定 system 前缀；只传入新配置，不增加循环分支 |
| `src/patchloop/context/service.py::context_identity / freeze_request` | 计算提示身份、记录请求诊断。必须使用同一份有效提示，防止初始输入和恢复身份不一致 |
| `src/patchloop/domain.py::TaskExecutionConfig` | 承载任务级配置，已有新任务默认值与历史 JSON 默认值分离机制；复用其序列化 |
| `src/patchloop/execution/run_policies.py::review_final` | 当前额外 review 为 `bounded_v1` 检索问答设计；本轮不改写，也不通过启用它来实现代码修复核对 |
| `src/patchloop/verification.py`、`tools/execute.py` | 已区分命令事实、验证范围、新鲜度与未知断言；继续使用，不新增语义通过判据 |
| `benchmarks/run_swebench.py`、`run_component_ablation.py` | 复用任务隔离、镜像校验、Provider、官方评分与冻结协议，扩展实验模式 |

### 2.3 固定的配置与提示

新增任务级配置 `repair_scope_policy: Literal["off", "scope_check_v1"]`：

- 历史 JSON 与新任务默认均为 `off`；字段设为 frozen，序列化时省略 `off`，避免改变旧快照身份。
- v1 仅支持 `append_only / layered_v1 / harness_v1` 的当前主线组合。其他组合显式启用时在任务创建前报错，不允许静默丢弃配置。
- 不绑定 TODO 状态、Jedi 是否被调用、测试成功与否，也不改变工具权限。
- 提示语言固定为英语，和当前工作流提示一致；用户任务与最终答复的语言规则不变。

在 `context/prompts.py` 定义 `REPAIR_SCOPE_CHECK_V1`。下列正文作为第一版冻结内容；改文案属于新实验版本，不在一批运行中热更新：

```text
PATCHLOOP_REPAIR_SCOPE_CHECK_V1
For bug-fix tasks, distinguish the reported example from the general behavior the user requires. Before editing, inspect the relevant implementation and existing tests to identify the likely cause and the directly affected behavior. Preserve explicit compatibility constraints.

Check whether the same cause affects another directly related caller, input branch, or shared processing path. Follow concrete evidence from the request and repository; do not enumerate hypothetical cases or audit unrelated code. Prefer the smallest coherent fix to a local change that only hides the reported symptom. When a scope decision or uncertainty will matter later, record it briefly in the existing TODO or task notes; do not create a separate checklist or write notes every turn.

Use an existing test or a small reproduction when feasible, then verify the fix and any directly affected behavior that existing checks do not cover. Base expected behavior on the request and observed repository contracts, not merely on your new implementation. Do not weaken a test or simplify its input just to make the patch pass; correct an invalid test only with a concrete reason.

Before finishing, compare the original request, the actual diff, and the checks performed. Address concrete uncovered requirements within the task; otherwise stop. Do not rerun unchanged passing checks without a reason. Report relevant results and any unresolved scope or platform limitation concisely. A successful command or completed TODO does not prove that all requirements are covered.
```

这是工作指引，不是要求输出完整推理过程。允许模型不创建 TODO 或笔记；不得因为缺少固定格式而拒绝响应。依据不足时可以保留不确定性，不要求为所有未知问题持续探索。

### 2.4 调用、缓存与恢复

```text
创建任务：冻结 repair_scope_policy
    → layered_system_prompt(todo_policy, notes_policy, repair_scope_policy)
    → 固定 system 前缀：现有提示 + 可选核对块
    → 普通读/搜/编辑/执行循环
    → 模型按原有方式给出最终回复
    → 现有 TaskReport、轨迹及官方评分
```

具体约束：

1. `layered_system_prompt` 增加默认值为 `off` 的参数。关闭时返回内容逐字保持原样；开启时在现有提示末尾追加一次固定块。
2. Runtime 初始消息、ContextService 的提示哈希及请求诊断调用同一组合函数。启用策略时，即使 TODO/Notes 使用旧策略，也必须纳入有效提示哈希。
3. `context_identity` 在开启时纳入策略值与有效提示哈希，关闭时保持旧 payload。恢复时策略或提示版本不一致，由现有配置身份检查拒绝；不偷偷替换旧历史前缀。
4. 普通轮次只追加消息；压缩继承已冻结前缀，不依赖摘要重新生成核对指令，不按轮重新注入核对消息。
5. 恢复已保存请求/已付费回执时继续使用原请求与提交边界，不因为核对功能额外调用模型。不存在新的 review 计数、检查表数据表或发布事务。
6. 新增提示消耗正常上下文预算，并使用现有准入计算；不隐瞒额外输入成本，不另设预留额度。

### 2.5 实验接口与边界

CLI `patchloop run` 和 SWE runner 增加 `--repair-scope-policy off|scope_check_v1`，默认关闭。运行中不能更换，实验参数只能创建新任务。先不扩大到所有 session CLI 的可编辑配置入口；使用已保存配置恢复的任务必须保持策略。

实验比较 A=`off` 与 B=`scope_check_v1`。两组都使用当前容量、工具、通用执行和 TODO 行为；不以旧 14/20 充当 A。

有两项已查明的实验接线需要一并处理，均在 A/B 中保持相同：

- `public_problem()` 当前只提示用 `run_tests`。为已启用通用执行的任务提供准确、相同的工具入口说明；不能让 B 独享更宽的命令权限。旧 restricted 路径的文案保持原样。
- `component_observations()` 仍只统计旧 cache 事件，会漏记 layered+harness 压缩。新实验直接复用 `TaskReport.context_diagnostics` 中已有的事件计数语义；旧字段保留历史含义，不增加另一套压缩计数器。

## 3. Implementation Tasks

### TASK-01：加入可选工作流并保持关闭兼容

**Goal**：支持显式开启固定范围核对指引，关闭时现有行为不变。

**Files / Symbols**：

- `src/patchloop/domain.py::TaskExecutionConfig`
- `src/patchloop/context/prompts.py::layered_system_prompt`
- `tests/unit/test_domain.py`
- 新增 `tests/unit/test_repair_scope_prompt.py`，仅覆盖新提示组合契约。

**Changes**：实现 2.3 的字段、配置校验和固定模板；不在 model validator 中反复拼接 `project_instructions`，不让模板包含特定仓库/题号/答案。

**Tests / Done When**：旧 JSON 缺字段等价于 off；新字段序列化往返保持；非法值与不支持组合拒绝；off 提示与旧内容完全一致；开启时核对块仅一份且不删除 TODO/Notes 原内容。测试不靠关键词数量判定“模型会正确核对”。

### TASK-02：接入运行、CLI 与恢复身份

**Goal**：真实送入模型的提示与配置一致，且不改变原有控制流。

**Files / Symbols**：

- `src/patchloop/runtime.py::AgentRuntime.run` 中的初始提示调用。
- `src/patchloop/context/service.py::context_identity / freeze_request` 中的提示调用。
- `src/patchloop/cli.py::run_task / _new_task_execution`。
- `tests/integration/test_cli.py`、`tests/integration/test_layered_harness_runtime.py`、`tests/integration/test_context_recovery.py`。

**Changes**：传递策略，统一提示哈希；复用原始请求、checkpoint 和已有配置不匹配错误。只修改接线，不修改 `review_final`、完成条件或 Provider/Effect 提交逻辑。

**Tests / Done When**：

- FakeProvider 连续两轮请求的固定前缀一致，核对块不累积；同一响应脚本下开启与关闭的模型请求数相同。
- 复用现有 layered+harness 用例，覆盖一次压缩后提示仍存在，以及 checkpoint 恢复后没有重复注入。
- 策略不匹配的恢复拒绝，旧 off 任务正常恢复；已付费响应恢复不新增请求、不重复 usage。
- 模型直接完成、TODO 完成后继续验证、已有验证失败和预算耗尽仍走原语义，不因新提示产生额外自动回合。
- CLI 默认 off，显式开启后任务归档保存有效策略。不运行真实模型。

### TASK-03：复用 SWE runner 建立可复现配对

**Goal**：A/B 只有范围核对策略不同，协议和任务输入可追溯。

**Files / Symbols**：

- `benchmarks/run_swebench.py::main / run_agent / component_observations`
- `src/patchloop/evaluation/swebench.py::public_problem / SuiteLock.selected`
- `benchmarks/run_component_ablation.py::main / schedule / summarize`
- `tests/unit/test_swebench.py`、`tests/unit/test_component_ablation.py`。

**Changes**：

1. SWE runner 同时把参数传给 dry-run 配置和实际 Task；输出 `repair_scope_policy`、完整有效工作流提示及 SHA-256。配置可追溯，不保存密钥。
2. `public_problem()` 增加有默认值的命令策略参数，只在 `sandboxed_argv_v1` 时补充 `run_command` 入口；不改变问题正文，不提供隐藏材料。两组一致。
3. 为现有配对驱动增加 `--experiment repair_scope_v1`，默认仍为原 `components_v1`。新模式只调现有 runner 的两种策略；保留旧 `schedule()` 行为和历史协议。复用共同执行、冻结校验、续跑和结果读取代码，不复制服务器 runner 或评分器。
4. 新模式使用 `--scope-stage diagnostic|confirmation`，一题每组一次、按冻结顺序 AB/BA 交替；不运行 C、不继承旧两次重复默认。诊断和确认使用不同根目录及协议，禁止串用结果。
5. 将配套实验文档中的样本、次序、预算与审核规则冻结为 `benchmarks/swebench/repair-scope-v1.protocol.json`，只包含公开身份/配置和分组规则，不包含题目答案或轨迹判断。驱动校验其与主 lock 的一致性。
6. 确认阶段显式选择 holdout 子集：`SuiteLock.selected(stage, *, allow_holdout=False)` 默认继续拒绝 holdout；runner 新增 `--stage holdout --allow-holdout`，并要求 `--instance-id`，每次只能运行主 lock 中对应的单题。配对驱动仅对冻结确认清单生成这些参数，不能默认运行全部 30 题。新实验模式的重复数固定为 1；不得继承旧模式默认 2，显式要求其他重复数时拒绝。
7. runner 增加 `--suite-lock`，默认仍为当前 `LOCK_PATH`。确认阶段使用主 lock 的完整副本，只补充所选题目的镜像 digest/大小，原数据版本、基础提交、problem hash、样本身份和划分必须一致；归档原 lock 与运行 lock 的 SHA-256。现有 `image_reference()` 在 dry-run 前就拒绝缺 digest：将该要求留在真实 preflight/run，离线 plan 可报告 `image_status=needs_pin`，不能联网补齐或声称已可启动。真实运行仍必须逐题校验精确镜像。
8. 当前 `environment-check` 只支持三题 smoke；确认阶段需复用同一 `grade()` 函数，增加显式单题 holdout gold/noop 控制路径。使用独立 kind `patchloop.swebench.selected-controls.v1`，按实例归档实际覆盖项和环境指纹；只覆盖该题，不冒充三题 smoke 或全套控制。付费启动前按实例匹配可继承或新通过的证据，不能仅看通用 `passed=true`。多个单题控制不能互相覆盖原始记录；默认三题 smoke 校验语义不变。
9. 新结果从 `TaskReport.context_diagnostics` 读取 layered 诊断，保留原事件以复核。若报告缺失，标记 unknown，不把缺失计为零。Jedi/工具调用继续使用已有记录，不以次数作为行为成功判据。

**Tests / Done When**：dry-run 无凭据、网络、Docker 或模型调用；两组配置差异仅策略及派生提示/哈希；8 题产生 16 格，10 题产生 20 格，无重复；不支持隐式开启 holdout；待锁镜像可以离线列出但不得真实运行；变更题目身份的运行 lock 拒绝；单题控制缺 gold/noop、身份不匹配或冒充全套控制时拒绝。协议或源码变化拒绝续跑；缺格不伪装完成；public prompt 不泄漏 gold、hints 或测试目标；旧实验默认与 schedule 保持。真实调用参数与 dry-run 必须由同一配置来源构建。

### TASK-04：建立结果审核与汇总

**Goal**：分开报告官方正确率、范围行为与成本，避免把清单完成当成功。

**Files / Symbols**：

- `benchmarks/run_component_ablation.py::summarize` 的新实验分支。
- `tests/unit/test_component_ablation.py`。
- 配套实验协议和运行目录中的 `scope-review.jsonl`、最终 Markdown 报告。

**Changes**：按配套方案生成配对结果、失效/缺格状态、成本和证据索引；提供离线审核记录模板，保留 `unknown/not_applicable`。审核者先依据公开需求与基线代码确定范围，再看补丁/轨迹；官方失败归因另列。首版人工审核，不新增在线 LLM judge。

**Tests / Done When**：固定小样本覆盖四种 A/B 结果、缺格、unknown usage 和未审核；汇总不会丢掉失败格、把 unknown 当零或把自述当证明；一个可追溯的审核记录能链接到原始文件和事件序号。无需编写解析自然语言“是否真的核对”的规则。

### TASK-05：离线交付与实验准备

**Goal**：完成工程验收并生成可审阅的实验协议，尚不自动开始付费测试。

**Changes**：在本方案末尾记录实际文件、定向回归、有效提示哈希与 dry-run 产物；只运行新增或直接受影响用例。通过后停止，真实模型与服务器实验按后续执行指令启动。

**Tests / Done When**：TASK-01～04 的定向回归通过；Ruff 与 `git diff --check` 通过；dry-run 两阶段样本和参数与实验文档一致；已知旧 `bounded_review` 快照差异如未受影响只列为既有问题，不借本轮改写其基线。

### TASK-06：离线汇总使用运行归档并校验原始证据（P2，已修复）

**Goal**：离线重建报告时使用该次运行冻结的样本与审核规则；结果文件变化不能绕过续跑已有的证据校验。

**Files / Symbols**：

- `benchmarks/run_component_ablation.py::main / summarize_scope / scope_reviews / write_scope_review`
- 同文件的 `cell_manifest / verify_completed_cell`，复用其清单与哈希逻辑。
- `tests/unit/test_component_ablation.py`。

**已确认问题与复现**：`main()` 在校验 `component-protocol.json` 之前处理 `--summary-only`；`summarize_scope()` 又直接读取当前仓库的 `SCOPE_PROTOCOL`，未验证逐格 `cell-manifest.json`。上一轮在临时目录构造 16 个已完成格及原始清单，将其中一个 A 格从 unresolved 改成 resolved：续跑校验报 `completed cell evidence hash mismatch`，但离线汇总返回 0，输出 `complete=true`、A 已通过数为 1；即使归档协议哈希与当前协议不同也照常汇总。该复现没有模型、Docker 或服务器调用，不是真实实验结果。

**Changes**：

1. 对已有运行，`--summary-only` 从运行目录的 `component-protocol.json` 读取实验版本、stage、cells 和 `frozen_scope`，将同一份审核规则传给汇总和报告生成；校验样本、分组及阶段在归档内一致。显式传入冲突的阶段或实验类型时拒绝，不根据当前 CLI 默认值替换归档配置。
2. 复用已归档的 `source/benchmarks/swebench/repair-scope-v1.protocol.json`，核对其内容与 `frozen_scope`、其原始字节哈希与 `protocol_sha256` 一致。离线分析不要求当前 checkout、Provider 文件或服务器路径仍与旧运行相同，也不解析凭据、调用 `runner.main(plan)` 或重新构造真实执行配置。实际续跑仍保留原有源码、配置与 Provider 身份检查。
3. 共享清单校验：已有 manifest 必须匹配；标记为已完成的格必须具备有效 manifest 和正确任务身份。发现缺失或不匹配时返回非零并指出受影响格，校验结束前不覆盖已有汇总、审核记录和报告；不得通过重新生成清单来接受已变更证据。
4. 保留缺格及未完成格的可分析性。完全缺失的格仍计入固定分母；中断且无 manifest 的格明确标记证据未校验，不能计为完整格或进入正式配对成本筛选。不能直接把“拒绝续跑未完成格”的规则套到全部离线分析。自动逐格汇总应先为刚结束的子进程归档清单，再进行验证和汇总，避免新增校验导致正常执行顺序失败。
5. 无任何运行格的离线准备目录仍可按当前协议生成全 unknown 的模板，但须明确为准备产物；一旦有运行数据却缺冻结协议，拒绝用当前协议补猜。`components_v1` 的历史行为保持。只在现有驱动中提取共用读取/校验逻辑，不建立另一套归档框架。

**Tests / Done When**：

- 有效归档在当前仓库协议已变化、原 Provider 路径不可用时仍可离线汇总，使用归档的样本、顺序和 rubric，不访问凭据或网络。
- 已完成格的结果或轨迹变化、manifest 缺失、归档协议内部不一致、显式阶段冲突均拒绝；拒绝后原报告内容不变。
- 仅更新合法人工审核记录可重新汇总；缺格、已归档的失败格和无清单的中断格保留各自状态，不伪装完成。
- 复用现有假子进程用例，验证逐格清单先落盘、再汇总；原有完整格续跑跳过与篡改拒绝仍成立。空准备目录仍可生成模板。

### TASK-07：统一配对成本筛选的用量资格（P2，已修复）

**Goal**：耗时比和总 token 比遵循配套实验方案第 6.1 节的既定规则，只将两侧用量完整且对应数值非零的配对纳入门槛统计。

**Files / Symbols**：

- `benchmarks/run_component_ablation.py::summarize_scope` 中的 `usage_known`、`b_over_a` 与 `paired_cost_ratios`。
- `tests/unit/test_component_ablation.py::test_scope_summary_retains_four_outcomes_missing_and_unknown_usage` 及必要的参数化用例。

**已确认问题与复现**：当前 token 比因未知用量被置空，但耗时比仅检查秒数是否大于零。上一轮临时样本中，有效配对耗时比为 1.1，另一个 B 存在 `unknown_usage_attempts=1`、`usage_complete=false` 的配对耗时比为 3.0；报告仍给出耗时中位数 2.05、unknown=0。按冻结口径应为中位数 1.1、unknown=1，否则会影响 1.25 成本筛选线的判断。

**Changes**：

1. 复用现有 `usage_known` 判定，两侧均须 `usage_complete=true`，且没有 `unknown_usage_attempts / unknown_model_usage_calls`，再分别检查耗时或总 token 的两侧数值完整且大于零。与 TASK-06 的证据有效性条件共同决定能否进入正式比值统计。
2. 不具备资格时，对应 `b_over_a` 为 null；`paired_cost_ratios` 的中位数排除该项并增加 unknown 数。全部未知时中位数为 null，不能返回零或空集通过。
3. 原始耗时、已知观测总量及可计算的差值继续保留，失败和未知用量任务不从报告或固定分母删除。此处只修正比值筛选，不改变官方评分、Provider 用量账本、请求重试或继续运行条件，也不修改既定的 1.25 阈值。

**Tests / Done When**：复现上述 1.1/3.0 样本并得到 1.1、unknown=1；参数化覆盖 A 或 B 用量未知、未知请求/模型调用、对应数值缺失或为零、全部未知。两侧已知的失败任务仍保留成本；原始耗时可见，官方配对结果不因未知用量改写。只扩展现有汇总用例，不新增真实模型测试。

## 4. Execution Order / Final Verification

TASK-01 → TASK-02 → TASK-03 → TASK-04 → TASK-05。实验顺序见配套方案；工程通过不能写成 SWE 成绩改善。

初版交付后的修复顺序为 TASK-06 → TASK-07 → 更新修复记录及离线产物。修复阶段只运行 `uv run --frozen pytest tests/unit/test_component_ablation.py -q`，以及实际修改 Python 文件的 Ruff；不重跑未受影响的 Runtime、CLI、压缩和恢复测试。配套实验文档中的“待开发”“接口尚未实现”等旧状态应在修复交付时同步，不能将本次问题登记写成已修复。真实实验仍需后续明确执行指令。

优先复用现有测试，只对新增用例及确实修改的接口运行指定文件或 node id。文档编写阶段不运行测试、benchmark 或 Provider。开发完成后记录实际执行命令和结果，不预先填写“passed”。

## 5. Blockers 与停止条件

开发无待用户决定的架构阻塞。TASK-06/07 已修复并通过定向回归。真实实验的外部前提包括：冻结源码、可用的 lab-pc/Provider、精确镜像与评分环境、确认集未被既有运行污染，以及新增 holdout 入口的实际环境验证。缺一项仅阻塞受影响阶段，不扩大开发范围。

2026-10-18 的 Docker 专项记录已报告通过，但它不是本轮 SWE 镜像/完整矩阵全部验收。环境发生变化时，只补做受影响的公开探针或评分控制。首轮若显示提示没有带来目标行为，先报告该结论；不自动叠加结束拦截、审核模型或更多提示后继续使用同一协议。

## 6. 实施与离线验收记录（2026-10-18）

### 6.1 实际交付

- TASK-01/02：`domain.py` 新增 frozen、默认关闭且关闭时不序列化的 `repair_scope_policy`；`context/prompts.py` 保存原文固定模板。Runtime、ContextService 初始消息、请求诊断和恢复身份使用相同组合函数。`patchloop run --repair-scope-policy scope_check_v1` 可显式启用；没有修改结束、review 或 Provider/Effect 提交事务。
- TASK-03：`evaluation/swebench.py` 增加显式单题 holdout 选择及通用执行入口文案；`run_swebench.py` 增加策略、运行 lock、提示归档、逐题控制报告和运行前匹配。`run_agent` 复用 dry-run 创建的 execution 配置；暂停或失败任务即使已有官方评分也不标记完成。历史 cache 计数保留，新诊断直接归档 TaskReport 的 `context_diagnostics` 与原事件索引。
- TASK-03/04：`run_component_ablation.py` 增加 `repair_scope_v1` 两阶段模式，复用原 runner、评分函数及执行循环；新增 [冻结协议](../benchmarks/swebench/repair-scope-v1.protocol.json)。按协议校验实际 Provider/model、生成和重试配置，保留旧组件模式与 `schedule()` 默认。续跑核对源码、协议、配置、lock 与逐格文件清单，未完成格拒绝自动重跑。
- TASK-04：新汇总独立保存固定分母、四种配对结果、缺格、任务状态、未知用量、成本与证据位置。`scope-review.jsonl` 初始全部为 unknown；非 unknown 判断须提供审核者、公开依据、原始文件哈希和理由，轨迹引用支持一基事件序号。`--summary-only` 可在人工审核后离线重建 `component-summary.json` 与 `scope-report.md`。
- TASK-05：生成了下面的 dry-run、空结果汇总、人工审核模板与源码文件哈希清单。未调用模型、Docker、SSH 或下载镜像，也未读取 `.env`。

确认阶段真实启动另需 `--confirmation-audit <JSON>`，字段为 `passed`、`reviewer`、`evidence_refs`、`diagnostic_decision_ref`、`instance_ids`，用于归档配套实验方案要求的诊断决策与污染检查。提供的 [模板](../artifacts/repair-scope-v1-offline/confirmation-audit.template.json) 初始 `passed=false`，不代表已通过审计。单题控制以唯一目录保存原始报告，按实例建立 `selected-readiness/<ID>.json` 索引，不覆盖其他题或冒充三题 smoke。

### 6.2 定向验证

命令在仓库根目录执行；由于默认 uv 缓存目录不可写，设置 `UV_CACHE_DIR=<仓库>/.patchloop/uv-cache`，未升级依赖。

1. 首轮：`uv run --frozen pytest tests/unit/test_domain.py tests/unit/test_repair_scope_prompt.py tests/integration/test_cli.py tests/integration/test_layered_harness_runtime.py tests/integration/test_context_recovery.py tests/unit/test_swebench.py tests/unit/test_component_ablation.py -q`，结果为 155 passed、3 failed。失败都在新增断言/夹具：CLI 状态投影不包含完整配置，以及已完成任务不能作为中断恢复入口。改为读取持久化 Task，并从中断 checkpoint 验证不匹配；没有放宽生产校验。
2. 修正及新增用例后：`uv run --frozen pytest tests/unit/test_domain.py tests/unit/test_repair_scope_prompt.py tests/unit/test_swebench.py tests/unit/test_component_ablation.py tests/integration/test_cli.py::test_run_uses_provider_and_persists_result tests/integration/test_layered_harness_runtime.py::test_scope_checkpoint_rejects_policy_or_template_change -q`，93 passed。
3. 最后的实验参数、续跑检查与配置复用改动后：`uv run --frozen pytest tests/unit/test_component_ablation.py tests/unit/test_swebench.py::test_runner_uses_actual_runtime_and_persists_patch_without_gold[layered_harness_combined] -q`，25 passed。前两批已通过且未受后续改动影响的运行时、压缩及恢复用例未重复执行。
4. 对本轮修改的 15 个 Python 文件执行 `uv run --frozen ruff check`，通过；`git diff --check` 通过。没有运行全量测试或 `full_evaluation`。

覆盖包括关闭时原提示字节、配置往返、非法组合、普通多轮不累积、直接完成、失败验证与预算语义、压缩后前缀保留、已付费压缩响应恢复不重复调用/usage、策略/提示身份冲突、CLI 归档、离线 16/20 格、镜像待锁拒绝启动、运行 lock 身份漂移、逐题 gold/noop 完整性及独立归档、A/B 四种结果、未审核/未知成本和证据哈希。

### 6.3 可审阅产物与提示身份

| 项目 | 产物与结果 |
| --- | --- |
| 诊断 dry-run | [diagnostic/dry-run.json](../artifacts/repair-scope-v1-offline/diagnostic/dry-run.json)：8 题、16 格、AB/BA 交替、镜像已在主 lock 固定 |
| 确认 dry-run | [confirmation/dry-run.json](../artifacts/repair-scope-v1-offline/confirmation/dry-run.json)：10 题、20 格，全部 `needs_pin`；真实启动会拒绝 |
| 诊断审核模板 | [scope-report.md](../artifacts/repair-scope-v1-offline/diagnostic/scope-report.md)、[scope-review.jsonl](../artifacts/repair-scope-v1-offline/diagnostic/scope-review.jsonl) |
| 确认审核模板 | [scope-report.md](../artifacts/repair-scope-v1-offline/confirmation/scope-report.md)、[scope-review.jsonl](../artifacts/repair-scope-v1-offline/confirmation/scope-review.jsonl) |
| 源码清单 | [source-manifest.json](../artifacts/repair-scope-v1-offline/source-manifest.json)，列出实际执行源码及依赖锁的 SHA-256；真实启动另归档完整源码、commit 和 dirty diff |
| 固定核对块 SHA-256 | `20a401eab3df5b3b9d6d674cf19f23651cafa125d33976a3bc241279dc2188a1` |
| A 有效工作流 SHA-256 | `b84949e4c86bb71f6510a7a74669d3a046231c858e0ca5336b14ed5ece6a021a` |
| B 有效工作流 SHA-256 | `ad4d7c2d6f66bd76797036a87a3c7690f95d96e14675778638c995abba8feb0c` |

以上路径是本地离线准备目录，Provider、凭据与 harness 路径是未解析的占位引用。dry-run 不验证真实 binding，实际启动必须匹配冻结配置；两个阶段汇总均为 `complete=false`、全部格未运行，不能用于正确率或成本结论。确认镜像锁定、污染审计、逐题环境控制及真实实验授权仍待后续执行阶段完成。默认策略保持 `off`。

### 6.4 交付复核与问题登记（2026-10-18）

复核确认默认关闭、固定提示组合、恢复身份和 A/B 配置隔离已接入现有链路；离线 16/20 格产物符合样本安排，源码清单中 194 个文件及总哈希均与复核时实现一致。第 6.2 节保留开发者已执行的测试记录，本次审查未重复运行这些已通过用例。

审查另做两项临时离线复现，确认 TASK-06 的汇总证据校验缺口，以及 TASK-07 的耗时比资格不一致；具体输入与结果写在对应 Task。二者均为待修复，不由此前通过的测试覆盖。未调用真实模型、Docker 或服务器。

本次按用户要求只补充本开发文档，没有修改代码、测试或实验产物，也未实施上述修复。修复后的测试结果与产物哈希须由后续开发实际执行后另行记录。

### 6.5 TASK-06/07 修复记录（2026-10-18）

本节记录第 6.4 节复核之后实际完成的修复；第 6.4 节保留为历史问题登记。

- 只修改 `benchmarks/run_component_ablation.py` 及对应 `tests/unit/test_component_ablation.py`。已有运行的 `--summary-only` 优先读取 `component-protocol.json`，校验归档协议原始字节哈希、`frozen_scope` 内容、stage、样本顺序与 A/B 分组的一致性。审核和报告共同使用该份归档 rubric；当前 checkout 的协议、源码哈希、Provider 文件和服务器路径不参与离线分析。实际续跑的冻结检查仍保留。
- 共享逐格清单读取/校验逻辑，校验失败指出对应格，且在全部证据及审核记录验证完成前不写入任何汇总或报告。已完成格必须有有效清单和匹配实例身份；已有清单的失败格同样校验。无清单的中断格标为 `unverified`，完全缺失格标为 `missing`，二者保留固定分母与已知观测。自动运行顺序已改为子进程结束后先归档清单、再汇总，既有清单不会被重新生成来接受变更。
- 耗时比与总 token 比统一要求两侧 `usage_known=true` 且证据已校验，然后分别检查对应数值完整且大于零。无资格配对的比值为 null，中位数排除该项并增加 unknown；原始耗时、可计算的观测差值及已归档失败任务成本仍保留。复现中的 1.1/3.0 配对现在输出耗时中位数 1.1、unknown=1；没有改变官方配对结果、Provider 账本或 1.25 阈值。
- 没有运行格的准备目录可按当前协议生成模板，JSON 与 Markdown 明确标注 `preparation`；有运行数据却缺冻结协议时拒绝推断。`components_v1` 默认执行与历史调度保持。

已执行验证（使用仓库内 `UV_CACHE_DIR`，未改依赖）：

```text
uv run --frozen pytest tests/unit/test_component_ablation.py -q
56 passed in 11.64s

uv run --frozen ruff check benchmarks/run_component_ablation.py tests/unit/test_component_ablation.py
All checks passed!
```

覆盖归档在当前协议变化及 Provider 路径不可用时仍可分析、结果/轨迹/清单篡改、缺失或无效清单、归档内容与字节哈希冲突、显式阶段/实验冲突、拒绝后报告不变、合法人工审核更新、失败/中断/缺格区别、真实驱动的假子进程清单落盘顺序，以及 A/B 两侧未知用量、缺失/零数值、全部未知的配对成本。未重跑未受影响的 Runtime、CLI、压缩与恢复测试；未调用模型、Docker、SSH 或读取凭据。

已刷新第 6.3 节指向的两阶段 dry-run、汇总、报告及源码清单。诊断仍为 16 格、确认仍为 20 格，均 `complete=false`；耗时和 token 比值中位数均为 null，unknown 分别为 8 和 10。确认镜像仍为 `needs_pin`。新源码总 SHA-256 为 `ce6ef4d2f4dd7dcb7e8bf8d57ab41c9239f687642fd1107c9ef1286566727a9f`；固定提示及 A/B 工作流哈希未变。

已有运行的离线重建只需：

```bash
uv run --frozen python benchmarks/run_component_ablation.py --summary-only --work-root <运行归档目录>
```

空准备目录需显式指定 `--experiment repair_scope_v1`，并可指定 `--scope-stage confirmation`。以上均不启动真实实验。

### 6.6 GPT-6 Luna 切换与诊断启动（2026-10-18）

用户授权将本轮 A/B 统一改为 `openai-wide / gpt-6-luna` 并开始诊断实验；确认阶段仍按原方案另行决策。已读取本地 `.env` 的非敏感模型设置，并通过现有 `ProfileResolver` 核对实际 binding：Chat Completions、`reasoning_effort=none`、G=65536、模型容量 1,050,000、最大输出能力 128,000；请求重试仍为最多两次、每次间隔 60 秒。`reasoning_enabled=true` 保持现有请求编码接线，实际推理强度由 none 控制。

冻结协议、实验说明和直接引用模型名的离线测试夹具同步更新；提示正文、8/10 题样本、分组顺序、上下文与摘要参数、工具和审核口径不变。第 6.5 节的哈希与测试结果属于修复交付时记录，不能替代本次切换后的产物与启动证据。

本次执行的定向检查：

```text
uv run --frozen pytest tests/unit/test_component_ablation.py::test_scope_plan_is_offline_and_only_policy_differs tests/unit/test_component_ablation.py::test_scope_execution_reuses_runner_and_refuses_changed_resume tests/unit/test_component_ablation.py::test_scope_binding_cannot_fall_back_to_other_capacity -q
8 passed in 11.56s

uv run --frozen ruff check tests/unit/test_component_ablation.py
All checks passed!
```

已刷新两阶段离线 dry-run、汇总及源码清单；均为 `gpt-6-luna / none`，诊断 16 格、确认 20 格，两组执行配置只差范围核对策略，均 `preparation / complete=false`。194 个源码文件的新总 SHA-256 为 `2e8ff6456f8693c0dd1122cb68f489d0865c9d8602c5354db39cfda8f397b1fb`。额外用本地实际配置解析 binding 并通过冻结协议校验，没有调用模型；未重跑其他已通过且未受影响的测试。

服务器连接按仓库规则执行：普通权限首次尝试无法解析 `lab-pc`；沙箱外两次重试均实际连接 `192.168.0.2:22` 并返回 `Connection timed out`，已停止重试并通知用户恢复服务器/VPN 连通性或提供可达地址。尚未传输 `.env`、部署源码、执行环境控制或发起真实模型请求；当前没有远程实验进程。诊断执行授权仍有效，连接恢复后继续现有启动准备，不据此开启确认阶段。

### 6.7 连接恢复与真实诊断启动（2026-10-18）

用户修复连接后，普通权限尝试仍因沙箱无法解析别名失败，首次沙箱外重试成功。第 6.6 节末尾为前次连接失败时的状态；本次已完成部署，并于北京时间 17:28:09 启动后台批次。服务器目录 `/data/PatchLoop/repair-scope-luna-20261018`，启动进程 PID 为 6539；诊断阶段固定 8 题 × A/B 各一次，模型为 `openai-wide / gpt-6-luna`、推理强度 `none`，不设费用上限，未开启确认阶段。

启动检查与证据：

- 部署包包含 619 个文件，不含凭据；解包后逐文件验证 SHA-256。194 个运行源码文件与本地冻结文件字节一致。`source_digest()` 使用 Path 排序，Windows 与 Linux 在 `Dockerfile.test-tools` 的排序位置不同，导致总哈希不同：本地为第 6.6 节的 `2e8ff6456f8693c0dd1122cb68f489d0865c9d8602c5354db39cfda8f397b1fb`，实际 Linux 运行固定为 `ebfd3e08d1a30c8947b0fe2f2049e629d4430da7e7f346331a2e03855b747f79`。按 Windows 顺序重算可还原本地哈希；这不是代码漂移。部署快照 Git 提交与原始本地提交分开记录。
- 复用已下载的数据集、固定 SWE-bench 评分器和 Python 依赖；8 道诊断题的精确镜像引用及 image ID 均在本地缓存中，无须下载。独立源码通过 `PYTHONPATH` 加载，未改变旧实验源码。
- 与上一轮环境逐项比对：评分、数据加载、镜像准备及沙箱构造的 7 个函数 AST 一致；依赖锁、数据锁、Dockerfile 和公开探针只有换行差异；`SuiteLock` 仅新增显式 holdout 选择分支，诊断与 smoke 行为不变；`SWEBenchSandbox`、基线校验和官方结果解析一致。因此继承已通过的 3 组 gold/noop 控制，重新检查相应镜像仍存在，并执行 3 个评分容器网络探针，全部通过。每个实际运行格仍执行自身公开环境探针。
- 临时最小 Provider 配置通过 SSH 传输，权限为 0600，只包含本轮 OpenAI 所需键；未传输无关 Provider 密钥。模型请求经服务器回环端口与 SSH 加密通道转发至本机代理，评分容器使用本轮专用转发连接现有服务器代理，未修改共享 VPN 设置。退出脚本会删除临时凭据、停止评分转发，并使模型 SSH 通道退出。
- 模型列表、真实 binding、两次重试与 60 秒间隔均通过检查；远程 dry-run 为 16 格，执行配置与冻结协议一致。首格 `astropy__astropy-14365 / A` 已产生至少 10 次成功模型请求及实际工具调用，证明已进入真实执行。中途自测失败属于 Agent 解题轨迹，不能当成最终官方评分。

本地启动证据保存在 [repair-scope-luna-lab-pc-20261018](../artifacts/repair-scope-luna-lab-pc-20261018/)：`launch.json`、`preflight.json`、`setup.json`、`network-preflight.json`、`environment-readiness.json`、`component-protocol.json`。完整任务轨迹、SQLite、补丁和官方评分留在服务器 `diagnostic/runs/`；实验结束后再归档分析。此次恢复没有修改运行代码，也没有重跑已通过且未受影响的单元测试或完整 benchmark；仅继续此前获准的诊断批次。

### 6.8 真实诊断暴露的审批集成缺口与修复任务（2026-10-18）

背景：第一题 A/B 均已完成并得到官方 unresolved；第二题 `pydata__xarray-6992 / B` 在第四次模型响应后请求 `run_command / python -c` 复现问题，进入 `waiting_for_approval`。通用执行按设计不继承旧 EXECUTE 放行，也不接受旧命令前缀 allow；`run_swebench.run_agent()` 只调用一次 Runtime，遗漏审批与恢复。Runtime 正常保存等待状态，外层却继续导出空补丁、评分，并用缺失最终报告派生的 `incomplete_usage_or_cost` 覆盖暂停原因。现有 Runtime 集成测试显式审批后 resume，Docker 验收直接测试 Sandbox，均不能证明 benchmark 入口已接通。

本次目标仅是修复 benchmark 集成，保持 `src/patchloop`、A/B 提示、模型 binding、样本顺序与任务预算不变。用户已明确授权修复后续跑；不重跑第一题，不替模型修复答案，不开启确认阶段。复用 `ApprovalService.decide_current()`、一次性审批、`AgentRuntime.resume()` 和现有 checkpoint/Provider 收据，不另建策略引擎。

#### TASK-08：接通显式实验授权与审批恢复

**Files / Symbols**：`benchmarks/run_swebench.py::run_agent / drive_benchmark_runtime`；新增定向 benchmark 审批回归用例。

**Changes**：增加 `--benchmark-approval manual|sandboxed_benchmark_v1`，默认 manual。显式实验模式只批准当前任务、当前工作区和 Session 中的 Docker SWE 沙箱 `run_command`；执行策略必须为 `sandboxed_argv_v1`。仅接受无额外 ask/deny 规则、当前策略及配置版本匹配的待审批操作；调用现有服务保存 exact/once 审批，再读取原 Task 与 checkpoint 恢复。Runtime 已在等待时释放 lease，外层不能再次 prepare 操作；由 resume 重新取得 lease 后复核工作区状态和隔离身份。其他工具、明确策略限制、状态漂移、恢复不确定性仍停止。每个 Provider 工具调用最多由该循环批准一次，避免状态不断变化引起审批死循环。记录审批来源、effect 与参数指纹，不更改默认产品授权，也不更改发送给模型的消息或工具描述。

**Tests / Done When**：通过真实 benchmark `run_agent` 入口配合脚本 Provider 与替身 Docker 后端，覆盖一次/多次通用执行、人工模式暂停、同一收据不重复请求、工具不重复执行；明确限制和非 SWE Docker 环境不自动批准。

#### TASK-09：恢复原暂停任务并保留实验来源

**Files / Symbols**：`run_swebench.py::load_approval_resume / main`；`run_component_ablation.py::accept_runner_maintenance / archive_approval_interruption / main`。

**Changes**：增加显式 `--resume-approval`，仅针对已核对的单格审批等待；从同一数据库恢复 Task ID、Session、workspace、消息、预算和 Provider 收据，不重建仓库或新开模型任务。校验 execution、budget、Provider binding 和镜像；本轮仅支持原已授权的无费用上限配置。原暂停格完整复制到 `interruptions/<cell>` 并验证原清单，恢复后的工作副本另生成清单。原评分材料改存 `grading-before-resume`，使用新评分 ID；活动执行耗时累计此前执行时间，排除离线等待时间。

源码维护通过显式 `--accept-runner-maintenance` 接受：先验证旧协议和全部既有格清单，仅允许两个 benchmark 入口文件改变；Runtime、提示、工具、依赖、Provider、样本及预算任一变化均拒绝。旧源码与协议保存到 `maintenance/approval-resume-v1`，记录前后哈希及直接沿用的已完成格。已完成格只校验并跳过；非审批中断不自动重跑。归档/维护自身中断时保留现场并停止，不能自动接受未校验的新文件清单。

**Tests / Done When**：暂停后重新创建 Runtime/Provider，仍使用同一 Task/checkpoint，已有模型响应不重发、用量连续累计；改动模型/预算/提示或篡改证据时拒绝；既有完整格不执行；只有审批格收到恢复参数，其他新格按原顺序运行。

#### TASK-10：准确报告暂停原因并继续诊断

**Files / Symbols**：`run_swebench.py::task_stop_reason / main`；原实验文档与本轮归档。

**Changes**：审批等待不进入官方评分，输出 `outcome=not_evaluated`、`stop_reason=approval_required`。缺失最终报告单列 `usage_status=task_report_unavailable`，原始 token 收据保留，不覆盖主要停止原因。已完成任务仍执行官方评分；真实未知用量/费用保持已有停止保障。暂停格与正式 unresolved 分开，不用空补丁表示尚未执行完的任务。

**Tests / Done When**：覆盖审批暂停不调用评分器、无最终报告仍保留审批原因、已完成任务未知用量仍停止；保持已有官方结果/暂停结果分离测试。通过后同步两份 runner，复核冻结提示与环境证据，恢复第二题 B 并继续剩余格，记录实际恢复事件与首个通用命令成功执行；已通过且未受影响的控制与测试不重跑。

执行顺序：TASK-08 → TASK-09 → TASK-10。当前无外部设计 blocker；服务器连接和代理按实际启动检查处理，不能把未启动或未完成写成实验通过。

### 6.9 TASK-08/09/10 交付与首次恢复验证（2026-10-18）

已实现第 6.8 节三项任务。新增 `tests/unit/test_benchmark_approval.py`，使用实际 benchmark 入口、Runtime、SQLite 和审批服务，替换 Provider 与 Docker 执行，不调用真实模型。初轮分批通过 18 个新增参数化用例和 5 个直接相关的既有用例；包括原 Task 跨进程恢复、已有响应不重发、命令只执行一次、授权范围与现场变化检查、暂停不评分、暂停原因优先、逐格跳过和来源校验。不是一次全量测试的结果；此前通过且未受影响的用例未扩大重跑。

北京时间 19:08:07 启动首次恢复，运行源码只更新两个 benchmark 入口，Linux 源码哈希为 `43f16f1d319df31fda91154377d0e1281283c46a53701d3f68f91a1995e25292`。第二题 B 保留 Task `swe-e44abcc7a1554861845071216b32c7cd`；原 78 条事件前缀字节不变、4 个 Provider 请求均未重发，事件 85 保存一次性审批，事件 92 执行原待审批命令一次。该命令复现 xarray 的 `ValueError: __len__() should return >= 0`，模型收到结果并继续到累计 19 次成功请求。第一题 A/B 完整清单及文件哈希均未变化。

随后在首次恢复中发现两项遗漏，批次再次停止；不能把“审批恢复成功”写成“整个实验恢复成功”。本次恢复与新问题的完整轨迹保留在原 `diagnostic`，旧审批暂停副本保留在 `diagnostic/interruptions`，原协议及源码保留在 `diagnostic/maintenance/approval-resume-v1`。

#### TASK-11：恢复时独立保留旧派生证据

**Problem**：`write_failure_evidence()` 使用独占创建保护既有报告。恢复分支已保存原配置和评分目录，却漏掉 `<instance>.evidence.json`，任务完成后因 `FileExistsError` 停在导出阶段，尚未进行新的官方评分。

**Files / Changes**：在 `run_swebench.main()` 的已验证恢复分支，将旧证据改存 `<instance>.evidence.before-resume.json`，拒绝覆盖已有归档。完整旧格仍保存在 interruptions；保持 evidence API 的独占写入契约，新的 Task/trace 生成新的证据报告。

**Tests / Done When**：扩展 runner main 回归，实际调用证据写入函数，覆盖旧证据、旧评分均保留、恢复后可重新导出并进入评分、工作区不重建；不再用空函数替代该关键写入。

#### TASK-12：通用执行后测试工具仍使用容器 Python

**Problem**：`run_command` 启用 Docker 的原样 argv 模式，防止修改已授权的命令。`run_tests` 却仍把 Python 替换成宿主机 `sys.executable`，此前 Docker 的兼容映射不再执行，因此容器报宿主机 venv 路径不存在。原公开探针在通用执行前运行，不能覆盖这个工具顺序问题。

**Files / Changes**：仅修改 `tools/execute.py::RunTestsTool._normalize_command()`：Docker context 选择容器 PATH 中的 `python`；本地进程继续用宿主机解释器。保留 pytest/unittest 参数与路径限制、`run_command` 原样 argv、所有提示及工具描述。不要用重新映射任意通用命令的方式修复。

**Tests / Done When**：实际 benchmark Runtime 连续执行 `run_command → run_tests`，覆盖 pytest 和 unittest；本地解释器、越界路径及任意脚本限制保持。部署后用同一 SWE Docker 镜像执行该顺序的无模型探针，再继续模型实验。

**实验处理**：第二题 B 的两次 `run_tests` 已受环境错误影响，模型已结束，不能在终态强行 resume，也不能仅补评分便当成有效对照。保留失败格，建立新的冻结执行目录，只重跑第二题 B 及尚未执行的 13 格。第一题 A/B 没有调用通用执行；两组最后的 `run_tests` 均正常退出 0，没有解释器错误，可校验后原样沿用。新目录记录来源清单及排除原因，不放宽原来只允许两个 runner 文件变化的维护入口。A/B 提示、Provider、预算、样本和次序保持；确认阶段不启动。

### 6.10 补充修复验收与继续执行（2026-10-18）

TASK-11/12 已完成。测试在第 6.9 节已经通过的基础上增量执行；当前共覆盖 35 个不同的定向参数化用例，分批通过，不是一次全量回归。新增覆盖包括实际证据独占写入、旧报告保留、通用命令后 pytest/unittest 的容器解释器，以及本地执行仍用宿主机解释器；相关参数/路径拒绝与通用 argv 不变的既有用例通过。

最后两批命令与结果：

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_benchmark_approval.py::test_tests_after_general_command_use_container_python tests/unit/test_benchmark_approval.py::test_runner_main_keeps_approval_pause_ungraded tests/unit/test_tools.py::test_local_test_runner_still_uses_host_interpreter tests/unit/test_tools.py::test_run_tests_rejects_arbitrary_python tests/unit/test_tools.py::test_run_tests_rejects_external_config_path -q --disable-warnings --maxfail=2
6 passed, 1 failed：恢复导出实际成功；新增测试读取 UTF-8 JSON 时误用 Windows 默认编码。

.venv/Scripts/python.exe -m pytest 'tests/unit/test_benchmark_approval.py::test_runner_main_keeps_approval_pause_ungraded[True]' tests/unit/test_tools.py::test_general_command_dispatch_requires_claim_and_keeps_exact_argv -q --disable-warnings --maxfail=1
7 passed in 11.04s：测试显式使用 UTF-8 后通过，未改产品行为。
```

Ruff 检查涉及的两个 runner、执行工具及测试文件，通过；相关文件 `git diff --check` 通过。未跑全量测试、未重跑未受影响的模型场景。服务器另通过 Policy Gateway 执行 `通用 Python 命令 → run_tests pytest --version`，两个命令都退出 0；同一 xarray SWE 镜像、无模型调用。探针记录见 [container-python-probe.json](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/container-python-probe.json)。

北京时间 19:19:13 在 `/data/PatchLoop/repair-scope-luna-20261018/diagnostic-v2` 启动，PID 17532，Linux 源码 SHA-256 为 `c31a4bd9439b354d58eda7363f64ed440aa4e5c9bdf73bb217d99e4f76d14df0`。已核对实际 Provider binding 和 A/B 工作流提示与原协议一致，工具文件 AST 除 `RunTestsTool._normalize_command()` 外相同。原第一题 A/B 完整复制并通过清单验证；驱动跳过这两格，从第二题 B 开始。旧 `diagnostic` 不覆盖，凭据仍在本轮后台脚本退出时删除。

本地证据见 [continuation-records](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/)：两次续跑的 launch/preflight、原任务恢复观察、容器探针、`diagnostic-v2/carry-forward.json` 以及新冻结协议和阶段进度。启动记录不能替代最终官方评分；最终状态以服务器当前进度与后续完整归档为准。

截至北京时间 19:21:18，新的第二题 B 已产生 18 次成功模型请求，一次通用命令审批后继续执行，随后 `run_tests` 的有效命令为容器 `python -m pytest ...`、退出码为 0。当前 Task 为 `swe-b726c5e4ff7b4872af8b636bba4ea75c`，仍在执行；这是实际工具链修复证据，不代表该题已获官方 resolved。详见 [continuation-v2-observation.json](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/continuation-v2-observation.json)。

随后第二题 B 正常完成、证据导出和官方评分均成功执行，结果为 unresolved，未出现新的工程停止原因；驱动自动进入第二题 A。目前已完成 3/16 格，包括沿用的第一题两格。该结果区分了“工程链路已恢复”和“模型答案仍未通过官方测试”。最新快照见 [continuation-v2-latest.json](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/continuation-v2-latest.json)。

### 6.11 网络恢复后的显式 Provider 断点续跑（2026-10-18）

后续完成了 8/16 格，第五题 `sphinx-doc__sphinx-7590 / A` 在第 52 次模型请求因连接空闲超时暂停。原请求已经发送，没有完整响应，也没有可确认的完整用量。网络恢复不等于原请求已完成；原 Runtime 默认拒绝重发，并且累计预算预留还会对未知用量暂停。用户明确授权“网络/代理已恢复，请补齐必要的断点恢复接线后继续”。

本次新增 `--resume-provider-request <原请求 ID>`：通过既有恢复入口沿用原 Task、Session、workspace、消息及预算，只对 checkpoint 指定的失败传输请求授权一次重发。要求请求仍 pending、没有已提交响应、没有进行中的尝试、最后错误属于 timeout/connection/truncated，且没有待执行工具 Effect。租约取得后仍按原请求身份和输入摘要校验；成功响应和已执行工具不重放。旧失败尝试原样保留，新尝试使用新 ID，记录 `provider.request.retry_authorized`。

当前显式恢复仅支持累计费用、输入 token、输出 token 均未设上限的实验配置；不改绑定或任务预算，不清零已用步数/时间。只接受该请求既有尝试的未知用量，在本 Runtime 后续审批恢复中继续有效；不放行其他失败请求，不自动授权跨进程再次恢复。原请求重发失败仍暂停。报告保留 unknown，不把重发成功解释为旧费用已知；benchmark 仅在任务最终完成、对应请求有明确授权和成功收据、全部未知尝试及未知步骤均可对应时允许后续格继续。未完成任务不进入官方评分。

维护入口在显式 Provider 恢复模式下，允许两个 benchmark 入口以及 `runtime.py`、`execution/model_calls.py` 改动；其他冻结源码、提示、Provider、样本及预算仍要求相同。旧协议/源码保存在 `diagnostic-v2/maintenance/provider-resume-v1`，原暂停格保存在 `diagnostic-v2/interruptions/sphinx-doc__sphinx-7590-r1-A`。8 个完成格先核验原清单再跳过。

定向回归分两批通过：15 个用例覆盖真实 Runtime 传输恢复、再次失败、恢复后的新命令审批、runner 导出、驱动跳过和维护范围；7 个用例覆盖错误/已完成请求拒绝、冻结配置复核，以及原默认恢复保护。共 22 个不同用例通过，Ruff 和相关差异空白检查通过；未运行全量测试或未受影响模型场景。

北京时间 20:24:36 启动恢复，后台 PID `33814`，源码 SHA-256 为 `a97823472b63f39e85891da7cb9b3dfbae021970eb412d0dee44ad2da31fb1ce`。启动前模型列表健康检查发现本机代理只监听 IPv4，隧道明确改为转发到 `127.0.0.1:64201` 后通过；服务端绑定地址未变。临时凭据仍在本轮脚本退出时删除。

20:25:27 的实际核对确认：原 900 条 trace 事件前缀字节不变，8 个完成格清单不变；原失败请求已成功返回，随后累计新增 5 次成功响应，Sphinx A 仍在执行。保留原 Task `swe-ae01690977ff4a30add4a408365a5938`，剩余 7 个新格依原顺序执行。该核对证明恢复接线生效，不代表任务或实验最终完成。

本地证据： [provider-resume-v1-preflight.json](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/provider-resume-v1-preflight.json)、[provider-resume-v1-launch.json](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/provider-resume-v1-launch.json)、[provider-resume-v1-observation.json](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/provider-resume-v1-observation.json)。

**随后终态（20:25:48）**：恢复后新增 8 次成功模型响应，未再次发生传输错误；Sphinx A 因既有工具恢复失败组达到上限结束，`termination_kind=no_progress`。准确的终止组是 `edit / replan_required / sphinx/domains/cpp.py`：模型在测试失败后没有先更新 TODO，又请求 `apply_patch`，被既有恢复约束拒绝，重复记录达到上限。不能把这一终止直接写成网络重试失败或 pytest 重试上限。当前 runner 将该格记为 `task_status=failed / outcome=not_evaluated / stop_reason=task_not_completed`，驱动停止；仍为 8/16 格完成，7 格尚未启动。本次未重置任务、未放宽 TODO/恢复规则、未替模型修改答案，也没有将失败任务伪装为完成格跳过。

临时凭据已随后台脚本退出删除。终态快照见 [provider-resume-v1-latest.json](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/provider-resume-v1-latest.json)；约 9 MB 的 [原始恢复记录归档](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/provider-resume-v1-records.tar.gz) 包含该格配置、Task/结果报告、补丁、SQLite 和完整 trace。如何将正常失败终态计入后续批次、或是否另行修改工具恢复约束，是下一步实验处理；不混入本次网络断点修复。

### 6.12 保留失败终态、补评分并继续批次（2026-10-18）

用户随后明确授权保留 Sphinx A 的失败结果，补做官方评分并继续剩余实验。本次只修改 `benchmarks/run_swebench.py`、`benchmarks/run_component_ablation.py` 及定向测试；不修改 Runtime、工具恢复规则、A/B 提示、Provider binding、样本或预算。

**终态处理**：`failed + ended` 且 `termination_kind` 为 `no_progress` 或 `budget_exceeded`，表示 Agent 已结束一次解题尝试，允许将其留下的补丁送官方评分。Task 的 failed、原失败原因和全部轨迹保留；官方 resolved/unresolved 与 Agent 自身是否成功结束分开记录。已完成评分且通过原用量门禁后，实验格可记 complete 并继续下一格。这里的 complete 表示该格采样和评估流程完成，不表示 Agent 成功完成任务。Provider、状态一致性等工程故障，以及审批等待、暂停和恢复未决仍不能按此路径跳过；评分器错误也仍停止批次。

**旧格补评入口**：新增 `--grade-failed-task <Task ID>`。先验证既有清单，将完整失败格保存到 `interruptions/<cell>-before-terminal-grade`，与第 6.11 节的网络暂停归档分开。入口再次核对 Task 身份、冻结 execution/budget/binding、原结果、补丁哈希和归档文件。只读取已经保存的 `predictions.jsonl` 调用原官方评分器；不调用 AgentRuntime、工具、ProviderFactory，不重建工作区，不重新导出补丁，也不修改原 Task、trace、数据库、配置和预测文件。新增评分耗时单列，原解题耗时保持原值。

**未知用量与汇总**：Sphinx A 原超时请求的 unknown 不消除。只有既有显式恢复授权、成功收据、未知尝试及未知步骤全部对应，且累计费用未设上限时，才沿用已授权恢复的继续条件。合法评分失败格进入固定样本的结果对比；其不完整 token/费用仍不进入完整配对成本比值。不能通过把 task_status 改为 completed、把 unknown 改为零或删除失败格来继续。

**回归结果**：分批通过 25 个不同的定向用例，覆盖补评分不执行 Agent、补丁与轨迹不变、原失败状态保留、评分器异常停止、篡改证据拒绝、未知用量授权、失败格汇总、CLI/驱动只处理指定格并跳过已完成格，以及维护入口拒绝提示和 Provider 漂移。初轮仅测试夹具遇到 Windows 默认编码和状态枚举组合错误，修正测试后通过；未修改产品语义来迎合用例。Ruff 与相关差异空白检查通过；未跑全量测试，未重跑已完成模型场景。

**服务器启动**：北京时间 20:39:40，PID `35455`，源码 SHA-256 `28866ff50701a8fdc83875577144c9c40721741954bdc0428b4109afb1e40891`。启动前核验全部 9 格清单与冻结源码，8 个完成格原样跳过。旧源码和协议保存在 `maintenance/terminal-grading-v1`；沿用未受影响的镜像和环境控制，仅重做代理、模型列表、资源与配置检查，未添加额外模型探针。后台先补评原 Sphinx A，再按冻结顺序执行剩余 7 格；临时凭据随本轮后台脚本退出删除。

**实际验收**：20:41:09 核对时，Sphinx A 补评分已完成，官方结果为 unresolved：补丁成功应用，目标测试 `test_expressions` 仍失败，24 项 PASS_TO_PASS 通过。补评分耗时约 53.77 秒，新增模型调用为 0。Task 仍为 `failed / ended / no_progress`；unknown usage 保留，`usage_complete=false`，通过已有显式请求恢复证据继续批次。原 Task、SQLite、trace、配置、预测及其他旧文件哈希不变，另外 8 格清单不变。此时累计 9/16 格评估完成，Sphinx B 已启动，2 次请求已开始、1 次成功返回。

本地 [终态评分观察记录](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/terminal-grading-v1-observation.json) 与 [评分及来源归档](../artifacts/repair-scope-luna-lab-pc-20261018/continuation-records/terminal-grading-v1-records.tar.gz) 已同步；归档含官方 report、评分日志、失败 Task 和补丁、结果清单及维护来源。原完整 trace/SQLite 仍在第 6.11 节归档内，两份归档通过文件哈希对应。此处仅确认补评分完成和后续任务已开始，不代表剩余 7 格已完成。
