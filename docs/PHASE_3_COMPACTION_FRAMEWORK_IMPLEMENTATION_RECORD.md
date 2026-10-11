# 上下文压缩框架实施与验收记录

本记录对应 `PHASE_3_COMPACTION_FRAMEWORK_PREPARATION_PLAN.md`。TASK-01 至 TASK-07 已实现并完成定向离线验收；未运行真实模型、服务器实验或语义审核。

## 2026-10-11 强制退出恢复修复（TASK-11）

复核发现：原 `batch.lock` 依赖 `finally` 删除。在 Provider 响应已落盘后执行 `os._exit(77)`，进程退出但标记文件残留，`--resume` 在进入恢复逻辑前报 `FileExistsError`。原异常注入测试仍执行 Python 清理，未覆盖这一边界。复核前的 107 项定向测试通过不代表强制退出恢复通过。

本次修复仅影响框架实验执行与其账本锁：

- 新增本地 OS 文件锁封装，Windows 使用 `msvcrt.locking`，POSIX 使用 `fcntl.flock`。框架使用 `batch.guard`；guard 文件持续存在，持锁句柄关闭或进程终止时 OS 自动释放，不能按文件存在判定忙碌。
- 账本增加 `crash_safe_lock` 显式开关，仅框架入口开启，使用 `ledger-cny.json.guard`。同样覆盖结算已写入、事务还未返回时强制退出的情况；其他旧实验入口保持原有默认行为。
- 仍在运行的进程保持独占，另一个执行器在发送前失败；不删除正在使用的锁文件，不更换费用账本，不重新生成请求身份。
- 真正强制退出还会留下未到期的数据库租约。新增用例暴露出原执行器会把 `LeaseConflict` 保存为永久失败；本次改为记录可恢复的等待及到期时间，保留预算预留和回执，不生成失败 outcome。租约到期后再次 `--resume` 即可走既有接管机制，生产默认 TTL 仍为 60 秒，不强行清除租约。
- 旧版 `batch.lock` / `ledger-cny.json.lock` 没有可靠持有者信息，检测到后提示先核实旧进程已退出，保留文件并拒绝执行。不能自动清除旧锁，不能同时运行新旧版本。即便确认可移除旧标记，仍须通过原 manifest、回执和 usage 校验，未知费用不自动重发。

新增回归通过独立 FakeProvider 子进程覆盖：响应保存后 `os._exit`、父进程强制终止、账本 settled 写入后立即退出，以及进程存活时的竞争恢复。另验证旧标记保留并在调用前拒绝。租约到期测试仅推进现有 ownership manager 的测试时钟，不编辑数据库租约或修改生产 TTL。

最终验证：

| 范围 | 结果 |
| --- | --- |
| `tests/integration/test_framework_execution.py` | 21 passed；包含 3 个强制退出场景、活跃锁竞争和 2 个旧锁拒绝场景 |
| `tests/unit/test_swebench.py`、`tests/unit/test_retrieval_cny.py` | 33 passed；账本默认行为、预算及未知费用回归通过 |
| 本次修改的 5 个 Python 文件 Ruff | passed |
| 原方案、交付报告的 Markdown 及本地链接检查 | passed |

首轮新用例发现 2 项租约等待失败，修复后重跑直接受影响的框架执行文件全部通过；未重复运行未受后续修改影响的 33 项单测。最终覆盖 54 项不同用例，不累加重跑次数。三个强制退出场景恢复后均无新增 FakeProvider 调用，原回执保持一致、账本仅结算一次。产物分别位于 `.patchloop/framework-lock-fix-20261011-a/`（含首轮失败现场及单测）与 `.patchloop/framework-lock-fix-20261011-b/`（最终框架回归）。

本机验证 Windows OS 锁分支；POSIX 分支尚待对应平台 CI 验证，不等价为 Linux 服务端验收。TASK-11 的本机离线验收完成，真实实验就绪仍为 false；未调用真实模型或服务器。

本次修改后，下文执行证据索引中的代码 hash 对应 TASK-08 至 TASK-10 的交付快照，不再代表本次修复后的代码；原产物保持不变，不覆盖或重新标记为当前证据。

## 2026-10-11 修订任务验收（TASK-08 至 TASK-10）

修订任务已完成。以下结论基于修订代码与离线证据；后文初版记录仅对应 TASK-01 至 TASK-07。

| 门禁 | 状态 | 范围 |
| --- | --- | --- |
| implementation_ready | true | TASK-08 至 TASK-10 实现完成 |
| offline_gate | passed | 分类、锁校验、生产 Runtime、执行分发及恢复定向回归通过 |
| reduction_probe_gate | passed | 两份历史来源的两种精简策略及独立探针通过；none 和边界样本分别报告 |
| execution_entry_ready | true | 实际 CLI/执行器由 FakeProvider 驱动验收 |
| real_experiment_ready | false | 尚未核验运行环境、当前服务能力或绑定真实实验授权 |
| semantic_review | pending | 未做语义审核 |

服务端协议接受状态为 unverified，真实效果为 not_evaluated；mock 不改变这些状态。

- TASK-08 已修复续接分类：DeepSeek 可回放文本允许精简独立工具正文；原生 items、不可回放和未知表示保留整组。旧 `history_reduction_v1` 验证路径保留，现有 intent 按自身规则版本重验。
- 真实 ChatCompletionsAdapter 离线编码验证 reasoning、assistant 和调用身份不变；覆盖多工具、混合组、非法协议及缺失 reasoning。共享 fixture 为每条 assistant 提供 DeepSeek reasoning，并校验每次模型输入的 wire 编码。定向分类、Runtime 两分支及预检共 32 项通过。
- TASK-09 已实现按续接类型的资格账单、独立探针报告、显式 binding/窗口预算及 v2 锁。14 组实际 CLI 无网络准备/重验通过；来源、协议、模型、M、G、输出上限、版本、容量及布局篡改均被拒绝。统计保留逻辑去重，不将无模型精简记作摘要成功。`blocked_reasons` 按分片计数，组和工具消息数量由 `continuation_accounting` 单独报告。
- TASK-10 已实现 `benchmarks/framework_execution.py` manifest 校验与执行调度，通过原入口 revision 分发，沿用 DiagnosticRuntime、run_agent_trial、CNY 账本和 checkpoint。direct/select/reduction-only、工作区任务及其工具 schema 透传、响应入库后恢复、结果与账本结算边界恢复、完成后跳过均通过。真实客户端延迟至发送前预算检查通过后才构造；跨 trial 输出不足、总费用不足和未知费用保守停止均有回归。

修订证据：历史账单位于 `.patchloop/framework-revision-proof-final-v2/comparison.json`；独立探针位于 `.patchloop/framework-independent-probe-v2/probe.json`；DeepSeek 四种生产路径轨迹位于 `.patchloop/framework-deepseek-proof-v2/manifest.json`。历史 binding 的 G=65536，mock binding 的 G=8192，分别保存，不作为同一配置的效果比较。

实际“容量通过、探针失败”的来源已覆盖：精简主对照在发送前拒绝，显式边界对照可运行但保留 failed 标签；none 基线保持 not_applicable 和零省略。旧 v1 锁保留审计但不能用于当前执行；旧 intent 按其冻结规则重验，不改写旧实验产物。

### 历史来源与交付证据

固定 direct + always_summarize，使用历史 G=65536。单位为生产计量 units，不作为真实 token 或性能收益结论。

| 来源 | 修复前完整输入 | head_tail 修复后 | structured 修复后 | none 修复后 |
| --- | --- | --- | --- | --- |
| source-01 | 37956 | 30667 | 30990 | 37956 |
| source-02 | 39066 | 32392 | 32241 | 39066 |

修复前两份来源合格正文预算均为零；修复后合格正文分别为 26515、24936 units。两策略的容量和净缩短探针均通过。

- [历史前后账单与六份 v2 锁](../.patchloop/framework-revision-proof-final-v2/comparison.json)。
- [独立重复观察及失败日志探针](../.patchloop/framework-independent-probe-v2/probe.json)。
- [DeepSeek 四种生产 Runtime 轨迹](../.patchloop/framework-deepseek-proof-v2/manifest.json)：规则续跑、直接摘要后回读、选档修复、三周期及中断恢复。
- [执行分发、拒绝与恢复证据索引](../.patchloop/framework-execution-proof-v2/manifest.json)：保留原始测试产物及 hash，包含交付代码指纹。测试分批执行，后续修改补跑相关用例；不声称所有历史产物均生成于同一代码快照。
- [运行 manifest JSON Schema](../.patchloop/framework-execution-proof-v2/framework-manifest.schema.json)。这些 `.patchloop` 文件是本地验收产物，未提交到 Git。

### 修订定向验证

| 范围 | 结果 |
| --- | --- |
| 预检配置与统计两个单测文件 | 42 passed |
| 精简单测、fragment Runtime、framework execution 三个文件 | 64 passed |
| 后续客户端延迟构造、工作区工具 schema、实际 CLI | 3 passed |
| 工作区任务响应落盘后恢复 | 1 passed |
| 版本/配置篡改与不可回放原生续接 | 3 passed |
| 既有任务预算、window-v2、未知费用兼容用例 | 3 passed |
| 修订涉及的 Python 文件 Ruff | passed |

各批次存在重叠，不累加为独立用例数。未运行全量测试、真实 Provider、服务器实验或 benchmark；费用记录仅为 mock 记账验证。

### 受锁约束的执行入口

```powershell
uv run --frozen python -m benchmarks.run_post_stability_diagnostics --root . --framework-profile fragment-framework-v1 --framework-manifest manifest.json --check-only
uv run --frozen python -m benchmarks.run_post_stability_diagnostics --root . --framework-profile fragment-framework-v1 --framework-manifest manifest.json --authorization authorization.json
uv run --frozen python -m benchmarks.run_post_stability_diagnostics --root . --framework-profile fragment-framework-v1 --framework-manifest manifest.json --authorization authorization.json --resume
```

这些是入口示例，不是本次开发的真实运行授权。manifest 使用独立 revision `compaction-framework-v1`，显式填写 binding、来源/任务、配置、重复序号、顺序、v2 锁和文件 hash、任务/总费用、累计输出预算、授权依据及结果目录。工作区任务另冻结 corpus hash 和实际工具 schema，可用 `runtime_tool_schemas()` 获取已有 Gateway 的 schema。

授权文件须包含 `authorization=approved`，并精确匹配 revision、run_id、manifest_sha256、authorization_basis、total_cap_cny、max_output_tokens、binding_fingerprint。manifest hash 使用现有 `post_stability_common.digest()` 规则；通过旧 revision 分发入口时另提供经 hash 核验的 manifest 文件引用。缺项或范围变化会拒绝发送。已有结果目录必须显式 `--resume`，恢复校验相同 manifest 与授权，复用账本和 checkpoint。

## 初版门禁

| 门禁 | 状态 | 依据 |
| --- | --- | --- |
| implementation_ready | true | 七项任务实现、入口和交付证据齐备 |
| offline_gate | passed | 定向回归、14 组配置 CLI 离线预检及四种生产路径 mock 通过 |
| real_experiment_ready | false | 未执行真实模型、服务器或付费实验，未取得相关实验授权 |
| semantic_review | pending | 仅做结构和来源校验，未调用语义审核者 |

## 已实施内容与验证入口

| 任务 | 主要实现 | 验证入口 |
| --- | --- | --- |
| TASK-01 | `compaction_config.py` 新 profile、固定预算与兼容默认值 | `test_tiered_compaction.py`、`test_context_window_policy.py` |
| TASK-02 | 有界输出、长行 offset、冻结请求范围、批次配额、历史分页 | `test_tools.py`、`test_context_history.py`、`test_sandbox_output.py` |
| TASK-03 | 不可变分片和目录、事务配额、跨周期复用、来源篡改拒绝 | `test_context_fragments.py`、`test_fragment_compaction_runtime.py` |
| TASK-04 | 共同正文预算、两种精简策略、确定性日志折叠、同版本搜索重叠去重 | `test_context_reduction.py` |
| TASK-05 | direct / select_then_generate、编号候选、三次尝试和追加修复 | `test_tiered_compaction.py`、`test_fragment_compaction_runtime.py` |
| TASK-06 | reduction-only 提交、事务竞争回退、恢复、连续三次摘要、无进展保护 | `test_fragment_compaction_runtime.py`、既有 tiered recovery 测试 |
| TASK-07 | 参数透传、14 组配置、离线锁校验、按协议统计、审核材料导出 | `test_compaction_fidelity_experiment.py`、`test_compaction_statistics.py` |

日志折叠保存次数和原文字符范围。折叠后的正文在下一周期标为派生记录。完整回读和精简保留的既有分片复用原身份，不递归切分目录包装。

普通摘要的引用链已补齐：再次冻结时核验所引用的历史记录，保留 `prior_evidence_refs` 和 `prior_summary` 类型，不展开原正文。12 项分片单测和连续三次摘要、中途恢复集成测试通过。

新输入竞争已覆盖未发送准备态、响应保存、摘要原子发布、精简原子发布四个位置：旧视图不提交，准备态旧请求发送数为 0；恢复时已结算或确实未发送的 terminal intent 归档失效，先消费新输入。另验证相同输入恢复不重复尝试，新输入到达后可继续；账本请求身份不重复。四个竞争集成用例通过。

## 离线入口

已有 Python 入口：

- `benchmarks.tiered_compaction_experiment.framework_configurations()`：12 组策略组合和 2 组 none 基线。
- `prepare_framework()` / `check_framework()`：使用冻结 source 和显式 binding，复用生产 DiagnosticRuntime。
- `export_framework_review()`：导出冻结来源、精简方案、目录、候选、引用映射、轨迹和任务结果；语义审核状态保持 pending。

现有 CLI 新增 `--framework-profile fragment-framework-v1`。输入为已有冻结诊断 source JSON 和非秘密 ProviderBinding JSON。

```powershell
uv run --frozen python -m benchmarks.prepare_post_stability_experiment --root . --framework-profile fragment-framework-v1 --framework-source source.json --framework-binding binding.json --framework-lock framework-lock.json
uv run --frozen python -m benchmarks.run_post_stability_diagnostics --root . --framework-profile fragment-framework-v1 --framework-source source.json --framework-binding binding.json --framework-lock framework-lock.json --check-only
```

可用 `--framework-configuration` 选择一个矩阵配置。以上是初版纯预检入口；TASK-10 新增的 manifest 执行与恢复入口见本文修订验收部分。真实执行仍由后续实验配置与授权决定。旧 profile 和旧 CLI 分支保留。

`test_framework_cli_prepares_and_checks_all_configurations_offline` 已通过实际模块 CLI 验证全部 14 组配置的准备与重新校验。测试禁止真实 Provider 创建和 socket 连接；该结果只证明离线预检，不证明真实模型运行。

## 最终核对与测试

- 命令输出先经过安全过滤，再保存采集前缀和独立的 `tool-display:` 展示尾部。timeout/cancel 保留采集结果、命令和终止原因，未知缺失总量使用 `missing_size_known=false`。命令中断的四种工具/原因组合及沙箱异常传递通过；旧策略不新增取消采集行为。
- 分片保留 Unicode 范围、JSON pointer、完整行与可识别声明/异常块边界。完整结构不超过 512 units 时可超过 256 目标值。结构化搜索沿用命中提供的路径、版本、行和 symbol 元数据；同版本重叠正文一致才去重。启发式边界不代表语义完整。
- 预检锁包含历史来源工具 schema 和当前有界工具入口 schema；重新计算时核验策略、Prompt、分片、规则、计量版本、binding、容量和布局。新增旧版本锁拒绝测试通过。
- 统计按协议和请求身份去重。交付统计包含发布后步骤、下一触发原因/间隔、本地未变前缀，以及 Provider 报告的 usage；缺失的 reasoning/cache/cost 保持 null。FakeProvider 数值不代表真实费用或缓存收益。
- 旧配置序列化、旧 profile、旧 checkpoint、tiered recovery、诊断及 fidelity Runtime 的相关兼容用例已在实施过程中通过；未修改默认 profile。

最终变更相关检查：分片及精简 36 项通过；工具、采集及历史持久化 39 项通过、1 项跳过；direct/select 两种离线锁验证通过；中断采集与沙箱传递 5 项通过。Runtime 新输入竞争四个位置、无进展暂停、准备失败及恢复用例通过。实际修改的 Python 文件 Ruff 检查通过。各阶段检查按影响范围执行，以上数字不是去重后的全仓测试总数。

## 四份 mock 交付证据

使用共享 FakeProvider fixture 运行生产 Runtime，保存原始 JSONL、独立审核材料和统计。索引：[manifest.json](../.patchloop/framework-delivery-proof-v2/manifest.json)。这些运行产物位于忽略目录，可通过下述入口重新生成；可复现脚本纳入源码。

| 场景 | 实际结果 | 轨迹 |
| --- | --- | --- |
| 规则精简后继续 | 精简提交 1 次，摘要/选档 0 次，回读 1 次，完成 | [trace](../.patchloop/framework-delivery-proof-v2/reduction-continue/trace.jsonl) |
| direct 摘要后回读 | 摘要 1 次，选档 0 次，回读 1 次，完成 | [trace](../.patchloop/framework-delivery-proof-v2/direct-read-continue/trace.jsonl) |
| 选档后失败追加修复 | 选档 1 次、摘要候选 2 次，发布 1 次，回读后完成 | [trace](../.patchloop/framework-delivery-proof-v2/selection-repair/trace.jsonl) |
| 连续三次压缩和中断恢复 | 第二次响应落盘后中断，恢复后总计摘要/发布各 3 次，旧引用回读成功，无重复请求记账 | [trace](../.patchloop/framework-delivery-proof-v2/three-cycles-recovery/trace.jsonl) |

每个场景目录还有 `review.json` 和 `statistics.json`，审核字段保持 `semantic_review=pending`。

```powershell
uv run --frozen python -m tests.support.export_fragment_mock_traces --output .patchloop/framework-proof-new
```

输出目录必须尚不存在，避免覆盖既有证据。该入口固定使用 FakeProvider，不创建真实 Provider 客户端。

## 已知环境限制

Windows 主机上的符号链接测试被跳过。未将 mock 结果等价为 Linux 进程行为、真实模型效果、语义保真或费用节省。
