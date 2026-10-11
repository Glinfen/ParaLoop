# P3 上下文压缩框架实验前实施开发方案

日期：2026-10-10；修订：2026-10-11。状态：TASK-01 至 TASK-11 已实现并完成对应离线验收，TASK-11 补齐强制退出恢复。平台范围和真实实验准入状态见交付报告；本文不是实验效果报告。

## 1. Goal

为下一轮压缩框架对照实验交付共同的生产实现：有界工具输出、可回读的编号证据、确定性历史精简、精简后决策、选档及直接摘要。先解决会使各实验组共同失败的工程问题，再通过实验选择默认策略。

本轮开发完成的标准是：全部分支能通过同一套 Runtime、Provider Gateway、计量、持久化和恢复机制运行，能够在 mock 环境连续压缩与续跑；不代表摘要语义正确，也不代表某个实验策略优胜。

### 1.1 依据与现有实现

| 依据 | 本轮处理 |
| --- | --- |
| [上轮实验报告](../.patchloop/context-budget-window-v2/experiment-report.md)：引文不匹配、发布超限、第三次摘要发送前超窗、近期层预检失败；没有成功发布 | 分开处理引用协议、容量布局及对话增长，不修改历史失败结论 |
| [来源一完整消息](../.patchloop/context-budget-window-v2/source-01-message-transcript.zh-CN.md)：拟发送输入 77,598 units，其中 continuation 35,650；W=60,480 | 保留准入检查；编号可能减少 thought 和修复，但属于待验证假设 |
| `tools/readonly.py`、`tools/execute.py` 已有输出限制；`context/tool_batch.py::bound_tool_batch` 已有整批限制和完整证据单元分配 | 扩展已有入口与批次分配，不新建第二套工具执行层 |
| `sandbox_output.py` 已有 2 MiB stdout/stderr 采集；`context/history.py` 已有 64 MiB task 历史正文配额 | 保留采集与展示的分离，补齐文件和搜索来源，不承诺无限保存 |
| `summary_evidence.py` 已有冻结来源、hash、历史引用及精确引文检查 | 增加新编号协议，旧协议仍可读取、复现 |
| `runtime.py::_compact_tiered_window` 已有近期分区及缩减，但至少保留一个 tail group | 完整结束的近期组改为优先保留项，允许移入待摘要区域，避免最后一个大组永久占满布局 |
| `tiered.py`、`TieredCompactionState`、持久化发布校验依赖 selected_tier | 在同一状态机上增加 direct 分支和独立的有效发布上限 |

参考已完成的调研：[Claude Code 上下文管理](https://code.claude.com/docs/en/how-claude-code-works)、[无进展压缩处理](https://code.claude.com/docs/en/troubleshooting#auto-compaction-stops-with-a-thrashing-error)、[Codex 客户端摘要提示词](https://github.com/openai/codex/blob/a06545b311fe01e51ce855c7aa5d8da21e9e7aaf/codex-rs/prompts/templates/compact/prompt.md)，以及本地 `D:/codes/git/deepseek-harness/packages/compaction/` 的规则裁剪、完整交互分区和压缩后重测实现。采用职责分离与可测量的替换收益，不照搬模型相关容量，不推断闭源压缩细节。

### 1.2 Scope

- 只对显式启用的新实验 profile 生效；不修改旧实验锁、默认 Provider 能力或进行中的旧 intent。
- 不开发跨 session memory、语义裁判、自动升档、分段摘要、替代 Provider 或新的修复会话架构。
- 不启动真实模型调用、benchmark、服务器实验；这些由后续实验方案及运行授权控制。
- 当前工作区已有实验执行器等未提交修改。实施时基于实际工作区扩展，不覆盖、回滚或把这些修改归属为本文实现。

### 1.3 初版交付复核与修复范围

[实施与验收记录](PHASE_3_COMPACTION_FRAMEWORK_IMPLEMENTATION_RECORD.md) 已记录初版七项任务、14 组离线预检和四份 mock 轨迹。以下发现补充其验收边界，不否定已有通过的用例；后续交付须重新评估修订范围的就绪状态。

| 已确认问题 | 实现依据与影响 | 后续任务 |
| --- | --- | --- |
| 文本 continuation 被一律当成 opaque 状态 | `context/reduction.py::plan_reduction` 只要发现组内 `continuation is not None` 就保护整组；DeepSeek 的 `deepseek_reasoning_content` 因此使关联工具正文无法精简。`test_native_continuation_preserves_whole_tool_group` 用文本 thought 充当原生 opaque 样例，固化了这一行为 | TASK-08：按续接表示分类，保留 assistant thought，同时允许精简独立工具正文 |
| 容量预检没有区分策略是否实际生效 | `prepare_framework` / `check_framework` 可以报告通过，但不说明可精简正文是否为零；现有不带真实 DeepSeek 续接形状的 mock 无法暴露上述问题 | TASK-09：加入适用性与生效证据，并锁定实际 binding |
| 框架真实执行入口尚未接通 | `run_post_stability_diagnostics.py` 明确拒绝框架模式下非 `--check-only` 执行；当前框架 CLI 只交付 prepare/check-only。这是执行集成缺口，不是已发生的 Provider 请求失败 | TASK-10：复用已有执行器、授权和账本，完成运行与恢复入口 |

复核使用 `.patchloop/context-budget-window-v2/E2/source-01/source-projection.json`、`source-02/source-projection.json` 及该实验的 `protocol-lock.json` 中冻结 binding，通过生产 `capture_source` 做无网络检查。在 `direct + always_summarize` 下分别检查三种精简策略，结果如下；这里的长度均为本地完整请求 units，不是 Provider tokens。

| 来源 | 原输入 | head_tail_v1 后 | structured_v1 后 | none 后 | 两种精简策略的正文预算 / 省略数 |
| --- | ---: | ---: | ---: | ---: | --- |
| source-01 | 37956 | 37956 | 37956 | 37956 | 0 / 0 |
| source-02 | 39066 | 39066 | 39066 | 39066 | 0 / 0 |

六项容量预检均通过，三档均可用；两种精简策略的阻止原因均为 `opaque_interaction_preserved`。因此，这两份来源目前不能验证“头尾裁剪与结构规则的区别”。这不证明规则没有收益，也不能据此开始比较策略效果。修复后必须保存同口径的新结果，不覆盖旧记录。

本次只补齐上述工程缺口。摘要语义仍在实验后单独审核；不增加在线语义裁判，不重新设计档位、阈值或修复会话。

## 2. Design

### 2.1 配置和策略边界

复用 `TieredCompactionConfig`、`tiered_summary_v1` 路由和 `TieredCompactionState`，不为 direct 创建平行 Runtime。新增字段仅在新 prompt/profile 中启用；旧配置新增字段的默认值在序列化时省略，保持旧配置 hash 和回放兼容。

| 配置 | 冻结值或枚举 |
| --- | --- |
| `prompt_version` | 新增 `fragment_compaction_v1` |
| `tool_output_policy` | 新增显式 `bounded_evidence_v2`；旧 profile 不变 |
| `history_reduction` | `none` / `head_tail_v1` / `structured_v1` |
| `after_reduction` | `below_trigger` / `below_recovery` / `always_summarize` |
| `generation_mode` | `select_then_generate` / `direct` |
| `recovery_ratio` | 固定 0.75；首轮不扫描其他值 |
| `reduction_body_ratio` | 固定 0.50；与恢复阈值是不同参数 |
| `tier_limits_local_units` | small=4096、medium=8192、large=12288 |
| `direct_max_publication_units` | 12288；实际使用本次最大可用档位容量，保证与选档组可比 |
| `fragment_target_units` / `fragment_max_units` | 256 / 512 |
| `max_summary_attempts` | 3；选档请求不计为摘要尝试，另行统计 |
| `repair_policy` | 仅 `append_only_v1`；本轮不实现有界重建对照 |
| `summary_language` | zh-CN；键名、路径、符号保持原样 |
| `generation_policy` | `inherit_client_v1`；沿用已配置的 G，不按阶段或失败次数调整 |

新增框架字段放在 `TieredCompactionConfig`；工具入口策略由 `TaskExecutionConfig.tool_output_policy` 选择，并传入现有 `ToolContext`。新 profile 必须同时选择 append_only、layered_v1、separated_v2、bounded_v1 探索策略和 bounded_evidence_v2 输出策略。原有配置校验中“inherit_client 只允许 evidence_v2”的限制扩展到新 prompt，不解除其他绑定约束。

`none` 只允许 `always_summarize`，提供 direct 和 select 两个可配置基线；后续实验决定实际运行哪个。主体是 2×3×2 的 12 个组合。旧精确引文协议仅用于历史回放或后续局部对照，不进入新主矩阵。

### 2.2 长度口径和流程

继续使用 `WindowBudgetSnapshot` 的 C/H/B/D/P/W/M/G/S/L，不重新定义它们。本方案中的触发线 T 就是 separated_v2 的 C。摘要后目标仍为 L；精简后是否跳过摘要由新分支决定，不能被 Builder 的旧 95% soft trigger 再次覆盖。

完整请求一律使用 `request_projection_v3`；摘要上限 Q 沿用 `measure_summary` 的完整发布计量，通过 `summary_guard_increment` 与真实重建准入衔接。不得直接把正文字符数、Q、Provider tokens 和完整请求 units 相加。分片及精简预算使用新纯函数 `visible_text_units(text)`：将 text 按与 v3 一致的 Unicode JSON 字符串序列化设置编码为 UTF-8，字节数除以 3 向上取整；只用于相对分配，最终仍重测完整请求。

```text
工具执行 → 有界采集并保存脱敏来源 → 工具展示限长 → 完整交互进入主历史
  → 正常请求前测量；I < C 且准入通过则继续
  → 达到 C，或需解决普通请求容量：冻结原历史、状态、配置和来源
  → 生成精简候选视图；检查配对、引用和完整请求长度
  → below_trigger：I < C 且准入通过，可提交精简视图并继续
     below_recovery：I <= floor(0.75*C) 且准入通过，可提交并继续
     always_summarize：进入摘要，不单独提交精简视图
  → 规划摘要后的布局及可用 Q，冻结片段目录与摘要输入
  → 选档后生成 / 直接生成 → 最多三次候选 → 结构、编号、容量检查
  → 事务提交新 epoch → 后续普通请求及工具回读
```

纯状态栏维护产生的 rebase 不计为本方案的压缩触发。已经满足 ordinary admission 且 I<C 的请求不因旧 Builder soft trigger 强制进入上述流程。对新 profile，Runtime 的共享决策函数是触发和恢复的唯一入口；Builder 继续提供布局及容量数据。保留硬准入，不能仅修改 action 字段伪造可发送状态。

精简候选只有实际缩小且通过全部检查才允许独立提交。否则走摘要；没有可摘要历史则以明确原因暂停。一次触发最多精简一次，不在同一来源上反复裁剪直到通过。摘要成功须满足完整输入不超过 L、ordinary admission 通过、替换后净缩短；这些要求在 direct 和选档分支中相同。

### 2.3 状态归属和失败语义

| 对象 | 归属及生命周期 |
| --- | --- |
| 原始任务历史与原始工具采集 | 现有 task history，追加保存；已有截断和缺失不可假装恢复 |
| 模型可见视图 | checkpoint + prompt cache epoch；只能在合法边界整体替换 |
| 精简候选及摘要 intent | 同一个冻结输入下的派生状态，记录源 epoch/hash、authority hash、历史 cursor、配置 hash |
| 片段与目录 | 复用 task history 的不可变记录；先写入并验证可读，后允许发布引用 |
| 发布摘要 | 结论、必要事实和选中引用表；不修改 TODO、权限、验证状态或 Task Notes |
| Provider 请求/响应/continuation | 沿用 Gateway 回执与当前账本；原文保存，不用规范化正文覆盖回执 |

精简后继续分支只提交一次 view rebase；精简后摘要分支只在摘要验收后提交最终视图，失败则保留原主视图和 pending/terminal intent。已经独立提交过的历史精简不因之后另一次摘要失败而回滚。原始审计历史不受影响。

语义正确性固定记录 `not_performed`，交由实验后审核；没有逐字引文匹配、事实蕴含判别、在线审核者或依据事实真值的隐藏评分。结构/hash/权限/容量检查仍须保留。

## 3. Implementation Tasks

### TASK-01 配置、共享计量和兼容分支

**Goal**：生产 Runtime 与诊断入口使用同一份冻结配置，旧实验不改变行为。

**Files / Symbols**

- `src/patchloop/compaction_config.py`：`TieredCompactionConfig`、`tiered_experiment_profile`。
- `src/patchloop/domain.py`：`TaskExecutionConfig` 校验。
- `src/patchloop/context/models.py`：intent/state/publication 模型。
- `src/patchloop/providers/context_budget.py`：完整请求准入和快照。
- 新增 `src/patchloop/context/reduction.py`：后续任务共用的纯配置决策、精简数据模型与 `visible_text_units`。

**Changes**

1. 实现 2.1 的配置，并提供一个基准 profile：`fragment-framework-v1`，默认组合为 structured_v1 + below_recovery + direct；此默认仅方便开发，不代表实验优胜或替换产品默认。
2. `TieredCompactionState` 增加 `publication_limit_units`、精简方案指纹及目录引用；direct 的 `selected_tier=None`、初始 phase=summary。新分支所有容量和展示逻辑使用显式 publication_limit，禁止以 `selected_tier or "small"` 取容量。
3. 旧 prompt 的状态模型及 fingerprint 不因新增默认字段变化；反序列化、旧 terminal intent、accepted publication 都须保留原解释。进行中的 intent 不允许切策略或新旧协议自动转换。
4. 将选档目录与 direct 上限计算为同一个 capacity 对象。选档仅选择可用档位，direct 使用其中最大上限；若最大值低于 12288，明确记录原因，不隐式把剩余零碎空间构造成第四档。
5. C/G/M/D/P 从现有任务与 binding 冻结，不修改 providers.toml、不扩大实际服务能力或累计费用授权。

**Tests / Done When**

- 在 `tests/unit/test_tiered_compaction.py`、`test_context_window_policy.py` 增加新 profile 校验、direct 无选档、旧配置 round-trip/hash 回归。
- 验证非法组合、容量不可行均在真实 Provider 调用前失败。

### TASK-02 工具输出与可回读来源

**Goal**：限制第一次进入主历史的工具输出，并区分展示省略与采集缺失。

**Files / Symbols**

- `src/patchloop/tools/readonly.py`、`tools/execute.py`、`tools/history.py`、`tools/base.py`。
- `src/patchloop/context/tool_batch.py::bound_tool_batch`。
- `src/patchloop/sandbox_output.py`、`persistence.py::_tool_history_content`、`commit_tool_result`。
- `src/patchloop/runtime.py` 的工具观察构造及批次提交。

**Changes**

新策略的固定展示预算如下；工具参数可请求更少，不能绕过程序上限。字符上限针对正文，units 上限针对包含来源和状态的完整单条消息；最终整批重测优先。

| 工具/结果 | 正文字符上限 | 单条完整消息 units 上限 | 附加约束 |
| --- | ---: | ---: | --- |
| read_file | 8000 | 2000 | 完整行、显示范围、next_start_line；超长单行按字符分页并返回行内 offset |
| search_text / 结构化搜索 | 4000 | 1500 | 默认最多 50 条、硬上限 200 条；单条显示最多 1000 字符，保留完整来源及省略标记 |
| list_files | 4000 | 1500 | 默认最多 200 条；保留总数和继续读取引用 |
| run_tests / 命令执行 | 8000 | 2500 | command、退出码、timeout/cancel、stdout/stderr 来源不能丢；测试统计只能取确定解析结果 |
| read_history | 默认 4000、最大 8000 | 2500 | 分页完整性、下一 offset、历史版本；JSON 外壳计入消息上限 |
| 其他工具 | 8000 | 2000 | TODO/notes revision、执行回执等关键字段不按正文裁剪 |
| 整个工具批次 | 16000 | 4000 | 复用已有 round-robin 完整单元分配，含全部消息外壳 |

1. 不把这些上限直接替换旧工具 schema 默认值；在新 `tool_output_policy` 下作能力上限，返回实际限制及省略标记。多重限制取最严格结果。
2. 保留单次 2 MiB 采集和 task 64 MiB 正文配额。复用当前 stdout/stderr 采集，不另写无限日志。文件仅保存本次请求范围，搜索保存本次实际扫描得到并收集的结果；在展示缩减前按 2 MiB 上限保存脱敏内容，通过 `raw_history_capture` 和现有事务提交。
3. 查到但未扫描/未采集的搜索结果使用 `has_more/scan_incomplete`，与采集字节丢失分开。已有 `missing_bytes` 只用于可准确计数的缺失；未知数量用新增可选 `missing_size_known=false`，不能把 0 当成没有缺失。
4. 安全过滤先于 hash、分片和持久化。存储包含原始采集和实际展示两种投影的来源信息；只有采集确实完整时允许标记 complete。命令输出尾部可能不在 2 MiB 采集前缀中，需将已展示尾部作为独立的可回读观察片段保存，不能声称它位于采集前缀中。
5. 文件变化后的 read_file 是新观察；历史回读始终读冻结结果。源参数、版本、退出码和失败诊断作为保护外壳。外壳自身无法容纳时记录 `tool_envelope_unfit` 并进入现有安全暂停路径，不伪造空成功结果。
6. 规范化 JSON 后才限制输出；不得截断 JSON 字节串。对单条超长文本提供可前进的 offset，避免 next_start_line 永远不变。窗口不足时由现有安全边界触发压缩，不能在不完整工具配对中启动摘要。

**Tests / Done When**

- 扩展 `tests/unit/test_tools.py`、`test_sandbox_output.py`、`tests/integration/test_context_history.py`。
- 验证长行搜索、非 ASCII、巨大 stderr、多个并行工具、采集配额不足和元数据占满；回读不依赖重跑命令或当前文件。
- 首次工具输出限长只追加消息，不改写已经发送的历史前缀。

### TASK-03 冻结分片、稳定编号和持久回读

**Goal**：模型引用编号，程序负责准确保存与检索片段；不引入第二个检索系统。

**Files / Symbols**

- 新增 `src/patchloop/context/fragments.py`：纯分片、身份、目录构造。
- `src/patchloop/context/summary_evidence.py::freeze_sources`：复用来源冻结。
- `src/patchloop/context/history.py`、`persistence.py`、`tools/history.py`。

**Changes**

1. `EvidenceFragment` 包含：schema/segmenter_version、source_kind、source history_refs/hash、visible text/hash、可验证的路径/版本/行范围、连续源范围、parent/previous/next、partial/capture_incomplete 标记。范围按已脱敏可见源的 Unicode 字符 offset 表示；文件行号单独存储，不能与 JSON 转义字符串 offset 混用。
2. 片段身份 hash 覆盖来源身份、可见源 hash、范围和规则版本；相同文本但来源版本不同，身份不同。短别名 E000001 按冻结目录中的来源顺序及范围分配。持久引用使用现有 `history:h-...`，不让短别名跨目录解析。
3. 复用 `task_history(kind=program_publication)` 保存 `evidence-fragment:<identity>` 记录；内容为片段正文与元数据。目录保存为 `evidence-catalog:<hash>`，映射别名到持久引用。新增 Store helper 封装现有追加事务；不增加数据库、文件服务或新的工具。source_key/schema 标记的证据派生记录不得再次作为普通对话自动注入或递归采集。冻结来源 cursor 在写入这些派生记录之前取得；自身写入不能被误判为业务历史变化，提交竞争仍通过用户输入序号、源消息与权威状态 hash 检查。
4. 单片段按 512 units 上限，目录最多 4096 个条目、单个目录 JSON 不超过 2 MiB；片段、目录计入现有 64 MiB task 配额。quota 检查、幂等写入和 manifest 校验在一个事务内完成，容量不足返回 `evidence_storage_unavailable`，不发布悬空引用、不静默删历史。相同身份复用记录。
5. 分片在精简前固定：两种精简策略使用同一候选片段池。小记录独立保留，不跨来源合并；同一来源的连续短行贪心合并至 256，遇结构边界提前结束，完整结构不超过 512 时允许超过目标值。
6. 结构规则：搜索按命中记录，重叠片段仅在版本、行范围和重叠原文一致时合并；JSON 按数组项或字段子树并保留 JSON pointer；日志按可识别的测试记录/异常块；代码优先复用现有结构区间，否则按完整行、空行及顶层声明边界划分。第一版不新增全语言 AST 依赖，启发式边界不宣称语义完整。
7. 超过 512 的结构按行拆成子片段；超长单行按 Unicode 字符拆分。保留边界、相邻片段引用和 `partial_structure/partial_line`，不使用重叠正文膨胀目录。用户指令、状态和 notes 不因分片而失去其独立保留职责。
8. 摘要目录只将实际提供正文的片段放入 `allowed_evidence_ids`；被精简省略的条目可留回读入口，但不允许本次摘要把未见正文编号作为新证据。目录元数据只发送必要的类型、路径/范围、局部标记及别名；hash、完整来源集合留在程序侧，计量时包含实际发送的包装。已有摘要作为 `prior_summary` 来源分片，保留它的原证据引用链；不能把派生记录提升为新的 tool_result。复用已有持久片段，禁止对上一轮所有目录无限展开。
9. `read_history` 保留现有 ref 语法，识别证据记录 schema 并按片段正文分页返回 path/version/range/hash/next_offset。来源为派生摘要时返回其来源类型和原引用。再次压缩、session resume 后旧持久引用仍可访问。

**Tests / Done When**

- 新增 `tests/unit/test_context_fragments.py`；扩展历史集成测试。
- 验证确定性、不同文件版本不混同、UTF-8/转义范围、超长单行可分页、跨结构引用、旧目录别名不能引用新目录，以及三轮压缩后的旧引用回读。
- 篡改 hash、跨 task 引用和未展示编号均被程序拒绝；不测试“模型解释是否正确”作为发布条件。

### TASK-04 历史精简候选和继续策略

**Goal**：比较规则收益与继续阈值，避免精简器为了通过门槛自行改变预算。

**Files / Symbols**

- `context/reduction.py`、`context/fragments.py`、`context/compaction.py`。
- `runtime.py::_prepare_layered_window`、`context/builder.py`。
- `context/models.py` 的派生视图模型；prompt cache 现有 local rebase。

**Changes**

1. `ReductionPlan` 冻结源 fingerprint、策略、候选片段池、保留/省略/重复映射、原因、完整候选消息、前后长度与首个改变位置。仅改写 tool result 的可省略正文；用户要求、assistant tool calls、call_id、执行状态、notes、权限消息保持其层级语义。主视图仅在发生省略或合并的工具消息中加入必要的片段引用；未改变消息保留原字节。摘要请求使用同一方案单独渲染为编号资料，不把主视图与完整编号目录重复发送。
2. 不允许割裂工具配对。对包含原生 response items、无法安全重建的 Provider 消息组，整组不可就地精简，记录原因；可以进入独立摘要，但不编辑签名或丢弃所需 continuation。DeepSeek 文本 reasoning 不等同于原生 opaque items：保留 assistant 及其 continuation 原值，只允许改写可独立编码的 tool result 正文，分类契约见 TASK-08。新主实验按冻结的同一协议执行，不把不同 Provider 能力混为策略效果。
3. 两种策略共用 eligible tool 正文预算 `ceil(0.50 * 原正文 units 合计)`，不含保护外壳；记录外壳和完整请求实际开销。只展示未改写的完整片段，省略处带范围/编号及截断标记。拼接不连续代码时必须有分隔，不能制造一段看似连续的新代码。
4. head_tail_v1：从各结果头部优先填充约 80% 的预算，尾部填充余下约 20%，最后可用空间按原顺序填入能完整容纳的片段；以工具为单位 round-robin，不能只照顾第一条结果。
5. structured_v1：先合并同版本、同范围、同内容的重复观察，保留每次出现的历史位置；不将旧版本替换为新版本。搜索合并重叠命中；日志只折叠连续完全相同的行及可明确识别的进度刷新，并保留次数。优先级为：确定解析的失败记录/结束统计 → 首次命中与结构首片段 → 其余片段。每一级内按来源从新到旧轮转，保留原顺序渲染；不可凭词频猜测成功失败或依据实验真值选片段。
6. 保护外壳对两组相同；若某组留不下完整失败正文，则保留失败状态及可回读引用，记录 omitted_failure_body，不伪造修复建议或成功结论。结构识别失败使用完整行分片；日志解析置信不足即不提取统计。
7. `none` 不做正文省略或去重，但仍提供相同的编号表示、保护外壳和来源信息。记录编号包装增量，不能把它误算为精简收益。
8. 应用 2.2 的三个分支，重测完整请求。精简不缩短、保护内容超过预算、或不能满足继续条件时进入摘要；不通过二次精简降低同一组的目标。
9. 候选提交使用新 local epoch，原审计历史不改。记录首个改变位置；这是本地潜在前缀复用长度，不是假定的服务端命中 token 数。

**Tests / Done When**

- 新增 `tests/unit/test_context_reduction.py`：同输入确定性、相同预算、不同版本、未知日志、不连续片段标记、原生续接不可改写。
- 阈值边界测试必须覆盖 `I=C`、`I=C-1`、`I=floor(.75*C)`、硬准入失败及纯维护 rebase。
- 新 profile 不再被 Builder 旧 soft trigger 覆盖；legacy 分支结果不变。

### TASK-05 摘要布局和编号生成协议

**Goal**：对新证据格式提供公平的两种生成方式，并消除最后一个大近期组造成的结构性阻塞。

**Files / Symbols**

- `context/compaction.py::partition_history`、`tiered.py::publication_capacity`。
- `summary_evidence.py` 的新协议解析/验证/渲染分支。
- `runtime.py::_compact_tiered_window`、`context/builder.py`。

**Changes**

1. 两种生成方式先使用同一布局规划：保留 root、原始用户要求、必要工具定义和当前执行状态；近期完整组为优先项，不是必需项。参考现有 tail 目标，从旧到新移走可选近期组，允许剩余组数为 0；只能将完整已结束组移入待摘要区，不删除未完成工具调用。
2. 为避免尽量保留 tail 挤掉大档，统一按最大 Q=12288 规划：先尝试原布局；再移出最旧 tail 组直至 0；再按 Builder 现有顺序移除可选 note 正文（保留 ref）、可选 environment 展示。每一步通过 Builder 和容量函数重算。原始用户要求、当前执行状态、工具定义不得丢弃。
3. 若最小必需布局仍无法容纳 large，使用同一最小布局计算 medium/small 可用性。所有档位都不可用则发送前返回 `compaction_layout_unfit`，区分 mandatory 自身超限与 summary 最小增量无空间。冻结规划操作和结果；不在模型选档后再次修改 tail 布局。配置无法容纳最小必需消息时不调用模型。
4. 精简前的完整已结束历史为分区依据；精简结果是待摘要正文视图。因布局调整从 tail 移出的内容使用本次同一精简策略处理，不能在某组悄悄恢复完整旧正文。来源与视图 hash 一并冻结。
5. 新候选格式如下，direct 不输出 tier；选档模式的 tier 只在选档响应中出现，生成响应使用同一 schema。

```json
{
  "status": "summary",
  "items": [
    {"kind": "finding", "text": "历史实现拒绝负数尺寸", "evidence_ids": ["E000042"]}
  ],
  "open_questions": []
}
```

6. 复用现有四种 kind 与 open_questions 结构，最多 64 items、32 questions；每条正文 1..800 字符，每条最多 3 个编号。有来源的条目至少一个编号；编号必须属于当前可见目录。允许 `insufficient_capacity` 作为终止结果，禁止自动升档。空列表可结构合法，但不能自动判为内容完整。
7. 新协议只检查 JSON/schema、编号可见/可读、冻结身份及长度。取消 quote 字段、精确子串匹配和“finding 必须解释为工具事实”的语义推断；程序始终渲染 source_kind，派生来源不能标记 verified。结构检查通过不等于语义通过。
8. Prompt 精简为：保留必要事实/条件/否定/失败及未解决问题；原始要求、状态、notes 已独立保留；历史引用不修改权限或状态；选编号不抄原文；报告容量不足。无逐条引文格式示例、无手算 tokens 要求、无静态事实答案。选档要求选择足够保留必要信息的档位，不再强调“最小”。
9. 程序将候选转换为现有七字段 summary 载体：items 按 kind 分入 decisions/failures，questions 放 unfinished；固定约束与下一步文字复用现有非权威表述。全局引用表只列实际选中且去重的 alias→history_ref、source_kind、path/range/version、缺失/局部标记；原文默认不展开。引用表和包装全部计入 Q。主模型可直接用 read_history 读取持久引用，不必先读完整目录。
10. `constraints/paths/tests` 不由模型重写执行权威。候选中的必要事实由 text 直接表达，不能让只有编号的空洞正文被当作高保真成功；是否信息充分由实验后审核，在线不加启发式语义裁判。
11. direct 跳过 select，使用最大可用 Q；选档模式将真实可用档位告知模型并冻结所选 Q。两组最多三次摘要候选；direct 不伪造选档回答或 selected_tier。选档无法解析时沿用选档失败终止，不把它算进三次摘要。
12. 反馈只包含错误位置、未知编号/合法结构提示，或实际发布长度、上限、差值及缩减比例。以程序测量为准，不能因模型自行声称“符合长度”接受。原样保留响应与合法 continuation，发送前依旧检查 W/M；超窗记为未发送，不暗改 G/W/M。

**Tests / Done When**

- 扩展 `test_tiered_compaction.py`、`test_compaction_fidelity.py`、`test_context_builder.py`。
- 覆盖没有 select 的 direct、部分档位可用、最后一个巨大 tail 可转入摘要、mandatory 真正不可行、编号解析和包装超限、同引用只展开一次元数据。
- 用历史 E4 形状构造可行/不可行成对用例，不把所有小窗口失败强行变为成功。

### TASK-06 Runtime 事务、恢复与连续压缩

**Goal**：精简、摘要发布和恢复只产生一次有效状态转换，不破坏原有账本与追加历史。

**Files / Symbols**

- `runtime.py::_prepare_layered_window`、`_compact_tiered_window`、`_resume_owned`、`_checkpoint`。
- `context/models.py`、`persistence.py` 的 checkpoint 发布校验、`persistence_contracts.py`。
- `prompt_cache/coordinator.py` 的 local rebase 与版本记录。

**Changes**

1. 增加 `ContextReductionState` 并作为新 profile intent 的可选字段，记录 prepared/committed、candidate/source hash、policy、长度账单和 target epoch。精简后继续的 intent 不伪造 Provider request/accepted_response_ref；明确 `publication_kind=history_reduction`。模型摘要发布仍须真实接受回执，旧分支约束不解除。
2. 在持久层增加仅针对新 publication_kind 的 CAS 校验分支，复用 `_persist_checkpoint`/`save_checkpoint` 事务及 ownership guard。提交前复核源 epoch、消费的用户输入序号、状态/notes/权限 hash、可读引用和配置；内存 cache 先变更但事务失败时，沿用当前从已保存 checkpoint 恢复的行为。
3. 冻结与写目录后，保存 pending intent，再发送模型请求。崩溃恢复重用已冻结候选、同 request_id 和已结算响应；不得重新分片改 ID、重新裁剪或重复计费。新用户输入到达使原候选失效，先处理新输入，不能发布旧摘要后覆盖用户要求。
4. 精简后摘要失败不提交中间视图；保存 terminal 原因和回执，任务暂停。精简后继续成功则清除 pending，提交新 epoch 和视图；下一次触发是新 intent，不重新提交旧视图。
5. 维护 `context_compactions` 为模型摘要成功次数，新增 reduction commit 次数；别把无模型的视图变化算作模型压缩成功。对新 profile 记录压缩后有效普通步骤数、下一次触发原因和间隔。
6. 同一 source/config 的 terminal intent 不自动重试。无普通步骤进展的相同视图不得连续重建；记录 `context_no_progress` 暂停。正常执行工具造成的新增长可以再次触发，不能仅凭次数停止合法长任务。
7. 当前 `TieredPublicationConflict` 中对 selected_tier、evidence_state、响应及布局的检查需要分别覆盖 direct 和 reduction-only，而不是删掉校验使新分支勉强通过。

**Tests / Done When**

- 扩展 `tests/integration/test_tiered_compaction_recovery.py`、`test_compaction_fidelity_runtime.py`。
- 故障注入点：目录提交后、模型响应保存后、发布前、内存 epoch 已推进但 DB 冲突后。
- mock 完成三次成功摘要边界，中间一次进程恢复，旧片段仍可回读；另覆盖一次 reduction-only 后正常续跑。
- 用户输入竞争不得覆盖新要求；成功响应不重复发送，费用回执不重复结算。

### TASK-07 实验开关、统计与审核材料

**Goal**：后续实验无需另外实现压缩逻辑，即可运行可比较的生产路径。

**Files / Symbols**

- `benchmarks/tiered_compaction_experiment.py`：`DiagnosticRuntime`、`capture_source`、`install_diagnostic_evidence`。
- `benchmarks/window_v2_experiment.py`：prepare/verify/check-only 与 Runtime 调用。
- `benchmarks/compaction_statistics.py`：`summarize`、`window_diagnostics`。
- `src/patchloop/evaluation/retrieval_agent.py::run_agent_trial`。

**Changes**

1. 新配置通过现有任务构造入口透传，诊断和 Runtime 共用分片/精简/状态机函数。保留旧 CLI/profile 输出，新增可选框架 profile 参数；不复制 `_compact_tiered_window` 写一个“实验版压缩器”。
2. prepare/check-only 导出策略、模型/binding、计量器、Prompt/分片/规则版本、来源、工具 schema、容量和布局指纹。check-only 不创建真实 Provider 客户端、不访问服务器、不发送网络请求；容量不可行显式列出。
3. 统计分开记录：触发数、精简尝试/提交/省略量、选档请求数、摘要请求数、修复原因、未发送拒绝数、成功发布数、恢复次数、read_history 回读次数及长度、无进展暂停。
4. 每次请求记录：普通正文、候选正文、反馈、continuation 和工具定义的本地长度分解；Provider 输入/输出/cache usage 独立字段。Provider 没有报告 reasoning tokens 时保留 null；不能用 continuation units 冒充服务端思考 token。
5. 记录 phase 的估算长度序列、有效 Q、实际发布长度、原输入/精简后/发布后完整长度、潜在前缀复用长度、真实后续输入/缓存/费用。仅凭 prepare 的静态长度不能宣称节省了模型费用。
6. 统计按 intent/request_id 去重。选档失败不算摘要失败，发送前失败不算 Provider 调用，未发布不能生成压缩保真分数。新旧协议按版本分别报告，不混总分。
7. 为实验后独立语义审核导出：原始冻结观察、精简省略清单、可见片段目录、候选及发布摘要、引用映射、续跑轨迹与最终任务结果。审核真值/审查结果不得进入被测模型输入；输出 `semantic_review=pending`，不调用审核者。
8. 本任务初版交付的是 prepare/check-only 入口和 mock 证明；真实运行入口由 TASK-10 补齐。样本数量、随机运行顺序、真实费用授权、候选筛选和最终语义审核流程由后续实验文档规定。修复重建、粒度扫描不加入主矩阵。

**Tests / Done When**

- 扩展 `tests/unit/test_compaction_statistics.py`、`test_compaction_fidelity_experiment.py`、诊断集成测试。
- mock 验证 12 组合及 none 基线配置可构造，分支差异真实生效；check-only 的网络请求数为 0。
- 相同冻结输入下，不同策略共享来源池、G/M/W、工具入口策略与单位；不同实际保留长度如实记录。

### TASK-08 修复 continuation 分类与工具正文精简

**Goal**：DeepSeek 文本 thought 不再导致整组工具正文被错误排除；保留原生续接保护、工具配对和真实请求的协议约束。

**Depends on**：TASK-04、TASK-06 的现有实现。

**Files / Symbols**

- `src/patchloop/context/reduction.py::plan_reduction`、`ReductionPlan`。
- `src/patchloop/providers/contracts.py::ProviderContinuation`；`providers/chat.py` 的 Chat 编码与 DeepSeek 历史校验。
- `tests/unit/test_context_reduction.py`、`tests/support/fragment_fixtures.py`、`tests/integration/test_fragment_compaction_runtime.py`。

**Changes**

1. 在现有精简模块中集中分类续接表示，替换 `continuation is not None` 的统一阻止条件。返回明确的保护原因，按完整交互组作用，不能因一个组含原生状态而阻止其他可重建组。分类如下：

| 组内 continuation | 工具正文处理 | 必须保留 |
| --- | --- | --- |
| 无 continuation | 按原资格检查处理 | assistant、tool calls、call_id 及保护外壳 |
| 可回放的 `deepseek_reasoning_content`，无 `responses_items` | 允许对独立 tool result 正文作候选精简 | assistant 内容、完整 reasoning 文本、continuation 字段及调用身份全部不变 |
| 含 `responses_items` | 本轮整组保护，记 `opaque_interaction_preserved`；不尝试推断哪些原生 item 可编辑 | 全组原值，包含 opaque/encrypted item |
| `replayable=false` 或无法合法重建 | 不精简，记录不可回放原因；最终仍由现有协议校验拒绝不合法请求 | 不删除 continuation 来把非法历史伪装成合法历史 |

2. 不裁剪 thought、不关闭 thinking、不修改 Provider adapter 的历史约束。混合协议、缺失必需 reasoning 或其他非法输入继续由模型校验/编码器报错，不能通过 fallback 静默改用无续接消息。
3. 资格分类后再计算两种精简策略共享的正文预算。结构解析、来源完整性和保护外壳条件仍须通过；拥有文本 thought 不代表每条工具结果必然可精简。保持原始历史不变，只在合法 epoch 边界发布派生视图。
4. 拆分现有误命名测试：DeepSeek 文本续接样例验证正文可精简；另用合法 `responses_items` 构造真正的原生保护样例。共享 fixture 增加符合 DeepSeek 历史要求的 assistant reasoning，不能只给最后一条 assistant 临时补 thought。

**Tests / Done When**

- 同一份足够长的工具观察，在无续接和 DeepSeek 文本续接下均有可精简正文；两种策略均能产生合法候选，assistant 与 reasoning 原值完全一致。
- 覆盖单次多个工具调用、可编辑组与原生组混合、不可回放续接、非法协议组合；工具调用与结果一一对应，受保护组不变。
- 使用真实 `ChatCompletionsAdapter` 编码精简前后请求，断言 wire `reasoning_content`、工具调用身份不变，只允许工具正文及其省略说明变化；不访问网络。
- 生产 Runtime mock 覆盖 DeepSeek 文本续接下的 reduction-only 续跑与精简后摘要。编码通过仅证明本地协议构造正确；服务端实际接受情况留待获授权的真实小样本确认。

### TASK-09 补齐策略适用性门禁与冻结配置

**Goal**：离线报告能区分“请求放得下”“有可精简内容”“策略实际改变输入”，避免无效对照进入正式实验。

**Depends on**：TASK-08。

**Files / Symbols**

- `src/patchloop/context/reduction.py::ReductionPlan`。
- `benchmarks/tiered_compaction_experiment.py::capture_source`、`prepare_framework`、`check_framework`。
- `benchmarks/window_v2_experiment.py::framework_preflight`。
- `benchmarks/compaction_statistics.py`、`tests/unit/test_compaction_fidelity_experiment.py`、`tests/unit/test_compaction_statistics.py`。

**Changes**

1. 复用 `ReductionPlan` 已有预算、保留/省略和原因数据，补齐每种续接表示下的 eligible/blocked 组数、工具消息数、正文 units。预检导出 `eligible_body_units`、`body_budget`、`omitted_fragment_count`、`changed_tool_message_count`、`input_units_before/after`、`blocked_reasons`；同一字段的计量范围固定，不把完整请求长度与正文预算相减。
2. 保留原容量判定，另报 `capacity_gate` 与 `reduction_probe_gate`。探针门禁取 `passed / failed / not_applicable`：对明确用于精简对照、包含足量可精简正文的探针，两种策略都须 eligible 正文大于零、实际发生省略或合并、完整候选净缩短；否则失败并列出原因。原生全保护、短输入或无合格正文样本记不适用，可保留为边界对照，不能当作精简效果证据。`none` 的精简探针门禁固定为不适用，并验证没有正文省略。
3. 不要求每个正常样本都缩短，也不要求 head_tail 和 structured 每次输出不同。共享候选池与预算，不得为了探针通过临时改变阈值、预算或排序。用包含重复观察/失败日志的确定性 fixture 验证两种规则确实走到各自路径；收益是否更好留待实验。
4. 对 1.3 的两份冻结来源重跑无网络预检，分别固定 `direct + always_summarize`，比较 head_tail、structured、none，并导出修复前后相同口径的结果。如果另有合法保护条件使某份来源仍不可用，说明具体原因并补足合格探针，不能继续把这份来源计入有效精简比较。
5. 锁显式冻结 Provider protocol/dialect、reasoning 表示、模型、M、输出能力上限、实际 G、C/H/D/P/S、工具 schema、来源 hash、各规则版本及各门禁结果；W/L 记录实际推导值并重算校验。不静默从根目录 `providers.toml` 回填缺失 binding。当前根配置的 G=8192 与上轮冻结 binding 的 G=65536 不同，必须由后续实验 manifest 明确选择，不能混在同一对照中；历史 binding 不代表已核实的当前服务能力。
6. 修复改变精简结果，规则版本升为 `history_reduction_v2`，预检锁 schema 升为 `fragment-framework-preflight.v2`。版本值来自生产实现的统一常量，不在实验脚本硬编码另一份。保留旧锁和旧结果的读取/审计，当前执行拒绝将 v1 锁当成 v2；不改写进行中的旧 intent，也不自动重新执行历史实验。

**Tests / Done When**

- 覆盖“容量通过但探针失败”、正常不适用、DeepSeek 探针通过、none 不变；统计按 intent 去重，不把无模型精简记作摘要成功。
- 14 组配置都能生成并重验锁；来源、binding、协议、G、规则版本、容量或布局变动均被拒绝。检查过程禁止真实 Provider 构造与网络请求。
- 保存两份历史来源的修复后预检产物及真实 DeepSeek 形状的 mock trace；若探针未通过，保持精简主矩阵不可执行，不用已有 mock 总通过数代替此项证据。

### TASK-10 接通受配置锁约束的实验执行入口

**Goal**：框架 profile 能通过现有诊断与 Runtime 执行路径启动、记账、停止和恢复；本任务只做离线/mock 验收，不执行真实实验。

**Depends on**：TASK-09；复用 TASK-07 的材料导出。

**Files / Symbols**

- `benchmarks/run_post_stability_diagnostics.py` 的框架 CLI 分支。
- `benchmarks/window_v2_experiment.py` 的框架入口与既有 `verify` / `run`。
- `benchmarks/tiered_compaction_experiment.py` 的 `DiagnosticRuntime`、任务构造与执行入口。
- `src/patchloop/evaluation/retrieval_agent.py::run_agent_trial`；现有 Gateway、请求账本与 checkpoint 恢复入口。
- `tests/unit/test_compaction_fidelity_experiment.py`、`tests/integration/test_fragment_compaction_runtime.py`。

**Changes**

1. 使用独立实验 revision `compaction-framework-v1`，关联 TASK-09 的 v2 预检锁。扩展现有执行器的 revision 分发，沿用配置反序列化、Provider 构造、任务预算及账本，不新增压缩 Runtime 或直接绕过 Gateway 调模型。
2. 保留 prepare/check-only 的纯离线行为。框架执行分支接受显式 `--authorization`，先检查 revision、配置锁 hash、来源/配置选择、binding、预算及授权范围，再创建真实客户端；原先禁止 authorization 的判断仅用于纯预检分支。不能只删除“requires --check-only”而让框架落入旧实验分支。
3. 运行 manifest 固定 run_id、模式（冻结来源诊断或任务续跑）、来源/任务清单、配置及运行顺序、预检锁 hash、任务级与总费用限额、累计输出预算、授权依据和结果目录。样本数、费用数值及运行顺序由后续实验方案填写；缺项明确报错，不能自动沿用 window-v2 的执行授权。已有用户授权只有范围与本轮相符才可绑定，不因已有密钥就视为有权启动实验。
4. 每次付费发送前复用现有准入、输出/费用剩余量检查；direct 最多三次摘要，select 最多一次选档加三次摘要。额度不足时按原机制停止并保存原因，不临时缩小 G 或提高预算。费用未知时沿用原有保守预算处理，不当作零费用。
5. 冻结来源诊断复用 `DiagnosticRuntime`；任务续跑通过 `run_agent_trial` 传递同一框架配置及 binding，冻结的历史文件不能冒充有工作区的可执行任务。两个模式的结果分开报告，共用生产压缩逻辑及审核材料导出。
6. 以 run_id、来源/任务、配置和重复序号稳定标识 trial；恢复复用既有 task/request_id/账本与 checkpoint，已完成 trial 不重跑，已结算响应不重复发送。锁或 manifest 改变则拒绝恢复，要求新的 run；保存失败 trial 而非覆盖产物或自动转投其他策略。结果目录存在时必须进入显式恢复校验。
7. 每个 trial 导出准入、策略生效、请求/continuation 长度、尝试与拒绝计数、发布与续跑结果，以及 TASK-07 的审核材料。保持 `semantic_review=pending`；环境就绪、服务端协议接受、真实效果和语义通过分别记录，不能由 mock 自动置真。

**Tests / Done When**

- 以 FakeProvider 驱动实际 CLI/执行器分发，覆盖 direct、select、reduction-only 和任务续跑配置透传；验证真实 Runtime 路径与账本记录，不只测试参数解析。
- 缺授权、锁不匹配、精简探针失败、预算不足在发送前拦截；check-only 在无密钥且禁网时可运行。对于 none 或边界对照，按 manifest 声明的目的处理不适用门禁，不把它误判为探针通过。
- 模拟响应落盘后中断，恢复不重复调用/计费；重复启动已完成 trial 不产生新请求；配置变化拒绝恢复。
- 离线测试通过后报告 `execution_entry_ready=true`；没有实际运行环境与匹配授权时仍保持 `real_experiment_ready=false`，不在开发验收中调用真实模型。

### TASK-11 强制退出后的进程锁恢复

**Goal**：模型响应或账本结算落盘后，即使进程未执行 Python 清理逻辑，仍能安全恢复；活跃进程保持独占，已结算请求不重复发送或计费。

**Depends on**：TASK-10。

**问题依据**：复核在 `_commit_provider_response` 保存响应后执行 `os._exit(77)`，复现遗留 `batch.lock` 导致 `--resume` 报 `FileExistsError`。原测试抛出 `BaseException`，仍会执行 `finally`，不能代表强制退出。`EvaluationBudgetLedger._transaction` 的存在性锁有相同问题，必须覆盖框架所用账本。

**Files / Symbols**

- `benchmarks/framework_execution.py::run`。
- `src/patchloop/evaluation/swebench.py::EvaluationBudgetLedger._transaction`。
- 新增 `src/patchloop/evaluation/locking.py`，仅封装本地跨进程独占锁。
- `tests/integration/test_framework_execution.py` 及纯 mock 子进程辅助入口。

**Changes**

1. 使用操作系统非阻塞文件锁：Windows 使用 `msvcrt.locking`，POSIX 使用 `fcntl.flock`；进程存活时由文件句柄持有，正常关闭或强制退出均由 OS 释放。不根据 PID 或时间猜测锁是否过期，不自动删除活跃锁。
2. 框架使用持久的 `batch.guard`；文件存在不代表正在运行，取得 OS 锁才有执行权。释放后不删除 guard 文件，避免多个进程锁住不同文件实体。
3. 账本复用同一机制，增加显式 `crash_safe_lock` 开关，仅在框架执行入口开启，使用 `ledger-cny.json.guard`。不改费用算法、结算身份、未知 usage 处理或其他旧实验入口的默认锁行为。
4. 旧 `batch.lock` / `ledger-cny.json.lock` 不含可靠持有者信息，新入口检测后在发送前拒绝并明确提示人工核实。确认旧执行器已退出后才可移除旧标记；不同时运行新旧版本。不自动修改已有实验目录、账本或授权。
5. 取得锁不代表允许重发；继续使用既有 manifest 校验、checkpoint、回执核对和账本恢复。无法确认是否发送或 usage 未知时仍停止，不能通过解除锁重置费用。
6. 强制退出可能留下尚未到期的数据库执行租约。`LeaseConflict` 作为可再次恢复的等待状态，记录原因及租约到期时间，保留 trial 预留额度和原回执，不生成失败 outcome、不结算或释放预留额度。到期后再次 `--resume` 使用已有所有权接管机制，不强制清除有效租约。

**Tests / Done When**

- 子进程在响应已落盘后 `os._exit` 或被父进程强制终止，父进程恢复成功，FakeProvider 无新增调用，账本只结算一次。
- 子进程在账本 settled 写入后、事务尚未退出时强制退出，恢复能完成结果发布，无新增请求、重复费用或遗留互斥阻塞。
- 原进程仍持锁时，第二进程恢复必须失败，不能修改结果或调用 Provider；持锁进程退出后可恢复。
- OS 锁已释放但数据库租约未到期时，保持可恢复状态且无新增请求；通过测试时钟推进到租约到期后验证接管，不修改持久化租约或生产 TTL。
- 旧存在性锁必须明确拒绝并保留原文件。正常完成、异常恢复及旧账本回归继续通过。
- 全部使用 FakeProvider；本机验证所用 OS 分支，另一 OS 分支交给对应平台 CI，不宣称已做 Linux 服务端验收。

## 4. Execution Order

```text
TASK-01
→ TASK-02
→ TASK-03
→ TASK-04
→ TASK-05
→ TASK-06
→ TASK-07
→ 初版定向离线验收与交付记录（已交付）
→ TASK-08：续接分类修复
→ TASK-09：策略生效门禁、历史来源复核及新锁
→ TASK-10：执行入口、预算与恢复集成
→ TASK-11：进程锁与账本锁的强制退出恢复
→ 修订范围定向离线验收与交付记录
→ 后续实验配置、环境核验和授权就绪后，才开展真实实验
```

每个任务先完成自身回归再进入下一个；不要实现到一半就用真实模型探路。分片和工具来源契约稳定后再固定摘要 Prompt，避免同一轮同时修改输入、协议及评测逻辑。

## 5. Final Verification

### 5.1 必须通过的离线场景

| 场景 | 验收结果 |
| --- | --- |
| 大文件、长搜索行、多工具同时返回 | 有界展示、完整配对、缺失可辨、已保存部分可回读 |
| 中间包含关键失败记录 | 规则组保留/省略原因可追踪；不把省略变成成功，不在线判断语义 |
| C 和 0.75C 两条边界 | 三种继续策略按规定分支，硬准入始终生效 |
| 三档与 direct | 同一容量/layout；direct 没有虚假选档；Q 包含引用和包装 |
| 非法编号、JSON 错误、长度超限 | 定位反馈，最多三次候选；未见证据不能被程序确认为有效引用 |
| 极长 thought/continuation mock | 完整计量，发送前拦截，G 不变，保存失败现场 |
| 近期最后一个组过大 | 可移入摘要；真正 mandatory 超限仍明确失败 |
| 连续三次压缩与中断恢复 | 引用可回读，无重复提交/计费，状态不回退 |
| 旧 profile 与旧 checkpoint | 可读、行为和 fingerprint 保持兼容 |
| 语义错误但结构合法的候选 | 不被假装语义通过，也不新增在线语义裁判；交给后审核 |
| DeepSeek 文本续接与原生 items 对照 | 文本 thought 原值保留，合格工具正文可精简；原生组完整保护 |
| 历史来源容量通过但精简未生效 | 单独报告探针失败/不适用，不能宣称精简对照已就绪 |
| v1 旧锁、G 漂移、同 run 配置变化 | 当前执行拒绝不匹配；旧结果仍可审计，不改写旧 intent |
| 框架实际执行分发与中断恢复 mock | 经过授权/预算校验及生产 Gateway，无重复发送/计费 |
| 子进程强制退出与活跃持锁竞争 | 死亡进程的 OS 锁释放，活跃进程保持独占；恢复不重复请求/结算 |

### 5.2 定向命令

按修改范围分别执行，新增测试文件由上述 Task 创建；不重复运行已经通过且未受后续变更影响的用例。默认排除 `full_evaluation`，不执行全量 benchmark。

```powershell
uv run --frozen pytest tests/unit/test_tools.py tests/unit/test_sandbox_output.py tests/integration/test_context_history.py
uv run --frozen pytest tests/unit/test_context_fragments.py tests/unit/test_context_reduction.py tests/unit/test_context_builder.py
uv run --frozen pytest tests/unit/test_tiered_compaction.py tests/unit/test_compaction_fidelity.py tests/unit/test_context_window_policy.py
uv run --frozen pytest tests/integration/test_tiered_compaction_recovery.py tests/integration/test_compaction_fidelity_runtime.py tests/integration/test_tiered_compaction_diagnostics.py
uv run --frozen pytest tests/unit/test_compaction_statistics.py tests/unit/test_compaction_fidelity_experiment.py
```

Ruff 仅对实际修改的 Python 文件运行 `uv run --frozen ruff check <files>`。Windows 无法覆盖的特定进程行为应报告环境限制，不能把 mock 等价为 Linux 真体验收；本方案无需服务器或付费模型即可完成主要开发验证。

TASK-08 至 TASK-10 优先运行以下直接受影响文件；只有实际影响到其他模块时才补跑对应既有用例，不重新执行全部初版验收：

```powershell
uv run --frozen pytest tests/unit/test_context_reduction.py tests/integration/test_fragment_compaction_runtime.py
uv run --frozen pytest tests/unit/test_compaction_fidelity_experiment.py tests/unit/test_compaction_statistics.py
```

### 5.3 交付结果

交付简短记录：任务完成情况、修改文件、测试范围/结果、旧协议兼容情况，以及三条 mock trace：规则精简后继续、直接摘要后回读续跑、选档摘要失败后追加修复。另提供连续三次压缩加中断恢复记录。

修订交付增加：续接分类回归、两份历史来源的前后账单、独立精简探针结果、v2 锁，以及实际执行分发/恢复的 mock 证据。标明规则版本和验证代码状态，初版记录不作为修复已完成的证明。

分别给出 `implementation_ready`、`offline_gate`、`reduction_probe_gate`、`execution_entry_ready`、`real_experiment_ready`。本次前四项由修订代码及离线证据判定；真实实验就绪还要求匹配的新配置锁、运行环境、有效 Provider 能力及费用授权。真实小样本需验证服务端接受精简后的 DeepSeek 历史，再扩展执行范围。不得将离线完成或实验可启动标记为真实效果、服务端兼容性或语义验收通过。

## 6. Blockers

TASK-08 至 TASK-10 的原始实现阻塞已通过修订交付解除；TASK-11 补齐强制退出恢复，最终验证见交付报告。真实实验仍须满足以下准入条件：

- **有效精简对照**：使用修复后的分类和 v2 锁，保持 TASK-09 合格探针通过；不能沿用初版未生效来源的通过标记。
- **真实执行 BLOCKER**：执行入口已接通，但仍需绑定后续实验 manifest、新锁、运行环境、有效 Provider 能力及匹配的费用授权。旧实验 G 与当前默认 G 的差异必须显式解决。旧存在性锁须先核实持有者，不能自动清除；未到期的数据库租约等待到期后再恢复。
- **扩大真实运行范围前的检查**：本地编码测试不能证明服务端接受；后续获授权的小样本须先验证精简后历史的协议兼容性。若被拒绝，保存请求形状和错误并停止扩展，不删除 thought 绕过验证。

全部策略数值仍是首轮冻结默认，不是性能结论。以上环境、样本和费用事项不阻塞离线开发；本文不新增运行授权。语义审核维持实验后单独进行，不作为本轮修复范围。
