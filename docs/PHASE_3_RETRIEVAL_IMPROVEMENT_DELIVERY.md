# P3-04 检索改进：本地交付与服务器交接

日期：2026-10-02。依据：[改进与后续实验方案](PHASE_3_RETRIEVAL_IMPROVEMENT_PLAN.md)。

状态：本地实现、212 项回归、三仓库性能矩阵、15 次修改测试和 360 条离线比较均已完成，候选离线门槛通过。待开启服务器补齐旧实验原始证据。没有执行真实模型调用，没有生成付费执行授权，也没有更改全局默认策略。

## 实现与兼容边界

| 任务 | 本地交付 | 后续依赖 |
| --- | --- | --- |
| RET-01 | 48 次旧运行的只读诊断入口、逐证据组来源与缺失清单；坏 JSON 按单条处理；区分准备、发送和已提交响应；支持历史分页正文映射 | 完整旧 trace、逐题结果与冻结请求回执仍需服务器 |
| RET-02 | `RepositorySearchSession` 接入生产工具和新 B0/B1；内容校验、工作区隔离、原子写入、缓存降级、构建及查询竞争检测 | 本地资源与性能数值见下节；未替代 Linux 环境验收 |
| RET-03 | 可选 `evidence_v1`，范围约束、精确符号模式、候选资格、无匹配及覆盖范围说明、每文件至多两个符号 | 不宣称通用中文理解或精确调用图 |
| RET-04 | 独立符号范围与真实片段范围、最多两个八行窗口、内容摘要；整批保真裁剪与轮流分配；完整路径和历史引用 | 超大证据单元可被整体省略，不把缺失正文算作证据 |
| RET-05 | 持久化逻辑调用计数；30/36 次提醒；重复成功发现提醒；40 次调用或最后一步进入收尾；保留输出及估算费用余量 | 收尾仍受原步骤、时间、token、费用和未知用量限制 |
| RET-06 | 独立负例、生命周期回归、四组内部消融、题面线索查询比较、资源测量脚本 | 数值及候选门槛见后续测量记录 |
| RET-07 | 新修订的候选锁、未授权调度草案、历史汇总账本与批次停止条件检查 | E1/E2 未执行；新 E2 题目及独立复核尚未完成 |
| RET-08 | 基础实现和候选收益分别记录 | 没有有效 E2，不推广候选默认策略 |

### 索引生命周期

索引 schema 为 2，保存 Python AST 解析器版本、规范化根目录、文件清单及内容摘要。同一份 bytes 用于摘要、编码声明解码和 AST 解析。构建后重新检查文件清单与摘要，查询后再次校验；普通工作区出现竞争时最多重新获取一次，持续变化返回 `repository_changed`。冻结语料传入整体摘要，任何漂移均拒绝。

工具实例最多保留一个工作区的 snapshot/searcher；切换根目录释放旧缓存，不建立全局多仓库常驻池。暖查询仍扫描并读取内容作校验。损坏或版本不兼容的磁盘缓存由新实例重建；已有有效内存缓存无需为了读取损坏的派生文件而丢弃。写盘失败保留内存结果，并记录降级原因。

旧 `ExperimentSearchCodeTool` 保留为历史适配器；新 `SharedExperimentSearchCodeTool` 为 B0/B1 复用生产生命周期。旧语料、授权、账本和成绩未被改写为本轮结果。本轮工作区原有大量未提交修改，交付保留其状态，没有混合提交这些变更。

### 查询、呈现与评分协议

`retrieval_profile` 和 `exploration_policy` 默认为 `legacy_v1`，默认字段不进入旧序列化。`evidence_v1` 需要 `bounded_v1` 保真呈现；两者要求 `append_only + layered_v1 + recovery_v1`，有界探索限于只读权限。恢复配置摘要包括这些字段，不能在恢复同一请求时替换策略或工具声明。

新搜索只接受有查询关联的候选，文件类型和最近访问分不能单独使候选入选。符号模式按原始名称或限定名精确匹配，不静默回退。结果明确仅覆盖 Python，并报告解析失败；无匹配不表示整个仓库不存在答案。

呈现仍限制为整批 4,000 估算 tokens / 16,000 字符。先保留每个工具的最小身份，再轮流分配完整编号行或完整片段；不足时省略说明、片段或命中，不截短路径、符号名、ID 或摘要。`read_history` 映射只计入本页完整包含的源输出行；完整 JSON 也可通过连续页及内容摘要验证后恢复。历史正文不被描述为当前工作树正文。

最终全量检查发现安全过滤会改写部分源片段（包括源码中的 `secret = …`），使原内容摘要与呈现正文不再相符。现已在安全过滤后验证片段摘要，不匹配时整体省略该片段，并记录省略数量和原因；不重算摘要把改写文本伪装为原文，也不放宽安全过滤。独立回归覆盖脱敏和不可信指令过滤。首次失败报告保留在 `offline-final`，最终验收使用后续的 `offline-final-02`。

`evidence_v1` 评分绑定请求 ID 和输入指纹，只有对应已提交响应的投影可证明模型可见性。仅有 `tool.completed` 或 `context.tool_batch` 不能证明可见。历史 `legacy_v1` 评分仍保留为兼容入口；新分析不反向修改旧成绩。主张正确性仍需独立盲评。

### 有界探索

计数来自持久化结果，并按 call ID 去重；恢复回放不再次执行或计数。同轮越界调用留下拒绝记录。提醒只陈述已消耗预算、成功读取路径和历史引用，不使用 gold。连续三次相同规范化发现调用且输出及资源摘要相同时，最多提醒一次，仍允许必要重查。

保留最后一个模型步骤；达到工具上限或进入最后一步时，追加收尾指令，保持冻结工具声明。最终请求若仍返回工具调用，取消未执行 Effect 并结束，不发起另一轮模型请求。输出预留上限为 8,192 tokens，同时不超过模型配置及任务输出额度；费用预留按当前输入、下一批最大工具呈现及最终输出估算。容量或费用不足时如实停止，不扩张原预算。

## 本地验证

使用仓库 `.venv/Scripts/python.exe`：Python 3.12.13、Pydantic 2.13.5。系统 Python 环境不作为本轮验收环境。

- 方案指定测试加新增回归：147 项通过。
- 补充 CLI、Session 序列化兼容和历史回读测试：65 项通过。
- `ruff check src/patchloop tests benchmarks` 通过。
- 没有调用服务器、真实 Provider 或读取 `.env`。

旧压缩测试中四项固定请求次数断言，在改动前保存的 `final-formatted.tar.gz` 源码上也会失败。已将它们改为检查协议允许的请求数量范围、没有重复请求输入，以及恢复只新增一次最终调用；保留了 epoch 切换、用户输入和历史结果不重复等断言。

验证产物位于 [本地结果目录](../.patchloop/retrieval-improvement-v1/)。最终指定回归记录为 [regression-final-02.xml](../.patchloop/retrieval-improvement-v1/regression-final-02.xml)，补充记录为 [compatibility.xml](../.patchloop/retrieval-improvement-v1/compatibility.xml)。

复现入口如下，输出目录必须尚不存在，避免覆盖本轮冻结记录。性能矩阵应单独运行，避免与测试或其他重负载任务并发。

```powershell
.venv/Scripts/python.exe -m benchmarks.measure_retrieval_improvement --output .patchloop/retrieval-improvement-recheck/lifecycle --rounds 5
.venv/Scripts/python.exe -m benchmarks.measure_retrieval_improvement --mutations --output .patchloop/retrieval-improvement-recheck/mutations --rounds 5
.venv/Scripts/python.exe -m benchmarks.run_retrieval_improvement --output .patchloop/retrieval-improvement-recheck/offline
```

这些命令使用本地冻结语料，不启动 Agent 或 Provider。旧结果诊断入口为 `benchmarks/diagnose_retrieval_failures.py`；缺失的服务器轨迹可通过 `--trace-root` 补充。实际语料、原始输出和结果摘要位于本地 `.patchloop`，交付文档不包含凭据。

## 性能、消融与资源

旧 L0 工具适配器、重建的改造前生产生命周期和新共享生命周期分开报告；不能把相对 L0 的收益写成相对改造前生产路径的收益。三个语料各十个固定查询、五轮交替顺序，额外记录新进程加载与修改后首次查询；对照样本重测的顺序限制见下文。冷启动指应用冷启动，未清理 OS 文件缓存。

改造前生产对照最初多保留了上一轮搜索器，影响内存峰值与对象释放时机。受影响样本为 PatchLoop 五轮、Requests 五轮和 Django 第一轮；这些样本保留为诊断数据，单独重测并排除旧样本，最终使用修正报告。因此修正后的对照不再是严格交替顺序，且早期性能样本期间有本地测试负载；本地时延用于工程诊断，不作为跨硬件或真实 Agent 收益结论。当前脚本已修正对象生命周期，后续完整复测可直接按五轮交替顺序运行。

Django 的索引和查询缓存占用显著，下表同时给出工作集峰值及索引体积。当前常驻限制是每个工具实例一个工作区；不是固定 MB 上限，不应在同进程无限创建工具实例来缓存多个 Django 工作区。

主矩阵在同一台 Windows 11 / AMD Ryzen AI 9 H 365（20 个逻辑处理器）机器完成。下表为五轮应用冷启动的中位数、五轮各后九次查询的合并中位数；峰值取五轮最大值。时延单位 ms，资源单位 MiB。L0 只冻结旧工具适配器，使用当前公共解析实现；生产对照重建的是改造前生命周期，不等于完整历史二进制的复测。

| 语料 | L0 暖查询 | 共享暖查询 | 共享应用冷启动 | 共享新进程首次查询 | 共享峰值工作集 | 磁盘索引 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| PatchLoop | 4,132.08 | 194.85 | 4,200.50 | 2,205.23 | 362.2 | 46.1 |
| Requests | 366.90 | 28.51 | 343.65 | 264.29 | 83.5 | 2.8 |
| Django | 32,023.28 | 2,919.16 | 35,163.00 | 19,207.38 | 3,396.2 | 515.4 |

共享暖查询相对 L0 约为 21.21、12.87、10.97 倍提速；仍包含查询前后内容校验，不是无扫描查询。新进程读取大 JSON 的开销仍明显，不能把内存暖查询时延用于估计新进程首查。详细主矩阵见 [lifecycle-02/report.json](../.patchloop/retrieval-improvement-v1/lifecycle-02/report.json)，最终生产对照使用 [lifecycle-corrections/report.json](../.patchloop/retrieval-improvement-v1/lifecycle-corrections/report.json)。

| 语料 | 改造前生产应用冷启动 ms | 改造前生产暖查询 ms | 改造前生产峰值 MiB | 共享暖查询相对生产提速 |
| --- | ---: | ---: | ---: | ---: |
| PatchLoop | 4,747.21 | 3,143.43 | 366.7 | 16.13 倍 |
| Requests | 322.69 | 227.25 | 92.2 | 7.97 倍 |
| Django | 37,884.38 | 19,033.36 | 3,396.0 | 6.52 倍 |

生产对照每次加载 JSON、验证并创建搜索器，共享实现保留已验证的搜索器。Django 的两者峰值相近；共享生命周期主要节省重复加载和初始化时间，不能宣称显著降低其内存峰值。

文件修改在独立语料副本上执行，每仓库五次追加注释，每次运行同一固定查询，15 次均触发 `built`。修改后首次查询的中位耗时为 PatchLoop 6,033.70 ms、Requests 593.90 ms、Django 51,612.65 ms。Django 其中构建中位约 29,629.49 ms、保存约 3,050.24 ms、搜索约 15,560.97 ms；各分项分别取中位数，不应直接相加当作总耗时。当前仍是完整重建，未实现增量 AST 更新。原冻结语料的前后摘要一致。详见 [mutation-01/report.json](../.patchloop/retrieval-improvement-v1/mutation-01/report.json)。

离线题目仍是已暴露的 60 题。四个检索内部版本使用相同原查询及聚合呈现预算；另以仅依赖题面的确定性线索提取规则冻结 A/B1 查询，最多三次调用。后者未经过独立人工盲写复核，只是“查询策略＋工具”的诊断比较，不是新的保留集。

最终结果见 [offline-final-02/report.json](../.patchloop/retrieval-improvement-v1/offline-final-02/report.json)。覆盖率与召回率按存在必要证据组的题目宏平均；无答案题单列误报数量。所有版本均为 60 题，身份／行号校验错误均为 0。

| 版本 | 候选召回 | 原始证据覆盖 | 实际呈现覆盖 | 无答案误报题数 | 标记截断题数 | 呈现总 bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 旧检索 | 90.91% | 49.39% | 49.39% | 5 | 51 | 621,965 |
| 仅资格门槛 | 89.09% | 49.39% | 48.48% | 5 | 54 | 630,797 |
| 资格＋匹配片段 | 89.09% | 59.39% | 57.58% | 5 | 60 | 642,590 |
| 完整候选 | 89.09% | 59.39% | 57.58% | 5 | 60 | 642,590 |
| A 题面线索 | — | 8.79% | 8.79% | 4 | 40 | 426,143 |
| B1 题面线索 | 87.27% | 34.55% | 28.18% | 5 | 54 | 618,408 |

完整候选的呈现覆盖提高 8.18 个百分点，误报未增加且身份错误为 0，离线候选门槛通过。资格门槛单独没有改善本诊断集覆盖；每文件第二符号在这批题上没有增加收益，不能宣称各组件均有效。自然语言无答案误报仍有五题，不能把独立负例的先验误报为零等同于一般误报为零。截断标记也包含省略解释、候选或安全过滤片段，不等于所有正文都被截断。

题面线索比较的绝对覆盖仍低，A/B 查询策略结果不能代替 Agent 质量结论。最终代码摘要为 `a5ac4b19416685d3513b1c57da454b0283a38024fb0784339e5d6a0488e4341b`，离线运行前后相同。最终使用 [candidate-lock-final-02.json](../.patchloop/retrieval-improvement-v1/candidate-lock-final-02.json) 和 [schedule.final-draft-02.json](../.patchloop/retrieval-improvement-v1/schedule.final-draft-02.json)：E1a 九次、E1b 九次仅为未授权草案，E2 待独立新题。旧失败候选锁已由 [delivery-manifest.json](../.patchloop/retrieval-improvement-v1/delivery-manifest.json) 标为被替代，不用于后续执行。

## 历史证据、预算与服务器交接

[逐例诊断](../.patchloop/retrieval-improvement-v1/diagnosis-verified.json)保留全部 48 次运行及各证据组。一个停止样本的完整 trace 在本地，其余完整轨迹和逐题 SQLite 未在本地；不能从旧汇总的“可见且引用”倒推实际请求正文。缺失链路均保留 `unknown`。

[历史汇总账本](../.patchloop/retrieval-improvement-v1/historical-ledger.json)引用 v5 共享账本和 v6 独立账本的哈希，按账本 trial 身份去重。已结算约 1.16393856 美元，未知预留 3 美元，共享剩余额度约 95.83606144 美元；预留正式阶段 72 美元后，新开发可用额度至多约 23.83606144 美元，低于理论 27 美元。本汇总不表示新的付费授权。

服务器开启后，先按诊断清单读取对应 trace、结果和必要冻结请求回执，复核六个仅 A 完整覆盖的配对、七个 B 回答失败及一个旧机械检查失败样本。只补取必要证据，不复制认证头或 `.env`。完成缺失审计及门槛复核后，再决定真实实验的授权范围；E1a/E1b/E2 均未执行。

新 E2 的十二道题目及 gold 仍需独立命题、复核和冻结。旧 48 次运行不能重新称为未使用的保留集。增强检索收益尚未确立，本轮只读检索工作不替代 P3-05 验证环境或 P3-06 编码解题率验收。

## 后续云服务器与 DeepSeek 预检（2026-10-02）

用户指定的腾讯云 `ubuntu@1.13.172.208` 已通过 SSH 检查：Ubuntu 24.04.4、4 vCPU、约 16 GB RAM、Python 3.12.3。系统盘剩余约 42 GB；100 GB 数据盘尚未初始化／挂载，未执行格式化。Docker 尚未安装，不影响本轮只读检索预检。隔离环境位于 `/home/ubuntu/PatchLoop-preflight`，远程 87 项无模型回归通过，记录见 [remote-preflight-tests.xml](../.patchloop/cloud-preflight-20261002/remote-preflight-tests.xml)。

按用户要求，`providers.toml` 默认 profile 改为 `deepseek`，使用 `.env` 中的 `deepseek-flash`；修正了 DeepSeek 环境变量名称，保留旧 profile 供历史复现。通过项目实际 Provider 适配器在云服务器完成两次合成请求，验证工具调用、推理续接、工具结果回传、最终回答和已报告用量；自动重试为零。共输入 770、输出 90 tokens，按官方峰时价保守估算 0.000263736 美元（非实际账单核销）。密钥通过加密 SSH stdin 进入进程内存，没有保存远程 `.env`。记录见 [service-preflight.json](../.patchloop/cloud-preflight-20261002/service-preflight.json)，价格依据 [DeepSeek 官方价格页](https://api-docs.deepseek.com/quick_start/pricing/)。这些是服务连通测试，不属于 E1/E2 实验。

相对于最终离线验收，已验证源码摘要差异仅来自 provider 配置；新绑定、迁移证明及未授权 E1a 清单保存在独立 [retrieval-improvement-deepseek-v1](../.patchloop/retrieval-improvement-deepseek-v1/) 修订。旧候选锁及旧模型成绩保留，不覆盖、不混算。当前 [authorization-request.json](../.patchloop/retrieval-improvement-deepseek-v1/authorization-request.json) 为 `not_granted`：仅申请三个开发题各 A/B0/B1，共九次，串行、每次 1.50 美元、总计 13.50 美元上限，16 步／600 秒／40 次工具调用，E1b/E2 不在范围内。正式实验尚未启动。

新服务器无法恢复旧服务器上缺失的轨迹与回执，相关归因继续保留 `unknown`；后续结果必须披露这项限制。

## DeepSeek 人民币 E1a 执行结果（2026-10-02）

上述美元申请是历史草案，已由用户指定的 **25 CNY 总上限、空闲时段计费**及后续明确执行授权取代。本轮在独立 `retrieval-improvement-deepseek-cny-v1` 修订下执行九次 E1a，七次正常结束、两次压缩摘要超限暂停，没有重试或未知用量。试验费用估算为 0.48869948 CNY，含先前预检保守占用共 0.49045772 CNY；未与服务商实际账单核销。

A/B0/B1 可评分数量为 2/3、2/3、3/3，三组全部证据组可见且引用均为 2/3。最低数量达标，但两次内部压缩失败使整体可靠性验收尚未收口；原始 runner 的宽松门槛字段不能作为验收通过证明。E1b/E2 未执行，增强检索收益尚未确立。完整协议、逐例结果、费用和审计链接见 [DeepSeek E1a 结果](PHASE_3_RETRIEVAL_DEEPSEEK_E1A_RESULT.md)。此前“E1/E2 未执行”等表述保留为对应交付时点的历史状态。

压缩可靠性后续：CPR-01～CPR-06 及 E0 已完成，本地／远程各 200 项回归通过，v2 复验清单已冻结。真实启动被自动审批审核拒绝，等待新清单明确授权，未产生新 LLM 费用；不能据离线修复宣称真实可靠性或检索收益已通过。见[压缩可靠性交付记录](PHASE_3_COMPRESSION_RELIABILITY_DELIVERY.md)。
