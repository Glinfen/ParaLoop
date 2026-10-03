# TODO 与上下文限制修复：服务器验收结果

2026-09-28。已完成 `PHASE_3_RETRIEVAL_RUNTIME_REPAIR_PLAN.md` 的代码实现、E0 验收和待执行实验材料。根据用户要求已安全暂停，真实付费实验尚未启动，等待明确恢复指令及匹配新修订的续跑授权。

## 实现范围

| 任务 | 结果 |
| --- | --- |
| TASK-01 | 在临时 SQLite／工作区复现 R1 计划回退、R2 大工具批次越界、R3 Runtime／Gateway 准入口径差异；保存修复前后证据 |
| TASK-02 | 计划事务提交后同步 Runtime 与 ToolContext；普通 task／checkpoint 写入校验完整计划；专用状态一致性失败保留已提交计划和原 checkpoint；区分准备与提交事件 |
| TASK-03 | 实际 JSON Schema 说明 TODO ID、revision、历史证据引用；参数冲突返回可纠正反馈；保留顺序执行、no-op、重试限制和证据验证 |
| TASK-04 | Runtime、Context Builder、完整／分段压缩与 Gateway 共用完整请求投影；冻结和费用预留前准入；记录输入估算、保守 guard 单位、输出额度、安全余量和限制来源 |
| TASK-05 | 原始脱敏结果先入历史；整个工具组最多 4,000 估算 tokens／16,000 字符，保留有效 JSON 与关键回执；完整压缩不足时最多四段独立摘要、一次合并；回执恢复和用量去重 |
| TASK-06 | 形成 E0 JSON、JUnit、Ruff、原始失败对照及请求／状态回执证据；覆盖连续 30 步与三种摘要崩溃边界 |
| TASK-07 | 新增 `runtime-repair-v1` 冻结、E1／E2／E3 选择、门槛校验和调度恢复；保留历史费用，拒绝错误授权、源码变化和保留集重复执行；交付待执行材料 |

Provider 持久化 schema 升至 11，为分段／合并请求扩展既有逻辑请求键。非空 v10 回执和 attempt 的迁移、旧 checkpoint、非分层计划及原有 ownership／effect 协议均有回归验证。没有修改 A/B 的搜索与排序逻辑；相关文件哈希与原冻结清单相同。

## 服务器与验证

- 登录：`glinfen@lab-pc`。
- 独立目录：`/home/glinfen/patchloop-runtime-repair-01a0e7cd`。
- Python：复用服务器现有 Python 3.12 测试环境。
- 计划指定回归及新增验收：**216 passed**。
- 迁移、Provider、ownership、诊断持久化、effect 恢复补充回归：**173 passed**。
- Ruff 全量检查通过；389 项测试没有失败或跳过。
- 三个语料快照均与原 manifest 哈希一致，语料约 66 MB。
- 本地交付源码和测试逐文件哈希均与服务器验收版本一致。

冻结代码哈希：

```text
47703c9a602651630867ad8728aa0cf7dec4c4f364c54205369ca6440ae43174
```

三个连续运行 fixture 均完成 30 步。分别在首段摘要回执提交后、合并回执提交后、新 epoch checkpoint 发布前中断并恢复。每个 fixture 的四份计划最终 revision 均为 10，epoch generation 为 18，假 transport 尝试数与准入记录数均为 54，重复提交数和费用预留均为 0。完整来源压缩、有界分段压缩及 mandatory／段数／token／费用不足的受控暂停均已覆盖。

以上请求数来自可计数的假 transport，经过真实 ProviderGateway 的本地验证；没有向真实模型发送请求。远端模型窗口和真实分段压缩效果尚未验证，分段缓存命中没有被假定为旧前缀命中。原始历史配额继续生效，缺失捕获标记及分页读取已验证。

机器证据位于 `.patchloop/runtime-repair/repair-artifacts/`：

- `e0-report.json`：代码／测试清单哈希、语料哈希、四份计划 revision、准入／请求数、模式、来源范围、回执、缓存 usage、预留和结算状态。
- `required-regression.xml`、`persistence-provider-regression.xml`、对应 `.txt` 和 `ruff-final.txt`：最终验证结果。
- `r1-before.txt`、`r2-r3-before.txt`、`r3-before.txt`：修复前的确定性失败。
- `r3-before-zero-transport.txt`：在基线 Runtime 上先检查零 transport，再观察 Gateway 本地拒绝。
- `thirty-step-segment-0.json`、`thirty-step-merge.json`、`thirty-step-epoch.json`：三种恢复审计。
- `controlled-pause-*.json`：不可恢复容量和累计预算的暂停证据。

## 待执行实验

冻结材料位于 `.patchloop/retrieval_experiment/revisions/runtime-repair-v1/`，服务器同路径下也保留一份。包括 protocol lock、准确源码清单、A/B 工具 Schema、绑定配置、schedule、E0、原 preflight、旧费用账本基线和余额快照，没有生成续跑授权。

| 阶段 | 冻结调度 | 调用上限 |
| --- | --- | --- |
| E1 | `agent-d01`、`agent-p01`、`agent-r01`，每仓库一道，沿原顺序进行 A/B | 6 次 |
| E2 | `agent-d02`、`agent-p02`、`agent-r02`；直接并入 E1，不挑选重跑 | 新增 6 次 |
| E3 | 原 12 道 Agent 保留题，A/B 各两次；须先通过 E2 盲评门槛和暴露审计 | 48 次，尚未执行 |

仍使用原 `local-openai / gpt-5.6-luna` 配置和 v2 预算：16 步、600 秒、64,000 上下文输入额度、累计 1,100,000 输入／32,000 输出 tokens、40 次逻辑工具调用、普通请求输出最多 8,192 tokens。绑定窗口属于配置声明。原代理地址从旧 lock 保留，连通性未验证。

共享账本保留全部 24 次旧尝试，估算已结算费用约 **0.15462832 美元**，没有未知用量或悬空预留；总余额约 **99.84537168 美元**。每次尝试／开发／正式／总上限仍为 **1.5／27／72／100 美元**，开发推进不能侵占正式阶段的 72 美元预留。缺少回执的外部裁判费用继续单独披露。

runner 的 `--revision runtime-repair-v1 --substage E1|E2|E3` 必须与 stage、授权范围、金额、停止条件及冻结调度一致。E2 要求 E1 每臂至少 2/3 可评分答案；E3 要求完整开发集每臂至少 5/6、内部可靠性故障为 0、B 的盲评证据正确率不低于 A。源码变化、旧费用丢失、未知用量或保留集重复执行均在发送前拒绝。已结算但调度结果行尚未写入的中断，可从持久化结果恢复进度，不重新执行该样本。

没有传输项目 `.env`、清零旧账本、覆盖旧实验报告或启动真实付费批次。当前交付证明运行协议通过确定性验收；检索质量结论须等待新授权后的锁定 A/B 实验。

## 暂停断点与续跑

暂停检查点：`.patchloop/runtime-repair/repair-artifacts/pause-checkpoint.json`；服务器对应文件：`/home/glinfen/patchloop-runtime-repair-01a0e7cd/repair-artifacts/pause-checkpoint.json`。记录源码哈希、E0、协议材料及证据文件哈希、阶段进度、权威账本位置、24 条历史结算和恢复条件。没有遗留实验或测试进程、未知用量或未结算预留，没有自动续跑任务。

断点为 **E0 完成，E1／E2／E3 均未启动，下一阶段 E1**。实际 `recovery_v1` 工具 Schema 已冻结并直接对比验证；此前未发布的首版候选保存在草稿归档中。

恢复时先核对检查点中的源码、报告、协议和语料哈希；源码未变时复用已通过的 E0。必须重新读取服务器 `.patchloop/retrieval_experiment/evaluation-budget.json`，不能用本地旧副本覆盖或重置服务器账本。明确恢复并取得新修订的匹配授权后，从锁定 E1 调度继续；已完成且已结算的尝试依据持久化结果跳过，保持原阶段门槛，不自动恢复历史旧修订的停止样本。

服务器工作区和完整快照均保留；快照位置和哈希另存于 `repair-artifacts/pause-snapshot-receipt.json`，本地保留同名回执和暂停材料备份。续跑前不删除工作区、快照、账本或持久化状态。
