# Coding Agent 工具执行与反馈能力补齐开发方案

设计日期：2026-10-19。开发交付：2026-10-22，TASK-01～08 已完成初次实现及离线验证；同日审查发现的 TASK-03 最终消息丢尾、TASK-05 SWE-bench cwd 覆盖问题已修复，见第 7.4 节。2026-10-23 已修复后续审查补录的 TASK-04 环境 cwd 错报、TASK-07 拒绝路径乱序提交两项 P2 问题，回归与交付证据见第 7.6 节。2026-10-26 服务器真实 Docker cwd 专项四项通过，单配置真实测试已完成；原二十题中四道 Sphinx 因评分网络故障按用户指示跳过，其余十六题官方评分为 **8 resolved / 8 unresolved（50%）**，见第 7.7 节。五项能力均保持显式启用，产品默认不变。

## 1. Goal

在失败反馈/TODO 门禁优化之后，补齐五类能力中对 PatchLoop 有明确价值的部分：更及时的编辑反馈、更可靠的工具输出、准确而精简的环境信息、显式命令工作目录，以及受控的只读并行。

本方案不把书中的五条描述直接当作产品必须满足的规格，也不以五项全部完成作为继续 benchmark 的前提。

| 能力 | 当前实现与缺口 | 本轮决定 |
| --- | --- | --- |
| 并行工具、流式执行、级联中止 | Provider 已接收 SSE；Runtime 等完整响应后串行执行工具。`ToolContext` 含调用局部可变字段，不能直接在线程池里共用 Gateway | 最后接入完整响应之后的只读并行，先隔离调用状态。暂不边生成边执行，不推断依赖图，不因一个普通错误取消独立调用 |
| 精细上下文管理 | `read_file` 已支持行范围、实际行号、长行 offset；已有工具限长、批次限额和 `read_history`。命令默认主要展示尾部；原始采集最多 2 MiB，并不保证保存无限输出 | 保留现有机制，补充命令输出首尾展示和准确的缺失标记；不重写压缩、检索或历史存储 |
| 动态环境信息 | layered 已支持 environment 块和按语义哈希变化发布，但当前主要填 backend、repository/cwd，部分字段为 unknown | 复用现有发布通道，补充当前 Git HEAD/分支和变更计数；不每轮注入整份 Git 日志/diff，不把观察值当成授权或验证凭据 |
| 命令环境状态 | 本地进程和 Docker workload 按调用启动；没有通用的跨调用 Shell 状态。`run_command` 当前以仓库根为 cwd | 增加显式、仓库内的 `workdir`，并说明新进程语义。暂不实现默认持久 Shell、PTY 或后台服务注册表 |
| 编辑后即时反馈 | 写工具已有原子写入、文件前置条件与归属记录；测试可发现语法问题，但写入后没有自动语法诊断 | 首先接入 Python 编译期语法检查，直接复用标准库；仅反馈，不回滚、不自动修复、不形成新的 TODO/完成门禁 |

范围基于 `a26f551` 及当前工作区，包含已完成的 `feedback_v1`、layered 信息管理与 harness 压缩解耦等改动。不得用 HEAD 中尚未包含这些工作的旧实现作为唯一基线。

**Non-Goals**：更换模型、修改修复范围核对 A/B 提示词、重新设计上下文压缩、增加语义审核模型、整套 LSP、多语言自动 lint、自动执行仓库 hooks/格式化器、命令并行、跨 Session 记忆。本方案也不承诺上述改动一定提高 SWE-bench 解题率。

## 2. Design

### 2.1 采用哪些成熟设计

来源复核于 2026-10-19；源码参考固定版本，避免把后来版本变化混入设计。Claude Code 的闭源内部调度不作为已验证事实。

| 来源 | 可确认的设计 | PatchLoop 的采用方式 |
| --- | --- | --- |
| [Codex 工具并行调度](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/core/src/tools/parallel.rs) | 根据工具是否支持并行选择调度，取消与普通工具错误分开处理 | 工具显式声明并发安全；默认独占，只给已审计的读取工具开放 |
| [DeepSeek Harness 批次调度](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/core/agent-loop/src/tool-calls.ts)与[工具契约](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/core/tools/src/index.ts) | 有界并发池、独占调用作为屏障；执行可以重叠，结果按模型顺序提交；取消后停止启动并等待已启动工作结束 | 复用调度原则，保留 PatchLoop 自己的 SQLite 提交、审批与恢复边界 |
| [OpenAI Codex Prompting Guide](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide) | 建议批量读取、行号作为元数据、长输出保留开头与结尾 | 沿用当前行号和分页能力；首尾展示使用 PatchLoop 现有预算，不照搬示例的 token 数值 |
| [Claude Code hooks](https://code.claude.com/docs/en/hooks#add-context-for-claude)与[运行方式](https://code.claude.com/docs/en/how-claude-code-works) | 可在工具后追加反馈；代码智能插件可在编辑后提供诊断。不能据此声称每次编辑默认跑全量 lint | 采用工具结果附带轻量诊断的方式，首版只做标准库能可靠完成的 Python 语法检查 |
| [DeepSeek Harness Bash 工具](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/shell/tool-bash/src/index.ts) | 工具说明明确每次调用使用新 Shell，提供 `workdir`；后台任务另有生命周期 | 先补显式工作目录，证明默认共享一个 Shell 并非必要条件 |
| [Codex Shell snapshot](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/core/src/shell_snapshot.rs)与[进程管理](https://github.com/openai/codex/blob/8c076942cb70fba8e5c4732c23f1faabc4aed484/codex-rs/core/src/unified_exec/process_manager.rs) | 环境快照和长运行进程有专门实现与生命周期 | 不把“环境可复用”简单等同于所有命令共享一个可变 Shell；本轮不移植整套终端系统 |

这些是工程能力，不作为本项目独创算法。新增实现优先复用 Python 标准库、现有 GitAdapter、输出采集器、Gateway 和 ContextBuilder，不引入另一套 agent 框架。

### 2.2 模块职责与统一边界

```text
ModelCallService：完整响应验证、用量与请求提交
  → Runtime / ToolExecutionService：批次编排、预算、租约、输入版本、恢复
    → Gateway：参数与权限检查、调用、结果分类
      → tools / sandbox：实际读取、写入、执行及有界输出
    → 原有收据与 effect 提交
  → ContextService：从已提交事实生成有界消息，按原顺序追加
  → 下一次模型请求
```

- Runtime 只组织步骤；环境采集、语法检查、输出渲染和并发调度分别放进对应模块，不继续集中到 `runtime.py`。
- Raw History 保存已捕获证据；状态栏只发布简短的当前观察；Task Notes 不承接 Git 状态、命令计数和语法检查缓存。
- 所有新能力保留 `feedback_v1`：反馈不自动变成任务终止条件。权限拒绝、未知副作用、租约丢失、真实预算仍走原有处理。
- 新数据遵守现有脱敏和非可信内容处理。文件名、分支名、工具输出不是指令。
- 时间戳保存在事件或观察元数据中；不把“本轮当前时间”放进静态提示词，也不让采样时间单独触发环境重发。
- 新运行身份与旧实验分开。不能更新已冻结实验的配置、提示词或证据来伪装兼容。

### 2.3 独立配置与交付顺序

在 `TaskExecutionConfig` 增加下表中的冻结字段，旧默认值序列化省略。**本方案交付时产品与 benchmark 均保留旧默认，新增能力显式启用**；默认切换另行决定，避免后续无法区分各模块的效果。

| 字段 | 历史/交付默认 | 新值 | 约束 |
| --- | --- | --- | --- |
| `post_edit_diagnostics` | `off` | `python_compile_v1` | 适用于内建四种文件写工具 |
| `command_output_presentation` | `legacy_tail_v1` | `head_tail_v1` | 仅支持 `tool_output_policy=bounded_evidence_v2` |
| `environment_observation` | `legacy_v1` | `workspace_v1` | 仅用于 layered；仍受 `context_features.execution_environment` 总开关控制 |
| `command_workdir_policy` | `repository_root_v1` | `repository_relative_v1` | 首版仅用于 Docker 的 `sandboxed_argv_v1` 通用命令 |
| `tool_scheduling_policy` | `serial_v1` | `read_parallel_v1` | 首版并发上限固定为 4，仅内建只读白名单 |

配置必须贯穿创建、工具绑定、恢复、相关配置哈希、报告和实验身份。恢复不能覆盖配置；旧任务缺少字段时仍走原行为。工具 schema 仅在对应功能开启时改变。

不修改 Provider 的 `max_tokens`、重试次数或网络重试间隔；“模型能返回多个 tool call”与“执行器并发执行”是不同控制点。

## 3. Implementation Tasks

### TASK-01：冻结配置并建立本轮兼容基线

**Goal**：各项能力能独立启用、独立关闭，历史任务与历史实验行为不漂移。

**Files / Symbols**

```text
src/patchloop/domain.py:TaskExecutionConfig / TaskReport
src/patchloop/cli.py:run_task / start_session_task / list_tools
src/patchloop/execution/bootstrap.py
src/patchloop/execution/checkpointing.py
src/patchloop/persistence/checkpoint_models.py
src/patchloop/context/service.py:context_config_hash
src/patchloop/tools/gateway.py:ToolPolicy.version
benchmarks/run_swebench.py
benchmarks/run_component_ablation.py
tests/acceptance/check_tool_recovery_compatibility.py
```

**Changes**

1. 接入 2.3 的五个字段；CLI 使用对应连字符选项名。所有默认保持旧行为，不用一个总开关同时开启五项。
2. 在现有配置/检查点机制内加入身份校验；新字段非默认值才进入旧序列化中不存在的键。恢复配置不一致时，在 Provider 和工具执行前拒绝。
3. 新报告使用可省略的配置对象记录启用项，不增加一组与既有工具结果重复的计数器。
4. benchmark runner 透传显式选项并冻结到 protocol/effective execution；没有指定时保持原协议结构。此 Task 只接离线配置，不启动实验。
5. 以实施开始时的工作区保存源码清单与哈希，复用现有兼容性对照程序。已有七条 golden 差异不是通过更新 fixture 消除的问题；区分既有差异与本方案新增差异。

**Tests / Done When**

- 扩展现有 `test_domain.py`、CLI 与 component runner 配置用例，覆盖默认省略、显式值 round-trip、冻结、非法组合及恢复错配。
- 默认全关闭时，与实施前固定源码的离线轨迹一致。比较沿用既有归一化，不删掉新发现的业务差异。

### TASK-02：写入后附带 Python 语法诊断

**Goal**：模型在下一轮看到本次文件写入引入的语法问题，而已完成写入仍保持准确的成功语义。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/tools/write.py:_write_with_ownership / FileMutationPreview
src/patchloop/tools/base.py:ToolContext
src/patchloop/tools/gateway.py:调用结果构造与 _finish
src/patchloop/tools/syntax.py（新增，小型纯检查器）
src/patchloop/domain.py:ToolResult
src/patchloop/context/observation.py
src/patchloop/context/presentation.py
src/patchloop/context/tool_batch.py
tests/unit/test_tools.py
tests/e2e/test_effect_recovery.py
```

**Changes**

1. 首版只处理 `create_file`、`write_file`、`replace_text`、`apply_patch` 成功修改的 `.py` 文件。使用本次已经授权并实际写入的目标内容，不重新读取其他文件，不自动扫描整个仓库。
2. 复用标准库 `compile(source, filename, "exec", dont_inherit=True, optimize=0)`，只编译、不执行、不 import 仓库代码、不生成 `.pyc`。不自动运行 Ruff、pytest、项目脚本或仓库配置中的命令。
3. 检查器使用 PatchLoop 当前 Python 语法，必须记录 `checker_python`。这不是目标容器的完整兼容性验证；不同版本的语法差异交给实际执行环境测试判断。
4. 单文件上限为 256 KiB UTF-8；超出、非 Python、内容未变化分别返回 `skipped` 和固定原因。捕获 `SyntaxError`、`IndentationError` 以及检查器的普通异常；普通内部错误变成 `unavailable`，不能否定已经发生的写入。取消、进程终止和租约异常仍上传原有控制路径，不用宽泛异常捕获吞掉。
5. `ToolResult` 增加默认省略的 `post_edit_diagnostics`。记录工具调用关联、相对路径、目标内容 SHA-256、检查器版本、`clean/invalid/skipped/unavailable`、首个错误的行列与短消息。错误文本脱敏，不附整份源代码；展示最多 512 本地估算单位，并纳入现有单工具/批次预算。
6. 写入成功但语法无效时，`ToolResult.success=True`，不设置工具失败码，不增加失败次数，不自动回滚、不禁止继续调用。示例展示：`文件已写入；Python 3.x 编译检查在第 12 行发现 SyntaxError；尚未运行测试。`
7. 诊断随同一份工具收据提交与恢复，不能额外创建“检查成功则任务成功”的状态。已提交收据重放时复用原诊断；旧收据或恢复确认的写入没有诊断时显示未检查，不能补写虚假的 clean。
8. 语法诊断不进入现有测试通过计数，不改变 `verification_summary` 的测试结论。压缩可概括诊断，但原内容保留在该工具结果的历史引用中。

**Tests / Done When**

- 四种写工具共用参数化用例：正确代码、缺括号/缩进、无变化、非 Python、超限；文件实际写入与诊断内容哈希一致。
- 一个 FakeProvider 流程：写入错误 → 下一轮看到诊断 → 修正 → 正常结束；写入错误不触发 TODO 门禁或自动重试。
- 沿用写入提交后中断恢复用例，验证不重复写、不重复检查、不把语法 clean 记成测试通过。
- 使用带顶层副作用的合法 Python 文本，验证仅编译、绝不执行；没有新增依赖和仓库生成文件。

### TASK-03：补齐命令首尾展示与采集完整性

**Goal**：长输出的前部原因和尾部结论都能进入有限展示，且模型知道哪些内容已保存、哪些内容从未捕获。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/sandbox_output.py:CapturedOutput / collect_process_output
src/patchloop/sandbox.py:LocalProcessSandbox / DockerSandbox / 输出组合
src/patchloop/tools/execute.py:_record_history_capture / _record_timeout_capture
src/patchloop/context/tool_batch.py
src/patchloop/context/history.py
tests/unit/test_sandbox_output.py
tests/unit/test_tools.py
```

**Changes**

1. 保留现有流式排空 stdout/stderr 和 2 MiB 共享历史采集上限。增加有界的首部缓存，与现有尾部缓存一起生成 `head_tail_v1` 展示；内存占用不得随进程总输出增长。
2. 最终展示正文上限仍为 `min(request.max_output_chars, 8000)`。stdout/stderr 分开标注：两条流先各分一半字符预算，较短流未用的额度让给另一条；每条流在自身额度内约一半保留开头、一半保留结尾。分隔标题和省略标记也计入总字符上限。短输出完整展示，首尾重叠时去重。
3. 保留原始字节计数和 UTF-8 流式解码。字符限额不是 token 限额；完整工具消息仍必须经过现有 ContextEngine 和批次容量检查，不能因正文小于 8000 就跳过发送窗口校验。
4. 明确区分 `display_omitted`、`history_capture_incomplete` 与 `history_missing_bytes`。超出采集上限时只能说“可回查已捕获部分”，不得说“完整输出已保存”。未知缺失字节数仍标 unknown。
5. 复用 `read_history` 的证据引用，不另建临时日志读取工具。展示中的尾部若不属于已保存前缀，继续作为独立捕获片段保存，标明来源；不要给非连续文本伪造连续行号或 offset。
6. 正常退出、非零退出、OOM、超时和取消使用相同展示规则。不得改变 exit code、termination、验证结论或清理行为。旧策略保留原尾部字节表现。

**Tests / Done When**

- 扩展现有双流/UTF-8/中断输出用例；长日志第一行错误和最后一行总结都保留，正文与元数据不越界。
- 覆盖大于 2 MiB、空流、只有 stderr、无换行长行、首尾相交；历史缺失标志与回查内容一致。
- 扩展现有 `test_command_batch_preserves_source_truncation`，确认后续批次裁剪不把源头不完整改成完整，也不破坏 JSON。

### TASK-04：复用 layered 发布当前工作区观察

**Goal**：模型看到足够的当前环境事实，同时避免把状态栏变成第二份上下文摘要。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/execution/environment.py（新增，观察采集器）
src/patchloop/execution/scope.py
src/patchloop/execution/context_bridge.py:ContextFactsPort 接线
src/patchloop/context/runtime_contracts.py:ContextExecutionFacts
src/patchloop/context/layered_workflow.py:environment 构造
src/patchloop/context/builder.py:environment 发布
src/patchloop/workspace/git.py:GitAdapter
tests/unit/test_workspace_git.py
tests/unit/test_context_builder.py
tests/integration/test_layered_harness_runtime.py
```

**Changes**

1. Execution 层采集，Context 层只投影和发布。复用 `GitAdapter` 的参数向量、环境清理与状态解析；不从 Git 文本重新推断 TODO，不写 Task Notes，也不修改 ownership ledger。
2. 新观察包含仓库根、默认 cwd、backend、已验证的容器工作区映射、Git HEAD、branch/detached、tracked staged/unstaged/conflict 计数，以及 untracked 是否存在。首版不展示文件清单、提交日志和完整 diff；需要这些信息时由模型调用工具读取。
3. 用有界的轻量 Git 观察入口，保留现有完整 `status()` 供归属管理使用。自动观察禁用 hooks/fsmonitor/可选锁，使用 `--untracked-files=no` 的 tracked 状态；单独用 `ls-files --others --exclude-standard -z` 有界检测 untracked，读到第一条完整记录即可确认存在，不在应用层构造全量路径清单。所有 Git 操作共用本次 deadline；各字段不足以确认时标 unknown，不能把截断计数当精确总数。
4. Git 观察总 deadline 为 1 秒、stdout/stderr 总采集上限为 256 KiB；复用现有有界进程采集，不直接用无界 `capture_output` 接海量状态。超时、无 Git、非 Git、空仓库返回 partial/unknown，不停止任务。正常观察以单调时钟节流至最多每 5 秒一次；本批发生写入/通用执行、首次启动或 resume 后下一次正常请求强制刷新一次。多工具写入只触发一次刷新。
5. 在每次**新的普通模型请求准备阶段**取得一次观察，后续同一请求的 Provider 重试、选档、压缩重试不再采样。一次观察可被同一请求的多次 Context build 复用。
6. 当前主机 OS/Python 不能冒充容器环境。优先使用已有沙箱身份/能力探测证据；尚无目标 Python/Shell 证据则保持 unknown，不为了状态栏每轮启动容器。明确 `shell_state=per_call`，默认 cwd 不跟随上一条命令内的 `cd` 改变。
7. 延用 environment 块 256 本地估算单位的预算。优先保留 cwd/backend、HEAD/branch、变更计数；长路径/分支展示使用明确省略标志。正文超预算则降级为更小投影或省略该可选块，不使任务压缩失败。
8. 语义哈希包含展示事实与可用性，不包含采样时间、探测耗时。相同事实不重发；变更时只在末尾追加新版本，不改写已有消息。checkpoint/新 epoch 仍由现有发布状态决定何时补入当前版本。
9. 恢复旧 pending request 时保留其冻结消息，不能用新观察改写已发送请求；恢复到下一次新请求才刷新。观察不是仓库锁或一致性快照，不能替代执行前的文件前置条件和真实验证证据。

**Tests / Done When**

- 初次发布；时间变化但事实不变不重发；branch/HEAD/dirty/可用性变化发布一次；关闭功能保留旧消息。
- 覆盖 detached HEAD、unborn branch、非 Git、Git 超时及输出超限；没有把 unknown 当 clean。
- FakeProvider 两轮和断点恢复用例验证前缀追加、单请求只采样一次、旧 pending request 不被改写；验证状态的通过/失败不受 Git 展示变化污染。

### TASK-05：用显式工作目录覆盖常见 Shell 状态需求

**Goal**：通用命令可在仓库子目录运行，目录选择与审批、执行证据一致，避免依赖隐式持久 Shell。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/tools/execute.py:SandboxedCommandInput / RunCommandTool
src/patchloop/sandbox.py:CommandSandbox / DockerSandbox 命令构造
src/patchloop/execution/policy.py
src/patchloop/verification.py
tests/unit/test_tools.py
tests/e2e/test_approval_recovery.py
```

**Changes**

1. 仅在 `repository_relative_v1` 开启时给通用 `run_command` schema 增加 `workdir`，默认 `.`，表示相对仓库根。旧 schema、受限本地命令和 `run_tests` 均保持原行为；需要其他 cwd 的测试可使用通用命令。
2. 拒绝绝对路径、越界、受保护路径、非目录，以及解析后逃逸的符号链接。目录解析复用现有工作区规则，并在实际执行前复核。返回错误给模型，不自动退回根目录执行。
3. Sandbox 接口增加独立的工作目录参数，不用改变 `repository` 参数来代替 cwd：挂载根、容量验证、遮蔽规则和归属范围必须仍是原仓库。Docker 工作目录映射到原 `/workspace` 下的对应目录，argv 不经 Shell 字符串拼接。
4. `workdir` 进入规范化参数、资源/审批指纹及命令执行记录。相同 argv 在不同 cwd 下不是同一审批请求；已有授权不得移用。验证记录保留 effective cwd，避免把不同目录的测试误合并成同一验证范围。
5. 模型提示明确：每次命令是新进程；`cd`、`export`、激活 venv 不跨调用持久。优先显式 `workdir`、解释器路径和命令参数。需要一个调用内的复合命令时，仍按已有通用命令权限显式调用 Shell，不自动包装所有 argv。
6. 本轮不新增 env 任意覆盖、后台任务或终端 session ID，也不自动挂载被保护的主机 `.venv`。镜像内解释器和依赖按当前环境使用。

**Tests / Done When**

- 命令构造单测确认挂载根不变、cwd 正确；普通目录、带空格目录、越界/符号链接/保护路径均覆盖。
- 审批后目录参数变化必须重新评估；恢复使用原参数；同 argv 不同 cwd 的验证证据不同。
- 已有 Docker 本地验收环境可用时只补 cwd 场景；无 Docker 时记录真实 sandbox 验收尚未完成，不启动服务器代替。

### TASK-06：为并行隔离调用局部状态

**Goal**：把“可并行运行的工具正文”与“只能由执行协调者处理的状态和提交”分开。

**Depends on**：TASK-01；TASK-02 完成后将其诊断字段纳入隔离，避免两轮改同一接口。

**Files / Symbols**

```text
src/patchloop/tools/base.py:Tool / ToolContext
src/patchloop/tools/gateway.py:prepare / dispatch / finish
src/patchloop/tools/readonly.py
src/patchloop/execution/tool_execution.py:execute_or_replay
tests/unit/test_tools.py
tests/e2e/test_tool_recovery_runtime.py
```

**Changes**

1. 不允许将同一个 `ToolGateway.execute()` 直接提交线程池。当前 `call_id`、`diagnostics`、`raw_history_capture`、`prepared_mutation`、`recent_paths`、`history` 和 SQLite 连接均不能供并发调用共享修改。
2. 在现有 Gateway 内拆出三个明确阶段：协调线程准备与权限判定；工具正文调用；协调线程结果分类/归档/收据提交。串行入口也使用这些阶段，禁止保留两套错误转换和提交实现。
3. 新增内部调用快照与 outcome：快照含已验证参数、仓库根、不可变策略/脱敏配置、调用 ID 和取消信号；outcome 返回结果、诊断、历史捕获与访问路径增量。已有 `ToolResult` 和收据模型继续复用，不另建持久化任务队列。
4. worker 不持有 SQLiteStore、ledger、共享 plan、Gateway.history 或事件 logger。只读工具的脱敏配置通过快照提供，不能为了去掉 store 而丢失原有已知密钥脱敏规则。`ContextVar` 的 Gateway 授权保护仍在实际调用工具正文时生效。状态、写入和执行类工具继续在协调线程使用现有受控上下文，不为这三类工具强行设计可并行的通用快照。
5. 诊断、访问路径增量和历史捕获在协调线程按模型顺序合入。状态/TODO、Task Notes、Jedi/索引缓存及 `read_history` 首版均不参加并行。
6. 为 `Tool` 增加默认独占的内部调度声明；只有 `read_file`、`list_files`、`search_text` 在状态隔离与取消检查完成后显式声明并发安全。不能只检查 `permission=READ` 就认为安全。

**Tests / Done When**

- 调度仍设为 serial 时，原有执行、审批、写入恢复、失败反馈场景与基线等价。
- 两个调用各自拥有不同诊断与历史内容，合并后 ID、访问路径和脱敏结果没有串线。
- worker 接口不接受可写 Store/ledger；普通工具异常、权限异常和控制异常维持原有分类，不被统一吞成工具失败。

### TASK-07：接入有界只读并行与顺序结算

**Goal**：独立读取可以重叠执行，同时不改变消息顺序、事务边界和批次取消语义。

**Depends on**：TASK-06。

**Files / Symbols**

```text
src/patchloop/execution/tool_batch.py（新增，内部调度器）
src/patchloop/execution/tool_execution.py
src/patchloop/runtime.py:完整 response 后的工具批次循环
src/patchloop/tools/readonly.py:循环中的取消检查
tests/e2e/test_tool_recovery_runtime.py
tests/integration/test_runtime_reliability.py
tests/integration/test_session_runtime.py
tests/unit/test_tool_batch_scheduler.py（新增）
```

**Changes**

1. 只有 Provider 完整响应经过当前校验并提交后才调度。SSE `TOOL_CALL_DELTA`、部分 JSON、未完成的模型响应均不启动工具。本轮不改变 Provider 请求与响应的事务边界。
2. 使用标准库有界 executor，最多 4 个 worker；只对连续的并发安全只读调用形成组。任何其他调用都是屏障：先收齐并提交前组，再执行屏障调用，再开始下一组。例如 `[read A, search B, write C, read C]` 只并发前两项，最后一项必须看到写入后的文件。
3. 准备、调用序号注册、权限/输入版本检查、预算预留、effect 状态迁移、SQLite 提交、历史追加与 Context 发布都在协调线程处理。只把无共享状态的工具正文交给 worker。
4. 启动前按逻辑调用预留剩余额度，避免四个 worker 同时看到相同剩余额度而超发。已提交重放不重复占额；预留只是本批执行状态，恢复后依据既有收据和待执行调用重建，不新增第二本预算账。
5. 完成结果暂存在以模型位置索引的有界槽位中，按原 tool call 顺序提交。最多维持 4 个“已启动但尚未顺序提交”的槽位；前项卡住时不能无限补发后项。时间事件可反映真实完成顺序，模型消息与收据提交顺序必须稳定。
6. 普通失败是一条工具结果，独立读取继续。模型输出中没有显式依赖图，调度器不根据名字猜测依赖；所有写入、执行和状态工具屏障化，首版不实现 DAG 级联取消。
7. 协调线程等待结果时每次最多等待 100 ms，然后复查输入版本、租约与任务 deadline，不能只阻塞在第一个 Future 上。任务取消、新用户输入、租约丢失或真实预算耗尽时停止启动新工作，并通知在跑读取协作取消。目录遍历、搜索扫描与分块读取检查取消信号；等待所有已启动工作结束之后才越过屏障或归还执行所有权。线程 `cancel()` 不等于已经停止，不能假称清理成功；无法确认静止时使用现有清理/恢复阻塞路径，禁止启动写操作。
8. 已完成的真实结果保留；未启动调用通过现有取消结算补齐结果配对。复用上一轮修复的注册与幂等恢复逻辑，确保同批多个取消项全部计入，不能只结算第一个。租约丢失后的写入权限仍受现有存储守卫限制。
9. checkpoint 不保存 Future/线程。已提交收据恢复时不再执行；尚未提交的调用沿用现有恢复裁决，不能仅凭新增“只读”标签自动绕过 unknown-effect 处理。
10. 普通错误不自动转串行重做，否则会改变调用次数与证据。关闭策略时显式回到原串行路径。串行与并行都复用相同结果提交和失败计数函数。

**Tests / Done When**

- 用同步屏障/事件验证确实有重叠和最多 4 个槽位，不用易抖动的毫秒速度阈值作为通过条件。
- 覆盖乱序完成但顺序提交、一个失败不影响同组其他项、读写屏障、普通成功结果配对、有限逻辑预算不超发。
- 复用并扩展批次取消与中断恢复测试：至少两个在跑读、两个未启动项、后续一个写；无旧输入写入、无漏计、无重复提交，权限拒绝不启动 worker。
- 读取不可取消的底层阻塞不允许被报告为已清理；测试协调器正确保留阻塞状态，不留下仍可触达共享状态的后台任务。

### TASK-08：交付记录与单模块验证入口

**Goal**：交付可审查、可关闭、可单独验证的能力，不把设计、修复和真实实验重新混成一轮。

**Depends on**：仅验收已完成的 Task，不要求所有能力一起发布。

**Changes / Done When**

1. 在本文追加交付记录：每个 Task 的实现位置、开关、实际运行的定向测试、结果、限制和未完成验收；同步第三阶段实施状态中的对应条目，不宣称已提高 benchmark 分数。
2. 先完成 TASK-02 与 TASK-03 的低风险补齐，再完成 TASK-04/05，最后做 TASK-06/07。每项通过后允许停止，不以并行调度开发完成作为前面能力可交付的条件。
3. 真实模型调用另需用户明确要求。后续每轮只打开一个新增模块，其余配置、模型、题目、`feedback_v1` 与 A/B 提示词冻结；使用新运行身份，不覆盖旧轨迹。
4. 语法反馈观察“诊断是否送达、是否引发有效修正、额外消耗”；环境观察看“事实正确性、变化发布次数、token 开销”；输出看“首尾证据与回查完整性”；cwd 看“目录语义与审批正确性”；并行看“工具批次耗时、重叠数、错误隔离与恢复”。这些工程指标与官方 resolved 分开报告。
5. 不增加新的自动完成条件、不新增工具失败次数硬门禁；本轮不修改已经冻结的 `REPAIR_SCOPE_CHECK_V1` 文本。

## 4. Execution Order

```text
TASK-01
  → TASK-02：编辑语法反馈
  → TASK-03：输出首尾与完整性
  → TASK-04：环境观察
  → TASK-05：显式 cwd
  → TASK-06：调用状态隔离
  → TASK-07：只读并行

每个已完成模块 → TASK-08 的对应交付记录
```

TASK-03/04/05 在接口冻结后可以分别实施，但默认逐项完成和验收。这里的依赖说明不要求使用多 agent 或同时修改共享文件。

## 5. Final Verification

以下是受影响范围，不是每完成一个 Task 都重复执行整份列表。优先使用已有用例和参数化，只新增关键边界场景。

```powershell
# 配置、schema、轻量反馈与输出
uv run --frozen pytest tests/unit/test_domain.py tests/unit/test_tools.py tests/unit/test_sandbox_output.py

# environment 开发完成后
uv run --frozen pytest tests/unit/test_workspace_git.py tests/unit/test_context_builder.py tests/integration/test_layered_harness_runtime.py

# 调用状态隔离/并行开发完成后
uv run --frozen pytest tests/unit/test_tool_batch_scheduler.py tests/e2e/test_tool_recovery_runtime.py
```

审批、unknown effect、输入作废、提交后崩溃等回归从 `test_approval_recovery.py`、`test_effect_recovery.py`、`test_runtime_reliability.py`、`test_session_runtime.py` 中按改动选明确 node ID。CLI 与 runner 只运行新增配置相关用例。修改生产模块完成 Ruff、类型检查；不默认全量测试。

验收必须同时确认：

- 关闭功能时保留旧行为与旧配置身份；开启时实际生效，恢复后仍一致。
- 所有输出限制、消息配对、权限/审批、租约、未知副作用与收据去重保持正确。
- 新语法反馈与环境观察不会形成新的执行/完成门禁，也不会把未测试宣称为已验证。
- 并行带来的是执行重叠，不用 FakeProvider 的耗时结果宣称真实任务质量提升。
- 已知旧 golden/Session 测试问题单独记录，不能通过扩大归一化、删断言或重生成 fixture 掩盖。

## 6. Blockers 与暂缓事项

本方案的软件开发无外部阻塞；真实 Docker cwd 验收需要可用的 Docker 环境，缺失时只阻塞该验收，不阻塞其他 Task。真实模型和服务器实验不属于当前授权范围。

以下能力明确暂缓，不是留给实施者自行选择的未决设计：

| 暂缓能力 | 再考虑的条件 |
| --- | --- |
| SSE 参数完整后立即执行工具 | 只读批次并行已经稳定，且轨迹证明等待响应结束仍是主要延迟来源；另行设计 partial response、usage、取消和收据的事务边界 |
| 任意工具依赖图与级联中止 | 出现可表达、可验证的显式依赖需求；不得靠模型自然语言或工具名推测 |
| 默认持久 Shell / PTY / 后台服务 | 真实任务反复需要长运行交互进程，显式 cwd/解释器仍不足；另行处理会话污染、终止、重连、未知进程和凭据生命周期 |
| 全量自动 lint、多语言 LSP | 轻量语法反馈已有实际收益，再按目标语言复用成熟检查器；不为每次编辑自动跑整仓测试 |
| 每轮完整 Git 状态、提交历史和全量环境变量 | 不计划采用；这些信息应由工具按需读取，不应进入固定状态栏 |

## 7. 开发交付记录（2026-10-22）

### 7.1 实现范围

本次以开始实施时的工作区为基线，保留已有 `feedback_v1` 等未提交修改，没有回退到 HEAD。实施前源码与 219 项文件哈希保存在 `artifacts/coding-agent-capabilities-20261022/baseline/`。没有新增依赖，没有修改冻结的 `REPAIR_SCOPE_CHECK_V1` 文本。

| Task | 实现位置与结果 |
| --- | --- |
| TASK-01 | `domain.py` 冻结五项配置；CLI `run` / `session start` / `tools`、两个 benchmark runner、bootstrap、checkpoint、context/policy 身份、report 均贯通。默认字段省略，非法组合拒绝；恢复时逐项核对启用项，错配在 Provider/工具运行前拒绝。 |
| TASK-02 | `tools/syntax.py` 和 `tools/write.py` 对四种写工具已写入内容做有界 Python compile；`ToolResult` 保存诊断和内容哈希，Gateway/Context 展示诊断。无效语法仍是成功写入，不产生测试通过证据；提交后恢复复用收据，缺失诊断的恢复写入显示 `not_checked`。 |
| TASK-03 | `sandbox_output.py` 保存各流首尾和字符数，`tools/execute.py` 统一正常、非零、OOM、超时、取消的首尾展示。共享字符预算包含标签与省略标志；2 MiB 历史采集上限不变，展示遗漏与采集缺失分别记录。复用既有独立展示片段和 `read_history` 引用。审查修复后，启用项保留 stdout/stderr 结构，`context/tool_batch.py` 在最终消息分配及再次裁剪时分别保留两流首尾。 |
| TASK-04 | `execution/environment.py` 在新普通请求准备时采样；`workspace/git.py` 共用 1 秒 deadline / 256 KiB 捕获预算；`context_bridge.py` 与 layered workflow 发布有界事实。5 秒节流、写入/命令后刷新、resume 后新请求刷新；旧 pending request 的冻结消息保持不变。未知 Shell/Python 不使用主机事实补齐。后续审查修复后，Docker / SWE-bench 默认 cwd 复用沙箱 `effective_cwd()`，与宿主 `workspace_ref` 分开；无 preflight 证据时容器映射仍为 unknown，见第 7.6 节。 |
| TASK-05 | `tools/execute.py` 按开关增加 `workdir` schema、路径校验与审批资源/指纹；`sandbox.py` 独立传入 cwd，保留原仓库挂载根。`verification.py` / `ValidationRecord` 记录有效 cwd，按环境区分验证范围。审查修复后，Docker 与 SWE-bench 共用 `effective_cwd()`，分别映射至 `/workspace` 与 `/testbed` 下的目录，命令参数与验证记录保持一致。仅 Docker 通用命令启用，拒绝越界、保护目录、宿主 `.venv` 和非目录。 |
| TASK-06 | `tools/invocation.py` 的内部快照/outcome 与 Gateway continuation 共用串行和并行的准备、执行、分类、提交路径。worker 仅持有独立上下文、脱敏副本和取消信号；SQLite、ledger、plan、事件与历史合并留在协调线程。 |
| TASK-07 | `execution/tool_batch.py` 对连续的内建 `read_file/list_files/search_text` 最多启动 4 个读取；其他工具作为屏障。槽位与预算预留有界，执行结果按模型顺序提交；后续审查修复将重校验拒绝及其他提前返回统一接入 `FinishReady`，历史合入和收据持久化均等待有序结算，恢复结算时复查租约，见第 7.6 节。每次等待最多 100 ms 复查输入/租约/deadline；取消后等待静止，2 秒内不能确认结束则抛出既有 `SandboxCleanupError`，阻塞后续写入和正常释放。已提交收据不重跑，未提交读取仍遵守 unknown-effect 恢复。 |
| TASK-08 | 本节及 `PHASE_3_IMPLEMENTATION_STATUS.md` 记录交付、开关、定向验证及未完成实机验收。未宣称模型质量或 benchmark resolved 提升。 |

### 7.2 启用与独立验证

CLI 的开关名和值如下。每轮实验只增加需要验证的一项，不建议同时启用五项后归因。

| 功能 | CLI 选项 | 前提 |
| --- | --- | --- |
| 编辑诊断 | `--post-edit-diagnostics python_compile_v1` | 无额外依赖；语法版本是运行 PatchLoop 的 Python |
| 命令首尾展示 | `--command-output-presentation head_tail_v1` | `tool_output_policy=bounded_evidence_v2` |
| 工作区环境 | `--environment-observation workspace_v1` | append_only / layered_v1 且 environment 总开关开启 |
| 命令 cwd | `--command-workdir-policy repository_relative_v1` | Docker 且 `--command-execution-policy sandboxed_argv_v1` |
| 只读并行 | `--tool-scheduling-policy read_parallel_v1` | 仅白名单；最大并发数 4 |

`run_component_ablation.py plan` 支持离线透传和 protocol 归档；runner 保留其历史默认，使用环境/输出功能时须显式给出兼容的 layered/harness 配置。没有执行 `launch` 或真实模型调用。

后续可按受影响模块选择以下入口，不需要每次运行整组：

```powershell
# 配置与离线 CLI/runner
uv run --frozen pytest tests/unit/test_domain.py -k capabilities
uv run --frozen pytest tests/unit/test_component_ablation.py::test_capability_runner_dry_run_freezes_one_option tests/integration/test_cli.py::test_run_freezes_explicit_capability_flags tests/integration/test_session_cli.py::test_session_start_freezes_capability_flags

# 编辑反馈及请求/恢复边界
uv run --frozen pytest tests/integration/test_capabilities_runtime.py
uv run --frozen pytest tests/unit/test_tools.py -k "post_edit or command_workdir or head_tail or command_batch_preserves_source_truncation"

# 输出、环境、Docker 命令构造（不启动容器）
uv run --frozen pytest tests/unit/test_sandbox_output.py tests/unit/test_workspace_git.py tests/unit/test_sandbox.py

# 并发、权限、预算、取消、未知结果和租约
uv run --frozen pytest tests/unit/test_tool_batch_scheduler.py
```

### 7.3 已执行验证与边界

实际使用当前锁定环境的 `.venv/Scripts/python.exe -m pytest`，明确指定文件或 node ID，未运行 full_evaluation。以下批次有交集，不累加为唯一用例总数：

- 既有工具及工具恢复回归：**81 passed、1 skipped**。覆盖原有失败反馈、审批、写入与恢复路径。
- 沙箱、输出、工具、并发与新运行时整组：**124 passed、2 skipped、2 failed**。两个失败暴露 `.venv` cwd 拒绝和长工作区路径导致 environment 被预算省略的问题；实现修正后，相关 **7 个用例通过**。跳过项为当前 Windows 环境不支持的文件系统条件。
- 新增配置/CLI/runner：run/tools/五种 runner 单开关 **9 passed**；session start 五项启用持久化 **1 passed**；五字段冻结与非法组合加租约回归 **10 passed**。
- 并发收据提交前后崩溃、权限拒绝、五种 checkpoint 配置错配和中断输出：**11 passed**。同期 pending-request 测试的断言最初误把 request record 当作消息快照，修正为 checkpoint 冻结消息后通过。
- layered harness 全文件及选定审批、unknown effect、文件恢复、Session 输入竞争回归：**50 passed、1 failed**。唯一失败是旧 `test_checkpoint_replays_committed_observation_and_keeps_pending_batch` 对 `memory_manager is not None` 的断言；用实施前源码执行同一 node ID 也失败。工具收据配对、pending effect 清空及完成状态断言均通过。未删除断言，也未改写旧测试来掩盖差异。
- 后续输出/验证证据扩展：**22 passed**，覆盖批次再次裁剪保留源头缺失、正常/非零/OOM/超时/取消和实际大于 2 MiB 双流采集。cwd 两目录验证与非 Git/超时测试的 fixture 修正后分别通过；编辑诊断正常、收据提交后及提交前中断 **3 passed**，证明不重复检查、无诊断时不虚报 clean。
- 默认关闭兼容性：**7/7 轨迹与实施前源码相等**。`ordinary/layered_harness/transaction_before/transaction_after/input_supersede/approval_resume/bounded_review` 沿用既有归一化；七条旧 golden 差异分别留在报告，未更新 fixture。结果见 [compatibility/summary.json](../artifacts/coding-agent-capabilities-20261022/compatibility/summary.json)。
- 修改的 39 个 Python 文件 Ruff lint、格式检查及 `git diff --check` 通过。全包 mypy：实施前 **85 errors / 8 files**，实施后 **85 errors / 8 files**，新增诊断 **0**；结果见 [mypy-comparison.json](../artifacts/coding-agent-capabilities-20261022/mypy-comparison.json)。旧错误仍保留，不把全包类型检查记为通过。

真实 Docker cwd 验收尚未完成。2026-10-22 本机 `docker info --format '{{json .ServerVersion}}'` 返回 Docker 配置文件访问受限及 `open //./pipe/docker_engine: The system cannot find the file specified`，未启动容器；未连接服务器替代。现有构造/模拟测试证明 cwd 参数、挂载根和审批/验证接线，不证明真实容器 cwd 行为。既有 2026-10-18 Docker 专项不覆盖这次新增 cwd。

实现不提供持久 Shell、SSE 提前执行、任意工具并发或自动测试门禁。五项默认维持第 2.3 节；后续真实模型实验仍需单独明确安排。

### 7.4 交付审查修复（2026-10-22）

审查复现了两处原有定向用例未覆盖的问题，本轮已修复并补充回归：

1. **SWE-bench cwd 被覆盖。** 原实现收到 `workdir="pkg"` 后仍将 Docker 参数改成 `/testbed`。现在由 `DockerSandbox.effective_cwd()` 统一解析，`SWEBenchSandbox` 使用 `/testbed` 作为命令根；构造命令与 `ValidationRecord.effective_cwd` / `environment_ref.cwd` 共用该结果。覆盖默认目录、显式 `.`、普通子目录及含空格目录，同时检查 run/create 两种命令构造、挂载根、审批指纹和不同 cwd 的验证范围。
2. **首尾展示在最终消息中丢尾。** 原实现先生成首尾文本，再由批次分配器按前缀裁剪，末尾摘要仍可能消失。现在只有启用 `head_tail_v1` 的新结果使用 `output_presentation=head_tail_v1`，其 `output` 为含 stdout/stderr 的有界对象；复用同一个首尾分配器，在单工具、共享批次及再次缩减请求预算时分别保留两流首尾。再次裁剪仅使用当前可见文本，不重新加载已省略证据；全部正文被省略时也正确设置 `display_omitted`。保留原始采集缺失字段、历史引用与命令结果分类。旧策略继续使用原展示路径，已冻结消息和旧收据不被改写。

实际验证仍使用 `.venv/Scripts/python.exe -m pytest`，只运行相关文件或 node ID：

- 两项修复的直接回归 **13 passed**：`test_swe_sandbox_preserves_isolation_and_editable_install_path`（4）、`test_command_workdir_schema_approval_fingerprint_and_execution`（2）、`test_head_tail_command_history_keeps_independent_display_fragment`（5）、`test_head_tail_reaches_next_model_request`（2）。最后两项分别覆盖正常/非零/OOM/超时/取消，以及 FakeProvider 下一次请求实际收到 `run_command` / `run_tests` 的首部错误和末尾摘要。见 [review-fix-targeted.xml](../artifacts/coding-agent-capabilities-20261022/review-fix-targeted.xml)。
- 直接受影响回归 **51 passed**：`test_context_presentation.py`、`test_sandbox_output.py`，以及工具语法失败分类、源头截断标记、原有重分配、Docker cwd 构造/拒绝、历史分页和独立展示片段的明确用例。包含三条命令共享预算、双流、长行/Unicode、短输出完整保留及重分配幂等性。见 [review-fix-regression.xml](../artifacts/coding-agent-capabilities-20261022/review-fix-regression.xml)。补充最小包络省略标记断言后，对应 2 项再次通过，见 [review-fix-minimum.xml](../artifacts/coding-agent-capabilities-20261022/review-fix-minimum.xml)。
- 首次测试因 pytest 默认临时目录权限在 fixture 阶段失败；改用工作区内独立临时目录并禁用 pytest 缓存后完成上述验证。没有放宽断言。
- 本轮 9 个 Python 文件 Ruff lint、格式检查及差异空白检查通过。5 个修改的生产模块执行定向 mypy，仍有 `context/tool_batch.py` 原有的 8 项类型诊断，未新增诊断；不记为类型检查通过。见 [review-fix-mypy.txt](../artifacts/coding-agent-capabilities-20261022/review-fix-mypy.txt)。

第 7.3 节的 7/7 兼容轨迹和全包 85 项 mypy 错误属于审查修复前快照，本轮未重新运行这两项，也未覆盖原证据。本轮没有启动真实 Docker workload、真实模型、benchmark、full_evaluation 或服务器实验；真实 Docker cwd 验收、旧 Session 用例失败及全包既有类型问题仍保留。

### 7.5 后续交付审查问题（2026-10-23 补录，已修复）

以下保留 2026-10-22 后续审查复现的两项 P2 问题及原始证据。2026-10-23 补录时尚未修复生产代码；随后已完成两项修复及定向回归，见第 7.6 节。TASK-04 与 TASK-07 的这两项离线验收缺口已关闭，第 7.4 节已修复问题的状态不变。

#### P2：并行读取的重校验拒绝路径乱序提交（TASK-07，已修复）

- **位置与触发条件**：`execution/tool_batch.py:ToolBatchScheduler._group()` 在分发下一项时推进 `execution/tool_execution.py:ToolExecutionService.execution_stages()`。启用 `read_parallel_v1`，前项读取尚未完成，后项通过 `can_dispatch_read()` 后、执行重校验前新增匹配的拒绝规则。
- **已确认行为与影响**：`revalidate_effect_call()` 抛错后，服务立即调用 `reject_prepared()` 和 `settle_unexecuted_effect()`，提前写入历史和收据。两个读取按 `first → second` 排列时，复现得到历史与收据提交顺序均为 `second → first`；被拒绝的后项没有执行读取，问题是结算顺序违反 TASK-07 的约束。
- **修复要求**：复用现有 continuation / `FinishReady` 和协调线程的有序结算路径，将拒绝结果的历史合入与持久化延后到前项结算完成；检查其他进入读取组后的提前返回路径，避免绕过顺序结算。保持拒绝决定、不执行被拒绝读取、租约检查及既有串行行为。
- **验收**：将 `test_revalidation_rejection_waits_for_earlier_read` 纳入正式回归，确认后项被拒绝时只执行前项读取，历史与收据顺序均为 `first → second`；运行直接受影响的调度与恢复用例。

#### P2：容器环境块将宿主路径报告为默认 cwd（TASK-04，已修复）

- **位置与触发条件**：`execution/environment.py:WorkspaceObserver.prepare()` 在 `workspace_v1` 下固定设置 `cwd=str(context.repository)`；Docker 与 SWE-bench 均受影响。
- **已确认行为与影响**：环境块报告宿主仓库路径，实际默认命令目录由 `DockerSandbox.effective_cwd()` / `SWEBenchSandbox.effective_cwd()` 分别解析为 `/workspace`、`/testbed`。这会向模型提供错误的执行目录，影响路径构造。第 7.4 节的命令参数与验证记录修复没有覆盖此展示路径。
- **修复要求**：复用沙箱 `effective_cwd()` 获取默认执行目录，分别表达宿主 `workspace_ref` 与目标环境 cwd；容器映射继续遵循已有探测证据要求，缺失证据时保持 unknown，不为展示启动容器，不改写已冻结的 pending request。
- **验收**：将 `test_environment_cwd_matches_default_execution_directory` 的 Docker / SWE-bench 两个参数用例纳入正式回归，确认环境默认 cwd 与实际命令解析一致，并检查 layered 环境块最终投影仍保留正确值。

审查证据与范围：

- 现有相关回归 **31 passed**：`tests/unit/test_tool_batch_scheduler.py`、`tests/integration/test_capabilities_runtime.py`、`tests/unit/test_context_presentation.py`。见 [delivery-review-existing.xml](../artifacts/coding-agent-capabilities-20261022/delivery-review-existing.xml)。这些通过结果未覆盖上述新增边界。
- 第 7.4 节修复后的默认关闭兼容性重新检查为 **7/7 轨迹与实施前固定源码相等**。见 [delivery-review-compatibility/summary.json](../artifacts/coding-agent-capabilities-20261022/delivery-review-compatibility/summary.json)，未覆盖第 7.3 节的旧证据。
- 新增复现 **3 failed，对应上述两项问题**：顺序结算 1 项、环境 cwd 2 项。见 [复现代码](../artifacts/coding-agent-capabilities-20261022/delivery-review/test_review_boundaries.py)及[确认复现结果](../artifacts/coding-agent-capabilities-20261022/delivery-review/confirmed-reproductions.xml)。环境用例模拟已有成功 preflight，未运行容器；结果证明展示与命令解析不一致，不替代真实 Docker cwd 验收。
- 上述补录当时未重新运行测试或 mypy；未启动真实模型、benchmark、full_evaluation 或服务器实验。真实 Docker cwd 验收、旧 Session 用例失败及全包既有类型问题继续保留。

### 7.6 后续审查问题修复（2026-10-23）

本轮修复第 7.5 节的两项 P2，并将复现纳入正式测试：

1. **重校验拒绝按序结算。** `ToolExecutionService` 复用 continuation / `FinishReady`，在重校验拒绝、前置条件失败、预算拒绝、Effect 状态拒绝、收据重放及旧模式去重等提前返回之前等待有序结算，恢复后重新检查租约；串行入口不增加等待。`ToolBatchScheduler` 将无正文的 `FinishReady` 直接登记为就绪槽位，不送入 worker。新增回归用事件同步前项读取和后项规则变更，不依赖计时器；验证只有前项执行读取，历史与持久化提交均为 `first → second`，并覆盖旧/结构化契约及等待期间租约丢失后不写入后项历史和收据。
2. **环境默认 cwd 与沙箱一致。** `WorkspaceObserver` 复用 `DockerSandbox.effective_cwd()`，Docker 为 `/workspace`，SWE-bench 为 `/testbed`，宿主路径保留在 `workspace_ref`。默认 cwd 来自执行配置；`container_workspace` 仍仅由已有成功 preflight 支持，缺少证据保持 unknown，layered 投影省略该未知映射。新增四个参数用例覆盖两种沙箱、有/无 preflight 证据，同时检查观察值与 FakeProvider 实际收到的环境块。观察过程不得执行命令或启动 preflight；原有 pending request 冻结用例继续通过。

验证记录（均使用本地 `.venv/Scripts/python.exe`，无真实模型或容器 workload）：

- 修复前正式回归 **6 failed**，准确复现两种契约的乱序提交和两种沙箱在有/无 preflight 证据时的 cwd 错报，见 [followup-before.xml](../artifacts/coding-agent-capabilities-20261022/followup-before.xml)。
- 最终定向集合 **43 项通过**：`test_tool_batch_scheduler.py`、`test_capabilities_runtime.py`、`test_context_presentation.py`，以及 `test_execution_services.py::test_tool_receipt_replays_real_committed_result_without_external_action`、`test_effect_recovery.py` 的取消、前置条件变化、已确认失败重放三个明确用例。覆盖并发、错误隔离、输入取消、租约丢失、崩溃恢复、串行重放和环境冻结，未扩展到全量测试。
- 首轮为 **40 passed、1 failed**：新增测试误将结构化契约的既有 `path_denied` 分类断言为 `permission_denied`；顺序断言已通过。按两种契约分别修正预期，并增加两个租约丢失参数后，只重跑该用例，**4 passed**。最终计数为首轮其余 39 项加当前 4 项，不重复计算旧参数。原始结果保留在 [followup-regression.xml](../artifacts/coding-agent-capabilities-20261022/followup-regression.xml) 与 [followup-ordering.xml](../artifacts/coding-agent-capabilities-20261022/followup-ordering.xml)，汇总见 [followup-validation-summary.json](../artifacts/coding-agent-capabilities-20261022/followup-validation-summary.json)。
- 5 个修改的 Python 文件 Ruff lint/格式及差异空白检查通过；3 个修改的生产模块定向 mypy（`--follow-imports=silent`）通过，见 [followup-mypy.txt](../artifacts/coding-agent-capabilities-20261022/followup-mypy.txt)。源码及文档指纹见 [followup-source-manifest.json](../artifacts/coding-agent-capabilities-20261022/followup-source-manifest.json)。

本轮未重跑或覆盖前述 7/7 兼容轨迹、全包 mypy 和旧 Session 失败证据。真实 Docker cwd 专项仍待验收；未运行 benchmark、full_evaluation 或服务器实验。默认配置与已冻结请求格式保持不变。

### 7.7 服务器真实验收与单配置实验（2026-10-26，已完成）

用户明确要求在 `glinfen@lab-pc` 使用已下载的二十道题、启用最新配置、不做对比实验；随后因服务器 VPN 问题要求跳过 Sphinx。最终范围为原固定 diagnostic 集合中的 **16 道**，保持原顺序与镜像摘要，不重新抽题；排除 `sphinx-doc__sphinx-8269/7910/9320/7590`，不计作模型失败，也不作为二十题完整结果报告。

- **真实 cwd 验收：4/4 通过。** 在服务器实际启动缓存镜像，分别验证 `DockerSandbox` 的 `/workspace`、`/workspace/sub folder` 和 `SWEBenchSandbox` 的 `/testbed`、`/testbed/sub folder`。容器 `os.getcwd()`、解析结果以及宿主挂载目录中的实际写入位置一致，退出码均为 0；见 [real-cwd-probe.json](../artifacts/capabilities20-lab-pc-20261026/real-cwd-probe.json)。这是 cwd 专项，不替代完整 Docker 隔离矩阵，也不证明模型效果。
- **单配置：** `openai-wide / gpt-6-luna`，沿用本地 `.env` 的 `reasoning_effort=none`；`layered_v1 + harness_v1 + harness_window_v2`、128000 上下文、`wide_64k` 摘要、65536 compaction 输出，启用 `recovery_v1 / feedback_v1 / jedi_v1 / sandboxed_argv_v1 / scope_check_v1` 及本方案全部五项能力。每题 60 步、7200 秒，不设置累计 token 或美元上限；每题单次运行，无对照、无 best-of。实际参数见 [plan.json](../artifacts/capabilities20-lab-pc-20261026/plan.json) 和 [launch.json](../artifacts/capabilities20-lab-pc-20261026/launch.json)。
- **评分前置检查：** 初次三个 smoke 的 pytest、SymPy gold/noop 符合预期；Sphinx gold 的目标测试通过，但原有 Google 链接测试出现 TLS 握手失败，整份 readiness 判为失败，模型调用为 0。[原始失败报告](../artifacts/capabilities20-lab-pc-20261026/environment-readiness-before-exclusion.json)及服务器 `environment-attempt-1/` 保留原证据，未改为通过。按用户排除 Sphinx 后，剩余两个 smoke 的 gold 均为 resolved、noop 均为 unresolved，[readiness](../artifacts/capabilities20-lab-pc-20261026/environment-readiness.json) 通过。北京时间 13:12:28 进入真实运行，13:12:43 启动第一题模型请求，14:31:17 批次结束；实际冻结配置见 [configuration.json](../artifacts/capabilities20-lab-pc-20261026/configuration.json)。
- **范围支持与回归：** runner 新增显式 `--exclude-repo`，同时过滤执行与 smoke 范围，将排除仓库和跳过题目写入 plan、readiness、configuration；读取 readiness 时要求排除范围一致、剩余 smoke 全覆盖且 gold/noop 通过。固定套题锁文件不变；拒绝未知仓库、空范围、缺失/重复控制、失败 gold，以及将缩小范围的证据用于完整范围。定向集合最终 **18 项通过**，Ruff 和差异空白检查通过。首轮 17 项通过，旧 holdout 控制用例因测试临时目录落在源码目录内触发既有保护；改用系统临时目录后该用例通过，没有放宽保护或断言。见 [exclusion-regression.xml](../artifacts/capabilities20-lab-pc-20261026/exclusion-regression.xml) 和 [exclusion-holdout-regression.xml](../artifacts/capabilities20-lab-pc-20261026/exclusion-holdout-regression.xml)。

**最终结果：16/16 完成官方评分，8 resolved、8 unresolved，解决率 50%。** 这是排除 Sphinx 后的单次十六题结果；runner 的 `complete=true` / 退出码 0 表示批次流程完成，不表示所有题目解决。没有对比实验或单项能力因果归因。

| 仓库 | 题数 | resolved | unresolved |
| --- | ---: | ---: | ---: |
| Astropy | 4 | 1 | 3 |
| xarray | 4 | 2 | 2 |
| pytest | 4 | 3 | 1 |
| SymPy | 4 | 2 | 2 |
| 合计 | 16 | 8 | 8 |

13 道题的 Agent 正常完成，3 道因 60 步预算耗尽停止（`astropy__astropy-7166`、`pydata__xarray-6744`、`sympy__sympy-13551`）；这三道均保存补丁并完成官方评分，结果均为 unresolved。十六题没有 `infrastructure_error`、`evaluation_error` 或未运行项。未解决题中，xarray-6744、pytest-5840、sympy-13551 的官方报告还记录了 `PASS_TO_PASS` 回归失败；具体失败用例见 [official-reports.json](../artifacts/capabilities20-lab-pc-20261026/official-reports.json)，不把正常结束或局部测试通过当作题目解决。

运行及评分阶段约 79 分钟。Provider 报告 460 次请求 / 460 次尝试、输入 10,966,487 tokens、输出 40,736 tokens，未知用量尝试为 0；这是累计报告用量，不是上下文峰值或美元费用。价格状态为 unknown，原始报告中的费用 0 不表示免费。工具调用共 504 次，其中 76 次返回失败反馈；写后语法诊断实际出现 110 次 clean、3 次 skipped，46 次命令显式使用 `workdir="."` 并记录 `/testbed`。真实 benchmark 中没有借这些计数证明单项能力改善，子目录 cwd 的实机证据来自前述四项专项。

完整汇总见 [run-summary.json](../artifacts/capabilities20-lab-pc-20261026/run-summary.json)，原始 runner 结果见 [results.json](../artifacts/capabilities20-lab-pc-20261026/results.json)，生成补丁见 [predictions.jsonl](../artifacts/capabilities20-lab-pc-20261026/predictions.jsonl)。服务器工作目录为 `/data/PatchLoop/capabilities20-20261026`，实际运行目录为 `swebench/runs/latest16-r1`，完整轨迹与评分日志保留在服务器。原始源码清单与本次 runner 范围变更摘要分别保存在 [deployment-manifest.json](../artifacts/capabilities20-lab-pc-20261026/deployment-manifest.json) 和 [source-amendment.json](../artifacts/capabilities20-lab-pc-20261026/source-amendment.json)。

模型通过实验专用 SSH 转发访问本机已有代理，临时凭据仅通过 SSH 传输。结束后已核实：临时凭据与独立代理目录删除，实验转发/代理端口关闭，无残留 benchmark 容器，本机 SSH 转发进程已退出；未修改全局 VPN。201 个部署文件摘要、16 份官方评分、排除范围及 readiness/source 一致性均核对通过，见 [final-verification.json](../artifacts/capabilities20-lab-pc-20261026/final-verification.json)。
