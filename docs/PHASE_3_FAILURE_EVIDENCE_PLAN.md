# P3-01：失败证据与回归基础开发方案

日期：2026-09-27。对应 [第三阶段模块计划](PHASE_3_DEVELOPMENT_PLAN.md) 的 P3-01。

## 1. Goal

把首次真实评测的失败变成无需模型、服务器或完整数据集即可运行的回归输入，并修复诊断信息不准确、失败候选缺失和测量缺口。区分已测事件、估算 token 与未记录信息。

范围包括：快照和 rebase 开销观测、累计预算停止证据、工具重复与检索复用观测、离线证据报告、代表性缺陷样本。**不在本模块修复上下文策略、空路径行为或索引复用，不实现五项展示功能，不运行付费评测。** 已知缺陷测试保留明确的 expected failure，后续模块修复时转成普通回归。

## 2. Design

### 2.1 已确认的调用链与证据边界

- `AgentRuntime._prepare_append_only_window` 检索当前投影，调用 `MemoryDeltaPublisher.preview` 生成候选，再估计 rebase。
- `estimate_append_only_mandatory_rebase_tokens` 调用受消息上限约束的 `rebase_snapshot`；超过上限时 Runtime 用 `ordinary_limit` 代替真实 mandatory 值进入调度器，并将其原样写日志。
- smoke 归档中 SymPy 最后保存的 checkpoint，其重建快照为 2081 个估算 token，大于 2048。这个 checkpoint 是可重放证据，不声称它就是所有暂停时的候选。
- 诊断中的三个 Xarray 最后 checkpoint 仍可容纳，而失败候选未保存。报告必须保留这个证据缺口，不能按共同停止字符串自动推定根因。
- `SearchCodeTool.run` 在缺少可用索引时重新构建，不保存结果；当前只有工具总耗时，没有分段指标。
- `SearchTextInput` 接受空路径，但 Policy 规范化拒绝；模型重复改变搜索词不能修正路径。修复归 P3-03。

沿用已有 `EventLogger`、`ContextEngine`、发布器、Gateway、SWE-bench task/trace 和测试基础，不引入独立日志服务。

### 2.2 预算观测与策略隔离

发布器提供不提交状态、不执行消息预算拒绝的纯快照构造入口；受限 `rebase_snapshot` 复用相同构造过程并保持原有拒绝语义。协调器提供纯 rebase 观测，使用生产估计器和相同的 128 字符占位 epoch：

- 分别记录 root、未发送 suffix、tools、snapshot 的估算 token 及总 mandatory。
- 记录当前 publication 消息数、delta 数、累计消息 token、各类条目数和失效值数。
- 记录独立快照上限、普通输入上限、总输入上限、摘要预留、压缩预留；按独立快照超限、必需内容超限、摘要预留不足分别提供标记，允许多个限制同时成立。
- 新 trace 的 `mandatory_rebase_tokens` 表示真实估算；调度器仍需的兼容占位输入单独标注为 `scheduler_mandatory_rebase_tokens`，不能再被当作实测。
- 超限或即将暂停时，保存候选的当前投影及失效值，不复制全部历史。记录原 publication 指纹和估计版本；通过现有 SecretRedactor 保存，脱敏后重放值可能与原始估算有差异，不能冒充逐字原件。

首次 `preview` 超限还会独立记录 `cache.memory_publication.overflow`，在宽预算 fallback 之前保存请求投影、失效值和来源指纹。因此首次发布直接失败、fallback 自身超限时也有输入证据。这个事件只说明预览超限，不能单独推断任务终止；能完成候选构造时，后续 `cache.compression.decision` 才携带分项 rebase 观测。

本模块不改变调度动作、模型输入、额度和 checkpoint 发布状态。诊断的具体原因与历史 scheduler reason 并列保留；累计模型预算仍沿用调用后检查，但记录实际累计值、上限、超量和检查阶段。

### 2.3 工具与检索观测

Gateway 每次新调用重置调用内诊断容器，工具仅写入数值与类别信息；`tool.completed` 在原有结果外附加诊断，不更改模型侧工具输出或权限路径。恢复旧结果不伪造新的检索耗时。

SearchCode 记录索引加载／有效性检查、构建、搜索的耗时，以及 `built`／`reused` 和缓存缺失、过期、读取失败原因；本模块不保存新索引。计时是运行测量，token 是软件估算，二者口径分别标注。

离线报告通过 `call_id` 去重工具完成事件，分别统计同名工具失败、同参数重复失败、总检索耗时和有观测覆盖的构建／复用次数。相同参数失败只能叫“重复失败”，不能自动判成没有有效进展。验证命令只报告调用、成功返回和错误类别，不能据此声称断言全部通过；官方结果独立保留。

### 2.4 报告、配置与历史缺口

增加纯离线报告函数及独立命令，读取指定 task JSON 和 trace，输出新文件，不调用 Provider，不读环境密钥，不修改原始证据。混入其他 task 的 trace 必须拒绝；格式损坏直接报错，不能静默漏掉尾部事件。

报告包含 schema 版本、输入文件哈希、任务状态与停止分类、预算观测、工具与检索统计、验证调用证据、未来功能的可用性。状态栏、历史回读及五项展示开关尚未实现，明确标为 `not_implemented` 或 `not_recorded`，值为 null；既有混合 publication 累积不命名为新状态栏占用。

SWE-bench runner 在保存 task 后归档对应证据报告；离线命令也可分析旧 trace。旧 `insufficient_rebase_headroom` 且没有新观测时标记 `unattributed_context_budget`，不把旧占位值写入真实估算字段。

## 3. Implementation Tasks

### EVD-01：固定脱敏回归样本与证据清单

**Files / Symbols：** `tests/fixtures/failure_evidence/`、`tests/unit/test_failure_evidence.py`。

**Changes：** 从已归档 SymPy smoke checkpoint 提取当前投影与失效值，并保留归档哈希、成员路径、checkpoint step、冻结源码标识。以保持 JSON 结构、转义和长度的字符串替换去除具体任务内容；这是明确标记的结构等价预算样本，不是原始失败消息。记录 2081/2048 预期及检查点／候选差别。另列空路径、重复索引、累计预算越界和验证状态差异的来源与后续所属模块。

**Tests / Done When：** fixture 脱离原始归档可重放预算边界；原始证据不修改。空路径一致性和重复索引复用写为严格 xfail 的目标行为，当前必须复现、未来意外通过会提示移除 xfail。

### EVD-02：真实预算与失败候选观测

**Files / Symbols：** `prompt_cache/publication.py`、`prompt_cache/coordinator.py`、`runtime.py`。

**Changes：** 按第 2.2 节实现纯快照构造、分项估算、trace 与失败候选、累计预算事件。模型请求、策略结果和发布提交不改变。

**Tests / Done When：** 覆盖消息超限但总量有余、必需内容超限、摘要预留不足、正常预算和累计预算超限；真实 mandatory 不等于占位值，候选可独立重建，敏感内容被日志脱敏。

### EVD-03：检索分段与工具重复证据

**Files / Symbols：** `tools/base.py`、`tools/gateway.py`、`tools/intelligence.py`。

**Changes：** 调用内诊断随 `tool.completed` 记录；分段计时，不引入索引缓存修复，不把诊断追加到模型工具响应。

**Tests / Done When：** 冷检索标为 built，预建有效索引标为 reused；过期索引标为 rebuilt 原因，计时非负；后续无诊断或被 Policy 拒绝的调用不会继承上一调用指标。

### EVD-04：离线证据报告与评测接入

**Files / Symbols：** `evaluation/evidence.py`、`benchmarks/report_failure_evidence.py`、`benchmarks/run_swebench.py`。

**Changes：** 按第 2.4 节输出证据报告和来源哈希，旧数据未知项显式保留；五项未来开关不虚构默认配置。

**Tests / Done When：** 新旧 trace 都可分析；缺失观测不是零值；重复 call_id 不增加工具次数；错误 task、损坏 trace、已有输出文件不被静默接受；命令可无网络运行。

### EVD-05：集成回归与模块交付

**Files / Symbols：** `tests/e2e/test_prompt_prefix_runtime.py`、`tests/unit/test_failure_evidence.py`、本方案和阶段计划。

**Changes：** FakeProvider 场景验证实际 Runtime 产生新证据且保持请求语义；检查预算事件、脱敏与报告，归档本模块实际测试结果。

**Tests / Done When：** 相关测试、Ruff、mypy 通过；更新 P3-01 交付状态，明确后续缺陷仍未修复和未来功能观测仍待接入。

## 4. Execution Order

EVD-01 → EVD-02／EVD-03 → EVD-04 → EVD-05。各项在本任务内完成，不需要服务器或真实 Provider。

## 5. Final Verification

使用本地 `.venv/Scripts/python.exe`：

```text
-m pytest tests/unit/test_failure_evidence.py tests/unit/test_memory_publication.py tests/unit/test_prompt_prefix_stability.py tests/unit/test_tools.py tests/unit/test_intelligence.py tests/unit/test_swebench.py tests/e2e/test_prompt_prefix_runtime.py tests/integration/test_prompt_prefix_recovery.py
-m ruff check src tests benchmarks/report_failure_evidence.py benchmarks/run_swebench.py
-m mypy
```

随后运行全量离线回归，记录环境相关跳过。真实评测和后续模块的修复收益不在本模块验收范围内。

## 6. Blockers

None。已有归档足以提供检查点样本；缺失的历史失败候选保留为证据缺口，由新观测覆盖未来执行，不依赖重新付费运行补齐。

## 7. 交付记录

2026-09-27：EVD-01～EVD-05 已完成。已交付结构等价的 smoke 快照样本及来源清单、预算分项与失败候选记录、累计额度事件、检索分段观测、离线报告及 SWE-bench runner 接入。

验证结果：

- 相关发布、恢复、工具与评测回归：113 passed、1 skipped、2 xfailed。
- 全量离线回归：1099 passed、4 skipped、2 xfailed，耗时 454.41 秒。跳过项为未配置的真实 Provider 验收、POSIX 所有权以及 Windows 上不可用的两项符号链接验证。
- 随后补齐首次发布／fallback 超限输入记录及恢复后的停止原因测试，重跑本模块单元测试和前缀 Runtime 测试：26 passed、2 xfailed。
- 最终 Ruff 检查通过；mypy 检查 107 个源码文件通过。
- 三个已归档 smoke 的 task/trace 已离线生成报告，存放在 `.patchloop/prepared/p3-01/`。历史 trace 缺少失败候选，报告保留 `unattributed_context_budget`／`not_classified`，不补造根因。原始归档未修改。

离线使用示例（输出路径必须尚不存在，父目录需已创建）：

```powershell
.venv/Scripts/python.exe benchmarks/report_failure_evidence.py --task <instance.task.json> --trace <trace.jsonl> --output <instance.evidence.json>
```

两个严格 xfail 分别对应 P3-03 的空路径契约冲突和 P3-04 的新索引未复用。它们是后续修复入口，不表示缺陷已经解决。P3-02 的上下文结构、五项展示开关及历史回读仍未实现，报告以未知值／未实现状态保留接口。本次未启动服务器或真实模型调用，不能据此宣称真实解题率或性能已提升。
