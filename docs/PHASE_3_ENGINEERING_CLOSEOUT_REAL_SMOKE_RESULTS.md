# 工程收尾真实模型验收结果

日期：2026-10-12。

## 1. 结论

在 lab-pc 使用本地 OpenAI 兼容代理、`local-openai / gpt-6.1-sol` 完成本轮验收。初次 Linux 定向回归 125/125 通过、真实场景 7/8 通过；同日修复后仅复验失败的 missing_plan，已通过。**本轮八个预定工程场景均已有通过记录，其中七项沿用前次结果；这不是最终版本重新运行八项的成绩。** 修复与定向复验见第 7 节。

初次唯一未通过的预定场景是“尚无计划时修改 TODO”：程序反馈让模型回读不存在的 `plan:0`，历史工具抛出 KeyError，任务直接失败。这是已复现并修复的工程恢复链路缺口，不是模型回答能力或摘要语义问题。

本轮只检查工程收尾，没有压缩策略对比、没有触发 LLM 压缩、没有将 Jedi 接入生产工具。下面第 2–6 节保留初次验收记录；第 7 节记录之后的生产修复与复验。

## 2. 环境、冻结范围与执行方式

- 服务器：`ssh glinfen@lab-pc`，Python 3.12.3，目录 `/home/glinfen/patchloop-closeout-20261012`。
- 源码：本地未提交工作区快照，483 个文件；以 `source-manifest.json` 逐文件 hash 为准。不能把 Git HEAD `a6ef869` 当成本轮全部源码。
- 依赖：`uv sync --frozen --extra dev`，包含 Hypothesis 6.169.0、Jedi 0.20.0。
- Provider：仓库原 `local-openai` 的标准 Chat Completions 适配器；模型明确绑定 `gpt-6.1-sol`，reasoning_effort=high。模型名称在代理 `/v1/models` 列表中确认，不是更换成其它模型。
- 网络：lab-pc 的回环端口 16421 经 SSH 转发到本机代理端口 64201。没有把代理监听开放到服务器公网。
- 参数：每次生成最多 8192，局部上下文 32000；每场景最多 18 步、32 次逻辑工具调用、900 秒。使用 layered_v1、recovery_v1 和 bounded_evidence_v2，沿用已有 Runtime、ToolGateway、SQLiteStore 和分层报告。
- 费用：按用户要求不以费用限制本轮范围。当前 TaskBudget 不支持省略美元预算，且该模型没有仓库价格表，因此冻结了明确标注为 `smoke-reservation-placeholder-NOT-BILLING` 的占位费率和极宽预算，仅满足现有预留校验。**这不是该模型真实价格，报告中的内部 cost_usd 不能作为账单；实际费用记 unknown。** token 使用量来自真实响应。
- 新入口：[engineering_closeout_smoke.py](../benchmarks/engineering_closeout_smoke.py)。它调用原 AgentRuntime，不实现第二个 Agent 循环；必须显式 `--execute-authorized`，输出目录必须不存在。`--cases` 只用于选择冻结列表中尚未执行的场景。

7 个错误恢复场景在用户任务中明确要求模型先发送一次指定的无效调用，再按实际工具反馈纠正。它们验证错误反馈是否可用、失败是否改变状态、纠正是否只提交一次，不衡量模型自然任务中犯错的频率。第 8 个场景检查分页读取、历史回读、任务笔记和 TODO 完成链路。

## 3. 分批结果

### 首轮测试脚本问题：live-v1

首个模型请求正确返回指定的 rewrite_todo_list 调用，但新脚本把相对路径写入 Task.repository，ToolContext 则使用绝对路径。工作区身份比较因此返回 descriptor_binding_mismatch，在执行工具前停止。

只读核查确认 session、参数 hash、tool_name 一致，只有 workspace 路径表示不同。脚本统一绝对路径后进入 live-v2，未放宽任何生产身份校验。首轮保留，消耗 1 次请求，输入 2068、输出 69 tokens，不计为产品场景成绩。

### 预定工程场景：live-v2 + live-v3

| 场景 | 批次 | 请求数 | 结果 |
| --- | --- | ---: | --- |
| 重复 removed ID | v2 | 4 | 通过：错误可恢复，revision 仅从 1 增至 2 |
| 无效 replaced_by | v2 | 3 | 通过：修正后只提交一次 |
| 用 rewrite 重开 completed TODO | v2 | 4 | 通过：改用状态工具并提供理由 |
| 无计划时 update_status | v2 | 2 | **失败：模型回读 plan:0 后任务崩溃** |
| 重开 TODO 缺少理由 | v3 | 3 | 通过：补理由后提交 |
| 取消 TODO 缺少理由 | v3 | 3 | 通过：补理由后提交 |
| rewrite 遗漏 removed_items | v3 | 3 | 通过：显式移除后提交 |
| 文件分页 + 笔记 + 历史回读 + TODO 完成 | v3 | 15 | 通过：最终标记、笔记、历史与计划持久化均核验 |

v2 在发现无计划场景失败后停止；确认原因后，v3 只执行剩余 4 项，没有重跑通过项或修改生产实现。两个批次的策略、模型和预定检查保持一致。最后一个场景的计划 revision 为 1、2、3、4，全部与成功变更对应；源文件保持不变。

合计 **38 次真实请求**，包括首轮脚本问题的 1 次；响应报告输入 **166759 tokens**、输出 **4013 tokens**。这些数字不代表实际费用。全部网络尝试成功并报告用量，没有未知用量或未结束的网络尝试。

## 4. 初次发现的工程问题（修复见第 7 节）

### 无计划反馈指向不可读引用

初始任务没有 TODO 计划。模型按测试要求调用：

```json
{"name":"update_todo_status","arguments":{"expected_revision":1,"item_id":"keep","status":"pending"}}
```

程序正确返回 revision_conflict，current_revision=0、committed=false，但同时提供 `plan_ref="plan:0"`，并继续使用通用建议：

> Read plan_ref with read_history; copy current IDs and revision ...

模型下一轮实际返回：

```json
{"name":"read_history","arguments":{"ref":"plan:0"}}
```

后续失败链：

1. `tools/plan.py::TodoInputError` 在无计划时仍给出不可回读的 plan:0 和通用回读建议。
2. `persistence.py::read_history` 对不存在的计划引用抛出 KeyError，这是存储接口的既有行为。
3. `tools/history.py::ReadHistoryTool.run` 没有把该异常转为工具错误；网关的普通异常分支捕获 OSError、ValueError，未覆盖 KeyError。
4. 异常进入 Runtime 外层通用捕获，最终错误被标为 provider_error，报告摘要只有 `'plan:0'`。

这条失败调用没有产生正常的 ToolResult。账本中 read_history 的 Effect 留在 executing，初始 update_status 的 Effect 为 failed。此处是只读历史操作，未观察到文件或 TODO 被错误修改，但错误归类及终态记录仍不完整。

服务器另建了不调用模型的最小复现，直接通过 ToolGateway 请求无计划任务的 plan:0，稳定得到 `KeyError('plan:0')`，结果位于 `offline-missing-plan-repro/result.json`。

此前单元测试能验证“修正输入后可创建计划”，但修正输入由测试直接提供，没有沿着实际反馈执行 read_history，因此漏掉了这段跨工具链路。125 项回归通过不等于此真实链路已经覆盖。

后续需要修复的边界是：无计划时给出创建计划的有效动作；不存在的历史引用返回有界、可恢复的工具错误；工具错误不冒充 Provider 错误，并准确结束 Effect。本轮未修改这些生产逻辑，也未以提示词绕开问题后宣布通过。

## 5. 工程、引用、语义和费用分开记录

每批使用既有 `working_result_report.py` 生成 layered-report.json。由于没有真实价格／CNY 费用回执，费用保持 unknown，通用报告不会据此宣称整体工程通过。实际契约检查保存在 engineering-checks.json 和 final-audit.json，不能用“费用未知”抹去 missing_plan 的已知失败。

没有提供独立语义审核，语义维度保持 not_reviewed。最后标记、TODO 状态、revision、源文件 hash 等属于预定可机械检查条件，不把这些检查推广为一般任务正确率。原 W15/W16 和历史八格结论不改判。

## 6. 证据、清理与结案

本地目录：`.patchloop/closeout-live-20261012/`。

- [最终审计](../.patchloop/closeout-live-20261012/results/final-audit.json)：8 个场景、请求与账本核验。
- [Linux 回归日志](../.patchloop/closeout-live-20261012/results/linux-regression.log)：125 项通过，0 跳过。
- `results/live-v1`、`live-v2`、`live-v3`：各批配置、任务、SQLite、轨迹、模型返回与工具结果。
- `results/offline-missing-plan-repro`：零模型调用的缺陷复现。
- `source-manifest.json`、`results/smoke-v2-source.sha256`、`results/smoke-v3-source.sha256`：初始快照及测试脚本修订身份。生产源码在各批间未改变。

38 个请求的响应摘要完整性检查错误为 0，提交事件的请求 ID 与账本完全一致，报告请求数与账本一致。结果包共 108 个文件，其中 107 个内容文件逐项 hash 校验通过；另一个文件是校验清单。

结果包 SHA256：`2d5e2cd6efe1903053300b32d7c3823222707bca2ffeb47485e1ec42bcfd7731`。

服务器临时凭据及本地传输副本已删除，本地原始 `.env` 未改动；SSH 转发已关闭。下载归档扫描未发现本轮真实 API key。Ruff 对新增验收入口检查通过。

**初次测试结案：已验证大部分工程收尾有效，保留一个明确的恢复链路缺陷。** 其后已按下节完成修复和定向复验，原失败轨迹保留。

## 7. 恢复链路修复与定向复验：live-v4

日期：2026-10-12。用户要求继续复用成熟机制，修改后仅测试受影响场景，已通过场景非必要不补测。

### 修复范围与复用方式

- 复用 Pydantic 结构化契约及已有 ToolContractError、ToolFailureV1、ToolGateway 和 Effect 终态提交链路，不增加新的异常框架或 Agent 循环。
- TodoInputError 在没有计划时返回 `plan_ref=null`，明确要求 `rewrite_todo_list(expected_revision=0)`、新条目不带 ID；错误正文不再构造 plan:0。已有计划的修订冲突仍返回真实计划引用。
- ReadHistoryTool 在存储读取边界把查无引用的 KeyError 转成 `invalid_evidence_ref` 工具错误，兼容两种输出策略和两种工具契约。模型收到纠正建议后可继续；存储损坏、hash 校验失败等 ValueError 仍按执行错误处理，没有用全局捕获掩盖内部故障。
- 新增跨工具 Runtime 回归，强制走“无计划更新 → 旧的 plan:0 回读 → 创建计划”，核对工具响应完整、任务完成、失败操作终态与唯一成功提交。

### 测试范围与结果

定向离线选择 20 项：新历史读取与恢复回归 14 项，加已有 TODO 用例中直接受影响的无计划、修订、ID 和 schema 检查 6 项。Windows 正常权限下 20 项通过；沙箱首次因 WinError 5 无法解析临时路径，不计产品失败。Linux 首次 19 项通过、1 项新测试断言失败：账本按 step_id 排序，不保证调用时间顺序。断言改为按 provider_call_id 核对终态后，仅重跑该项并通过；未重复另外 19 项。其后仅格式化新测试，AST 与服务器运行版本相同。四个受影响代码／测试文件 Ruff 检查通过。

真实复验沿用原冻结 binding、模型、任务、阈值和检查，不修改实验提示来绕过缺陷，只执行：

```bash
.venv/bin/python -u -m benchmarks.engineering_closeout_smoke \
  --binding binding.json --env-file smoke.env --output live-v4 \
  --execute-authorized --cases missing_plan
```

| 检查 | 结果 |
| --- | --- |
| 预定无效 update_todo_status 调用 | 恰好一次；返回 revision_conflict，未提交 |
| 模型下一步 | 按反馈调用 rewrite_todo_list 创建 Inspect，没有读取 plan:0 |
| 最终计划 | revision=1，一个 pending 条目；只有一次成功修改 |
| 任务／Effect | 任务 completed；两个 Effect 分别 failed、succeeded，无 executing 残留 |
| 请求与完整性 | 3 次请求全部成功；响应完整性错误 0，提交 ID 与账本一致 |
| token 用量 | 输入 7655，输出 280；实际费用仍 unknown |
| 范围 | 10 项预定机械检查全部通过；无 LLM 压缩，源文件未变 |

旧的七个通过场景没有重跑；完整 125 项回归也没有重跑。真实模型走有效创建路径，旧 plan:0 的容错路径由上述确定性 Runtime 回归覆盖。跨批累计请求为 41 次，输入 174414、输出 4293 tokens，包含之前失败与脚本问题，不是单次成功成本。

### 证据与状态

- [复验审计](../.patchloop/closeout-live-20261012/fix-v4-results/fix-v4-audit.json)。
- [真实场景检查](../.patchloop/closeout-live-20261012/fix-v4-results/live-v4/engineering-summary.json)。
- `fix-v4-results/` 保存原始轨迹、SQLite、模型结果、Linux 首次及单项重测日志和实际运行源码；`fix-v4-final-source.json` 标识修复版本，旧版结果未覆盖。
- 归档 SHA256：`9bb4b368467a256382cd6e7b3e59ae8e1e2b061d6db26dc1f1b68a31b5c73f24`。本地 26 个内容文件全部通过 hash 校验，另附清单；扫描真实 API key 为 0 次。
- 远端临时凭据、本地传输凭据已删除，原 `.env` 未改动，SSH 转发已关闭。

本轮发现的恢复链路缺陷已收口，可以继续独立开发任务。此结论只覆盖工程验收范围，不改变旧压缩实验、检索收益、语义审核或费用未知的结论，不恢复 X01–X04。
