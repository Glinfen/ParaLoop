# P3-04 独立 Agent 复核指南

本指南执行 [P3-04 检索与仓库地图实验方案](PHASE_3_RETRIEVAL_EXPERIMENT_PLAN.md) 的四阶段复核。复核者是与被测 Runtime 分离、使用新上下文的 Agent。结论只能称为“Agent 复核／Agent 评分”，不能称为人工标注或人工真值。

## 通用隔离与记录

- 每阶段创建新上下文，只提供该阶段材料。记录 Agent 身份、会话标识、可取得时的模型标识、UTC 时间、实际工具读取范围及输入／输出 SHA-256。共享文件系统上的提示词限制是程序性隔离，不是操作系统访问控制；报告须披露此限制。
- 复核文件留在 `.patchloop/retrieval_experiment/` 私有目录，不复制进被测语料或 prompt。不得读取开发诊断、组别、其他运行的评分或 `blind-key.json`，除非本节明确要求。
- 不确定、冲突、证据不足和无法核对写成 `uncertain` 或 `rejected`，记录具体原因。题目、查询或 gold 更改后，重新计算哈希并复核。自动路径与哈希校验不能替代语义判断。
- 如果复核 Agent 通过同一付费代理调用模型，费用先纳入用户授权的总额；Codex 子 Agent 用量与实验 Provider 批次分列。

## 第一阶段：60 题盲写查询

只交 `.patchloop/retrieval_experiment/p3-04-stage1-blind-query-review.zip` 中的题面和模板，不交原查询、目标实现、gold 或搜索结果。每题写 1–3 条自然检索线索，保留 `id`、`prompt_sha256`，填写 `reviewer: agent:<id>` 与 `reviewed_at`。题面不足时退回，不从答案猜路径。

交回覆盖 60 题的 `query-rewrite-reviewed.json`。维护者保存输入 ZIP 和输出 SHA-256，运行 `benchmarks/import_retrieval_queries.py`，核对 `query-import.json`，重锁 manifest 并重跑开发诊断。私有 `query-provenance.json` 包含 `status: agent_blind_rewritten`、`reviewer`、`reviewer_session`、`reviewed_at`、`input_packet_sha256`、`reviewed_packet_sha256`、`source_tasks_sha256`、`offline_tasks_sha256`、`manifest_sha256`、`isolation: fresh_context_packet_only`、`access_audit: self_reported`。

正式保留集和真实 Agent 批次开始前，若仅部分题面修订，可向新的盲写 Agent 只交这些题面的独立包。未改题保留原查询及原始复核输出；将新记录合入覆盖 60 题的文件，通过 `--replace-prior-review` 导入并归档旧导入凭证。`query-provenance.json` 的 `review_batches` 逐批记录题号、真实身份／会话、输入和原始输出的路径／哈希及隔离审计。各批题号须互不重叠并覆盖全部 60 题，每行须与对应 Agent 原始输出一致；不能仅修改哈希来沿用旧题面的盲写结论。已经执行正式保留集或真实 Agent 时，导入器禁止这种替换。

## 第二阶段：78 题 gold 复核

查询封存后，向新 Agent 提供 `review-packet.md`、冻结只读语料、两份任务文件和私有 `gold/offline_gold.json`、`gold/agent_gold.json`。不提供 A/B/C 结果。可按仓库分给三个独立 Agent，每个负责 26 题。

逐题核对题面、目标行为、功能族与 split、每个必要证据组及等价替代、路径、符号、行段、原文 SHA-256、关系结论的确定性。每题记录 `id`、`verdict`（`accepted`／`revised`／`rejected`／`uncertain`）、`evidence_checked`、`task_checked`、`rubric_checked`、具体 `notes`、`reviewer`、`reviewer_session`、`reviewed_at`。维护者修订后须再复核最终版本，不能沿用旧结论。

离线 `ambiguous` 表示同名符号或多个实现需要分别定位和区分，评分要求覆盖全部必要证据组；它不表示题面存在未解决的用户意图。复核包必须保留源码原文，包括反引号、缩进和换行。

合并为私有 `gold-review.json`：协议 `patchloop.retrieval-agent-gold-review.v1`、`status: agent_reviewed`、78 个唯一 ID，并绑定最终 manifest、两份任务文件和两份 gold 的 SHA-256。只有全部 `accepted` 或 `revised`、三个检查项为 true、理由和身份完整才通过。`rejected`、`uncertain` 或哈希过期会阻止正式保留集与真实 Agent 调用。

每仓原始复核输出还须提供实际 `reviewer_session`、`access_audit: self_reported` 及 `input_sha256`（manifest、两份任务、两份 gold、复核包共六个哈希）。合并器保留实际身份和会话；评测入口核对原始输出的哈希、输入版本及逐题结论，维护者不能替原 Agent 改成通过状态。

旧 gold 中的 `review_record` 属于草案来源字段，可能仍写着原人工复核占位语；它不代表已复核，也不是当前门槛。当前唯一的通过记录是上述逐题 `gold-review.json`。

## 第三阶段：既有保留题重叠

另启独立 Agent，只交本轮和既有 SWE-bench 保留集的 ID／仓库来源／功能族元数据，不交后者题面、补丁或评分。记录来源、输入 SHA-256、冲突 ID、身份与会话。冲突则换题并重走前两阶段；拿不到既有元数据则保持待核。

私有 `overlap-review.json` 的通过状态为 `agent_checked_no_overlap`；还需 `reviewer`、`reviewer_session`、`checked_at`、`scope: id_and_repository_metadata_only`、`source_holdout_metadata_path`、`source_holdout_metadata_sha256`、`conflicts: []` 及当前 manifest／两份任务文件的 SHA-256。本轮既有 lock 只有实例 ID 和仓库来源，缺功能族；两个仓库集合不相交可排除同一仓库／实例级复用，不能证明跨仓库语义上绝无相似题。

## 第四阶段：真实运行后的盲评

运行 `score_retrieval_agent.py prepare` 后，只交 `blind-review.json` 给新复核 Agent，单独保管 `blind-key.json`。逐例判断证据组、结论依据、错误确定性陈述和失败归因，填写具体理由。无法判断的例子保留未决，不强填布尔值。

封存后写 `blind-review-provenance.json`：协议 `patchloop.retrieval-agent-blind-review.v1`、`status: agent_reviewed`、`reviewer`、`reviewer_session`、`reviewed_at`、`key_access: false`、`access_audit: self_reported`、原始及已评包 SHA-256、`unresolved_cases: []`。存在未决或哈希漂移时 `finalize` 不得揭盲。最终报告披露复核模型、访问范围、隔离局限和共享模型偏差。
