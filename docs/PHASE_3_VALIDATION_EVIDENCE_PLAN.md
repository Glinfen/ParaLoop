# P3-05：测试环境与验证结论开发方案

日期：2026-10-12；收尾复核：2026-10-13。状态：**P3-05 工程收尾完成，VAL-FIX-01/02 已修复并通过复核，可进入 P3-06 准备**。对应[第三阶段模块计划](PHASE_3_DEVELOPMENT_PLAN.md)的 P3-05；实现及修复已提交为 `1f0cd99`。工作区未提交的 uncompressed 实验改动不作为本方案依赖。限定范围 Linux 验收、修复与复核证据分别见第 8、9 节，不据此宣称任务解决率提高。

## 1. Goal

让 PatchLoop 准确说明：**运行了什么命令、命令如何结束、结果来源在哪里、此后是否已知有修改、还有哪些未验证范围。** 复用已有测试工具、Sandbox、结果事务、状态投影和独立评分，以少量适配代码完成验证闭环。

本轮不建立 CI 平台、完整工作区证明系统、自动依赖修复 Agent、测试影响图或模型裁判；不改压缩、Jedi 和搜索策略。工程完成不要求提高解题率，也不要求先解决所有测试选择与错误归因问题。本文只授权方案范围，不授权服务器、真实模型或 benchmark 执行。

**能力边界调整：** 原方案拟证明“测试结果适用于最终完整代码树”，需要额外扫描器、环境指纹和严格报告链。本轮改为记录被测任务/工作区身份、已知变更顺序及最终补丁，明确未知范围；`no_observed_changes` 只表示没有观测到后续变化，不能解释为已经证明最终补丁正确。

## 2. Design

### 2.1 调研结论与复用方式

调研日期为 2026-10-12。源码结论仅覆盖下列实际检查的执行路径；产品文档只用于引用其公开工作流，不推断未公开内部实现。

| 来源 | 确认的设计 | 本方案采用方式 |
| --- | --- | --- |
| [Aider 测试文档](https://aider.chat/docs/usage/lint-test.html)、[cmd_test 源码](https://github.com/Aider-AI/aider/blob/main/aider/commands.py)、[编辑后自动测试调用](https://github.com/Aider-AI/aider/blob/main/aider/coders/base_coder.py) | 支持项目指定测试命令；读取命令输出与退出结果；启用 auto-test 时在编辑后运行测试，并可将错误送回修复流程 | 配置少量明确的公开命令，反馈实际结果；保留 PatchLoop 原有重试/预算规则，不增加另一套自动修复循环 |
| [mini-swe-agent Docker 执行器](https://github.com/SWE-agent/mini-swe-agent/blob/04d809ceab9df28f9adaed044884180159172930/src/minisweagent/environments/docker.py) | 执行器返回 output、returncode 和异常信息；环境由容器配置管理 | 扩展现有 Sandbox 结果的展示，不为测试再建执行器；环境未知项保持未知 |
| [DeepSeek Harness Bash 结果呈现](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/packages/shell/tool-bash/src/render.ts) | 分别呈现输出、非零退出、超时/停止、沙箱拒绝；输出裁剪时提供可用的完整日志位置 | 补齐 termination/OOM、截断标记和已有日志引用；不从一段错误文本直接推断根因。保留 PatchLoop 的 ErrorKind 兼容语义 |
| [Claude Code 官方验证建议](https://code.claude.com/docs/en/best-practices) | 给 Agent 可执行的测试、构建等检查以及可读的结果信号 | 提供明确命令与范围，避免用“任务完成”代替实际检查 |
| [Codex 官方最佳实践](https://learn.chatgpt.com/guides/best-practices) | 项目指令记录构建/测试命令；运行相关检查并审查 diff | 复用公开项目说明、已有测试与 diff 审查；不在 P3-05 新建项目指令加载系统 |
| [SWE-bench 官方 harness](https://www.swebench.com/SWE-bench/reference/harness/) | 复用容器环境，应用补丁、执行测试并独立评分 | 保留现有官方 grader 与镜像隔离，不另造评分器或通用依赖解析器 |

本地源码检查分别基于上表 mini-swe-agent、DeepSeek Harness 固定提交；Aider 为调研当日 main。这里主要复用**设计和已有依赖能力**，不直接引入完整 Agent 框架，不增加包依赖。

| 原方案内容 | 修订决定及原因 |
| --- | --- |
| 强制注入 JUnit XML、解析/归档、无 XML 不允许验证成功 | 本轮删除。首先报告命令成功及其范围，不自动宣称断言数量/覆盖充分；需要精确计数时再接 pytest 内置报告，不实现自定义结果解析器 |
| 全仓库 manifest、非 Git 扫描器、多次内容 hash 与环境 probe | 本轮删除。复用现有任务/工作区元数据、写入记录、恢复边界；无法证明一致时明确 unknown，不维护新的文件监控与依赖快照系统 |
| 新 VerificationRecordV1、verification_policy/scoped_v1 和额外回执槽位 | 删除平行契约与策略开关；扩展已有 ValidationRecord，随 ToolResult 事务持久化，再投影到已有 VerificationEvidenceV1 |
| 所有实例必须匹配公开 profile 注册表并且 smoke 全通过 | 改为 runner 接受可选公开命令配置，记录 probe/collection/smoke 各自结果；缺配置不冒充 ready，也不新增全局硬门禁。缺陷修复任务的基线测试失败不应被当作环境必然不可用 |
| 基于路径猜测共享 fixture 影响并自动要求回归 | 改为展示已有 changed_files/diff、提示核对相关回归；用共享 fixture 案例验收报告语义，不建设影响分析引擎 |

仍需自己写的部分是 PatchLoop 集成：命令事实的持久化、诊断与测试分离、已知修改后的失效提醒，以及报告与官方结果的并列展示。这些依赖本项目已有 Effect/恢复/上下文接口，不能直接安装某个库替代。

### 2.2 现有实现与缺口

| 入口 | 现有行为 | 本轮补齐 |
| --- | --- | --- |
| `tools/execute.py::RunTestsTool / RunCommandTool` | pytest/unittest 白名单、超时、有界输出；非零退出多归为 TEST_FAILURE | 保存默认/归一化后命令；区别探测、收集、测试、诊断；补 OOM/终止事实；兼容 py.test 别名 |
| `sandbox.py::SandboxResult` 与 managed command | 退出码、截断、OOM、受管身份和清理 | 透传已有可信字段；不可得的环境版本和进程身份不伪造 |
| `domain.py::ValidationRecord`；Runtime `_build_report` | 收集 passed、exit_code、日志尾部；passed 实际是工具成功且 exit=0 | 在既有记录添加来源与执行语义；git status 不再算测试证据 |
| `VerificationEvidenceV1`、`VerificationProjectionV1`、`project_execution_state` | 已有证据结构与写后 needs_recheck | 复用结构；填充执行分类，避免诊断覆盖旧测试状态；明确顺序证据的局限 |
| SQLite `commit_tool_result / commit_effect`、Raw History | 结果原子提交、冲突校验及有界日志回读 | 验证字段随已有结果提交；没有归档能力时使用结果引用，不制造 history 引用 |
| `benchmarks/run_swebench.py` | 镜像/锁定 pytest wheels、pytest --version、官方 gold/noop 就绪检查 | 分别报告公开命令可运行情况与官方就绪；只按明确配置增加公开检查 |
| `evaluation/evidence.py`、独立 coding/SWE-bench grader | Runtime 完成与题目解决分开，但验证分类多为 not_classified | 消费同一份验证事实；保留旧数据未知与独立评分 |

历史风险见[首次真实评测](SWEBENCH_FIRST_BASELINE_RESULTS.md)。共享 fixture 局部修改与测试结论失真需要回归，但不推导为所有 fixture 修改都有错。

### 2.3 统一语义

本轮不提供“全部测试通过”的自动结论。以下维度分开记录：

- `command_kind=test|collection|probe|diagnostic|unknown`：命令打算做什么。
- `termination=exited|timeout|cancelled|oom|backend_error|not_started|unknown`：进程/执行实际如何结束；OOM 等终止事实优先于 exit=0。
- `command_outcome=succeeded|failed|not_run|unknown`：该命令的执行结果。成功不代表问题已经修复。
- `reason_code`：有界机器分类，例如 no_tests、usage_error、runner_error、interrupted_or_collection_error、nonzero_exit；没有可信结构证据时不细分“代码错误/环境错误”。
- `freshness=no_observed_changes|needs_recheck|unknown`：派生的当前适用性，仅描述已知变更顺序，不持久化覆盖历史事实。
- `coverage=not_assessed`、`task_correctness=not_assessed`：公开命令汇总不代替覆盖评估或独立评分。

pytest 使用[公开退出码约定](https://docs.pytest.org/en/stable/reference/exit-codes.html)：常见 0～5 保留原值及语义；exit=2 不一概判定用户取消，因为收集错误也可能使用该退出码。新增或插件自定义退出码只保留 nonzero_exit，不猜原因。`--version`/`--help` 与 `--collect-only`/`--co` 即使返回 0，也分别只是探测/收集成功。普通 pytest/unittest exit=0 记录“该命令成功”，测试计数与 assertion_status 保持未核实；全 skipped、被插件改写行为或输出裁剪均不能据此升级为“所有断言通过”。不解析 stdout 正则来构造可信计数。

## 3. Implementation Tasks

### TASK-VAL-01：扩展现有验证记录，统一分类入口

**Goal**：同一次命令只有一份程序生成的验证事实，工具展示和最终报告共用。

**Files / Symbols**：`domain.py::ValidationRecord / ToolResult / TaskReport`；`tools/execute.py`；`tools/gateway.py::_finish`；`tools/base.py::ToolContext.diagnostics`；必要时新增小型 `verification.py` 放纯分类/投影函数，不新增第二种事实模型。

**Changes**：

1. 扩展 ValidationRecord 的可选字段：`schema_version`、`call_id`、`requested_command`、`effective_command`、command_kind、termination、command_outcome、reason_code、workspace_ref、environment_ref、output_ref、output_truncated。命令为 argv，不拼接 shell 字符串；命令仍受既有输入/路径校验，归档前沿用脱敏。`passed/error_kind/exit_code/details` 保留兼容含义；details 沿用 5,000 字符上限，reason_code 使用固定枚举。
2. `ToolResult.validation: ValidationRecord | None` 默认为 None 且不序列化；不是新数据库、第二个事件流或新的 verification policy。schema_version 只标识新事实格式，不改变 TaskExecutionConfig。旧记录缺字段时可读，保持 legacy_unknown；未知未来 schema 不参与成功/适用性判定。
3. 工具把执行元数据暂存于现有 diagnostics 的保留键；Gateway `_finish` 在清空 diagnostics、加入 history 和发事件前构造 validation。不能只存 diagnostics 而不进入 ToolResult；每次调用现有重置逻辑继续有效。预检拒绝/参数错误等未启动分支也可记录 not_started，不能继承上一调用数据。
4. 默认命令从 RunTestsInput 校验后的值取，不能仅看原始 arguments；保留请求命令与交给 Sandbox 的归一化命令。effective_command 明确指 Sandbox 入口 argv，不冒充容器内最终解释器路径。
5. 分类器只消费真实执行元数据、命令模式和退出码，不消费 TODO、模型总结或未经结构确认的日志猜测。保持原有 ToolResult.success/ErrorKind，不顺带重构 P3-03。

**Tests / Done When**：旧序列化兼容；默认命令、四种模式、退出码及终止优先级正确；git status 成功不形成测试成功；上次调用的元数据不泄漏；未知版本/旧记录不自动升级。

### TASK-VAL-02：补齐工具执行反馈，复用已有环境信息

**Goal**：让模型和报告看见实际发生的执行结果，不改变项目原测试命令的行为。

**Files / Symbols**：`tools/execute.py::RunTestsTool / RunCommandTool / _record_history_capture / _record_timeout_capture`；`sandbox.py::SandboxResult`；`tools/gateway.py` 错误收口。

**Changes**：

1. 正常、非零退出、超时、取消、OOM 和启动失败均进入 VAL-01 记录。缺乏可区分的 Sandbox 异常事实时标 unknown/backend_error，不从错误消息反推 OOM/缺依赖。未执行时无退出码；空输出是合法输出，不当作成功或失败原因。
2. 保留原有工具输出字段；新结果添加有界 `validation` 摘要，控制在 1,024 字符以内，完整 argv/事实仍在 ToolResult.validation。复用既有输出裁剪和日志引用；超限只缩短展示，不删除持久化事实，不因此重跑测试。
3. `py.test`/`py.test.exe` 只增加为 pytest 入口别名，仍归一到原 Python `-m pytest`，不放宽任意 shell/路径规则。仓库内脚本调用 py.test 或历史依赖 API 不兼容并不能靠该别名修复，仍须公开环境适配。
4. 不注入 JUnit 参数、不改 pytest.ini/addopts、不禁止用户已有 JUnit 配置；本轮不解析该报告。unittest 同样按命令结果记录，不额外要求报告插件。
5. 环境来源限已有 Sandbox backend、工作目录/挂载配置、任务工作区/基线身份，以及已能取得的实际镜像 ID和受管执行 ID。optional 字段可作为 ValidationRecord 的有界环境说明。版本未探测就 unknown；不执行新的 Python -c probe，不把宿主 sys.executable 当作 Docker Python。镜像 tag 不能标记为不可变 ID。

**Tests / Done When**：复用 test_tools.py 的命令校验；少量本地 pytest fixture 覆盖普通成功/失败、collection error、空集合、全 skipped、probe/collect-only。FakeSandbox 覆盖异常/OOM/空输出/截断和容器环境映射；命令不会被附加 XML 参数；不因证据字段缺失重复执行。

Depends on：VAL-01。

### TASK-VAL-03：持久化与恢复，不另建验证账本

**Goal**：已执行、已提交的检查可以追溯和重放，恢复不重复运行。

**Files / Symbols**：`persistence.py::commit_tool_result / commit_effect`；Runtime `_commit_claimed_effect`、恢复与工具观察；`context/history.py` 现有归档接口。

**Changes**：

1. ToolResult.validation 随原结果 JSON 在原事务中提交；同一 call_id 冲突沿用现有检查。无需独立表和迁移旧事实，不在报告阶段重新读取仓库来补造历史环境。
2. 日志已有 Raw History 时使用真实归档引用；未启用归档或配额不足时，使用 `tool-result:<call_id>` 结果引用并注明只保存有界输出。不能为了 P3-05 强制切 layered 或给所有旧任务注册 read_history；也不能展示一个实际不存在的 history ID。
3. 执行后未提交的崩溃继续进入现有 Effect unknown/reconciliation；不得把“没有新验证记录”解释成未执行并自动重跑。提交后未呈现的崩溃从原结果恢复。
4. 已冻结的请求、旧消息、Effect 配置身份和原始结果不重写。新事实按 schema_version 呈现；旧 ToolResult 无 validation 时保持旧消息格式与未知分类。仅报告层可以添加“旧记录信息不足”说明。若旧 pending 请求涉及工具定义变化，遵循已有兼容检查，不绕过身份不匹配。

**Tests / Done When**：扩展现有 checkpoint/effect 恢复用例，验证提交前/后中断语义、原结果一致重放、旧任务可读、引用真实存在和日志不完整标记。只验证本次新增字段影响的路径。

Depends on：VAL-01、VAL-02。

### TASK-VAL-04：复用状态栏，实现保守的修改后提醒

**Goal**：诊断命令和后续代码修改不会使旧测试结果被误当作当前成功。

**Files / Symbols**：`context/presentation.py::VerificationEvidenceV1 / project_execution_state`；`context/models.py::VerificationProjectionV1`；Runtime `_layered_tool_observation / _build_report` 及现有工具观察呈现；`evaluation/evidence.py`。

**Changes**：

1. VerificationEvidenceV1 由 ValidationRecord 映射，不再独立解析一套命令/结论。原 observed_code_revision 若使用 FileChangeTracker diff，标明只是 tracked_changes 范围；不能宣称完整仓库指纹。没有可用版本证据时留空，工作区/基线引用只用于定位来源。
2. 只有 `command_kind=test` 更新测试观察，probe/collection/diagnostic 各自保留执行结果，不能覆盖测试状态。已有 not_run/observed/needs_recheck 保留；附加 freshness 和来源限制。没有测试证据显示 not_run，不把诊断 exit=0 作为通过。
3. 在同一次连续运行中，测试之后有成功写入即 needs_recheck；已知部分写入或工作区 reconciliation 报告外部变化也必须失效。写后还原仍保守要求重测，不用局部 diff 相等洗掉失效。缺证据的失败写入按 unknown 处理，不能假定完全未改。
4. 恢复后，恢复前测试对当前工作区的 freshness 为 unknown，除非已有证据明确要求 needs_recheck；不额外扫描全部文件。已知环境/工作区切换同样失效。新测试更新其自身命令范围；旧范围仍分别保留，未知结果不能清除其它范围的失败/失效。
5. 没观察到后续写入时显示 no_observed_changes，并固定注明“未校验测试自身写入、外部并发修改及完整依赖状态”。不提供 current/passed 的全树证明。测试自身可能修改文件是此轻量方案的已知边界，不伪称已经检测。
6. layered 使用现有状态投影；默认 harness 在新测试响应及发生写后失效的现有工具观察中展示简短提示，不增加独立提醒队列/循环。恢复时下一次正常观察注明旧证据未知；无模型续跑时最终报告仍显示未知。遵守现有展示开关、有界预算和 append-only，不修改历史前缀。
7. 报告列出不同命令范围的最新结果及历史引用，不生成全局 all_passed。相同归一化 argv、cwd 与已知环境的后续结果可以作为该命令最新观察；环境未知则保留分别列出。命令相同也不宣称执行了相同数量的用例，范围包含关系不自动推断。

**Tests / Done When**：FakeProvider/状态单测覆盖“测试成功→修改→结束”“成功→git status”“只探测/收集”“恢复后未重测”“不同范围成功与失败并存”。harness/layered 各测一次呈现路径；输出明确命令成功而非最终补丁通过；不引入文件扫描器。

Depends on：VAL-03。

### TASK-VAL-05：复用项目命令与既有镜像，补公开预检结果

**Goal**：把公开测试环境的实际可运行情况与官方评分环境分别记录。

**Files / Symbols**：`benchmarks/run_swebench.py::prepare_agent_image / main / run_agent / grade`；`evaluation/swebench.py`；现有锁定 wheels 与配置归档。

**Changes**：

1. 给 runner 增加可选 `--public-checks <json>`。这是本次运行的命令配置，不建设长期 profile 注册表。格式为 schema_version=1、entries 数组，每项包含 instance_id、repo、base_commit、source_paths，以及可选 collection/smoke 对象（各含 argv 数组和 timeout_seconds，上限 300）。每个实例至多一项，collection/smoke 至少配置一个，拒绝重复实例与未知字段。来源只取对应 base checkout 的公开 README/CONTRIBUTING/CI/测试；不自动抓取或执行仓库说明中的任意命令。
2. 加载时确认 instance/repo/base_commit 与锁定实例一致；命令走现有 RunTestsTool 参数归一和安全校验，再由同一 Agent Sandbox 执行。collection 必须为收集模式、smoke 必须为测试模式；不引入任意 shell。配置内容/hash、公开来源说明与实际镜像信息存入本次 configuration.json；可恢复运行必须匹配原配置。没有真实 checkout 时不猜路径，只提供自包含测试 fixture 配置。
3. 保留原 probe 与官方 readiness 门禁。没有 public-checks 时记 `public_checks=not_configured`，不得写已验证公开测试可运行，但不新增阻止 Agent 的硬门禁。有配置时，在既有 environment-check/运行前准备阶段执行指定检查并记录；只在同一批次身份匹配时复用结果。新增或变更补丁不复用旧 smoke 结论作为补丁验证。
4. 各检查分别呈现 exit/termination/output。smoke exit=1 记 baseline_check_failed，不能自动判环境阻塞，也不要求选一个更容易通过的题；集合错误等无法确定根因时记 unknown/collection_failed。仅已有结构化启动/依赖预检证明的问题归 environment_blocked。probe 成功只能声称运行器能启动；probe/collection/smoke 均成功才记 declared_checks_succeeded，仍不表示所有环境/测试已覆盖。
5. 已配置命令的启动失败、timeout/OOM、收集失败、无用例、runner/usage error 在模型调用前停止并展示原因；smoke 普通 exit=1 保留基线失败继续，原因未确认时标明限制。此门禁检查“指定验证是否可执行”，不检查“缺陷修复前必须全通过”。对未知非零码保守停止。无配置路径不被本条隐式升级为 ready。
6. 继续复用已固定镜像、离线 wheels 和独立 grader；需要历史依赖适配时只针对公开复现的具体问题修现有 tooling，记录原因/版本/命令，不开发自动依赖解析器。禁止用 gold/test_patch/FAIL_TO_PASS 选择公开检查。官方控制与公开检查的记录分区，隐藏信息不送 Agent。

**Tests / Done When**：mock Docker/模型入口和合成公开仓库覆盖无配置、配置身份错误、pytest 可启动但无法收集、基线 exit=1 继续、超时/启动失败在模型前停止、隐藏资料隔离。原官方门禁保持；不进行真实模型调用或未授权真实仓库适配。

Depends on：VAL-02；可与 VAL-03/04 分别实施。

### TASK-VAL-06：关联最终补丁与独立评分，完成回归报告

**Goal**：交付能直接审查的验证摘要，不创造新的成功率指标。

**Files / Symbols**：Runtime TaskReport；`evaluation/evidence.py`；`evaluation/swebench.py::export_patch`；`benchmarks/run_swebench.py`、`benchmarks/working_result_report.py`；README 与本文交付段。

**Changes**：

1. TaskReport 增加可选 verification_summary：各命令最新观察、freshness、来源引用与 coverage/task_correctness 限制；默认不序列化缺失值。旧 validations.passed 仍只表示命令当时成功，展示层不据此生成“最终补丁已验证”。
2. 在已有最终导出点记录实际 patch_sha256、任务/工作区/基线引用及验证 call_id。patch hash 是提交产物身份，**不是**被测完整代码树指纹，不能据此升级 freshness。`export_patch` 有暂存行为，不能拿来作为每次测试前的只读采样工具。
3. 官方 grading 保持独立字段；公开失败/未知不删除补丁、不改写官方结果。复用 runner 既有运行隔离，给官方评分产物关联本次 patch hash；更换补丁必须使用新评测 run 身份或明确拒绝复用旧结果，不凭同一个 instance_id 继承评分。SWE-bench 的[结果缓存说明](https://www.swebench.com/SWE-bench/reference/harness/#result-caching)说明 run_id/instance 缓存不根据 patch 内容自动失效。
4. changed_files/diff 已经是审查入口；报告固定提醒“如修改了测试或共享数据，请核对相关回归；命令结果只描述执行时使用的测试”，由审查者结合 diff 判断。程序不新增路径评分器，不自动认定任意目录为共享 fixture，也不推断完整影响。是否充分验证问题仍由任务审查与独立评分判断。
5. 自包含“两测试共享 fixture”用例展示局部成功与另一范围失败同时存在，不能合成全绿；用确定性补丁与 FakeProvider，不复制官方隐藏测试、不要求真实模型推理正确。
6. 交付说明记录真实支持范围、未检查环境、旧任务兼容、外部/测试自修改盲区及未执行的 Linux 验收；不将未提交的无关实验代码纳入本模块。

**Tests / Done When**：覆盖 Runtime completed 但无测试、公开命令成功但官方失败、修改后未重测、部分范围失败、旧评分不可套新 patch。旧评测结果仍可读，不反向改判。

Depends on：VAL-04、VAL-05。

## 4. Execution Order

VAL-01 → VAL-02 → VAL-03/VAL-05；VAL-03 → VAL-04；VAL-04 + VAL-05 → VAL-06。先完成离线命令反馈与恢复，再做已明确范围的环境验收。开发阶段不需要重新调研 Agent 架构，也不等待大型 benchmark。

## 5. Final Verification

按新增行为选择用例；不重跑无关 Jedi、压缩和旧实验。新增一个纯分类测试文件 `tests/unit/test_verification.py`、一个流程文件 `tests/integration/test_verification_runtime.py` 即可；按需扩展 `test_tools.py`、`test_context_presentation.py`、`test_swebench.py` 与现有 checkpoint/effect 用例，避免围绕删除的机制写测试。

新文件落地后的入口：

```bash
uv run --frozen pytest tests/unit/test_verification.py tests/integration/test_verification_runtime.py
```

现有文件使用明确 node id 或 `-k` 选择直接受影响用例，交付报告写实际命令与结果。重点验证六类行为：命令模式/终止语义、别名与边界、原子恢复、修改后失效、公开预检、报告与官方评分分离。相关测试通过后停止，全量交给 CI，`full_evaluation` 不默认运行。

Linux Docker 限定验收已于 2026-10-13 完成，见第 8 节：覆盖明确公开命令配置的预检，以及容器内结果/超时/写后提醒闭环；没有重新运行完整 benchmark。离线 FakeSandbox 通过不能写 Docker 已验收，真实模型不是本模块确定性工程验收的必要条件。

## 6. Blockers / 交付边界

**离线实现：None。** 已有执行、事务、日志和状态结构足够支撑该范围，不需要新增 Agent 框架或额外包。

**真实环境验收条件：** 对应公开 checkout、镜像和可用 Linux Docker。没有这些条件只影响该仓库的可运行声明；配置缺失记录 not_configured，不冒充已验收。

本次离线交付见第 7 节；限定范围 Linux Docker 真实验收见第 8 节。该范围的通过结果保留，不扩展为所有上游仓库或 SWE-bench 镜像均已验收的声明。第 9 节两项组合缺陷已修复并通过复核，P3-05 工程范围完成；旧记录兼容限制及 Linux 证据的版本边界继续保留。精确 JUnit 计数、全树内容绑定、自动影响分析不是后续必做项，只有出现具体需求再单独立项。


## 7. 交付记录（2026-10-12）

### 实现

TASK-VAL-01～06 的离线实现已落地。复用现有 Sandbox、Gateway、ToolResult JSON 事务、
Raw History、状态投影和官方 grader；没有新增依赖、Agent 框架、验证数据库或文件扫描器。

- `ValidationRecord` 为唯一命令事实；`ToolResult.validation` 缺失时不序列化。
  默认/归一化 argv、命令分类、退出码、终止优先级、脱敏输出及来源随原结果保存。
  旧记录保持 legacy_unknown；未来 schema 的字段保留，但不参与成功与适用性判断。
- 复用 pytest 退出码与 Sandbox 结构化事实，不从日志推断根因或断言数量。
  支持 py.test/py.test.exe；保留原 ErrorKind、纯文本错误和执行安全边界。
  实际可用的镜像 ID、受管命令/执行 ID 随结果传递；镜像 tag 不冒充不可变 ID。
- 已提交结果随 checkpoint/Effect 原路径恢复，不重复执行。报告查询真实可读的 Raw History，
  无归档/不可读时保留 tool-result 引用并标明 bounded_output；不改写历史事实或消息。
- 只有测试命令更新测试状态。连续运行的写入、已有 ownership ledger 观测变化或已知工作区切换
  使旧结果需要复测；没有副作用证据的失败写入保持 unknown。ledger 只读取现成记录，不触发扫描。
  恢复前的测试在恢复后为 unknown，已有 needs_recheck 不降级。
- 各范围结果并列。仅已知不可变镜像身份下相同 argv/cwd/环境的后续观察可替换同范围旧观察；
  环境信息不足时分别保留。harness 提供有界提示，layered 复用状态栏，不产生 all_passed。
- `--public-checks` 严格校验字段、实例身份、命令模式、来源和超时。
  `prepare_workspace` 已核验上游基线树并重建 Git，因此来源从导出 checkout 的 HEAD 读取，
  归档来源 hash 和声明的上游 base_commit；不要求已被移除的上游 commit 对象仍存在。
  probe、collection、smoke 分开报告；基线 exit=1 可以继续，其余不可执行情况在模型前停止。
- 配置/hash、来源和 Agent 镜像随运行保存。最终导出记录 patch_sha256、任务/工作区/基线及验证 call_id；
  grader 产物记录自己的 run ID 与 patch hash。已有目录拒绝再次评分，官方结果不由公开命令改判。

### 离线回归

新增 `tests/unit/test_verification.py` 和 `tests/integration/test_verification_runtime.py`，
合计 54 个参数化用例已分批通过。覆盖普通成功/失败、收集错误、空集合、全 skipped、
probe/collection、取消/OOM/超时、空输出、截断、默认值/别名、安全拒绝、未知版本、
事务回滚/冲突、恢复不重跑、修改后失效、不同范围失败并存、日志引用回退、公开配置、
公开来源及模型前零调用门禁。共享 fixture 用例运行真实本地 pytest，Provider 使用 FakeProvider。

实际执行的主要入口：

```bash
uv run --frozen pytest tests/unit/test_verification.py tests/integration/test_verification_runtime.py tests/unit/test_swebench.py::test_runner_reads_pinned_official_harness_report_layout -q --basetemp=.tmp-val-04 -p no:cacheprovider --tb=short
```

该批为 53 passed，1 项测试夹具因零价格被已有费用门禁提前拦截；修正夹具后，
该 node id 单独复测为 1 passed。随后新增的两项可读/不可读日志引用用例也已通过。
后续兼容性修改仅复测受影响用例，未重复运行全量。

既有直接回归包括 `test_tools.py`、`test_context_presentation.py`、`test_swebench.py`、
`test_failure_evidence.py`、`test_working_result_report.py`、`test_checkpoint_resume.py`、
`test_effect_recovery.py`，以及 calculator 修复流程和本地/模拟 Docker supervisor 的相关用例。
发现的纯文本输出兼容、UTF-8 读取及旧“verified passing tests”文案断言已修正并通过复测。
Windows 符号链接用例因宿主不支持跳过 1 项。默认临时目录权限异常通过工作区独立 basetemp 解决，
没有调整全局权限或删除旧临时目录。

所有本次修改文件的 Ruff 检查通过；`verification.py`、`public_checks.py`、`tools/execute.py`
的 mypy 定向检查通过。全量测试与 full_evaluation 未执行。

### 已验证环境与限制

截至 2026-10-12，实际验证为 Windows 本地 pytest、FakeSandbox、FakeProvider 和模拟 Docker supervisor，
当日未连接服务器、调用真实模型或运行 benchmark。2026-10-13 已补充 Linux Docker 真实闭环，见第 8 节。
未探测的解释器/依赖版本保持未知。输出可截断，断言数量、覆盖充分性与任务正确性不自动判断。
测试自修改、未进入已有 ledger 的外部并发修改及完整依赖状态仍是明确盲区。
patch hash 只标识导出产物，不能提升 freshness。工作区原有 uncompressed 等实验改动保留，
不作为本模块的实现或验收依赖。

## 8. Linux Docker 真实环境验收（2026-10-13）

**结论：限定范围验收通过，10/10 项通过。** 用户授权后在 `lab-pc` 实际运行 Docker，
北京时间 2026-10-13 09:35:53 至 09:36:40，耗时约 48 秒。真实模型调用为 0，benchmark 执行为 0。
本次使用自包含公开 Git 测试夹具，不读取隐藏测试或 gold patch；结果不代表上游 SWE-bench 仓库及其镜像均可运行。

### 环境与复用

- Linux 内核 `6.8.0-142-generic`、x86_64、glibc 2.39；Docker `29.1.3`。
- 复用服务器现有镜像 `patchloop-sandbox:py313`，执行时固定不可变镜像 ID：
  `sha256:564f1ce670ec07cc5e635a942f733f731ac9bc3a61d64e702794ad4a3303caf3`。
- 复用 `/home/glinfen/patchloop-closeout-20261012/.venv/bin/python`（Python 3.12.3），没有安装或升级依赖。
  宿主及容器探测所得 pytest 均为 9.1.1。
- 沿用现有 `DockerSandbox`、`run_public_checks`、Runtime、状态恢复和 FakeProvider 夹具，
  新增[可重复执行的验收脚本](../tests/acceptance/run_validation_docker.py)，未新增 Agent 框架或执行器。
- 沙箱网络关闭，CPU 1、内存 512 MiB、PID 上限 128、tmpfs 64 MiB。
  共登记 24 次容器执行（含沙箱预检）；清理后本次受管容器剩余 0。
- 独立目录 `/home/glinfen/patchloop-validation-20261013` 保存输入和输出；未传输 `.env` 或凭据。
  源码快照包含工作区当时的未提交内容，逐文件校验 152 个文件，不能只用 Git HEAD 代替被测版本。

### 实际用例

| 用例 | 实际结果 |
| --- | --- |
| 明确配置的公开预检 | probe、collection、smoke 成功，`declared_checks_succeeded` |
| pytest 成功 | exit 0，`command_succeeded` |
| pytest 断言失败 | exit 1，`nonzero_exit` |
| pytest 收集错误 | exit 2，`interrupted_or_collection_error` |
| pytest 无测试 | exit 5，`no_tests` |
| 全 skipped | exit 0，仅记录命令成功，不升级为断言通过或覆盖充分 |
| 超时且已有输出 | 2 秒超时，无退出码，保留 `timeout-marker` 输出 |
| harness_v1 测试后写入 | 实际 Docker 测试后写文件，状态变为 `needs_recheck`，模型观察可见 |
| layered_v1 测试后写入 | 状态变为 `needs_recheck`，历史引用可读，持久化验证事实一致 |
| 已提交结果恢复 | 恢复后 Docker 测试执行次数仍为 1；历史结果不变，freshness 为 `unknown` |

实际执行命令如下；再次运行时须使用新的输出目录：

```bash
cd /home/glinfen/patchloop-validation-20261013
PYTHONPATH=src:. /home/glinfen/patchloop-closeout-20261012/.venv/bin/python \
  tests/acceptance/run_validation_docker.py --output acceptance > acceptance.log 2>&1
```

脚本 Ruff 检查通过。取消/OOM 等其他分支沿用第 7 节离线回归结果，本次不声明做过真实资源耗尽试验。
没有运行全量 pytest、官方 grader、完整 benchmark 或真实模型。

### 证据归档

- [结构化报告](../benchmarks/results/validation_linux_20261013/report.json)：逐项结果、镜像身份、时间与清理事实。
- [公开命令配置](../benchmarks/results/validation_linux_20261013/public-checks.json)及[公开预检结果](../benchmarks/results/validation_linux_20261013/public-preflight.json)。
- [源码快照清单](../benchmarks/results/validation_linux_20261013/source-manifest.json)：被测源码逐文件 SHA-256；源码包 SHA-256 为
  `37cb0a3b71bd28fc592816333aece5be7e0ac9b4df6243cfd6ec541642876031`。
- [完整执行证据包](../benchmarks/results/validation_linux_20261013/acceptance-evidence.tar.gz)：包含夹具、Runtime 状态数据库、trace、报告及执行日志；
  SHA-256 为 `65f943f022e402c29729d2a6c13a8bae4c80fd5b7fe3692329dc492627038dd0`，下载后已核对。
- [产物校验清单](../benchmarks/results/validation_linux_20261013/artifact-manifest.json)、[执行日志](../benchmarks/results/validation_linux_20261013/acceptance.log)及[受管执行身份](../benchmarks/results/validation_linux_20261013/managed-identities.json)。

命令成功仍仅描述当时执行的范围。此次验收不改变第 7 节关于外部并发修改、测试自修改、全树内容绑定、
覆盖充分性和独立官方评分的边界。

## 9. 交付审查与修复任务（2026-10-13）

**审查结论：主体实现符合简化方案；两项组合缺陷已确定性复现，并完成修复与离线回归（见本节收尾记录）。** 本节补充第 7、8 节未覆盖的边界，不撤销原有通过结果，也不把默认 harness 压缩策略判为失败。压缩恢复缺陷的实际复现配置为 `layered_v1 + tiered_summary_v1`。

审查证据：

- 本地重新运行 `tests/unit/test_verification.py`、`tests/integration/test_verification_runtime.py`，**54 passed**。实际命令如下；沙箱内 Python 查询被拒绝后，通过权限机制在沙箱外执行，无模型或服务器调用。
- 首次审查时对照 Linux 归档 source-manifest，152 个源码文件与当时修复前工作区一致；证据包 SHA-256 与第 8 节一致。该检查确认原被测版本对应关系，不补充新的 Linux 场景覆盖，也不表示归档源码与后续修复版本相同。
- 首次审查在现有 FakeProvider、CountingSandbox 和 tiered fixture 上临时补入“先测试，再压缩发布前中断”的组合复现；同时校验状态栏引用与 `ReadHistoryInput`。修复前结果见下文；这些复现已转为永久回归用例，结果见本节交付与复核记录。

```bash
uv run --frozen pytest tests/unit/test_verification.py tests/integration/test_verification_runtime.py -q --basetemp=.tmp-p305-review-20261013 -p no:cacheprovider --tb=short
```

### TASK-VAL-FIX-01：隔离恢复展示变化与压缩一致性校验

**Goal**：恢复时对旧验证结果显示 unknown，同时让没有事实变化的冻结压缩操作正常完成；真实状态变化仍必须阻止发布。

**复现与原因**：

1. 复用 `tests/support/tiered_fixtures.py::setup_runtime`，注册 RunTestsTool 和 CountingSandbox，在首次读取大文件的工具组前插入 `run_tests`，使历史中存在成功验证记录。
2. 在 `_persist_checkpoint` 已保存 pending tiered intent 且其 phase 为 accepted 时注入中断。此时摘要已接受、尚未发布，工具和模型结果均已有持久化事实。
3. 不修改代码、计划、笔记或配置，使用同一 store/checkpoint 恢复。
4. 实际结果为 `status=running`、`runtime_condition=paused`，terminal_reason 为 `state_consistency`，报告详情为 `frozen compaction source/configuration/layout changed`；复现中模型请求仍为 3 次，恢复没有正常发布摘要。

`resume` 将已有 call_id 加入 restored_validation_call_ids，导致验证 freshness 从 no_observed_changes 变为 unknown。`project_execution_state` 的完整展示投影同时进入 snapshot_hash；恢复重建投影后，与冻结值不同。这个仅由恢复引起的展示变化被误判为事实变化。`_tiered_current_snapshot` 及发布前复核也使用同一路径。

**Files / Symbols**：`runtime.py::resume / _tiered_current_snapshot`、tiered intent 创建/恢复比较/发布前检查及 `_commit_framework_reduction`；`context/presentation.py::project_execution_state`；`verification.py::verification_summary`；`tests/integration/test_tiered_compaction_recovery.py`、`tests/integration/test_verification_runtime.py`。

**Changes**：

1. 抽取并复用同一个用于一致性检查的纯投影入口，冻结、恢复比较和发布前复核均调用它。该投影保留程序事实及已知写后失效，不纳入“本次恢复把旧结果降为 unknown”的展示修饰；也不纳入日志是否可读导致的引用展示差异。模型状态和最终报告仍使用当前展示投影，不能为了 hash 相等取消恢复后的 unknown。
2. 保留对源消息、原始验证结果/顺序、计划、笔记、已知工作区变化、配置、Provider 绑定和冻结布局的现有检查；不简单删除 snapshot_hash 比较，不把任何 mismatch 自动接受或改写成新的 hash。不能通过重跑测试、重新选档或重新生成摘要解决该问题。
3. pending intent 的冻结消息和已接受摘要不因恢复而重写；完成该 pending 操作后，在下一次正常状态发布中反映当前 freshness。检查 tiered 摘要和共享该投影的规则精简提交路径，防止只修一个比较点。
4. 兼容现有 checkpoint：优先保持现有结构，仅分离投影用途。若实现必须改变 hash 字段布局，应显式区分算法版本，并为旧 pending intent 保留原格式的验证路径；不能静默重算、清除既有 terminal_reason 或绕过真正的不一致。对无法安全验证的旧记录明确保留兼容性限制，不伪称成功恢复。

**Tests / Done When**：

- 将上述临时复现落入永久用例：恢复完成、epoch 只发布一次、已提交测试不重跑、已接受摘要不重发，冻结请求和使用量不重复记账。
- 恢复后的验证展示/报告仍为 unknown；若原来已 needs_recheck，不降级。既有无测试历史的恢复用例仍通过。
- 使用已有状态变化 fixture 补一个负例：冻结后实际修改笔记/计划或出现已知工作区变化仍被拒绝；证明修复没有关闭一致性保护。
- 对规则精简的同一校验入口按直接影响补一个恢复用例；不扩展成新的压缩策略实验。

### TASK-VAL-FIX-02：统一状态栏与报告的可读验证引用

**Goal**：layered 状态栏提供的可回读验证引用，能被现有 read_history 直接使用；没有可读归档时清楚展示限制。

**复现与原因**：成功测试的日志已在 Raw History 中归档，`project_execution_state` 却从纯 verification_summary 直接取 output_ref，给出 `tool-result:verify-before-compress`。该值被 `ReadHistoryInput` 的格式校验拒绝；对应 `history:` 加 `history_id(task_id, 'tool-result:verify-before-compress')` 的引用实际可读。Runtime `_verification_summary` 已为报告做可读性检查与转换，但状态投影没有共享该处理。

**Files / Symbols**：`runtime.py::_verification_summary / _layered_tool_observation` 及 ExecutionState 构建入口；`context/presentation.py::project_execution_state`；`context/models.py::VerificationProjectionV1`；`tools/history.py::ReadHistoryInput`；`tests/unit/test_context_presentation.py`、`tests/integration/test_verification_runtime.py`。

**Changes**：

1. 复用 Runtime 当前的任务内归档查询，将“程序事实汇总”和“引用可读性解析”分开；由 Runtime 提供已解析的引用映射给纯状态投影。报告、工具观察和状态栏共用解析结果，不增加第二套引用格式或持久化账本。
2. 状态栏 evidence_refs 只放当前任务可读、符合 read_history 输入契约的历史引用，最多 3 条。没有可读归档时不放伪造 history ID，也不把 tool-result ID 放入可回读引用列表；结果 ID 仍可在报告/审计中保留，并注明 bounded_output/归档不可用。缺引用不等于没有运行测试，不能改变命令事实或把状态改成 not_run。
3. 不放宽 ReadHistoryInput 的正则来接受无法读取的 tool-result ID；权限、任务隔离和配额边界保持。引用解析不修改 ToolResult.validation，不改变历史消息，日志后来不可读也不能被当作执行事实发生变化。
4. 与 FIX-01 对齐：可读引用属于呈现信息，不进入压缩事实身份；固定日志引用的可用性变化不应再次导致恢复指纹冲突。

**Tests / Done When**：

- 从实际 layered 状态栏取 evidence_refs，再调用 ReadHistoryTool，能读到对应调用的证据；不能只测试报告中的引用正确。
- 缺归档、配额耗尽/归档不可读时，引用列表中没有无效地址，仍保留命令结果和回读限制；复用现有可读/不可读归档 fixture。
- 保留一个跨任务引用拒绝用例，确认复用解析没有绕过隔离；报告和工具观察与状态栏的引用指向同一事实。

### 修复顺序与收尾门槛

FIX-01、FIX-02 已按上述顺序完成，并通过两个组合场景的回归与后续复核。P3-05 工程收尾门槛已满足，下一步进入 P3-06 准备；正式评测范围与执行授权另行确认。

只运行新增及直接受影响的 verification、context presentation、tiered recovery 用例。54 项和 Linux 10 项作为已有证据保留，不因补文档重新运行；若修复确实改变其中某条路径，再有针对性复测。此次无需重跑 Jedi、检索、真实模型、完整 benchmark 或整套 Linux 验收。本次修复没有服务器或模型依赖；以下记录实际修复与回归结果。

### 第 9 节修复交付记录

- FIX-01：新增纯 `project_execution_facts`，冻结、恢复比较、摘要发布前复核及规则精简提交均经
  `_tiered_current_snapshot` 使用同一事实投影。恢复产生的 unknown 与归档可读性只影响展示。
  源消息、配置、Provider 绑定、布局、笔记和已知工作区变化检查保留；没有改写冻结请求或已接受摘要。
- FIX-02：Runtime 复用 `_verification_summary` 的任务内归档查询，将已解析引用映射传入状态投影。
  状态栏只列出可读历史引用（最多 3 条）；归档不可用时列表为空并注明 bounded_output，命令事实保留。
  报告和工具观察继续使用同一解析入口；没有放宽 `ReadHistoryInput` 或改动历史验证记录。
- 新增永久组合回归：已验证的 accepted tiered intent 恢复后只发布一次，测试和摘要不重复执行，
  请求、布局、摘要与用量不重复记账；规则精简恢复只提交一次；已知工作区切换仍触发 state_consistency。
  实际状态栏引用经 Gateway 调用 ReadHistoryTool 可读，另一任务拒绝该引用；不可读归档保持 observed。
  另覆盖无归档的纯投影及恢复后 needs_recheck 不降级。

实际相关回归入口（均为离线 FakeProvider，没有模型、服务器或 benchmark 调用）：

```bash
uv run --frozen pytest tests/integration/test_tiered_compaction_recovery.py tests/integration/test_verification_runtime.py tests/unit/test_context_presentation.py -q --basetemp=.tmp-val-fix1 -p no:cacheprovider --tb=short
uv run --frozen pytest tests/integration/test_verification_runtime.py::test_report_uses_only_readable_archive_references tests/unit/test_context_presentation.py::test_verification_identity_is_stable_across_recovery_and_archive_availability -q --basetemp=.tmp-val-fix2 -p no:cacheprovider --tb=short
uv run --frozen pytest tests/integration/test_verification_runtime.py::test_report_uses_only_readable_archive_references -q --basetemp=.tmp-val-fix3 -p no:cacheprovider --tb=short
```

首批 37 passed，1 项回读测试因直接调用工具而被 Gateway 边界拒绝；改走 Gateway 后，进一步修正
跨任务测试的 ToolContext 绑定。新增纯投影用例及最终两项回读用例均通过，合计 39 个不同用例通过。
修复文件 Ruff 检查通过。

兼容边界：没有改变 checkpoint 字段或 hash 布局，事实投影保留原先未恢复时的 snapshot 表示，
包括仅用于身份比较的 tool-result ID；模型状态栏不会收到这些 ID。本次修复前、P3-05 未恢复状态下冻结的普通 pending intent 仍可按原格式核验。
若旧版本在恢复后以展示 unknown 再次冻结了 intent，或已持久化 state_consistency terminal_reason，
不自动改写 hash、不清除终止原因，也不宣称此类旧记录可以恢复；原有不一致检查继续生效。
第 8 节 Linux 10 项保留为修复前快照的真实证据；本次新增组合边界仅完成离线回归，不冒充新增 Linux 验收。


提交前额外检查：仅导出 Git 暂存区到 `.tmp-validation-commit-review`，排除原有 uncompressed、
context_pair_probe、framework_capture 等实验改动，设置 PYTHONPATH 指向该快照的 src，复用项目 venv 执行：

```bash
python -m pytest tests/unit/test_verification.py tests/integration/test_verification_runtime.py tests/integration/test_tiered_compaction_recovery.py tests/unit/test_context_presentation.py tests/e2e/test_calculator_repair.py tests/unit/test_swebench.py::test_runner_reads_pinned_official_harness_report_layout tests/unit/test_swebench.py::test_runner_uses_actual_runtime_and_persists_patch_without_gold -q --basetemp=.tmp-tests -p no:cacheprovider --tb=short
```

结果 **89 passed，107.73 秒**；暂存快照的全部相关 Python 文件 Ruff 检查通过。
该次复测用于确认拆分后的交付不依赖未提交实验代码。证据目录以 `.gitattributes` 禁止自动换行转换，
Git 暂存内容逐项 SHA-256 与 artifact-manifest 一致，原 Linux 证据包未改写。
FIX-01、FIX-02 均完成；旧记录兼容限制及 Linux 证据版本边界如上。

### 修复后复核与收尾（2026-10-13）

对照提交 `1f0cd99` 的修复实现和交付记录完成复核，未发现新的阻塞性问题。压缩事实投影与恢复展示分离，真实工作区变化仍阻止发布；状态栏引用可通过 read_history 回读，不可读归档和跨任务拒绝均有回归覆盖。

本次实际运行：

```bash
uv run --frozen pytest tests/integration/test_tiered_compaction_recovery.py tests/integration/test_verification_runtime.py tests/unit/test_context_presentation.py -q --basetemp=.tmp-p305-rereview-20261013 -p no:cacheprovider --tb=short
```

结果 **39 passed，92.22 秒**。该结果是对直接受影响路径的复核，不与此前 54 项、39 项或提交前 89 项相加为独立用例总数。归档 artifact-manifest 中 7 个文件的 SHA-256 全部吻合。本次没有连接服务器、调用真实模型、运行 benchmark 或重新执行 Linux 验收。

P3-05 可按已声明工程范围收尾并进入 P3-06 准备。此前已持久化终止原因的旧压缩记录不会自动修复；修复前 Linux 快照不代表修复后新增组合边界已经在 Linux 重测。上述限制保留，不妨碍当前离线工程收尾结论。
