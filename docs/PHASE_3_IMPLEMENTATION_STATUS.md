# Phase 3 实施记录

对应方案：`PHASE_3_CONTEXT_CAPACITY_AND_EXECUTION_PLAN.md`。日期：2026-10-16。

## 实施范围

- TASK-01/02：新任务工厂采用 `harness_window_v2`；C 默认 128000，实际冻结指令决定 P，普通输入上限 C、压缩输入上限 C+P。显式 `wide_64k` 为 8000/16000/32000/48000/64000 五档；候选空间不足时冻结有效档位。旧 JSON、旧 mid 配置及旧 fingerprint 保持兼容。
- TASK-03：`compact_v1` 收窄模型可见工具正文及重复验证/TODO/笔记元数据；完整结果仍使用原归档。工具组 4000 units/16000 chars 上限保持。
- TASK-04/05：成功普通请求的持久 usage 回执仅用于同 epoch、同绑定、同 schema、可验证前缀的软压力。硬准入仍使用完整本地请求。完整候选以 60% C 为恢复目标，先移除可选尾部和笔记正文，保留完整摘要；最高软档不是摘要硬上限。
- TASK-06：必要 suffix 或最小 envelope 放不下时停止，不发送无望的压缩请求。失败身份包含来源、epoch、suffix、配置、预算和实际 G，恢复不重复付费；输出截断不发布。
- TASK-07：新任务累计 input/output 默认为 null；旧默认不变，费用、时间、步数仍独立生效。有限输出预算保留结尾额度，普通步骤不能耗尽这部分预留。发送前根据配置、模型能力和累计余额冻结实际 G；usage 未知仍暂停。
- TASK-08：新 Provider 配置使用 idle=300、attempt=1200、request=3720、retry=2、delay=60 秒，connect=10、write=30 秒。逻辑 deadline 包括尝试和等待；trace 分开记录 timeout 层及剩余时间。
- TASK-09：通用 argv 接线、精确审批、Docker 原生遮罩、链接布局拒绝、工作区观察刷新和验证失效已实现；**真实隔离验收待完成；按用户决定保留待验收项，默认保持 `restricted_v1`**。通用模式要求 Docker、非 root、无网络、已有 ownership ledger；不支持的环境会拒绝执行。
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

在受支持的 Linux 非 root Docker 环境执行。它检查复现脚本、保护文件遮罩、宿主哨兵、普通文件写入及残留子进程容器。当前 Windows 主机 Docker Desktop Linux 引擎不可连接：`open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified`。mock 回归不替代该验收；因此尚未启用新主线默认通用执行。用户已明确选择保留待验收、保持通用执行非默认；本次不连接 lab-pc，不把 mock 通过视为真实隔离通过。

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
