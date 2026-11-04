# 编辑恢复、输出回查与失败反馈优化开发方案

状态：TASK-01～07 的实现、离线验证和实验入口已完成；复审发现的两项历史引用接线问题已修复，18 项定向回归通过。真实模型实验未启动，默认开关保持关闭。交付证据见第 7 节。

日期：2026-10-26
前置：[五项 Coding Agent 能力方案](PHASE_3_CODING_AGENT_CAPABILITIES_PLAN.md)、[失败反馈与 TODO 门禁优化](PHASE_3_TOOL_FAILURE_RECOVERY_OPTIMIZATION_PLAN.md)。

## 1. Goal

让 Agent 更容易看清编辑造成的变化、取回被截断的证据、撤销一次错误编辑，并在重复验证失败时获得简短的调整提醒。优先扩展已有工具、Effect、历史和验证记录，不再建设一套版本库、错误诊断引擎或任务完成裁判。

依据是 [2026-10-26 实验](../artifacts/capabilities20-lab-pc-20261026/run-summary.json)及[错题轨迹](../artifacts/capabilities20-lab-pc-20261026/analysis/findings.txt)：

| 已确认事实 | 本轮响应 |
| --- | --- |
| Astropy-7166 将 1142 行文件覆盖为 19 行；SymPy-13551 将 522 行覆盖为 202 行，两次 Python 语法检查都为 clean | 提供变化规模、定义删除提示和受控恢复入口；不扩大语法 clean 的含义 |
| SymPy-13551 多次把 `max_output_chars` 提高到 20000—30000，实际仍受 8000 字符及消息预算限制；完整采集在历史中 | 告知有效上限和直接可调用的 `read_history` 参数，不鼓励重复执行原命令 |
| 三题耗尽 60 步；部分重复测试一直失败，部分后续只有打印而无断言 | 保留继续修复权限，单独实验软提醒是否帮助调整假设 |
| 五题局部验证后结束，但修复遗漏分支或方向错误 | 保留现有范围核对和验证证据；暂不开发语义覆盖裁判，不把消除此类错误作为继续开发的前提 |

此次 16 题是五项能力一起开启的单次运行，8 resolved / 8 unresolved，不能证明单项能力的收益。以下工程能力以契约测试验收；重复失败提醒的质量收益单独实验。

**范围外**：修改模型、推理强度、上下文容量、压缩、Jedi、并行调度；增加失败次数硬终止、TODO 门禁、自动回滚、自动提交、强制完成测试、审核模型；自动解析所有测试框架的断言含义；更换 `apply_patch` 协议。冻结 `REPAIR_SCOPE_CHECK_V1`，不在本轮同时优化范围核对提示词。

## 2. Design

### 2.1 调研与复用决策

调研时间为 2026-10-26。DeepSeek Harness 本地版本为 `5badb15009ae1756c3afe0ae0cef1faafc290ccc`，mini-swe-agent 为 `04d809ceab9df28f9adaed044884180159172930`；下面使用固定版本链接。Codex 为当日读取的公开源码，Claude Code 只依据官方文档，不推测其内部实现。

| 一手资料与已观察机制 | PatchLoop 采用方式及边界 |
| --- | --- |
| [Codex apply-patch](https://github.com/openai/codex/blob/main/codex-rs/apply-patch/src/lib.rs)：按修改块计算变化，记录已应用变化的前后内容，失败也区分已实际发生的修改 | 继续使用现有 `replace_text` / `apply_patch`、预览和 Effect；不引入 Rust 工具或第二套补丁解释器 |
| [DeepSeek write](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/fs/tool-fs/src/write.ts)、[edit](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/fs/tool-fs/src/edit.ts)、[observation policy](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/fs/fs-observation-policy/src/index.ts)：建议定点编辑，观察版本参与写入条件；结果保留 before/after 并生成展示差异 | 优先定点编辑；复用现有文件前置条件和 ownership，不另建“已读文件状态机”。差异提示放到模型收到的工具结果，不能只画在 UI |
| [Claude Code checkpointing](https://code.claude.com/docs/en/checkpointing)：通过已跟踪文件的快照恢复代码，恢复范围有边界，并非任意外部操作的撤销 | 复用已持久化的 `FileEffectPrecondition.original_content`，只开放最近一次已提交文本编辑的恢复。不复制整个 checkpoint 产品，也不把 Git HEAD 当作用户工作区原貌 |
| [DeepSeek bash render](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/shell/tool-bash/src/render.ts)：输出截断后附完整输出位置，不存在时明确 unavailable | 使用 PatchLoop 已有 `history_ref` 和分页工具替代临时文件；区分“展示省略”“采集缺失”“历史不可读” |
| [mini-swe-agent SWE-bench 配置](https://github.com/SWE-agent/mini-swe-agent/blob/04d809ceab9df28f9adaed044884180159172930/src/minisweagent/config/benchmarks/swebench.yaml)：长输出保留首尾，并提示缩小查询或写文件后查询 | 补充简短、可执行的下一步。保留 PatchLoop 现有采集上限，不为复用设计而重复落盘 |
| [DeepSeek bash render](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/shell/tool-bash/src/render.ts)、[mini 主循环](https://github.com/SWE-agent/mini-swe-agent/blob/04d809ceab9df28f9adaed044884180159172930/src/minisweagent/agents/default.py)：命令结果进入后续观察，普通非零退出不等同于全任务终止；mini 另有格式错误和全局预算限制 | 维持 `feedback_v1`。不把测试失败改成成功，也不把格式/传输重试上限移植成测试失败上限 |
| [Claude Code best practices](https://code.claude.com/docs/en/best-practices#course-correct-early-and-often)：提倡及时调整方向、提供可执行验证；重复纠正时可重新组织上下文 | 只借鉴“收到失败后调整假设”。本文的提醒触发阈值是 PatchLoop 待验证的启发式，不宣称是 Claude 的内部算法；不自动清空历史或重开任务 |

直接复用的实现包括 Python 标准库 `difflib` / `ast`、现有 `FileMutationPreview`、Effect 前置条件、`ChangeOwnershipLedger`、`bound_tool_batch`、`read_history` 和 `ValidationRecord`。**不新增第三方依赖**。成熟项目提供的是机制参照，不意味着其已解决本次错题的推理或语义问题。

注意：PatchLoop 的文件前置条件保护的是 Effect 准备后文件是否变化，不等于 DeepSeek 的“模型先前观察版本”策略。本轮不把二者写成等价能力，也不新增强制读完整文件的门禁；本次事故中模型已经读过文件，主要补齐变化反馈和恢复。

### 2.2 三个独立开关

扩展现有 `TaskExecutionConfig` 和 `CAPABILITY_DEFAULTS`，沿用冻结、默认省略、身份哈希和恢复校验机制：

| 字段 | 默认 | 新值 | 前置条件 |
| --- | --- | --- | --- |
| `output_recovery_policy` | `legacy_v1` | `history_hint_v1` | `bounded_evidence_v2`、持久化历史；与现有 head/tail 开关独立 |
| `edit_recovery_policy` | `off` | `last_edit_v1` | `recovery_v1`、`bounded_evidence_v2`、持久化 Effect |
| `repair_feedback_policy` | `off` | `repeat_check_v1` | `feedback_v1`、`bounded_evidence_v2`、持久化收据 |

三个开关不捆绑开启。关闭时保持旧 schema、工具集、消息、哈希和重放行为。开启但缺少所需持久化能力时在 bootstrap 拒绝，不运行到中途才静默降级。`restore_file` 只在 `last_edit_v1` 下注册；仍由已有写权限和精确审批约束。

新 CLI / benchmark 参数分别使用 `--output-recovery-policy`、`--edit-recovery-policy`、`--repair-feedback-policy`。产品默认和实验默认本轮都不切换，后续验收通过再明确决定。

### 2.3 职责与事务边界

实施核对（2026-10-26）：

- `list_effects` 按 `step_id, batch_position` 排序，step ID 不代表提交先后；最近写入及重复检查统一使用已有 `list_committed_tool_calls` 的注册序号投影。执行端串行提交，读并发也沿原调用序提交。只取已有成功收据，不能把 prepared/unknown 当作完成。
- `restore_file` 保持通用参数摘要协议；精确授权的资源状态摘要组合当前文件状态、源调用和已验证的源快照摘要。Effect 准备保留该组合摘要，并沿用统一预览验证同批次 projected_files，不能用普通写入的文件摘要覆盖源快照绑定。
- 编辑结构分析放在 `tools/edit_observation.py` 的纯函数中；Context 只生成有界视图。恢复使用现有写入函数，既不另存未脱敏快照，也不新增版本表。
- 新反馈是可裁剪元数据。编辑统计最多 256 本地估算单位、恢复建议最多 128、软提醒最多 192；预算不足时依次省略软提醒、恢复建议、编辑细节，必要时仅保留原工具事实及历史引用。完整统计和配置仍留在收据中，不因提示扩大最小包络。
- 输出的 complete 必须同时具备采集证据与可读历史；只有成功退出而没有采集正文证据时标 unknown。分页偏移始终指向历史序列化内容。

```text
完整模型回复落盘 → Effect 准备与文件预览 → 策略/审批/文件前置条件复核
  → 串行编辑或恢复 → 写入收据与 ownership 记录
  → Context 根据已提交证据生成有限反馈 → 原有批次分配 → 冻结下一请求

命令退出 → 原有有限采集与收据 → 有效输出上限 + 历史可读性
  → 首尾展示 / read_history 调用提示 → 原有批次分配

已提交验证收据前缀 → 确定性的重复失败观察 → 可选软提醒
  → 同一个工具结果的呈现，不追加第二套状态栏
```

Runtime 仅转发配置和已提交事实；算法放在工具、验证或 Context 的现有职责内。新反馈不修改原工具成功/失败结果、验证结论、Effect 状态或任务终态；恢复是一个新的显式写操作，必须重新走完整执行流程。

不向系统提示词写入动态计数、路径或时间。已发送消息不回写；未发送消息再分配预算时复用确定性反馈。反馈正文均标为事实/建议，不冒充用户指令。

## 3. Implementation Tasks

### TASK-01：冻结配置与兼容边界

**Goal**：新能力可以单独启用、准确归档，旧任务恢复不漂移。

**Files / Symbols**

```text
src/patchloop/domain.py — TaskExecutionConfig, CAPABILITY_DEFAULTS, ToolResult
src/patchloop/tools/base.py — ToolContext
src/patchloop/execution/bootstrap.py, checkpointing.py
src/patchloop/context/service.py, runtime_contracts.py
src/patchloop/tools/gateway.py — specifications, policy identity
src/patchloop/cli.py, evaluation/coding.py
benchmarks/run_swebench.py, run_component_ablation.py
tests/unit/test_domain.py, test_component_ablation.py
tests/integration/test_cli.py, test_capabilities_runtime.py
```

**Changes**

1. 接入 §2.2 三个冻结字段，复用 `enabled_capabilities`、checkpoint mismatch、report/configuration 及请求身份，避免另建配置表。
2. 保存本次实施前源码清单和默认关闭的兼容轨迹；以当前工作区为基线，不能拿早于失败反馈/五项能力的 HEAD 代替。
3. 为编辑反馈增加可选、默认省略的 `ToolResult.edit_observation`，作为同一收据的一部分；具体字段见 TASK-03。输出提示与重复失败提醒属于呈现层，不再存一份事实状态。
4. 外部命令、模型调用、hidden tests 和官方评分不属于开发测试入口。

**Tests / Done When**

- 新值独立开启、非法组合、旧 JSON 缺字段、checkpoint 配置错配、CLI 与两个 runner 归档覆盖。
- 关闭三个开关时 tool schema、规范化轨迹、审批身份和待发请求一致。复用已有兼容测试，已知历史差异单列，不重录 golden 掩盖变化。

### TASK-02：输出上限与历史回查接线

**Goal**：模型不再通过反复增大无效参数来尝试取回被省略的输出。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/tools/execute.py — RunTestsInput, RunCommandInput, input_model_for_context
src/patchloop/tools/history.py — ReadHistoryTool
src/patchloop/context/tool_batch.py — bound_tool_batch, rebound_tool_batch, allocate_tool_bodies
src/patchloop/context/service.py — 历史可读性与 recoverable_calls 投影
src/patchloop/context/history.py — 现有采集/分页上限
tests/unit/test_tools.py, test_context_presentation.py
tests/integration/test_context_history.py, test_capabilities_runtime.py
```

**Changes**

1. 仅在 `history_hint_v1` 使用的新命令 schema 中，将 `max_output_chars` 默认值设为 8000，范围设为 1000—8000，说明这是输出正文的首次展示上限，最终消息还受每工具及整批预算限制。旧 schema 保持原样；不提高真实输出或上下文上限。
2. Provider 仍可能传 30000：由已有参数校验路径返回可纠正错误，明确上限 8000，建议缩小查询或读取之前结果的历史。它不是命令失败，不调用 backend，不重新统计已执行的命令。不要在新模式下继续静默接受并裁剪该参数。
3. 命令收据保存首次展示的请求值、实际上限等已有可确定事实；最终 Context 呈现增加紧凑 `output_access`，至少区分：

```json
{
  "requested_chars": 8000,
  "effective_display_cap_chars": 8000,
  "visible_body_chars": 2370,
  "display_omitted": true,
  "history_readable": true,
  "capture_status": "complete",
  "next_read": {"ref": "history:h-<真实引用>", "offset": 0, "limit": 4000}
}
```

4. `visible_body_chars` 统计最后一版正文字符串，stdout/stderr 分开计数后求和，不包括 JSON、提示和验证元数据；不能把它称为 token 数。`capture_status` 使用 `complete / partial / unavailable / unknown`：仅在采集与存储证据均足够时标 complete，脱敏后的可读历史也不等于原始字节归档。沿用 `capture_incomplete`、`history_missing_bytes` 和存储配额信息。
5. 仅当正文被省略或采集不完整时附一次短说明和 `next_read`。复用当前 `recoverable_calls` 与 `HistoryEntry.readable`，但必须核对最终引用对应的 `tool-result:<call_id>` 主记录及其 task、source key、history ID、正文和摘要，不能因同 call ID 的 `tool-display` 记录可读就承诺主记录可读。无工具、无正文、配额淘汰或损坏时不提供主记录的分页入口。提示示例：“本次展示受 8000 字符及上下文预算限制。使用给出的 read_history 参数读取已保存部分；之后使用返回的 next_offset。提高原命令的输出参数不会取回省略部分。”
6. `next_read.offset=0` 指向该历史条目的实际序列化内容起点，不冒充 stdout 的字符偏移。后续分页沿用既有 `next_offset` 和 `_history_page_prefix`，包括再次裁剪后的游标；不创建新 ref 或改写历史主体。
7. 再分配预算时重算可见字符数和省略状态，保留历史引用、采集缺失事实。将计数字段本身计入预算，避免边界处无限重算；可预留十进制计数的固定空间并做一次最终适配。长解释可省略，机器可用的引用/游标优先。
8. stdout/stderr 首尾分配、超时/取消结果、2 MiB 采集限制和 64 MiB 历史配额保持不变。普通小输出不附大段说明。

**Tests / Done When**

- 30000 参数在新模式中返回正确上限且 backend 零调用；关闭时兼容。
- 最终模型消息经单工具、共享批次和二次分配后，保留首尾、正确字符数和可用回查参数。
- 按实际提示连续分页可以取回测试中已保存的中间标记，不重新执行原命令；页被再次缩小时游标仍前进且不跳过正文。
- 超时、2 MiB 溢出、历史不可读/缺失、Unicode 长行、无 `read_history` 均诚实报告；无递归回查提示和膨胀包络。
- 离线重放 SymPy-13551 的长输出场景，仅使用归档文本，不执行轨迹里的命令。

### TASK-03：有限的编辑变化反馈

**Goal**：让模型看到“大量内容消失”等确定事实，而不是只得到 wrote / syntax clean。

**Depends on**：TASK-01。

**Files / Symbols**

```text
src/patchloop/tools/write.py — FileMutationPreview, preview_file_mutation, _write_with_ownership
src/patchloop/domain.py — ToolResult.edit_observation
src/patchloop/tools/gateway.py — 写入结果收据
src/patchloop/execution/effects.py — 前置内容与恢复确认
src/patchloop/context/tool_batch.py — 编辑反馈的有界投影
tests/unit/test_tools.py, test_context_presentation.py
tests/integration/test_capabilities_runtime.py
```

**Changes**

1. 基于实际采用的 `FileMutationPreview.original_content / target_content` 计算；使用 `difflib` 做行级统计，Python 使用标准库 `ast` 比较模块/类中具名定义。不要调用模型、LSP 或新建全仓库索引。
2. 一份 `edit_observation` 记录调用/路径、前后内容摘要、前后行数、增加/删除行数、有限的消失定义名称及 `analysis_status`。消失定义只是文本结构变化，不断言“误删”或“功能已坏”；重命名和合法删除也可能出现。
3. 基础行数总是可计算；昂贵 diff/AST 限于每份内容不超过 256 KiB 且 4000 行，超出标记 skipped。异常仅在纯分析函数内降级为 unavailable，不能吞掉写入、ownership、租约或持久化异常。语法不可解析时不猜定义变化。
4. 模型侧只呈现紧凑统计。Python 消失定义最多列 8 个、单名最多 80 字符，其余只计数；整块最多 256 本地估算单位。无需把完整 diff 复制到每次写结果，仍可调用 `get_diff`。这 256 单位不是不可裁剪的最小包络：预算不足先省略名称和解释，再压为状态/引用；详细统计留在收据中，不因批量编辑的附加反馈造成新阻塞。
5. 首版规模提示规则：前后净减少至少 50 行且占原行数至少 40%，或解析发现具名定义消失。前者用于捕获本次两次覆盖，**是可调整的提示阈值，不是成熟项目的通用安全阈值**。任何命中都不拒绝写入、不自动恢复、不触发 TODO/完成门禁。
6. 统一修改新模式下的编辑工具说明：已有文件局部变更优先 `replace_text` / `apply_patch`；`write_file` 必须提供完整目标文件，不能将读取片段、截断输出、占位注释当作完整内容。不能禁止用户明确要求的整文件重写。
7. 反馈进入同一 ToolResult、事件、持久化收据和最终呈现，和语法诊断分开字段。启用语法检查时 clean 只代表当前检查器接受语法，不代表目标 Python 版本兼容或回归通过。
8. 收据重放不重新分析；写入后收据前崩溃沿用 Effect reconciliation。只有原始内容及目标摘要可验证时才重建统计，否则标 not_checked，不编造删除数量。

**Tests / Done When**

- 用小型合成文件复现“大量删除但语法 clean”，两个反馈同时到达模型，写操作仍为成功。
- 小修改、无变化、合法大删除、定义重命名、非 Python、解析失败和超限均有正确语义及预算。
- 写入失败不产生“已完成”的编辑统计；重放和各崩溃边界无二次写入或重复诊断。
- 旧工具成功/失败分类、`apply_patch` 全有或全无及原有语法诊断测试保持通过。

### TASK-04：复用 Effect 的单文件恢复工具

**Goal**：模型不必把整份旧代码重新生成出来，便可撤销一次已确认的错误编辑。

**Depends on**：TASK-01、TASK-03。

**Files / Symbols**

```text
src/patchloop/tools/write.py, tools/__init__.py — RestoreFileTool, 统一文件预览/写入路径
src/patchloop/execution/models.py — FileEffectPrecondition（优先不改变已有存储结构）
src/patchloop/execution/effects.py — persist_model_response_batch, assert_file_preconditions, reconcile_effect
src/patchloop/persistence/effects.py, codec.py — 已有读取与脱敏契约
src/patchloop/workspace/ownership.py — 已有 lease/记录，不直接使用整任务 revert
src/patchloop/verification.py — WRITE_TOOLS
src/patchloop/execution/environment.py, context_bridge.py
src/patchloop/runtime.py, memory/semantic.py — 现有修改工具分类
src/patchloop/cli.py, evaluation/coding.py — 工具注册
tests/e2e/test_effect_recovery.py, test_approval_recovery.py
tests/unit/test_tools.py, test_workspace_ownership.py
```

**Changes**

工具接口固定为：

```json
{"name":"restore_file","arguments":{"path":"src/example.py","source_call_id":"call-真实编辑调用"}}
```

1. 新工具是现有文本写入路径的薄适配器，不接受任意文件内容、Git ref、宿主路径或跨任务快照。查找当前 task 的 source call、已提交成功收据与对应 Effect；源只允许 `write_file / replace_text / apply_patch` 对既有单个 UTF-8 文件的修改。首版不恢复创建/删除/重命名、命令修改或另一次 restore，不做 redo/历史版本浏览。
2. 源必须是该路径最近一次已提交的受管理写操作；拒绝旧调用、别的 task、路径不符、失败/未知 Effect、缺少成功收据。恢复同一模型批次中尚未执行的编辑也拒绝，不猜测未来结果。
3. 恢复前内容来自源 Effect 的 `original_content`，必须存在并且按现有 `_content_fingerprint` 计算后等于 `original_sha256`。**Effect 会经过 `codec.redacted_effect`：脱敏后的文本若摘要不符，明确返回 snapshot_unavailable，绝不能把脱敏占位符写回源码。** 不为此保存新的未脱敏副本或降低秘密保护。
4. 当前文件必须仍匹配源 Effect 的 `target_sha256`，且源内容不超过 1 MiB。路径、symlink/保护路径、workspace lease、ownership 约束沿用现有写入流程；外部修改、后续编辑或路径布局变化返回明确的冲突观察，不覆盖。摘要口径使用既有 UTF-8 文本规范化，不宣称字节级恢复 CRLF/其他编码；权限位遵循现有原子写入契约。
5. 在 `preview_file_mutation` 生成恢复的 before=current、target=source.original；纳入 `supports_file_mutation_preview`。恢复本身拥有新 call ID 和新 Effect，前后摘要、源调用/快照摘要进入准备与精确授权身份。准备时和执行前都复核，保持批次 projected_files 语义；不能直接调用 `ChangeOwnershipLedger.revert()`，后者返回任务基线而不是本次编辑前状态。
6. 最终执行复用 `_write_with_ownership`、现有原子写入、ledger、收据提交和 reconciliation。恢复前不改变源 Effect；恢复失败不伪造已恢复，恢复成功也不表示原问题解决。崩溃后的未知效果处理和审批等待保持现有规则。
7. 更新所有修改工具分类：Runtime、verification、ContextBridge、环境观察、语义知识失效及恢复快照。成功恢复应使旧验证需要重新检查，并刷新工作区观察；恢复永远不是并发读。
8. TASK-03 成功反馈可附紧凑恢复参数，但只有源快照已持久化、校验通过且该工具实际可用时才发布。新能力在恢复/脱敏受限环境中应显示不可恢复原因，不提供虚假入口。无须向 LLM 发送完整快照。路径和调用 ID 必须完整、可执行，超出呈现预算时省略整个调用建议，不能将截短路径包装成有效参数。适配器调用共享预览/写入函数，不能直接调用另一个 Tool.run 绕过 Gateway 的调用授权。
9. 新错误使用现有 `ToolFailureV1`，区分 source_not_committed、snapshot_unavailable、restore_conflict、unsupported_restore；保持失败可观察，不因此升级为全局硬门禁。

**Tests / Done When**

- 原文件包含用户预先修改，Agent 覆盖后恢复到“编辑前用户版本”，不是 Git HEAD；差异与 ownership 正确。
- 两次编辑后只能恢复最近一次；恢复可撤销本次大幅覆盖而不让模型重写旧文件。
- source 跨任务/错误路径、创建文件、shell 修改来源、源未提交、脱敏摘要不符、超限快照、外部改变、链接或保护路径都拒绝且磁盘不变。
- 审批等待后源/文件变化须重校验；租约丢失不写入；写后收据前崩溃可按现有证据确认，已提交恢复只重放一次。
- 新验证 freshness、环境变化发布、修改工具计数和模型收到的恢复结果一致。补充真实 Docker 探针只在之后明确授权且改动涉及容器边界时运行。

### TASK-05：重复验证失败的可选软提醒

**Goal**：用已有执行事实提醒模型检查假设；不替模型判定语义进展。

**Depends on**：TASK-01；质量实验排在 TASK-02—04 工程验收之后。

**Files / Symbols**

```text
src/patchloop/verification.py — ValidationRecord 的纯投影辅助函数
src/patchloop/execution/tool_recovery.py — 沿用既有失败记账，不修改限制语义
src/patchloop/execution/context_bridge.py, context/runtime_contracts.py
src/patchloop/context/tool_batch.py — 单次工具呈现
tests/unit/test_tool_recovery.py, test_context_presentation.py
tests/e2e/test_tool_recovery_runtime.py
```

**Changes**

1. 首版仅覆盖 `ValidationRecord.command_kind=test`、正常退出、outcome=failed 且 `reason_code=nonzero_exit` 的已提交命令。超时、取消、collection、runner/usage/no_tests、参数错误、审批拒绝和普通打印脚本不混入。`run_command` 中确实被现有分类识别为测试的命令可以纳入；不新增跨框架日志解析器。
2. 用相同 `effective_command + cwd_key + workspace_ref + environment_scope` 识别同一个检查，排除执行 ID、时间、已知修改摘要等每次变化字段。`cwd_key` 优先使用已记录的 `effective_cwd`；当前 `run_tests` 通常不记录该字段，但其契约固定在仓库默认工作目录，因此对它使用 task 内的符号键 `run_tests:repository_default`，结合同 task/workspace/backend/image 确定范围，不能填成宿主路径或猜 `/testbed`。其他必要身份未知则不合并。失败只表示“同一检查未通过”，不表述为“同一个断言”“没有进展”。同一检查里不同失败也可能合并，这是已知的启发式边界。
3. 同一检查在上次成功之后的第 3 次失败提示一次；中间读取、修改代码或 TODO 不清零，同一检查成功才开始新段。每个 task 最多提示两次，按已提交顺序确定。阈值首版冻结，实验前不多档调参。
4. 示例建议：“同一检查已连续 3 次未通过，期间可能已有修改。请核对最近失败证据和修复假设；若测试是本轮新增，也检查其预期。必要时缩小复现或恢复一次错误编辑。”附最近两次失败中可读的 `history:h-…` 引用；Context 按 TASK-02 的主记录规则验证后，将 call ID 到真实引用的映射交给纯投影函数。收据的 `ValidationRecord.output_ref` 保持兼容，内部 `tool-result:…` 标识不能直接作为模型回查参数。缺失、损坏或无读取工具的引用省略，允许 `evidence_refs=[]`；不以更早记录补位，也不改变失败计数、触发身份或继续执行权限。建议不能要求强制重规划、扩大全量测试或修改测试以追求通过。
5. **不增加第二份计数状态。** 从当前调用之前、含当前调用的已提交收据前缀，按既有提交顺序和 call ID 去重推导；每个提示身份由 task、触发 call、规则版本决定。可用现有恢复证据定位引用，但不能直接使用按 tool/resource 聚合的粗粒度 failure_count 作为“同一检查”计数。
6. 提醒只附到触发调用的未发送工具呈现，最多 192 本地估算单位。纯函数不得读取未来结果；批次内多条、审批重放、恢复重建与再次裁剪得到相同身份和内容。旧结果已发送后不补发提醒，不改任务笔记或状态栏。
7. 实验 trace 记录身份、触发调用、检查身份、失败次数、实际呈现/因预算省略；初次批次事件带 `stage=tool_batch`，未发送组再次分配时在 `context.tool_batch` 记录提醒的保留/省略，最终发送内容以冻结请求为准。这是观察事件，不是可改变权限或执行次数的恢复指令。若预算不足优先保留工具事实、验证结果和回查入口，省略提示不能阻塞请求。

**Tests / Done When**

- 失败 1/2 次无提示、第 3 次一次、第 4 次不重复；同一成功后可再次触发，但总次数受限。
- 不同 argv/cwd/环境不混计；修改代码和 TODO 不冒充验证成功；一般 exit 0 的打印不清除测试失败。
- 重复 model.completed、审批恢复、已提交收据重放、checkpoint 前后崩溃不会重复计数/提示。
- 用 FakeProvider 在提示后继续编辑并成功测试，证明不存在恢复旧硬门禁、自动终止或多余模型请求。

### TASK-06：组合回归与交付证据

**Goal**：证明新入口没有破坏既有执行和恢复契约，且不同模块可以独立归因。

**Depends on**：只验收已实施模块；TASK-05 可保持 off。

**Changes / Done When**

1. 保存每项实施配置、源码摘要、定向测试 XML、关键最终模型消息样例和限制；在本文追加交付记录，并更新 `PHASE_3_IMPLEMENTATION_STATUS.md`。不要将单元模拟标记为真实模型或 Docker 验收。
2. 组合 FakeProvider 场景：错误覆盖 → 收到变化/语法反馈 → 运行针对性测试失败 → 显式 restore → 验证需要重检 → 定点修复 → 测试通过；另一个场景为长输出 → 使用给出的历史分页 → 取回中间证据。两者不依赖恢复/分页必然能解答 SWE 题目。
3. 只对已改代码和直接边界运行测试；先复用五项能力现有 head/tail、恢复、审批、取消、默认兼容用例。旧 golden/Session/mypy 问题保持单列，不能通过此次方案顺手重构消除。
4. 计数/提示/编辑反馈的固定元数据也必须通过最小包络测试。每个新块都有限，不能再次形成“状态信息比正文大、导致无法发送”的路径。最小包络真的放不下仍沿用既有失败契约。

### TASK-07：分阶段实验入口与判定

**Goal**：工程正确性先验收，模型策略每轮只改变一个模块。

**Depends on**：对应模块的 TASK-06 通过；实际模型/服务器运行另需用户明确要求。

| 顺序 | 配置变化 | 首批场景 | 主要判定 |
| --- | --- | --- | --- |
| E1 工程接线 | 只开 `history_hint_v1` | 合成长输出必触发；真实任务可选 SymPy-13551、Astropy-7166 | 提示能实际分页取证，采集缺失不被说成完整，是否仍重复放大参数 |
| E2 工程接线 | E1 验收版本固定，只开 `last_edit_v1` | 合成错误覆盖必触发；真实任务优先上述两题 | 变化反馈/恢复实际送达，恢复正确、无用户版本覆盖，模型是否采用定点编辑/恢复 |
| E3 策略比较 | 工程版本固定，A=提醒 off，B=`repeat_check_v1` | Astropy-7166、xarray-6744、SymPy-13551，外加曾多次失败仍解决的 xarray-4094 | 提醒后的验证/假设调整、重复失败次数、步骤/耗时、是否伤害本来可收敛的任务 |

E1/E2 的真实接线检查不要求做大规模分数对照，也不以题目 resolved 作为工程唯一验收标准。未自然触发的能力标 `not_exercised`，不可因此宣称有效或无效。E3 使用新的成对 A/B 运行；旧 16 题只能提供选题和诊断依据，不能作为版本/配置不同的严格对照。

实验配置要求：

- 同一轮固定代码包、模型/Provider binding、reasoning effort、任务与镜像、60 步/7200 秒等预算、全部既有五项能力、提示词和审批策略；不因为某组失败延长预算。模型和服务器由下一次用户授权确定，费用沿用该次授权，不从本文推导调用许可。
- `REPAIR_SCOPE_CHECK_V1` 原文哈希保持不变。新增工具说明/反馈随被比较模块变化，归入该模块的处理差异。
- 工程失败、模型自然结束未解决、预算耗尽、官方回归失败分别统计；official FAIL_TO_PASS 与 PASS_TO_PASS 单独报告。hidden tests 只用于最终评分与离线分析，不能进入提示或提醒生成。
- 原始请求/响应、工具收据、原始采集、最终呈现、Effect/ownership、配置与源码摘要一并保留；已完成且源码/配置未受影响的单元与工程验收不重跑。A/B 的模型运行是实验配对，不冒称普通回归补测。
- “调整策略”由实验后对轨迹审核：是否核查假设、自写测试、缩小复现或采用恢复；程序只报告可确定的调用与结果，不从自然语言自动给策略质量打分。
- E3 首批四题只能用于筛选有害/明显有用的方向，不能证明普遍提升。提示重复、计数错误、制造阻塞属于工程失败；提示正确但模型未改善属于效果未证实。没有明确收益就保持 off，不靠继续追加规则把该实验变成新主线。

## 4. Execution Order

```text
TASK-01 → TASK-02 → 对应 TASK-06
        → TASK-03 → TASK-04 → 对应 TASK-06
        → TASK-05 → 对应 TASK-06

真实运行仅在授权后：E1 → E2 → E3
```

优先交付输出回查和编辑恢复。重复失败提醒是后续可关闭实验；修复范围的语义判断、通用测试失败解析与新的审核模型暂缓。不能因 E3 效果不佳否定已经验证的工程能力，也不能将 E1/E2 的可用性通过写成正确率提升。

## 5. Final Verification

新增专项集中在 `tests/unit/test_edit_recovery.py` 和 `tests/integration/test_edit_recovery_runtime.py`。以变更涉及的 node ID 为主；以下是独立复验入口，交付时已经按受影响范围执行，无需重复整组运行：

```powershell
$env:UV_CACHE_DIR = Join-Path (Get-Location) '.patchloop/uv-cache'

# 输出与分页
uv run --frozen pytest tests/unit/test_edit_recovery.py tests/integration/test_edit_recovery_runtime.py -k "output_access or history_hint"

# 编辑统计、恢复、审批与崩溃重放
uv run --frozen pytest tests/unit/test_edit_recovery.py tests/integration/test_edit_recovery_runtime.py -k "edit_observation or restore_file"

# 软提醒
uv run --frozen pytest tests/unit/test_edit_recovery.py tests/integration/test_edit_recovery_runtime.py -k repeat_check

# 默认关闭的契约快照比较；不覆盖实施前基线
$env:PYTHONPATH = (Get-Location).Path
uv run --frozen python artifacts/edit-recovery-20261026/check_compatibility.py
```

各 Task 通过后停止重复测试。最后检查新增策略关闭的兼容性、恢复错配、最小预算、跨任务/脱敏保护及冻结提示词哈希；对修改文件运行 Ruff/格式检查和相关类型检查。不得以 `-k` 零收集作为通过，应保存实际 node ID 与结果。

## 6. Blockers 与已知限制

- **开发 BLOCKER：None。** 现有 Effect、历史与权限边界足以支持本方案限定范围。
- 源快照经脱敏、损坏、缺失或超过限制时，单文件恢复明确不可用。这是受支持范围的限制，不通过另存敏感原文解决。
- 首版恢复不是完整 IDE undo、Git 回退或 shell 事务回滚；当前文件已经不同于源目标版本时，模型仍需要读取真实文件并定点处理。
- 结构提示不能判定删除是否正确；重复检查失败也不代表没有进展。这两类推断不能进入权限和完成门禁。
- 真实模型收益尚未验证；服务器、模型和实验预算只有在后续明确要求运行时才成为对应实验的前置条件，不阻塞离线工程开发。

## 7. 交付记录（2026-10-26）

### 7.1 完成范围

| 任务 | 已交付实现与证据 |
| --- | --- |
| TASK-01 | 三个独立、冻结、默认省略的开关贯通 CLI、工具工厂、checkpoint、配置和 runner；非法依赖和缺少持久化能力提前拒绝。旧 schema、工具集和默认任务保持兼容 |
| TASK-02 | 新 schema 拒绝超过 8000 的请求，backend 不执行；最终呈现记录实际可见字符、采集状态、历史可读性和分页参数，再分配后重新计算；损坏历史不提供可读承诺 |
| TASK-03 | 成功编辑收据记录行数、变化规模及 Python 消失定义；限额外跳过分析，恢复重建时有有效证据才补统计；不改变语法/测试结论 |
| TASK-04 | `restore_file` 复用预览、精确审批、Effect、原子写入和 ownership，拒绝过期/不支持的来源、外部修改、脱敏或超限快照；成功恢复使验证需要重新检查 |
| TASK-05 | 从已提交验证前缀推导第 3 次失败提醒，同段不重复、每任务最多两次；修改不清零、同一检查成功才重置；无新增硬门禁或额外模型请求 |
| TASK-06 | 组合修复、分页、审批复核、收据/checkpoint 崩溃重放、最小预算、默认关闭兼容性通过；源码摘要、XML 和模型消息样例已保存 |
| TASK-07 | 两个 runner 的参数与归档接通；E1/E2/E3 配置示例仅执行 `plan`。真实模型、Docker、服务器、benchmark workload 和 `full_evaluation` 均未运行 |

实现复用现有模块，没有新增依赖或持久化表。新独立纯函数位于 `tools/edit_observation.py`；恢复适配器位于 `tools/write.py`，失败投影位于 `verification.py`，预算与分页呈现沿用 `context/tool_batch.py`。

### 7.2 离线验证

[验证汇总与逐用例结果](../artifacts/edit-recovery-20261026/verification-summary.json)按参数化用例身份去重并采用其最后一次结果：**152 项通过，0 项未解决失败，0 项跳过**。批次存在交集，不能直接相加：

| 报告 | 结果 / 范围 |
| --- | --- |
| [existing-regression.xml](../artifacts/edit-recovery-20261026/existing-regression.xml) | 57 passed；既有配置、工具、审批和上下文边界 |
| [runtime-tests.xml](../artifacts/edit-recovery-20261026/runtime-tests.xml) | 14 passed；组合恢复、错误来源、分页和提醒继续执行 |
| [targeted-tests.xml](../artifacts/edit-recovery-20261026/targeted-tests.xml)、[fixture-fixes.xml](../artifacts/edit-recovery-20261026/fixture-fixes.xml) | 首批 61 passed / 2 failed；两项测试夹具错误修正后定向 3 passed，原失败报告保留 |
| [boundary-regression.xml](../artifacts/edit-recovery-20261026/boundary-regression.xml) | 18 passed；原子写入、审批/恢复、取消/超时、链接拒绝与租约 |
| [replay-and-conflicts.xml](../artifacts/edit-recovery-20261026/replay-and-conflicts.xml) | 11 passed；提醒收据/checkpoint 重放、不可恢复来源与损坏历史 |
| [presentation-final.xml](../artifacts/edit-recovery-20261026/presentation-final.xml)、[final-boundaries.xml](../artifacts/edit-recovery-20261026/final-boundaries.xml) | 分别 9 passed；有界提示、再分配、组合恢复和既有 harness 恢复 |

初始结构测试直接把 256 KiB 文本写入参数化 ID，触发 Windows 环境变量长度限制；改为显式短 ID 后，对应 7 项通过，见 [recovery-retry.xml](../artifacts/edit-recovery-20261026/recovery-retry.xml)。另两项夹具错误分别是给旧异常构造器传入不支持的关键字，以及 runner 示例缺少已有 layered 前置参数；未修改生产契约来迁就测试。

- [默认关闭兼容性](../artifacts/edit-recovery-20261026/compatibility-final.txt)：工具 schema、审批身份、规范化轨迹和请求与实施前快照一致。只归一化已有夹具未冻结的 `task_remaining_seconds` 实测时间字段；原基线未覆盖，未重录旧 golden。
- [归档输出回查](../artifacts/edit-recovery-20261026/archived-output-replay.json)：重投影 SymPy-13551 已保存文本，32261 字符经 31 页完整取回并核对摘要，命令执行次数为 0；不宣称原始进程所有输出都曾被完整采集。
- [Ruff](../artifacts/edit-recovery-20261026/ruff-final.txt)及[格式检查](../artifacts/edit-recovery-20261026/format-final.txt)：28 个修改/新增 Python 文件通过。`git diff --check` 通过。
- [定向 mypy](../artifacts/edit-recovery-20261026/mypy-final.txt)：21 个生产模块仍有 `context/tool_batch.py` 的 8 个既有诊断；与[实施前该文件的对照结果](../artifacts/edit-recovery-20261026/mypy-baseline.txt)按诊断内容比较，无新增错误。本次未修复这些无关旧问题。
- `REPAIR_SCOPE_CHECK_V1` 所在 `context/prompts.py` 整文件哈希与实施前一致，摘要记在验证汇总中。

源码依据：[实施前清单](../artifacts/edit-recovery-20261026/baseline-source-manifest.json)、[交付源码清单](../artifacts/edit-recovery-20261026/delivered-source-manifest.json)。最终工具消息样例来自离线 FakeProvider checkpoint：[编辑与恢复](../artifacts/edit-recovery-20261026/edit-model-messages.json)、[输出分页](../artifacts/edit-recovery-20261026/output-model-messages.json)、[重复失败提醒](../artifacts/edit-recovery-20261026/feedback-model-messages.json)。这些样例含实际测试配置和收据，不是真实模型效果证据。

### 7.3 后续实验入口与限制

[E1](../artifacts/edit-recovery-20261026/e1-plan.json)、[E2](../artifacts/edit-recovery-20261026/e2-plan.json)、[E3-A](../artifacts/edit-recovery-20261026/e3-a-plan.json)、[E3-B](../artifacts/edit-recovery-20261026/e3-b-plan.json)保存 runner 的 `plan` 参数和解析结果，均为 `model_calls=0`。只用于证明三个开关可独立归档：采用当前 smoke split 作离线示例，未冻结正式选题、Provider binding 或费用预算。E1/E2 分别单开输出/编辑恢复；E3 两组固定输出与编辑恢复，只改变失败提醒。

`run_component_ablation.py` 的旧 `components_v1` 包含不满足 `bounded_evidence_v2` 的实验臂，开启本轮能力会明确拒绝。可在其既有 layered `repair_scope_v1` 实验中固定这些能力，或使用 `run_swebench.py plan` 分别准备 E1/E2/E3；不能把范围核对实验臂当作失败提醒的 A/B 对照。

产品与实验默认保持关闭。真实运行仍按 TASK-07 的成对、固定配置要求，在用户明确要求后确定模型、选题、环境及预算；本次交付不声称提高 resolved 率。文本恢复仍受单文件、最近已提交编辑、UTF-8 规范化与可验证快照的既定边界限制。

### 7.4 复审发现与修复（2026-10-26）

初次交付后的独立边界检查得到 1 passed / 2 failed，暴露了下列两项接线缺口。第 7.2 节的 152 项结果及源码清单保留为初次交付证据，不覆盖本次修订，也不能代替新增边界验收。

| 问题 | 根因与影响 | 修复任务及验收 |
| --- | --- | --- |
| FIX-01：重复失败提醒引用不可调用 | 直接发布 `ValidationRecord.output_ref` 中的 `tool-result:…`；`read_history` 参数校验不接受，按提示回查必然失败 | Context 提供已验证的主历史引用映射；反馈只附最近两次失败的可读引用。使用实际 Runtime、SQLite 收据及 `read_history` 读取提示引用，再继续编辑与验证；部分历史缺失时仍在第三次失败触发提醒 |
| FIX-02：展示记录冒充完整输出可读 | 按 call ID 聚合可读性；主记录因配额不足未保存或已损坏时，较小的 `tool-display` 仍可读，导致错误的 `history_readable=true` 和 `next_read` | 仅以最终主引用对应的记录判断可读性、完整性和缺失字节。主记录不可用时标 unavailable、移除主引用及分页参数；保留已有可见正文，任务继续。用真实配额分支和仅损坏主记录的场景验证 |

两项修复均已完成。实现继续使用既有历史索引和分页协议，无新引用格式、持久化状态或模型调用。新能力开启时，主记录的可读性、内容摘要和缺失字节来自同一条历史记录；默认关闭路径保持原行为。

**本次验证**：[定向回归报告](../artifacts/edit-recovery-20261026/review-fixes.xml)为 **18 passed，0 failed，0 skipped**。覆盖：

- 重复失败提醒的实际引用 → `read_history` → 后续编辑与成功验证；仅开启提醒、未开启输出回查策略时同样成立。
- 最近失败的部分或全部引用不可读时，仅省略引用，不改变第三次失败触发、去重、成功重置和每任务上限。
- 配额不足时，短展示记录仍可读、完整主记录已不可读；不发布主分页入口，保留缺失事实并继续任务。
- 仅损坏主记录、保留展示记录的情况；正常完整分页仍可回查中间内容，命令不重复执行。
- 已提交收据及 checkpoint 恢复、提醒预算裁剪、输出再次分配时的状态一致性。

仅运行直接受影响的用例，未重跑编辑恢复、审批、CLI、benchmark 等未受影响的已通过测试。四个修改的 Python 文件通过 Ruff 与格式检查，`git diff --check` 通过；未重新运行 mypy、全量测试、服务器或真实模型实验。

本次源码与结果单独记录在[修复验证摘要](../artifacts/edit-recovery-20261026/review-fixes-summary.json)中，保留初次交付报告和样例，未用新结果覆盖旧证据。
