# 优先工程收尾交付记录：M01–M04

日期：2026-10-12。对应[成熟方案复用与单项实验路线](PHASE_3_REUSE_AND_EXPERIMENT_ROADMAP.md)。

**后续真实验收更新**：同日 lab-pc/Linux 初次 125 项回归通过、gpt-6.1-sol 工程场景 7/8 通过。之后复用既有错误契约修复无计划反馈及历史查无引用的恢复链路；20 项受影响回归完成验证，真实 missing_plan 单项复验通过（3 次请求）。其余七项沿用前次通过记录，没有重跑。本轮已发现工程缺陷已收口，范围及原始失败记录见[真实验收结果](PHASE_3_ENGINEERING_CLOSEOUT_REAL_SMOKE_RESULTS.md#7-恢复链路修复与定向复验live-v4)，不代表压缩质量或语义收益验收。

## 1. 交付结论

M01–M03 已完成本地实现和定向验证；M04 已完成离线适配与评估，结论为 **adopt_candidate：值得作为下一次生产接入的候选**。本次没有把 Jedi 注册为 Agent 工具，也没有改变现有索引格式、检索排序或压缩策略。

本轮复用现有 Pydantic、ToolContractError、恢复 renderer、SQLite 提交和评分逻辑，新增 Hypothesis、Jedi 两个开发依赖。没有替换 Runtime 或新建 Agent 执行循环。真实模型实验仍暂停，未连接服务器、调用模型或产生模型费用。

交付在当前工作区，尚未为本轮创建 Git 提交。工作区原有 W15/W16、无压缩对照和采集改动保留，不计为本轮新增实现。历史八格验收仍未通过，不因工程收尾改判。

## 2. M01：TODO 输入契约

实现：`src/patchloop/tools/plan.py`；回归：`tests/unit/test_todo_tools.py`。

以下可修正输入失败统一复用 `TodoInputError.invalid`：重复 removed ID、无效 replaced_by、通过 rewrite 重开已结束项、取消／重开缺少理由等。输出提供字段、修正动作、当前 revision、plan_ref 和 `committed=false`；未提交时保持原计划不变。修正后仍走原来的 PreparedTaskMutation 提交流程。

边界保持不变：

- revision conflict、未知 ID、无效证据引用继续使用各自已有分类。
- 当前 schema 要求 update_status 的 expected_revision 至少为 1，因此无计划的正常 API 请求首先得到 revision conflict 和 current_revision=0；修正动作是先创建计划。未为了统一错误名绕过这道校验。
- 已存计划自身存在重复 ID 仍属于内部执行错误，不伪装为模型输入错误。
- 不自动删除遗漏 TODO、不增加模型重试次数；反馈继续采用有界展示和 plan_ref 回读。

两种工具契约的参数化回归合计 28 项通过，覆盖失败不修改状态、反馈可解析、修正后产生下一 revision。三组性质测试中的 TODO 状态机进一步检查真实 SQLite 提交及过期准备结果的拒绝。

## 3. M02：分层只读报告

入口：`benchmarks/working_result_report.py`。

报告版本为 `working_readiness_v2`，逐条保留 legacy_passed，并分别输出：

- 运行状态、停止原因、容量不足标记。
- 原轨迹能支持的运行工程检查，证据不足为 unknown。
- 已提交观察支持的引用结构检查；结构正确不等于语义正确。
- 来源 hash 绑定的语义审核状态、审核者、方式和理由；未提供审核时为 not_reviewed。
- 已知费用、未知费用数量，以及 summary／task／trace／receipt 来源 hash。

报告复用 assess_trial、draft_reference_feedback 和原费用回执，不重跑任务。completed 或合法 JSON 不推导语义 complete。未知费用不能掩盖已经确认的运行故障。总体工程交付、基本任务能力证据和实验收益仍是独立结论，不能由某列计数自动决定阶段验收。

CLI 示例，summary 参数替换为要读取的实际归档文件：

```powershell
uv run --frozen --extra dev python -m benchmarks.working_result_report <summary.json> --reviews <reviews.json> --output <new-report.json>
```

reviews 是 Review schema 对象组成的 JSON 数组；绑定字段为 identity 和 summary_sha256。重复身份、过期审核、未匹配审核会拒绝。输出文件使用独占创建，不能覆盖旧报告。

### 本地 W15/W16 新视图

产物目录：`.patchloop/engineering-closeout-20261012/`。

- `working-readiness-v2.json`：8 个 W15 运行 + 12 个 W16 同历史诊断。
- `w15-w16-reviews.json`：搬运既有主 agent 非独立审核及其边界，不是新增盲审。

| 维度 | 结果 |
| --- | --- |
| 运行工程检查 | passed 5，unknown 15；不是“只通过 5 道题” |
| 引用结构 | issues_found 2，no_structural_issues_found 2，unknown 16 |
| 语义 | incorrect 2，partial 14，not_applicable 4 |
| W15/W16 已知费用 | 5.07436152 元，未知费用 0 条 |

W16 的诊断结果没有完整任务运行轨迹，不能冒充端到端工程通过。容量不足和提前停止不直接记为语义错误。14 条 partial 包含 12 条节点诊断，不能解释成 14 个完整任务完成。39.40065040 元仍是先前全部批次的累计费用，与此处 W15/W16 小计不同。

历史来源文件未改写。9 项报告测试及 15 项既有评分测试通过。

## 4. M03：Hypothesis 组合边界验证

依赖锁定：Hypothesis 6.169.0，sortedcontainers 2.4.0；仅 dev extra。

新增 `tests/unit/test_engineering_properties.py`，复用实际 renderer、工具网关、计划服务和 SQLite 事务：

| 性质 | 探索边界 |
| --- | --- |
| 脱敏稳定 | 1–3 层 JSON 包装、转义后缀、已脱敏标记后拼接敏感内容；二次脱敏稳定且后缀不泄漏 |
| 分页连续 | 中文、引号、反斜杠、空行、长行；变化的工具页额度与 batch 展示额度；逐页重组不漏行、不跳过半行 |
| TODO 状态机 | 准备不写状态，合法提交增加 revision，过期提交／输入被拒绝，持久化 ID 不改变 |

每项最多 50 个样例，状态机每例最多 20 步，使用确定性生成配置。3 组通过，没有发现新的性质反例；这不意味着穷尽所有状态或证明不存在 bug。既有安全和工具回归合计 52 项通过，1 项因本机不支持创建符号链接而跳过。

## 5. M04：Jedi 离线导航评估

依赖锁定：Jedi 0.20.0、Parso 0.8.7；仅 dev extra。

实现：`benchmarks/jedi_navigation_probe.py`；案例和名称索引对照：`benchmarks/jedi_navigation_cases.py`。

输入为仓库相对路径、1 起始行号、0 起始列号以及 definition／references。使用 Jedi Script.goto／get_references，明确设置宿主 Python、root/src 导入路径，不发现待分析仓库虚拟环境、不使用 Interpreter、不执行分析对象代码、不保存 Project。关闭 unsafe extensions，逐查询独立进程，单次上限 5 秒，最多 20 个候选；异常、超时、不支持、未解析分别返回，不自动重试。

输入和输出沿用仓库路径边界及忽略规则，拒绝链接路径，库外目标不返回正文。输出附候选位置和源码 hash。Jedi 需要进程内 Parso 缓存，导入解析的磁盘缓存放在一次性临时目录；正常结束清理，强制超时可能留下操作系统临时缓存，不在待分析仓库写项目配置。适配验证中发现关闭 fast_parser 会使此版本 goto 缺少 Parso 缓存，已保留其进程内缓存；不修改第三方源码。

### 固定案例结果

离线结果：`.patchloop/engineering-closeout-20261012/jedi-cases/report.json`。

12/12 符合预期，包括导入别名、模块别名、跨文件调用、同名方法 A/B、继承、局部遮蔽、重导出、相对导入、跨文件引用、歧义接收者和动态属性。歧义案例返回两个定义；动态 getattr 案例只证明无法解析目标时保留 unresolved，没有证明动态属性可解析。

在 11 个 definition 案例中，原名称候选有 6 个与期望集合相同，Jedi 为 11 个；references 案例不与名称索引强行等价比较。改进集中在别名、接收者和局部作用域。这是小型定向案例，不是通用仓库召回率评测。该次案例的单查询耗时约 1.47–1.84 秒，包含进程启动。

### 已知归档缺口诊断

在 W15/W16 使用的冻结仓库中读取两处调用：

| 查询 | Jedi 定位 | 单次耗时 |
| --- | --- | --- |
| tools/gateway.py:654 的 self.policy.assess | 同文件 ToolPolicy.assess:104 | 4.016 秒 |
| tools/gateway.py:683 的 self.context._run_policy_checked | tools/base.py:95 | 2.140 秒 |

结果与现有名称候选对照保存在 `archive-navigation.json`；两处原名称索引也已包含正确目标，因此这两次诊断没有证明新增召回收益。记录的是已执行调用的输出及源码 hash，不是实际 Agent 使用导航后的成绩。接近 5 秒的查询说明生产接入需要保留明确 timeout 回退，不能承诺所有仓库都及时返回。

**决定：adopt_candidate。** 可以在后续独立任务中设计最小生产接入；本轮不将其自动开启，也不将候选位置解释成完整调用顺序。这两处原来缺的是模型已观察证据中的连接；定位成功不证明能够避免漏读、错误综合或回答遗漏。无需因此继续构造类型推断引擎，亦不阻塞其他模块。

离线复现，output-dir 必须为新目录：

```powershell
uv sync --frozen --extra dev
uv run --frozen --extra dev python -m benchmarks.jedi_navigation_cases --output-dir .patchloop/jedi-cases-new
uv run --frozen --extra dev python -m benchmarks.jedi_navigation_probe --root .patchloop/retrieval_experiment/corpora/patchloop --path src/patchloop/tools/gateway.py --line 654 --column 33
```

导航测试共 17 项通过，包含案例、输入边界、超时不重试、分析对象／导入对象不执行和 20 条结果限制。

## 6. 验证范围和下一步

本轮分批完成的定向测试去重后为 **124 项通过，1 项跳过**：TODO 28、原评分 15、新报告 9、性质测试 3、安全／工具 52、Jedi 17。没有执行全量测试。Ruff 对本轮变更文件检查通过；git diff --check 通过。

Windows 沙箱对测试临时目录的严格路径解析返回过 WinError 5，因此相关测试通过权限机制在沙箱外运行。一次 pytest 旧缓存不可写警告通过后续独立 cache_dir 规避。Linux、真实 Provider、最新代码部署与端到端模型质量未在本轮验证；符号链接实机覆盖仍待具备环境时补齐。

下一步可以继续 P3-04/P3-05 的独立交付，或单独设计 Jedi 最小生产接入。X01–X04 仍未启动；如之后恢复压缩策略研究，一次只做 X01“选档再生成 vs 直接生成”，重新冻结范围和预算。检索缺口、错误综合、摘要信息选择继续作为质量记录，不以彻底解决它们作为下一模块的前提。
