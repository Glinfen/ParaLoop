# P3-04 Agent 保留集零 Token 拒绝后的续跑方案

## Goal

`runtime-repair-v4` 的 E3 首条 `agent-d03` B 组请求因额度耗尽返回 HTTP 503，runner 按未知用量停批。用户已确认该请求最终费用为 0、0 Tokens，且未进入上游模型推理；共享账本已单独对账，原始结果和 `stop_batch` 保持不变。本方案建立一个新修订的**完整保留集批次**，在不重写 v4 E3 历史、不挑选已观察答案的前提下取得原计划的 48 次 A/B 配对观察。

本方案只处理这次零 Token、未推理的外部容量拒绝。若再次出现未知用量、内部可靠性故障或模型已处理保留题，应按新批次停批，不再套用本例外。

## Design

- v4 E3 永久保留为已停止的不完整批次：1 次发送、HTTP 503、0 Tokens／0 美元的用户确认、47 次未启动。新批次不得改写或恢复 `holdout-runtime-repair-v4/results.json`、任务状态或轨迹。
- 新修订 `runtime-repair-v5` 使用新 run ID、授权、lock 和源码哈希。保留原 12 道 Agent 保留题及冻结的 24 个配对 block，A/B 各 24 次；从第一条重新执行，v4 的零 Token 请求只列入中断历史，不算作 v5 的模型样本。复用依据是用户确认没有上游推理或答案暴露，而不是仅凭零费用。报告显式披露这一依据及缺少独立代理回执截图的限制。
- 模型绑定、定价、每次／正式／总账上限 1.5／72／100 美元、任务预算、A/B 工具与检索逻辑、Runtime 行为和独立盲评方式沿用 v4。v4 E2 的 A/B 选择和盲评报告按哈希固定；v5 不再用保留集调整策略，也不重跑开发集。源码因协议控制代码变化而重新计算完整哈希，同时锁定执行路径文件哈希、工具 schema、绑定和数据哈希，证明模型面对的处理没有改变。
- 共享账本沿用现有 52 条已结算记录、0.53037896 美元；v5 最多新增 48 次，每次上限 1.5 美元，正式阶段最多 72 美元、总账不得超过 100 美元。v4 零费用仍占历史请求数，不重置成本或删除失败。启动前重新核对账本、授权、额度可用性、语料和快照；没有可靠用量立刻停止。
- 这是对原 E3“只运行一次锁定批次”约束的明示修订：v4 已停，v5 是因首次请求在推理前遭拒而重新预注册的一次完整批次。任何真实模型输出、已计费推理或保留集评分都不得作为再次复用题集的例外。v5 仍只允许一次锁定批次，失败全部计入完成率，不事后挑选重跑。

## Implementation Tasks

### TASK-01：锁定 v4 终止与外部零 Token 证据

**Files / Symbols**

`repair-artifacts/v4/e3-v4-stop-report.json`、`e3-v4-zero-cost-reconciliation.json`；`src/patchloop/evaluation/retrieval_runtime_repair.py` 的锁校验。

**Changes**

增加 v5 入场检查：要求 v4 只有这一次 E3 请求、原结果仍 `stop_batch=true`、HTTP 503 和请求 ID 与封存哈希一致、账本已结算为 0、没有其他保留集记录；冻结用户对 0 Tokens／未推理的确认和访问限制。任一项漂移则发送凭据前拒绝。

**Tests / Done When**

更改 v4 原结果、账本、请求身份或加入第二条 holdout 记录，均使 v5 预检失败；预检不发模型请求。

### TASK-02：新修订及恢复入口

**Files / Symbols**

`src/patchloop/evaluation/retrieval_runtime_repair.py`、`benchmarks/freeze_retrieval_runtime_repair.py`、`benchmarks/run_retrieval_agent.py`。

**Changes**

扩展已有修订／调度抽象支持 `runtime-repair-v5` 的 E3-only 批次。新 lock 引用 v4 E2 评分哈希、v4 E3 停批与零费用对账、原保留题调度、当前执行路径哈希和共享账本基线。runner 仍拒绝普通旧保留集复用；唯一许可是 TASK-01 锁定的零 Token、未推理 v4 请求。新 run 目录独立，不能从 v4 状态恢复或改写 v4。必须使用仅限 v5 E3 的新授权；v4 E3 授权不继承。

**Tests / Done When**

允许锁定的零推理例外且仍拒绝其他旧 holdout、未授权 v5、重复 v5、变更 Runtime／检索逻辑、超预算或未知用量；可中断恢复已结算 v5 样本而不重复发请求。

### TASK-03：服务器无模型预检与封存

**Files / Symbols**

`benchmarks/audit_runtime_repair.py`、`tests/unit/test_runtime_repair_protocol.py`、服务器 `repair-artifacts/v5/` 与 `.patchloop/retrieval_experiment/revisions/runtime-repair-v5/`。

**Changes**

运行强制回归、针对性恢复测试、Ruff、源码／语料／工具 schema／账本校验；制作 v5 E0 报告、授权草稿和服务器快照。检查本机代理容量和 SSH 通道，但不发送测试生成请求。报告明确 v4 中断与 v5 样本的边界。

**Tests / Done When**

所有 E0 必需检查通过，账本无未知或悬空项，v5 授权仍为 `approved=false`，没有 v5 模型请求。交付锁与报告哈希供审查。

### TASK-04：单独授权后的 v5 E3 与盲评

**Files / Symbols**

`benchmarks/run_retrieval_agent.py`、`benchmarks/score_retrieval_agent.py`。

**Changes**

仅在用户批准与 v5 完全匹配的 48 次／72 美元范围后启动。逐次结算并按原停批规则立即停止；完成后由独立上下文 Agent 仅看匿名包盲评，报告配对正确率、证据完整性、共同成功样本成本和全部失败。v4 的零 Token 请求在历史表中披露，不并入 v5 的 48 次分母。

**Tests / Done When**

结果、账本、盲评 provenance 和运行快照可复核；若未完成或再次停批，不以部分样本给出保留集优劣结论。

## Execution Order

TASK-01 → TASK-02 → TASK-03 → 单独授权 → TASK-04。

## Blockers

- TASK-04 已取得匹配 v5 的单独授权并启动，但第 12 次请求的 HTTP 502 与未知用量触发冻结停批。v5 原批次不能继续；若仍需完整 Agent 保留集结论，必须另行处理样本有效性和新协议，不能扩展这份 v5 授权。
- 用户确认的 0 Tokens／未推理已作为复用依据；尚无独立代理回执截图。此证据限制必须在最终报告披露，不得写成独立审计确认。

## 当前执行断点（2026-09-30）

TASK-01 至 TASK-03 已完成：v4 原停批与对账记录按哈希冻结；v5 恢复入口通过针对性测试；服务器 E0 为 233 + 173 = 406 passed，7 项确定性运行时检查通过。新源码 SHA-256 为 `242ba98d0865067b3794b7b4f222cdb89954511532ed30cf5c0132a1c9b62bb1`，v5 协议锁 SHA-256 为 `c8f6cf32daf324811bb0e9dd064b441117cd50d0c9c6251c50a422c6d65837e0`。授权草稿为 `approved=false`，用它调用服务器 runner 会在发出模型请求前拒绝。尚无 v5 运行目录、模型调用或新增费用。TASK-04 等待与此锁匹配的 v5 E3 单独授权；详细证据与快照见 [续跑结果](PHASE_3_RETRIEVAL_RUNTIME_REPAIR_CONTINUATION_RESULT.md)。

后续已取得仅限该批次的用户授权并启动 TASK-04。第 12 次尝试因 HTTP 502 且最后请求用量未知触发原定立即停批：11 次完成，36 次未启动。v5 原批次保持停止；最终代理费用仍待对账，详情及停批原件见 [续跑结果](PHASE_3_RETRIEVAL_RUNTIME_REPAIR_CONTINUATION_RESULT.md)。本方案的零 Token 例外只适用于已确认未推理的 **v4 首次请求**，不得自动套用到本次 v5 HTTP 502。
