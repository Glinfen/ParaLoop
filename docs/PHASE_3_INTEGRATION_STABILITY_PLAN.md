# PatchLoop 跨模块集成稳定性检查计划

日期：2026-10-03。状态：待执行。本文安排系统检查、缺陷归因、集中修复和验收；编写本文不启动服务器、真实模型调用或 benchmark。

关联：[第三阶段计划](PHASE_3_DEVELOPMENT_PLAN.md)、[压缩可靠性方案](PHASE_3_COMPRESSION_RELIABILITY_PLAN.md)、[压缩可靠性交付](PHASE_3_COMPRESSION_RELIABILITY_DELIVERY.md)、[E1a-v2 结果](PHASE_3_COMPRESSION_RELIABILITY_E1A_V2_RESULT.md)。

## 1. Goal

在继续扩展功能及检索评测前，检查 layered 上下文、状态投影、TODO、Task Notes 与既有 Provider、持久化、预算、工具恢复、Session 和实验执行器的组合行为。先建立可复现基线和覆盖清单，再按共同原因集中修复。

本轮回答三个问题：哪些关键场景已经验证；有哪些可复现缺陷及共同原因；满足什么条件后可以恢复真实实验。不能以一次全量测试证明“没有剩余 bug”，也不能把测试条目数或代码覆盖率当作系统可靠性的充分证据。

### 范围与边界

- 重点检查第三阶段新增能力与旧模块的交界，覆盖默认配置、layered 候选配置、旧 Session 恢复和错误路径。
- 不新增检索算法、不开发跨 Session memory，不扩大上下文和费用预算来绕过错误，不整体重写 Runtime。原有 memory 路径保留兼容回归，不纳入新能力设计。
- Policy／Approval、Sandbox、Workspace/Git 的既有保护继续有效；本轮检查上下文变化、重放和工具失败是否影响这些保护，不重新进行全部第二阶段验收。发现相关交界缺陷后才扩大相应测试范围。
- 旧实验结果、授权、回执及未知费用占用只读；新诊断另存。不得用新测试推定旧三次未知调用的具体结束原因或实际费用。
- 这是一轮稳定性专项，不替代 P3-04 的检索收益证明，也不宣布 P3-05/P3-06 完成。

## 2. Design

### 2.1 当前证据与检查方向

| 已确认事实 | 检查方向 |
| --- | --- |
| 原两次摘要超限的正文估算与发布包装不同；新 E1a-v2 已触发一次 repair，但未成功发布 | 保留现有修复，补完整压缩生命周期验证，不能由 Fake Provider 成功推定真实成功 |
| `ProviderGateway._perform_attempt` 在响应校验后才发布非流式 usage；`_validate_response` 将多种结束状态合并为 truncated | 保留确切结束原因，分离“内容不可使用”和“用量是否可信” |
| Runtime 的 `_finish_provider_attempt` 依据 request_sent 将失败记为未知，CNY guard 的异常路径也一律记 unknown | 仅调整 Gateway 不够，必须打通事件、Runtime、SQLite、CNY 和批次账本 |
| v2 分类先处理缺回执，掩盖 unknown_usage；应停止后仍执行三例 | 在真实 Runtime 返回 paused Task 的链路上验证停止，不能只测试人工构造的结果字典 |
| 项目 `.venv` 的事后 61 项回归通过；全局 Pydantic 2.10.3 下有三项失败，`pyproject.toml` 却允许该版本 | 明确解释器、锁文件与依赖下限，补干净环境验证 |
| 已有 HTTP 测试服务、故障屏障、持久化恢复及 layered E2E 测试 | 复用既有测试设施和执行链，不另建简化版 Runtime 或只测试旁路适配器 |

本轮观察到的旧三次 truncated 并没有保留下具体 finish_reason；“输出上限不足”“服务故障”等仍是待验证原因。方案不预设调整输出额度、关闭 reasoning 或切换模型。

### 2.2 统一交付与缺陷记录

新增跟踪文件 `tests/fixtures/integration_stability_matrix.json`，并由 STAB-07 的本地审计入口维护报告。场景记录至少含：`scenario_id`、`contract_ids`、配置组合、故障点、预期不变量、真实 pytest node ID、运行所需能力。报告使用 `passed / failed / blocked / not_run`，skip 不折算为 passed；覆盖率仅辅助发现空白。

工作产物统一写入 `.patchloop/integration-stability-v1/`，含源码清单及哈希、环境、基线、场景报告、问题清单、修复关联和最终门槛。重复运行使用子目录，不覆盖首次失败证据；产物不得包含 `.env`、认证头或真实密钥。

`issues.json` 每项至少记录：稳定 ID、发现来源、源码版本、最小复现／测试 node ID、预期与实际、影响模块、已确认原因或假设、严重度、状态、修复版本、验证证据。状态为 `open / reproduced / fixed_pending_verification / verified / deferred`；无证据不从 open 直接改 verified。

| 严重度 | 本轮含义 | 收口要求 |
| --- | --- | --- |
| S0 | 约束／权限绕过、跨任务泄漏、数据破坏、重复不可逆副作用、已授权预算被绕过 | 必须修复并验证，不能带入真实试验 |
| S1 | 受支持关键路径不能完成、可信用量丢失、恢复错误、错误放行实验门槛 | 必须修复并验证；环境阻塞时保持未验收 |
| S2 | 不影响核心正确性的诊断、性能或易用性问题 | 可明确延期，说明影响和不阻塞的依据；不能把 S0/S1 降级来放行 |

### 2.3 必须维持的跨模块契约

| ID | 契约及可观察证据 |
| --- | --- |
| C01 信息权威 | Plan／TODO、Task Notes、原始用户要求分别有权威记录；模型摘要不能覆盖权限、用户约束或把未验证改为通过 |
| C02 发布与缓存 | 常规轮次只追加有实质变化的投影；时间戳重放不刷新；compaction 只在提交后推进 epoch／cursor，不能原地改已冻结请求 |
| C03 容量 | 工具 schema、包装、状态、笔记、摘要和输出预留进入同一 admission；发送前通过不应因本地口径不同再被拒绝 |
| C04 工具语义 | 逻辑调用计数、工具 attempt、Provider attempt 分开；参数失败／拒绝／重放不造成重复副作用或错误计数 |
| C05 响应与用量 | 响应可用性、结束原因、用量可信度独立表示；失败但用量已知可以结算，不能伪造成功响应 |
| C06 请求身份 | 冻结请求、来源、策略与回执绑定；恢复不替换相同 ID 的内容，不自动重发远端结果未知的请求 |
| C07 费用 | 预留、结算和未知占用可对账；失败请求也计入；不同币种不混算，阶段／目录切换不重置总预算 |
| C08 恢复 | 已提交结果只应用一次；未提交结果不当作已发布；外部副作用不确定时需核对而非宣称 exactly-once |
| C09 时效与隔离 | 笔记依赖、仓库索引、验证证据过期可识别；历史可读不代表当前仍真；任务间状态、笔记和证据不可串用 |
| C10 兼容 | 旧 Session、旧字段缺省、旧工具契约可按版本恢复；不支持的组合发送前明确拒绝 |
| C11 实验门槛 | Runtime 异常与返回 paused 两种路径均正确分类；unknown 不算成功；停止后不再发送下一个 trial |
| C12 可复现 | 源码、依赖、平台、配置、夹具和测试命令可定位；历史失败与新版本成绩分开 |

## 3. Implementation Tasks

### STAB-01：冻结基线与执行环境

**Goal**：区分已有缺陷、环境差异和本轮引入的问题，建立后续比较依据。

**Files / Symbols**：`pyproject.toml`、`uv.lock`、`.github/workflows/ci.yml`、现有 tests 全集；新增上述产物目录和问题清单。

**Changes / Steps**：

1. 保存当前 tracked 与任务相关 untracked 源码清单、哈希、Git 状态和解释器／依赖版本。当前工作区已有大量改动，不 reset、不丢弃，不只用 HEAD 当作当前基线。原实验目录只读。
2. 在项目 `.venv` 运行现有全量 pytest、Ruff、格式检查和 mypy；先保留基线再改源码。收集失败、skip、耗时及环境原因，至少重现每个独立失败一次；重现不稳定的单列 flaky，不用重复到通过替代诊断。
3. 零费用测试不加载项目 `.env`；使用假凭据与模拟传输。预先核对会访问真实服务的入口，将其隔离为独立验收；允许受控 localhost HTTP 测试，外部模型流量默认禁止。不能直接用带真实凭据的进程运行未知测试集合。
4. 在隔离环境用现有 `uv.lock` 做 frozen 安装和相同回归，不能为了让基线通过而先更新锁文件。网络／依赖包不可用则记 blocked，继续现有环境的无依赖检查。
5. 复现 Pydantic 下限问题。采用保守的已验证下限 `pydantic>=2.13.5,<3`，同步锁文件中项目依赖元数据，避免顺带升级无关包；对下限及锁定版本做序列化／schema／旧 fixture 测试。若后续确需兼容更低版本，另行证明后再降低，不留当前已知不兼容的 2.10 声明。

**Tests / Done When**：基线包含所有检查的真实退出码；每项失败或 skip 有分类。干净环境可生成冻结 schema，legacy 默认字段不意外进入旧序列化；依赖调整前后差异有记录。

### STAB-02：建立契约与场景覆盖矩阵

**Goal**：把“统一检查”转化为能逐项追踪的执行清单，避免只跑已有测试。

**Depends on**：STAB-01 基线冻结。

**Files / Symbols**：新增 `tests/fixtures/integration_stability_matrix.json`；现有 `tests/support/session_faults.py`、`session_fault_matrix.py`、`provider_http_server.py`，以及各领域现有测试。

**Changes / Steps**：

- 为 C01～C12 逐项映射已有真实测试 node ID，先检查断言而不是只看名称；分别标记“单模块已覆盖”“跨模块已覆盖”“尚缺”。已有测试满足要求时直接复用。
- 最低配置集合：当前默认 `append_only + balanced_v1`；`layered_v1 + legacy_v1` 压缩策略；`layered_v1 + summary_repair_v1 + recovery_v1`；A/B0/B1 候选检索配置；旧 session fixture。非法组合单独验证启动前拒绝，不强求执行。
- 五项 ContextFeatures 在新 layered 配置下测全开、全关、分别只关一项，共七组；这是显示开关两两组合的基础覆盖，不能代替下表中的生命周期场景。关闭显示仍须保留审计、状态和安全判断。
- 为如下链路分配稳定场景 ID，断言持久化记录、实际模型请求和外部动作记录，不只断言最终状态。

| 场景 | 最少经过的完整链路 | 契约 |
| --- | --- | --- |
| M01 短任务 | 用户要求 → 工具 → 状态／笔记 → 最终回答，不触发压缩 | C01、C02、C04 |
| M02 长任务 | TODO 修订＋笔记 → 工具批次 → 压缩 → 历史回读 → 继续 | C01～C03、C09 |
| M03 压缩边界 | full、单 segment、多 segment＋merge；repair 成功／耗尽／预算不足 | C03、C05～C08 |
| M04 Provider 终止 | JSON／SSE 响应 → 真正的协议 adapter → Gateway → Runtime → SQLite → CNY | C05～C07 |
| M05 中断恢复 | 请求冻结／回执／工具结果／费用／epoch 各提交边界中断后重启 | C04、C06～C08 |
| M06 依赖变化 | 读取并记笔记 → 文件变更 → 索引与笔记失效 → 验证需重查 | C01、C09 |
| M07 拒绝与恢复 | 参数错误、revision 冲突、权限拒绝 → 诊断 → 合法后续动作 | C01、C04、C08 |
| M08 旧任务 | 缺新字段、旧工具／布局、pending 请求恢复及非法配置切换 | C06、C10 |
| M09 批次停止 | 真正 Gateway 失败 → Runtime 返回 paused → 评分 → 连续故障停止 | C05、C07、C11 |
| M10 隔离 | 两个 task／workspace 的同路径、同名笔记和 history ref | C09、C10 |

**Tests / Done When**：每个矩阵项都有契约、配置、可执行测试和所需环境；缺口明确列为待补，不能以已有单元测试数量宣布覆盖。不做所有参数的笛卡尔积，优先上述真实风险组合。

### STAB-03：贯通 Provider 失败原因与用量链路

**Goal**：修复当前已确认的跨模块缺口，并用真实 adapter 的模拟响应覆盖。

**Depends on**：STAB-02 的 M04／M09。

**Files / Symbols**：`src/patchloop/providers/gateway.py::_perform_attempt`／`_validate_response`／`_EventPublisher`、`providers/chat.py`、`providers/responses.py`、`providers/base.py::ProviderEvent`、`providers/contracts.py::ProviderError`、`runtime.py::_request_model`／`_finish_provider_attempt`、`persistence_contracts.py::ProviderAttemptOutcome`／`ProviderAttemptRecord`、`persistence.py`、`evaluation/retrieval_cny.py::CnyTrialProvider`。扩展 `test_provider_gateway.py`、`test_provider_chat.py`、`test_provider_responses.py`、`test_provider_runtime.py`、`test_provider_persistence.py`、`test_retrieval_cny.py`。

**Changes / Steps**：

1. 分开响应业务状态与用量状态。无效／未完成响应继续失败，绝不触发 `RESPONSE_COMPLETED`、工具执行或新 epoch 发布；已经解析且通过字段、归属和一致性校验的最终 usage 仍可保存与结算。缺输入／输出量、冲突或无法确认归属的 usage 继续 unknown，不用估算补成 reported。
2. 复用 `USAGE` 事件承载 `ModelUsage`，按 request＋attempt 关联；调整非流式发布顺序，使可信 usage 不被后续内容校验异常丢弃。流式先到 usage 后断流也需保留证据，是否可结算取决于协议确认的最终累计用量，不能把增量或不完整字段当总量。相同 usage 重复到达不重复加费，冲突则阻止结算并标明原因。
3. 在 ProviderEvent、错误 details 和 attempt 持久化记录中增加可选、版本兼容的结束诊断：`finish_reason`、`response_status`（适用时）、`incomplete_reason`（适用时）。只保存经过脱敏和长度限制的协议字段；旧记录缺字段为 unknown，不反推。Gateway 不依赖 Runtime／持久化，避免向 contracts 导入高层类型制造循环依赖。
4. Runtime 在收到 usage 后按 attempt 暂存／持久化候选用量，失败终结时填充已有 `ProviderAttemptOutcome.usage` 与真实 usage_status；不再以 request_sent 单独推断全部失败费用未知。成功路径保持原请求结算，失败路径按 attempt 结算，去重键及恢复账目共同验证，不能先由事件加一次、后由响应再加一次。
5. CNY guard 包装并转发现有 observer，同时捕获对应 attempt 的可信最终 usage；delegate 抛错时有可信费用则记录 `state=settled` 并另记 `outcome=failed`，随后原样传播错误；没有可信费用仍为 unknown。不得把 settled 理解成业务成功。既有价格、服务上限、预留检查继续有效；超过上限或数据不一致保持对账异常，不释放占用。
6. Runtime SQLite 为运行尝试的权威记录，CNY receipts 为本实验币种结算记录；不能假设两份文件原子提交。恢复通过身份和内容核对弥合中断，有冲突则停止该 trial。旧 unknown 没有新增可信证据不能自动转为已结算。
7. JSON 覆盖 stop／length／cancelled／incomplete＋已知、缺失、不一致 usage；SSE 覆盖正常结束、缺终止帧、连接中断、重复 usage；Responses 使用其协议的等价终止字段。用真实 Chat／Responses adapter 和脚本化 HTTP 响应，不只使用直接返回 ModelResponse 的 FakeAdapter。

**Tests / Done When**：至少证明“响应失败＋费用已知”“响应失败＋费用未知”“未发送＋无远端费用”三类独立成立；具体结束原因能沿事件到 SQLite／报告追踪；JSON／SSE 均无双计费、无误发完成事件。故障响应不能变成可供正常重放的成功回执。

### STAB-04：验证上下文、状态与任务笔记的组合行为

**Goal**：确认长任务的状态、证据、预算与缓存语义不会互相覆盖。

**Depends on**：STAB-02；涉及失败计费的场景依赖 STAB-03。

**Files / Symbols**：`context/builder.py`、`context/compaction.py`、`context/presentation.py`、`context/history.py`、`context/tool_batch.py`、`tools/plan.py`、`tools/notes.py`、`tools/history.py`、`prompt_cache/coordinator.py`、`runtime.py`；`tests/e2e/test_layered_context_runtime.py`、`test_tool_recovery_runtime.py`、`test_prompt_prefix_runtime.py`、`tests/integration/test_runtime_reliability.py`、`test_context_history.py`。

**Changes / Steps**：

- 构造可重复的长任务：用户约束 → TODO 创建／修改 → 写入有来源的假设笔记 → 一次工具失败 → 更新笔记 → 强制压缩 → 回读原证据 → 输出答案。模拟模型只控制响应序列，Context Builder、工具、SQLite 和 Runtime 走真实实现。
- 每次请求检查：状态来自当前 Plan，旧状态不会压过新 revision；笔记是任务资料而非更高权限指令；历史时间戳不刷新；未变化投影不重复注入；工具批次成对完整，不出现无对应调用的工具结果。
- 压缩后用户要求、未完成 TODO、失败验证状态及有效历史 refs 保留；允许有界投影和历史省略，但不允许权威记录消失。当前事实依赖改变时需重查；摘要不能把假设或历史测试结果晋升为当前事实。
- 复用 CPR 的两条原失败夹具与 repair 测试，补上工具 schema 大、强制块满、可选笔记满、单／多 segment、短摘要包装超限的组合。成功才提交 epoch；失败仍能读取原窗口和历史。
- 修改仓库文件后检查搜索结果身份／内容和笔记依赖失效，跨 task 读取 history／note 被拒绝。使用临时工作区，不改实验冻结语料。

**Tests / Done When**：M01／M02／M03／M06／M10 对应的不变量通过；默认 balanced 与 layered 候选的边界明确。修复仅针对复现缺陷，不能通过删掉状态、笔记或安全检查让长流程通过。

### STAB-05：恢复、旧数据与副作用边界

**Goal**：验证新上下文能力加入后，中断恢复仍保持身份、提交和权限语义。

**Depends on**：STAB-02；费用故障用 STAB-03 新契约。

**Files / Symbols**：`runtime.py`、`persistence.py`、`persistence_contracts.py`、`session/service.py`、`execution/recovery.py`、`execution/tool_recovery.py`；`tests/support/session_faults.py`、`tests/integration/test_context_recovery.py`、`test_session_migration.py`、`test_runtime_ownership.py`、`test_policy_persistence.py`、`test_workspace_service.py`、`tests/fixtures/session_legacy/`。

**Changes / Steps**：

1. 复用已有故障屏障，覆盖：请求冻结后／发送后但无回执、收到可信 usage 后、失败 attempt 提交后、成功回执提交后、CNY 结算前后、工具结果提交前后、repair 接受结果后、epoch 提交前后。已有相同断点测试直接纳入矩阵。
2. 对最容易出现“finally 帮忙保存”的关键点使用真实子进程终止／重启；仅抛 Python 异常不能替代全部崩溃验证。用父进程控制 barrier，不用随机 sleep 猜中断时刻。
3. 检查冻结请求字节／指纹、实际 HTTP 发送次数、工具外部动作审计、TODO revision、计数、history hash、账本和 epoch。恢复不得重发已提交请求；已发送但结果未知必须显式核对／暂停，而非假定服务端没有执行。
4. 同一请求／事件重复恢复两次验证幂等；新旧 owner 竞争时旧 owner 不得继续提交。lease 丢失、approval 尚未解决、workspace 变更不得因恢复绕过。
5. 旧 fixture 缺 compression_policy 等新字段时维持原语义和默认序列化；旧 pending 请求不改内容；试图恢复时换策略／绑定／权限应按既有版本规则拒绝。损坏回执不能作为成功来源。

**Tests / Done When**：M05／M07／M08 通过；由独立动作记录证明无重复执行，不能仅靠数据库行数推断。迁移与恢复在临时副本运行，旧 fixture 和历史实验哈希不变；不可判定外部副作用仍保持不可判定。

### STAB-06：实验执行、分类与连续账本的端到端检查

**Goal**：实验遇到失败时准确计数、计费和停止，不再出现“单元测试会停，真实链路不停”。

**Depends on**：STAB-03；可先保留并复跑已有事后 61 项回归。

**Files / Symbols**：`benchmarks/run_retrieval_improvement_agent.py::_result_row`／`_run_locked`、`evaluation/retrieval_scoring.py::assess_trial`／`stage_assessment`、`evaluation/retrieval_improvement.py::batch_gate`、`evaluation/retrieval_cny.py`；`tests/unit/test_retrieval_runner.py`、`test_retrieval_cny.py`、`test_retrieval_scoring.py`、`tests/integration/test_retrieval_experiment_runtime.py`。

**Changes / Steps**：

- 让真正 adapter／Gateway 驱动 Runtime 返回 paused，再经过现有结果行、分类、账本和批次循环；覆盖错误直接抛出及错误被 Runtime 转为 Task 两条分支。
- 分别验证一次内部错误立即停止、连续三次基础设施／未知用量错误停止、恢复成功继续、一般质量失败与资源停止不冒充内部错误。连续计数遇到成功按冻结规则重置。
- STAB-03 后“截断但费用已知”仍是失败，应参与适当的基础设施故障停止；不能因为不再 unknown_usage 就漏计。失败原因和费用状态保持两个维度。
- 断言停止点之后没有下一次 Provider `open`、新 trial 预留或工具副作用；只检查 summary 文本不足。预算不足在下一 trial 开始前停止。
- 验证缺行、重复身份、缺回执、事后补丁与原源码不同、停止后误执行的数据，均不能推进 stage。兼容字段 `reliability_gate` 在新输出中与新的可靠性结论一致或显式弃用，不能继续与 stage 字段矛盾；历史原始文件不改。
- quality 未盲评不能写成“质量已通过”；E1a 不要求质量增益时明确为阶段不适用，E1b 再要求盲评。repair 分别统计 prepared、attempted、committed、published，未发送不算尝试、发出不算成功。
- 新 revision／阶段承接同一人民币占用；已知失败费用只记一次，未知 trial 全额占用包含已知部分，不能再重复相加；恢复或改目录不获得新额度。

**Tests / Done When**：复现 v2 真实暂停链路后在第六例停止，第七例传输调用数为零；已知费用截断也不会无限继续；报告、SQLite、receipts 和 ledger 可逐身份对账。

### STAB-07：集中修复、自动审计与 CI 防回归

**Goal**：按共同原因收口缺陷，形成以后每次跨模块修改都可复用的验收入口。

**Depends on**：STAB-01～06；修复可以随复现推进，但最后统一验收。

**Files / Symbols**：问题所属现有模块与测试；新增 `benchmarks/audit_integration_stability.py`，扩展 `tests/unit/test_integration_stability_audit.py`；`.github/workflows/ci.yml` 与矩阵文件。

**Changes / Steps**：

1. 每个 S0/S1 先建立失败复现，再修共享原因，最后跑局部与关联契约回归；不为各 caller 添加互不一致的特判。旧测试若固定了错误行为，应明确修订理由，并保留真正需要兼容的旧协议。
2. 该审计脚本只读取矩阵、JUnit、环境和 issues，不调用 Provider、不自动修改代码。输入输出通过参数指定；报告包含 `matrix_complete`、`critical_contracts_passed`、`open_s0_s1`、`environment_coverage`、`baseline_regressions` 和 `offline_gate`。
3. 每个 node ID 必须真实存在并有结果；参数化用例应展开匹配。结果缺失／skip／能力未满足显示 blocked 或 not_run。重复结果按独立 run 保存，不能用最后一次通过遮盖同版本的不稳定失败。
4. 默认关键场景全部通过、无未解决 S0/S1、无新增回归才允许 `offline_gate=true`。已有基线问题须明确是否影响关键路径；相关 S0/S1 不能以“历史遗留”豁免。其他历史静态检查失败单独报告，不能把 CI 总体显示成绿灯。
5. 复用现有 CI 的 Python 3.12、uv frozen、Ruff、mypy 和 pytest＋分支覆盖率 80% 门槛，不降低阈值。补一个 Windows 关键契约任务验证路径／进程恢复；Linux 运行全量。单独核验声明依赖下限的安装／schema／序列化，避免只在高版本锁文件中通过。
6. CI 默认不需要真实 Provider 密钥。测试产物保留版本与失败摘要；隔离 `.patchloop` 下复制的旧源码和产物，不能把它们误纳入当前源码质量统计。不得为通过静态检查添加大范围 ignore。

**Tests / Done When**：审计入口对缺失、失败、skip、重复和来源版本不符均正确拒绝放行；所有 S0/S1 有已验证修复及回归关联；CI 可在无真实密钥条件下执行本轮关键测试。

### STAB-08：整体验收与恢复真实实验

**Goal**：交付一份可信的稳定性结论，并明确仍未覆盖的外部条件。

**Depends on**：STAB-07。

**Steps / Done When**：

1. 修复版本冻结后跑一次全量回归、静态检查和矩阵审计。关键中断／恢复场景在相同版本独立重复三次且全部通过，不能从重复结果挑成功项。其他测试通过后不无理由反复重跑。
2. Windows 与 Linux 的环境证据分列。缺 Linux／Docker 时继续完成本地任务，相关平台项为 blocked；涉及真实 Sandbox／挂载语义的结论必须在可用环境验证，不能用 Fake 测试替代。未修改的历史 Sandbox 验收作为背景证据，不能覆盖本轮新交界行为。
3. 输出交付记录：基线失败、发现的独立缺陷、共同原因、已修复项、延期项、各契约覆盖、环境缺口、零费用验收结论。问题数量表示本轮发现数，不表示仓库剩余 bug 总数。
4. 离线门槛通过后，另冻结小规模真实 Provider 诊断清单：普通短响应一项、历史 full 压缩请求一项、历史超限摘要的 standalone repair 一项，最多三次请求，不启动完整 Agent 批次、不自动重试。保留新结束诊断与用量；repair 内容另做前后语义检查。该诊断不计入检索成绩，也不能补写旧 E1a 成功例。
5. 真实诊断须满足对应服务、发送范围和费用授权；复用已有授权中明确覆盖的部分，不重复索取，但不能把本文或旧 approved 文件当新请求授权。冻结每请求最大占用、最多三次总占用、价格／时段及停止规则，承接实际连续账本余额；任何未知费用或内部错误立即停，不因三次未执行完而自动追加。
6. 三次诊断不保证必现原截断，也不证明所有长任务可靠。若尚不能解释／处理失败，继续局部诊断；只有真实压缩与 repair 能成功发布、用量可追踪且语义检查通过，才准备新修订 E1a。E1a 仍按原可靠性门槛，E1b 仍按原盲评收益门槛。

**真实实验预算边界**：最近已核对的连续占用为 8.92242164 CNY、剩余 16.07757836 CNY，含三例未知预留；实际执行前读取权威账本复核，不把本文金额当实时余额，不自动释放未知占用或提高 25 CNY 总额。源码／协议改变后另建修订，不续写 v2 原结果。

## 4. Execution Order

```text
STAB-01 冻结、基线、环境
→ STAB-02 契约矩阵与覆盖缺口
→ STAB-03 Provider 原因与计费链路
→ STAB-04 上下文组合 + STAB-05 恢复兼容 + STAB-06 实验停止
→ STAB-07 按共同原因修复、统一审计与 CI
→ STAB-08 全量验收，再开展满足条件的真实诊断
```

这是依赖顺序，不要求多 Agent 或并行执行。阶段中可以先补独立场景；发现更高优先级缺陷立即登记处理，不必等所有用例跑完才修复。无法由现有证据确定的新增根因，先写清复现及契约选择，再修改相关代码。

## 5. Final Verification

本轮基线与最终回归使用明确的项目解释器，不使用 PATH 中未确认的全局 Python。Windows 示例：

```powershell
New-Item -ItemType Directory -Force .patchloop/integration-stability-v1/baseline
.\.venv\Scripts\python.exe -m pytest tests --junitxml=.patchloop/integration-stability-v1/baseline/pytest.xml
.\.venv\Scripts\python.exe -m ruff check src tests benchmarks
.\.venv\Scripts\python.exe -m ruff format --check src tests benchmarks
.\.venv\Scripts\python.exe -m mypy
```

执行前完成 STAB-01 的测试入口与凭据隔离检查。初始 XML 和日志保存后不可覆盖；最终结果使用 `final/` 子目录。Linux 在冻结环境执行等价命令。CI 的现有分支覆盖检查继续保留：

```text
uv sync --frozen --extra dev
uv run --frozen pytest --cov=patchloop --cov-branch --cov-report=term-missing --cov-fail-under=80
```

新增审计脚本的 CLI 固定为 `--matrix`、`--junit`（可重复）、`--issues`、`--environment`、`--output`；执行阶段实现后再运行，不把未存在的脚本视为已完成。审计非通过返回非零退出码，并列出阻塞契约／场景。

验收必须同时满足：关键契约有完整链路测试；S0/S1 全部关闭且有证据；默认和候选配置无新增回归；旧数据恢复与重复结算检查通过；环境缺口和类型检查历史问题如实披露；真实 Provider 验证单列，未执行不写通过。

## 6. Blockers

文档设计和本地检查当前无已知阻塞。Linux／Docker、干净环境依赖获取、真实 Provider 及相应费用条件在执行时预检；缺失只阻塞相关验证，不阻塞其他已授权本地工作。旧三次失败缺少原始 finish_reason／可信 usage 的信息不可逆缺口，继续记录 unknown，不要求先追补旧费用才能开展本轮零费用检查。
