# 稳定性修复后的真实 Provider 诊断与检索复验

日期：2026-10-03。状态：实验设计已完成，执行准备待完成，真实调用未启动。

关联：[稳定性检查计划](PHASE_3_INTEGRATION_STABILITY_PLAN.md)、[最新稳定性验收报告](../.patchloop/integration-stability-v1/quality-fix-20261003/acceptance-report.json)、[E1a-v2 失败记录](PHASE_3_COMPRESSION_RELIABILITY_E1A_V2_RESULT.md)、[P3-04 原改进方案](PHASE_3_RETRIEVAL_IMPROVEMENT_PLAN.md)。本文定义新修订的执行顺序和门槛；原始结果、旧账本和旧授权不改写。

## 1. Goal

先用最多三次真实请求验证 Provider、压缩及 repair，再用同一稳定 Runtime 重跑三组 E1a。可靠性通过后补齐 E1b，判断增强检索是否值得进入新的保留集评测。

本轮需要分别回答：

1. 修复后的真实响应能否保留结束原因、可信用量，失败后正确停止？
2. 压缩和一次有界 repair 能否产出可用、保真的摘要，并在完整 Agent 任务里正确发布？
3. 在共同的稳定执行基础上，B1 相比 A／B0 是否有答案质量或效率收益？

前两项属于可靠性，第三项属于检索效果。服务连通、JSON 合法、任务正常结束和答案正确分别统计，不能相互替代。

### 已有基础与边界

- 开发起点为提交 `ceb98854b8c11f5287f534fb885fb243016cc83a`（`feat:完成检索改进与跨模块稳定性修复`）。验收源码指纹为 `88ed2795306f5ee05393bda8faf2799c727ed9ac418e97984f171fe441797e9d`；两者是不同口径，不能直接互换。
- 最新验收：Windows 1,408、Linux 1,409 项通过且无失败；109 项关键契约通过；三轮关键崩溃检查、依赖下限、真实 Docker／Sandbox 及静态检查已通过。真实 Provider 尚未运行。
- 当前还没有独立的三请求诊断入口。Agent runner 只接受 v1／v2，部分目录、身份和账本定位硬编码为 v2；必须先完成本文件的最小适配，不能复制旧 approved 文件直接运行。
- 本轮不改变模型、reasoning、检索算法、工具呈现、压缩阈值或 Agent 预算。不将 E2 纳入本轮执行范围，不切换新的数据集。
- 本文规定的是执行准备及实验协议，不产生付费授权；既有授权中确切覆盖的范围可复用，新增范围按实际授权执行。

## 2. Design

### 2.1 阶段与退出条件

| 阶段 | 规模 | 要解决的问题 | 下一步条件 |
| --- | --- | --- | --- |
| P0 无模型准备 | 本地回归、冻结、check-only | 新入口是否守住请求数、版本、账本与停止规则 | 全部硬检查通过 |
| D0 真实诊断 | 最多 3 次 API 请求，串行，无自动重试 | 普通响应、压缩和 repair 的真实行为 | 请求／费用可追踪，摘要容量及语义检查通过 |
| E1a-v3 | 3 题 × A/B0/B1，各一次，共 9 个 Agent trial | 修复后的长流程是否可靠 | 完整清单、无未解决可靠性故障、每组至少 2/3 可评分、必要摘要审查通过 |
| E1b-v3 | 另外 3 题 × A/B0/B1，各一次，共 9 个 trial | 六个开发题是否出现可用的检索收益 | 原独立盲评与收益门槛通过后，才考虑 E2 |

D0 的三次是 API 请求数；E1a／E1b 的九次是 Agent trial 数，每个 trial 内含多次普通、压缩和 repair 请求。所有请求均计入用量和费用。

本修订最多 18 个 Agent trial。任一阶段失败均保留原结果，不补跑同一例、不换题凑通过、不边跑边改代码。需要改变行为时终止当前修订，另登记原因与新修订；不能反复启动直到出现满意分数。

### 2.2 模型、策略与任务冻结

沿用当前仓库解析得到的 `deepseek / deepseek-flash` 完整 binding：非流式、传输重试 0、reasoning 开启且 effort 为 high。名称、能力与预算是本实验配置，不将其描述为服务商实时能力承诺。服务信息、价格和适用时段在实际执行前核验，变化时停止重新冻结。

普通 Agent 输出上限沿用 8,192；full 压缩与 repair 输出上限沿用当前构造的 2,048。发布摘要本地硬上限仍为 2,048 units，初次软目标最多 1,024，repair 软目标最多 512；本地 units 与 Provider tokens 分列。不能在看到 length 后临时增大额度或关闭 reasoning。

三组统一使用 `append_only + layered_v1 + recovery_v1 + summary_repair_v1`，共同启用 `bounded_v1`、状态／TODO、Task Notes、历史回读和相同 ContextFeatures。差异只保留在检索工具：

| 组 | 发现与读取工具 | 检索策略 |
| --- | --- | --- |
| A | list_files、search_text、read_file | 基础工具；其他共同状态／历史工具照常注册 |
| B0 | A＋旧 search_code | legacy_v1 |
| B1 | A＋新 search_code | evidence_v1 |

E1a 固定顺序：`agent-d01`、`agent-p01`、`agent-r01`，每题依次 A、B0、B1。E1b 固定顺序：`agent-d02`、`agent-p02`、`agent-r02`，同样每题 A、B0、B1。分别对应 Django、PatchLoop、Requests，均为已暴露开发题。沿用原顺序用于诊断可比性，披露未随机化带来的服务时段／缓存偏差，不做精确因果或显著性宣称。

Agent 预算不变：16 steps、600 秒、40 次逻辑工具调用、64,000 上下文、累计 1,100,000 输入／32,000 输出 tokens、16,000 工具输出字符；Runtime 1.5 USD 辅助限制保留原单位，人民币账本为本实验总额依据。repair 不增加这些额度，每次 compaction 的 full／segment／merge 共用一次 repair 机会。

语料继续使用原 manifest 指定的冻结内容，尤其 PatchLoop 题仍面向旧冻结语料，不能直接替换为刚修复的当前工作区。Agent 执行代码与被检索语料分别记录指纹。gold、旧答案、分析结果和评审材料不进入被测上下文。

### 2.3 D0 的三次诊断

| ID | 输入与输出约束 | 通过标准 |
| --- | --- | --- |
| D0-01 普通短响应 | 固定请求：`Reply with exactly PATCHLOOP_DIAG_OK and no additional text.`；无 tools；普通绑定输出上限不变 | 正常结束，去首尾空白后的正文匹配，可信用量已结算 |
| D0-02 full 压缩 | 使用 v2 的 `agent-p01/A` 首次 full 压缩来源，按当前 Runtime 的压缩规则重建新请求；保留来源历史与必要 schema | 正常结束、严格七字段合法；通过实际发布候选检查，或仅存在可修复的摘要容量超限 |
| D0-03 standalone repair | D0-02 若产生可修复超限，使用该响应；否则使用已冻结的历史 v2 p01-A 超限摘要。按当前 Runtime 的 repair 模板构造 | 正常结束、结构和发布预算通过；人工核对约束、未完成项、不确定性、测试状态与来源 |

历史 full 请求 ID 为 `provider-request-47e7864488d6604e6e0fcafebb24ef37a7948333011fab4fc84ed7e35456c56b`，来源在 `.patchloop/retrieval-improvement-deepseek-cny-v2/E1a/ds2-E1a-agent-p01-A/state.sqlite`。该次摘要已知 API 输出 1,485，正文估算 2,006，发布估算 2,120；旧 repair 未正常完成。读取 SQLite 时使用只读方式，不修改原文件或沿用原 request ID。

新请求是明确登记的新诊断尝试，不是恢复旧付费请求。准备阶段记录旧 request／response ref 和内容哈希；在本地用当前 Runtime 的请求构造路径、禁止出网的录制传输生成候选请求与 publication 输入，再保存夹具。不手写另一套压缩提示词或套用旧 pending 身份。包含旧 continuation 的请求必须通过原有安全重放校验；无法重放则在 P0 阻塞该例，不静默删除 continuation 伪称相同输入。

D0-03 的输入选择规则在 D0 前冻结。若选用 D0-02 的新响应，发送前先保存接受到的响应、测量结果和完整 repair 请求及哈希；恢复不能重新选择另一份摘要。固定历史 fallback 也须在 P0 冻结，不能看结果后挑较容易的一条。

为控制调用数，D0 直接执行冻结的 ProviderRequest，经真实 ProviderGateway 和 CnyTrialProvider 保存事件／响应／费用，再用现有 `check_publication` 和共享 admission 验证候选。它不执行工具、不进入完整 Agent loop、不在一次诊断中自动追加 segment／merge／repair。full 请求中如保留 tools schema 仅为重现输入，返回 tool call 仍视为诊断失败，绝不执行。

**证据边界**：D0 的发布检查证明真实输出能被当前 Context Builder 接纳，不单独宣称生产 Runtime 的 epoch 提交已真实验收。P0 覆盖完整提交／恢复契约，E1a 再确认真实长任务的发布行为；报告明确区分这三类证据。

停止规则：D0-01 失败立即停止；D0-02 非正常结束、非法结构、未知／冲突用量、强制内容无法容纳或其他内部错误立即停止。仅“结构正确、已知用量、可修复超限”允许继续 D0-03；D0-03 不再 repair 第二次。所有失败均保留结束原因与费用状态，失败但费用已知不算费用未知。

D0 总门槛要求三项均执行，D0-02 的输出已可发布或被 D0-03 成功修复，D0-03 容量及语义审查通过，且无未知费用。某项没有执行、结果不可判定，不能写通过。D0 若全部正常，也不能声称已经复现旧截断的根因。

### 2.4 新身份、源码与产物

修订号为 `retrieval-improvement-deepseek-cny-v3`。所有新产物放到 `.patchloop/retrieval-improvement-deepseek-cny-v3/`：

```text
protocol-lock.json                  源码、绑定、预算、schema、模板、任务及来源指纹
source-inventory.json               文件清单与代码内容摘要
ledger-cny.json                     承接 v2 的唯一可写新账本
D0/                                三例请求、响应、事件、诊断及审查
E1a/                               新九例，独立 trace／SQLite／receipts
E1b/                               后九例及六题合并审查
reviews/                           摘要保真审查与答案盲评，不交给被测 Agent
```

每阶段自己的 authorization 绑定同一个 protocol lock。诊断身份为 `ds3-D0-01/02/03`；Agent 身份为 `ds3-E1a-agent-d01-A` 等。请求 ID 还需包含稳定的阶段内序号／内容指纹，并满足现有长度约束。恢复不重新生成随机身份，不在 v2 输出目录下执行。

完成入口适配后再冻结最终执行源码，不能拿 `ceb9885` 冒充适配后的完整源码。保留基线提交、新增适配 diff、runner 源码摘要及协议摘要；D0 至 E1b 之间模型和行为冻结不变。若改变 Runtime、生成参数、检索或评分规则，D0 通过结论不能直接转移到新版本。

### 2.5 连续预算与恢复

本次核对 v2 总账：占用 **8.92242164 CNY**，相对 25 CNY 剩余 **16.07757836 CNY**，包含三例未知 trial 的 8.25 CNY 保守预留。旧未知项仍 unknown；不根据新实现推定旧费用，也不并入旧美元账本。

- D0 每个诊断 case 沿用 2.75 CNY cap，最多三次，D0 阶段最多占用 8.25 CNY；每例仅一次 API 请求。已知费用按实际结算后释放本例未使用的预留；未知则保持该例完整 cap 并停止 D0。
- E1a／E1b 每 trial 2.75 CNY；总预算继续为跨版本累计 25 CNY。九例的最坏占用 24.75 CNY 已超过当前余额，因此不能保证全部执行完，更不能保证 E1a＋E1b 都完成。逐例预留、结算、检查余额，不自动提升额度。
- v3 首次运行按文件哈希导入完整 v2 ledger，包含所有 v1 父项，之后 D0／E1a／E1b 共用 v3 总账。不再单独加一遍 v1；重复导入幂等，父项冲突立即停止。v2 此后只读。
- 三阶段共享同一修订根目录的 batch lock，串行执行；不能只锁单阶段目录。若其他进程或旧 runner 正在消费同一总授权，先阻止启动，不能各用账本副本消费同一余额。
- 接受新请求前必须同时满足阶段 cap、单例 cap、当前总余额、TaskBudget、共享 admission 和适用价格时段。任何出网预检或服务探测也计入清单，不存在额外“免费模型探测”。
- 恢复只可复用已提交回执、核对费用，以及继续尚未开始且协议允许的条目。已有 reserved／unknown 且无可信终结证据的条目不能重发；结果与 ledger 不一致先零调用审计。
- 价格使用执行前核验并冻结的协议，不在本文宣称当前费率仍有效。若模型服务或计费条件变化，停止更新 lock；不修改时钟绕过时段检查。

## 3. Implementation Tasks

### EXP-01：离线提取与冻结诊断输入

**Goal**：准备三例诊断、共同配置和可复现输入，不调用真实模型。

**Files / Symbols**：`runtime.py::_compact_layered_window`／`_validate_or_repair_summary`、`context/compaction.py::check_publication`、`providers/context_budget.py::admit_context`、`evaluation/retrieval_lock.py::source_digest`、旧 v2 只读回执；新增 `benchmarks/prepare_post_stability_experiment.py`、`tests/unit/test_post_stability_experiment.py`。

**Changes / Done When**：

1. 读取最新稳定性 audit、JUnit 及文件哈希，核对基线源码未漂移；适配产生的新差异另记，不要求新文件继续等于旧源码摘要。
2. 提取 D0-02 原历史和原响应，生成当前模板的候选请求与固定 publication kwargs；保留新旧指纹映射。录制传输在实际出网前终止并返回捕获结果，不能用真实 credential 测试准备脚本。D0-03 验证两种预注册输入分支均能构造并 admission。
3. 普通探测文本固定；历史诊断材料不含 gold、旧最终答案或凭据。原模型对话中自带的工具内容作为来源证据保留，不额外注入分析报告。
4. 生成 `protocol-lock.json`、来源哈希、候选授权 `authorization=not_granted` 和零费用检查报告。冻结三组工具 schema、环境特征、压缩模板、评分版本、语料及确切题面；D0-03 动态输入由冻结模板与 D0-02 响应哈希派生。
5. 夹具缺失、损坏、不可安全重放或不满足当前 schema 时明确阻塞对应诊断；不调用模型重新制造“相似历史”。准备脚本从头运行和重复运行均零网络、无修改旧产物。

### EXP-02：三请求诊断入口

**Goal**：以最小真实调用检查修复后的 Provider 和摘要输出。

**Depends on**：EXP-01。

**Files / Symbols**：新增 `benchmarks/run_post_stability_diagnostics.py`；复用 `ProviderFactory`、`ProviderGateway`、`CnyTrialProvider`、`EvaluationBudgetLedger`、`check_publication`；新增 `tests/integration/test_post_stability_diagnostics.py`。

**Changes / Done When**：

- CLI 接受 `--root`、`--authorization`、`--check-only`。check-only 不读取密钥、不创建新预算占用、不访问真实模型。执行时通过已授权的加密 stdin 方式获取选定密钥，不写远程 `.env`。
- 执行冻结请求前记录身份、payload／输入指纹和 reservation；使用现有事件协议持久化 attempt、结束诊断、可信 usage／冲突状态和响应。响应正文只保存在受控回执，普通日志只显示有界诊断，不输出 reasoning 正文或认证内容。
- 不为诊断新建一套 Runtime、工具 loop 或生产 SQLite 状态机。D0 使用独立请求事件／回执和账本；生产 Runtime→SQLite 的恢复证据沿用 P0，新 E1a 再保留实际 SQLite。不能把诊断 receipt 标注成 Runtime 成功 checkpoint。
- 直接消费 CNY guard 的 settled/unknown 与 succeeded/failed 两个维度，费用已结算的失败依然失败。发生本地落盘错误后不自动再次调用，重启先根据冻结身份和回执核对。
- Fake transport 回归覆盖：正常三例；D0-02 超限后修复成功；D0-02 已合格时使用历史 fallback；截断但用量已知；未知费用停批；repair 再超限；费用不足；请求已发后进程中断；恢复不重复发送。传输计数必须不超过 3，诊断失败后不能意外进入 Agent runner。

### EXP-03：Agent runner 的 v3 最小适配

**Goal**：新结果与旧结果隔离，保留原 trial、策略及评分规则。

**Files / Symbols**：`benchmarks/run_retrieval_improvement_agent.py::verify`／`trial_identity`／`run`／`_run_locked`、`evaluation/retrieval_improvement.py::batch_gate`、`evaluation/retrieval_scoring.py::stage_assessment`、`evaluation/retrieval_agent.py::run_agent_trial`；`tests/unit/test_retrieval_runner.py`、`test_retrieval_cny.py`、`test_retrieval_scoring.py`。

**Changes / Done When**：

1. 在显式修订白名单加入 v3，按修订解析输出根目录、身份前缀、父账本和阶段依赖；保留 v1／v2 的原校验行为，不以任意用户输入拼接可逃逸的路径，不全局放宽模型、schema 或任务数量检查。
2. v3 E1a 必须验证同 lock 的 D0 通过报告及摘要 review 哈希；v3 E1b 必须验证 v3 E1a，不再硬编码读 v2 summary。受支持阶段只限 D0／E1a／E1b，D0 由专用入口执行。
3. 校验有序清单而不只是集合。每阶段只能执行指定九例、repeat=1，三组共享新压缩及诊断契约；费用／身份／语料漂移检查沿用原实现。
4. 修复账本连续性路径，复用同一 v3 ledger 和进程锁；按阶段筛选 trial entries，D0 和父账本项不能误判为 E1a 已完成或被重复导入。
5. E1a／E1b 使用共同的故障分类。单题已发送且用量未知即停止该题，按 cap 保守占用；在总预算允许时可继续尚未开始的题。连续三个基础设施／未知用量失败停止；本修订 E1a＋E1b 累计至少十次后此类失败比例超过 10% 停止。不能每阶段重置到九次而使比例门槛永远不触发。
6. 内部错误、证据身份损坏、语料漂移、评分泄漏一次即停止；其他暂停不得默认为可靠。费用已知的 truncated 仍计入基础设施故障；模型答案错误属于质量维度。任何提前停止都让阶段清单未完成，不追加试验凑数量。
7. check-only 覆盖授权哈希、源码、模板、清单、父项、阶段报告及余额；余额只需够下一例，不虚假宣称够全九例。未获对应执行授权时保持候选文件状态。

**验证**：用真实 adapter 的脚本化 HTTP／Runtime 链路验证 E1a 第六例故障达到阈值后，第七例无传输也无新 reservation；验证重复恢复、新目录、D0 子账和 v2 父项不丢费。旧 61 项事后回归和稳定性关键契约继续通过。

### EXP-04：执行前回归与最终冻结

**Goal**：保证新入口未破坏已经通过的稳定性行为。

**Depends on**：EXP-01～03。

**Steps / Done When**：

- 新入口与相关 runner／CNY／Provider／摘要测试通过；运行 STAB 关键矩阵与审计。最后在冻结版本做一次全量 pytest、Ruff、格式和 mypy 检查；测试环境明确使用项目 `.venv` 或 frozen uv。
- Linux 使用同源码和锁定依赖做新入口、关键矩阵及费用恢复检查。本轮若没有改变 Sandbox／进程执行实现，可引用已验收版本的真实 Sandbox 证据及相应文件哈希，无需重新部署全部 Sandbox 验收；涉及变更则补相关检查。
- 完成回归后更新完整源码摘要与授权引用。候选 lock 先于付费生成，之后不得边执行边改代码。准备脚本的新测试也必须纳入源码清单，旧验收摘要仅作基线。
- D0、E1a、E1b 的启动均检查实际授权覆盖。旧 v2 approved 不能自动授权 v3。若用户已明确授权本修订及对应阶段，记录依据并直接按门槛推进，不机械地每阶段重复询问。

### EXP-05：分阶段执行、审查与交付

**Goal**：按证据推进实验，保留失败和缺失信息。

**Depends on**：EXP-04、服务及相应执行条件。

**Steps / Done When**：

1. 串行 D0，按 2.3 的停止规则结算、检查 publication 候选并审查摘要；保存 `D0/summary.json` 和 `reviews/summary-review.json`，未通过则不启动 E1a。
2. E1a 固定九例执行一次。完成后核对轨迹、SQLite、receipts、账本、语料和源码哈希；对所有真实 repair 发布做保真审查，不能只审 D0。正确关联 attempted／committed／published，不从成功 usage 事件倒推全部尝试数。
3. E1a 通过需同时满足：九例齐全；无内部／身份故障及未知归因；每组至少 2/3 可评分；没有未解决的压缩暂停；所有实际 repair 审查完成。未发生真实 compaction 的报告只能写该路径未覆盖，不能宣称完整长任务压缩验收；本协议要求 E1a 至少一例存在成功的真实压缩发布，才继续 E1b。
4. E1a 不因机械覆盖高就宣称检索收益，不因每组恰好 2/3 就忽略第三例的可靠性问题。D0 的修复成功不能抵销 E1a 中的失败。
5. E1a 通过且范围／预算允许时执行 E1b 九例。合并同修订六个开发题，不拼接 v1／v2 的成功例。准备去除 A/B0/B1 标签的答案／证据包，由独立人工或另行获准的评审者盲评；不自行启动付费评审模型或新 Agent。
6. 完整成功要求必要证据充分、关键主张受支持、无错误确定性结论、无未决复核。所有修复和压缩的前后语义审查只判断摘要保真，不能替代答案盲评。
7. 每阶段交付清单执行情况、阶段 gate、费用、失败归因、修复覆盖、证据和未验证项。D0、E1a、E1b 分别得出结论，不用一个“通过”覆盖全部含义。

## 4. 指标、门槛与解释

### 4.1 必须采集的指标

| 维度 | 必须区分的记录 |
| --- | --- |
| 请求 | request／attempt ID、purpose、full／segment／merge／repair、是否真正发送、来源与输入指纹 |
| 结束 | HTTP／Provider 错误类型、finish_reason／response_status／incomplete_reason、Task 结束状态 |
| 用量与费用 | reported／unknown／conflict；输入、输出、缓存；已知结算、未知占用、总账余额；失败费用也保留 |
| 上下文 | API output tokens、内容／发布估算 units、允许容量、compaction 次数、repair 的准备／尝试／提交／发布状态 |
| 检索与答案 | 工具采用、逻辑调用数、实际可见证据组、有效引用、可评分性、盲评完整成功、未决事项 |
| 效率 | 所有请求累计输入／输出、总时长、费用；失败与成功分别披露，只在共同成功题上讨论效率收益 |

摘要审查逐 request 记录输入／输出哈希、来源 refs、审查者、约束保留、未完成事项保留、不确定性保留、无虚假测试通过、关键路径／证据关系及说明。缺材料或判断不一致为未通过／待复核，不能用默认 true 填充。

### 4.2 E1b 的收益门槛

保持原方案：三组各至少 5/6 可评分，B1 的独立盲评完整成功数不低于 A 和 B0；此外至少满足一条：

- 质量路径：B1 相对至少一组多完整成功一题。
- 效率路径：与至少一个明确命名的对照组有至少三个共同成功题，逐题 B1／该对照组的累计输入 token 比值中位数不大于 0.80，质量不退化。两个对照分别报告，不能逐题切换分母挑最有利的比较。

可靠性／证据身份硬门槛仍必须通过。没有独立盲评不判收益通过；效率统计包含压缩、repair 和失败尝试的实际用量，不能用缺失用量或提前失败形成低消耗优势。

这些六题已经多次暴露，只用于开发筛选。v3 对 v2 的改善含模型随机性和多项稳定性变更，不拆成某个补丁的独立因果收益；也不把机械引用覆盖等同于答案完整正确。E2 另行准备新题和预算，本文不启动。

### 4.3 失败后的动作

| 观察 | 应做的事 |
| --- | --- |
| 返回 length 且费用已知 | 保留具体原因、请求上限与可信 usage；说明诊断能力有效但生成未完成，停止相应阶段；不当场改参数 |
| 结束原因／用量仍丢失 | 回到 Provider→Runtime／receipt 链路复现，暂停扩量 |
| 摘要有效但一次 repair 后仍放不下 | 保留前后测量，记录当前预算下修复失败；不再追加第二次 repair |
| 摘要很短但约束或失败状态丢失 | 语义失败，不能为运行成功放宽保真门槛 |
| Runtime 可靠但 B1 没有收益 | 根据候选、呈现、使用、引用链定位瓶颈，再决定定向改进；不继续抽样寻找正结果 |
| 预算、服务或连接不足 | 清单标记未完成，保留所有已执行结果；不自动扩额或绕过停止条件 |

## 5. Execution Order 与最终验收

```text
EXP-01 冻结输入 → EXP-02 诊断入口 + EXP-03 v3 适配
→ EXP-04 零费用验证与最终冻结
→ D0 三请求 → 摘要审查 → E1a 九例
→ E1a 门槛 → E1b 九例 → 六题盲评 → 是否准备 E2
```

这表示依赖关系，不要求多 Agent 并行。新入口实现完成后使用以下离线命令；本次仅写方案，不预先执行不存在的脚本：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/test_post_stability_experiment.py tests/integration/test_post_stability_diagnostics.py tests/unit/test_retrieval_runner.py tests/unit/test_retrieval_cny.py tests/unit/test_retrieval_scoring.py tests/integration/test_integration_stability_provider.py
.\.venv\Scripts\python.exe -m benchmarks.run_post_stability_diagnostics --root . --authorization .patchloop/retrieval-improvement-deepseek-cny-v3/D0/authorization.json --check-only
.\.venv\Scripts\python.exe -m benchmarks.run_retrieval_improvement_agent --root . --authorization .patchloop/retrieval-improvement-deepseek-cny-v3/E1a/authorization.json --check-only
```

第二、三个命令分别在相应前置报告具备后运行；E1a 的正式 check-only 不得跳过 D0 通过门槛。实现阶段的模拟检查使用独立测试夹具，不伪造真实 D0 报告。

执行前再次核对服务器、模型服务、阶段范围、锁文件、余额和授权；SSH 按仓库规则先普通权限尝试，失败后仅在允许情况下最多两次沙箱外重试，仍失败停止依赖服务器的部分。所有付费运行均报告实际调用数量；准备与 check-only 应为零。

本轮交付完成的含义是：准备入口可复用、真实诊断证据明确、每阶段按门槛结束、全部费用可追踪。实验未通过也是有效结果，不能以强行进入下一阶段作为完成标准。

## 6. Blockers

当前没有阻止文档和无模型准备的未决设计。真实执行的前置依赖为：EXP-01～04 完成、必要历史材料可安全读取／重放、服务可用、价格与余额核验及对应执行授权。旧三次未知费用保留占用，不要求先追回旧回执；但本修订出现未知费用必须按本阶段规则停止或保守处理。
