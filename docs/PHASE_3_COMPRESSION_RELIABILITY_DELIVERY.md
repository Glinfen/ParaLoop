# 压缩可靠性优化交付（2026-10-02）

CPR-01～CPR-06 的代码与 E0 无模型验证已完成。本地、腾讯云 Linux 同一套针对性回归各 **200 项通过**，lint 通过。首次启动曾被自动审批审核拒绝；用户随后明确授权，E1a-v2 已执行：六例完成、三例截断暂停，阶段未通过。一次真实 repair 尝试失败；停止分类缺陷导致应停之后仍执行三例，事后本地修复及 61 项回归通过，未付费重跑。详见[真实实验结果](PHASE_3_COMPRESSION_RELIABILITY_E1A_V2_RESULT.md)。E1b/E2 均未执行，以下启动阻塞段落保留为首次交付时的历史记录。

## 实现与验证

| 任务 | 交付内容 | 主要证据 |
| --- | --- | --- |
| CPR-01 | 抽取两次真实压缩响应，去掉 continuation 等无关信息，摘要正文不变；保留 request ID、原响应／正文／夹具 SHA 映射 | `tests/fixtures/context_builder/compression_overflow/`，`test_compression_contract.py` |
| CPR-02 | 类型化 `SummaryMeasurement`；复用严格七字段清洗与实际 `ContextBuilder` 做无副作用发布检查；区分 Provider 输出、本地内容和发布包装的估算单位 | `context/compaction.py`；包装边界、中文、转义、长路径、epoch 长度、mandatory 超限测试 |
| CPR-03 | 默认保持 `legacy_v1`，显式候选 `summary_repair_v1`；每个 intent 的 full／segment／merge 共用一次 repair 额度，独立请求身份，无 tools；成功才推进 epoch | 原失败 Fake Provider 修复成功／耗尽，软／硬压缩，多段修复后 merge 再超限，非法 JSON／tool call／截断／未知用量不修复 |
| CPR-04 | 持久化完整 repair request、来源指纹、计量与接受响应 ref；读取已提交 Provider 回执；人民币 guard 恢复既有用量和未决预留，拒绝重复身份及协议不一致 | 六个 Runtime 崩溃断点恢复；CNY reserved／settled 重启不重发、不清零费用 |
| CPR-05 | 版本化 `TrialAssessment` 与统一阶段门槛；修复成功必须关联发布，未解决内部压缩故障停止后续 trial；缺行、重复、缺回执与无法归因不显示完整通过 | 原九次只读 v2 诊断；模拟批次内部故障及未知用量停止测试 |
| CPR-06 | v2 固定阶段清单、完整 Provider binding、源码／协议／schema／题目／语料冻结；三组使用同一压缩策略；连续人民币账本承接 v1，check-only 不访问密钥或模型 | 新冻结记录、零费用预检、本地及远程回归；E1b 依赖 E1a 门槛及必要的摘要保真审查 |

Runtime 原始历史、Task Notes、TODO／执行状态仍为权威来源。修复只处理结构正确、已知用量、无工具调用且未截断的超限摘要；不截字符串凑预算、不扩大摘要上限、不更换模型或检索策略。底层 Provider／状态异常保留原类型。

新增 `context.compression.validation` 和结构化失败事件记录请求、阶段、策略、来源指纹、各项本地计量与原因，不在普通诊断事件中重复保存完整摘要。完整原响应及 repair 响应仍由 Provider 回执保存。

## 原始失败重放与证据链

| 原样本 | API 输出 tokens | 归一化 JSON bytes | 原 assistant 本地估算 | 实际发布块本地估算 | 原硬上限 |
| --- | ---: | ---: | ---: | ---: | ---: |
| agent-p01 / A | 1,601 | 6,318 | 2,167 | 2,297 | 2,048 |
| agent-p01 / B0 | 1,935 | 7,835 | 2,667 | 2,787 | 2,048 |

以上使用原摘要正文及目标 `initial-layered-1` 包装重放。旧逻辑失败仍被断言为失败；原 API 输出没有突破 2,048 的输出上限。Fake Provider 的较短修复响应可继续，第二次仍超限时不会追加第二次 repair。离线模拟不证明真实模型一定生成足够短或语义保真的摘要。

旧 B1 `agent-p01` 漏掉的两个必要证据组均位于 `tools/gateway.py`：完整证据已被工具呈现并进入已提交模型请求；原始历史在压缩后仍可回读且内容哈希一致，但最终未引用。未保留的候选正文与因果归因仍为 unknown，不能断言检索未召回，也不能仅凭这些现象断言压缩导致遗漏。本轮检索实现文件摘要未变化。

对旧九次只生成独立诊断视图：可评分仍为 A 2/3、B0 2/3、B1 3/3；`runtime_reliability_gate=false`、`stage_gate=false`。所有旧结果、轨迹、SQLite、回执和账本文件哈希均保持不变。

## E0 与工程检查

- Windows：200 项通过，335.66 秒；腾讯云 Ubuntu：200 项通过，62.02 秒。
- 九个模拟 trial 的完整批次，以及内部失败在第 4 次停止、连续三次未知用量停止的独立批次均验证通过。成功 repair 后的摘要保真审查单独保留为门槛，不以 JSON 合法代替人工语义审查。
- 请求冻结、回执提交、用量记录、接受结果、epoch 提交前后恢复均经过断点测试；CNY 缺少可信响应正文时不凭 usage 伪造成功，不重发相同请求。
- `ruff check src tests benchmarks`、`git diff --check` 通过。
- 全仓库严格 mypy **未全通过**。在隔离目录对原 v1 冻结源码复测为 98 个错误，当前为 79 个；去除行号后无新增错误签名。保留完整日志，不将历史类型问题写成通过。

## 新清单、预算与执行状态

源码 SHA：`8e481d5da5159a8381f3fa1d42a3ff2d176445be08d72c0dcc943bd75638b5ac`。

E1a-v2 固定清单为 `agent-d01`、`agent-p01`、`agent-r01` 各 A/B0/B1 一次，共九次，串行运行；16 步、600 秒、40 次工具调用、64,000 上下文及其他累计预算保持不变。部署目录为 `/home/ubuntu/PatchLoop-e1a-v2`，不覆盖 v1。默认压缩策略仍为 legacy；候选三组均显式选用新策略。

总预算继续为 **25 CNY**，承接旧占用 **0.49045772 CNY**，剩余 **24.50954228 CNY**。本轮本地开发、E0、远程回归和 check-only 没有调用真实模型，新增 LLM 费用为 **0**。每 trial 预留 2.75 CNY；九次最坏费用 24.75 CNY 高于当前剩余，因此不能保证九次均能在最坏情况下启动。runner 每次结算后再判断下一次是否可预留，不足即停，不重置总额、不释放未知用量占用。

运行前已核验 [DeepSeek 官方人民币价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)：空闲时段每百万 tokens 缓存命中 0.02 元、未命中 1 元、输出 4 元，与冻结协议一致；没有为核验另发付费探测。

自动审批审核拒绝了新 E1a-v2 的启动，理由是先前“全部实验”授权被解释为只覆盖旧九次 E1a，未明确涵盖本次重跑与仓库证据向 DeepSeek 的发送，并指出最坏费用的预算缺口。没有绕过拒绝。**本地、远程及准备归档中的 v2 授权状态均已改为 `not_granted`**，等待对本次确切清单的明确授权；远程密钥文件未创建。

E1a-v2 通过后才可评估 E1b 的其余三个开发题；E1b 仍须保留独立盲评质量门槛。E2 未准备、未授权、未执行。真实实验未执行不能预填任何通过结论。

## 交付文件

- [E0 报告](../.patchloop/compression-reliability-v2/E0-report.json)
- [本地 200 项回归](../.patchloop/compression-reliability-v2/regression.xml)、[远程 200 项回归](../.patchloop/compression-reliability-v2/remote-regression.xml)
- [原九次只读诊断及 B1 证据链](../.patchloop/compression-reliability-v2/historical-audit.json)
- [类型检查基线对比](../.patchloop/compression-reliability-v2/typecheck-comparison.json)
- [新清单与后续明确授权记录](../.patchloop/retrieval-improvement-deepseek-cny-v2/authorization.json)、[零费用预检](../.patchloop/retrieval-improvement-deepseek-cny-v2/offline-check.json)
- [首次启动阻塞历史](../.patchloop/retrieval-improvement-deepseek-cny-v2/execution-blocked.json)、[实验前交付审计](../.patchloop/compression-reliability-v2/delivery-audit.json)
- [E1a-v2 结果及费用](PHASE_3_COMPRESSION_RELIABILITY_E1A_V2_RESULT.md)、[事后修复回归](../.patchloop/compression-reliability-v2/postrun-regression.xml)
