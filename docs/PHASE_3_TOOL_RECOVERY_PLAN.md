# P3-03：工具契约与错误恢复开发步骤

日期：2026-09-27。状态：TR-01～07 本地实现及离线验收完成，结果见[交付记录](PHASE_3_TOOL_RECOVERY_DELIVERY.md)。对应[第三阶段模块计划](PHASE_3_DEVELOPMENT_PLAN.md)的 P3-03，基于 [P3-02 交付](PHASE_3_CONTEXT_BUILDER_DELIVERY.md)的 Raw History、诊断展示和恢复机制。

## 1. Goal

让工具失败成为可采取行动的反馈：参数哪里无效、文件状态哪里不匹配、需要重新读取还是更新计划、哪些拒绝必须遵守。相同问题在直接执行、Effect 准备、审批后执行和恢复时应保持同一分类，模型不能靠更换无关参数无限尝试。

交付统一参数契约、结构化错误与有界建议、精确编辑的诊断、按实际证据判断的恢复控制、持久化与回归证据。程序提供反馈和边界，下一步操作仍由模型选择；不新增自动修复模型调用，不自动重试写入，不放宽 Policy/Approval/Sandbox。索引复用、测试环境修复与测试结论分类分别归 P3-04、P3-05；真实收益归 P3-06。

## 2. Design

### 2.1 已确认的调用链与缺口

源码路径均相对于 `src/patchloop/`，以下事实来自本次代码检查。

| 入口 | 当前行为 | 本专项修改 |
| --- | --- | --- |
| `tools/readonly.py:SearchTextInput/ListFilesInput` | path 默认是 `.`，但空字符串可通过 schema；Policy 的 `_safe` 拒绝空值 | 明确空路径属于参数错误，根目录显式使用 `.` |
| `tools/gateway.py:prepare_call/execute/reject_prepared` | 多处独立校验；prepare 先做 Policy 评估，reject 又推断类别 | 共享一次纯校验结果，保留结构化失败原因，避免参数错误变成权限拒绝 |
| `execution/policy.py:normalize_path`、`tools/base.py:resolve_path` | Policy 替换反斜杠，实际路径解析未共享全部处理；归一化异常被宽泛拒绝 | 统一被授权资源与实际访问资源的路径语义，保留安全拒绝 |
| `execution/effects.py:persist_model_response_batch` | 文件预览的 OSError/ValueError 被保存为字符串，同时将 policy_result 置 DENY | 将“执行前置条件失败”和“权限拒绝”分开，原原因随 Effect 保存 |
| `tools/write.py:preview_file_mutation` | 精确匹配失败只报预期/实际次数，批量编辑使用逐次虚拟内容 | 增加失败 edit 索引、文件版本和有界位置依据，保留全有或全无写入 |
| `context/presentation.py:ToolDiagnosticV1/tool_observation_envelope` | P3-02 已有诊断类型，但主要从 result.output 生成；stack/suggestions 尚未填充 | 在错误发生点捕获并保存诊断，展示层只裁剪已有证据 |
| `runtime.py` 工具结果循环 | repeated_errors 按工具名、ErrorKind、输出前 1000 字符累计 | 用稳定错误码和问题资源分组；将证据获取、实际改变和问题解决分别记录 |

另有一个需要联动修正的兼容点：`prepare_call` 的 replan 提示仍可能要求 `update_plan`，而 layered_v1 已使用两个 TODO 工具。全部入口必须按实际工具集合生成提示。

本专项需要的决定可由这些代码、P3-01 固定缺陷与 P3-02 接口确定，不引入新的外部框架。

### 2.2 启用和兼容边界

新增任务级 `tool_contract_version: legacy_v1 | recovery_v1`，与上下文策略独立。旧记录缺失字段按 legacy_v1 读取，序列化省略旧默认值；旧 ToolSpec、请求、Effect、错误结果和恢复计数均不重写。

新能力通过 CLI/runner 的 `--tool-contract-version recovery_v1` 显式选择，当前默认保持 legacy_v1，避免静默改变既有评测身份。recovery_v1 要求 SQLiteStore，允许搭配现有上下文布局；layered_v1 使用 P3-02 envelope 和 detailed_errors 开关，其他布局输出有界的结构化失败 JSON。成功工具输出格式保持原样。

该版本同时冻结 schema、错误码、恢复规则；纳入工具策略/config fingerprint、checkpoint 与运行报告。同一 Task 中途切换拒绝。旧 pending request/Effect 继续走旧版本，升级需创建新 Task；不能把已批准旧 Effect 放进新解析器后自动执行。新任务默认何时切换由 P3-06 决定。

### 2.3 参数与安全校验顺序

扩展 `Tool.input_model_for(version)`，默认返回现有 input_model；需要修订 schema 的工具提供 recovery_v1 子类。旧模型不修改。Gateway、ToolPolicy 和 specification 统一使用所选模型，禁止一个入口用新 schema、另一个入口回到旧 schema。工具 run 可以复用原有基础模型，但只能接收经 Gateway 校验的参数。

新路径固定为：

1. 找到工具；检查当前任务是否具有该工具权限。未授权时返回权限拒绝，不读取文件来提供诊断。
2. 检查 Provider 参数解析错误、未解析的脱敏占位符、所选 schema 与字段间约束。失败返回参数类诊断；既有凭据绑定/重建边界不改，不能猜测原 secret。
3. 归一化资源边界并评估 Policy/Plan 门禁。只有通过这一步，才允许取得资源状态/文件预览；安全拒绝没有修复路径来绕开权限。REQUIRE_APPROVAL 仅保留原审批流程需要的内部预览，不向模型泄露尚未授权的额外内容。
4. 进行必要文件状态、精确匹配和 Effect 前置条件检查，保存可执行候选或结构化问题；此时不写文件、不消费审批。
5. 实际执行前保留原租约、资源状态、配置和精确审批重验证。发生变化则取消旧候选，不能用原审批执行修改过的参数。

`prepare_call` 与 `execute` 共享 `PreparedCallValidation` 的字段和分类逻辑；实际执行仍需检查易变前置条件，不能把“只解析一次”误作不再验证。`reject_prepared` 消费已保存的错误，不靠字符串、当前世界或最新 Policy 猜测过去的原因。

资源边界评估与内容 probe 分两步：先只用安全归一化资源和参数判断是否允许继续；允许/需审批的候选再取得绑定审批所需的文件状态，构造最终 descriptor 并重新评估。保存和消费审批只使用最终 descriptor；前一步允许探测不等于授权执行。若后一步失败，保留已知前置条件问题并停止，不能降级为一个缺少资源指纹的可执行请求。

路径契约如下：

| 输入/情况 | recovery_v1 行为 |
| --- | --- |
| list_files/search_text 省略 path | 使用 `.` |
| `path=""` 或全部为空白 | `invalid_arguments / empty_path`；提示“根目录使用 `.`，或给出仓库内路径” |
| 普通名称含空格 | 原样保留，不 strip 或擅自改名 |
| Windows/POSIX 分隔符 | Policy 与实际访问共用新版本路径解析器，将 `\` 视为分隔符；不改变原始参数审计内容；不支持以反斜杠作为 POSIX 文件名字符的新调用 |
| 仓库内相对/绝对路径 | 继续受既有边界检查；建议优先使用相对路径，不能笼统建议外部绝对路径 |
| `..`、符号链接、UNC/盘符等最终指向仓库外 | PATH_DENIED，不能归为可修正参数错误来绕过限制 |
| `.git/.patchloop/.ssh`、凭据文件或已有安全规则拒绝 | 保留拒绝；不枚举内容、不提供“换个写法重试”建议 |
| 允许范围内文件不存在/路径类型错误 | 文件状态类问题，返回结构化定位信息；不解释成权限不足 |
| read_file 的 end_line 小于 start_line | schema 交叉校验返回 invalid_arguments，backend 不调用 |

仅为空/全空白增加明确参数语义；控制字符、凭据占位和无法安全归一化的其他输入仍沿用 fail-closed。旧 `normalize_path` 及旧执行版本的行为不修改；新解析器供 Policy 与工具两端共同调用。

### 2.4 错误、诊断和历史引用

继续保留 `ToolResult.error_kind` 粗分类，新增可选 `failure: ToolFailureV1`。中立数据类型放在 `domain.py`，新增 `tools/contracts.py` 保存工具异常、规则版本和校验工厂，单向引用 domain；不让 domain 反向导入 tools，也不另建一套 ToolResult。

ToolFailureV1 固定字段：schema_version、code、phase（arguments/policy/precondition/execution/recovery）、category（input/security/precondition/backend/control）、message、field_paths、resource_key、backend_invoked（true/false/null）、effect_certainty（not_started/confirmed/unknown）、details、diagnostic_ref。details 使用带 kind 判别字段的联合类型：ArgumentFailureDetails、PolicyFailureDetails、FileFailureDetails、EditMatchDetails、BackendFailureDetails，均 extra=forbid，并校验 code 与类型一致；不能让模型传入任意恢复指令。

| 代表 code | 现有 ErrorKind | 恢复建议与归属 |
| --- | --- | --- |
| unknown_tool | UNKNOWN_TOOL | 从当前工具列表选择 |
| invalid_arguments、empty_path、invalid_line_range | INVALID_ARGUMENTS | 改正指出的字段 |
| path_outside_workspace、protected_resource | PATH_DENIED | 停止该目标，遵守授权范围 |
| permission_denied、approval_denied | PERMISSION_DENIED | 不自动重试，不提出绕过建议 |
| plan_required、replan_required | PERMISSION_DENIED | 按当前工具集合更新 Plan；category=control，不是假定用户权限不足 |
| file_not_found、not_a_file、file_exists | EXECUTION_ERROR | 检查允许范围内的路径及当前类型 |
| edit_match_missing、edit_match_ambiguous | EXECUTION_ERROR | 读取对应文件、缩小/修正精确匹配；不得自动改 expected_occurrences |
| file_precondition_changed | EXECUTION_ERROR | 放弃旧候选，重新观察并提出新调用；旧审批不得复用 |
| timeout、command_failure、test_failure、syntax_error | 对应既有 ErrorKind | 保留执行证据；不在本模块推断测试环境或补丁正确性 |
| effect_outcome_unknown | 保留原 Effect 恢复状态 | 人工/现有 recovery 流程确认，不自动重复写入 |

`ToolPreparation` 增加结构化 failure，Effect 增加可选 preparation_failure；保留旧 preparation_error 用于兼容展示。技术上仍可用 Effect.DENIED 表示“未开始的请求已结算”，但报告必须用 failure.category 区分它和实际安全拒绝；policy_result 不再被文件匹配失败篡改成权限结论。Runtime 遇到 preparation_failure 直接结算，不能因 policy_result=ALLOW 而继续执行。

扩展 P3-02 的 `ToolDiagnosticV1`，兼容旧 producer_version，新增 p3-03 生产者。完整诊断保存四类内容：类型/说明、原始参数的脱敏 JSON、实际捕获的调用栈、基于 code 的修复建议。再附 phase、资源/文件版本、预期与实际值、候选位置以及完整性标记。

- schema/Policy/匹配检查没有真实异常栈时 stack=null。捕获栈时不保存 locals；禁止通过日志暴露 secret、审批内部凭据或受保护文件内容。
- 只将已有捕获并确认语义的异常转换为 ToolResult。LeaseLost、进程中断、Sandbox 清理失败等控制/所有权异常继续原传播和恢复路径；未预期异常可记审计后原样抛出，不能伪装成“尚未执行，可以重试”。
- 新增 Raw History kind=`tool_diagnostic`，source_key=`tool-diagnostic:{call_id}`，沿用 task 隔离、hash、分页和配额。ToolResult 只携带结构化轻量 failure 与 ref；诊断正文与结果/Effect 结算在同一 SQLite 事务提交，禁止仅放在易失 ToolContext 或 JSONL 中。
- 完整参数优先引用同任务已保存的 tool_request；正文仍遵循 P3-02 2 MiB 单次采集、64 MiB 任务配额。不能保存完整内容时显式 capture_incomplete，不截出半段 JSON 再冒称全文。旧结果无诊断时标 not_recorded，不补造过去的栈。
- 展示层复用 P3-02 的 512 估算 token 诊断上限：先 code/原因/修复动作/ref，再相关字段和预期/实际，再位置/栈片段。建议最多 3 条，规则表固定，不额外调用模型。关闭 detailed_errors 仍显示失败类别、直接原因和 ref。
- 必须校验最终 envelope 的总预算及结构化 JSON；ContextEngine 不可再用字符串硬截断破坏新诊断 envelope。先逐字段减去可选内容，最小失败结构仍不适配时按上下文不足处理。完整错误回读不会自动注入状态栏或任务笔记。

### 2.5 编辑失败与可执行的下一步

在 `preview_file_mutation` 抛出带 typed details 的 `ToolContractError`，而不是通过正则解析错误文案。至少记录相对路径、文件 hash、expected/actual occurrences、失败 edit_index。批量 apply_patch 的失败位置可能属于前面 edits 形成的虚拟内容，必须标记 `coordinate_space=original|projected_after_edits`；不能把虚拟行号当作当前磁盘内容。

匹配多次时最多提供 3 个命中位置；每处上下文最多 5 行、所有片段合计最多 1200 字符。匹配零次时不进行不可靠的模糊替换，给出文件身份、未匹配片段的有界摘要、read_file/search_text 建议。诊断片段只能来自本次已读取、且可向当前任务披露的内容；Policy 拒绝不得额外读取文件来生成建议，只有 WRITE 权限时不能借诊断绕过独立 READ/资源策略。

任何 edit 失败都不落盘，仍使用完整预览成功后一次原子写入。文件在准备后改变则取消旧候选；重新生成调用和审批。遇到已脱敏内容无法精确匹配时，不建议增加匹配次数、盲目整文件覆盖或放宽边界；提示从允许的公开片段重新定位，无法安全编辑则停止并说明缺口。

### 2.6 恢复计数与“实际进展”

新增 `ToolRecoveryStateV1` 放入 RuntimeCheckpoint，仅 recovery_v1 使用；复用 TaskBudget.max_repeated_errors/max_repeated_actions/max_tool_failures/max_replans，不引入无上限自动重试。

故障分组使用稳定键：`规则版本 + 工具/操作族 + failure_family + resource_key + field_paths`。failure_family 通常等于 code，但 edit_match_missing/ambiguous 合并为 edit_match，避免在两者之间切换。空路径使用固定 empty-path 标记，不能因换搜索词生成新组；replace_text/apply_patch 按同一文件的 edit 操作族分组，不能靠微调 old_text 或 edit_index 清零。资源键来自已验证描述符；无可验证资源时，参数错误只保留问题字段和值的类别（empty/missing/wrong_type），其余使用工具级 unknown_resource，不引入全部参数 hash。fallback backend 错误用稳定异常类型（不可得时仅 ErrorKind）及资源键，不能使用动态文案、堆栈、时间戳或 call_id 作为原因身份。

为每组记录 failure_count、已计数 call_id、最后诊断 ref、相关资源版本、已获得的证据 refs、resolved_by_call_id：

- 读取相关文件、读历史、改 TODO：记录 evidence_acquired，不自动清零。重复读取同一版本也不代表进展。
- 同一工具的历史无效字段通过新校验且该操作成功，可关闭对应 input 组；同一文件的 edit 族操作成功且 hash 实际变化，可关闭其 edit_match 组。只通过参数校验但 backend 仍失败不算解决。返回 success 但内容未变不算写入进展。
- 相关资源由其他合法操作改变后，可以开始新资源版本的观察记录；单纯观察到变化不自动重置未解决失败次数。这样外部变化不会造成无限重试通道。
- 与目标无关的成功工具、模型声称解决、仅改变错误文案都不能重置。未知后端结果不能记为 resolved。
- 同一未解决组达到 max_repeated_errors 后返回 NO_PROGRESS 并附最后证据；已有完全相同动作限制和总失败/步骤/时间/费用限制仍有效，先达到的限制生效。等待审批、恢复占位和结果重放不算新的失败。
- security/control 单独分类统计，不进入可修正参数失败组。反复提交已明确拒绝的请求仍受单独拒绝计数（沿用 max_repeated_errors 上限）及总限制约束，不能无限循环。审批等待不是拒绝重试。

计数必须基于已提交结果、以逻辑 call_id 幂等更新；结果提交后 checkpoint 前崩溃，恢复从未消费的持久化结果推进一次。保留独立 recovery cursor，不能依赖模型消息是否已经展示来判断是否计数。每个分组内的观察与解决都是工程行为证据，不声称证明整个任务取得了语义进展。

## 3. Implementation Tasks

### TR-01：固定契约、版本和缺陷矩阵

**Goal：** 让后续实现共用明确的输入、错误码、预期路径和兼容边界。

**Files / Symbols：** `domain.py:TaskExecutionConfig/ToolResult`、新增 `tools/contracts.py`、`tools/base.py:Tool.input_model_for`、`context/presentation.py:ToolDiagnosticV1`、`tests/fixtures/failure_evidence/`。

**Changes：** 定义第 2 节的 version、failure、typed details 与诊断类型；所有新增可选字段缺失时保持旧序列化。建立 fixture 矩阵：空路径、空白、缺失字段、坏行号、文件不存在、路径越界、保护文件、匹配 0/多处、虚拟编辑失败、文件变更、replan、approval、unknown outcome。冻结旧输入/输出、Effect fingerprint 和新预期 code；新增字段不得进入旧批准对象的 hash。

**Tests / Done When：** 新旧类型往返可读、未知版本拒绝；无诊断的旧 ToolResult 不新增 null 字段；矩阵明确哪些错误可以修正、哪些必须维持安全拒绝。

### TR-02：共享参数检查与资源归一化

**Depends on：** TR-01。

**Goal：** schema、Policy、准备和实际执行解释同一调用。

**Files / Symbols：** `tools/gateway.py:ToolPreparation/prepare_call/execute/reject_prepared`、`tools/base.py:ToolContext.resolve_path/Tool.policy_descriptor`、`tools/readonly.py`、`execution/policy.py:normalize_path/PolicyNormalizationError`。

**Changes：** 实现第 2.3 节的纯校验函数和严格 schema 子类；路径解析按版本复用同一函数；PolicyNormalizationError 增加稳定 reason code，默认未知归一化问题继续拒绝。先完成纯参数校验，再做安全评估；Policy 不重复使用另一套模型解析。文件内容 probe 在授权边界后进行；实际执行再校验状态和所有权。正常拒绝的安全事件保留，参数错误不虚构为权限拒绝。

**Tests / Done When：** 矩阵每例通过 schema、prepare、直接 execute、持久化 Effect、恢复入口比较 code/error_kind/backend_invoked；空路径稳定拒绝且建议 `.`；非法路径无文件读取/写入/审批消费；Windows/POSIX 路径表覆盖分隔符及符号链接，环境不足项显式跳过。

### TR-03：错误捕获、Effect 传播与诊断原子归档

**Depends on：** TR-02。

**Goal：** 错误产生后到恢复展示始终保留同一原因和引用。

**Files / Symbols：** `tools/gateway.py` 异常和输出分类分支、`execution/effects.py:persist_model_response_batch/revalidate_effect_call/assert_file_preconditions`、`execution/models.py:Effect`、`persistence.py:commit_effect/commit_tool_result/settle_unexecuted_effect`、`context/history.py`、`runtime.py:_commit_claimed_effect/_settle_unexecuted_effect` 及主循环结果提交。

**Changes：** 将已知异常映射为 typed failure；捕获真实栈但不保存 locals；准备失败随 Effect 持久化。Effect 增加 preparation_failure 并保持旧 fingerprint/identity 序列化兼容，新版本明确纳入新字段；revalidation 转发已存结构化错误，不再次按字符串分类。运行前安全 DENY 不进入文件 mutation preview；审批所需内部预览保持受保护。增加统一事务辅助方法把诊断、结果和 history ref 一起保存，覆盖已执行、未执行、审批拒绝与文件前置条件变化路径。旧历史无诊断明确返回 not_recorded。

**Tests / Done When：** 相同错误跨直接/准备/审批/恢复分类一致；脱敏覆盖参数与栈；长诊断配额不足有完整性标记；事务回滚不留下悬空 ref；结果已提交后重启不重做工具。控制/清理/租约异常保留原恢复语义。

### TR-04：精确编辑诊断与规则化建议

**Depends on：** TR-03。

**Goal：** 让模型有依据地修正编辑，而不是重复猜测。

**Files / Symbols：** `tools/write.py:preview_file_mutation`、`execution/effects.py:FileEffectPrecondition` 的使用点、新增 `tools/diagnostics.py`、`context/presentation.py`。

**Changes：** 按第 2.5 节生成匹配错误，保留虚拟编辑坐标空间和磁盘 baseline；建议规则以 code、工具集合和允许资源为输入。文件不存在建议先验证仓库相对路径；匹配不唯一建议缩小上下文；replan 建议使用当前可用计划工具。不得附带自动执行动作，不自动改参数或申请更宽权限。预览和实际执行共用同一错误工厂。

**Tests / Done When：** 匹配 0/多处、批量第 N 个失败、CRLF/Unicode、多次编辑后的虚拟行号、准备后外部修改均有准确证据；失败文件字节未变；错误信息不泄漏未授权内容；关闭详情不丢失败语义。

### TR-05：有界展示与历史回读接入

**Depends on：** TR-03、TR-04。

**Goal：** 模型得到简短可操作的错误，完整依据仍可回读。

**Files / Symbols：** `context/presentation.py:tool_observation_envelope`、`context/engine.py:compact_tool_result/normalize_new_messages`、`runtime.py:_tool_observation/_layered_tool_observation`、`tools/history.py`、`evaluation/evidence.py`。

**Changes：** 展示层读取持久化诊断并按优先级裁剪，不重新制造栈/建议；接入 detailed_errors 开关和展示开销指标。保护整个结构化 envelope 的 JSON 与 code/ref；其他布局使用同一 renderer 的最小 JSON。failure.diagnostic_ref 指向完整诊断，原 history_ref 继续指向原工具结果，二者不可混淆。read_history 继续按 Task 和可读类型鉴权，不允许模型任意文件路径。

对于 recovery_v1 + 非 layered 布局，同样开启本 Task 的调用登记、tool_request/tool_result/tool_diagnostic 历史写入和 read_history 工具；不因此启用 TODO/Notes 或改变上下文策略。扩展 P3-02 中原本只检查 layered_v1 的相应持久化入口，避免生成无法回读的诊断 ref；原始调用参数保持脱敏，诊断引用随已保存的输出重放。

**Tests / Done When：** 大参数、长栈、长错误、极小 max_tool_output_chars 仍产出合法有界结果或准确上下文暂停；开关关闭与恢复不刷新时间/编号/已存消息；完整诊断分页可读，保护类记录无法跨 Task 读取。

### TR-06：有证据的恢复控制与幂等计数

**Depends on：** TR-04、TR-05。

**Goal：** 防止无关改参绕开停止条件，同时保留合法修正机会。

**Files / Symbols：** 新增 `execution/tool_recovery.py`；扩展 `runtime.py` 重复错误和动作检查、`persistence.py:RuntimeCheckpoint`、工具结果提交游标及 `evaluation/evidence.py`。

**Changes：** 实现第 2.6 节纯 reducer `observe_committed_result(state, call, result, evidence)`；事件输出 failure_observed/evidence_acquired/resource_changed/issue_resolved/retry_limit_reached，保留 call_id、组键及诊断引用。只消费当前 Task 已提交结果；恢复按稳定历史序列增量推进。Policy 统计和可修正问题统计分开；不把 read_history、TODO 完成或 unrelated success 当成解决。旧版本继续原计数算法，不迁移旧次数去伪造新分组。

**Tests / Done When：** 换关键词不重置空路径失败；换 old_text 不重置同一未解决匹配失败；同版本反复 read/更新 TODO 不重置；正确参数执行成功能关闭对应组；同文件真实改动与无变化写入可区分；重放不二次计数；达到上限无后续模型调用；unknown Effect 不自动重试。

### TR-07：入口集成与端到端交付

**Depends on：** TR-06。

**Goal：** 以可选择、可恢复、可比较的模块完成交付。

**Files / Symbols：** `cli.py`、`evaluation/coding.py`、`benchmarks/run_swebench.py`、`tools/__init__.py`、`evaluation/evidence.py`、相关测试及本方案/阶段计划。

**Changes：** 接入显式版本选择、ToolSpec 及 Policy/config fingerprint；恢复禁止切换。扩展 P3-01 报告的错误码/类别、故障组、恢复证据和停止原因，不覆盖旧原始统计。P3-03 空路径 xfail 替换为普通 recovery_v1 回归，同时保留 legacy_v1 行为用例；P3-04 索引 xfail 保留。用 FakeProvider 构造下列真实调用顺序，不依赖模型服务猜测响应。

| 用例 | 期望完整流程 |
| --- | --- |
| 空路径搜索 | INVALID_ARGUMENTS → 反馈 `.` → 新调用成功 → 继续 |
| 编辑失配 | 匹配诊断 → 读取目标 → 更新 Plan → 新精确编辑成功；原失败不写文件 |
| 同类错误换参 | 多次修改无关参数仍归同组 → 达到上限 → NO_PROGRESS |
| 文件准备后变化 | 旧 Effect 取消 → 重新观察 → 新调用重新走 Policy/Approval |
| 安全拒绝 | 拒绝原因明确 → 不执行/不泄露内容 → 模型换合法目标或结束 |
| 崩溃恢复 | 诊断/结果未提交走原 Effect 恢复；已提交只重放并补推进一次恢复游标 |

**Tests / Done When：** 场景覆盖 layered_v1 + detailed_errors 开/关及非 layered 布局；成功输出与权限边界无退化；报告可区分“已提供建议”“获得证据”“实际解决”；交付记录只写实际执行的验证结果，不宣称真实解题率提高。

## 4. Execution Order

TR-01 → TR-02 → TR-03 → TR-04 → TR-05 → TR-06 → TR-07。

先冻结错误契约与基线，再统一校验，然后保存诊断，最后调整恢复控制。不能先用新的错误文本替换旧文本，却仍依赖旧字符串分组或旧准备阶段猜测分类。

## 5. Final Verification

新增 `tests/unit/test_tool_contracts.py`、`test_tool_diagnostics.py`、`test_tool_recovery.py`，`tests/integration/test_tool_diagnostics_persistence.py`，`tests/e2e/test_tool_recovery_runtime.py`；新文件为待实现产物。

实现后使用本地 `.venv/Scripts/python.exe`：

```text
-m pytest tests/unit/test_tool_contracts.py tests/unit/test_tool_diagnostics.py tests/unit/test_tool_recovery.py tests/unit/test_failure_evidence.py
-m pytest tests/unit/test_tools.py tests/unit/test_effect_preparation.py tests/unit/test_policy_engine.py tests/unit/test_context_presentation.py tests/unit/test_context.py
-m pytest tests/integration/test_tool_diagnostics_persistence.py tests/integration/test_context_history.py tests/integration/test_context_recovery.py tests/integration/test_policy_persistence.py
-m pytest tests/e2e/test_tool_recovery_runtime.py tests/e2e/test_failure_recovery.py tests/e2e/test_effect_recovery.py tests/e2e/test_approval_recovery.py tests/e2e/test_policy_bypass_matrix.py tests/e2e/test_layered_context_runtime.py
-m ruff check src tests benchmarks
-m mypy
-m pytest
```

最终核对：正常参数行为未改变，错误在各入口一致，受保护资源仍拒绝，执行建议不越权，诊断完整性和展示预算可信，Effect 副作用幂等，恢复计数不重复。已有正常安全拒绝不作为需要减少的错误率。Windows 无法运行的符号链接/真实 Linux 路径用例单列待对应环境验收；不必为纯规则开发先租服务器，也不运行付费评测。

## 6. Blockers

None。关键契约、空路径拒绝策略、版本启用、诊断持久化、恢复计数和安全边界已确定，可从 TR-01 开始。跨平台真实环境验收及 P3-06 收益对照是后续执行条件，不阻止本地实施。P3-05 的测试分类和 P3-04 的索引生命周期不在本模块内提前实现。
