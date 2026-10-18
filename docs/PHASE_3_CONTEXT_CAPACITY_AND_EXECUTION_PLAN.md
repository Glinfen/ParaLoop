# 上下文容量、压缩余量与通用执行开发方案

日期：2026-10-16

状态：已实现并完成三项交付审查修复；TASK-09 真实 Docker 隔离验收待完成

适用主线：`layered_v1` 信息管理 + `harness_v1` 压缩 + `append_only` 前缀

## 1. Goal

将新任务的工作上下文预算提高到 **128,000 本地估算单位**，将软选档摘要的最高目标提高到 **64,000 本地估算单位**；同时减少工具结果的重复包装、改善压缩触发的计量和压缩后的可用空间，并使 Agent 能运行复现脚本、其他测试框架及构建检查。补齐生成额度、超大单轮交互、累计预算和超时的处理，避免只扩大输入窗口却仍被旧限制提前中断。

本文工作预算和摘要档位的 `k` 按 1,000 计算。本地估算单位不是 Provider 实际计费 token；64k 只是最高软档位，**不是摘要正文的绝对硬上限**，不是要求每次生成 64k，也不是 API 的 `max_tokens`。摘要实际发布上限由完整候选上下文的剩余空间决定。模型容量及最大输出则按官方公布的精确 token 数填写，不套用这里的 `k` 换算。

本轮不改变 TODO 完成与任务完成的关系，不改 Jedi 检索，不重新引入选档后的长度重试，不以解决摘要语义失真或提高 SWE-bench 分数作为工程验收条件。开发阶段使用确定性测试；真实模型和服务器实验另行授权。

### 已确认的问题

上轮 PatchLoop 配置和轨迹见本地归档 `.patchloop/integrated20-20261016/analysis-v2/evidence/`。该目录是诊断证据，不要求将完整轨迹提交到 Git。

| 现象 | 实现或轨迹依据 | 本轮处理 |
| --- | --- | --- |
| 两题分别触发 2 次、4 次成功压缩 | `astropy__astropy-14365`、`pytest-dev__pytest-7205`；这些是不同轮次的压缩，不是选档超限重试 | 扩容，并记录触发原因与压缩收益 |
| 实验工作预算仅 24,000，实际软触发线约 18,741 | `compute_harness_budget()` 扣除指令预留后再乘 0.8 | 新任务使用明确的 128k 工作预算 |
| 压缩后整份请求仍约 10.6k～12.8k | 历史尾部、工具定义、状态和摘要共同占用空间 | 对完整候选请求设置恢复目标 |
| 本地估算比 Provider input usage 偏大 | 两题的中位比值约 1.37、1.45；样本有限，不能当作通用换算率 | usage 锚点只辅助软触发；保留保守硬检查 |
| 一条成功测试输出 stdout 约 469 bytes，但模型可见包装约 2,916 字符 | 工具返回重复携带环境、执行身份、verification 等信息 | 缩小模型展示，审计信息继续保存 |
| 执行能力受多层白名单限制 | `RunTestsTool`、`RunCommandTool`、`normalize_command()`；benchmark 还未注册 `RunCommandTool` | 在明确的沙箱执行配置下放宽命令能力 |
| 放大 G 不能保证生成完整摘要 | reasoning 与最终正文共用 Provider 输出额度；`accept_response()` 已检查 incomplete/finish reason | 按实际 G 预留容量，拒绝发布截断摘要，不按软档位重试 |
| 单次新交互或最小工具批次也可能放不下 | `prepare_candidate()` 保护未发送 suffix；工具 batch 另有 4,000 单位/16,000 字符展示限制 | 有界结果与回读；不可省略内容超限时明确停止，不反复压缩旧历史 |
| 宽窗口任务仍可能很快碰到累计预算或超时 | `TaskBudget` 默认累计输入 500,000、输出 100,000、任务 300 秒；benchmark 默认输出 50,000；`providers.toml` 总时限 180 秒 | 累计 token 限额可独立关闭；新宽窗口配置单独设置请求/尝试/空闲时限，任务时限仍独立生效 |

现有普通轮次的消息前缀基本稳定；压缩确实切换 epoch，但不能据此将所有缓存未命中都归因于压缩。Provider 缓存统计与本地前缀比较必须继续分别记录。

## 2. Design

### 2.1 复用依据与范围

| 参考 | 借鉴点 | PatchLoop 中的落点 |
| --- | --- | --- |
| [DeepSeek Harness 本地 compaction-basic](../../deepseek-harness/packages/compaction/compaction-basic/src/config.ts) | 区分工作压力、输出预留、保留尾部；不能只看摘要自身长短 | 复用现有 `HarnessBudget`、候选构建和准入检查 |
| [DeepSeek Harness 本地 tool-bash](../../deepseek-harness/packages/shell/tool-bash/src/index.ts) | 通用命令执行、超时和有界展示 | 扩展现有 `RunCommandTool`、Docker sandbox 和执行账本 |
| [Codex prompting guide](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide) | 通用 shell/exec 能力支持测试与复现，不以测试框架名单定义全部执行能力 | 首版保留 argv 接口，命令能力由沙箱和执行权限约束 |
| [Claude Code 工作机制](https://code.claude.com/docs/en/how-claude-code-works)、[sandboxing](https://code.claude.com/docs/en/sandboxing) | 有界工具信息、上下文管理和执行隔离是不同职责 | 工具展示、上下文决策、执行安全分别修改 |
| [DeepSeek Provider 默认值](../../deepseek-harness/packages/llm/llm-deepseek/src/defaults.ts)、[summarizer](../../deepseek-harness/packages/compaction/compaction-basic/src/summarizer.ts)、[region](../../deepseek-harness/packages/compaction/compaction-basic/src/region.ts) | 普通请求与压缩请求可有不同输出额度；截断摘要不提交；带包装的摘要必须缩小历史 | 复用请求级 G、回执完整性检查和候选发布事务，移除独立的 64k 正文硬限制 |
| [Codex 配置参考](https://learn.chatgpt.com/docs/config-file/config-reference)、[Claude Code 工具输出](https://code.claude.com/docs/en/tools-reference#output-limits)、[DeepSeek spill-policy](../../deepseek-harness/packages/spill/spill-policy/README.md) | 单工具输出有界；大结果采用预览和可回读引用 | 扩展已有 `bounded_evidence_v2`、`read_history` 和 batch 投影，不另建日志存储 |
| [Claude Code 压缩循环错误](https://code.claude.com/docs/en/troubleshooting#auto-compaction-stops-with-a-thrashing-error) | 必需内容反复填满窗口时有限停止，不保证任何超大消息都能自动恢复 | 对同一来源和 suffix 限制重复压缩，保留可恢复的停止原因 |
| [Codex 请求与流超时配置](https://learn.chatgpt.com/docs/config-file/config-reference)、[Claude Code CLI](https://code.claude.com/docs/en/cli-reference) | 请求/流超时、任务轮数和费用是独立控制项 | 扩展现有 Gateway、TaskBudget 与运行策略，保留一层重试 |

DeepSeek Harness 的本地参考版本为 `5badb15009ae1756c3afe0ae0cef1faafc290ccc`。上述资料支持机制选择，不构成 PatchLoop 正确率提升的证据。

该本地版本默认模型容量为 1,000,000 token，普通生成上限 256,000，压缩生成上限和 headroom 各为 65,536；并非默认 128k。其压力线为 `floor(min(contextWindow * 0.8, contextWindow - ordinaryG - headroom))`，默认得到 678,464。PatchLoop 借鉴输出预留、完整性检查和重测压力的机制，不照搬这些容量值，也不把其 headroom 当作另一份可重复扣除的输出额度。Codex 与 Claude Code 的相关结论限于上述公开文档，不推测未公开的内部恢复实现。

本轮优先在**新工具结果进入历史之前**精简展示。暂不接入“反复改写已经提交的旧工具正文，再决定是否摘要”的新流程：仓库已有实验性的 `context/reduction.py`，但默认主线先保留既有压缩来源和事务边界。这样不会为了减少包装而额外破坏普通轮次前缀，也不会同时引入另一项历史裁剪变量。

### 2.2 共享边界

1. `ContextService` 管理软触发、展示、候选构建与压缩；`providers/context_budget.py` 负责请求硬准入；`ModelCallService` 负责调用、usage、回执和计费。不得重新把这些职责堆回 `runtime.py`。
2. Raw History、验证记录和 Effect 继续保存完整的已捕获信息；模型消息只是有界投影。已有捕获不完整标记必须保留，不能把原本截断的日志宣称为完整。
3. 普通轮次已发布消息不可原地重写。压缩仍通过现有 intent → provider receipt → acceptance → epoch commit 发布；恢复不得重发已取得持久回执的请求。
4. `direct` 与 `soft_tier_once` 共用摘要硬限制和发布检查。选择某档后超出该档，只记录统计；不因此重试或拒绝发布。
5. 新行为采用冻结配置版本。历史任务、历史提示词、在途请求和历史实验配置继续按原版本恢复；新默认值只在创建新任务时注入。
6. 单次容量、任务累计预算、请求总时限、单次尝试时限、流空闲时限和工具时限分别负责各自边界。停用累计 token 限额不等于停止计量，也不解除未知 usage、未知 Effect、权限或任务时间检查。

## 3. Implementation Tasks

### TASK-01：建立 128k 工作预算及容量预检

**Goal**

让 128k 成为新主线任务的明确输入预算，避免被旧的固定窗口预留或 Provider 容量静默缩小。

**Files / Symbols**

- `src/patchloop/domain.py`：`TaskBudget`、`TaskExecutionConfig.for_new_task()`、任务容量校验。
- `src/patchloop/providers/contracts.py`：`single_window_tokens()`、`validate_context_window()`。
- `src/patchloop/providers/config.py`、`providers.toml`：内置模型能力与显式模型配置；保持 resolver 按模型 ID 精确选择。
- `src/patchloop/execution/model_calls.py`、`model_call_contracts.py`：按请求用途解析实际 G，集中处理累计剩余额度。
- `src/patchloop/providers/gateway.py`、`base.py`：复用请求级 `max_output_tokens`、能力校验及完成状态。
- `src/patchloop/providers/context_budget.py`：硬准入及预算快照。
- `src/patchloop/context/harness_compaction.py`：`compute_harness_budget()`。
- `src/patchloop/context/models.py`：`HarnessBudget`。
- `src/patchloop/cli.py`、`benchmarks/run_swebench.py`：新任务预算入口。

**Changes**

新增 `context_budget_policy="harness_window_v2"`，仅供 `append_only/layered_v1/harness_v1` 使用。保持旧 `legacy_v1`、`separated_v2` 的语义；不能修改旧 `single_window_tokens()` 的含义来迁移所有任务。

新策略使用以下预算：

| 字段 | 决定 |
| --- | --- |
| `C` | 工作请求的输入上限，默认 128,000；包含系统信息、工具定义、历史、状态、笔记和摘要 |
| `G` | 本次请求实际提交给 Provider 的生成上限；按请求用途解析，默认继承客户端配置，不能由摘要档位推导 |
| `P` | 本次冻结压缩指令的完整估算长度，加 64 单位包装余量 |
| `S` | 继续使用 `context_safety_units(binding)` |
| `W` | 单次请求的总预算，`C + P + G + S`；这里包含输出预留，不另称为纯输入窗口 |
| `M` | 按官方规格填写的输入加输出总容量；有明确的服务端较低限制时使用该限制；必须有 `W <= M` |
| 软触发线 | `floor(C * 0.8)`，128k 配置下为 102,400 |
| 压缩恢复目标 | 整份候选输入不超过 `floor(C * 0.6)`，即 76,800 |

普通请求的硬输入限制为 `C`；压缩请求以最后一次已提交的完整请求为历史来源，追加压缩指令，硬输入限制为 `C + P`。两者均检查输入估算、实际 `G`、`S` 和 `M`；输出额度不能被当成输入扣减后，又重复扣减一次。

普通调用和压缩调用分别冻结实际 G 与预算快照；创建时按两种用途各自的配置额度检查容量，发送前再按实际额度准入。候选 checkpoint 的下一轮准入使用普通调用的 G，不能因为压缩调用选择了较小 G 而错误放行下一轮。W 是本方案的新策略字段语义，不得修改旧策略已持久化的 W 含义。

模型能力按以下官方上限填写，资料核对日期为 2026-10-16：

| 官方模型 ID | `capabilities.context_window_tokens`（M） | `capabilities.max_output_tokens`（输出能力上限） | 来源 |
| --- | ---: | ---: | --- |
| `gpt-6-luna` | 1,050,000 | 128,000 | [OpenAI 模型规格](https://developers.openai.com/api/docs/models/gpt-6-luna) |
| `gpt-6.1-sol` | 1,050,000 | 128,000 | [OpenAI 模型目录](https://developers.openai.com/api/docs/models) |
| `deepseek-flash`（DeepSeek V4.1 Flash） | 1,048,576 | 393,216 | [DeepSeek 模型能力说明](https://api-docs.deepseek.com/api/list-models/) |

将这些已确认型号的新任务配置及内置能力值按表更新，不能继续以 32k/128k 的旧本地声明代替官方容量。`providers.toml` 当前只有 DeepSeek 和旧 `gpt-5.6-luna` 条目；需要为实际使用的上述 OpenAI 型号配置独立条目，不能把旧型号的容量直接改成新型号数值，也不在本次顺带改动未核实的定价或协议能力。

`gpt-6.1-luna` 暂无已确认的官方规格，不作为 `gpt-6-luna` 的自动别名。若代理使用该名称，应由明确的代理映射配置绑定到已知型号及其能力；映射未确认时保留显式配置或配置错误，不猜测，不改名。对已知官方 ID，按上表配置即可，不再把“模型是否支持大于 128k”列为普遍待确认事项；只有明确存在的代理限额才覆盖官方上限，并记录来源。不得仅凭模型名称的前缀匹配推断能力。

新宽窗口 Provider 配置使用 `generation.max_output_tokens=65536`，与上表的 `capabilities.max_output_tokens` 区分：前者是客户端配置的生成上限，后者是服务能力上限。保留用户显式合法的小 G，不因选到 high 档而覆盖它。

在冻结执行配置中增加可选 `harness_compaction_max_output_tokens`，默认 `None`，表示压缩继承客户端 G；显式值通过现有 `ProviderRequest.max_output_tokens` 下传。该值只能在客户端生成上限与 Provider 输出能力之内覆盖，沿用 Gateway 的 `min(capability, binding.generation)` 检查；若要提高压缩额度，必须显式提高客户端上限，不能绕过它。仅新窗口策略使用此项，旧任务缺字段不改变请求指纹或恢复行为。普通请求继续使用现有输出额度入口，二者的累计预算裁决统一在 `ModelCallService`，见 TASK-07。

压缩最终采用的 G 不取 `min(所选档位, G)`，也不取 `min(本地摘要发布单位, G)`。两种单位不能互换；reasoning 与正文可能共用输出额度，因此 65,536 token 不保证产生 64k 本地单位的摘要。预留按完整 G 计算，不猜测其中推理与正文各占多少。

复用 Provider 的 `finish_reason`、`response_status`、`incomplete_reason`：明确因长度结束时记录 `generation_limit` 原因，保留原始回执及 usage；摘要不得进入 acceptance/epoch commit，也不能被误归类为“超出所选档位”。普通响应中的不完整工具参数不得进入执行。沿用已有软压缩失败可在原上下文仍能硬准入时继续、硬压缩失败停止的边界，不自动拼接半份 JSON、不追加摘要长度重试、不将截断结果当作任务成功。仅实际 Provider 调用失败才按 TASK-08 的可重试分类处理。

M 按官方最大值填写，不会把工作预算 C 自动扩大到约 1M，也不要求每次发送或生成同等长度。C 仍为 128000，摘要最高档仍为 64000；普通和压缩请求继续执行各自的输入、输出及总容量准入。

上轮归档中的 `M=128000、G=8192` 是当时的本地配置，**不是上述模型的官方容量上限**。历史归档和已冻结 binding 不回写；新任务按官方能力建立 binding。若用户显式配置了不足的容量，新策略仍在模型调用前报 `context_budget_configuration_invalid`，列出 C/P/G/S/M、需要的最小容量及可用 C，不静默降低工作预算，也不自动修改 `.env`。

新增 `TaskBudget.for_new_task()` 或等价的集中创建工厂：新主线策略的产品入口默认 C=128000，历史 JSON 缺字段时仍按现有兼容值 32000 反序列化。创建时显式选择 legacy/separated 策略的任务不自动套用新预算。旧的 24k 实验 manifest、既有任务和显式用户参数保持原值。累计预算采用 TASK-07 的独立配置，不能按 C 的倍数自动推导。

**Tests / Done When**

- 扩展 `tests/unit/test_context_window_policy.py`、`test_domain.py`、`test_provider_contracts.py`、`test_provider_config.py`：新默认、旧 JSON、显式小窗口、容量不足及边界等号。
- 用采用上表精确能力值的本地 binding fixture 验证 C=128000、G=65536 可以通过；不发送真实请求。另保留 M=128000 的负例，验证显式不足容量在发送前失败。
- 检查内置 DeepSeek 与对应显式配置的容量一致；验证能力输出上限与实际 G 分离，G 超出能力时拒绝；未知 `gpt-6.1-luna` 不自动套用 Luna 能力，明确代理低限额不被覆盖。
- 分别验证普通请求与“完整历史 + 压缩指令”的临界长度；缩小累计剩余生成额度时，冻结实际 G 并使用它准入。
- 普通与压缩 G 不同：各自的编码、预算快照和 checkpoint 下一轮准入一致；显式覆盖超出客户端/模型输出上限时在发送前拒绝。
- `finish_reason=length/max_tokens`、Responses incomplete、只有 reasoning 没有完整正文：持久回执可审计，不能发布检查点或执行残缺工具参数；`direct`/软选档遵循同一完整性检查。
- 新旧策略不能在恢复时被默认值或新算法互相替换。

### TASK-02：支持最高 64k 的五档软目标

**Goal**

真正解除旧的 8k 摘要硬上限，同时保持一次回复完成选档和摘要的行为。

**Files / Symbols**

- `src/patchloop/domain.py`：harness 摘要配置及互斥校验。
- `src/patchloop/prompt_cache/epoch.py`：`harness_summary_tiers()`、`harness_soft_tier_instruction()`、`unwrap_harness_soft_summary()`。
- `src/patchloop/context/harness_compaction.py`：`instruction_for()`、`prepare_candidate()`、`accept_response()`。
- `src/patchloop/context/models.py`：冻结的档位、发布上限与模板版本。
- `src/patchloop/cli.py`、`benchmarks/run_swebench.py`：选档配置入口。

**Changes**

新增显式配置 `harness_summary_tiers_units`，键固定为现有五个 tier 名称，值为严格递增的正整数，最高不超过 64,000。提供 `wide_64k` 配置：

| low | mid_low | mid | mid_high | high |
| ---: | ---: | ---: | ---: | ---: |
| 8,000 | 16,000 | 32,000 | 48,000 | 64,000 |

该配置与旧 `harness_summary_mid_units` 互斥。旧 mid 配置继续使用原乘数及 `PATCHLOOP_SOFT_TIERS_V1`；新显式表使用独立模板版本，解析冻结的实际档位表，不再用 `mid` 倒推合法性。`direct` 继续不附带 tier 字段；不因扩容强制切换用户已选的生成方式。

新窗口策略移除 `min(8192, ordinary // 4)` 和独立的 64,000 正文硬限制。实际 `summary_limit` 是最小完整候选留给摘要 envelope 的空间：先保留 root、原始用户要求、最新执行事实和未发送 suffix，移除可选尾部/笔记正文，再计入摘要包装及序列化开销。复用 `prepare_candidate()` 的最小候选计量，不简单用 `C - 正文字数` 相减；最终仍以完整候选硬准入为准。该空间可以大于 64,000，但模型软档位最高仍为 64,000。

档位表还需服从本次实际 `summary_limit`：令有效软上限为 `min(64000, summary_limit)`，保留不超过它的原档位；仅当容量裁掉高档位时，用 `high=有效软上限` 替代不可用的高档位，并避免重复名称或数值。例如实际最多 20,000 时，只展示 low=8000、mid_low=16000、high=20000；实际可放 80,000 时仍展示原来的五档，不能把 high 提高到 80,000。若上限低于 8,000，展示一个 high=实际上限。允许少于五档，禁止广告不可发布的 64k 档。连最小合法摘要 envelope 都放不下时进入 TASK-06 的不可省略内容超限处理，不调用模型。

压缩请求前冻结 effective tiers、摘要硬上限、模板内容和 hash；生成后验证七字段结构和实际发布 envelope。选档目标只是建议：例如选择 low=8000、实际发布 10000，只要符合硬上限和整份候选准入，就正常发布并记录 `selected_target_exceeded=true`。不添加第三种重试策略。

**Tests / Done When**

- 扩展 `tests/unit/test_layered_harness_compaction.py`：完整五档、动态减少档位、旧 mid 模板恢复、未知 tier、非法类型和边界。
- 验证大于 8192 的有效摘要能够发布；例如 65,000 单位摘要加必要内容仅 80,000、且比旧请求短时允许发布，记录超出 64k 软档而不重试；完整候选超过 C 时仍拒绝。
- 有效硬空间大于 64k 不会扩大软档位；硬空间不足时裁减档位；正文看似放得下但包装/工具定义使完整请求超限时拒绝。
- `direct` 和软选档面对相同摘要、相同候选空间时，硬准入结果相同。
- 扩展 `tests/integration/test_layered_harness_runtime.py`：超出所选软档不重试；回执恢复继续使用冻结档位。

Depends on: TASK-01。

### TASK-03：精简模型可见的工具结果

**Goal**

降低每轮新增信息中的包装成本，同时保留错误恢复、证据定位和状态修订需要的数据。

**Files / Symbols**

- `src/patchloop/context/presentation.py`：`tool_observation_envelope()`、验证和执行状态投影。
- `src/patchloop/context/tool_batch.py`：`bound_tool_batch()`、`rebound_tool_batch()` 及正文分配。
- `src/patchloop/tools/gateway.py`：`_finish()`；区分完整结果与模型投影。
- `src/patchloop/domain.py`、`src/patchloop/tools/base.py`：冻结的展示版本传递。

**Changes**

新增展示版本 `tool_result_presentation="compact_v1"`，不替代现有 `bounded_evidence_v2` 输出捕获与截断策略。新主线任务启用；历史任务保持旧 envelope。完整 `ToolResult`、`ValidationRecord` 和诊断记录不因展示版本丢字段。

对命令结果，只向模型保留调用身份、命令、termination、exit_code、简短 outcome、stdout/stderr 展示正文、截断/捕获不完整状态和可读取的 history_ref。verification 仅保留一份短事实；不再在同一结果中重复完整 `metadata`、`verification`、`verification_state`、环境 JSON、image/execution/workspace hash。当前验证是否需要重检由已有 Execution State 按变化发布。

TODO 成功回执保留 revision、plan_ref、实际变更的 id/status；不同时返回顶层完整 items 和嵌套 output.items。状态栏继续负责当前 TODO 状态，工具错误中的 revision conflict 和可重试依据必须保留。Task Notes 保留 note_id、revision、ref 和必要确认，正文仍按需读取。

结构化失败保留 `recovery_v1` 必需的 code/category/phase、effect certainty、重试边界、resource/version、修复建议和诊断引用；不得为了缩短结果将“不确定是否执行”改成“未执行”。已有时间戳、工具计数开关继续生效。

先构造精简 envelope，再进行单工具和整个 batch 的预算分配；`rebound_tool_batch()` 只能收缩当前可见内容，不能重新加载原始日志。首次发布后的历史消息不回写。典型成功命令的非正文包装以不超过 500 本地单位为验收样本目标；超长 argv 或结构化失败按完整消息预算处理，不承诺所有 envelope 都固定 500 单位。

复用现有有界结果和 `read_history` 分页，模型获得预览、来源引用、捕获是否完整及继续读取所需游标；不新增第二套 spill 文件服务。引用必须在持久化成功且可回读后发布；无法保存时走现有存储失败路径，不能返回虚假路径、无标记的空结果或把全部大正文重新塞回消息。原本捕获已截断的数据只能标为“完整已捕获部分”，不能宣称能恢复未捕获内容。

保留现有单工具限制及 batch 的 4,000 本地单位/16,000 字符限制，它们不随 C 自动放大。对命令 argv 的重复展示可改成短描述加调用/历史引用；assistant 工具调用本身仍完整保留。最小 envelope 连同身份、错误与回读信息仍超限时，不能靠缩短历史解决，按 TASK-06 归类停止。

**Tests / Done When**

- 复用 `tests/unit/test_context_presentation.py`、`test_tools.py`、`tests/integration/test_context_history.py` 的真实 envelope 测试。
- 构造含完整环境/验证元数据、短 stdout 的回归样本：模型投影明显缩小，归档仍含原始元数据，引用能够读取。
- TODO 的 revision、冲突恢复、未知执行效果和验证 freshness 不退化；命令退出 0 不能变成“断言已验证”。
- 单批多工具结果仍完整配对；有界 JSON 不被字符串硬切坏；普通两轮消息前缀完全一致。

### TASK-04：用 usage 锚点改善软触发，并保留保守硬准入

**Goal**

减少完整历史反复用 JSON 字节估算造成的过早软压缩，避免把样本中的 1.4 倍差异硬编码成通用系数。

**Files / Symbols**

- `src/patchloop/context/service.py`：响应观察与上下文计量状态。
- `src/patchloop/context/layered_workflow.py`、`builder.py`：软触发决策入口。
- `src/patchloop/context/runtime_contracts.py`：可恢复的计量快照。
- `src/patchloop/providers/context_budget.py`：纯函数计量及诊断字段。
- `src/patchloop/execution/model_calls.py`、`model_accounting.py`：提供已提交回执，不另建 usage 账本。

**Changes**

保留 `ContextEngine.estimate_message()` 和现有 request projection 作为**本地发布单位及硬限制的保守估算**；不要为了接近某两个样本直接把 `/3` 改成 `/4`。本轮不新增模型 tokenizer 映射，也不声称本地估算是严格的 tokenizer 上界。

为 `harness_window_v2` 增加软压力计量：

1. 锚点来自同任务、同 epoch、同 binding/protocol、同工具定义与 output schema 的已持久化成功普通请求。要求 `input_tokens_reported=true`、input_tokens>0、`usage_consistent=true`。使用总 input_tokens，不能只用 cache miss。
2. 当前请求必须完整保留锚点请求的消息前缀，且不存在无法分离计量的 opaque continuation。符合时，软压力取 `ceil((锚点实际输入 + 新增消息的本地估算) * 1.1)`；10% 是工程安全余量，不是实验拟合系数。
3. 无有效锚点、结构变化、epoch 切换、未知 usage 或不支持的 continuation 时，退回整份请求的原估算。压缩后的第一轮使用冷估算；新响应返回后自然建立新锚点。
4. 锚点只影响是否越过 80% 软触发线。普通输入 C、压缩输入 C+P、W、M 及输出预留继续使用未缩小的硬准入估算，因此 usage 偏小不会放行本来超出硬限制的请求。
5. 去除新策略路径上另一套固定 95% 或重复 80% 软判定：统一由上下文服务决定。`ContextBuilder` 继续负责结构完整和硬容量，不在其内部偷偷重新触发软压缩。

这是一次有限校准：能够延后部分过早软压缩，但保守硬估算仍可能先达到 C；本轮不承诺用满 128,000 个真实 tokenizer token。后续是否引入精确 tokenizer，需要另有证据，不是本轮完成条件。

锚点快照至少包括来源 request_id、epoch、binding/schema/前缀 fingerprint、消息数、reported input、估算版本和采用的安全余量。重复回执不能重复更新或计费；恢复只从持久回执恢复锚点，pending compaction 使用其已冻结计量结果。

**Tests / Done When**

- 新建聚焦的 `tests/unit/test_context_pressure.py`：有效 append、缓存总量、缺失/矛盾 usage、工具变化、epoch 变化和重复回执。
- 在现有 provider/runtime 恢复测试中补一个锚点 round-trip 用例，不重跑无关 Provider 协议矩阵。
- 相同请求既记录 raw estimate 又记录 soft pressure；低 reported usage 不得绕过任何硬容量检查。

Depends on: TASK-01。

### TASK-05：给压缩后的完整请求留下工作空间

**Goal**

避免“摘要通过，但整份上下文仍贴近触发线”，同时避免因达不到理想恢复目标而拒绝本来可以继续的有效摘要。

**Files / Symbols**

- `src/patchloop/context/harness_compaction.py`：`prepare_candidate()`、`recent_indices()`、`build_candidate()`、`accept_response()`。
- `src/patchloop/context/layered_workflow.py`：harness 压缩调度及 backoff。
- `src/patchloop/context/models.py`、`runtime_contracts.py`：冻结发布计划和软触发重新启用条件。
- `src/patchloop/prompt_cache/coordinator.py`：复用完整交互组划分及 epoch 提交。

**Changes**

恢复目标 60% 针对**完整下一轮输入**，不是摘要正文。硬准入与“候选必须变短”仍是必需条件，60% 是优先目标。

调用前用最小合法摘要计算不可省略项，并确定实际摘要上限；只对已提交历史中的可选近期尾部、可按引用读取的笔记正文腾挪空间。不得直接把现有 `LayerTokenBill.mandatory` 当作这个最小集合：其 base 计数可能包含整段旧历史。使用实际最小候选请求重新计量，报告分项必须互不重叠。收到摘要后，按以下顺序构建：

1. 保留 root 和用户要求、当前执行状态、必要引用、未发送 suffix，并放入完整有效摘要。
2. 按现有近期尾部选择方式加入完整 assistant/tool 交互组；以 60% 目标为限。若超出，先去掉最旧的可选完整组，再去掉可选笔记正文，保留 note ref。
3. 对完整候选重新执行硬准入。不得截断摘要 JSON，不得删掉工具调用的一半，不得从未提交 suffix 中丢弃新观察。
4. 若无法达到 60%，但候选通过所有硬限制且确实变短，仍发布，记录 `headroom_target_met=false`。不能为了达到目标追加一次 LLM 重写。
5. 发布后，除越过软触发线之外，还要求输入比该 checkpoint 增长至少 `min(8192, floor(C * 0.1))` 本地单位，才重新允许软压缩；不要只依靠固定“三轮后再试”。硬超限立即处理，不受此延迟影响。
6. 若强制压缩仍无法得到任何更短且可发布的候选，保存回执和失败原因，沿用可恢复的 context-blocked/停止路径；禁止在同一来源上无限支付压缩调用。

较大摘要（包括软超档后超过 64k 的摘要）可能挤掉更多可选尾部，这是明确取舍；不能同时保证大摘要、固定 16% 原文尾部和 60% 总恢复目标。原始证据继续保存在 Raw History，可通过现有 `read_history` 获取。

仍以最后已提交请求作为压缩来源，保持原请求前缀；最新尚未发送结果通过 suffix 带入 checkpoint。本轮不改为另一份裁剪后的历史请求，也不重做摘要证据严格审核。

**Tests / Done When**

- 大窗口 + 64k 摘要 + 大尾部：通过减少可选完整组达到恢复目标，保留用户约束及 suffix。
- mandatory 内容较大：达不到 60% 但硬容量允许时仍发布，并正确执行重新触发条件。
- 连续几次无内容增长的 prepare 不重复压缩；真实新增工具结果达到增长条件后可重新压缩；硬超限不被 backoff 遮蔽。
- 扩展 `tests/unit/test_layered_harness_compaction.py`、`tests/integration/test_layered_harness_runtime.py`，覆盖回执已落盘/epoch 未提交的恢复，不重复模型调用或账本计费。

Depends on: TASK-01、TASK-02、TASK-04。

### TASK-06：处理超大单轮交互与无进展压缩

**Goal**

区分工具展示超限、必要消息自身超限和普通历史过长，保证不能恢复时准确停止，而不是反复压缩或破坏调用语义。

**Files / Symbols**

- `src/patchloop/context/tool_batch.py`：单工具/批次最小 envelope 失败。
- `src/patchloop/context/harness_compaction.py`：`prepare_candidate()`、最小候选计量和发布失败。
- `src/patchloop/context/layered_workflow.py`、`models.py`、`runtime_contracts.py`：安全压缩边界、失败身份及 checkpoint。
- `src/patchloop/execution/tool_execution.py`、`effects.py`：复用响应批次及工具回执恢复，不新增执行事务。
- `src/patchloop/execution/reporting.py`：分项容量与停止原因。

**Changes**

先完整持久化 Provider 回执并入账；不因正文或工具参数过长而对模型输出做字符串裁剪。普通响应沿用完整性/参数校验；残缺 JSON、补丁或工具参数不能派发执行。已完成工具按原事务落盘后，才在安全边界构建下一轮上下文；压缩不得跨越未知 Effect 或未配对的工具调用。没有持久结果的工具不能伪造“成功/未执行”回执来补齐历史。

按以下顺序复用现有流程，不新增恢复 Agent 或历史裁剪策略：

1. 工具结果先经过 TASK-03 的单工具和 batch 投影。若所有正文都移除后仍超过展示限额，报告 `tool_batch_minimum_envelope_overflow`；附超限维度、相关 call id、完整已捕获记录引用和是否已执行。不调用压缩 LLM，因为压缩旧历史不能改变工具批次的独立展示限制。
2. 构建包含 root、工具定义、用户要求、当前执行事实、必要引用、完整未发送 suffix 和最小合法摘要的候选，去掉可选旧尾部与笔记正文。若连最小候选都超过 C 或 Provider 硬准入，沿用 `harness_mandatory_context_overflow`，附互不重叠的 `root/tools/user/state/notes_refs/unsent_assistant/unsent_tool_args/unsent_tool_results/summary_envelope` 计量。不发送注定无效的压缩请求。
3. 最小候选能放下、旧历史确实可压缩时，正常执行一次现有压缩。新 suffix 完整带入候选，工具参数和工具结果不拆对；不把未发送 suffix 偷换成摘要来源。
4. 若仍无法生成完整、更短且可发布的候选，保存回执、原上下文和诊断，复用 context-blocked/非成功停止路径。软压缩失败且原输入仍可硬准入时可以继续；硬超限失败不能绕过 C/M 强行发送。

在现有压缩失败/backoff 状态中持久化失败身份，至少包括 source request_id、epoch、suffix fingerprint 和冻结预算指纹（含 C/G、档位及指令版本）。同一身份的完整性/容量/无收益失败，不因再次 prepare 或重启恢复而再付费请求同一摘要；明确的可重试网络失败只由 TASK-08 处理。新的消息、预算或用户输入形成新身份后才允许重新评估。成功检查点后的软增长条件继续使用 TASK-05，不再引入另一套重试计数。

新失败原因通过现有 `ContextBudgetError`、事件和报告映射，不另建异常层级；旧恢复记录仍能识别原错误字符串。停止后保留全部已提交结果；恢复不能重跑已经执行的命令。单条不可省略消息自身超过 C 时，允许明确失败，这是边界条件，不要求本轮实现自动拆分模型回答、自动改写工具参数或无限扩容。

**Tests / Done When**

- 复用 `test_context_presentation.py`、`test_layered_harness_compaction.py` 与 `test_layered_harness_runtime.py`：大结果有界、引用可读取、batch 最小 envelope 超限不调用 LLM。
- 分别构造大 assistant 正文、大完整工具参数、很多小工具结果；根因正确归类，不截断结构，不遗漏/重复工具结果。工具已执行后因上下文停止，恢复不重复 Effect。
- 最小候选等于 C 时允许，超过时在发送前失败；可压缩旧历史能够恢复的场景仍只压缩一次。
- 相同失败身份重复 prepare/恢复不重发；新的 suffix 或明确配置变化可重新评估；持久回执已到而 checkpoint 未提交的恢复仍只消费一次。

Depends on: TASK-01、TASK-02、TASK-03、TASK-05。

### TASK-07：分离累计 token 限额与单次容量

**Goal**

允许宽窗口任务独立选择累计 input/output 限额，避免旧的 50 万/10 万或 benchmark 5 万输出预算静默限制新配置，同时保持用量审计与硬预算执行。

**Files / Symbols**

- `src/patchloop/domain.py`：`TaskBudget`、新任务工厂和执行配置兼容校验。
- `src/patchloop/execution/model_calls.py`、`model_accounting.py`：实际 G、每次 attempt 预留与 usage 入账。
- `src/patchloop/execution/run_policies.py`：`model_budget_decision()`、`before_request()` 和 finalization 额度。
- `src/patchloop/prompt_cache/coordinator.py`、`context/layered_workflow.py`：受影响的预算读取与旧策略边界。
- `src/patchloop/cli.py`、`benchmarks/run_swebench.py`、`execution/reporting.py`：参数、配置归档与诊断；持久化继续使用现有 task JSON。

**Changes**

将 `max_input_tokens`、`max_output_tokens` 扩展为正整数或 `None`，`None` 只代表关闭对应的累计限额，不代表 0、不代表无限大的单次输出。旧 JSON 缺字段继续反序列化为原默认值；旧配置中的有限数值不迁移。新 `harness_window_v2` 创建工厂默认两项为 `None`，用户显式正整数优先；这是新配置的明确默认，不是按 C 自动放大预算。旧 legacy/separated 策略仍要求有限 token 预算，显式 `None` 在创建时给出不兼容错误，不把新语义扩散到所有旧流程。

CLI/benchmark 参数接受正整数或字面值 `none`。参数未提供必须与显式 `none` 区分，随后由选定策略的创建工厂补默认值；不得由 argparse 的旧 500,000/50,000 默认值盖住新工厂。已有 manifest、任务和显式实验参数保持不变。`max_cost_usd` 独立沿用原值和关闭方式，本任务不把“token 不限”解释为“费用不限”。`max_steps`、`max_seconds`、逻辑工具调用和错误预算继续沿用所在入口的默认或显式设置，不随 C/G 增大而自动延长。

所有新路径必须区分配置额度、累计剩余、pending reservation 和实际 usage：

- 发送前对每个启用的累计维度检查 `已计量 + 未结算预留 + 本次预留 <= 限额`；关闭的维度跳过比较，但仍创建 attempt/预留/usage 记录。输入预留沿用保守请求估算，不能拿 usage 软压力替代。
- 有限输出剩余不足时，在构造并冻结请求之前降低实际 G，记录 `generation_cap_source=remaining_task_budget`，然后重新执行该用途的容量准入；剩余不大于 0 时直接停止，不能用 `max(1, remaining)` 发送超预算请求。无累计输出限额时使用配置 G。
- 请求冻结后，重试/恢复不得悄悄更改其 G、正文、指纹或选档表；每次实际 attempt 按现有账本独立预留和结算。后续 attempt 无法满足启用的预算时停止，不把已失败的尝试当成免费调用。
- `final_output_reserve()` 与 `before_request()` 的 token 算术须显式处理 `None`；关闭输出累计限额时不因“剩余 token”触发 finalization，步数/逻辑调用等原有终止条件继续生效。保留有限预算下现有结尾预留行为。
- Provider 报告实际 usage 超出预留时如实入账；若超过启用的累计限额，下一次调用前停止并报告超额，不修改实际 usage 来凑预算。已完成工具和已提交检查点仍保留，任务不能因此被标记成功。
- 已发送请求 usage 未知、未决响应或未知 Effect 的恢复检查继续生效，即使所有累计上限关闭也不豁免。保留已授权的同一请求重试规则，不把停用限额变成跨请求自动继续的许可。

修改前检索所有 `TaskBudget.max_input_tokens/max_output_tokens` 的比较、减法、`min()`、格式化及序列化读取点；新路径支持 `None`，旧路径明确要求有限值。不改写独立实验配置中的固定预算、不批量改动历史 fixture。复用现有策略函数与 `ModelCallService`，不新增预算服务或第二份账本。

**交付审查修复：已付费响应恢复与结尾预留（2026-10-16）**

审查用 FakeProvider 确认两个遗漏：一是响应和 usage 已持久化、累计输出恰好用尽后崩溃，恢复会先计算新 G，导致已保存的最终答复无法交付；二是有限输出预算 10000、结尾预留 8192 时，压缩未扣除结尾预留，累计消耗 2040 后仍有 7960，却因尚未进入 finalization 而暂停。

- 修复 `runtime.py` 的响应恢复与请求准备顺序，以及 `context/layered_workflow.py` 的宽窗口 replay 分支。重放已提交响应时沿用原消息、回执和 Effect，不申请新的生成额度、不重新压缩；新请求仍要求剩余额度大于 0。已入账但尚未发布的压缩恢复沿用冻结的普通请求 G，完成发布后再评估收尾。保留用量去重、响应完整性、未知 Effect 和累计超额检查，不能把“恢复不再付费”扩大成放宽新调用预算。
- 在现有 `ModelCallService.generation_limit()` / `ModelCallPort` 上传递结尾预留，宽窗口、有限输出、`bounded_v1` 的压缩 G 同样扣除预留与未结算 attempt。没有可用压缩额度时，软触发且当前请求可发送就继续；硬超限仍停止，不侵占结尾预留。
- 压缩用量入账后、普通请求冻结前，复用 `before_request()` / `exploration_reminders()` 重新判断是否需要收尾。恰好只剩预留时应追加一次 finalization 指令、用剩余额度完成答复。Provider 实际 usage 超出预留仍如实入账；若累计总量未超限且还有结尾额度，可以按剩余额度收尾，已超累计上限则保持停止。

补充定向回归：已入账响应在零剩余额度下崩溃恢复（最终答复可交付、工具响应只执行原已提交调用，下一次模型请求仍被阻止）；压缩分别未耗尽、恰好耗尽探索额度以及实际 usage 超出本次预留，验证压缩 G、收尾提示、用量和模型调用次数。旧账本、事务提交点和默认关闭累计限额的行为保持。

**Tests / Done When**

- 扩展 `test_domain.py`、`test_execution_services.py`、CLI/runner 参数用例：缺字段旧值、显式有限值、仅关闭一个维度、两项关闭、非法 0/负数、旧策略拒绝 `None`。
- 确定性累计使用超过旧默认仍可继续，但单次 C/G/M、费用、步数和任务时间限制仍各自生效。
- 有限输出剩余导致 G 缩小，编码/预留/冻结快照一致；剩余为 0 不发送；恢复不因新默认重算旧请求。
- pending reservation、重复回执、未知 usage、重试 attempt 都保持原有审计和停止语义；复用 `tests/integration/test_runtime.py::test_runtime_enforces_model_budgets` 及现有 Provider 恢复用例，只补直接受影响分支。

Depends on: TASK-01。

### TASK-08：配置分层超时与唯一重试入口

**Goal**

避免宽窗口和较大生成额度仍受旧的短请求超时限制，保持“失败后间隔 60 秒、最多重试两次”，并清楚区分任务到期与网络故障。

**Files / Symbols**

- `src/patchloop/providers/contracts.py`、`config.py`、`providers.toml`：冻结 transport 配置和宽窗口示例。
- `src/patchloop/providers/gateway.py`：逻辑请求 deadline、attempt 时限、重试分类及 backoff。
- `src/patchloop/providers/transport.py`：连接/写入/读取空闲计时和取消；复用现有 httpx transport。
- `src/patchloop/execution/model_calls.py`：任务剩余时间、请求冻结和 attempt 账本。
- `src/patchloop/cli.py`、`benchmarks/run_swebench.py`、`execution/reporting.py`：有效配置归档与停止原因。

**Changes**

不新增 timeout 管理器或外层重试装饰器。采用现有字段，为新宽窗口 Provider 配置给出以下默认；历史 binding 和显式用户值保持原值，旧 JSON 缺字段仍按原契约恢复：

| 字段 | 新宽窗口默认 | 语义 |
| --- | ---: | --- |
| `connect_timeout_seconds` | 10 | 一次建连等待 |
| `write_timeout_seconds` | 30 | 写入请求时的等待 |
| `idle_timeout_seconds` | 300 | 读取流数据的最长空闲间隔；持续收到数据不会累计耗尽此额度 |
| `attempt_timeout_seconds` | 1200 | 一次 HTTP 尝试的总时间上限，包括持续有数据的长生成 |
| `max_retries` | 2 | 最多追加两次尝试，共三次 |
| `retry_delay_seconds` | 60 | 两次尝试之间的等待 |
| `total_timeout_seconds` | 3720 | 一次逻辑请求全部尝试及等待的总上限，即 `3 * 1200 + 2 * 60` |

300 秒空闲时限参考 Codex/DeepSeek；1200/3720 秒是本项目的宽窗口工程默认，不是模型吞吐保证。64k 生成仍可能因任务/尝试 deadline 提前结束，不能把 G 当作承诺一定生成完的长度。保留响应字节数、SSE frame 等现有协议资源上限，触发时归类为对应协议限制，不冒充上下文超限。

时限逐层取交集：`逻辑请求可用时间 = min(配置请求总时限, 任务剩余时间)`；每次 attempt 使用 `min(配置 attempt 时限, 逻辑请求剩余时间)`。连接、写入、空闲检查在该 attempt 内独立生效。请求总时限包含两次 backoff，重试不会刷新任务 deadline，也不会重置整个逻辑请求计时。任务剩余不足时可以只有一次或两次尝试；“允许重试两次”不是必须突破 deadline 凑满三次。

保留用户显式较短的时限，并在启动摘要展示有效瓶颈。例如 benchmark 任务仍为 1200 秒时，请求不会获得 3720 秒；CLI 仍设 300 秒任务时长时同理。配置示例用 `max_seconds=7200` 展示足以容纳完整请求重试窗口的长任务，不能由运行时自动提升用户的任务时限。若请求总时限小于完整尝试与等待之和，显示“可能无法用满重试次数”，不把合法的短任务配置判为错误。

只有 Gateway 决定是否重试：沿用现有可重试 HTTP/连接/超时分类以及已授权的 `retry_ambiguous_transport_errors` 配置，不扩大其默认许可。鉴权失败、非法请求、能力不足、上下文硬超限、完整性失败或取消不因本方案重复发送。用户取消、任务到期在等待中也应及时终止。恢复复用已有 request_id、持久回执和未决请求规则，不能因重启给同一未决请求再发三次；不重放有未知 Effect 的工具。

Provider 的 idle/read timeout、attempt deadline、逻辑请求 deadline、任务 deadline 和工具 timeout 必须在诊断中可区分。工具时限继续由 TASK-09 的执行策略负责，不从 LLM 的 1200 秒额度继承。任务到期不能以“相关测试通过”或 TODO 完成改写为成功。

**Tests / Done When**

- 扩展 `test_provider_gateway.py` 现有固定 60 秒/三次尝试用例，使用 fake clock/sleeper，测试两次失败后成功、三次均失败、永久错误不重试；不真实等待数分钟。
- 用确定性流验证持续到达的数据重置 idle 等待但不能绕过 attempt/请求总 deadline；180 秒之后仍有数据且未达新时限时不被旧默认截断。
- backoff 计入总时间；任务剩余不足、等待中取消、最终一次尝试也受剩余时间限制。短任务提前停止应给出准确瓶颈而不是笼统网络错误。
- 复用 `tests/integration/test_provider_transport.py::test_total_and_idle_timeouts_close_open_connections` 的本地服务测试，用缩短的测试时限验证连接关闭，不调用外部模型。
- 回执/用量入账一次；显式旧 binding 的短超时保持；未决恢复不重置重试次数或重复执行工具。

Depends on: TASK-01、TASK-07。

### TASK-09：扩展现有通用执行工具及沙箱策略

**Goal**

让 Agent 可以用已有工具运行自写复现脚本、带解释器选项的测试、其他测试框架和构建命令。

**Files / Symbols**

- `src/patchloop/tools/execute.py`：`RunCommandInput`、`RunCommandTool`；复用命令执行与日志捕获 helper。
- `src/patchloop/tools/base.py`、`gateway.py`：执行配置、`policy_descriptor()`、策略与回执。
- `src/patchloop/execution/policy.py`：`normalize_command()` 和规范化资源。
- `src/patchloop/domain.py`：冻结的 `command_execution_policy`。
- `src/patchloop/sandbox.py`：Docker 能力约束、挂载与 preflight。
- `src/patchloop/verification.py`、`workspace/ownership.py`：命令事实与工作区变化观察。
- `src/patchloop/evaluation/coding.py`、`cli.py`：工具注册。

**Changes**

新增 `command_execution_policy="sandboxed_argv_v1"`；旧任务及本地非隔离后端继续使用 `restricted_v1`。新主线 Docker 任务默认选择新策略，显式 restricted 配置仍可用；默认策略不新增 execute 授权。新通用配置必须经过已有 execute 权限、Policy/Approval 和 Docker preflight，不能因为工具名是 run_command 就自动获批。

首版继续使用 `command: list[str]`，工作目录固定仓库根目录，默认超时 60 秒、最大 300 秒，正文限额复用现有有界输出。支持如：

```text
["python", "repro_case.py"]
["python", "-bb", "-m", "pytest", "tests/test_target.py", "-q"]
["python", "-c", "import package; print(package.__version__)"]
["tox", "-e", "py"]
["npm", "test", "--", "--runInBand"]
["make", "test"]
```

argv 直接交给 sandbox，不拼接宿主 shell 字符串。允许 inline interpreter 的前提是它运行在同样的隔离边界中。首版不额外提供字符串命令接口、交互式 PTY、后台服务和 `write_stdin` 工具；显式传入 shell 的 argv 也只能在同一沙箱和审批范围内执行，不获得额外权限。需要复杂复现时优先用现有写文件工具创建脚本再运行。镜像缺少命令或依赖时返回真实错误，不自动开放网络或安装宿主依赖。

`RunCommandTool` 覆盖其策略描述：新模式按完整规范 argv、workspace、执行配置和镜像身份形成 EXECUTE 资源与审批指纹，不再走旧的“禁止 python -c/npm 等名称”规则。旧模式的 `normalize_command()` 行为保持；新模式不靠扫描 `;`、`|` 来判断 argv 内容是否安全。不得将一次泛化执行审批错误缩小成“只会访问 argv 中列出的文件”。

**沙箱前置条件属于该 Task，不可只删白名单：**

- 复用 Docker 的 network=none、资源限制、只读容器根目录、受限用户、子进程清理和执行身份验证；不向容器传入 Provider 密钥、代理凭据或 Docker socket。
- 交付审查修复（2026-10-16）：`prepare_general_execution()` 原来只比较 UID 文本是否为 `"0"`，`user="00:1000"` 会通过非 root 预检查。对已校验格式的 UID 转成整数后检查，数值为 0 的所有写法均拒绝，必须在解析镜像和启动 workload 前失败。保留非零 UID（包括前导零写法）、无网络及既有隔离要求；补充参数化预检查回归，真实 Docker 隔离验收仍单独保留。
- 当前 Docker 会挂载整个 repository，不能据此声称 `.env`、`.git`、`.patchloop` 已受工具层路径规则保护。新模式须在 workload 启动前，对工作区内既有的凭据路径和控制目录使用 Docker 原生只读遮罩挂载；保护集合复用现有 `ResourceSelector`/`normalize_path` 规则，并包含嵌套位置。空占位文件/目录存放在宿主管理目录，不能覆盖原文件。
- `.git` 使用不可写且不可读取原内容的遮罩，避免命令修改 Git 控制状态或读取配置中的凭据；差异检查继续走现有 `get_diff` 和受控 Workspace/Git 服务。依赖 Git 元数据的构建命令在该模式下可能不可用，应报告限制，不额外挂入真实 gitdir。
- preflight 不跟随工作区外链接；对保护文件的硬链接/符号链接别名、无法可靠建立遮罩的文件系统布局，拒绝通用执行并给出结构化原因。实际任务数据库、回执和 lease 文件必须位于可写工作区之外或既有受保护目录内，且从容器不可访问。不能通过清理、删除用户文件来满足前置条件。
- 该模式授予仓库普通文件的执行写权限，因此可能改动测试或生成文件。沿用 Effect 不确定执行语义；成功退出不能证明没有写入。命令后刷新已有工作区观察，复用 ownership 规则，无法归属的改动保持 unknown/mixed，不伪造编辑工具的逐文件事务。

`run_tests` 保留为 pytest/unittest 的便捷入口；其他检查走 `run_command`。`verification.py` 不再把所有 run_command 固定当作 diagnostic：可明确识别的 pytest/unittest argv 复用 test/collection/probe 分类，其他命令保守记为 diagnostic/unknown。退出 0 只代表命令成功，不能由工具名、输出中的“passed”或模型声明推导断言有效。

每次泛化命令可能改变工作区，旧验证证据至少进入需要重检/状态未知；若已有可靠观察证明未变，可保留原 freshness。命令超时、取消或恢复后效果不确定时，禁止自动重放。

在 `_coding_tools()` 中按冻结执行策略注册 RunCommandTool。benchmark 的公开检查、官方评分命令、隐藏测试安装仍留在评测控制侧；通用执行不能访问评分补丁、答案文件或宿主归档目录。

**Tests / Done When**

- `tests/unit/test_tools.py`：允许上述复现/测试 argv；本地后端、无授权及旧模式仍拒绝泛化执行；覆盖非零、超时和截断。
- `tests/unit/test_policy_engine.py`、`test_policy_config.py`：新旧规范化隔离、精确 argv 审批、配置或工作区变化导致审批失效。
- `tests/unit/test_sandbox.py`：新增遮罩与能力 preflight 的参数/失败分支；不能只验证 Docker 命令包含一个字符串。
- 在现有验收入口增加可单独选择的真实 Docker 用例：复现脚本可运行，容器不能读取宿主哨兵密钥或改写控制文件，子进程被清理，普通工作区修改可被观察。真实 Docker 未执行时明确标为待验收，不能用 fake sandbox 宣称隔离已验证。
- `tests/unit/test_verification.py`、`tests/integration/test_verification_runtime.py`：通用命令成功不等于任务完成；命令写入后旧测试证据失效；unknown Effect 恢复不重放。

### TASK-10：收窄工具提示，并贯通配置与诊断

**Goal**

消除过宽的停止验证暗示，并使下一次实验能够解释每次压缩与执行失败。

**Files / Symbols**

- `src/patchloop/tools/execute.py`：`RunTestsTool.description`、`RunCommandTool.description`。
- `src/patchloop/context/layered_workflow.py`、`harness_compaction.py`：触发和发布诊断。
- `src/patchloop/execution/reporting.py`、`cli.py`：配置摘要与报告。
- `benchmarks/run_swebench.py`、`tests/unit/test_swebench.py`：参数冻结与归档。

**Changes**

将原来的 `After a relevant test command passes, do not repeat it or invent speculative checks.` 替换为：

> Once relevant checks pass, avoid rerunning unchanged checks without a concrete reason. New edits, failures, uncovered requirements, or specific unresolved risks justify targeted additional checks. A successful command is evidence about that command, not proof that the task is complete.

`run_tests` 的能力说明继续如实说明支持范围；当 RunCommandTool 可用时补充复现脚本、其他 runner、解释器选项和构建检查的入口。没有注册通用执行工具的旧任务不能收到不存在的工具建议。此修改与仓库“已通过且未受影响的测试不重跑”一致，不要求模型在任务完成后继续漫无目的探索。

新 trace 至少记录以下诊断，使用现有事件/报告通道，不另建分析数据库：

- `context.trigger`：C/P/G/S/M/W、raw input、soft pressure、计量来源、触发线、硬/软原因、当前 epoch、来源 request_id。
- 压缩完成：before/after 完整请求长度、summary units、所选档及是否超档、由候选空间导出的实际硬上限、保留尾部/不可省略内容长度、到软触发线的余量、是否达到恢复目标。超过 64k 仍正常发布时不得计作容量失败。
- 分别累计软触发、硬触发、成功压缩、生成截断、结构/容量拒绝、最小工具 envelope 超限、必要 suffix 超限、同一失败身份避免的重复请求；回执恢复不重复计数。
- 工具展示：完整已捕获长度、模型可见正文及 envelope 长度、截断和引用可用性。
- 缓存：本地 prefix/epoch 诊断与 Provider 实际 reported cache usage 分开统计；未报告记 unknown。
- 预算：单次 C/模型 M/客户端生成上限/请求用途/实际 G 及其来源，与累计 input/output/cost 的 enabled、limit、accounted、pending、remaining 分栏列出；`None` 显示 disabled，不能显示为 0 或无穷大 token。记录因哪一维预算停止及是否有未知 usage。
- 超时：任务剩余、逻辑请求总时限、当前 attempt 剩余、idle、重试次数和下一次等待；终止时区分 task/request/attempt/idle/tool，保留取消与未知执行效果。

CLI 和 benchmark 配置归档必须包含新预算策略、有效五档/实际档位、工具展示及命令执行版本，并分开列出官方模型容量、输出能力上限、普通/压缩配置 G 和实际 G；如使用代理别名或较低限额，记录映射与限额来源。归档还须包含 nullable 累计预算和 TASK-08 的完整 transport 配置，不能只写“128k/64k”。现有 `harness_summary_mid_units=1024` 的历史实验不能被误标为 64k 配置；新运行应显式选择 `wide_64k`。Jedi、TODO 核验、失败请求 60 秒间隔重试两次等已生效配置保持。

启动说明列出三类可正常发生的停止：单条必需信息放不下、累计预算耗尽、时间/步数耗尽。它们与模型答错或摘要语义质量分别记录。对输入上限变大但仍显式采用小累计预算/短任务时限的配置展示实际限制，不静默替用户提升，也不承诺本方案消除所有停止情形。

检查配置入口并补充准确的运行说明，但不在本任务启动服务器或真实模型。当前工作区中 `benchmarks/run_swebench.py`、`tests/unit/test_swebench.py` 已有未提交修改，实施时先查看差异，在原修改之上合并，禁止覆盖。

**Tests / Done When**

- 用现有 CLI/runner 解析测试验证新默认与显式覆盖；配置归档可区分旧实验和新策略。
- 工具规格包含新的验证语义，且不再有原来的无条件停止暗示；不以测试整段提示词逐字匹配作为唯一验收。
- 确定性两轮轨迹能显示 raw/pressure 差异、epoch 变化、选档超限正常发布及准确计数。
- 一份脱敏宽窗口配置包含 C=128000、G=65536、最高软档=64000、候选导出的发布硬空间、累计 token disabled、独立费用设置、idle=300、attempt=1200、request=3720、retry=2/60 秒；任务时长另列，覆盖短任务瓶颈提示。

Depends on: TASK-01～TASK-09。

## 4. Execution Order

```text
TASK-01 → TASK-02 → TASK-04 → TASK-05
TASK-03：工具展示可独立实施
TASK-03 + TASK-05 → TASK-06：超大交互与停止边界
TASK-01 → TASK-07 → TASK-08：累计预算与超时
TASK-09：独立执行能力链，完成沙箱验收后才启用通用执行
以上完成 → TASK-10 → 定向集成验收
```

不要求为了减少压缩次数，一次重写 context、prompt cache 或 persistence。已有独立服务和事务边界继续使用。

## 5. Final Verification

按修改范围执行以下测试入口；每个受影响文件/用例在最终相关修改后通过即可，不要求在每个 Task 和最终阶段重复整组执行。已有相同契约用例优先扩展，避免再写一套平行测试。

```powershell
uv run --frozen pytest tests/unit/test_context_window_policy.py tests/unit/test_domain.py tests/unit/test_provider_contracts.py tests/unit/test_provider_config.py tests/unit/test_layered_harness_compaction.py tests/unit/test_context_pressure.py

uv run --frozen pytest tests/unit/test_context_presentation.py tests/integration/test_context_history.py tests/integration/test_layered_harness_runtime.py

uv run --frozen pytest tests/unit/test_execution_services.py tests/unit/test_provider_gateway.py tests/integration/test_runtime.py::test_runtime_enforces_model_budgets tests/integration/test_provider_transport.py::test_total_and_idle_timeouts_close_open_connections

uv run --frozen pytest tests/unit/test_tools.py tests/unit/test_policy_engine.py tests/unit/test_policy_config.py tests/unit/test_sandbox.py tests/unit/test_verification.py tests/integration/test_verification_runtime.py

uv run --frozen pytest tests/unit/test_swebench.py
```

其中 `test_context_pressure.py` 是本方案要求新增的聚焦测试文件。CLI 的对应新增用例按实际入口单独选择；真实 Docker 验收从现有 `tests/acceptance/run_real_sandbox_matrix.py` 扩展选择器后按新增 case 执行，不重复已通过且未受影响的完整矩阵。无 Docker 环境时该项留待受支持环境执行，其余开发不阻塞。

额外增加一个 FakeProvider 定向集成场景：构造包含多批工具输出、一次软选档、checkpoint 恢复和一次自写复现脚本的任务。要求：普通轮次只追加；触发和实际发送使用同一冻结预算；超出所选软档但硬容量允许时只发布一次；恢复不重发已完成调用；TODO 完成后仍能继续验证；所有工具调用有对应结果。

新增边界分别在上述相关测试中覆盖，不再组合成完整 benchmark：生成截断不发布、超过 64k 软档但完整候选可发布、必要 suffix 放不下时零次压缩调用、同一失败身份恢复不重复压缩、累计 token 关闭而费用/时间仍生效、有限预算缩小实际 G、三次尝试与两次等待共用 deadline。保持冻结请求和持久回执的身份契约；若修改了共享序列化或 fingerprint，补现有持久化 round-trip 的直接受影响用例。

压缩次数改进使用相同的确定性消息序列比较旧配置和新配置，记录次数及触发点，不把真实模型是否答对作为该测试断言。语义质量、真实缓存收益和 benchmark 正确率另行评估。

最终交付记录应列出已实现 Task、定向测试结果、真实 Docker 是否完成、按官方上限填写的 Provider 能力及任何明确的代理覆盖，并给出一份脱敏的新配置示例。未确认的代理别名单独标记，不把已确认官方型号的容量继续列为待定。只修改文档时不运行代码回归；开发完成后不自动启动 benchmark。

## 6. Blockers 与外部前提

- **方案实现无待决架构阻塞。** 128k 工作预算、64k 最高软档、65,536 默认生成额度、候选空间硬准入、超大单轮停止边界、可关闭累计 token 限额、分层超时和 60% 恢复目标已确定。较大 G 不保证生成完成；达到明确预算或不可省略信息超限仍可以停止，不以“永不阻塞”为验收目标。
- **模型容量配置已确定：** 已确认型号按 TASK-01 的官方上限建立新 binding，不沿用归档中的 M=128000。只对未确认的代理别名映射保留待核实项；若代理有明确较低限额，则记录并应用该限额。
- **通用执行启用前提：** 新增 Docker 隔离用例通过。只完成白名单修改或 mock 回归，不算 TASK-09 完成。
