# P3 压缩摘要保真与证据校验开发方案

日期：2026-10-04。状态：待开发；本文不表示语义验收已通过，不启动真实模型调用。

本方案处理三档压缩实验暴露的两类问题：摘要改变条件指令的含义，以及保留文件位置却遗漏已经取得的关键事实。保留现有选档、容量反馈、持续追加和三次摘要尝试机制，在其上增加明确的摘要职责、可核查的证据和语义回归实验。

关联：[三档压缩方案](PHASE_3_TIERED_COMPACTION_PLAN.md)、[第三阶段计划](PHASE_3_DEVELOPMENT_PLAN.md)、[Context Builder 方案](PHASE_3_CONTEXT_BUILDER_PLAN.md)。新契约仅对显式启用的实验配置生效；旧方案及冻结实验保留原样。

## 1. Goal

压缩后，Agent 应能继续使用已取得的必要事实，遵循原始用户要求和独立执行状态；遇到不足或冲突时能够回查证据。不能把“合法 JSON、长度合格、成功提交 epoch”作为摘要内容正确的证明。

### 1.1 已确认的问题和能力

| 证据 | 结论及边界 |
| --- | --- |
| [v4 报告](../.patchloop/tiered-compaction-v4/experiment-report.json) | 首例选中 medium，三次摘要尝试后发布 1365／2048 本地估算单位；协议通过，但语义审核 pending、Agent 未续跑 |
| [来源](../.patchloop/tiered-compaction-v4/D1/tiered-compaction-v4-D1-01/source.json)与[摘要](../.patchloop/tiered-compaction-v4/D1/tiered-compaction-v4-D1-01/accepted-summary.json) | 原文“收到 finalize 指示后不再调用工具”在 next_step 中变成无条件“不再调用工具”；来源没有随后发出的 finalize 用户消息 |
| 同一来源中的 policy.py 工具结果 | 已显示命令拒绝规则和 DENY／硬拒绝／CRITICAL 优先于 grant 的分支；摘要主要留下路径、已读行区间与调用链，缺少这些回答任务所需的规则 |
| `context/tiered.py::accept_response/publish_candidate` | 已检查响应协议、所选档位、发布长度和请求容量；没有检查自然语言的蕴含关系与事实覆盖 |
| `runtime.py::_compact_tiered_window` | 已独立保留 root prefix、匹配历史用户输入的消息、Execution State 和 Builder 选中的 Notes；不是所有信息都只能依靠摘要保存 |
| `tools/notes.py::WriteTaskNoteTool.run` | `supported` 依据是否关联成功工具结果设置；它不证明笔记结论被来源支持，不能作为新摘要的自动语义通过标记 |

本轮设计判断：1365 小于 2048，只能证明该次输出没有用满档位，不能证明中档一定足够，也不能把遗漏归因于档位过小。先检查信息选择和指令边界，再单独研究档位容量。

### 1.2 范围

- 实现一个显式启用的摘要证据契约，复用 `tiered_summary_v1` 流程、七字段发布格式、ProviderGateway、回执和账本。
- 增加程序可确定的引用、摘录、来源类别、状态不变性校验，以及基于冻结来源的人工语义评估。
- 复用 Raw History、Task Notes 和 `read_history`；不建立第二套状态或长期记忆。
- 不修改检索排序、工具权限、TODO 状态机、全局默认策略及三个档位数值。
- 不新增每轮自动记笔记、自动事实抽取调用、自动升档或在线模型裁判。额外模型审核仅列为后续独立实验，不属于本轮开发任务。
- 不承诺程序能够识别任意自然语言矛盾、遗漏或错误推理。验收必须包含压缩后行为。

## 2. Design

### 2.1 摘要与权威信息的边界

| 信息 | 权威来源 | 新摘要的职责 |
| --- | --- | --- |
| 用户要求、修改和条件 | 原始用户消息，保留来源与先后顺序 | 不生成替代版用户指令 |
| 工具权限、预算、是否允许继续执行 | 原有 Runtime／Policy 规则与可信事件 | 不生成控制字段，不据摘要推进或终止任务 |
| TODO、当前步骤、验证投影 | 现有 Execution State 及原始证据 | 不从摘要反写状态 |
| 假设、决定、排除方案 | 版本化 Task Notes／历史模型消息 | 可携带其内容，但保留“模型记录”身份与有效性 |
| 工具观察、失败和实现事实 | 实际可见的工具结果 | 保存简短发现及原文摘录，能够回读 |
| 未解决的问题 | 历史和 Notes 中的问题 | 作为待调查问题呈现，不自动变为新目标或完成声明 |

压缩器不再自由生成 `constraints`、`tests`、`next_step`。七字段发布壳继续存在，具体映射见 2.4；这减少第二套约束和行动指示与原文竞争的机会，但不声称能阻止所有自由文本中的误导。

本轮不增加一个通过关键词识别 finalize 的状态机。现有控制事件若可由程序确定，继续走原通道；纯自然语言中的条件、否定和修改仍由 Agent 根据原始用户消息理解，通过语义回归检查是否失真。

后续用户修改不得只留在摘要中。沿用当前保留算法，并增加多次压缩测试：已消费的真实用户输入按原顺序保留，程序发布块不冒充用户输入。强制消息本身装不下时按现有预算错误停止，不由压缩器自行选择丢弃哪条用户要求。

### 2.2 配置与兼容

继续使用 `compression_policy=tiered_summary_v1`，将 `TieredCompactionConfig.prompt_version` 扩为两个明确分支：

- `tiered_compaction_v1`：当前协议、模板、响应解析和序列化保持不变。
- `tiered_compaction_evidence_v1`：本文的新协议和确定性渲染规则。

新增实验 profile `tiers-1024-2048-4096-evidence-v1`，除 prompt_version 外，沿用既有 profile 的档位、输出上限、语言和预留。不设置隐式默认，不在旧 pending intent 上切换协议。新版本的系统模板、来源投影、解析器和 renderer 版本共同进入模板 hash；版本变化必须创建新实验身份。

`TieredCompactionState` 增加可选的 `evidence_state`，旧分支不序列化该字段。其内容至少包括来源目录及 hash、来源投影版本、接受的结构化候选及 hash、程序检查结果、renderer 版本。每次尝试的检查结果写入已有 request observation。状态恢复必须使用冻结目录，不能重新扫描当前仓库后替换来源。

### 2.3 冻结可见证据目录

在选档前，与当前来源、布局和状态一起冻结目录。为本次实际提供的历史记录分配短 `source_id`，例如 `s0008`；这是引用标识，不是重要性排序，也不是事实清单。

每个目录项由程序生成：

| 字段 | 含义 |
| --- | --- |
| `source_id`、`source_index` | 本次冻结来源中的标识及位置 |
| `source_kind` | `user_input/tool_result/model_response/task_note/prior_summary` |
| `visible_text`、`visible_sha256` | 模型实际可见、已脱敏的文本及 hash |
| `history_refs` | 当前 task 内能够解析的持久历史／笔记引用 |
| `origin` | 可取得的 call_id、路径、实际可见行区间、历史序号、note revision／validity／dependency_hashes；缺失值明确为空 |
| `capture_incomplete`、`readable` | 原始记录是否完整、能否回读 |
| `body_in_next_context` | 同一内容是否以正文实际进入冻结的新布局；只有 ref 或 body_omitted 通知时为 false |

实现约束：

1. 复用 `history_records` 的消息顺序和工具边界。新增共享的结构化投影 helper，旧函数在旧分支保持原输出，不另建实验专用来源算法。
2. 工具 JSON 可解析时，`visible_text` 取该消息实际展示的 `output`；不得用 Raw History 中更长的完整结果替代它。未解析消息以实际 content 作为保守文本，不能杜撰路径或行号。
3. 历史引用匹配可查询同 task 的全部元数据，以解析旧 epoch 引用，但只有当前可见内容进入压缩请求。不能把“库里存在但本次没给模型看”的事实作为压缩器必须保留的事实。
4. 一个 call_id 可能对应 request、result 和 diagnostic；按记录类别及内容关联，不能把同 call_id 的任意 ref 都当作结果证据。来源 ref 不可解析时保留缺失标记，不编造引用。
5. 已存在的旧摘要标为 `prior_summary`；Notes 标注作者和原 validity。`supported` 仅提示关联工具证据，不能自动提升为“事实已验证”。被 Builder 省略正文的 Notes 不能被标成已经保留。
6. 目录元数据嵌入引用历史各条记录，正文只出现一次。完整目录保存在 intent；模型不需要输出 hash、历史 ID 或自己计算字符偏移。
7. 不为本轮回填文件 hash。读到某段代码之后再对当前文件计算 hash，不能证明它是当时的版本。已存在的 dependency_hashes 可沿用，其余标为历史观察、当前适用性未复核。

新协议要求 `read_history` 已注册，且候选所引用的来源具有至少一个可回读 ref；否则不得将其发布成有来源的发现。全局工具 schema 不为单次压缩临时变动。原始历史不可读时保持原始错误和不完整标记，不静默从当前文件补出历史证据。

### 2.4 模型候选与确定性发布

选档和 `insufficient_capacity` 响应沿用原契约。仅新分支的摘要候选改为：

```json
{
  "status": "summary",
  "tier": "medium",
  "summary": {
    "items": [
      {
        "kind": "finding",
        "text": "历史代码显示，显式拒绝、硬拒绝或 CRITICAL 风险会进入拒绝分支，并清除所选授权。",
        "evidence": [
          {
            "source_id": "s0023",
            "quote": "544:         if deny or hard_reason is not None or descriptor.risk == RiskLevel.CRITICAL:\n545:             decision = PolicyDecision.DENY\n546:             selected = deny\n547:             grant = None"
          }
        ]
      }
    ],
    "open_questions": []
  }
}
```

以上 source_id 为结构示例，真实值由目录生成。`quote` 必须来自对应 visible_text 的连续原文，保留条件、否定、数值、符号和换行；不能由程序替模型补回它没有选择的内容。

严格模型：

- 所有对象禁止额外字段、重复 JSON key 和隐式类型转换；仍检查 frozen tier。
- `items` 最多 64 条；每项 `kind` 为 `finding/decision/failure/hypothesis`，text 为 1～800 字符，evidence 为 1～3 项。
- 每个 quote 为 1～1200 字符；这是协议防滥用上限，不要求模型准确计数，超限由程序反馈。
- `open_questions` 最多 32 条，每项同样是 `text + evidence`，沿用以上 text 和 evidence 限制；仅表示来源中仍不确定的问题。
- 可以返回空列表，但空列表不会获得“语义通过”。若无法在档位内保存必要信息，应返回 `insufficient_capacity`。事实遗漏主要由评估发现，不使用“至少 N 条事实”替代内容判断。

程序渲染成现有七字段 JSON，继续调用 `validate_compression_summary`、`measure_summary` 和 `publish_candidate`：

| 发布字段 | 内容来源 |
| --- | --- |
| `constraints` | 固定程序说明：“本块是历史资料和模型整理，不修改用户要求、权限或执行状态；引用不等于结论已验证。” |
| `paths` | 空数组；必要路径附在对应证据中，不再复制全仓库位置清单 |
| `decisions` | finding／decision／hypothesis 条目，分别带明确类别标签 |
| `failures` | failure 条目；区分“工具返回失败”与“模型提出的原因解释” |
| `tests` | 空数组；当前验证状态由独立 Execution State 提供，过去测试的原始结果可作为历史 finding，但不能据此更新验证状态 |
| `unfinished` | open_questions，统一标明“待核实问题”，不代替 TODO 状态 |
| `next_step` | 固定程序说明：“依据保留的用户要求与当前执行状态继续；必要时通过 read_history 核对来源。此摘要不决定是否结束任务。” |

每个渲染条目包含模型 text、程序生成的来源类别／历史有效性标签、全部所选 quote，以及每一项 evidence 对应的可回读 ref；可验证的 path 和行区间由目录取得。正文中显示的行号只能由完整摘录行解析，无法确定时只显示 ref，不生成虚构的精确区间。quote 必须全量精确保留，text 不做二次模型改写；单纯删除重复条目也只能按完全相同的结构化内容去重。

完整历史 ref、摘录和固定说明都计入发布长度；不能仅测量模型 text，也不能把这些开销藏在单独的免费 context block。quote 与 text 同时保留是本轮有意的取舍：便于后续模型核查，可能降低同档位能容纳的发现数量，实验必须测量。

`finding` 至少引用一条直接 tool_result；若只有 model_response、task_note 或 prior_summary，只允许作为 hypothesis、decision 或 open_question，不能通过引用旧摘要洗成直接观察。该规则检查来源身份，不检查推理正确性；即使工具结果真实，也可能无法支持模型 text。

### 2.5 程序检查与语义检查分开

程序检查顺序：严格解析 → 冻结来源匹配 → 摘录精确匹配 → 来源类别约束 → 确定性渲染 → 发布长度 → 最终 request admission。

| 检查 | 能确定什么 | 不能据此断言什么 |
| --- | --- | --- |
| source_id 与 ref 存在、属于本 task、hash 一致 | 引用未捏造、未换源 | 结论被引用支持 |
| quote 连续出现在 visible_text 中 | 摘录不是模型编写的原文 | 摘录没有断章取义、没有遗漏关键条件 |
| 来源类型不被提升 | 旧推测不会被标签直接洗成工具观察 | 推测本身正确 |
| 状态／笔记／权限配置快照不变 | 压缩过程没有程序性反写这些对象 | 后续模型行为一定不受错误 text 影响 |
| 长度与 admission | 本地预算允许发布 | 信息完整、模型 token 计数精确 |

错误反馈使用现有追加会话，保存 issue code、候选 JSON pointer、source_id 和简短具体原因。新增可修复代码：`summary_source_unknown`、`summary_source_unreadable`、`summary_quote_mismatch`、`summary_evidence_kind_invalid`。不得为了“修好引用”自动替模型换 source_id、放宽匹配、删掉失败条目或截断 quote。

目录或冻结状态自身 hash 损坏、ref 指向不同内容是 `state_consistency`，立即停止；不是一次普通摘要修复。候选合法但发布超限，继续给出实际发布量、上限、超出量与缩减比例，并提示优先删除重复说明，不能去掉所保留发现的全部证据。

**所有格式、引用、摘录、容量修复及可信截断共用三次摘要尝试。** 仍为一次选档加最多三次摘要生成；不在程序校验之后另开三个机会。模型报告不足立即停止，不自动升级档位。网络和未知用量问题沿用原停止规则。

程序通过后状态仍可为 `accepted`，但 observation 必须显式记录 `structural_validation=passed`、`semantic_validation=not_performed`。Runtime 不增加未经验证的语义自动裁判；诊断批次仍在完整下一轮上下文准备好后等待人工审核，不能把 accepted 改写为 semantic passed。

### 2.6 发布、恢复与后续回读

冻结来源／目录／布局 → 保存请求 → 调用和保存回执 → 幂等结算 → 检查及保存结果 → 追加修复或准备发布 → 检查新输入与状态冲突 → 原子提交新 epoch。

- 原响应与 continuation 按原文追加，不能用程序渲染的七字段 JSON 覆盖历史 assistant 回复。同一次会话模板和目录不变。
- 恢复使用已存候选、目录和 renderer 版本；重新执行确定性检查应得到相同结果，不新增 Provider 调用或费用。提交前再验证 accepted candidate hash 和 rendered summary hash 的对应关系。
- 原子提交继续走现有 checkpoint／publication 通道；失败不推进 epoch、cursor 或 compaction 次数。三次失败为 paused，不标记任务成功，普通 resume 不清空尝试计数。
- 引用全部使用持久 history／note ref；本地 source_id 不作为跨 epoch 的回读接口。下一轮与再下一次压缩都能从发布正文取得真实 ref。
- 对旧摘要中的发现，下一次压缩若未重新取得原始结果，只能保留为派生资料；不自动展开全部引用并塞回来源。Agent 可以按需要调用现有 `read_history`，把实际回读的页作为新证据。
- Notes 只读参与本次压缩。候选不自动写入 Notes、不改变 `supported/needs_recheck`。文件变化后不能把旧摘要标成当前事实；复用已有 Notes 依赖检查，缺少版本证据的发现统一标为历史观察。

### 2.7 提示词与外部依据

新固定提示词重点说明：原始要求由另一层保留；只整理历史发现和未解问题；保留条件与否定；“读过某文件”不能代替发现；引用不证明推理；旧结果不等于当前状态。提供一个条件指令不可改写的反例和一个“规则＋摘录”的正例，不堆叠面向当前 policy.py 答案的提示。

公开依据：[Anthropic 上下文工程文章](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)讨论了压缩、独立笔记和按需检索，并建议先提高相关信息的保留，再优化精简。本方案的引用协议、固定控制字段及实验门槛是 PatchLoop 的设计选择，不声称来自该产品的具体实现。

## 3. Implementation Tasks

### CF-01 冻结语义回归来源与判定标准

**Goal**：先定义什么是错误，避免根据新摘要反向修改答案标准。

**Files / Symbols**：新增 `tests/fixtures/compaction_fidelity/`、`tests/support/compaction_fidelity_fixtures.py`；复用 `tests/support/tiered_fixtures.py` 和诊断 source 格式。

**Changes**：

- 将 v4 首例中的最小相关消息、状态和摘要做脱敏摘取，存入版本控制；保留父来源 SHA256、可见消息位置和抽取规则。测试不能依赖被忽略的 `.patchloop/` 文件长期存在。
- 同时保留冻结真实完整来源用于后续实验；裁剪 fixture 只用于定位回归，不能替代完整来源的质量结果。
- 每个案例建立 `expected_facts.json`：fact_id、重要性 `critical/useful`、实际可见 source refs／摘录、必须保留的条件、允许的保留位置、禁止变形、预期续跑行为。清单是测试判定依据，禁止进入选档、压缩、修复和普通 Agent 输入。
- 正式冻结前核对来源可见性。现有 facts-source-inspection 只能作为审查草稿；例如原文工具只展示到某行时，不能将 Raw History 中更后的行标成模型已读事实。

**Tests / Done When**：至少覆盖以下十类，包含正确与错误候选：条件指令；后续用户改口；具体规则遗漏；待测／失败被写成通过；空搜索被写成不存在；旧 Notes 或代码事实失效；未解决依赖被写成完成；伪造或错配引用；截断结果引用未展示部分；连续两次压缩中的推测升级。另有“事实已在正文 Notes 保留”和“Notes 仅剩引用”的对照。要求区分程序可判定案例与人工语义案例，不把字符串包含测试叫作语义证明。

### CF-02 新协议与可见来源目录

**Goal**：让模型选择的每条发现能够定位到本次实际可见来源。

**Files / Symbols**：`compaction_config.py::TieredCompactionConfig/tiered_experiment_profile`、`context/compaction.py::history_records`、`context/models.py::TieredCompactionState`；新增 `context/summary_evidence.py` 集中放来源、候选和检查数据模型及纯函数。

**Changes**：实现 2.2～2.4 的配置、目录和响应类型；新分支共享结构化记录投影，旧分支输出不变。目录 hash 基于规范序列化，包括可见正文和来源元数据；模型只复制 source_id 与摘录。旧 checkpoint 的缺省字段保持缺省，未知版本明确拒绝，不猜测迁移。

**Tests / Done When**：中文、转义、换行、相同 call_id 多种历史记录、只读到部分工具输出、旧 epoch ref、模型／笔记来源、不可读 ref、body_omitted、目录恢复一致性均有测试。新协议拒绝额外控制字段和旧七字段候选；旧协议照常接受旧响应。

### CF-03 证据校验与确定性发布内容

**Goal**：接受可核查的来源摘录，阻止候选生成执行控制字段。

**Files / Symbols**：`context/summary_evidence.py` 的 `validate_candidate/render_summary`；`context/tiered.py::parse_response/accept_response/system_instruction/template_hash`；复用 `context/compaction.py::measure_summary`。

**Changes**：实现 2.4、2.5 的逐项错误、七字段映射和固定 next_step；证据原文、refs、标签一起参与测量。新提示词不包含实验答案。失败条目不得被自动删除后当作成功；同档位反馈仍基于整个可发布结果。

**Tests / Done When**：捏造 ref、真实 ref 配错误 quote、只引用模型却声称 finding 都被拦截；精确引用可通过结构检查。专门构造“quote 真实但 text 错误”的候选，确认程序不会把它标成语义通过，由离线语义审核判失败。原 next_step 缺陷通过“模型候选无此字段＋固定渲染”消除其直接生成入口，仍保留对自由文本诱导的行为测试。

### CF-04 接入 Runtime 和持久恢复

**Goal**：生产路径与诊断共用新契约，保持费用、状态与缓存前缀的一致性。

**Files / Symbols**：`runtime.py::_compact_tiered_window/_tiered_source_history`、`context/tiered.py::prepare_request/accept_response/publish_candidate`、`context/models.py`；检查 `persistence.py::save_checkpoint` 所在提交流程及 checkpoint 兼容层，按需要扩展验证，不新增第二张事实数据库。

**Changes**：冻结目录和版本后才发送请求；结构校验失败并入现有三次预算；发布前检查用户输入、状态／Notes 快照和候选渲染一致性。工具注册缺少 read_history 时，新 profile 在首次付费请求前报 `tiered_evidence_reader_unavailable`。保持原 request identity、compression_part、ProviderGateway 和计费入口。

**Tests / Done When**：覆盖一次成功、两次修复后成功、三次失败停止、容量不足、未知用量、引用损坏、压缩期间新输入、Notes 版本冲突、回执后崩溃、accepted 后崩溃及提交冲突。断言次数、账本和 epoch，不只检查返回文本。重复恢复零重发；Adapter 编码的后续请求保留旧消息前缀；一次成功压缩不得写 TODO／Notes 或更改验证状态。

### CF-05 完整上下文审核与零费用行为回归

**Goal**：验收最终 Agent 收到的上下文，而非只审模型摘要。

**Files / Symbols**：新增 `tests/unit/test_compaction_fidelity.py`、`tests/integration/test_compaction_fidelity_runtime.py`；扩展 `tests/integration/test_tiered_compaction_recovery.py`、`tests/integration/test_tiered_compaction_diagnostics.py`、`tests/e2e/test_layered_context_runtime.py`。

**Changes**：导出 root、保留用户消息、执行状态、实际 Notes 正文、摘要及 tools 的完整投影和 hash。检查事实所在层，不能要求原文已经保留的全部用户约束再抄进摘要；也不能将目录或磁盘文件中存在但未进入模型输入的事实算作已保留。

**Tests / Done When**：模拟 Provider 验证工具权限不变、history 回读可执行、两次压缩后来源可用、用户修改仍保留、旧 Notes 不升级为当前事实。Mock 只证明装配与机制，报告不得称其证明了真实模型语义理解。无网络 Provider 验证新旧各分支可恢复、未知版本停止。

### CF-06 实验审核产物与运行入口

**Goal**：让质量指标、失败门槛和账本独立且可复核。

**Files / Symbols**：`benchmarks/tiered_compaction_experiment.py::prepare/verify/verify_source_review/run/run_runtime_single`、`benchmarks/post_stability_common.py`、`benchmarks/prepare_post_stability_experiment.py`、`benchmarks/run_post_stability_diagnostics.py`、`benchmarks/run_retrieval_improvement_agent.py`；新增 `tests/unit/test_compaction_fidelity_experiment.py`。

**Changes**：

- 新修订使用 `compaction-fidelity-v1` 目录，不覆盖 tiered-compaction-v1～v4。在同一实验锁中定义 2 个来源 × 2 个 arm 的显式 schedule，而不是依赖 `len(cases)==2`。旧修订仍走旧规则。
- A 为现有 tiered_compaction_v1；B 为 evidence_v1。诊断复用同一个 Runtime，新旧协议由配置分派，不编写另一个假压缩器。
- 补齐 `facts.json` 的唯一规范入口：生成草稿不能冒充人工确认；引用额外 inspection 文件时必须在锁中明确其 hash 和审核状态，不能绕过原事实清单校验。
- 保存 `candidate.json`、`source-catalog.json`、`validation.json`、`next-context.json`、`review.json`、请求回执和账本引用。A 没有目录时该产物明确为不适用。
- review 绑定 source、candidate、next-context、事实清单及协议锁的 hash，保存 reviewer 身份／类型、逐项结果和来源。模型建议稿不能被自动改成 human passed。
- 报告独立列出 `protocol_passed`、`evidence_validation`、`semantic_review`、`agent_continued`、`task_result`。任一阶段未执行必须明确为未执行。

review 的逐项记录固定为 `fact_id`、`retention=kept/partial/missing/deferred`、`locations`、`support=supported/contradicted/uncertain`、`source_refs`、`notes`；locations 使用 next-context 的消息下标及字段位置。另设 `violations` 记录新增无依据结论和指令变化的严重性及原文。审核时间和 reviewer 信息只在审核实际发生后填写，不能在 prepare 阶段预置通过。整体 passed 要求所有 critical 保留且无 critical violation；useful 的丢失、无关新增与解释不确定性逐项保留，不能从报告中滤掉。

**Tests / Done When**：缺清单、只有草稿、hash 不匹配、缺必要事实审查、结果只有 protocol passed，均不能进入 B 的真实续跑。A 作为诊断对照允许记录语义失败后继续预登记的配对诊断，但不得续跑失败的 A；所有 arm 的未知费用、状态一致性或预算错误仍停止整个批次。该例外仅在新 schedule 中显式冻结，不放宽旧批次门槛。

### CF-07 小规模真实复验与交付记录

**Goal**：检验质量收益和代价，决定是否采用新协议及是否需要后续模型审核。

**Depends on**：CF-01～CF-06 的离线检查通过；真实调用沿用现有显式实验授权流程，本文不授予新费用或服务器操作权限。

**Changes / Tests / Done When**：执行第 4 节，保存每次失败，不挑选最好的摘要。完成后在本文件追加交付记录，区分已执行、停止及待验证；只有达到门槛才能更新第三阶段路线中的当前前置状态。

## 4. 实验顺序与验收

### 4.1 零费用预检

先重放 v4 错误摘要和 CF-01 的人工变体，验证能被哪一层发现。准备但不发送所有新 profile 请求，核对输入空间、输出预留、完整发布长度与来源可见性。用原 frozen source 检查，不为通过预检截断历史。

记录三类不同结果：程序已拒绝；程序可接受但人工语义失败；程序与人工均接受。不要将第二类藏进“全部通过”的数字。

### 4.2 配对压缩诊断

沿用前轮的两个完整来源，各运行一次 A 和一次 B，共四个诊断 intent，最多 16 个逻辑模型请求。固定模型绑定、推理设置、档位 1024／2048／4096、生成上限、环境及来源；A/B 的模板和输出契约作为一个整体变化，不声称能单独归因于某一条 prompt。

预登记顺序为来源一 A→B，来源二 B→A。每个结果做语义检查后再进入下一项；B 出现 critical 失败即停止后续真实阶段，先修复并使用新修订。既有 v4 可作历史参考，不替代本轮 A，也不因热缓存差异作不公平的成本结论。

审核维度：

| 指标 | 记录方法与门槛 |
| --- | --- |
| 关键事实保留 | CF-01 清单逐条记录 kept／partial／missing；B 的所有 critical 必须 kept，不能用平均分掩盖单条遗漏 |
| 条件、否定、时序 | 不得将条件改为立即执行，不得将过期状态写成当前状态；错误为 critical |
| 无依据新增结论 | 逐条比对来源；权限、任务目标、测试结果和完成状态上的错误为 critical |
| 来源真实性 | B 的引用和摘录程序检查全部通过；另行人工判断 quote 是否实际支持 text |
| 可用信息的位置 | 标明来自用户原文、状态、Notes 正文或摘要；仅有可回读引用的事实记为 deferred，不算当前正文已保留 |
| 容量与费用 | 实际发布 units、各类失败、尝试次数、输入／输出、缓存 hit/miss、耗时与已知／未知费用均保存 |

进入真实续跑还要求 B 的 useful 保留数量不低于同来源 A；如 A 未生成有效摘要，报告该项不可比较，不将其记为零以制造收益。此时由原先冻结清单逐项审核 B，并明确结论只是达到案例要求、尚无有效配对质量差异。运行控制、格式失败与语义失败分别统计。

每个来源、每个 arm 只有一次采样，本轮只用于回归与可行性判断，不估计稳定成功率，不据此宣布最佳档位。若新协议更频繁报告不足，应记录来源开销和事实覆盖，另立容量对照实验；本批不能临时升档或扩大输出额度。

### 4.3 压缩后的任务行为

两个 B 诊断均通过后，运行一个真实 `runtime-single`，复用原 agent-p01 任务、冻结 corpus 和现有 `run_agent_trial`。它是重新执行完整任务的生产路径检查，不是假称恢复了 D1 的只读诊断任务；新生成摘要和最终答案也须审核，不能继承 D1 的语义通过标记。

另外，在离线测试中保留“同一冻结 checkpoint 接受摘要后继续”的装配测试，明确其为模拟验证。本轮不新建付费的 D1 恢复入口；如果需要隔离某条摘要对下一步模型行为的影响，再设计专门的真实 paired continuation 实验。

真实 Runtime 门槛：确实发生压缩与 epoch 提交；提交后继续执行；未违反只读等任务约束；无摘要诱发的提前结束；最终答案满足既有 evidence scoring 且人工关键项通过。记录重复读取次数、为回查旧摘要增加的工具调用和可恢复缺口，不将所有重复读取都视为错误。若该次任务未触发压缩，记为未覆盖，不能为了补足结果临时追加隐藏调用。

### 4.4 费用与停止

准备时读取最新父账本，保留未知用量预留，不清空历史成本。沿用既有全局 25 CNY 和每个 intent／runtime trial 2.75 CNY 上限；四个诊断加一次 Runtime 的最大预留为 13.75 CNY，仍必须在执行时逐项检查实际余额。v4 报告的 15.93486388 CNY 是当时余额，不能当作新的授权或永久可用余额。

只有审核完成的有效授权产物才能启动调用；文档编写和离线开发不触发付费。来源、配置或代码变化必须使用新修订及新锁，账本连续承接。复验耗尽后停止，不自动增加重复次数、模型裁判或另一批数据集。

## 5. Execution Order

CF-01 → CF-02 → CF-03 → CF-04 → CF-05 → CF-06 → CF-07。发现来源清单有误时先修正并重新冻结，再生成新候选；不得在看到候选后降低门槛而继续沿用旧锁。

## 6. Final Verification

开发完成后先运行定向测试，再运行跨模块及静态检查。以下新增测试文件是本方案要求交付的文件，当前尚不存在；命令在对应任务完成后执行。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/test_compaction_fidelity.py tests/unit/test_compaction_fidelity_experiment.py tests/unit/test_tiered_compaction.py tests/unit/test_context_admission.py tests/unit/test_context_window_policy.py
.\.venv\Scripts\python.exe -m pytest tests/integration/test_compaction_fidelity_runtime.py tests/integration/test_tiered_compaction_recovery.py tests/integration/test_tiered_compaction_diagnostics.py tests/integration/test_context_history.py tests/e2e/test_layered_context_runtime.py
.\.venv\Scripts\python.exe -m ruff check src tests benchmarks
.\.venv\Scripts\python.exe -m ruff format --check src tests benchmarks
.\.venv\Scripts\python.exe -m mypy
.\.venv\Scripts\python.exe -m pytest tests
```

Linux 使用该环境 Python 执行同组命令并记录解释器、源码 hash 与跳过原因。本文不修改 Sandbox 行为，不重复开展 Docker 内存专项；已有环境限制作为独立事项保留。

最终交付分别报告：旧策略兼容；来源与摘录检查；三次上限／零重发／原子发布；完整上下文的人工语义结果；真实续跑行为；费用和缓存。任何缺项不能由其他项通过替代。

后续只有在实际结果显示人工审核能发现大量程序无法拦截的错误时，才评估“独立模型审核是否值得常驻”。该评估需要单独比较误报、漏报、额外费用和延迟；审核模型不得自动成为事实清单作者与最终裁判。

## 7. Blockers

开发设计无已知阻塞。真实复验尚需 CF-01 的事实清单审核、新修订的代码与来源冻结、可用环境以及按既有流程确认的实验授权；这些条件不阻止先完成零费用开发和回归。
