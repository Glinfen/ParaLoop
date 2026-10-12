# Jedi 最小生产接入开发方案

## Goal

将 M04 已验证的 Python 定义／引用导航接入正式 Agent 工具链。Agent 已通过搜索或读取确定位置后，可查询导入别名、接收者和局部作用域对应的候选位置，再用 `read_file` 验证。复用 Jedi，不建设新的类型推断引擎，也不改现有 AST 索引、搜索排序、压缩和记忆机制。

本次完成开发和离线验收，不运行服务器、真实模型或 benchmark；不以解决所有检索遗漏或提高最终任务分数作为交付条件。保持默认关闭，后续可单独开展模块效果实验。

## Design

### 现有实现与依据

- `benchmarks/jedi_navigation_probe.py` 已有 Query、隔离 worker、Script.goto/get_references、5 秒超时和 20 个候选上限；M04 的 12 个案例结果支持 adopt_candidate，尚未注册生产工具。
- `tools/base.py` 和 `tools/gateway.py` 提供只读权限、参数校验、失败分类、脱敏及审计；`cli._all_tools` 与 `_session_runtime_service` 构造 run/session/resume 工具集合。
- 迁移核心到 `intelligence/jedi_navigation.py`，实验入口只保留兼容包装。生产模块不导入 benchmarks，不同时维护两份导航算法。
- [Jedi 官方 API](https://jedi.readthedocs.io/en/latest/docs/api.html)说明行号从 1 开始、列号从 0 开始；goto 可跟随 import 并返回多个候选；references 可能提前结束；fast_parser 缓存不是线程安全的。因此每次调用使用独立进程、独立项目和临时缓存，不声明引用结果完备。

### 工具和配置

新增只读工具 `navigate_python(path, line, column, operation)`，operation 为 definition／references，默认 definition。输入使用严格类型，禁止绝对路径、越界、忽略目录和链接路径；行列必须在源码内。输出包含状态、候选位置、源码 SHA-256、省略数量、耗时及明确的回退提示。只返回导航元数据，不自动读取候选正文；多候选全部保留到上限，不能假装唯一。空结果不是证明符号不存在。

新增冻结 Task 配置 `python_navigation=disabled|jedi_v1`，缺省 disabled 且缺省值不进入旧配置序列化。CLI `run`、`session start` 和 `tools` 通过 `--jedi-navigation` 显式开启；resume 按保存的 Task 重建相同工具集合，不因依赖是否安装而静默增删 schema。将非默认配置纳入 Runtime 恢复指纹。暂不与 `bounded_v1` 实验探索策略组合，避免未适配的工具进度协议混入旧实验。

Jedi 放入可选 `navigation` extra，继续保留开发依赖，以锁文件固定版本。未安装时工具返回 unsupported 和安装／使用现有搜索的建议，不自动安装、不阻止其他工具运行。

### 边界、缓存和回退

1. 导航可能读取跨文件 import 和引用，因此权限描述须列出本次 Python 源文件集合，不能只授权入口文件。路径拒绝在 worker 启动前生效。
2. worker 只分析一次性 Python 源码快照：排除现有索引忽略目录、隐藏目录、链接和非普通文件；不复制项目虚拟环境、原生扩展、配置或凭据。快照保留相对路径，root/src 作为导入路径。不执行仓库源码，不用 Interpreter，不自动发现仓库环境，不保存 `.jedi` 项目。
3. 上限：2000 个 Python 文件、10000 个扫描条目、单文件 1 MiB、总源码 16 MiB；扫描和快照构建分别在循环中检查 5 秒预算，Jedi worker 使用 5 秒进程超时。准备阶段是协作式检查，不承诺能中断阻塞的文件系统调用或整个工具恰好在 10 秒内返回。达到资源上限则明确返回失败，不用部分快照伪装完整项目。候选最多 20 个，结构化输出最多 6000 字符，超额按完整候选移除并累计 omitted_count，不截断 JSON。
4. 父进程管理快照和解析缓存生命周期，成功、错误和超时均清理；不跨请求缓存导航结果。每次重新捕获源码，返回前重新校验源文件集合及 hash；变化时返回 source_changed，不发布旧位置。第一次接入以正确失效和可控开销为先，持久缓存优化留待性能证据。
5. unresolved 是合法无候选观察；unsupported、timeout、resource_limit、source_changed 和内部错误明确区分。错误沿用 Gateway 分类，模型获得 `search_code`／`search_text`／`read_file` 回退建议。程序不自动发起第二次检索或无限重试。
6. 这是一层静态分析和进程隔离适配，不声明为针对并发恶意文件系统修改的完整 OS 沙箱。结果只反映成功检查时的源码快照，后续编辑仍必须重新读取和查询。

## Implementation Tasks

### TASK-J01：迁移并约束导航服务

**Files / Symbols**：`intelligence/jedi_navigation.py`；`benchmarks/jedi_navigation_probe.py`；`pyproject.toml`、`uv.lock`。

**Changes**：迁移已有 Query／worker／probe；保留实验 CLI；增加有界源文件清单、父进程快照与缓存清理、全源 hash 检查及结构化输出上限。worker 使用受信任宿主 Python 和独立工作目录。显式返回依赖缺失、超时、源码变化等状态，不吞掉为 unresolved。

**Tests / Done When**：复用原 12 个定位案例及既有边界测试；补充新文件变更、导入目标变更、快照过滤、资源上限和完整 JSON 限长回归。生产不依赖 benchmarks。

### TASK-J02：注册工具并冻结开关

**Files / Symbols**：`tools/navigation.py`、`tools/__init__.py`；`TaskExecutionConfig`；`cli._all_tools`、`_session_runtime_service`、run/session/tools；Runtime 配置指纹。

**Changes**：新增只读导航工具，使用现有 Gateway 和错误契约；描述所有可能读取的源码路径。默认禁用，开启后保留 schema，即使依赖缺失也给出可恢复错误。将诊断写入 `context.diagnostics`，不写入 Task Notes 或 Memory；候选访问不冒充已读取源码正文。

**Tests / Done When**：两种工具契约下成功／失败可解释；只读权限及跨文件 deny 生效；run/session 保存配置、resume 使用保存配置；默认工具集合不变。导航失败后仍可正常调用已有读工具。

### TASK-J03：定向验收和交付说明

**Files / Symbols**：原 Jedi 单元测试、新工具／CLI 集成测试、README、本文交付记录。

**Changes**：记录安装与调用方式、候选语义、上限、回退及当前不支持范围。使用 FakeProvider 验证调用导航后读取目标文件并完成任务，不调用真实模型。记录准备和查询耗时，但不把定向用例耗时当大型仓库性能承诺。

**Done When**：相关离线测试和 lint 通过，配置／依赖锁一致；默认策略与其他检索实现保持不变。真实任务收益仍标记未验证，不自动开启或启动新实验。

## Execution Order / Final Verification

J01 → J02 → J03。仅运行原 Jedi 用例、新导航工具／CLI／Runtime 用例及直接受影响的配置用例；全量测试交给 CI。完成后在本文追加实际命令、结果和任何限制。

Blockers：None。

## 实现与交付记录（2026-10-12）

J01–J03 已完成。生产适配位于 `src/patchloop/intelligence/jedi_navigation.py`，原 benchmark 文件仅重导出 Query／probe 和 CLI main。`tools/navigation.py` 通过既有 Gateway 执行；跨文件路径 deny 在 worker 启动前生效，两种工具契约分别沿用既有 permission_denied／path_denied 分类。导航失败后仍能正常使用 read_file。

`run`、`session start`、`tools` 的 `--jedi-navigation` 已接通，配置保存在 Task；恢复服务按保存配置重建工具，非默认字段进入上下文身份指纹。未开启时不注册工具，旧配置无需迁移。与 bounded 探索组合会明确拒绝，而非静默忽略配置。

安装项为 `uv sync --frozen --extra navigation`。Jedi 0.20.0 和 Parso 0.8.7 的包版本及原锁定哈希未变；只增加 optional-extra 关联。离线重新解析因本机 registry 元数据缓存缺失未能运行，随后复用已有包锁补齐 extra 元数据，`uv lock --check --offline --python .venv/Scripts/python.exe` 验证通过，未升级或下载依赖。

### 验证范围与结果

分批去重 **42 passed，1 skipped**，没有全量测试、benchmark 或真实模型调用：

```text
pytest tests/unit/test_jedi_navigation_probe.py tests/unit/test_python_navigation.py tests/integration/test_navigation_cli.py
```

首批为 35 passed／3 failed。三个失败都是新增测试断言与已有契约不符：recovery 路径拒绝实际为 path_denied，报告失败计数的真实字段为 failed_tool_calls。修正断言后只重跑相应用例，4 passed／1 skipped（其中一个是已通过的参数组合，一个是新增链接检查）。随后新增严格行列上限和正式工具资源错误路径 4 项全部通过；未重复运行已通过的定位案例。

覆盖内容：原有 12 个静态定位案例；隔离分析不执行源码；引用数量上限；越界和忽略路径；依赖缺失；只读跨文件 deny；导入目标编辑／删除和源文件新增后的 source_changed；重复查询不返回旧 hash／行号；临时快照及超时清理；文件数、字节数、扫描条目、JSON 输出长度和行列数值上限；错误后读取回退；run/session 的 FakeProvider“导航→读取→完成”闭环及保存配置后的服务重建。

Windows 环境不允许创建测试符号链接，该项标记 skipped，未宣称已通过真实链接用例；对应拒绝与不跟随链接的实现已保留，Linux CI 可继续运行这一用例。测试在沙箱外使用本地 Python 执行，以避开已知 Windows 测试目录 resolve 权限问题，未连接服务器。

静态检查：本轮相关文件 Ruff 通过；两个新增生产模块 mypy（follow-imports=silent）通过；锁文件一致性通过；git diff --check 通过。

两项 CLI fixture 的导航耗时为 1.907 秒、2.000 秒（各含两个 Python 文件的快照、进程启动和校验）；这是定向运行观测，不是大型仓库性能结论。没有创建持久导航缓存。每次查询重新扫描／复制源码会增加开销，后续若确认它成为瓶颈再单独评估缓存。

### 当前验收边界

已具备可选生产调用路径，默认保持关闭。下述真实 smoke 已验证指定调用及错误回退；尚未测真实模型是否自主合理选择该工具、真实仓库定位收益和端到端任务改善。返回候选和 hash 不等于已经读取正文；references 仍可能不完备。额外覆盖大仓库、更多语言、动态 import、项目虚拟环境、OS 级资源沙箱和 bounded 探索接入均不属于本次交付，不作为继续其他模块的前提。

## 定向真实模型验收（2026-10-12）

按用户授权，在 lab-pc 使用 local-openai / gpt-6.1-sol，经 SSH 转发访问本地代理。**两项真实场景 2/2 通过**，没有发现阻塞接入的新工程缺陷。本轮只新增验收脚本和结果记录，没有修改生产实现、默认开关或压缩策略，也未重跑已通过且不受影响的测试。

### 范围与冻结配置

入口为 `benchmarks/jedi_production_smoke.py`，复用生产 AgentRuntime、CLI `_all_tools` 注册、ToolGateway、SQLite 状态及现有 CaptureRuntime 请求记录。每次使用新输出目录，失败停止后续场景，不自动重跑。

- Jedi 0.20.0；`python_navigation=jedi_v1`，`tool_contract_version=recovery_v1`；其余沿用默认 harness 上下文配置及 legacy 探索方式。
- 每题 12 步、24 次逻辑工具调用、900 秒、32,000 本地上下文单位；模型单次最大输出 8,192 tokens，声明上下文容量 128,000 tokens，high reasoning，传输重试为 0。
- 费用预算设为不构成本次限制的高值；继承的 pricing 是预约记账占位数，**不是实际账单**。真实用量与结论分开记录。
- 明确要求模型调用导航以验证工程链路。这不是工具自主选择实验，也不是有／无 Jedi 的效果对比。

### 结果

| 场景 | 实际行为 | 模型请求 | 工具调用 | 结果 |
| --- | --- | ---: | ---: | --- |
| alias_and_references | 读 main → definition 定位别名 → 读 lib → references → 读 caller | 6 | 5，全部成功 | 通过 |
| resource_limit_fallback | 读 main → navigation 真实资源超限 → 更新计划、列文件 → 限定 lib 的文本搜索 → 读 lib → 完成计划 | 8 | 7，含 1 次预期资源错误 | 通过 |

正常场景使用四个 Python 文件。定义查询从 `main.py:2:9` 正确定位到 `lib.py:1:4`；引用覆盖 main 和 caller，排除了 unrelated.py 中的同名函数；所有候选 hash 与原文件相符。定义和引用查询分别耗时 0.6475 秒、0.6020 秒，仅代表该小 fixture。

资源场景增加一个超过 1 MiB 的普通 Python 文件，触发生产快照逻辑的 `resource_limit: Python source file exceeds 1 MiB`，耗时 0.0031 秒；未 mock 工具错误。模型只导航一次，然后按照错误提示使用搜索和读取；没有通过 read_file 读取超大填充文件，任务正常完成。导航后端为检查大小仍会读取受限字节，不能将“模型未读取正文”表述为“后端从未访问该文件”。

两题源码均未变化、配置成功持久化、用量已报告、没有压缩或工具输出截断。合计 **14 次模型请求／14 次 provider 尝试，输入 70,687 tokens，输出 1,314 tokens**。正常题输入／输出为 26,365／546，资源题为 44,322／768。

语义核对独立于脚本工程判定：两份最终回答都正确给出 `answer=23`、`lib.py:1` 和 `JEDI-LIVE-4927`，并明确为静态推导，未声称执行源码或测试。没有把格式匹配作为摘要或推理能力评测。

### 观察到的局限

references 返回定义、导入和普通调用位置，但没有单独列出 `main.py:2` 的别名调用行；`omitted_count=0` 仅表示适配器未因输出上限删除候选，**不代表 Jedi 的引用召回完整**。工具明确返回 `complete=false`，模型也说明了该局限并通过源码核对关联。这符合最小接入契约，不要求本轮扩展为完整调用图引擎。

本轮的资源错误回退有明确任务提示，证明的是“真实错误可见且后续工具仍可完成任务”，不证明模型在任意任务中都会自主采取最优回退。缺依赖、超时、source_changed、跨文件 deny 等已通过离线检查，因本轮未改动未重复真实测试。

### 离线检查与复现

只执行新 runner 的两项 FakeProvider 自检，以及上次 Windows 因权限跳过的 Linux 符号链接用例，去重 **3 passed**。自检首轮两项失败是测试误设了与 FakeProvider 不一致的 binding，运行时正确拒绝；改用运行时已有 FakeProvider binding 后只重跑这两项，2 passed。Linux 链接检查首次通过，未重跑。此前 42 项已通过回归没有重跑。新增脚本和测试 Ruff 通过，diff 空白检查通过。

服务器复现入口（真实调用须另行获得用户授权，凭据文件本轮已删除）：

```bash
cd /home/glinfen/patchloop-jedi-live-20261012
export PYTHONPATH=.:src
/home/glinfen/patchloop-closeout-20261012/.venv/bin/python -m benchmarks.jedi_production_smoke \
  --binding binding.json --env-file credential.env --output results-new --execute-authorized
```

首次离线命令为 `pytest -q tests/integration/test_jedi_production_smoke.py tests/unit/test_python_navigation.py::test_linked_sources_are_not_in_snapshot`；修正测试 binding 后仅运行新 runner 测试文件。

### 证据归档

- 本地：`.patchloop/jedi-live-20261012/archive/`。`results/summary.json` 汇总工程检查、最终答案、用量、导航原始结果和工具顺序；各场景保存 frozen 配置、requests、attempts、trace、SQLite 和 Task 结果。源码快照与 SHA 清单位于上一级目录。
- 服务器：`/home/glinfen/patchloop-jedi-live-20261012/`，保留复现材料和结果。
- 结果压缩包 SHA-256：`2b2a0e8b6a6853bdfad26cfef95b168ee5c0e56bf2d7a654cd95110e8c5bef08`。
- 上传源码逐文件 SHA 已校验；下载包 SHA 已校验，解包内容不包含本轮密钥。服务器及本地临时凭据均已删除，专用 SSH 转发已关闭。

结论：Jedi 最小生产接入已完成定向真实模型工程验收，可以作为默认关闭的可选能力使用；大型仓库性能、检索收益和任务成功率仍未验证。本轮到此结束，不追加 benchmark。
