# P3-04：索引生产化、证据检索改进与后续实验

日期：2026-10-02。状态：待开发与验证。本文不表示实验增益已成立，不启动真实模型调用。

关联：[第三阶段计划](PHASE_3_DEVELOPMENT_PLAN.md)、[原检索实验方案](PHASE_3_RETRIEVAL_EXPERIMENT_PLAN.md)、[首次实验结果](PHASE_3_RETRIEVAL_EXPERIMENT_RESULT.md)、[修复与续跑结果](PHASE_3_RETRIEVAL_RUNTIME_REPAIR_CONTINUATION_RESULT.md)。

后续执行依据（2026-10-02）：[实现交付记录](PHASE_3_RETRIEVAL_IMPROVEMENT_DELIVERY.md)与 [DeepSeek E1a 结果](PHASE_3_RETRIEVAL_DEEPSEEK_E1A_RESULT.md)已记录本轮进展。E1a 暴露两次压缩摘要超限，进入 E1b 前须完成[压缩可靠性优化与续评方案](PHASE_3_COMPRESSION_RELIABILITY_PLAN.md)；本文的检索质量门槛继续有效，原始实验结果保留。

## 1. Goal

完成 P3-04 必须交付的索引生命周期与时效性保障，修复当前检索和证据呈现中的具体缺陷，再验证增强搜索能否帮助 Agent 找齐证据并完成回答。

本轮区分三个交付：

1. **基础交付**：生产工具可复用索引，修改后不返回过期结果，工作区不混用，性能开销可测量。无需先证明解题率提升。
2. **候选改进**：查询相关性门槛、准确的片段与行号、保留标识符的输出裁剪、有界探索与收尾。通过回归后可供选择，真实增益另验。
3. **效果结论**：在新的冻结协议下比较基础工具与增强工具。旧 48 次只能用于诊断，不能继续称为未使用的保留集。

不加入 embedding、LLM 重排、PageRank、多语言索引或跨 Session memory；repo map 留在独立实验分支，不进入本轮对照。暂不开发增量 AST 更新；先测当前全量内容校验与重建的成本。本文不把“索引命中”“证据被看到”“最终解释正确”当作同一指标。

## 2. Design

### 2.1 证据支持的结论与待确认原因

| 观察 | 当前证据 | 本轮处理 |
| --- | --- | --- |
| 未变化仓库重复解析成本高 | 原生命周期矩阵暖查询降幅约 95%～97%，来自指定实验适配器 | 收口生产路径，重新测量；不把原实验数字直接贴到普通 CLI |
| 增强工具未展示端到端优势 | v5＋v6 中 A/B 完成数 20/24、16/24；证据完整可见且引用 16/24、10/24，A 另有一项不可检查 | 保留基础工具；候选收益必须独立验证 |
| 一些失败没有使用增强搜索 | 六个仅 A 完整覆盖的配对中，`agent-d05/r1`、`agent-p05/r1` 的 B 没调用 `search_code` | 不把 B 的全部失败归因于索引 |
| 候选可以完全不相关 | `RepositorySearch.search` 只要求总分大于 0，而 `_score` 对 Python 文件有固定正分 | 查询相关性决定入选资格，先验分只能参与排序 |
| 排序正文与展示正文脱节 | `_symbol_text` 取符号正文，`_snippet` 只展示开头最多 12 行；结果的行范围却是整个符号 | 明确符号范围与实际片段范围，展示匹配位置 |
| 裁剪可能损坏证据身份 | `context/tool_batch.py::_shrink` 会递归截短字典中的字符串，包括路径、符号名 | 按结果类型裁剪，身份字段不能切一半 |
| 评分存在观测缺口 | `agent-p06/A/r2` 呈现 JSON 解析失败；评分器以已生成的呈现事件判断可见性，且未处理 `read_history` 证据回读 | 对齐实际请求回执，支持历史来源映射，缺失则记 unknown |
| 工具预算耗尽 | 10 次模型回答失败均触及 40 次逻辑调用上限；A/B 各有 8 次触顶 | 预算提醒、预留最终回答机会，保持原上限做新对照 |

最后两类的具体因果关系仍需轨迹确认。不能由汇总调用次数断言“重复读了同一内容”，也不能由 JSONDecodeError 断言模型实际收到的请求一定损坏。本地现有 v6 产物包含汇总与结果副本，完整逐题 trace／SQLite 位于服务器工作区；获取失败只阻塞逐例归因，不阻塞已由代码确认的修复。

### 2.2 复用现有架构与版本边界

- 保留 `RepositorySnapshot`、`RepositoryIndexer`、`RepositorySearch`、`SearchCodeTool`、ToolGateway、Context Builder、Provider 回执和现有实验 runner；不创建第二套 Agent loop。
- 在 `TaskExecutionConfig` 增加冻结字段 `retrieval_profile = legacy_v1 | evidence_v1`、`exploration_policy = legacy_v1 | bounded_v1`。缺字段按 legacy 解释，默认值不改变旧序列化／哈希。新 CLI 选项与实验 lock 显式选择，恢复时不能改变。
- `evidence_v1` 定义候选检索与结构化 hit 协议；`bounded_v1` 定义共同保真裁剪、只读探索预算提醒与收尾。这样 A、B0 可以共享保真呈现，而不启用 B1 的新排序与片段。候选试验使用 `append_only + layered_v1 + recovery_v1`。依赖组合不满足时启动前拒绝，不能悄悄降级。
- 普通 CLI 当前已经注册 `search_code`。本文不自动移除它，也不把新候选策略设为默认。实验 A 不注册增强工具；B0 使用旧查询行为；B1 使用新查询行为。
- 源码、工具 schema、呈现版本、评分版本与查询协议全部进入新 lock。已有 pending ProviderRequest 必须按原内容恢复；不在同一个 request ID 下替换 schema 或正文。
- 基础缓存修复与候选排序独立提交。旧实验适配器和历史结果保留为可复现基线，不原地改写成新成绩。

## 3. Implementation Tasks

### RET-01：补齐逐例归因与可见性审计

**Goal**：能区分检索、呈现、模型使用和运行故障，防止在错误指标上优化。

**Files / Symbols**：`src/patchloop/evaluation/retrieval_scoring.py`（`automatically_check`、`_visible_in_event`）、`src/patchloop/runtime.py`（请求冻结与 `context.tool_batch`）、现有 Provider 回执读取接口；新增 `benchmarks/diagnose_retrieval_failures.py`；`tests/unit/test_retrieval_scoring.py`。

**Changes**：

1. 对旧 48 次建立只读诊断清单，重点复核六个仅 A 完整覆盖的配对、七个 B 回答失败及一个无法机械检查的样本。下载或读取时仅取得对应 trace、结果和必要回执，不复制 `.env` 或认证头；原产物只读，新分析写到独立目录。
2. 每个必要证据组记录：是否在允许语料内、是否进入候选、排序位置、是否进入原始工具输出、是否进入实际模型请求、是否被回读、是否被最终引用、主张是否得到支持。缺少某一环节记录时填 `unknown`，不能倒推。
3. 来源标识使用 task/call/request ID、快照摘要、路径、真实行段及内容摘要。结构化新增 `retrieval.observation`：profile、query、scope、candidate/eligible/returned 数、选中符号 ID、筛除原因计数、各阶段耗时、原始与呈现 tokens、被省略条目。详细候选只在诊断模式保存，不向模型发送全索引或 gold。
4. “模型看到”必须绑定实际发送的请求投影／已提交响应所对应的输入指纹；仅有 `tool.completed` 或已准备的 `context.tool_batch` 不足以证明请求成功到达模型。分别记录 `prepared`、`sent`、`response_committed`；用量未知的中断不补成可见。
5. JSON 解析按单条呈现处理。旧记录解析失败时仅在冻结请求回执可校验且可重建脱敏输入时恢复诊断视图；否则对应样本为不可判定。不退回原始工具全文冒充可见内容，不中止其他样本评分。
6. 支持 `read_history`：利用不可变 source ref、分页 offset、内容摘要映射回源工具证据，只计入实际返回并送入模型的页。仅见 history ref 或路径不算正文可见。
7. 主原因采用原方案分类；允许次要原因。`budget_exhausted` 是终止现象，要继续标注已知的候选／呈现／探索原因；无证据时保留 unknown。

**Tests / Done When**：工具全文有答案但呈现被裁掉不计命中；只准备未发送不计模型可见；通过历史回读的真实正文可计入；单条坏 JSON 不污染其他题。交付逐例证据表、可验证引用和缺失清单。旧原始分数不修改，新分析视图带版本。

### RET-02：收口生产索引生命周期

**Goal**：生产与实验复用相同索引生命周期，保证加速来自复用而非缩小检索范围。

**Files / Symbols**：`src/patchloop/tools/intelligence.py`（`SearchCodeTool`、`ExperimentSearchCodeTool`）、`src/patchloop/intelligence/index.py`、`models.py`；新增 `src/patchloop/intelligence/cache.py`；`benchmarks/measure_retrieval_lifecycle.py`、`tests/unit/test_intelligence.py`、`test_failure_evidence.py`。

**Changes**：

- 当前生产工具已有原子保存修复，但每次调用仍加载 JSON、构造 `RepositorySearch`；实验工具持有 `_searcher`。抽出共享 `RepositorySearchSession`，由工具实例持有，最多保留一个工作区的 snapshot/searcher；切换根目录时释放旧实例，不建立无限增长的全局缓存。
- 提供 `acquire(repository, cache_path, expected_corpus_digest=None)`。生产允许变更后重建；冻结语料传入 digest，漂移时明确拒绝。生命周期策略和排序 profile 分离。
- 身份至少含规范化工作区根、索引 schema／解析器版本、允许文件清单、逐文件内容摘要。Git revision 是诊断信息，不能替代工作树摘要。复用前继续检查新增／删除和内容，不以 mtime 或文件大小代替校验。
- 修复 `_index_file` 分别读取源码和 digest 的竞争窗口：同一份 bytes 同时用于摘要和按 Python 编码声明解码／AST 解析；构建后复核清单。查询期间选中片段的文件摘要与 snapshot 不一致时废弃该结果，最多重新获取一次；持续变化返回 `repository_changed` 错误，不返回混合版本结果。
- 持久化继续临时文件加原子替换。损坏／版本不符缓存可以重建；写缓存失败但内存构建成功可返回查询结果，并单列降级诊断。并发读者不得看到半份文件；两个写者的缓存是可重建派生物，不通过缓存宣称拥有工作区执行权。
- 新索引 schema 使用明确版本；旧文件加载后按版本选择重建，不能默认接受任意 version。参考关系仍标记为名称／导入启发式，不宣称精确调用图。
- 分别测扫描与内容校验、JSON 加载、AST 构建、搜索器初始化、查询、序列化、峰值内存和索引体积。暖查询没有 AST 构建，不等于零扫描或零磁盘 I/O。

**Tests / Done When**：未变化仓库重复查询 AST 构建次数为 0；新增、修改、删除、重命名、同长度同 mtime、语法错误及修复、工作区切换、缓存损坏／中断写入、构建期间改文件均有回归。性能同时比较旧冻结 L0、当前生产实现和新共享实现；不把 L0 的收益当成新版本相对当前实现的收益。Django 内存明显增大时须报告并限制缓存常驻，不能只报告暖耗时。

### RET-03：修复候选资格与查询定位

**Goal**：让无相关性的候选能被排除，并允许模型明确缩小搜索范围。

**Depends on**：RET-02；RET-01 为收益解释提供证据，但不阻塞已确认缺陷修复。

**Files / Symbols**：`src/patchloop/intelligence/search.py`（`search`、`_score`、`_query_seed_ids`）、`models.py`、`src/patchloop/tools/intelligence.py`（输入 schema）；`tests/unit/test_intelligence.py`、`test_retrieval_experiment.py`。

**Changes**：

1. 在 `evidence_v1` 新增可选 `path="."` 与 `query_kind=auto|symbol|text`；`max_results` 保持既有范围。path 走 ToolContext 的边界检查，按目录／文件边界匹配，不能用字符串前缀把 `src/a` 扩成 `src/ab`。`symbol` 模式先匹配原始名称或完整限定名，找不到时返回明确无匹配，不偷偷改成任意自然语言搜索；`auto` 才允许现有混合匹配。
2. 将候选资格与排序分开。入选必须存在查询相关的词项／名称／路径／稀疏语义重叠，或来自实际匹配种子的有来源关系。固定文件类型分和最近访问分不能单独使候选入选。首版保持原排序权重，先验证资格与呈现，不同时引入一套新权重。
3. 没有可解释查询词项时返回 `unsupported_query`，提示提供标识符或使用文本搜索；不把当前有限中文映射当作通用中文理解。对测试意图等宽泛词造成的噪声，用开发样本诊断，不为旧题逐题加入同义词。
4. 新结果采用版本化 envelope：`schema_version`、`status`（ok/no_match/unsupported_query）、`scope`、`snapshot_digest`、`coverage`、`hits`、`omitted_hits`。权限／读取失败仍是工具错误，不能伪装成 `no_match`；索引 parse_error 数和仅支持 Python 的范围在 coverage 中说明。无命中表示当前范围和规则下没找到，不宣称全仓库不存在。
5. 同路径只留一个符号会丢失多函数证据。新策略先按原分数稳定排序，每文件首个命中优先，剩余名额最多再取一个不同符号；总数仍不超过 max_results。完全相同 symbol ID 去重，文件级 module 命中不能用包住整个文件的范围冒充所有内部证据。
6. B0 保留旧资格、排序和每文件一个命中的行为用于对照，B1 使用新策略；两者必须共享相同语料、索引版本与生命周期。

**Tests / Done When**：无关英文／无法分词查询不再返回随机 Python 文件；最近访问不能制造相关性；精确同名符号保留歧义；同文件两个相关函数可返回；边界／解析错误不误报 no_match。增加独立构造的负例和长函数 fixture，不用旧 gold 名称作为实现白名单。

### RET-04：让检索片段与真实可见证据一致

**Goal**：展示命中位置，保留完整路径与行号，缩减输出时不会制造错误引用。

**Depends on**：RET-03。

**Files / Symbols**：`src/patchloop/intelligence/models.py`、`search.py`（`_snippet`）；`src/patchloop/context/tool_batch.py`（`bound_tool_batch`、`_shrink`）；`src/patchloop/tools/readonly.py`、`tools/history.py`；`retrieval_scoring.py`。

**Changes**：

- 新 hit 显式区分 `symbol_range` 与 `snippets[]`。每个 snippet 保存真实 start/end、正文、内容摘要和末行是否完整；不能把整个函数的 end_line 当作仅展示 12 行的范围。
- 以查询匹配行为中心选择片段：优先精确标识符／文本命中，其次词项覆盖数，再按行号稳定排序；窗口含上下文且不超过 8 行，合并重叠窗口。每个 hit 最多 2 个窗口；精确符号模式保留定义位置，必要时第二窗口提供正文。完整权重 features 留在诊断中，模型只看少量命中理由。
- 同一原始结果同时形成脱敏历史与有界呈现，现有历史捕获配额和缺失标记继续生效。`bounded_v1` 不使用 `_shrink` 递归缩短 path、symbol、ID、hash、status 或数字字段；容量不足依次减少次要说明、完整片段、完整 hit，保留 omitted/truncated 与可回读引用。只剩最小 envelope 仍放不下时明确处理容量，不伪造半个路径。
- `read_file`、`search_text` 按完整编号行裁剪，保留实际显示行段与下一读取位置。超长单行可显示前缀，但必须标记不完整，机械覆盖不能把该行记为完整证据。原始工具契约按版本兼容，旧结果不重新渲染。
- `read_history` 显示当前页的源引用与偏移，不能把历史文件内容当作当前工作树内容。查询输出的源摘要与当前快照关联；依赖变更时新查询重新取证。
- 4,000 估算 tokens／16,000 字符仍是整批工具呈现上限，不因多 hit、多工具或新字段扩容。先预留每个工具最小 envelope，再轮流给每个工具一个完整证据单元，之后继续按原调用顺序分配，避免第一项吃掉全部正文空间。
- 只读实验 A、B0、B1 共用新的保真裁剪。B0 的旧 hit 范围保留其原义，适配器只能按实际 snippet 字符串重建可证实行段；不得补发原来没有返回的正文。

**Tests / Done When**：第 100 行匹配的长函数不只显示开头；路径、符号名和 history ref 始终完整；JSON 可解析；同一轮多个工具均有最小身份信息；工具正文未发送不计可见；精确行号与源代码一致。用多字节中文、转义字符、超长行和窗口边界验证总预算。旧协议回归仍通过。

### RET-05：有界探索与最终回答机会

**Goal**：让模型在工具预算耗尽前收束证据，减少“继续调用已不可用工具直到重试失败”。

**Depends on**：RET-04。

**Files / Symbols**：`src/patchloop/evaluation/retrieval_agent.py`（`ExperimentToolGateway`、`EXPLORATION_INSTRUCTIONS`）、`src/patchloop/runtime.py`、`domain.py`、checkpoint 契约；`tests/integration/test_retrieval_experiment_runtime.py`。

**Changes**：

1. `bounded_v1` 仅先用于只读探索。`TaskBudget` 增加可选 `max_logical_tool_calls`，旧任务缺省为 None；实验锁为 40。去重逻辑调用计数来自持久化结果，恢复回放不重复计数。保持旧 hard limit 防线，拒绝调用也记录，不能把 40 改成 80 来取得提升。
2. 共同工具说明给出选用原则：字面报错用 search_text，已知路径读限定行段，符号／实现定位可选 search_code；大函数逐段取证，未确认关系写入 uncertainties。A/B 都使用同样规则，只引用实际注册的工具。不强制 B 先调用增强搜索，也不设置使用率达标奖励。
3. 在第 30、36 次调用完成后各发布一次尾部预算提醒，含剩余调用数、实际已读路径和可回读引用；不猜测 gold 还缺哪些证据。相同规范化参数＋相同资源／输出摘要的连续重复成功发现调用达到 3 次时最多提醒一次，不自动判它无用、不禁止必要重查。
4. 16 个模型步骤中最多前 15 个用于探索；在第 40 次逻辑调用完成或进入最后可用步骤时，于完整工具组安全边界设置 `finalization_pending`，明确要求依据已有证据回答并列出不足。保留最后一次请求所需输出／费用余量，若容量或预算不足则如实终止，不越过原总上限。
5. 最终请求保持冻结工具 schema 和消息前缀，使用尾部指令要求不再调用工具；不能为了关闭工具直接在同一 epoch 改写声明。若模型仍返回工具调用，记录为收尾失败并结束，不执行、不再次请求。无 pending effect、无 usage unknown 才允许该请求。
6. 最后一次请求计入原 16 步、累计 tokens、600 秒和单次美元上限。checkpoint 保存提醒 cursor、计数和 finalization 的 pending/attempted 状态，request ID 与已有回执机制一致；崩溃恢复不重复追加提醒或再付费收尾。
7. 不把“成功输出 JSON”直接当作任务成功。完整答案仍需证据与主张复核；明确承认信息不足可是合法输出，但必要证据未满足时不计完整成功。

**Tests / Done When**：第 40 次后的请求不会再执行搜索；第 16 步没有额外第 17 次兜底；无剩余预算、usage unknown、恢复回放、同轮多工具跨越上限均安全处理。脚本化失败不再无意义消耗多轮拒绝，且不抹去任何失败和成本。

### RET-06：离线回归、性能和消融

**Goal**：先确认修复有效，再花模型费用，分别衡量各个变化。

**Depends on**：RET-01～05。

**Files / Symbols**：`benchmarks/run_retrieval_experiment.py`、`measure_retrieval_lifecycle.py`、`src/patchloop/evaluation/retrieval_experiment.py`、`retrieval_corpus.py`；相关 intelligence、scoring、runner 测试。

**Changes / Done When**：

- 原 60 道离线题和 18 道 Agent 题均可作为已暴露诊断材料，结果只写新版本回归报告。旧离线 24 题与已运行的 Agent 12 题不再充当新保留集。
- 使用相同查询、语料和呈现预算比较四个离线版本：旧检索；仅资格门槛；资格＋匹配片段；完整候选（含每文件两符号）。同一工具内部消融不修改查询。报告候选召回、呈现证据覆盖、无结果误报、截断和字节数，不只报文件 Hit@10。
- 新 A/B 离线查询协议以题面盲写线索为输入。A 可将多个独立字面线索做最多 3 次 search_text 后合并，B 同样最多 3 次 search_code；统一聚合输出额度并保留实际调用数。查询在查看目标实现／gold 前冻结，不再把多词描述强行作为 A 的一个完整子串。此比较仍是“查询策略＋工具”的比较，真正 Agent 收益由 RET-07 检验。
- 独立负例至少覆盖随机标识符、仅文档存在、Python 解析失败、同名歧义、局部范围外存在、中文无可用词项。固定文件类型／访问先验导致的无关返回必须为 0；这不等同于自然语言误报率为 0。
- 冷启动、暖查询、新进程加载、修改后首次查询分别报告；三个仓库各 10 个固定查询、5 轮，顺序交替，固定硬件。额外记录同轮多查询的内存峰值；不清 OS 缓存时明确称应用冷启动。
- 基础验收：未变重复查询不重建 AST，修改与隔离矩阵全部正确；暖查询相对未复用 L0 明显改善，且报告相对当前生产实现的差异。候选离线门槛：必要证据宏平均覆盖不低于旧检索，无答案误报不增加，身份／行号损坏为 0。未达标先在诊断集修复，不进入真实保留集。

### RET-07：冻结新实验并逐级运行

**Goal**：分别回答“新候选是否改善旧增强搜索”和“新候选是否胜过基础工具”。

**Depends on**：RET-06。本任务描述未来执行协议，当前请求只授权编写文档。

**Files / Symbols**：`benchmarks/run_retrieval_agent.py`、`score_retrieval_agent.py`、`src/patchloop/evaluation/retrieval_lock.py`、`retrieval_runtime_repair.py`、`retrieval_scoring.py`。新材料写入独立 `retrieval-improvement-v1` 修订，不能冒用 v5/v6 授权或覆盖其账本。

**实验组**：

| 组 | 可用发现工具 | 差异 |
| --- | --- | --- |
| A | list_files、search_text、read_file | 基础工具基线 |
| B0 | A＋旧 search_code | 旧资格／排序／片段，新增共同保真呈现与探索策略 |
| B1 | A＋新 search_code | RET-03／04 的候选资格、范围和匹配片段 |

三组共享同一修复版 Runtime、Raw History、TODO、notes、保真裁剪、`bounded_v1`、Provider 与预算。B0 用兼容适配器表达原输出，不能享有 B1 才有的匹配正文。B1 对 A 衡量整个增强工具包的增量；B1 对 B0 衡量新检索包的增量；两者都不能单独归因于某一权重。共同探索策略的改善由 fixture 和历史诊断说明，不能用新旧不同协议成绩宣称其独立因果收益。

**执行阶段**：

| 阶段 | 样本与规模 | 门槛及后续 |
| --- | --- | --- |
| E0 | 无模型回归、离线消融和性能矩阵 | RET-06 全部硬门槛通过，锁定候选 |
| E1a | 原开发集每仓库第一题，共 3 题，A/B0/B1 各一次，共 9 次 | 无内部可靠性／证据身份故障；各组至少 2/3 有可评分答案，再继续 |
| E1b | 补齐原开发集其余 3 题，共新增 9 次；与 E1a 合并 | 三组各至少 5/6 可评分；独立盲评 B1 完整成功数不低于 A 和 B0，且相对至少一组多成功 1 题，或在至少 3 个共同成功题上输入 token 中位比 ≤0.80、质量不退化 |
| E2 | 新 12 道 Agent 保留题，三仓库各 4 题，A/B1 各两次，共 48 次 | 一次锁定执行，不根据中途表现改候选、解析器、提示词或预算；结束后统一盲评 |

E1 是已暴露开发筛选，只用于决定是否值得进入 E2，不证明泛化。每修订最多 18 次；门槛失败时停止扩量，形成原因记录。新修订可以在用户已授权范围内另安排，但不能不设上限地“跑到通过”。B0 不进入 E2，减少不必要的付费规模。

**新保留题与评分**：

- E2 题面与旧题按功能族隔离；不是旧题换说法。仍覆盖精确符号、跨文件关系、测试定位、配置／文档、歧义／无答案；至少 2 题要求正确处理不存在或无法确认，题目语种中英文各半。
- 命题、gold 复核和盲评分离，由人工或另行获准的独立 Agent 执行。复核者能够看到冻结证据材料，但被测 Agent 不得接触 gold、旧诊断和评审 key。共享文件系统下的指令隔离局限必须披露。
- 题目、语料 commit／digest、查询规则、gold、评分器和来源记录在 E2 前冻结；新 12 题不可用于 E1 调参。对“无答案”题评估限定范围内的检索与正确保留不确定性，不因 required groups 为空就用 `all([])` 自动记成功。
- 主要指标为独立盲评的完整成功：必要证据充分、关键主张受支持、无错误确定性结论、无未决复核。正常完成率、机械证据覆盖、工具采用率、首次有效证据调用数、重复成功读取、截断、延迟／用量／费用分别报告。
- 每题两次重复，按题汇总并以题为单位做配对 bootstrap（10,000 次，seed 304）；不能把 24 次重复配对当成 24 道独立题。按仓库、类别和语种分层，样本不足时明确限制。
- 沿用原工程投入门槛：质量路径为 24 个运行配对净增至少 3 个成功、涉及至少 2 道独立题和 2 个仓库；效率路径为至少 6 道共同成功题，输入 token 比值中位数 ≤0.80，费用及延迟中位增幅均 ≤10%。两条路径都要求成功数不下降、没有 A 两次成功但 B1 两次失败的题、无新增错误确定性结论、正确性硬门槛通过。区间跨无增益时只记方向性证据，不自动推广。
- 无论收益是否成立，完整披露全部尝试、完整配对和共同成功配对；不能通过删掉失败样本获得效率优势。

**预算、代理故障与恢复**：

- 首次新筛选沿用冻结模型 `local-openai / gpt-5.6-luna` 及其既有 binding、16 步、600 秒、64,000 输入窗口额度、累计 1,100,000 输入／32,000 输出 tokens、40 次逻辑工具调用、4,000 tokens／16,000 字符整批呈现、单次 1.5 美元。模型窗口属于配置声明，未另行验证不能当成官方能力事实。
- 新开发最多 18 次，理论上限 27 美元；正式最多 48 次，理论上限 72 美元。共享 100 美元上限必须扣除全部历史费用与未知预留，不能因新目录重置。可用开发额度取 27 美元与“共享剩余减正式预留”的较小值，额度不足即缩小已批准范围或另行调整，不保证 99 美元新增空间仍全部可用。
- 按用户此前不让小额未知账单阻断只读检索诊断的方向，预注册新的批次级策略：单题出现已发送且用量未知的代理故障时，终止该题、保留失败、禁止重发；为该未知题占用完整单次上限，计入总账占用后可以继续尚未启动的题。未知项仍为 unknown，不能写成已结算或零费用。
- 旧 v5 共享账本与 v6 单独账本保留原件。建立引用哈希的汇总视图，按实际 trial/request 身份去重，旧未知项也保守占用单题额度；不能把基线副本重复计费，也不能遗漏后续单独账本。保守占用只能在可信结算后释放。
- Runtime 内部不绕过 usage unknown 继续同题；自动重试保持 0。连续 3 个基础设施失败，或至少 10 次尝试后该类失败超过 10%，停止批次并报告；内部状态冲突、呈现身份错误、语料漂移或评分泄露出现一次即停。正式故障样本不补跑、不替换，不把停批后修改协议的拼接称为确认性结果。
- runner 新增该策略必须先用假 transport 验证：单题未知且有足额预留可推进下一题，预算不足／故障阈值达到则停止，崩溃恢复不重复样本。旧锁继续执行旧停止规则，不追改 v5 停批。
- 实际付费前冻结授权范围、金额、单题未知处理和整批停止条件；本文不生成 approved 授权，也不要求先追索旧两笔账单才能开展代码和离线工作。

### RET-08：收口 P3-04 与默认策略决策

**Goal**：交付能复现的基础工程成果，候选增益按证据决定。

**Depends on**：基础交付依赖 RET-02／06；候选效果结论依赖 RET-07。

**Changes / Done When**：

- 基础交付单独说明生产工具与实验工具使用的共享实现、文件／工作区变化处理、并发边界、冷暖与修改后成本、资源取舍及回归。已有修复纳入验收，不声称全部从零开发。
- 根据 E2 报告决定候选保持可选、继续定向改进或推广；没有有效 E2 不修改全局默认。未取得收益不阻止索引生命周期基础能力交付。
- repo map 仍需先修复重复符号和来源关系，再单独提出 B/C 增量验证。当前结果不支持给它补一个“无效”的结论。
- 更新第三阶段计划和交付记录时分别写“基础实现／验收状态”与“增强检索收益状态”；P3-04 的只读定位实验不能替代 P3-05 的实际验证质量或 P3-06 的编码任务解题率验收。

## 4. Execution Order

RET-01 先建立归因入口；RET-02 → RET-03 → RET-04 → RET-05 → RET-06。旧轨迹缺失期间可完成确定性修复，但在进入 E1 前须完成重点样本诊断或明确说明不可恢复的证据缺失及其限制。RET-07 依门槛逐级执行；RET-08 分基础与候选两部分验收。

只修改本轮相关模块，不覆盖工作区已有 Runtime、Provider、审批和实验变更。实现过程中发现新的根因时更新方案和版本锁，不在同一付费批次中临时修代码。

## 5. Final Verification

以下命令在实现后执行，使用仓库现有 Python 3.12+ 开发环境；新增 fixture 纳入对应现有测试文件，必要时新增专用测试模块。

```powershell
python -m pytest tests/unit/test_intelligence.py tests/unit/test_failure_evidence.py tests/unit/test_retrieval_experiment.py tests/unit/test_retrieval_scoring.py
python -m pytest tests/integration/test_retrieval_experiment_runtime.py tests/integration/test_runtime_reliability.py tests/integration/test_context_recovery.py
python -m pytest tests/unit/test_retrieval_runner.py tests/unit/test_runtime_repair_protocol.py tests/unit/test_context_admission.py tests/e2e/test_layered_context_runtime.py
python -m ruff check src/patchloop tests benchmarks
```

交付材料至少包含：旧样本归因表、索引生命周期回归、性能分项与资源数据、离线消融、呈现与评分协议、冻结候选和实验调度、历史汇总账本、阶段门槛结果。实际未执行的真实阶段明确标为未执行。

当前没有阻止确定性代码改进的设计 BLOCKER。完整旧轨迹访问、独立新题复核、真实 Provider 可用性和对应付费范围是后续阶段入口条件；缺失只阻塞相关步骤。若服务器不可用，遵循仓库 SSH 重试边界，继续本地回归与方案内实现，不以伪造归因代替原始证据。
