# Phase 3 实施记录

对应原始方案：`PHASE_3_CONTEXT_CAPACITY_AND_EXECUTION_PLAN.md`。初次实施：2026-10-16；后续专项记录按日期保留。

## 编辑恢复、输出回查与失败反馈（2026-10-26）

已按[编辑恢复与反馈方案](PHASE_3_EDIT_RECOVERY_AND_FEEDBACK_PLAN.md)完成 TASK-01～07 的实现、离线验证与实验配置入口。三个能力独立、冻结且默认关闭：

| 能力 | 显式配置 | 行为 |
| --- | --- | --- |
| 输出回查 | `output_recovery_policy=history_hint_v1` | 限制新命令 schema 的展示请求为 1000～8000；在最终有界消息中提供真实可见长度、采集/历史状态及可执行分页参数 |
| 编辑观察与恢复 | `edit_recovery_policy=last_edit_v1` | 成功编辑附有界结构统计；`restore_file` 仅恢复最近一次已提交的受管理文本编辑，复用审批、Effect、原子写入及 ownership，恢复后验证需要重检 |
| 重复失败提醒 | `repair_feedback_policy=repeat_check_v1` | 同一检查自上次成功后的第 3 次正常退出失败提示一次，每任务最多两次；从已提交收据推导，无额外计数状态或硬门禁 |

三项要求 `bounded_evidence_v2` 和对应持久化能力；编辑恢复另需 `recovery_v1`，提醒另需 `feedback_v1`。CLI、工具工厂、checkpoint mismatch、runner 和配置归档已贯通。恢复拒绝外部修改、过期/未提交来源、损坏/脱敏/超限快照；提示省略不阻塞原本可发送的请求。

[离线验证汇总](../artifacts/edit-recovery-20261026/verification-summary.json)记录 **152 个唯一参数化用例最终通过**，覆盖组合修复、实际历史分页、审批复核、崩溃重放和直接受影响的旧边界。开发中两项测试夹具错误和 Windows 超长参数化 ID 已修正，历史报告及复验结果见[方案第 7 节](PHASE_3_EDIT_RECOVERY_AND_FEEDBACK_PLAN.md#7-交付记录2026-10-26)。28 个 Python 文件 Ruff/格式和差异空白检查通过；21 个生产模块定向 mypy 保留原有 8 项诊断，无新增错误。

默认关闭的 schema、审批身份和规范化请求轨迹与实施前快照一致，仅排除夹具未冻结的剩余秒数；冻结的范围核对提示词文件哈希不变。SymPy-13551 归档文本通过 31 页完整回查，未重新执行命令。E1/E2/E3 仅生成离线 `plan` 配置示例；未运行真实模型、服务器、Docker workload、benchmark 或 `full_evaluation`，模型收益尚未验证。旧 `components_v1` 实验臂不满足新能力前置条件时明确拒绝，已有 layered 实验和单独 runner 入口可用。

复审修复（2026-10-26）：失败提醒已改用 Context 验证可读的真实 `history:h-…` 引用，不再直接发布内部 `tool-result:…` 标识；输出回查严格核对主记录，短展示记录不能替代主记录的可读性。引用不可用时省略回查入口，不改变失败计数或后续执行权限。新增及受影响的定向回归 **18 passed**，四个修改的 Python 文件通过 Ruff/格式检查；未重跑未受影响的测试或启动真实实验。问题、边界及独立验证证据见[原方案第 7.4 节](PHASE_3_EDIT_RECOVERY_AND_FEEDBACK_PLAN.md#74-复审发现与修复2026-10-26)。前述 152 项及原源码清单保留为初次交付记录，本次修订另行归档。

## 实施范围

- TASK-01/02：新任务工厂采用 `harness_window_v2`；C 默认 128000，实际冻结指令决定 P，普通输入上限 C、压缩输入上限 C+P。显式 `wide_64k` 为 8000/16000/32000/48000/64000 五档；候选空间不足时冻结有效档位。旧 JSON、旧 mid 配置及旧 fingerprint 保持兼容。
- TASK-03：`compact_v1` 收窄模型可见工具正文及重复验证/TODO/笔记元数据；完整结果仍使用原归档。工具组 4000 units/16000 chars 上限保持。
- TASK-04/05：成功普通请求的持久 usage 回执仅用于同 epoch、同绑定、同 schema、可验证前缀的软压力。硬准入仍使用完整本地请求。完整候选以 60% C 为恢复目标，先移除可选尾部和笔记正文，保留完整摘要；最高软档不是摘要硬上限。
- TASK-06：必要 suffix 或最小 envelope 放不下时停止，不发送无望的压缩请求。失败身份包含来源、epoch、suffix、配置、预算和实际 G，恢复不重复付费；输出截断不发布。
- TASK-07：新任务累计 input/output 默认为 null；旧默认不变，费用、时间、步数仍独立生效。有限输出预算保留结尾额度，普通步骤不能耗尽这部分预留。发送前根据配置、模型能力和累计余额冻结实际 G；usage 未知仍暂停。
- TASK-08：新 Provider 配置使用 idle=300、attempt=1200、request=3720、retry=2、delay=60 秒，connect=10、write=30 秒。逻辑 deadline 包括尝试和等待；trace 分开记录 timeout 层及剩余时间。
- TASK-09：通用 argv 接线、精确审批、Docker 原生遮罩、链接布局拒绝、工作区观察刷新和验证失效已实现；**2026-10-18 已在 lab-pc 通过 `sandboxed-argv-isolation` 专项及残留容器检查；完整矩阵未在本次运行，默认保持 `restricted_v1`**。通用模式要求 Docker、非 root、无网络、已有 ownership ledger；不支持的环境会拒绝执行。
- TASK-10：工具验证提示、CLI/runner 参数、配置归档、容量/预算/超时 trace 和去重诊断计数已贯通。未启动服务器、真实模型或 benchmark；保留原有 runner 和测试修改。

## 脱敏配置与运行入口

`PHASE_3_WIDE_CONFIG.example.json` 是可审阅的配置快照，不是新增 CLI 配置文件格式。示例包括 C=128000、普通/压缩配置 G=65536、最高软档=64000、累计 token disabled、费用上限 5 美元、长任务示例时限 7200 秒。当前五档指令 P=575、S=2048、W=196159；实际裁剪后的指令和 G 以请求 trace 为准。

同一 JSON 的 `short_task_example` 另列 300 秒任务及瓶颈提示。任务时限 300 秒短于 transport 总时限 3720 秒，会限制重试窗口；系统不会静默扩大任务时间。单条必要信息超限、累计预算耗尽、时间/步数耗尽都是可正常发生的停止，不能据此判定摘要质量或任务正确率。

以下命令仅供下一次明确授权的运行使用，本次未执行：

```powershell
uv run --frozen patchloop run "你的任务" --repo . --provider deepseek --model deepseek-flash --provider-config providers.toml --env-file .env --context-budget-policy harness_window_v2 --harness-summary-profile wide_64k --max-context-tokens 128000 --max-input-tokens none --max-output-tokens none --max-seconds 7200 --max-cost-usd 5 --jedi-navigation
```

也可单独设置 `--harness-compaction-max-output-tokens`，但不能高于客户端或模型输出能力。benchmark runner 保留历史实验默认；新实验应同时显式选择 `--append-only-optimization layered_v1 --compression-policy harness_v1 --context-budget-policy harness_window_v2 --harness-summary-profile wide_64k`，并显式给出费用、任务时间等实验预算。

| 已配置型号 | 上下文能力 M | 输出能力上限 | 客户端 G |
| --- | ---: | ---: | ---: |
| deepseek-flash | 1048576 | 393216 | 65536 |
| gpt-6-luna | 1050000 | 128000 | 65536 |
| gpt-6.1-sol | 1050000 | 128000 | 65536 |

能力值来自本次批准的方案。OpenAI 两型号独立配置在 `openai-wide`，没有新增 `gpt-6.1-luna` 别名。OpenAI 价格未填入未经核实的数值，启用费用上限前须提供有效 pricing；缺失定价时保持拒绝不明费用的行为。原 `local-openai` 代理配置保留，不能把它的历史能力视为官方型号能力。已有 `deepseek-v4-flash` 兼容映射不构成新的官方型号确认；代理较低限额应显式写入独立 profile。示例没有凭据值。

## 验证与外部前提

定向单元及集成测试覆盖新旧配置、>64k 摘要完整发布、最小候选、usage 软压力、nullable 预算、请求/回执恢复、精确审批、遮罩预检查、验证语义、CLI 和 runner 归档。相同六批工具序列中，旧小窗口至少压缩两次，新 128k 窗口零次；断言不依赖模型答题正确率。

真实 Docker selector：

```powershell
uv run --frozen python tests/acceptance/run_real_sandbox_matrix.py --root . --source-commit <当前完整提交哈希> --output <新的验收JSON路径> --case sandboxed-argv-isolation --daemon-fault-mode skip
```

在受支持的 Linux 非 root Docker 环境执行。它检查复现脚本、保护文件遮罩、宿主哨兵、普通文件写入及残留子进程容器。2026-10-16 本地尝试时，Windows 主机 Docker Desktop Linux 引擎不可连接：`open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified`。mock 回归不替代该验收；因此尚未启用新主线默认通用执行。当时按用户决定保留待验收。2026-10-18 用户授权在 lab-pc 测试后，已完成下述真实专项；通用执行仍保持非默认。

本次定向验证记录（批次之间有交集，不相加作为唯一用例数）：

- 上下文、预算、配置、历史与执行服务首批：122 passed。
- 工具、策略、沙箱、验证与安全首批：195 passed、4 skipped；一项 runner fixture 仍使用旧的三参数 prepare 接口，修正 fixture 后单独回归通过。
- 新旧恢复边界、精确审批、验证分类与上述 fixture 修正：20 passed。
- Provider Gateway、真实本地 HTTP 超时、runtime 预算、runner 和 Provider 持久化：87 passed。仅使用 FakeProvider/回环服务，在沙箱外运行以避免 Windows asyncio 回环连接权限限制。
- 最终上下文、CLI、执行服务、工具投影、策略及沙箱批次：138 passed、3 skipped（Windows junction/hardlink 权限、POSIX ownership 条件）。
- 组合 FakeProvider 场景：1 passed；包含四批工具输出、一次软选档超目标发布、已付费回执恢复、TODO 完成后创建复现脚本、精确审批后执行。模拟 Docker 仅证明运行时接线，不能证明隔离。
- 补充审查回归：验证分类、compact TODO/元数据、有限输出结尾预留三个文件共 72 passed；7200/300 秒示例的有效请求窗口及告警投影已校验。最后的工具投影与组合恢复复验 9 passed。
- 修改文件 Ruff 与 `git diff --check` 通过；13 个核心源文件的独立 mypy 检查通过。
- 新增真实 Docker selector 已尝试，报告为 `unverified`，见 `../artifacts/phase3-docker-acceptance.json`。Docker 前提不满足，未启动 workload。

全包 mypy 还存在仓库既有错误（包括 Windows fcntl 类型、fragment/reduction/readonly/tool_batch 等），本次不作无关修复；新增核心路径执行独立类型检查。

## 交付审查修复（2026-10-16）

已将三项问题及验收要求补回原方案的 TASK-07 / TASK-09，并完成以下修复：

1. **已入账响应的恢复不再申请新 G。** Runtime 先区分已保存响应与新请求；宽窗口 replay 保留原消息与回执。最终答复在累计输出恰好用尽后仍可恢复交付；已提交的工具响应可完成原有执行，后续新模型调用仍因零余额停止。usage 不重复入账。
2. **压缩保留结尾额度，并在发布后重新评估收尾。** 有限输出、`bounded_v1` 下，压缩 G 同时扣除结尾预留和未结算 attempt；没有压缩额度时，软触发且当前输入可发送则继续，硬超限则停止。复用现有收尾策略，在压缩入账/epoch 发布后检查是否只剩结尾额度；包括压缩已入账但尚未发布时崩溃的恢复路径。该路径使用冻结的候选 G，不重算已完成请求、不重复调用 Provider。
3. **非 root 判断使用数值 UID。** `0`、`00`、`000` 都在解析镜像前被拒绝；非零 UID 保持支持。通用执行仍默认关闭，真实 Docker 隔离验收状态没有改变。

回归范围与结果：

- 新增 **13 个参数化用例全部通过**：普通响应恢复 2 个；压缩额度/收尾/已付费压缩恢复 4 个；结尾预留不足时软继续/硬停止 2 个；UID 检查 5 个。
- 定向集合 **36 passed、1 failed**（上述新增用例包含在内，不叠加计数）。复用范围为 `test_layered_harness_runtime.py` 的组合恢复，`test_context_recovery.py` 的 harness 恢复边界和已提交工具结果恢复，`test_retrieval_experiment_runtime.py` 的收尾/费用预留/恢复，`test_runtime.py::test_runtime_enforces_model_budgets`，`test_execution_services.py` 的未知 usage 收尾边界，以及 `test_sandbox.py` 的原有遮罩检查。
- 失败项为 `test_runtime_equivalence.py::test_frozen_boundary_trace[bounded_review]`：固定于职责重构前的历史快照未包含本轮容量开发此前已新增的 `provider.timeout_budget` 等观测字段。额外使用 `HEAD` 的 Runtime 与当前依赖复核，同样无法匹配该旧快照，任务仍完成且普通调用次数为 3；本次未修改的 `execution/model_calls.py` 已存在新增超时事件。这项旧快照兼容性检查单独保留，未覆盖历史基线，也不记为通过。
- 补强实际最终请求额度与硬停止原因断言后，仅重跑涉及的 5 个用例，**5 passed**；不计作额外唯一用例。四种压缩场景的最终请求额度分别为 1568、8192、7960、8192，与剩余预算及收尾状态一致。
- 本次修改的 4 个源文件定向 mypy（`--follow-imports=silent`）通过；修改文件 Ruff、格式检查和 `git diff --check` 通过。

本次不重跑未受影响的测试，不运行 benchmark、真实模型或服务器实验；没有改变持久化 schema、Provider 账本及 Effect 提交事务。


## lab-pc Docker 专项验收与修复（2026-10-18）

用户授权连接 lab-pc 执行原先未验收的 Docker 专项，并根据结果修复。使用 `/data/PatchLoop/phase3-docker-20261018` 独立代码副本，源提交为 `b02ffc7a8eeae12eae53469b0bea0b7a5a646f8f`，安装锁定依赖；没有传输 API key，没有调用模型或 benchmark，也未修改通用执行默认值。

首次运行暴露报告校验缺陷：`--case sandboxed-argv-isolation` 完成后，校验器仍按完整矩阵要求检查全部重复竞态用例，抛出 `passed real matrix report is missing repeated race cases`，因而无法保存报告。首次日志保存在 [initial.log](../artifacts/phase3-docker-lab-pc-20261018-initial.log)。

修复为专项报告使用独立 kind `real-docker-sandbox-selected-acceptance`，显式记录 `selected_cases`，只声明实际覆盖的保证；必须具有所选用例的执行证据和通过的最终清理检查。完整矩阵仍保留三次竞态、daemon 故障、存储容量等原有校验要求，专项通过不能冒充完整矩阵通过。另外在容器内直接断言 `sys.flags.bytes_warning == 2`，验证请求的 `python -bb` 参数确实保留。

修复后的 [真实验收报告](../artifacts/phase3-docker-lab-pc-20261018.json) 为 **passed，2 项通过**：

- `sandboxed-argv-isolation`：`.env`、嵌套 `.env.local`、`.git/config`、`.patchloop/state.db` 均不能泄露哨兵或被改写，宿主外部哨兵不可访问，普通工作区文件写入成功，原保护文件保持不变，复现命令及子进程实际执行。
- `final-residual-container-check`：补偿清理前后均无残留容器，清理和查询错误均为空。

环境为 Linux 6.8、Docker 29.1.3、验收进程 Python 3.14.7，使用已有 `patchloop-sandbox:py313` 镜像，镜像 ID、源码差异指纹和脚本 SHA-256 均随报告保存。报告的 `source_dirty=true` 对应本次脚本修复；取回后已核对脚本 SHA-256 与本地一致。

定向回归 `tests/unit/test_real_sandbox_matrix.py`：**16 passed**，包括专项报告持久化，以及缺失用例、未执行、not_applicable、残留容器和伪装完整矩阵等拒绝场景；Ruff、格式和 `git diff --check` 通过。本次未重跑完整破坏性矩阵、daemon 故障注入和资源上限验收，相关 assurance 字段保持 false。本次发现的问题在验收脚本中，未修改 Docker 运行时实现。

## Coding Agent 工具执行与反馈能力（2026-10-22）

按 [能力补齐开发方案](PHASE_3_CODING_AGENT_CAPABILITIES_PLAN.md) 完成 TASK-01～08 的初次实现与离线验证。2026-10-23 已修复后续审查补录的 TASK-04 环境 cwd 错报、TASK-07 拒绝路径乱序提交两项 P2，相关离线回归通过；2026-10-26 服务器真实 Docker cwd 专项四项通过，单配置十六题真实测试已完成，官方结果为 **8 resolved / 8 unresolved（50%）**。详细实现位置、逐批结果和独立验证命令见该方案第 7 节；本次保留实施前工作区已有修改。

| 能力 | 状态 | 显式启用配置 |
| --- | --- | --- |
| 写入后 Python 语法反馈 | 已实现；诊断随收据恢复，无诊断的恢复写入显示未检查，不产生测试通过证据 | `post_edit_diagnostics=python_compile_v1` |
| 命令首尾与捕获完整性 | 已实现并修复最终裁剪丢尾；双流结构贯穿批次/再次裁剪，保留 2 MiB 历史上限和独立展示片段 | `command_output_presentation=head_tail_v1` |
| 有界 Git/工作区环境观察 | 已实现采样、节流/写后刷新及 pending request 冻结；已修复环境默认 cwd：Docker / SWE-bench 复用沙箱解析，与宿主引用分开；无 preflight 证据的映射仍为 unknown | `environment_observation=workspace_v1` |
| 仓库内显式 cwd | 已实现并修复 SWE-bench 覆盖 cwd；两种沙箱共用解析结果构造命令和记录验证范围，构造/审批测试通过；2026-10-26 服务器默认目录与含空格子目录四项真实验收通过 | `command_workdir_policy=repository_relative_v1` |
| 隔离调用状态与只读并行 | 已实现三种内建读取最多 4 并发；已修复重校验拒绝及其他提前返回的顺序结算，历史与收据均等待前项，恢复结算时复查租约；写入屏障、预算、输入作废、权限、租约、不可取消阻塞及恢复定向覆盖通过 | `tool_scheduling_policy=read_parallel_v1` |

五项在产品和 benchmark 中均维持旧默认。配置贯穿 CLI、Session、runner、checkpoint、身份哈希和 report；默认序列化省略，恢复配置错配拒绝。没有新增依赖或真实模型调用，没有运行 benchmark、full_evaluation 或服务器实验，没有修改冻结的修复范围提示词。

审查修复前快照中，默认关闭的七条离线轨迹与实施前固定源码 **7/7 相等**，报告位于 [兼容性证据](../artifacts/coding-agent-capabilities-20261022/compatibility/summary.json)。旧 golden 漂移单独记录，未覆盖 fixture。定向测试覆盖新增功能及原有审批/恢复；其中一条旧 Session 用例仍在 `memory_manager is not None` 处失败，已用实施前源码复现，未更改旧断言。该快照修改文件 Ruff、格式、diff 检查通过；全包 mypy 为实施前已有的 **85 个错误 / 8 个文件**，新增诊断为 0。后续审查修复没有重跑或覆盖这两份全局证据。

同日交付审查发现并修复了两项缺口：SWE-bench 无条件将 `workdir` 覆盖回 `/testbed`，以及最终消息按前缀裁剪使首尾展示丢失尾部。修复后 `/testbed/子目录` 与验证记录一致；启用首尾展示时，stdout/stderr 作为结构化输出共同参与最终预算分配和再次裁剪。直接回归 **13 passed**，受影响回归 **51 passed**；补充最小包络省略标记断言后，对应 2 项再次通过。9 个 Python 文件 Ruff/格式及差异空白检查通过；5 个生产模块的定向 mypy 保留原有 8 项诊断，无新增。实现说明、用例范围与 XML/类型检查证据见[方案第 7.4 节](PHASE_3_CODING_AGENT_CAPABILITIES_PLAN.md#74-交付审查修复2026-10-22)。

本机 Docker daemon 不可连接（`//./pipe/docker_engine` 不存在，另有 Docker 配置访问受限），未执行真实 cwd workload；2026-10-18 的专项不覆盖这次新增 cwd。未把构造/模拟测试或并发执行重叠作为真实隔离、模型效果或官方 resolved 改善的证明。

2026-10-23 补录的后续交付审查最初将两项问题标记为待修复，触发条件及原始证据保留在[方案第 7.5 节](PHASE_3_CODING_AGENT_CAPABILITIES_PLAN.md#75-后续交付审查问题2026-10-23-补录已修复)。2026-10-22 的相关回归为 **31 passed**、默认关闭兼容性 **7/7 一致**，新增边界复现 **3 failed**；这些历史证据未覆盖。

随后已完成两项修复及正式回归，见[方案第 7.6 节](PHASE_3_CODING_AGENT_CAPABILITIES_PLAN.md#76-后续审查问题修复2026-10-23)。最终定向集合 **43 项通过**：重校验拒绝覆盖两种契约及租约丢失，环境 cwd 覆盖 Docker / SWE-bench、有/无 preflight 证据及最终 layered 投影；复用调度、取消、恢复和 pending request 冻结用例。首轮唯一失败来自新测试误判既有错误分类，修正契约预期并补充租约场景后只重跑相关 4 项，全部通过。5 个 Python 文件 Ruff/格式与差异空白检查、3 个生产模块定向 mypy 均通过。未重跑全包 mypy、兼容轨迹或旧 Session 失败；真实 Docker cwd 验收仍待完成，未运行真实模型、benchmark、full_evaluation 或服务器实验。

2026-10-26 按用户要求完成服务器单配置真实测试：沿用下载好的二十题与最新工作区实现，启用全部五项能力；随后按用户指示跳过四道因评分网络受影响的 Sphinx，实际范围为其余十六题。官方结果为 **8 resolved / 8 unresolved（50%）**：Astropy 1/4、xarray 2/4、pytest 3/4、SymPy 2/4。13 道 Agent 正常完成，3 道耗尽步数后仍完成官方评分；无基础设施/评分错误或未运行项。真实 cwd 专项 **4/4 通过**；runner 补充显式排除范围及对应 readiness 一致性检查，定向回归最终 **18 项通过**。临时凭据、独立代理及转发已清理，源码和十六份官方报告核对通过。配置、逐题结果、失败分类与证据见[方案第 7.7 节](PHASE_3_CODING_AGENT_CAPABILITIES_PLAN.md#77-服务器真实验收与单配置实验2026-10-26已完成)及[结果汇总](../artifacts/capabilities20-lab-pc-20261026/run-summary.json)。未执行对比实验，不作单项能力因果归因。此前各日期的未验收/未运行陈述保留为当时的历史状态。
