# TODO 与上下文限制修复：E1 续跑与 v2 冻结记录

2026-09-30。服务器工作目录为 `/home/glinfen/patchloop-runtime-repair-01a0e7cd`。本记录续接 [首次修复验收](PHASE_3_RETRIEVAL_RUNTIME_REPAIR_RESULT.md)，不改写原 E0 或 `runtime-repair-v1` 的冻结结果。

## `runtime-repair-v1` E1

本轮按冻结顺序执行 `agent-d01`、`agent-p01`、`agent-r01` 的 A/B 各一次，共 6 次。模型代理由服务器通过反向 SSH 隧道访问，服务端 `/v1/models` 预检返回 HTTP 200。临时 `.env` 经加密 SSH 传送，运行退出后已删除。经本次单独授权传送的 22 份私有 gold、评审回执及离线基线文件仅用于哈希和预检，未放入模型请求。

六次尝试全部结算，共新增估算费用 **0.07853860 美元**。共享账本现有 30 条已结算记录，累计估算费用 **0.23316692 美元**，未知用量与悬空预留均为 0。冻结解析器判定 A **0/3**、B **1/3** 可评分，因此 E1 门槛未通过，E2 和 E3 均未启动。

三次已完成回答在正文末尾包含符合 schema 的 JSON，但旧解析器要求整份回答都是 JSON；这些诊断样本仍按 v1 冻结规则计为不可评分。`agent-p01` 的 B 组在完整压缩时返回了超过 1,024 token 目标、但未超请求输出上限的摘要，随后容量暂停；A 组因工具重试无进展而失败。该诊断不追改 v1 结果，也不据此开放 E2。

审计文件为 `.patchloop/runtime-repair/repair-artifacts/e1-v1-report.json`。服务器的完整 v1 快照是 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e1-v1-snapshot.tar.gz`，SHA-256 为 `2cb8e333cf76f002e766a302f9b613c121a8c5ababb6b55ee95d95ba6222d873`。

## `runtime-repair-v2` 修复与 E0

新修订仅处理上述闭环故障：最终答案允许前置正文，但末尾必须是完整且符合 schema 的 JSON 对象；完整压缩摘要按已预留的摘要容量和输出额度校验，并由 Context Builder 继续验证发布后上下文准入。A/B 检索逻辑、模型绑定、题目和 16 步／600 秒／64,000 上下文额度等既有预算未调整。真实模型窗口仍是未经验证的 binding 配置声明。

服务器按 v2 源码运行了两组回归：必需测试 **229 passed**，持久化／Provider 补充测试 **173 passed**，合计 **402 passed**；Ruff 全量检查通过。三种连续 30 步恢复 fixture 和四种受控暂停审计重新生成。v2 E0 报告通过，源码哈希为：

```text
5e94451d2dce71e89684b0d5891a46c6ae03d6a81230516fcfd349c579d115c5
```

本地 `src/` 与 `tests/` 逐文件哈希均与服务器 v2 E0 清单一致。E0 证据在 `.patchloop/runtime-repair/repair-artifacts/v2/`；新协议锁、调度、历史账本基线及余额快照在 `.patchloop/retrieval_experiment/revisions/runtime-repair-v2/`。`protocol-lock.json` 的 SHA-256 为 `40b302dfde984f6c23f770b16c043f0d420b4b845dfc13f70bb330532dc79f05`。服务器共享账本是权威副本；本地旧账本不得回写服务器。

## v2 E1 安全停止断点

用户明确批准了仅限 v2 E1 的续跑：原冻结开发题中每仓库一道、A/B 各一次，最多 **6 次**；单次上限 1.5 美元，新增六次理论上限 9 美元，开发／正式／总账上限仍为 27／72／100 美元。费用按用户确认的既有冻结单价透传估算。授权记录保存在 `.patchloop/retrieval_experiment/revisions/runtime-repair-v2/authorization-E1.json`。依据 [修复计划](PHASE_3_RETRIEVAL_RUNTIME_REPAIR_PLAN.md) TASK-07，v1 授权未被复用。

运行按预设的未知用量停止条件在第 **3/6** 次后停止：

| 题目 | 组别 | 状态 | 可评分 | 已报告的估算费用 |
| --- | --- | --- | --- | ---: |
| `agent-d01` | A | 完成、已结算 | 否 | 0.02007372 美元 |
| `agent-d01` | B | 完成、已结算 | 是 | 0.02101372 美元 |
| `agent-p01` | B | 暂停、用量未知 | 否 | 已知部分 0.0146818 美元；另有一次请求无法确认 |

最后一次请求 ID 为 `provider-request-5deb2b6cfc8ce2f20021f45bbae52b4264c2233a1ea261d8a5586372fadc7fbd`，本地 attempt ID 为 `attempt-bdd0e06c09a44f919b3e81fb31074e03`。请求已发出，时间为 **2026-09-30 02:45:57–02:46:57 UTC**；记录显示 `timeout`、响应流未完整结束、无 response/usage 回执。该 attempt 的内部预算预留为 0.03699665 美元，**不是已确认的实际费用**。共享账本中 `development:runtime-repair-v2:agent-p01:1:B` 保持 `unknown`；不得把它按已结算或零费用处理。其余 `agent-p01` A 和 `agent-r01` A/B 均未启动，E1 未完成，E2/E3 未启动。

机器证据为 `.patchloop/runtime-repair/repair-artifacts/v2/e1-v2-stop-report.json`、`e1-v2-results.json` 和 `e1-v2-ledger-snapshot.json`。服务器权威状态连同 E0、协议锁已快照为 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e1-v2-stop-snapshot.tar.gz`，SHA-256：`3a059e630c05f20ea1ca2e8fb37ebdf6b6770ae4c4ef79565cac47f47676b6ac`。任务进程已退出，临时 `.env` 已删除。

当时不能继续发起模型请求。恢复前须从代理侧核对此请求的完成和计费情况，用可信回执消除未知用量并审查已发请求的重试风险；随后重新核对账本、源码锁、阶段授权与停止门槛。不能通过重置账本或直接重跑该样本绕过断点。

## 代理费用对账与 `runtime-repair-v3` 待执行材料

用户随后提供代理日志截图：`gpt-5.6-luna` 请求 ID `99a67685`，北京时间 **2026-09-30 10:46:56**，持续 **60.02 秒**，状态为失败／`client_cancelled`／`context canceled`，显示 **0 Tokens、0.00 美元**。时间、模型和时长与本地唯一未结算 attempt 对应。用户明确确认这条 0.00 美元是最终代理计费记录，不会补记费用。截图在本地 `.patchloop/runtime-repair/repair-artifacts/v2/proxy-timeout-evidence.png`，SHA-256 为 `95f0dffc74e02b1fcf2d188110bdc89e0ab98f82feeca814f9f8f88fe599a75f`；截图含代理账号标识，未传往服务器。

对账记录为 `.patchloop/runtime-repair/repair-artifacts/v2/proxy-usage-reconciliation.json` 和 `proxy-reconciliation-completion.json`。服务器在核对旧账本哈希及原始停止快照后，仅将 `agent-p01` B 的账本状态从 `unknown` 改为 `settled`，保留前面已报告的 **0.0146818 美元**，最后一次失败请求新增费用为 **0**。原始 v2 任务、结果行、Provider attempt 及停止报告均未改写。对账后共享账本有 **33 条已结算记录**，累计估算费用 **0.28893616 美元**，无未知用量或悬空预留。v2 E1 仍是已停止的失败批次，不能在原目录接着运行。

非流式模型响应在 60 秒空闲读取期限处被客户端取消，与代理日志的 60.02 秒吻合。新修订把 `providers.toml` 的空闲期限设为 **120 秒**、单请求总期限设为 **180 秒**，仍在原 **600 秒任务上限**内，且自动重试保持 **0**。模型、题目、A/B 检索逻辑及 token／美元上限未改变。这是针对超时的配置修复，不宣称已在真实模型上验证新的时限。

服务器以 v3 源码重跑原 E0 回归：**229 + 173 = 402 passed**；配置修正后另有 **13 项 Provider 配置测试通过**，Ruff 检查和格式检查通过。v3 E0 报告及协议锁已生成，本地源码和测试逐文件哈希与服务器一致。源码哈希为 `83879b2fd41558eeaae079e0c20a282cb2638630d3e1febbac623f32d6798432`；`protocol-lock.json` 的 SHA-256 为 `00296fe9d68b4b2d4903c5fb7505954fac7b106ccc0aa7ca40cf4dab0ab11484`。证据分别在 `.patchloop/runtime-repair/repair-artifacts/v3/` 和 `.patchloop/retrieval_experiment/revisions/runtime-repair-v3/`。

**当时断点为 v3 E0 完成、v3 E1 尚未启动。** `.patchloop/runtime-repair/repair-artifacts/v3/authorization-E1-draft.json` 的 `approved=false`。拟议 v3 E1 使用原冻结三道开发题，A/B 各一次，最多新增 6 次、单次上限 1.5 美元、新增理论上限 9 美元；开发／正式／总额继续为 27／72／100 美元。v1、v2 的失败结果保留为诊断历史，不作为 v3 样本。依据计划的修订授权规则，取得明确匹配 v3 的 E1 授权前，不发模型请求；E2／E3 也不在本次范围内。

## `runtime-repair-v3` E1 与 `runtime-repair-v4` 待执行材料

用户随后明确批准仅执行 v3 E1。服务器按冻结顺序完成 6 次尝试，全部用量已结算，无未知用量和批次内停止信号；临时 `.env` 和反向隧道在退出后均已移除。v3 新增估算费用 **0.09215268 美元**，共享账本现有 **39 条已结算记录**、累计估算费用 **0.38108884 美元**。冻结解析规则判定 A **3/3**、B **0/3** 可评分，因此 E1 门槛失败，E2／E3 没有启动。机器报告为 `.patchloop/runtime-repair/repair-artifacts/v3/e1-v3-report.json`，六条原结果和账本只读副本保存在同目录。服务器运行快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e1-v3-snapshot.tar.gz` 的 SHA-256 为 `6102d492e6a19abf620b2737331c804e500dcce3e1edeff37f397fb8bdd54a96`；变更前完整 v3 源码快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-v3-source-snapshot.tar.gz` 的 SHA-256 为 `79eacbfa2bbe359a02d938c1ab32ff629d9c3a400cf125877fd00a2ca4fe60be`。

只读诊断发现，B 组 `agent-d01` 与 `agent-r01` 均已正常完成，并在回答末尾提交了**符合 schema 的 Markdown 围栏 JSON**，但 v3 解析器不接受末尾代码围栏；`agent-p01` B 组则在 `read_file` 预算耗尽后重复失败并达到工具组重试上限。诊断性地使用新解析器读取 v3 原文会得到 A 3/3、B 2/3；**这不追改 v3 冻结结果，也不开放 E2**。

v4 只扩展最终答案提取，使末尾 `json` 围栏内的完整 schema 对象可评分，继续拒绝无效 schema 和围栏后的正文。工具预算、A/B 检索逻辑、模型绑定及 v3 的 120／180 秒超时配置均未扩大。针对性测试 **16 passed**；服务器完整 E0 为必需回归 **230 passed**、补充回归 **173 passed**，合计 **403 passed**，Ruff 和格式检查通过。v4 冻结源码哈希为 `af588a10b396e04a22b6f80ac6136a7f51cdabcf53b433d68571277a9c33f827`，`protocol-lock.json` SHA-256 为 `a113970c7d06d94768f314b142d0c651cce6a01bdd83468102b9340b50b7786e`。证据在 `.patchloop/runtime-repair/repair-artifacts/v4/` 和 `.patchloop/retrieval_experiment/revisions/runtime-repair-v4/`。

**当时断点为 v4 E0 完成、v4 E1 尚未启动。** 授权草稿 `.patchloop/runtime-repair/repair-artifacts/v4/authorization-E1-draft.json` 仍为 `approved=false`。如需真实重跑，必须取得匹配 v4 的 E1 授权；拟议范围仍为三道开发题 A/B 各一次，共最多 6 次，单次上限 1.5 美元、新增最多 9 美元，开发／正式／总上限保持 27／72／100 美元。此前各修订的失败或成功样本均不合并成 v4 样本。E2／E3 不在此授权范围内。

## `runtime-repair-v4` E1 通过与 E2 待授权断点

用户明确批准仅执行 v4 E1。服务器按冻结顺序完成 6 次尝试，全部用量已结算，未知用量和悬空预留均为 0。冻结门槛函数返回 **A 3/3、B 2/3 可评分，内部可靠性故障 0**，因此 v4 E1 通过。唯一不可评分的尝试是 `agent-p01` B 组，归因为模型回答失败；其费用同样已结算。“可评分”只表示回答闭环，不表示证据正确。v4 E1 新增估算费用 **0.07413560 美元**，共享账本现有 **45 条已结算记录**、累计估算费用 **0.45522444 美元**。E2、E3 均未启动。

机器报告为 `.patchloop/runtime-repair/repair-artifacts/v4/e1-v4-report.json`；六条原结果及账本只读副本为同目录的 `e1-v4-results.json`、`e1-v4-ledger-snapshot.json`。服务器快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e1-v4-snapshot.tar.gz` 的 SHA-256 为 `38000174f5928cc1af9e936e211aa2a8963d5d8eebf7e19d64d5236856d5c5dc`。实验进程、临时 `.env` 和本轮反向隧道均已退出或删除。

**当时断点为 v4 E1 完成、E2 待授权。** 冻结 E2 调度为 `agent-d02` A/B、`agent-p02` B/A、`agent-r02` A/B，共新增 6 次；不重跑或挑选 E1 样本。开发阶段已结算费用 **0.45522444 美元**，距 27 美元上限尚余 **26.54477556 美元**，正式阶段的 72 美元预留不被占用。`.patchloop/runtime-repair/repair-artifacts/v4/authorization-E2-draft.json` 的 `approved=false`，仅供审查；拟议新增上限仍为单次 1.5 美元、六次合计最多 9 美元，沿用 27／72／100 美元阶段／正式／总账上限和既有停止条件。v4 E1 授权不包括 E2；取得匹配的 E2 授权前不发模型请求。E3 仍需完整开发集与独立盲评门槛，当前没有授权。

## `runtime-repair-v4` E2 运行与独立盲评完成

用户明确授权仅执行 v4 E2。服务器按原冻结顺序完成另三道开发题的六次尝试，未重跑 E1 样本。`agent-d02` A/B、`agent-p02` B、`agent-r02` A/B 正常完成并有可评分最终答案；`agent-p02` A 归因为模型回答失败、不可评分，但用量已结算且没有触发内部停批。并入 E1 后，完整开发集共 12 次，冻结运行门槛函数返回 **A 5/6、B 5/6 可评分，内部可靠性故障 0**。这只确认运行闭环，不判断证据是否正确。

E2 新增估算费用 **0.07515452 美元**；共享账本现有 **51 条已结算记录**、累计估算费用 **0.53037896 美元**，未知用量和悬空预留均为 0。距 27 美元开发阶段上限尚余 **26.46962104 美元**；72 美元正式阶段预留未被占用。临时 `.env` 已删除，实验进程与本轮反向隧道已退出。

服务器运行 `score_retrieval_agent.py prepare`，生成 12 例乱序、隐藏 A/B 身份的 `blind-review.json`，并单独留存 `blind-key.json`。经用户明确授权，新上下文的独立 Agent 仅凭匿名包逐例复核，12/12 例均给出结论、无未决项，写入 `blind-review-provenance.json`；原包除 `review` 字段外没有改动。冻结 `finalize` 和 `report` 校验哈希与 provenance 后揭盲：A/B 证据正确率分别为 **0.50／0.55**，各有 **3/6** 例达到完整成功条件，无新的错误确定性陈述。结合 A/B 各 5/6 可评分及内部故障 0，**v4 E2 总门槛通过**，选定对比 `A_B`，报告决策为 `eligible_for_authorized_E3`。这只是六组成对开发题的观察结果，不构成显著性结论，也不自动授权 E3。

盲评来源记录为 `agent:blind_review_v4_e2`、会话 `/root/blind_review_v4_e2`，访问审计为自报；复核者只读匿名包，未独立打开包外引用代码。Agent 评判不是人工真值。评审未通过实验模型代理发起新请求，其费用未列入提供方实验账本。

机器审计报告、评分报告、逐例评分、评审来源记录及结果／账本只读副本保存在 `.patchloop/runtime-repair/repair-artifacts/v4/`，文件依次为 `e2-v4-report.json`、`e2-v4-score-report.json`、`e2-v4-scores.jsonl`、`e2-v4-blind-review-provenance.json`、`e2-v4-results.json`、`e2-v4-ledger-snapshot.json`。服务器盲评前快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e2-v4-snapshot.tar.gz` 的 SHA-256 为 `f6c393755580e4c44c7050519bcc42bcc2c4e2b45de093b80ab6bad340bec028`；最终快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e2-v4-final-snapshot.tar.gz` 的 SHA-256 为 `63b39b648b869e6d5eee34d748887542a88ad7e1259ccab5dada39d691ce053f`。原始／已评盲评包及揭盲键的 SHA-256 分别为 `67404c9e52c9eeff60748c239702ecf648b937f797a96be959c917251c11c72c`、`e3d3c7e0675e40f8d274d6e02106bfe0d5315d1ae7d38d46ab2a85953dda14b9`、`fea85903eee2d8e89ccb4514772d3d1bed2191de9e188499b8c0596c3898a4b1`。这些状态文件允许后续从断点继续，无需重复 E1/E2 模型尝试。

E3 的只读运行记录审计见 `.patchloop/runtime-repair/repair-artifacts/v4/e3-readiness-audit.json`：冻结调度为 12 道 Agent 保留题、48 次 A/B 尝试；服务器运行结果中匹配的尝试为 0、共享账本中 holdout 项为 0，也没有保留集运行目录或 v4 E3 授权文件。此检查能确认**未在当前服务器运行记录中执行**，不能单凭文件缺席证明题面从未在其他上下文暴露或用于调参；题面暴露状态仍待独立确认。

**当时断点：v4 E2 全部门槛通过；E3 未启动，也未获授权。** 进入 E3 前仍须核实 Agent 保留集未暴露，并取得匹配 v4 E3 的独立用户授权；不能把 E2 授权扩展到 E3。

## `runtime-repair-v4` E3 首次请求停批及零费用对账

用户回复前述 E3 复合授权问题“授权E3”；E3 授权文件记录了该回复所依据的未向实验或调参流程暴露保留题的确认、只读运行记录审计、冻结 A/B 对比、48 次尝试以及单次／正式／总账 1.5／72／100 美元上限。服务器预检验证 v4 源码锁、E2 评分哈希和 51 条已结算账本后，经临时 SSH 反向通道发起 E3。第一条 `agent-d03` B 组请求在 **2026-09-30 06:08:27 UTC** 返回 HTTP 503；Provider attempt 显示请求已发出，但没有可用用量回执。runner 将原始结果记录为 `running`、`unknown_usage`、`stop_batch=true`，账本对应项标为 `unknown`，随即停止；其余 **47 次未启动**。临时 `.env` 已删除，反向通道已关闭。

用户随后说明“E3首条HTTP 503前就已经没额度了，那一条消息费用为0”。据此只做财务对账：在核对原始账本 SHA-256、请求 ID、唯一未知项和停批快照后，将 `holdout:runtime-repair-v4:agent-d03:1:B` 从 `unknown` 改为 `settled`，费用保持 **0 美元**。共享账本现有 **52 条已结算记录**，累计估算费用仍为 **0.53037896 美元**，无未知用量或悬空预留。没有独立代理回执截图，本次零费用依据为用户对这条具体请求的直接确认；不据此声称服务器当时拿到了模型用量回执。原始结果、轨迹与停批判定完全未改写，也没有新增模型调用。

原始停止报告、零费用对账记录、结果及对账后账本副本见 `.patchloop/runtime-repair/repair-artifacts/v4/e3-v4-stop-report.json`、`e3-v4-zero-cost-reconciliation.json`、`e3-v4-results.json`、`e3-v4-reconciled-ledger.json`。服务器对账前快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e3-v4-stop-unreconciled.tar.gz` 的 SHA-256 为 `09d18a1cc6dd1d6d1db34715b5eb6fbeddbf43c21b9048dac3f12ba00414c410`；对账后快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e3-v4-reconciled.tar.gz` 的 SHA-256 为 `6610a819ca300c92fc8a6f212519ce5130bd568183b042f5878b3121c3b01162`。

**当前断点：v4 E3 因首条请求用量未知触发原协议停批，事后费用已对账为零；完整保留集没有结论。** 原计划要求 E3 只运行一次锁定批次，触及停止条件即整批停止分析；runner 也拒绝含 `stop_batch=true` 的批次续跑。额度恢复不授权改写这条原始失败或重发该题。要继续取得有效保留集结论，必须先另行冻结新的续跑协议和样本／授权范围，并保留 v4 停批结果作为失败历史。

## `runtime-repair-v5` 零 Token 恢复批次 E0 已冻结

用户又明确确认 v4 E3 首条 HTTP 503 的最终记录是 **0 Tokens，且未进入上游模型推理**。确认原文、请求 ID、v4 停批报告与零费用对账的哈希已写入 `repair-artifacts/v4/e3-v4-zero-token-confirmation.json`。这是用户对代理记录的直接确认；没有独立代理回执截图。按 [零 Token 续跑方案](PHASE_3_RETRIEVAL_E3_ZERO_TOKEN_RECOVERY_PLAN.md)，v4 批次保持停止，v5 重新预注册一个独立的完整 E3 批次，不把 v4 的零推理拒绝计入 v5 的 48 个样本。

v5 仅修改协议冻结与运行入口，使其接受这一条经哈希绑定的零推理旧保留集记录，并拒绝任何额外旧保留集记录。v4 源码清单中除 `retrieval_runtime_repair.py`、`freeze_retrieval_runtime_repair.py`、`run_retrieval_agent.py` 三个编排文件外逐项保持相同；冻结模型绑定、A/B 检索逻辑、Runtime 参数、12 道保留题、24 个配对 block、E2 盲评决策及 1.5／72／100 美元上限均未变化。v5 源码哈希为 `242ba98d0865067b3794b7b4f222cdb89954511532ed30cf5c0132a1c9b62bb1`。

服务器 E0 必需回归 **233 passed**、补充回归 **173 passed**，合计 **406 passed**；另有 7 个确定性运行时检查通过。Ruff 检查与四个本次修改文件的格式检查在本机通过，本机与服务器的完整源码哈希一致；服务器环境没有 Ruff 可执行文件。三个修复前诊断文件从 v4 E0 复制到 v5 E0，仅作不变的基线证据。`repair-artifacts/v5/e0-report.json` 给出 `passed=true`、406 个测试用例、无失败，SHA-256 为 `889987ccaed1b33842c572c3f596ebe2459836b545d11034a21192fb8ade14b8`。

v5 的新协议锁经服务器 `verify_recovery` 校验通过，`protocol-lock.json` SHA-256 为 `c8f6cf32daf324811bb0e9dd064b441117cd50d0c9c6251c50a422c6d65837e0`。共享账本仍为 **52 条已结算记录、累计 0.53037896 美元**，无未知用量或预留项。`repair-artifacts/v5/authorization-E3-draft.json` 的 `approved=false`，SHA-256 为 `c4f93bf2be51244f040a23f04136b42faca89dca1d98c2a8eeb402e7af35dc5a`；服务器运行入口用此草稿预检，明确拒绝“需要显式批次授权”，未进入 Provider。没有 v5 运行目录；服务器 `.env` 不存在，也没有活动的实验 runner。服务器 E0 快照为 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-v5-e0-snapshot.tar.gz`，SHA-256 为 `a08af88f772cca33b1c9e45e41b2d1a728605f6f085f3930d0eb8f9b8abe2a41`；快照包含源码、协议锁、账本、结果与审计材料，66 MB 语料及 556 MB 索引仍保留在服务器原隔离目录，未并入压缩包。

**当前断点：v5 E0 与新锁已完成，v5 E3 尚未获授权、尚未发送模型请求。** 新批次拟在用户单独批准后按冻结顺序最多执行 48 次 A/B 尝试，每次不超过 1.5 美元，新增正式阶段不超过 72 美元，共享总账不超过 100 美元；未知用量、内部可靠性故障或其他原停止条件仍立即停批。v4 E3 授权不继承到 v5；需要与 v5 锁和上限匹配的新授权记录。

## `runtime-repair-v5` E3 第 12 次未知用量停批

用户在完整 v5 E3 授权问题后回复“授权V5的所有账单”。授权记录将其限定为提问中明确的 **v5 E3 一次冻结批次**：最多 48 次新模型尝试、单次不超过 1.5 美元、新增正式阶段不超过 72 美元、共享总账不超过 100 美元，沿用原停止条件和冻结单价；不扩展到后续修订。服务器 `verify_recovery` 与授权匹配检查通过，临时反向通道的只读 `/v1/models` 预检返回 HTTP 200 且列出冻结模型，未发送生成请求。授权文件 SHA-256 为 `8482549180d5487cb087d405700a26fab1181fc11dd0ba3ecf9ef9c69706a36d`。

服务器按冻结调度启动 v5 E3。前 **11/48** 次尝试均完成并有可核对用量，新增加已结算估算费用约 **0.14652496 美元**。第 12 次 `agent-d05` 第 2 轮 B 组在任务内已有 **0.00885308 美元**可知费用后，又于 **2026-09-30 08:32:57–08:33:08 UTC** 发出请求 `provider-request-22150e1679daf3481cc5a6a0231eb6b9142a8b23799c3b3ab7e45ec73e5cccef`（attempt `attempt-1e58513d726844c3bc6dead9cece4346`），代理返回 **HTTP 502**。此最后请求没有完整用量回执，不能将 0.00885308 美元当作它的费用或假定它免费。runner 将该任务原结果保留为 `running`、`unknown_usage`、`stop_batch=true`，共享账本相应条目标为 `unknown`，并立即退出；其余 **36 次未启动**。v5 E3 没有完整保留集结论，不得以 11 条完成样本挑选性下结论。

原结果、原轨迹、未对账账本副本与停批报告分别保存在 `.patchloop/runtime-repair/repair-artifacts/v5/e3-v5-results.json`、`e3-v5-stopped-trace.jsonl`、`e3-v5-ledger-unreconciled.json`、`e3-v5-stop-report.json`。停批报告 SHA-256 为 `c8c4c80ef1fab44fdaa95c6fe2095a666f24a3a81f8836bb4907f14fd3ca26d9`；服务器未对账原始快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-e3-v5-stop-unreconciled.tar.gz` 的 SHA-256 为 `2cc6de185ed1b5deb217617495aa3efb5ac5bc3f360c611c4acfd892a5d3201c`。临时 `.env` 已删除，反向通道已关闭，实验进程已退出。

**当前断点：v5 E3 已按未知用量条件停批；需要代理的最终 Tokens／费用回执来对账，不能在 v5 原批次继续发送。** 既有 11 条已结算结果和失败原件均保留。即使失败请求最终为零费用，仍须单独处理停批批次及保留集有效性，不能仅修改账本后直接恢复 v5。

## v5 停批后的仓库检索诊断（不作为正式 E3 结论）

用户明确希望将注意力放在仓库检索功能，而非继续追查这一小额代理账单。于是保留未知账本项与原停批状态，**不假定最后请求费用为零，也不再要求账单回执**；只对已完成轨迹做无模型、机械性检索诊断。脚本与结果为 `repair-artifacts/v5/diagnose_partial_retrieval.py`、`partial-retrieval-diagnostic.json`，后者 SHA-256 为 `a15024d56f39cda508fa85f0d5084836d98dba9c4cdc54aae6fa3dca82a22c4a`。此步骤没有新模型调用、没有更改任务原结果，也没有给未完成样本打分。

11 条已完成尝试**全部来自 Django 一仓库**，其中只有 5 组 A/B 完整配对。11/11 个最终答案可解析，引用路径和行号的机械校验均有效，未触及工具预算上限。按冻结 gold 检查“所需证据曾在工具结果中呈现且最终答案引用”的完整覆盖，A 为 **5/6**、B 为 **4/5**；只看 5 个完整配对，A **5/5**、B **4/5**。B 的 5 条轨迹中只有 3 条实际调用了增强检索 `search_code`，其余仍使用 `search_text`／`read_file`。B 组实现只是额外提供 `search_code`，未强制模型调用；因此本段观察同时受到工具采用率影响，不能把未采用增强工具的 B 样本当成索引检索质量的直接测量。这些数值只说明证据可见性与引用，不包含独立盲评的主张正确性；Django 前段样本也不能代表 PatchLoop、Requests 或整个 48 次批次。

跨仓库的完整开发集 v4 E2 曾经取得 A、B 各 **3/6** 的完整成功、证据正确率 **0.50／0.55**，只够通过既定 E3 入场门槛，未展示稳定的 B 优势。更早的离线保留集 B 命中较高，但 A 的整串子串查询与 B 的拆词查询契约不同，且 B 所有题均触发结果预算截断；该离线比较不能单独证明增强索引优于合理改写的基础工具链。结合本次不完整 E3，**现有证据不足以判定增强检索应成为默认方案**。仓库检索能在部分真实 Agent 任务中呈现并被引用，增量收益与跨仓库稳定性仍未验证。

## `runtime-repair-v6-diagnostic` 完成剩余 36 个位置

用户随后要求继续实验，并明确不再让小额代理账单问题阻断仓库检索测试。v5 原始停止结果、未结算共享账本及其哈希保持不变。另建 `runtime-repair-v6-diagnostic`，只运行 v5 冻结调度中**从未启动的 36 个位置**；第 12 次 HTTP 502 失败不重发，并保留为失败。v6 使用单独账本与运行目录，允许未知用量作为原始事实继续记录，但仍保留每次、阶段和总量的既有上限。因本次是在看到 v5 部分结果后修订续跑协议，**v5＋v6 仅是探索性诊断，不是原计划的一次性确认性 E3**。

服务器 E0 必需回归 **235 passed**、补充回归 **173 passed**，合计 **408 passed**，另有 7 项确定性检查；本机 14 项协议测试和 Ruff／格式检查通过。v6 冻结源码哈希 `8fad2bba8c009a48e6bda823dc6d6a779261d24d2877c05a4ee39ac88c1e1d3c`，协议锁 SHA-256 `dcbb38b4e0b53e702104f8be6faeee39dd4b339c20b826372030116eace42513`。E0 报告和本次授权分别在 `.patchloop/runtime-repair/repair-artifacts/v6/e0-report.json`、`authorization-E3.json`。

v6 的 **36/36 个新位置均已有原始结果**：25 个正常完成，10 个归因为模型回答失败，1 个代理请求失败且用量未知。结合 v5 的 12 个位置，共 48 个冻结位置中有 **36 个完成、10 个模型回答失败、2 个代理未知用量失败**。10 个模型回答失败均触及冻结的 40 次逻辑工具调用上限；这提示工具使用效率和预算配置值得单独研究，不能把失败全归于检索索引质量。两次未知用量仍原样保留；`running` 是失败请求的持久化状态，**不表示有实验进程仍在运行**。v6 单独账本有 35 条已结算、1 条未知。v5 原始共享账本 SHA-256 仍为 `95c2196cc4357bb37f30ebfafab9c0e9811789cbad4cffaec050154ba1e2ae37`；v6 结果与单独账本 SHA-256 分别为 `87ed41f1a77261ecade7aede94843c17752000211e8dcb802f377aac7ccfe632`、`ad0cdb028782dbc9d6d35666cd52ded3711b547f6efe48764b173d8abd3787f2`。原始副本在 `.patchloop/runtime-repair/repair-artifacts/v6/e3-v6-results.json`、`e3-v6-ledger.json`。

无模型的机械检查按冻结 gold 核对所需证据是否出现在工具结果中且被最终答案引用。A 在 24 个分配中有 **16 个完整覆盖**，B 为 **10 个**；A 有 1 个已完成样本的 `context.tool_batch` 呈现记录无法 JSON 解析，单列为**无法机械检查**，未算作成功或失败。24 个 A/B 配对中，双方完整覆盖 10 个、仅 A 完整覆盖 6 个、仅 B 完整覆盖 **0 个**、双方均未完整覆盖 7 个，另 1 个为 A 无法检查且 B 未完整覆盖。B 在 24 次中有 **15 次**实际调用 `search_code`，共 26 次。各仓库完整覆盖为 Django A 7/8、B 6/8；PatchLoop A 4/8（另 1 次无法检查）、B 2/8；Requests A 5/8、B 2/8。A/B 各有 8 次触及冻结的逻辑工具调用上限，答案失败在 B 侧更多。此处只统计**证据可见且被引用**，不等于引用支持的主张正确，也没有为 v6 启动独立盲评。不能据此宣称统计显著性或完成原计划的正式 E3；现有数据没有支持把增强索引检索改为默认。

机械诊断原件 `.patchloop/runtime-repair/repair-artifacts/v6/aggregate-retrieval-diagnostic.json` 的 SHA-256 为 `8ba455ca420c6161d9b85bfdfbad45baee4bb29b6c7e9f9fc9177c84e8c46f86`；最终机器报告为同目录 `e3-v6-diagnostic-final-report.json`。服务器运行前快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-v6-diagnostic-pre-run.tar.gz` 的 SHA-256 为 `bd26ee7283fb86d3479526047888f63d34672599b1151c14df6e0730832a5b46`，运行完成后的原始快照 `/home/glinfen/patchloop-runtime-repair-01a0e7cd-v6-diagnostic-run-complete.tar.gz` 为 `2eb4a49c5e07e755db15c3d9758d8c327c821cf23cd8c408a1a46f2bfa8f0940`。服务器临时 `.env` 已删除，runner 已退出。**本轮实验已结束；若将来仍需确认性结论，需要新设计和重新冻结的评测，而不能把这次探索性拼接改称正式 E3。**
