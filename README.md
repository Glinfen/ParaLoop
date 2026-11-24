# PatchLoop

PatchLoop 是一个运行在本地代码仓库中的命令行 Coding Agent。你可以用自然语言描述开发任务，
让它检索代码、制定计划、修改文件、运行测试，并根据执行结果继续修复，最终得到可审查的 diff、
执行报告和完整轨迹。

项目回顾与设计取舍见[重点工程决策记录](docs/ENGINEERING_DECISION_LOG.md)，包含问题背景、决策理由、验证结果及后续更新约定。

PatchLoop 默认以只读权限启动。文件写入和命令执行必须显式授权，命令可在受限 Docker 容器中
运行；任务状态、检查点、记忆和事件保存在目标仓库的 `.patchloop/` 目录中，进程中断后可以继续。

## 在同一仓库从多个会话提交任务

一个任务还在改代码时，可以另开终端提交下一个任务。每次 `session launch` 都会创建独立会话并立即返回 `session_id`。每个项目默认最多同时开发 **8 个任务**。名额用满后，新任务按提交顺序排队。每个开发任务都有独立的 Git worktree，用户工作目录里未提交的改动保留在原处。

**第一次使用**，在本功能分支的检出目录用 `python -m pip install -e .` 安装 PatchLoop，按下文准备沙箱和模型配置。进入已有提交的目标仓库，登记一条已经能通过的回归命令，再启动调度器。Git 需要支持 `merge-tree --write-tree`。下面以 Python 项目为例，`providers.toml` 和 `.env` 也可以使用绝对路径。

```bash
patchloop project init --provider-config providers.toml --env-file .env -- python -m pytest -q
patchloop project run --review
```

`init` 返回 `waiting_for_approval` 时，接着执行第二条命令。这个终端会显示操作、参数和工作区，由你逐项确认。看到 `Project ready` 后就可以发任务。调度器退出后，在同一仓库重新运行 `patchloop project run --review` 即可继续处理队列。

要调整并发数，可以在启动调度器时运行 `patchloop project run --review --max-workers 4`。这个正整数设置按项目保存，重启后沿用，可用 `patchloop project status` 的 `max_workers` 查看。冻结和集成各有一个独立名额，开发名额用满时也能继续验收、逐个发布已经就绪的任务。

**开发时**，在两个终端分别运行下面的一条命令。两个终端可以在同一目录，也可以在该仓库的不同 worktree。示例中的测试路径应换成目标项目已有的验收用例。省略 `--` 及后面的命令会沿用项目回归检查。

```bash
patchloop session launch "为导出命令增加 CSV 格式" -- python -m pytest -q tests/test_export.py
patchloop session launch "修复空结果分页" -- python -m pytest -q tests/test_pagination.py
```

**取交付结果时**，下面的命令会把包含这批任务的已验证提交保存为普通本地分支。之后可以用熟悉的 Git 工具审查、合并或提 PR。

```bash
patchloop project status
patchloop project result --branch delivery/batch-1
git show --stat delivery/batch-1
```

`result` 默认检查调用时队列中所有未取消的任务。要取其中一批，可以重复传 `--session SESSION_ID`。仍在处理时返回 `in_progress`，需要人工处理时返回 `needs_attention`，只有全部选定任务都已交付才会创建分支。已经存在的同名分支只有在指向同一提交时才能复用。脚本在提交任务前可自定 `--request-id`，网络中断后用同一标识和相同输入重试，会取回原会话。

提交按队列逐个集成。每个候选版本都基于最新已交付提交，重跑项目回归，以及本任务和此前已交付任务的验收检查。遇到文本冲突或可复现的联合检查失败时，调度器最多派发一次定向修复。修复仍未通过，上一版已验证提交继续可用，`project status` 给出失败原因。隔离和集成分别沿用 [Git worktree](https://git-scm.com/docs/git-worktree) 和 [GitHub 合并队列](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) 的做法。

要在开发期间收到提醒，新建项目时加 `--coordination intent_advisory_v1`。例如 A 提交时传 `--scope 'api:GET /reports=rename'`，B 传 `--scope 'api:GET /reports=extend'`。两者同时开发时，各自在下一次模型请求中看到这处潜在冲突，可以继续工作。工作者也可以在更新计划时声明范围。没有声明的任务照常运行。提醒默认关闭，已初始化项目沿用创建时的配置。

要验证组合行为，给后提交的任务传 `--joint-checks joint.json`。下面的文件把 B 和 A 的会话关联起来。脚本应已存在于提交 B 时的已接受版本中，并能用断言验证两项功能一起工作。

```json
[{"with_session": "<A 的 session_id>", "command": ["python", "checks/pagination_and_export.py"]}]
```

先就绪的一项仍可单独交付。两项改动首次出现在同一候选提交时开始执行联用检查，此后每个包含二者的候选提交都继承它。`project result` 的 `accepted_checks` 给出已接受提交的 SHA、检查命令和回执。`joint_status` 为 `not_registered` 表示用户尚未登记专项联用检查，`passed` 表示相应断言在该提交确实通过。用户通过 `session send` 补充的要求随产物冻结，返工时可以按任务和消息 ID 找回原话。[协调与交付细节](src/patchloop/project/COORDINATION_PLAN.md)

## 功能

- 自然语言驱动的“检索 → 规划 → 修改 → 测试 → 修复 → 汇报”执行闭环。
- Python AST 索引与混合代码检索，返回文件、行号、符号、片段和排序依据。
- 结构化计划、原子文件修改、受限命令执行、测试运行和 Git diff 检查。
- SQLite 持久化、步骤检查点、任务恢复，以及对已确认工具结果的安全回放。
- 默认使用有预算的任务内工作记录、情景记录和上下文摘要；layered 模式提供独立状态与任务笔记，旧语义记忆路径保留用于兼容恢复。
- Session、Task 与 Workspace 执行租约，防止多个执行者同时写入同一工作区。
- Docker 命令沙箱、权限策略、风险审批、路径边界检查和敏感信息脱敏。
- JSONL 事件轨迹、任务回放、指标统计、上下文诊断和机器可读评测。
- DeepSeek OpenAI-compatible Provider，支持 thinking、重试、Token 用量和成本统计。

## 环境要求

- Python 3.12 或更高版本。
- Git。
- DeepSeek API Key，或兼容端点的 API Key、Base URL 与模型 ID。
- Docker（推荐）：用于隔离测试和命令执行。不使用 Docker 时可以选择本地执行后端，但它不提供
  操作系统级隔离。

## 安装

从源码安装：

```bash
git clone https://github.com/Glinfen/patch-loop.git
cd patch-loop
python -m venv .venv
```

激活虚拟环境：

```bash
# Linux / macOS
source .venv/bin/activate
```

```powershell
# Windows PowerShell
.venv\Scripts\Activate.ps1
```

安装 PatchLoop：

```bash
python -m pip install --upgrade pip
python -m pip install .
patchloop --help
```

如果要使用默认 Docker 沙箱，先构建镜像：

```bash
docker build -f docker/sandbox.Dockerfile -t patchloop-sandbox:py313 .
```

## 代码结构与 AgentLoop

Agent 执行入口位于 `patchloop.agent_loop`，新代码使用：

```python
from patchloop.agent_loop import AgentRuntime
```

旧的 `from patchloop.runtime import AgentRuntime` 仍导出同一个类，`SYSTEM_PROMPT` 的旧导入也保留。
`AgentRuntime` 提供同步的 `run`、`resume` 和独立账本快照 `model_accounting`；返回的 Task 可能已完成，
也可能暂停、等待审批或需要恢复处理，调用方应检查任务状态。

| 源码位置 | 职责 |
| --- | --- |
| [agent_loop/runtime.py](src/patchloop/agent_loop/runtime.py) | 公共入口、覆盖初始化/恢复和整个循环的执行资源作用域 |
| [agent_loop/assembly.py](src/patchloop/agent_loop/assembly.py) | 构建、重建并连接现有服务 |
| [agent_loop/lifecycle.py](src/patchloop/agent_loop/lifecycle.py) | 初始化、恢复、输入替换及完成/失败/暂停/取消 |
| [agent_loop/loop.py](src/patchloop/agent_loop/loop.py) | 推进一个执行边界，协调阶段、步尾提交和错误处理 |
| [agent_loop/model_phase.py](src/patchloop/agent_loop/model_phase.py) | 准备上下文、请求或恢复模型响应、提交响应与工具 Effect |
| [agent_loop/tool_phase.py](src/patchloop/agent_loop/tool_phase.py) | 调用既有工具调度与执行服务，汇入工具结果 |
| [agent_loop/contracts.py](src/patchloop/agent_loop/contracts.py) | 阶段间传递的临时值；不新增持久化格式 |

`execution/`、`context/`、`providers/`、`tools/`、`persistence/` 继续负责执行服务、上下文算法、
模型协议、工具和存储。它们不反向依赖编排包；`AgentLoop.advance` 是包内接口。
这次重构保持现有 CLI、构造参数、任务配置和 checkpoint 格式。
详细契约见 [AgentLoop 架构说明](docs/AGENT_LOOP_ARCHITECTURE.md)，决策背景见
[ADR-021](docs/adr/ADR-021-agent-loop-package-boundary.md)，各专项状态见
[实施记录](docs/PHASE_3_IMPLEMENTATION_STATUS.md)。

## 开发验证

日常开发显式指定受影响的测试文件或用例：

```bash
uv run --frozen pytest -q tests/unit/test_context_builder.py
```

修改 AgentLoop 入口或编排边界时，按影响范围选择以下回归：

```bash
uv run --frozen pytest -q tests/unit/test_agent_loop_public_api.py tests/integration/test_agent_loop_lifecycle.py
uv run --frozen pytest -q tests/unit/test_runtime_module_boundaries.py tests/unit/test_runtime_module_contracts.py tests/unit/test_persistence_layout.py tests/unit/test_prompt_cache_dependencies.py
```

架构门禁递归检查整个 `agent_loop` 包。测试注入点及模型、工具恢复场景见
[开发与验证说明](docs/AGENT_LOOP_ARCHITECTURE.md#11-开发入口与测试维护)。
2026-11-11 的重构交付中，上述核心检查共 97 项通过；固定时钟下的 7 组新旧完整行为 trace 相等。
相关回归仍有 17 项已复现的基线失败，包含 7 项旧 golden 差异；详细命令、失败与未验证范围见
[交付记录](docs/PHASE_3_AGENT_LOOP_REFACTOR_PLAN.md#6-交付记录)，这些结果不代表全仓测试通过。

默认回归（包括 CI）排除标记为 `full_evaluation` 的完整评测。需要运行专项评测时：

```bash
uv run --frozen pytest -m full_evaluation
```

可在命令后追加文件或用例路径来缩小范围；即使显式指定完整评测用例，也需加上
`-m full_evaluation`。要运行包含完整评测的全部测试，使用
`uv run --frozen pytest -m "full_evaluation or not full_evaluation"`。

## 配置模型

最少只需设置 API Key：

```bash
export DEEPSEEK_API_KEY="your-api-key"
```

```powershell
$env:DEEPSEEK_API_KEY = Read-Host "DeepSeek API key" -MaskInput
```

也可以覆盖服务地址和模型：

| 环境变量 | 备用变量 | 用途 | 默认值 |
| --- | --- | --- | --- |
| `DEEPSEEK_API_KEY` | `LLM_API_KEY` | API 凭据 | 无 |
| `DEEPSEEK_BASE_URL` | `LLM_BASE_URL` | OpenAI-compatible API 地址 | `https://api.deepseek.com` |
| `DEEPSEEK_MODEL` | `LLM_MODEL_ID` | 模型名称 | `deepseek-flash` |

`run`、`resume` 和 Session 的 `start/resume` 只读取当前进程环境变量，不会自动信任目标仓库中的
`.env`。Provider 上下文、SQLite、轨迹和任务产物会对常见 API Key、Bearer Token、密码及敏感
字段进行脱敏。

### Provider profiles

本仓库的 [providers.toml](providers.toml) 提供默认 `local-openai` profile，使用标准
Chat Completions。启动时显式指定这一份配置和根目录 `.env`：

```powershell
# 仅解析配置，不发送模型请求，也不校验 API Key 是否有效。
.\.venv\Scripts\python.exe -m patchloop provider check local-openai --provider-config .\providers.toml --env-file .\.env

# 填好 OPENAI_API_KEY 后，在测试仓库运行。
.\.venv\Scripts\python.exe -m patchloop run "检查仓库" --repo D:\path\to\test-repo --provider-config .\providers.toml --env-file .\.env --prompt-cache-layout append_only
```

Profile 的 `base_url_env`、`model_env`、`reasoning_effort_env` 分别映射 `.env` 中的
`OPENAI_BASE_URL`、`OPENAI_MODEL`、`OPENAI_REASONING_EFFORT`。优先级为进程环境、显式
`.env`、profile 默认值；显式 `--model` 优先于环境变量。模型必须已有对应能力定义，
不能只改模型名就沿用其他模型的能力。密钥单独从 `credential_env` 指向的变量读取。
这些映射只在新任务创建时解析；恢复使用已保存的 binding。

本地 profile 的 128,000 上下文和 8,192 输出仍是代理侧保守声明；工具、标准 usage 和缓存统计已在先前真实试跑中验证。`providers.toml` 现锁定 OpenAI 2026-09-16 公布的 `gpt-5.6-luna` 输入、缓存读写和输出单价，不再使用历史零价预算口径。此文件需显式选择，不会自动加载被操作仓库里的配置或 `.env`。

内置 `deepseek` profile 继续支持上面的环境变量。通用 Chat Completions、OpenAI Responses 和
本地兼容服务使用 `~/.patchloop/providers.toml`，也可以通过 `--provider-config` 指定其他文件。
下面给出四种接入方式；`models.<id>` 下必须显式声明能力、生成参数和价格，免费本地模型也要写
零价，避免预算把“未知价格”误判为免费。

```toml
schema_version = 1
default_profile = "chat"

# 1. DeepSeek：可直接使用内置 profile，无需在此重复配置。

# 2. 标准 Chat Completions
[profiles.chat]
protocol = "chat_completions"
base_url = "https://chat.example.com/v1"
credential_env = "CHAT_API_KEY"
default_model = "chat-model"

[profiles.chat.models.chat-model.capabilities]
tools = true
multiple_tool_calls = true
streaming = true
context_window_tokens = 32768
max_output_tokens = 4096
usage_supported = true
cache_usage_supported = true

[profiles.chat.models.chat-model.generation]
max_output_tokens = 4096

[profiles.chat.models.chat-model.pricing]
version = "chat-2026-09"
input_per_million = 1.0
cached_input_per_million = 0.25
cache_write_input_per_million = 1.25
output_per_million = 4.0

# 3. Responses（其余 capabilities/generation/pricing 字段写法相同）
[profiles.responses]
protocol = "responses"
base_url = "https://responses.example.com/v1"
credential_env = "RESPONSES_API_KEY"
default_model = "responses-model"

[profiles.responses.models.responses-model.capabilities]
tools = true
multiple_tool_calls = true
streaming = true
reasoning_transport = "responses_items"
context_window_tokens = 128000
max_output_tokens = 8192
usage_supported = true
cache_usage_supported = true

[profiles.responses.models.responses-model.generation]
max_output_tokens = 8192
reasoning_enabled = true
reasoning_effort = "medium"

[profiles.responses.models.responses-model.pricing]
version = "responses-2026-09"
input_per_million = 2.0
cached_input_per_million = 0.5
output_per_million = 8.0

# 4. 无凭据的 loopback 本地服务（显式零价）
[profiles.local]
protocol = "chat_completions"
base_url = "http://127.0.0.1:8000/v1"
auth = "none"
default_model = "local-model"

[profiles.local.models.local-model.capabilities]
tools = true
multiple_tool_calls = true
streaming = true
context_window_tokens = 32768
max_output_tokens = 4096
usage_supported = true

[profiles.local.models.local-model.generation]
max_output_tokens = 4096

[profiles.local.models.local-model.pricing]
version = "local-zero-v1"
input_per_million = 0
output_per_million = 0
```

先进行本地检查；只有显式增加 `--connect` 才会发出一个最小请求：

```bash
patchloop provider list --provider-config /path/to/providers.toml
patchloop provider show local --provider-config /path/to/providers.toml
patchloop provider check local --provider-config /path/to/providers.toml
patchloop provider check local --provider-config /path/to/providers.toml --connect
```

新 Task 可使用 `--provider`、`--model` 和 `--provider-config` 选择配置。Task 创建后 binding 固定，
`resume` 不允许切换 profile、模型、协议或端点；旧的无 binding Task 只能显式使用
`--legacy-provider` 完成一次性绑定。每个网络 attempt 在发送前按未缓存价格保守预留预算，已送达但
用量未知时预留不会释放。机器输出默认或 `--json` 为单个对象；流式消费者使用
`--events-jsonl`，终端查看可使用 `--human`，三者不能组合。

### Provider 验收

PGW 的离线验收通过真实 loopback HTTP 同时运行 Chat Completions 与 Responses，并对恢复、取消、
审批和 lease 场景各保留 3 次结果：

```bash
python -m patchloop.evaluation.provider \
  --manifest tests/fixtures/providers/acceptance.json \
  --output benchmarks/results/provider_gateway_acceptance.json
```

真实验收必须先在环境中显式提供 `.env.example` 所列的 `PGW_DEEPSEEK_*`、`PGW_OPENAI_*` 或
`PGW_LOCAL_*` 锁定值，再增加 `--real` 并使用独立输出文件。Runner 不会下载模型、启动本地服务，
也不会把缺凭据、缺服务或 pytest skip 计为通过；这些结果会保留为 `unverified`。API Key 只经环境
传给对应子进程，不写入报告。

## Prompt 前缀稳定性（PPS）

`run` 和 `session start` 都支持 `--prompt-cache-layout legacy|stable|append_only`。
2026-10-15 起，CLI、Session 自然语言新建和默认 coding evaluation 使用 `append_only + layered_v1 + compression_policy=harness_v1`：Layered 管理 TODO、执行事实和笔记，Harness 单独负责摘要压缩。程序新建入口为 `TaskExecutionConfig.for_new_task()`；直接构造配置或恢复历史 JSON 保留兼容默认。显式选择 `legacy` 或 `stable` 时，优化版本仍默认使用 `baseline_v1`；`--append-only-optimization harness_v1` 可选择旧 harness baseline。
此前修订 `a21862e` 的 L2 十二项任务完成，其余检查通过，warm 命中率为 69.17%，比 70% 门槛低 0.83 个百分点。本次默认切换是项目决策，不代表正式收益门禁全部通过；70% 检查及原始报告保留，后续继续提高缓存命中率并验证真实任务的 token 与费用收益，70% 不是最终优化目标。
已有任务恢复沿用保存的布局、优化版本和压缩策略；旧记录缺失新字段时使用兼容默认，不套用新建工厂或迁移已发送上下文。
`append_only` 在同一 epoch 内保持已发送消息及工具顺序，新输入和记忆增量只追加到末尾；
预算压缩会显式创建新 epoch，保留固定根前缀和最新摘要。

新组合 `compression_policy=harness_v1` 的整理过程：

1. 工具结果首次进入消息列表时沿用已有首尾裁剪与脱敏，默认正文上限 8000 字符；已发送历史不在每轮重新裁剪。
2. 输入超过普通请求可用预算的 80% 时尝试生成 checkpoint。普通预算已扣除压缩指令空间，发送前仍检查模型容量、输出预留和安全余量；不是模型标称容量的固定 80%。
3. 向同一 Provider 发送原已提交前缀及工具声明，末尾追加简短摘要请求。直接生成，不选档、不要求逐条证据编号，也不要求模型精确计数。沿用七字段 JSON 契约，要求跟随用户语言。
4. 本地摘要发布上限为普通预算的 25%，最高 8192 个估算单位，并受候选剩余空间限制。API 生成额度沿用普通单次调用额度，由 Provider 配置和剩余任务预算约束，不用摘要单位硬限推理／输出额度。
5. 新上下文依次保留根指令、已消费用户原文、摘要、最近完整消息组、尚未发送后缀和程序状态。相同文字的不同用户输入按历史引用分别保留。Layered 重建当前 TODO、验证状态及笔记，不创建旧 MemoryManager。近期原文最多使用普通预算的 16%，不拆 assistant/tool 配对；单组超过额度时不保留该组，也不把孤立的工具响应塞入新上下文。摘要请求仍携带完整原历史。
6. 仅在响应完整、摘要有效、新上下文实际变短且仍能发送时提交新 epoch。失败保留旧历史；尚可发送时继续，硬上限时暂停。同一失败来源不重复提交，软触发沿用三步退避，不新增多轮修复对话。恢复沿用持久化请求身份和既有响应，避免重复计费或工具执行。

参考本地 `deepseek-harness/packages/compaction/compaction-basic/src/config.ts`、`region.ts`、`summarizer.ts`，以及 `compaction-tool-result-pruner/src/config.ts`。这里复用其机制并适配已有 Python Runtime／Coordinator，未引入 TypeScript 服务或复制其实现。与参考实现的区别包括：裁剪只发生在新工具观察入场时；保留预算是硬上限；摘要使用现有 JSON 契约；容量采用 PatchLoop 自身估算与准入检查。该 baseline 的压缩、恢复和旧版本兼容性用离线测试验证，尚不宣称真实模型质量或缓存收益。

`--compression-policy` 独立选择压缩策略。显式 `--append-only-optimization layered_v1 --compression-policy harness_v1` 等于新组合；只显式指定 `layered_v1` 时保留其旧 `legacy_v1` 压缩策略。旧 `append_only_optimization=harness_v1` 及已命名实验保持原配置。新组合不接受 tiered、separated 或 uncompressed 参数混用。

新建工厂同时启用 `todo_policy=adaptive_v1` 和 `task_notes_policy=on_demand_v1`。单文件修改及其测试可跳过计划，多文件修改仍要求计划；局部参数、路径、匹配错误可直接纠正，验证失败仍要求重规划。权限、审批、Effect 和完成判定沿用原流程。笔记按需写入，类型可省略；正文不重复发布，压缩后只恢复少量短笔记，其余经 `read_history` 的 `notes:current` 索引和 `note:ID:revision` 引用读取。展示值 `source_referenced` 表示有来源引用，不表示语义已验证；旧存储枚举及引用保持可读。详见[开发与验收记录](docs/PHASE_3_LAYERED_HARNESS_DECOUPLING_PLAN.md)。

可显式启用第二种策略：同一次响应中先声明五档之一，再生成摘要。`run` 和 `session start` 增加 `--harness-summary-mid-units`，输入事先用 harness_v1 校准的摘要发布长度，例如：

```bash
patchloop run "检查仓库" --repo /path/to/repo --harness-summary-mid-units 1024
patchloop session --repo /path/to/repo start SESSION_ID "检查仓库" --harness-summary-mid-units 1024
```

对应冻结配置为 `TaskExecutionConfig.harness_summary_mid_units`，适用于新组合及旧 harness baseline。未设置时仍直接摘要；设置后使用 mid 的 0.5、0.75、1、1.25、1.5 倍作为 low、mid_low、mid、mid_high、high，向上取整。mid 是本地估算单位，不是 API 输出 token；Runtime 不为校准额外调用模型，也不会在任务中自动调整 mid。

五档全部是软目标：无论超出所选档位多少，都不因此重试。移除选档外包装后，摘要必须通过上面的同一套 harness 硬校验；硬约束失败时仍保留旧历史并按既有规则继续或暂停，不承诺必定发布。新增提示预留实际长度，所以两种策略采用相同预算规则，但实际可用空间可能略有不同。新组合的 `context.layered_harness.completed`（旧 baseline 的 `cache.epoch.rolled_over.soft_tier`）记录所选档位、容量、实际发布长度、超出量及硬上限。软目标按含发布封装的长度观测；既有摘要正文硬上限按规范化 JSON 消息估算，重建窗口检查另外覆盖完整封装。此接入已做离线回归，后续 benchmark 再比较收益。

旧 harness baseline 新任务的记忆策略为 `task_local_v1`：保留有预算的工作记录、任务内 episode 和原始审计，不再自动从工具输出抽取语义事实、提升验证/计划为语义记忆或回灌失效旧值清单。策略持久化在 `memory_manager.memory_policy`；旧 checkpoint 缺少该字段时仍按 `legacy_v1` 恢复，不迁移其已发送上下文。显式 baseline/balanced 保持旧记忆路径，layered 原本就不创建该管理器。此处的工作记录仍是旧发布协议下的有界任务记录，不等同于 layered 状态栏。设计、兼容边界和验证见 [任务内记忆简化方案](docs/PHASE_3_TASK_LOCAL_MEMORY_SIMPLIFICATION_PLAN.md)。

长度预算分离使用显式 `context_budget_policy="separated_v2"`，只允许
`append_only + layered_v1 + tiered_summary_v1`，并搭配
`tiers-1024-2048-4096-evidence-window-v2` 配置。旧任务缺省仍为 `legacy_v1`。
v2 中 `max_context_tokens` 是触发线 C，普通输入上限 B 为 C 加四分之一增长余量；
压缩输入上限 W 另加对话与指令预留，发布后完整输入目标 L 为 C 减增长余量。
普通、选档和摘要请求继承冻结 client 的 G，摘要档位仍为 1,024/2,048/4,096 本地发布单位。
`task show` 同时展示冻结配置对应的 C/B/W/G 等预算。

新实验配置的目标 G 为 65,536。可用以下命令只准备待验收配置：

```powershell
uv run --frozen python -m benchmarks.prepare_post_stability_experiment --revision context-budget-window-v2 --profile tiers-1024-2048-4096-evidence-window-v2
```

准备器检查实际 binding 声明；不足时写入阻塞报告并失败，不降低 G 或更改能力声明。
当前 `providers.toml` 声明的最大输出仍为 8,192，因此该配置尚不能启用；即使能力校验通过，
也只生成 `pending-configuration.json`，真实端点验收和实验调用仍需另行明确授权。

P3-02 的分层上下文策略现用于产品默认新任务，也可显式选择其旧压缩组合。它提供 TODO 修订、任务笔记、按引用读取历史及有界状态发布；需要 SQLite 持久化与 `append_only` 布局。五项展示开关默认开启，可通过 `--context-features` 的 JSON 对象分别设置 `message_timestamps`、`tool_call_counter`、`todo_reminders`、`detailed_errors`、`execution_environment`。已保存任务的配置在恢复时保持不变。实现和离线验证见[交付记录](docs/PHASE_3_CONTEXT_BUILDER_DELIVERY.md)。

```bash
patchloop run "检查仓库" --repo /path/to/repo --prompt-cache-layout append_only
patchloop session --repo /path/to/repo start SESSION_ID "检查仓库" --prompt-cache-layout append_only

# 显式选择 P3-02 分层策略及旧压缩行为。
patchloop run "检查仓库" --repo /path/to/repo --prompt-cache-layout append_only --append-only-optimization layered_v1

# 回退通过新建任务选择 legacy；已有任务 resume 使用保存的布局与 Provider 配置。
patchloop run "检查仓库" --repo /path/to/repo --prompt-cache-layout legacy
```

离线验收走实际 Runtime、MemoryManager、ToolGateway 和 checkpoint 恢复，不产生付费调用：

```bash
patchloop benchmark-cache --suite prefix-runtime --output benchmarks/results/pps_prefix_runtime.json
patchloop validate-cache-gates --profile pps --report benchmarks/results/pps_prefix_runtime.json \
  --output benchmarks/results/pps_prefix_acceptance.json
```

第二条命令在真实证据缺失时输出 `unverified` 检查项并返回退出码 1。`--allow-simulated`
不会绕过 PPS 的真实用量和费用门禁。已生成的报告见
[Runtime 结构报告](benchmarks/results/pps_prefix_runtime.json) 和
[PPS 验收报告](benchmarks/results/pps_prefix_acceptance.json)。

append_only 优化的分层门禁为：L0 是 Fake/loopback 固定动作开销与恢复检查；L1 是两场景各一对的有限真实验收；L2 是同一修订下两场景各三对的 PPS 正式配对；L3 才是第二阶段至少 5 个仓库、30 个任务、每项至少 3 次的端到端验收。L0 只授权进入 L1，不等于真实收益、费用或默认发布已经通过。

当前 `gpt-5.6-luna` profile 使用 2026-09-16 核对的 OpenAI 公布价格：普通输入 `$0.20/百万 token`、缓存读取 `$0.02/百万`、缓存写入 `$0.25/百万`、输出 `$1.20/百万`。价格版本、Provider 配置摘要和最终 Task binding 会进入试跑证据。配置了缓存写入价格后，如果 Provider 没有返回 `cache_write_tokens` 等完整用量，费用保持 unknown，runner 会停止扩量。L1 的单次上下文限制为 24K，低于官方 272K 长上下文加价阈值。

每次源码变更后先重新生成 L0 产物。下面的 runner 命令故意不带 `--execute-real`，只复验报告、源码、fixture、证据文件和预算；它不会读取 `.env`、创建任务或发出模型请求：

```powershell
.venv\Scripts\python.exe -m patchloop benchmark-cache --suite append-only-overhead --output benchmarks/results/aop_overhead_runtime.json
.venv\Scripts\python.exe -m patchloop validate-cache-gates --profile aop --report benchmarks/results/aop_overhead_runtime.json --output benchmarks/results/aop_readiness.json
.venv\Scripts\python.exe benchmarks/run_pps_server.py --work-root .patchloop/pps-l1-preflight --env-file .env --readiness-report benchmarks/results/aop_readiness.json --provider local-openai --model gpt-5.6-luna --repeats 1 --max-batch-input-tokens 1600000 --max-batch-output-tokens 320000 --max-batch-cost-usd 1.2 --task-max-cost-usd 0.3
```

预检输出必须为 `status=preflight_only`、`model_requests=0`。归档实现提交和这两份 L0 产物后，后续获准的 L1 执行轮复用同一命令及全新 `--work-root`，并显式增加 `--execute-real`；可用 `--provider`、`--model` 锁定配置。runner 为每项任务分配批次剩余预算，任何中断、未知 usage、预算不足、任务/隐藏测试失败都会保存 `manifest.json` 的 `partial_reason` 并停止新任务。`--inject-inflight-cancel` 仅用于独立取消故障批次，不得混入成本样本。

暂停任务由 runner 在无在途 Provider attempt 的边界持久化并自动恢复。若进程意外退出，先检查 partial 证据，不要在原目录直接扩量：

```powershell
Get-Content .patchloop/pps-l1-*/manifest.json
$trialRepo = "D:\path\to\pps-l1-batch\contract-migration-1-append_only\workspace"
$sessionId = "session-id-from-manifest"
.venv\Scripts\python.exe -m patchloop session --repo $trialRepo --json resume $sessionId
```

恢复仅用于收敛已存在的持久化任务。未知用量或取消故障不能通过补跑覆盖；应保留原目录，重新生成 readiness，并在明确批准后用新目录启动新批次。

L1 通过后，配置好 Provider，在新的独立工作目录将 `--repeats` 调为 `3`，对同样的两类任务各执行三次 legacy/append_only 配对实验，
按配对交错运行，并锁定模型、端点、工具、输入预算及价格版本。每轮任务必须设置费用预算；
缓存是服务端 best-effort，交错运行也不能保证严格冷缓存隔离。把真实任务的 JSONL 路径写入 manifest：

```json
{
  "runs": [
    {
      "trace": "traces/contract-legacy-1.jsonl",
      "variant": "current_layout",
      "repeat": 1,
      "batch_id": "pps-batch-1",
      "task_case": "contract-migration",
      "pair_id": "contract-1"
    },
    {
      "trace": "traces/contract-append-1.jsonl",
      "variant": "append_only",
      "repeat": 1,
      "batch_id": "pps-batch-1",
      "task_case": "contract-migration",
      "pair_id": "contract-1"
    }
  ]
}
```

上例仅展示一对；实际需要补齐两个 task_case 各三对。路径相对于 manifest，单个 trace 包含多个
任务时还需提供 `task_id`。Collector 按 `request_id` 关联普通请求、压缩和 usage，按 attempt ID
去重；开始但没有明确结束的 attempt 保持未知费用。导入及评估命令如下：

```bash
patchloop benchmark-cache --mode provider --suite prefix-runtime --trace-manifest pps-traces.json \
  --output benchmarks/results/pps_provider_pairs.json
patchloop validate-cache-gates --profile pps --report benchmarks/results/pps_provider_pairs.json \
  --local-report benchmarks/results/pps_prefix_runtime.json --quality pps-quality.json \
  --enable-append-only --output benchmarks/results/pps_prefix_acceptance.json
```

`pps-quality.json` 使用 `MemoryQualityEvidence` 字段，记录实际 public/hidden 测试计数、
`verified_task_cases`、成功率与关键事实/约束召回的 candidate/baseline 对照、越界修改、秘密泄漏、
失效事实使用、`approval_bypasses` 和 `fault_matrix_passed`。未知项保留 `null`，不能用缓存结果代替。
报告中的 rollout 选择只是门禁结果，不会修改已保存任务或自动改写程序默认值。

`normalized_messages_v1` 指标证明本地消息结构前缀；`common_prefix_estimated_tokens` 和旧 JSON LCP
都是估算。真实命中率仅使用 Provider 报告的 hit/miss，按 token 加权；成本含压缩和 attempt，
未知费用会阻止费用验收。旧 checkpoint 缺消息摘要向量时指标不可用；旧任务缺布局字段时仍按
legacy 恢复。新 append_only 数据不保证能被旧版本程序继续执行。

## 快速开始

先准备一个独立 Git 仓库。不要把第一次试运行指向 PatchLoop 自身或包含重要未提交改动的目录：

```bash
mkdir -p /tmp/patchloop-demo
cd /tmp/patchloop-demo
git init
printf '# Demo\n' > README.md
git add README.md
git commit -m "initial state"
```

以下命令中的 `/path/to/repository` 均替换为这个独立仓库的绝对路径。

### 1. 创建并启动 Session

创建 Session；输出中的 `session_id` 用于后续命令：

```bash
patchloop session --repo /path/to/repository create
```

启动任务。只有 `start` 和 `resume` 会获取 Execution 并调用模型：

```bash
patchloop session --repo /path/to/repository start <session-id> \
  "修复分页边界错误并补充回归测试" \
  --allow-write \
  --allow-execute \
  --sandbox docker
```

默认权限仍然只有读取：

- `--allow-write` 允许 PatchLoop 创建和修改仓库文件。
- `--allow-execute` 允许 PatchLoop 运行受限命令和测试。
- `--sandbox docker` 使用无网络、受资源限制的 Docker 沙箱。
- `--sandbox local` 直接在主机运行命令，仅适合受信任的仓库和环境。

`create` 和 `enter` 不会自行执行未知动作。任务数据库、检查点、事件轨迹与报告保存在目标仓库的
`.patchloop/` 中。

### 2. 从第二终端补充约束或控制执行

`start` 正在运行时，可以从另一个终端读取状态并追加约束：

```bash
patchloop session --repo /path/to/repository show <session-id>
patchloop session --repo /path/to/repository send <session-id> \
  "不要修改公共 API；先补充边界回归测试" \
  --client-submission-id constraint-001
```

`client-submission-id` 可用于安全重试提交；相同 ID 和内容不会生成重复 Turn。暂停和最终取消也可
从第二终端提交：

```bash
patchloop session --repo /path/to/repository pause <session-id>
patchloop session --repo /path/to/repository cancel <session-id>
```

执行中的 Ctrl+C 会提交 pause 并显示清理状态；退出 `session enter` 只离开交互界面，不会取消任务。

### 3. 明确审批并继续

写入或执行动作需要持久化的一次性 Approval。缺少授权时，`start` 或 `resume` 返回
`waiting_for_approval`、Approval ID 和退出码 10，后端动作不会执行：

```bash
patchloop approval --repo /path/to/repository list <task-id>
patchloop approval --repo /path/to/repository decide <approval-id> --approve --source operator
patchloop session --repo /path/to/repository resume <session-id>
```

拒绝动作时使用 `--deny`。Approval 精确绑定 Effect、参数、工作区、策略版本和配置版本，只能消费
一次；审批命令本身不会隐式启动新的执行者。

CI 也必须执行相同的显式 `list → decide → resume` 流程。旧 `run --non-interactive` 和默认的
`non_interactive=true` 不再自动批准写入或执行；该选项仅保留兼容性，不能作为授权。

### 4. 重启和 unknown Effect 恢复

终端或 PatchLoop 进程退出后，重新运行以下命令即可读取 workspace-local SQLite 中的状态：

```bash
patchloop session --repo /path/to/repository show <session-id>
patchloop session --repo /path/to/repository resume <session-id>
```

普通暂停或审批等待可直接恢复。如果状态为 `recovery_required`，先查看证据：

```bash
patchloop session --repo /path/to/repository recover <session-id>
```

此状态表示原动作结果未知。普通 `resume` 或 `approval decide` 不会重试它。应根据外部证据选择确认
成功、确认失败、放弃或创建全新的重试 Effect：

```bash
patchloop session --repo /path/to/repository recover <session-id> \
  --effect-id <effect-id> \
  --confirm-success \
  --result "verified result" \
  --evidence '{"verified_by":"operator"}'

patchloop session --repo /path/to/repository recover <session-id> \
  --effect-id <effect-id> \
  --retry \
  --acknowledge-duplicate-risk \
  --evidence '{"reviewed_by":"operator"}'
```

原动作可能已经产生外部副作用，因此重试可能重复执行。JSON 模式必须显式传入
`--acknowledge-duplicate-risk`；`--human` 模式可以进行交互确认。新重试仍会生成独立 Approval，
需要批准后再 `resume`。

### 5. 查看 diff、报告和轨迹

`session show` 返回活动目标、计划变化、模型/工具边界、测试结果、Execution 所有权、待审批项和
可复制的下一步命令。也可以使用兼容的 Task 查询入口：

## 任务恢复与检查

`session start` 或兼容入口 `run` 输出的 Task ID 可用于后续操作：

```bash
patchloop status <task-id> --repo /path/to/repository
patchloop diff <task-id> --repo /path/to/repository
patchloop trace <task-id> --repo /path/to/repository
patchloop metrics <task-id> --repo /path/to/repository
patchloop context <task-id> --repo /path/to/repository
patchloop replay <task-id> --repo /path/to/repository
patchloop resume <task-id> --repo /path/to/repository
patchloop cancel <task-id> --repo /path/to/repository
```

其中：

- `status` 查看任务状态、预算和最终报告。
- `diff` 查看 PatchLoop 记录的代码变更。
- `trace` 查看逐步事件轨迹。
- `metrics` 查看耗时、工具调用、Token、费用和失败统计。
- `context` 查看模型上下文预算、裁剪结果和记忆占用。
- `replay` 按顺序回放执行过程。
- `resume` 从持久化检查点继续未完成任务。
- `cancel` 请求取消任务。

## 旧数据库升级与回退

升级 PatchLoop 前先停止该仓库的所有 PatchLoop 执行者，并复制整个 `.patchloop/` 目录作为外部
备份。新版本第一次打开 `.patchloop/patchloop.db` 时会在事务中升级旧库；有既有数据时还会在
`.patchloop/backups/` 创建升级前 SQLite 快照和同名 JSON manifest：

```bash
patchloop session --repo /path/to/repository list
```

升级不会重复创建映射。旧的已完成 Task 会映射为只读 Session；无法证明安全恢复的旧活动 Task
会进入 `recovery_required`，必须通过 `session recover` 核验，不能直接重跑。

需要回退时：

1. 停止所有 PatchLoop 执行者，确认没有进程仍在写该仓库。
2. 找到 `.patchloop/backups/*.sqlite` 及其 `.sqlite.json` manifest。
3. 使用经过校验的回退函数恢复升级前快照；它会先保留当前升级后数据库。
4. 再安装 manifest 中记录的兼容 PatchLoop 版本。不要用旧版本直接打开升级后的数据库。

```bash
python -c "from pathlib import Path; from patchloop.sqlite_support import restore_migration_backup; print(restore_migration_backup(Path('/path/to/repository/.patchloop/patchloop.db'), Path('/path/to/repository/.patchloop/backups/<backup>.sqlite'), writers_stopped=True))"
```

如果外部备份与自动快照都不存在，不要尝试手工删除表或修改 schema version；保留数据库并先恢复
备份或升级到兼容版本。

## 代码检索

建立或刷新仓库索引：

```bash
patchloop index --repo /path/to/repository
```

检索代码：

```bash
patchloop search "分页边界实现" --repo /path/to/repository --limit 5
```

查看 Agent 可用工具：

```bash
patchloop tools --repo /path/to/repository
```

Python 定义／引用导航可按任务开启，默认关闭：

```bash
uv sync --frozen --extra navigation
patchloop run "定位并检查目标函数" --repo /path/to/repository --jedi-navigation
patchloop session --repo /path/to/repository start SESSION_ID "定位目标函数" --jedi-navigation
patchloop tools --repo /path/to/repository --jedi-navigation
```

这会增加只读工具 `navigate_python`。输入为仓库相对 `path`、从 1 开始的 `line`、从 0 开始的字符 `column`，以及 `operation=definition|references`（默认 definition）。例如 `{"path":"src/app.py","line":12,"column":4,"operation":"definition"}`。返回最多 20 个候选位置及源码 hash，Agent 应继续用 `read_file` 核对；候选不是已读取证据，也不保证引用完备。

导航使用 Jedi 静态分析一次性源码快照，不执行仓库代码；排除隐藏目录、索引忽略目录和链接，限制 2000 个 Python 文件、16 MiB 总源码、单文件 1 MiB、worker 5 秒，完整 JSON 最多 6000 字符。每次重新检查源码，不复用旧导航结果；变化、超时、依赖缺失和资源超限会明确失败，模型可继续用现有搜索／读取工具，不自动补搜或重试。依赖可选，缺失时不会改变已冻结的工具 schema。run/session 保存 `python_navigation=jedi_v1`，恢复沿用；暂不与 bounded 探索实验组合。开发与验收见 [Jedi 最小生产接入](docs/PHASE_3_JEDI_PRODUCTION_PLAN.md)。

## 记忆检查

可以按类型、状态、步骤和查询条件检查任务记忆：

```bash
patchloop memory <task-id> \
  --repo /path/to/repository \
  --kind semantic \
  --status active \
  --step 4 \
  --query "分页接口约束"
```

每条结果会展示来源、召回原因、评分分量和替代关系，便于判断 Agent 为什么使用某段历史信息。

## 安全说明

- 默认只读；写入与执行必须由命令行参数显式开启。
- 文件工具限制在目标仓库内，并检查路径穿越和符号链接边界。
- Docker 沙箱默认关闭网络，并限制挂载、CPU、内存、进程数、Linux capabilities 和运行时间。
- Workspace writer 使用数据库租约和 fencing generation，旧执行者不能提交新结果或释放新 owner
  的租约。
- 租约过期后仍会核验受管进程树或容器；无法确认已停止时，任务进入
  `recovery_required`，不会直接开放新的写执行。
- 本地沙箱不提供系统级隔离。对不可信仓库或命令，应使用 Docker 后端。

## 测试命令与验证结论

`run_tests` 复用现有 Sandbox，支持 pytest、py.test（含 `.exe` 别名）和
`python -m unittest`。结果中的 `validation` 区分测试、收集、探测与诊断，记录请求 argv、
Sandbox 入口 argv、退出码、超时/取消/OOM 等终止事实及有界输出来源。
`--version`、`--help`、`--collect-only` 和 `git status` 成功不表示测试通过。
不注入 JUnit 参数、不解析日志来推断断言数量，也不增加自动修复或重复测试循环。

任务报告的 `verification_summary` 保留各命令范围和历史引用。写后显示 `needs_recheck`；
恢复前的结果在恢复后显示 `unknown`，已提交命令不会因此重跑。
`no_observed_changes` 仅表示没有观测到后续变化，未校验测试自身写入、外部并发修改及完整依赖状态。
旧结果和未知未来版本保持未知；覆盖充分性与任务正确性须另行审查。
如修改了测试或共享数据，请核对相关回归；命令结果只描述执行时使用的测试。

SWE-bench runner 可接收 `--public-checks <json>`：顶层为 `schema_version: 1` 和 `entries`，
每项指定 `instance_id`、`repo`、`base_commit`、`source_paths`，以及至少一个 `collection` 或
`smoke`（各含 `argv` 和不超过 300 秒的 `timeout_seconds`）。命令沿用 `RunTestsTool` 校验，
来源文件必须位于经基线核验的公开 checkout。无配置记录 `not_configured`。
基线 smoke exit=1 可以继续修复；启动失败、超时/OOM、收集失败及 runner 错误在模型调用前停止。
配置/hash、公开来源和实际镜像身份随本次运行归档；官方 gold/noop 就绪检查与评分保持独立。
补丁导出后记录 `patch_sha256`，每次评分使用独立目录与 run ID，拒绝复用旧目录评分新补丁。

本模块已完成离线回归，并于 2026-10-13 在 lab-pc 完成限定范围 Linux Docker 真实验收（10/10 项通过）。
验收使用自包含公开测试仓库，不代表所有 SWE-bench 镜像均已验收；未调用真实模型或运行 benchmark。
实现与离线测试见[交付记录](docs/PHASE_3_VALIDATION_EVIDENCE_PLAN.md#7-交付记录2026-10-12)，真实环境证据见[验收记录](docs/PHASE_3_VALIDATION_EVIDENCE_PLAN.md#8-linux-docker-真实环境验收2026-10-13)。

## 常用命令

| 命令 | 用途 |
| --- | --- |
| `patchloop session create/start` | 创建 Session 并启动活动 Task |
| `patchloop session show/send` | 查看 Session 或追加持久化约束 |
| `patchloop session pause/cancel/resume/close` | 控制 Session 生命周期 |
| `patchloop session recover` | 检查并显式处置 unknown Effect |
| `patchloop approval list/decide` | 查看请求，选择 once/session/resource 精确审批 |
| `patchloop approval grant list/revoke` | 查看或撤销可复用范围授权 |
| `patchloop policy list/explain` | 查看持久化规则及 Effect 的规范化资源和评估证据 |
| `patchloop run/resume` | 兼容的旧任务启动和恢复入口 |
| `patchloop status` | 查看任务状态和报告 |
| `patchloop diff` | 查看代码变更 |
| `patchloop trace` | 查看事件轨迹 |
| `patchloop replay` | 回放任务执行过程 |
| `patchloop metrics` | 查看运行指标与成本 |
| `patchloop context` | 检查上下文构建结果 |
| `patchloop memory` | 检索和解释任务记忆 |
| `patchloop index` | 建立仓库代码索引 |
| `patchloop search` | 执行混合代码检索 |
| `patchloop tools` | 列出可用工具及输入 Schema |

运行 `patchloop <command> --help` 可以查看某个命令的全部参数。

### 审批范围与撤销

`approval decide --approve` 默认只批准当前 Effect。需要复用时显式选择范围：

```bash
patchloop approval --repo /path/to/repository decide <approval-id> --approve
patchloop approval --repo /path/to/repository decide <approval-id> --approve --scope session
patchloop approval --repo /path/to/repository decide <approval-id> --approve --scope resource --expires <ISO-8601-with-timezone> --reason "本次维护窗口"
patchloop approval --repo /path/to/repository grant list <session-id-or-workspace-path>
patchloop approval --repo /path/to/repository grant revoke <grant-id> --reason "维护结束"
patchloop policy --repo /path/to/repository list
patchloop policy --repo /path/to/repository explain <task-id-or-effect-id>
```

Session 授权绑定当前 Session 和 workspace；resource 授权允许同一 workspace 的其他 Session
复用，但必须提供未来 24 小时内、带时区的到期时间。资源由当前请求派生，CLI 不接受自定义通配符。
两种范围均绑定工具、动作、精确资源、参数摘要和 policy/config version。修改关键参数需重新审批，
硬拒绝始终优先。撤销保留审计记录，阻止后续认领，不回滚已执行的副作用。

查看 `approval list` 和 `policy explain` 的实际资源后再批准；审批后仍需使用原 Session 的
`resume` 命令继续。`--human` 放在 `approval` 或 `policy` 命令组之后可查看人类输出，默认输出
带 `schema_version` 的 JSON。未知执行结果仍须先通过 `session recover` 显式处置；范围授权不会
自动批准 unknown Effect 的 retry。

在仓库的 `.patchloop/policy.json` 中显式启用扩展规则。例如：

```json
{
  "schema_version": "1.0",
  "enabled": true,
  "rules": [
    {"id": "ask-edits", "action": "edit", "resource_kind": "path", "pattern": "**", "effect": "ask"},
    {"id": "protect-env", "action": "edit", "resource_kind": "path", "pattern": ".env*", "effect": "deny"}
  ]
}
```

规则来源由加载位置确定，项目文件不能冒充 system 或 user。用户级文件默认位于
`~/.config/patchloop/policy.json`；可通过 `PATCHLOOP_USER_POLICY` 指定其他文件，系统级文件通过
`PATCHLOOP_SYSTEM_POLICY` 显式指定。显式指定但不存在的文件，以及未知动作、来源、规则字段，
都会在初始化 Provider 前导致失败。配置内容变化会改变有效 Policy 版本，旧授权不能自动迁移。
启用扩展后，未匹配规则的副作用动作要求审批；已有权限开关和 Sandbox 边界继续有效。

路径规则使用相对 POSIX glob；Windows 上匹配忽略大小写，POSIX 上保留大小写。
解释器内联代码的拼接参数、等号形式及已覆盖的短选项组合仍受硬拒绝约束，不能通过 allow
规则或旧 grant 放行。

2026-09-20 控制面离线验收：全量 974 passed / 2 skipped，27 项绕过矩阵和 16 组安全审计通过，
详见[专项记录](docs/APPROVAL_POLICY_EXTENSION_PLAN.md#81-实现与验收记录2026-09-20)和
[机器报告](benchmarks/results/policy_fix_acceptance.json)。网络/安装/Skill 测试使用计数适配器，
真实外部后端和 Sandbox 隔离仍未验证。
