# SWE-rebench 多语言基线实验：PatchLoop 与 Codex

日期：2026-10-27。

状态：2026-10-30，前 14 题三组共 42 格均已完成。旧 PatchLoop 3/14、Codex 8/14、新 PatchLoop 3/14；新组于 10 月 30 日 13:55（北京时间）完成。新组开启修复范围核对并将上下文提高到 256k，完整配置与完成记录见 **5.15 节**。旧队列已于 10 月 29 日在第 14 题双方评分后暂停，第 15 题以后模型请求数为 0。原 30 题与 60 格方案保留为历史设计，不再作为当前执行范围。依赖准备与既有轨迹保留；旧 SWE-bench Verified 固定 20 题仍归档。

## 1. Goal

在同模型、同任务与同资源条件下，对 PatchLoop 和原生 Codex 各进行一次完整实验，建立后续工程优化的能力与成本基线。目标是保持接近成熟 Agent 的修复能力，识别成本、延迟和可靠性方面的改进空间；不以超过公开榜单、修完每道错题或证明模型未见过题目为前提。

本轮共 30 题，每题每个 Agent 一次，共 **60 格**：10 题开发集产生 20 格，20 题留出集产生 40 格。原生工具接口、上下文策略和执行循环属于被比较系统的一部分。本轮不是压缩、Jedi 或单条提示词的因果消融。

## 2. Design

### 2.1 数据与语言范围

采用官方数据卡指向的 Harbor 数据包：

- 包：`ibragim-badertdinov/swe-rebench-07-2026`。
- 已解析版本：revision `1`，发布于 `2026-07-26`。
- 数据集内容摘要：`sha256:e2e357045bf03e4900d2506c36562f6eaff7acd37f63780600967ea3aecdcd79`。
- 总池：111 题，Go 21、Java 21、Python 20、Rust 25、TypeScript 24。
- 每种语言抽取 6 题，其中 2 题进入开发集、4 题进入留出集。

语言是两个 Agent 共享的任务条件，不因 PatchLoop 当前某些组件主要支持 Python 而排除其他语言。Jedi 对非 Python 文件不适用时仍保留正常文本检索与通用命令执行。后续报告同时给出等权语言汇总和各语言结果；该 30 题样本不是全量 111 题的官方分数。

此前探查的 Hugging Face `2026_03` Python 分组及其候选名单不用于本轮。不得混入其任务、成绩或镜像作为替补。

### 2.2 抽样与冻结

固定种子文本为 `patchloop-swerebench30-multilang-v1-20261027`。排序键为该文本、冒号和目标字符串的 UTF-8 字节的 SHA-256 十六进制值。

1. 按官方 `language` 字段分组，再按 `repo` 分组。
2. 每种语言内按仓库排序键排列；每个仓库选实例 ID 排序键最小的一题。
3. 每种语言前 6 个仓库入选：前 2 个为开发集，后 4 个为留出集。当前候选的 30 个仓库互不重复。
4. 其余仓库按照同一顺序保存为该语言的候补队列。
5. 抽样只使用身份、语言、仓库及版本元数据，不使用参考补丁、模型成绩、隐藏测试失败数量或问题内容难易度。

题目身份与划分写入 `benchmarks/swe_rebench/suite-v1.lock.json`。任务包中的 `instruction.md`、`task.toml`、Dockerfile、官方 verifier 及其配置均保存摘要；镜像必须额外锁定实际 digest，不能在正式运行时重新解析 `latest` 或可变 tag。

只有在任一正式 Agent 开始前，经过可复现证据确认的无效任务才可按同语言候补队列替换，例如参考解本身不能通过官方验收、基础任务已通过目标验收或任务包缺失。网络、下载、依赖缓存、资源配置问题先修复，不按语言或仓库大小直接换题。每次替换保留原候选、证据、原因与新实例，重新生成锁文件摘要。

第一格正式调用后冻结全部 30 题。之后发现的评分或环境问题单列为 `evaluation_error` / `environment_error`，不把它们算作能力失败，也不悄悄换题补齐有利成绩。

### 2.3 两组配置

下表记录最初的实验配置。后续运行器变化见 5.6 节；当前有效模型、Codex 安装来源和行为协议以 5.9 节为准。

| 项目 | PatchLoop | Codex |
| --- | --- | --- |
| 源码 | 当前工作区快照，包含已完成但未提交的相关实现；冻结文件清单、摘要和 Git 状态 | 本地 `D:/codes/git/codex-main` 源码；校验与上一轮归档一致时复用已构建的原生 `codex-exec` 和配套 helpers |
| 模型 | `gpt-6.1-sol` | 相同模型标识 |
| 推理 | `high` | `high` |
| 凭据与服务 | 本项目 `.env` 中同一 OpenAI 兼容服务；不把密钥写入文档、普通配置或轨迹 | 同左 |
| 协议 | 当前 `openai-wide` 的 Chat Completions | 原生 Responses；不为统一协议改写 Codex 核心 |
| 任务输入 | 官方 `instruction.md` 原文，加相同的短任务封装 | 完全相同的任务输入；各自系统指令和工具描述保留原生行为 |
| 上下文 | append_only / layered_v1 / harness_v1 / harness_window_v2，C=128000 本地估算单位 | 原生模型目录与压缩配置；保存启动配置和实际窗口观测值 |
| 摘要选档 | `wide_64k`：8000、16000、32000、48000、64000；软约束，发布沿用 harness 硬约束 | 原生策略，不加入 PatchLoop 选档 |
| 输出额度 | `openai-wide` 配置 G=65536，压缩遵循现有生成与准入规则 | 原生配置；记录实际请求字段，不假定两种协议的默认输出额度等价 |
| 工具与恢复 | recovery_v1、feedback_v1、bounded_evidence_v2、compact_v1、jedi_v1、sandboxed_argv_v1 | 原生工具与恢复行为 |
| 已交付能力 | history_hint_v1、last_edit_v1、repeat_check_v1、python_compile_v1、head_tail_v1、workspace_v1、repository_relative_v1、read_parallel_v1 | 不注入 PatchLoop 对应实现 |
| TODO / notes | adaptive_v1 / on_demand_v1；TODO 完成不触发任务结束 | 原生行为 |
| 修复范围额外提示 | `repair_scope_policy=off`；本轮不混入独立审核者或新的范围提示实验 | 不加额外审核者 |
| 任务时间 | 3000 秒，和数据包声明的 agent 超时一致 | 同左 |
| 模型步骤 | PatchLoop 安全上限 300 步；记录任何触发情况 | 不另造步骤计数器，保留原生行为并受共同任务超时约束 |
| 累计 token / 费用 | 不设累计输入、输出与美元费用上限 | 同左 |
| 请求失败 | 最多额外重试 2 次，失败后至少等待 60 秒；不重新开始整题 | 复用已验证的原生重试与透明转发等待接线；只有一个重试所有者，不叠加整题重跑 |
| 容器资源 | 每格 4 vCPU、8 GiB 内存，串行执行 Agent；任务和构建缓存独立 | 相同资源、同基础镜像与依赖快照 |

这是完整系统比较。上下文窗口、系统提示和工具接口不同必须随结果披露，不能把差异归因于某一个组件。模型别名和服务路由也需归档，不声称不同日期的别名必然对应完全相同的权重。

### 2.4 环境与评分

复用任务包随附的 `tests/test.sh`、`tests/config.json` 和 `tests/swan_log_parsers.py`，保持测试选择与解析逻辑原样。**不把 SWE-bench Verified 的旧评分器直接套在新版多语言任务上，不自行用 pytest 通过率替代官方 reward。**

环境适配必须满足：

- 使用任务 Dockerfile 指定的镜像和官方环境步骤，保持原仓库绝对路径及已有语言工具链。禁止统一假设 `/testbed`、Conda 或 Python 测试入口。
- Python、Node、Go、Java、Rust 的构建缓存分别绑定到本格独立的可写目录；依赖预热来自共同的准备快照，不能让第二个 Agent 使用第一个 Agent 的测试或构建产物。
- PatchLoop 的命令监督所需 Python 与其他辅助工具属于运行基础设施；需要补装时记录版本，并向两个 Agent 提供相同准备后的镜像，不改动目标仓库业务实现。
- 模型执行期间不挂载 verifier、参考解、隐藏测试、全量数据集、另一组轨迹或宿主 Docker socket。任务完成后在独立评分容器中应用最终补丁并运行官方 verifier。
- 环境准备/评分需要的依赖网络通过独立代理完成。Agent 的模型连接通过宿主转发；仓库执行不获得上游 API 密钥，不开放联网检索参考答案。
- 先检查初始提交与工作树，隔离未来 Git 提交和包含修复后源码的缓存。不能为清理历史而破坏构建需要的标签/版本信息：必要版本值先按原始环境固定，必须通过控制组验证。

每题正式运行前执行无模型的两项控制：原始代码 + 官方测试应未解决；参考解 + 同一官方测试应解决。控制只记录 verdict、运行状态和证据位置，不把参考解或测试细节反馈给 Agent。准备失败和能力失败分开计数。

### 2.5 执行次序、停止与恢复

先运行 10 题开发集，再运行 20 题留出集；全程使用同一源码与配置快照，**不能分析完开发集后修改策略再接着跑本轮留出集**。每题两组相邻运行，顺序按锁文件交替，整体为 15 对 PatchLoop→Codex、15 对 Codex→PatchLoop；两组都从相同初始状态开始。

第一对同时承担真实接线检查，不额外进行重复题目的模型 smoke。只有模型/推理字段、工具执行、隔离、计时、归档等接线正确才继续；第一对是否答对不是继续条件。

- 模型正常结束或耗尽任务时间：保留最终可评分补丁，并评分；不能只给完成状态正常的任务打分。
- 网络重试耗尽、权限接线异常、评分器故障：保存暂停原因、当前阶段、请求 ID、补丁和完成格清单；暂停依赖相同故障源的后续格。
- 恢复优先从未完成阶段继续：评分失败只重评既有补丁，下载失败只续传，完成格不重跑。
- 已发送但无完整回复的请求不得无记录地整题重启。复用现有显式请求恢复机制，保留不确定 usage；只有无法恢复的基础设施无效格可另建带关联记录的替代运行，不按分数选择版本。
- 不为改善能力成绩增加采样、best-of、第二次解题或隐藏测试反馈。

本轮用户已要求双方各运行一次，执行范围包含开发集和留出集。留出集默认只读取汇总指标与运行健康信息；后续若读取逐题错误、参考解并据此调参，则这批题标记为“已消耗留出集”，下一轮确认改用新题。

### 2.6 指标与解释

主结果分别报告开发集 `n=10`、留出集 `n=20` 和总样本 `n=30`：双方成功数，以及“都成功 / 仅 PatchLoop 成功 / 仅 Codex 成功 / 都失败”的配对计数。另列五种语言各 6 题的结果，留出集每种语言只有 4 题，不能据此宣称稳定的语言能力排名。

效率指标：

1. 全部已尝试格的输入、缓存输入、输出、推理用量、模型调用数与任务时间；失败任务同样纳入，不把未知 usage 当作零。
2. 双方共同成功任务上的配对耗时、调用和 token 差异，避免提前失败制造“更快、更便宜”的假象。
3. 压缩次数与压缩用量、重试等待、工具执行时间和重复读取作为解释性指标，不把低压缩次数直接视为质量提升。
4. 分开报告环境准备、下载、评分时间与 Agent 解题时间。没有可信账单时只报告用量及费用未知，不用占位价格计算美元收益。
5. 单列基础设施失败、不可评分格和恢复事件；同时给出计划 30 题的覆盖率与有效配对数量。

本轮建立基线，不规定必须达到某个公开榜单百分比，也不因为 20 道留出题相差一两题就宣称统计等效或显著优胜。后续一次只选择一个工程优化方向，在开发集改进后用新的冻结确认流程验证。

## 3. Implementation Tasks

### TASK-01：固定任务与环境身份

**Goal**：得到可追溯的 30 题、语言配额、10/20 划分和候补清单。

**Files / Symbols**：`benchmarks/swe_rebench/suite-v1.lock.json`；`benchmarks/prepare_swe_rebench.py`；`tests/unit/test_swe_rebench.py`；复用 `src/patchloop/evaluation/swebench.py::sha256_file` 的摘要约定。

**Changes**：按 2.2 节抽样；锁定数据集、每题内容摘要、任务文件哈希和镜像 digest；保留预检与替换审计。轻量任务包可以缓存，Docker 镜像只拉取入选任务及有记录的必要候补，不拉取全部 111 个环境。

准备入口只负责 registry/package 下载、元数据投影、抽样和环境准备，不调用模型。沿用已核实的 Harbor package 版本接口，使用固定内容摘要定位任务；下载后对照官方文件清单验证文件哈希。`tests/config.json` 虽包含语言、镜像等元数据，也包含答案和隐藏测试；仅向公开清单投影白名单字段，整个文件留在 evaluator 目录。每格独立记录 `instance_id`、`split`、`language`、`agent`、源码摘要、配置摘要与尝试身份。

**Tests / Done When**：离线验证 30 个不同实例与仓库、每语言 2+4、无两组重叠、种子可重现；交换输入顺序或改变参考答案不会改变抽样；失败不得生成声称预检通过的最终锁。

### TASK-02：复用现有执行器，补齐多语言任务适配

**Goal**：两种 Agent 都能在同一个官方任务环境中运行，并导出实际最终补丁。

**Files / Symbols**：`benchmarks/run_swe_rebench.py`；`benchmarks/run_swebench.py::run_agent`、`drive_benchmark_runtime`、`evaluable_task`、`grade_saved_failure`；`src/patchloop/evaluation/swebench.py::export_patch`；`src/patchloop/sandbox.py::DockerSandbox`；上一轮 Codex 原生启动与透明转发代码；`tests/unit/test_swe_rebench.py`。

**Changes**：增加独立的 SWE-rebench 实验适配入口，不修改旧 Verified 锁文件及原有 20/30 验证规则。任务身份使用官方包字段，不沿用限制末尾必须是数字的旧实例正则。配置原仓库路径、语言环境及缓存挂载，复用现有 Runtime、权限、事务、完成判定和请求恢复；不得编写第二套 Agent 主循环。Codex 使用已验证的源码构建产物与 helpers。

接线按以下边界实现：

- `run_agent` 增加可选的 `task_goal` 与 `sandbox_override` 关键字参数；缺省时保持原有行为，恢复时验证最终 goal 和隔离配置仍与冻结任务相同。新实验直接传入官方 instruction，避免旧封装中的 Python/工具名假设。
- 实验适配器中的 `SWERebenchSandbox` 继承现有 benchmark Docker 隔离边界，复用监督、取消、身份验证和精确审批；挂载参数基于 `DockerSandbox`，不叠加旧 `SWEBenchSandbox` 的 Conda PATH。`command_root` 来自已验证的镜像工作目录，主挂载与 `/workspace` 别名下均应用运行状态保护，不让路径别名绕过保护。
- 每格的可写构建缓存来自同一准备快照的独立副本；新增挂载只指向本格目录。记录实际语言版本、PATH、工作目录和缓存位置，不以另一组产生的文件作预热。
- Codex 原生启动沿用上一轮入口，只参数化镜像、工作目录、任务输入、资源和归档目录；不另写工具循环。两个 Agent 的结果统一投影为 `agent_exit`、`stop_reason`、`patch_path`、`usage`、`agent_seconds` 和原始证据位置。
- 运行状态按 `prepared → agent_running → patch_saved → grading → completed` 持久化，故障进入 `paused` 并保存发生阶段。以任务 ID 与 Agent 组成逻辑格键；已有 `patch_saved` 的格只能继续评分，不能误判为未开始而重新解题。

**Tests / Done When**：覆盖原始路径映射、非 Python 命令执行、无效环境不启动模型、补丁包含新增/删除文件、完成格幂等跳过。涉及通用执行时保留精确的一次性审批绑定，不以绕过审批实现无人值守。未受影响的旧测试不重跑。

### TASK-03：接入原版 verifier 与无模型控制

**Goal**：评分衡量任务修复结果，并能区分环境故障。

**Files / Symbols**：任务包 `tests/test.sh` 与配套 parser；`benchmarks/run_swe_rebench.py` 的独立评分阶段；`tests/unit/test_swe_rebench.py`；复用现有补丁摘要与唯一评分 run ID 机制。

**Changes**：在独立评分环境原样运行官方脚本；先完成每题 noop/gold 控制。Agent 容器不包含这些文件；按 package 定义收集 reward、日志和退出状态。评分异常保留为异常，不能解析成普通失败或默认成功。

评分从原始镜像和基础提交重建工作树，应用既有补丁，再复制官方 `tests/` 至评分专用 `/tests`，在原仓库目录执行 `/bin/bash /tests/test.sh`，收集 `/logs/verifier/reward.txt` 及完整日志。不对 Agent 已清理历史的工作区直接执行 verifier；官方脚本可能按原始提交恢复测试文件。缺失 reward、补丁无法应用、解析器崩溃、超时和正常测试失败分别保留原因；最终状态必须同时结合 reward、进程状态与错误阶段，不能仅凭进程退出非零就把所有情况归为环境故障。

**Tests / Done When**：三类结果可区分：通过、业务断言未通过、评分基础设施异常；评分重试不重新调用模型；隐藏测试/参考解不进入 Agent 挂载与请求归档。

### TASK-04：执行 60 格并归档

**Goal**：双方各完成一次 30 题尝试，形成可分析的配对记录。

**Changes**：在 lab-pc 的 `/data/PatchLoop/swe-rebench30-20261027` 运行；大数据留在 `/data/PatchLoop`。冻结源码、配置、题目顺序和镜像 digest 后按 2.5 节执行。每格保留公开输入、原始模型请求/响应、工具轨迹、最终补丁、评分记录、用量与终止原因。

临时模型凭据仅经 SSH 加密传输，保存权限为 600；完成或停止后删除，普通归档不得包含凭据。必要轨迹与记录同步至本地 `artifacts/swe-rebench30-20261027/`，该目录按仓库现有规则忽略。

**Tests / Done When**：进度明确区分准备、执行、评分、暂停与完成；60 个逻辑格均有唯一身份和可解释终态，或清楚列明尚未运行的格；归档摘要校验通过，开发集与留出集指标分开。

## 4. Execution Order

TASK-01 → TASK-02/03 的离线验证与无模型预检 → 冻结最终协议 → 第一对真实接线检查 → 剩余开发集 → 留出集 → TASK-04 汇总与本地归档。

## 5. 当前执行门槛

- `benchmarks/prepare_swe_rebench.py` 消费已经校验的官方任务包，准备原语言镜像、独立缓存、受限 Git 历史，执行 noop/oracle 和 PatchLoop 沙箱预检。最多并行准备 3 题，逐题文件锁避免重复准备；正式 Agent 实验保持顺序执行。
- `benchmarks/swe_rebench_support.py` 提供原路径映射、官方评分与判定；`benchmarks/run_swe_rebench.py` 复用现有 Runtime 和原生 Codex 入口，每格持久化阶段、配置身份、最终补丁与评分。
- `benchmarks/start_swe_rebench.py` 先完成全部 30 题预检，再验证 Codex 二进制在各镜像可启动、源码摘要不变和模型服务可达，之后才开启 60 格。任何前置失败均不调用模型。
- `benchmarks/swe_rebench_broker.py` 透明保存双方的请求与响应，强制校验 `gpt-6.1-sol/high`，不修改提示词或工具协议。费用和累计输入/输出预算均不设上限；请求失败沿用额外两次、至少间隔 60 秒的重试规则。
- 当前 Docker 镜像下载走本实验独立的本地 registry 缓存，持久数据位于 `/data/PatchLoop/swe-rebench30-20261027/registry-cache`。准备和评分使用服务器已有代理；Agent 不获得上游密钥或普通外网访问能力。
- 模型代理使用 SSH 加密反向转发，临时凭据位于服务器实验目录的 `secrets/`，权限 600。启动器在正常结束或暂停退出时删除凭据并生成轨迹归档。

### 5.1 本次接入中的实际修复

1. Go module 缓存目录只读，直接 `docker cp` 会在复制过程中因目录权限失败。改为复制 tar 并延后恢复目录属性，创建本格可写副本，不修改原镜像缓存。
2. 官方 verifier 会在 `/tests` 内生成 `parser.py`。评分阶段复制独立的可写测试目录；原任务包保持原样，Agent 阶段不挂载测试目录。
3. 官方镜像中有 `/workspace` 下的语言缓存，而 PatchLoop 监督器使用该路径作为仓库别名。缓存迁移至每格私有 HOME，并保持原仓库绝对路径；两个仓库别名下均屏蔽执行状态和受保护文件。
4. 仅允许快照中登记、仍指向仓库内部且不涉及受保护路径的符号链接，以及指向镜像内固定 Python 解释器的虚拟环境链接链。解释器路径仅允许 `/usr/bin/python[版本]` 或 `/usr/local/bin/python[版本]`；主机文件工具仍拒绝仓库外读取。通用沙箱默认仍拒绝链接，硬链接、任意绝对路径和目标变更仍被拒绝。Linux 上补测相应边界。仓库内冻结的无目标链接可保留；目标出现或越界后必须重新通过严格校验。
5. 评分需要下载测试时才出现的依赖。Go 评分接入独立代理；Java 使用 Maven 官方 `settings.xml` 的 HTTP/HTTPS 代理格式，并预热 Surefire 的 JUnit Platform provider；Gradle 使用 JVM HTTP/HTTPS 代理属性，依据官方安装命令预热对应模块的测试运行时依赖。代理设置仅用于准备/评分，不随 Agent 缓存快照发布。参考 [Maven 代理配置](https://maven.apache.org/guides/mini/guide-proxies.html)与 [dependency:get](https://maven.apache.org/plugins/maven-dependency-plugin/get-mojo.html)，以及 [Gradle 网络配置](https://docs.gradle.org/current/userguide/networking.html)。
6. 已保存补丁的格只续评分；评分重试保留此前日志。尚无完整响应或等待审批的任务记录为暂停，不写成已完成格，也不自动从头重跑。
7. pnpm store 的 `projects/<hash>` 仅是指向旧工作区的登记链接，HOME 快照忽略这些链接并保留包内容；不放宽其他越界链接限制。
8. TypeScript 镜像的 Node 本地服务可能监听 `::1`，而 fetch 选择 `127.0.0.1`。已用独立 HTTP 最小复现确认，并统一设置 `NODE_OPTIONS=--dns-result-order=ipv4first`，同时保留原有 Node 选项；该设置应用于双方 Agent 与评分容器。参考 [Node DNS 排序参数](https://nodejs.org/api/cli.html#--dns-result-orderorder)和 [Vite localhost 地址说明](https://vite.dev/config/server-options#server-host)。
9. Gradle 通过原生插件及依赖解析规则，将 `latest.release` 等动态声明固定为原镜像缓存中唯一的已有版本；缓存有歧义时不猜版本，固定清单随环境保存。预热先尝试离线缓存，缺少依赖时才使用代理补齐。预热与官方控制分别保留日志；不能因预热进程成功就跳过官方控制。参考 [Gradle 插件解析规则](https://docs.gradle.org/current/userguide/plugins_intermediate.html#sec:plugin_resolution_rules)。

10. Better Auth 的依赖包名包含 `password`，旧路径规则把普通文件名当成凭据而阻塞整个工作区。路径校验改为检测真实秘密值、控制字符和明确受保护的文件/目录，不按普通名称中的 credential/password/secret 单词拒绝。命令及其他资源类型的规则保持原义；`.env`、SSH 私钥、`credentials.json`、`.git`、`.patchloop` 以及越界/硬链接保护有对应回归。
11. PatchLoop worker 显式使用冻结源码内的 `providers.toml`；不能因服务器用户目录配置不同而更换模型、生成额度或重试参数。
12. PatchLoop Runtime 在宿主机运行，模型端点使用 `127.0.0.1`；Codex 容器使用内部 Docker 网关。记录代理分别监听这两个明确地址，不监听全部网卡，也不放宽生产传输层的明文 HTTP 限制。首格曾在构造 HTTP 客户端时启动失败；已验证模型请求数、持久任务数和历史记录数均为零、补丁为空，在双重独占锁内归档失败证据，再恢复同一格的初始化。不得将此恢复方式用于已发送请求或已有任务的格。

### 5.2 验证与运行记录

- 新适配器与直接受影响模块的相关用例已通过，覆盖锁文件、文件哈希、原路径挂载、保护边界、暂停与恢复身份、评分结果分类、官方文件复制、Maven 配置和归档排除凭据；其中 Windows 无法创建的链接用例已在 lab-pc 验证。未运行全量测试。
- Codex 本地源码 9,515 个文件与上一轮构建清单一致；复用原生二进制，全部 30 个任务镜像内的无模型启动检查通过。
- 全部 30 题的 noop/oracle 控制及 PatchLoop 沙箱检查通过，覆盖 Go、Java、Python、Rust、TypeScript 五种语言，未替换题目。缺少测试依赖、代理配置和虚拟环境链接问题按环境问题修复，不计入 Agent 成绩。最终 suite 摘要为 `fdcbfc8b96e5c4d370e8e8bd2eac54d6251325d69a5d598da89111f3ef42597f`；10 月 27 日按用户要求暂停，10 月 28 日已恢复，最新执行数量以服务器状态与实际请求记录为准。
- 首格启动检查已看到 `gpt-6.1-sol/high` 的 HTTP 200 完整响应、成功的文件检索及容器内 `run_command`，精确审批后恢复同一任务。费用及累计 token 上限关闭；未把初始化失败记作模型解题尝试。10 月 27 日首次正式启动的源码包摘要为 `10d60f5919341467dee84866554e6e6db4a891a07928fd3d441669c4197cfd46`，10 月 28 日恢复版本见 5.3 节。
- `pipeline-status.json` 表示整个流水线阶段；`preparation-status.json` / `preparation-failures.json` 表示环境进度与失败；正式运行后使用 `status.json`、`runs/<instance>/<agent>/state.json` 和 `results.json`。历史失败记录不代表最新预检仍失败，应结合当前阶段与控制记录读取。
- 完整模型请求/响应位于 `wire/`，PatchLoop 的原始事件和 SQLite 检查点位于对应 workspace 的 `.patchloop/`，Codex 的原生事件、会话和最终回复位于对应格。暂停或结束后生成 `records.tar.gz` 和摘要；原始文件继续保留在服务器。
- 本地准备资料、源码摘要、验证记录和同步的状态文件位于 `artifacts/swe-rebench30-20261027/`，沿用仓库忽略规则。正式运行次数以实际 `wire/` 和格状态为准，不能以后台进程已启动推断已经发起模型调用。
- 用户暂停后已终止本实验流水线、worker 和记录代理，关闭专用 SSH 模型转发并删除临时凭据；共享代理不受影响。`user-stop.json` 记录停止操作，`download-verification.json` 记录下载完整性核对；中断格保留此前状态、补丁、SQLite 备份和原始轨迹。未完成的请求单列为用户中止、用量未知，不视为模型正常失败。

服务器普通启动入口（当前按用户要求暂停，不得自动重启）：

```bash
PYTHONPATH=source/src /data/PatchLoop/p306-20261013/source/.venv/bin/python \
  source/benchmarks/start_swe_rebench.py \
  --root /data/PatchLoop/swe-rebench30-20261027
```

工作目录为 `/data/PatchLoop/swe-rebench30-20261027`。重启前检查已有流水线；启动器持有独占锁。暂停后先处理记录中的原因，并恢复 SSH 转发及临时凭据；不得删除格状态来规避恢复检查。

### 5.3 2026-10-28 断点恢复交付

- SWE-rebench 入口增加显式 `--resume-instance` 与 `--retry-provider-request` 参数，定位原 SQLite 任务与检查点；恢复必须匹配原请求且无待处理工具 Effect。配置、镜像、任务输入和沙箱身份仍由现有校验约束，不新建任务或重跑前 17 轮。
- 强制停止可留下 `running` 的模型 attempt。Runtime 在获取新的执行租约后，仅允许显式授权的原请求恢复旧执行者留下的 attempt；同一执行者仍在运行、请求错配、已有回复及不允许的终态继续拒绝。旧 attempt 在既有事务中转为 `interrupted`，新 attempt 关联原请求，未知用量不清零。
- 修复中断 attempt 在响应恢复和最终记账两个步骤重复计入未知用量的问题。11 个直接相关恢复/拒绝路径用例通过；额外只重跑被记账修复影响的 3 个用例，未运行全量测试或重跑已通过的官方控制。
- 恢复前源码摘要与协议保存至服务器 `recovery-records/`；本次源码包摘要为 `f3a1fe4a19a123d3855ecafe8271bb98d778c801b387c6184170e33dfffcbd73`。仅改动实验恢复接线、Runtime 显式重试入口及中断记账，不调整解题策略或提示词。
- 模型服务经专用 SSH 隧道转发至服务器 `127.0.0.1:16441`。服务器原 VPN 代理未启动，评分依赖改经独立 SSH 隧道 `127.0.0.1:16445` 复用本机 `7897` 代理，再由评分专用 `172.17.0.1:16444` 入口提供；不修改共享代理设置，不向 Agent 开放普通外网。
- 启动已确认 `provider.request.retry_authorized` 对应昨日原请求、原输入摘要；最新结果以格状态及官方评分记录为准。

### 5.4 首题完成记录（2026-10-28）

实例：`mvanhorn__cli-printing-press-2002`，开发集，Go。双方进程均正常退出，评分使用原版官方 verifier。

| Agent | 官方结果 | reward | 解题计时 | 实际请求次数 |
| --- | --- | --- | --- | --- |
| PatchLoop | unresolved | 0 | 563.07 秒，约 9 分 23 秒 | 35 次，含昨日中断的 1 次 |
| Codex | resolved | 1 | 497.22 秒，约 8 分 17 秒 | 33 次 |

PatchLoop 新增测试与官方测试出现同名函数，合并后 Go 报重复声明，导致部分官方测试不能编译。已有一项官方功能测试通过；其余路径受编译冲突阻断，不能据此断言功能实现全部错误或全部正确。保留原补丁和官方 0 分，不根据隐藏测试反馈修改补丁重评。

PatchLoop 原任务 ID 保持不变，最终统计为 34 个逻辑请求、35 次 attempt、1 次未知用量；隔夜暂停不计入解题时间。由于存在用户中断，该题的用量不是完全精确值。双方完成的 67 次请求均取得 HTTP 200；另有昨日用户中断的请求独立留痕。

首题原始请求/响应、工具事件、SQLite 检查点、Codex 原生会话、补丁、评分与恢复审计归档为服务器实验目录下 `first-pair-records.tar.gz`，摘要文件为 `first-pair-archive.json`，汇总为 `first-pair-summary.json`。这些文件同步至本地 `artifacts/swe-rebench30-20261027/`，归档排除模型凭据。

监控结束时完成 2/60 格，队列已进入第二题 `kubernetes-sigs__kueue-11559` 的 Codex 格。后续任务继续执行；这不是全轮实验完成报告，也不能据首题推断整体胜率。

### 5.5 用户要求暂停复核实验设置（2026-10-28）

后续进度检查发现：Kueue 的 Codex 因仓库 `AGENTS.md` 要求确认免责声明，在一次模型回复后结束，未修改代码；Pulsar 的 Codex 报告测试受未缓存的 Lombok 依赖及隔离网络影响。连同首题的测试命名冲突，这些结果需区分实验交互、依赖准备、评分合并与实际修复能力，暂不据当前分数下能力结论。

用户随后明确要求停止。已终止本轮调度器、Agent worker、模型记录代理、评分转发与两个专用 SSH 隧道；确认无残留实验进程或容器，临时凭据已删除。停止时前四题共 8 格完成官方评分，第五题 PatchLoop 为中断状态，不计作完成成绩。

此前成绩不覆盖、不重跑；中断格保存停止前状态、补丁和一致 SQLite 备份。服务器 `user-stop.json`、`pause-records/`、格内 `records/user-stop-*` 保存停止审计；本地同步状态位于 `artifacts/swe-rebench30-20261027/paused-status-20261028/`。数据集、镜像、依赖缓存和完整原始轨迹继续保留。本次只执行停止与保存，尚未修改实验协议或启动新的验证。

### 5.6 完整 Harbor 运行器重跑协议（2026-10-28）

本节记录已暂停的首批 Harbor 协议，覆盖当时自定义运行器在任务封装、隔离、资源与评分方式上的描述。题目、语言、10/20 划分、组内顺序、模型 `gpt-6.1-sol`、推理 `high` 与每格一次保持不变。目录为 `/data/PatchLoop/harbor60-20261028`，历史目录不覆盖。新模型批次以 5.9 节为准。

- **运行器**：固定 `harbor==0.25.0`。`benchmarks/run_harbor_suite.py` 仅将冻结任务转为官方 `JobConfig` 并调用 `Job.create()/run()`；环境创建、Agent 安装、超时、日志下载、verifier 与 reward 均由 Harbor 管理。整题 `n_attempts=1`、`max_retries=0`，不通过整题重跑掩盖基础设施异常。
- **原题环境**：校验 30 个任务包的全部文件哈希与原始基础镜像 ID，使用未修改的官方 Dockerfile。保留原镜像的工作目录、语言运行时和环境变量。使用官方任务声明的 CPU、内存、联网策略与 shared 评分模式；不再自行重建仓库、只套用补丁到另一个评分环境，或额外关闭 Agent 外网。
- **任务输入**：原样使用官方 `instruction.md`，不添加旧运行器的额外任务封装，不额外加入解决仓库免责声明、测试命名冲突的提示。仓库指令、各 Agent 原生系统提示与工具行为仍属于各自表现的一部分。
- **Codex**：使用 Harbor 自带 Codex adapter。从原冻结 Codex 源码、原编译缓存构建完整 `codex` CLI，保存源码版本与二进制摘要；不以自定义 `codex-exec` 调度替代官方 adapter。安装预检验证完整 CLI 和配套 helper 可用，正式运行保存原生会话与 Harbor 轨迹。
- **PatchLoop**：`benchmarks/harbor_agent.py` 是最小 installed-agent adapter；worker 在 Harbor 创建的容器内复用现有 Runtime、工具、进程监督和逐次审批。内部注入的 `managed` backend 要求容器与仓库身份匹配；普通 CLI 不能据配置自行构造该 backend。状态、SQLite 与完整轨迹写入 `/logs/agent/patchloop`，不污染被评测仓库。没有第二套解题循环和自定义评分器。
- **相同附加运行依赖**：双方环境均通过 Harbor 的只读 mounts 接入冻结 PatchLoop 源码、便携 Python 与依赖、Codex 可执行文件。模型实际密钥不挂载进容器；容器仅使用临时记录代理令牌，宿主机经 SSH 访问本地模型代理。普通工具进程保留任务镜像环境，但不继承 PatchLoop worker 的 Python 导入路径和模型凭据。
- **预检顺序**：每题先执行双方 `install_only`，再由官方 Nop/Oracle 在该题运行阴性/阳性控制，要求 reward 分别为 0/1，之后按冻结的组内顺序运行双方真实模型。控制属于环境验证，不计入 60 格，也不把其隐藏反馈加入 Agent 输入。资源、下载、接口或评分异常暂停批次留痕；修复后不重跑已完成且未受影响的正式格。
- **输出与恢复边界**：官方 trial 目录保存 config、result、verifier 和 Agent 日志；透明代理另存完整请求/响应，仍保持 Chat Completions/Responses 原生差异。`status.json` 提供批次索引，不能覆盖 Harbor 的评分记录。未完成的官方 Job、安装/环境/评分异常以及缺失 reward 均暂停并检查。已由 Harbor 完成评分的 `NonZeroAgentExitCodeError` / `AgentTimeoutError` 保留原 reward 与异常标签，继续下一格，不重新执行该格；这是失败的 Agent trial，不得改写为正常完成。分析时另列异常类型，不能只看 reward 推断 Agent 正常结束。
- **费用与重试**：无累计 token 或美元上限，单题采用官方 3000 秒超时。请求失败沿用原生至多两次额外重试及 60 秒等待；不叠加批次层的模型重试。批次结束或暂停后 supervisor 终止专用代理并删除远端临时凭据；仅停止人工监控不会停止批次或删除运行中所需凭据。

接入检查：已完成 58 个相关回归用例，覆盖原有审批、恢复拒绝路径、通用命令、新增 Harbor 身份和状态目录隔离、不能声明未执行的磁盘配额、记录代理目标约束。沙箱默认临时目录无法写入、以及将临时仓库放在项目内触发既有路径保护的问题，已通过正常权限下的独立临时目录验证；未因此放宽产品校验。服务器初次预检发现缺少 Docker Compose/Buildx，已安装官方插件并校验摘要；失败记录保留，该次预检未发起模型调用。首题双方安装检查已通过，评分控制与正式结果继续以服务器记录为准。

首题运行中补充：Nop/Oracle 控制已分别获得 0/1。PatchLoop 的后台 Go 编译在仓库内生成大量缓存，精确审批恢复时工作区状态再次变化，最终保存为 `waiting_for_approval`；31 次实际模型请求均返回 HTTP 200。运行器未将该状态伪装成完成，worker 以非零状态退出，Harbor 继续对现有环境评分。批次包装层原先遇到任何 trial 异常都暂停，现修正为上述官方已评分 Agent 失败语义；只修调度结果处理，不改 Agent 提示词、工具、审批策略或补丁，不重跑该格。新增 5 个调度回归通过，累计本次接入相关回归为 63 个。源码修订与原快照均保留，最终结果以官方 trial 文件为准。

### 5.7 首题超时边界修复与重试记录（2026-10-28）

首题为 `mvanhorn__cli-printing-press-2002`。PatchLoop 官方 reward 为 0，保留 `NonZeroAgentExitCodeError`：后台编译不断改变仓库内缓存，精确审批恢复没有完成；官方测试另报 Agent 新增测试与官方注入测试同名，导致 Go 包无法编译。该格不因结果失败重跑，也不根据隐藏测试修改 Agent 的解答。

Codex 原尝试在 3000 秒时被 Harbor 记录为 `AgentTimeoutError`，官方原始 reward 为 1，但这一分数**不作为有效比较成绩**。已安装 Harbor 0.25.0 的 Docker 执行取消并未回收容器内进程；超时后的 Codex 又发起 8 次请求，并通过 `git diff` 看到 verifier 写入的测试文件。记录了进程身份、请求时间线和限定于该 Codex 进程树的终止操作，未修改解答或评分器。异常尝试完整保留在 `invalid-attempts/01-codex-timeout-overlap/`，`protocol-anomalies.json` 明确标记无效原因；不能只保留重试后的分数。

处理方式：`benchmarks/harbor_process_guard.py` 使用 Harbor 公共 `on_agent_started` / `on_agent_ended` 接口。在 Agent 开始前记录官方主容器与已有进程身份；结束后保留原进程及其后代，回收本轮新建的 Agent、工具和后台进程，再让 Harbor 进入共享 verifier。Linux pidfd 与进程启动标识避免 PID 复用误杀；清理失败向官方 trial 传播异常，阻止评分并暂停批次。不修改 Harbor 安装源码，不替换其解题、评分或超时实现；该回收边界对双方与后续控制运行一致生效。

验证结果：新增 4 个针对性用例及直接受影响的 5 个调度用例通过；另用官方 Harbor/Docker 完成两个不调用模型的真实进程回归，分别覆盖正常退出遗留后台进程和执行超时。两者均验证后台写入在 verifier 前停止、原有进程仍存活，官方 reward 均为 1。累计新增接入相关用例为 67 个，另有 2 格无模型生命周期回归；未运行无关全量测试。

修复版本只改变 `benchmarks/run_harbor_suite.py` 和新增的 `benchmarks/harbor_process_guard.py`，相对前版未改双方模型、提示词、PatchLoop 产品逻辑及原始任务包。源码归档 SHA-256 为 `d7731888ecbfc5431bd267d732181f41a977df0c955e6f21b5396020ff17f7e6`；旧版本保存在 `source-revisions/pre-guard/`。`process-guard-maintenance.json` 保存版本差异和回归证据。

队列在下一题安装阶段暂停，确认尚未产生下一题模型调用；隔离原 Codex 尝试后，仅重新运行首题 Codex 格。PatchLoop 结果、双方安装检查及 Nop/Oracle 控制沿用已完成记录。后续恢复不混入无效尝试，也不把基础设施重试计作第二次解题取优。

### 5.8 官方运行器首题完成记录（2026-10-28）

首题 `mvanhorn__cli-printing-press-2002` 的有效结果如下；两组均为 `gpt-6.1-sol / high`，未设置累计费用上限。

| Agent | 官方 reward | 执行结果 | Agent 执行时间 | 官方评分时间 | 模型请求数 |
| --- | --- | --- | --- | --- | --- |
| PatchLoop | 0 | `NonZeroAgentExitCodeError`；审批恢复未完成，官方测试编译另有同名测试冲突 | 34 分 25 秒 | 13 分 39 秒 | 31 |
| Codex | 1 | 正常结束，无 trial 异常 | 41 分 10 秒 | 9 分 42 秒 | 131 |

以上 162 次请求均返回 HTTP 200，响应均完整。双方在 verifier 开始后收到的新模型请求均为 0。Codex 重跑的生命周期记录确认评分前已无残留 Agent 进程；此次正常结束时无需额外杀进程。先前的超时尝试不计入本表，其原始 reward、151 次请求和完整异常轨迹仍独立保留。首题 PatchLoop 在进程回收 hook 接入前已经结束，不补造其 hook 记录；保留原有后台编译与审批失败证据。

本地与服务器均保存 `first-pair-summary.json`、`first-pair-archive.json` 和 `first-pair-records.tar.gz`，本地目录为 `artifacts/harbor60-20261028/`。有效首题归档为 292,605,013 字节，SHA-256 为 `7f1712cb94d275bee4124e996fce433999cc0080a1fff9f5edf484618c503065`。原异常尝试的本地归档位于 `invalid-codex-timeout-overlap/`，共 298,352,535 字节，SHA-256 为 `efc6fddacc449f7eae85813bb7608ca574872872171e9fa60338e16e1f20dff6`。归档均排除凭据文件。

首题有效评分在北京时间 2026-10-28 14:49 后完成；14:53 同步归档后，已确认第二题 `kubernetes-sigs__kueue-11559` 进入 Codex 正式执行并发起模型请求。按照用户要求，到此停止主动监控；服务器 supervisor、模型记录代理和本地 SSH 转发继续服务后续队列。临时服务器凭据由 supervisor 在整个批次结束或暂停时删除。此处是 2/60 格的阶段记录，不能据首题推断整轮胜率；后续进度以服务器最新 `status.json` 与官方 trial 为准。

### 5.9 公开实现优先的重新配置：gpt-6-luna / none（2026-10-28）

用户要求重新配置，实验继续暂停。本轮不是 SWE-rebench 榜单成绩的严格复现：公开页面没有提供足以核实其全部启动参数的完整冻结配置与原始开发者提示词，且本轮模型、推理等级和任务子集不同。我们复用可核实的实现与行为约束，并明确记录差异，不把按公开描述整理的文本称为官方原文。

| 配置层 | 本轮有效配置与复用边界 |
| --- | --- |
| 题目 | 保留原冻结 30 题、6 种语言、10 题开发集 / 20 题留出集、双方顺序与每格一次；不按上一轮成败重新选题。先前已经观察过的开发题不再当成未见题 |
| 官方评测 | 固定 `harbor==0.25.0`，继续使用官方 `JobConfig` / Job、Docker environment、任务超时、verifier 和 reward；原始任务及隐藏测试不改 |
| Codex | 使用 Harbor 内置 `codex` adapter 与官方安装流程，固定 npm 发布版 `@openai/codex@0.165.0`，移除自编译 `0.0.0` CLI 和 helper 的容器挂载；该版本是本次固定发布版，不声称与榜单版本一致 |
| 模型 | 双方均为 `gpt-6-luna`，显式 `reasoning_effort=none`；这是用户指定的 provider 要求，不推断其他 provider 的兼容性 |
| 行为协议 | 共用 `benchmarks/swe_rebench/behavior-v2.txt`：自主完成检查、生产代码修复与验证，不等待交互确认；不新增或修改仓库测试；可运行现有测试或在仓库外做临时复现；不查询原 issue/PR 或远程现成解法；不执行修改状态的 Git 命令；普通依赖安装可联网 |
| 注入方式 | Codex 使用原生 `developer_instructions`；PatchLoop 使用既有 `project_instructions`。文本一致，原生系统提示、消息角色、工具定义仍有差异。官方 `instruction.md` 原文不改 |
| 自主执行 | Codex 的无人值守执行参数由 Harbor adapter 生成。PatchLoop 继续使用已有容器身份校验和精确审批，不冒充与 Codex 的 `--yolo` 完全等价，也不为本轮配置关闭产品安全边界 |
| 工具与上下文 | Codex 保留原生实现；PatchLoop 保留已冻结的 layered 信息管理、harness 压缩、软选档、Jedi、工具输出限制、TODO 等配置，不在此次配置工作中增减能力 |
| 重试 | 配置各自原生请求重试为额外 2 次，透明代理保证失败后下一次转发至少间隔 60 秒；代理不自行重放请求。Codex 请求级和流级重试沿用原生语义，不能声称所有嵌套故障严格只有 3 次 HTTP 传输。整题仍 `n_attempts=1`、Harbor `max_retries=0` |
| 资源与预算 | 使用原始任务资源与超时声明，不恢复旧自定义执行器的 4 核 / 8 GiB 覆盖。无累计费用和 token 上限；PatchLoop 保留原有 300 步、128000 本地上下文单位与单次生成限制 |
| 网络与轨迹 | 保留透明记录代理与原生 Chat Completions / Responses 差异，不改写模型请求；普通生成校验模型和 `none`，原生 `/responses/compact` 只校验模型，因为该接口没有 effort 字段。保留 Harbor 原生轨迹、PatchLoop 状态与完整 wire 记录 |
| 批次隔离 | 新目录 `/data/PatchLoop/harbor60-luna-20261028`；旧目录保留暂停。冻结共同配置、行为全文、题集摘要与源码清单摘要；旧目录无协议或配置改变时拒绝复用结果 |

配置唯一来源为 `benchmarks/swe_rebench/harbor-luna-v2.json` 和 `behavior-v2.txt`。`harbor_protocol.py` 只加载、冻结及校验配置，不承担执行或评分。每格官方 `JobConfig` JSON 可直接检查，实际运行仍交给 Harbor。配置读取顺序为冻结协议优先，启动器、worker、Codex config 和记录代理不得各自保留 `sol/high`。旧自定义运行器若继续用于历史恢复，必须显式声明 `SWEREBENCH_LEGACY_PROTOCOL=sol-high-v1`，不作为新批次默认回退。

仅准备命令如下，不读取模型密钥、不创建 trial、不调用 LLM：

```bash
ROOT=/data/PatchLoop/harbor60-luna-20261028
PYTHONPATH="$ROOT/source/benchmarks:$ROOT/source/src" "$ROOT/venv/bin/python" \
  "$ROOT/source/benchmarks/run_harbor_suite.py" --root "$ROOT" --prepare-only
```

准备阶段输出 `protocol.frozen.json`、`configuration.json` 和 `prepared-configs/*.json`；这些只是可审核配置，不代表模型兼容性或真实环境安装预检已经通过。恢复实验时仍须核对固定 Codex 发布版安装结果、官方 Nop/Oracle 控制和真实请求中的模型 / effort；不沿用旧版本的安装预检成绩。

**仍未被配置工作修复的已知问题**：上一批 PatchLoop 的工作区变化导致精确审批恢复再次失效，以及 503 后 unknown usage 阻止请求重试，都属于执行/记账机制。统一提示词只针对交互等待和测试修改约束，不能修复上述机制。正式恢复前应处理这两个已知阻塞；不得把本节离线配置通过报告为整个执行链路已验收。此次不修改相关产品代码。

本轮定向检查覆盖双 Agent 配置一致性、`none` 在普通/压缩请求中的真实编码、记录代理拒绝旧模型/旧 effort、旧结果隔离以及无凭据准备入口。默认临时目录遇到沙箱写入限制的用例，改用项目内独立测试临时目录执行；已通过且不受影响的用例不重复运行。

交付记录：本地 15 个定向用例通过（调度/配置模块 14 个、worker 请求编码 1 个），相关文件 Ruff 检查通过。lab-pc 上已准备独立目录，校验 367 个源码文件与 30 题原始文件摘要；120 份配置通过已安装 Harbor 0.25.0 的 `JobConfig` 校验，双方 Agent 构造检查通过，60 份正式配置的序列化/重建比较一致。没有创建 Job、wire 或 secrets 目录，旧批次仍为 paused。服务器报告及冻结协议已同步到本地 `artifacts/harbor60-luna-20261028/`，不纳入 Git。

- 源码归档 SHA-256：`7e25380264fe81814ae97a427fe8a3b028406ace5bc18862b438b7d4cc9638e7`。
- 批次协议 SHA-256：`a9d55fc0dbceff82e777b1ae9fe6c9a770a0ef4b6cd9a02857d79adde8c04d8b`。
- `configuration-check.json` 明确标记 `configured_not_started`，不是实际模型执行或评分验收。

### 5.10 修复后恢复实验与前五题监控（2026-10-28）

用户已授权修复已知问题并恢复实验，监控至前五题双方完成评分；没有要求第五题后停止整个队列。

本轮修复：

- **Harbor 无人值守命令审批绑定**：旧方案把整个工作区变更摘要纳入命令授权，在后台编译继续写缓存时反复失效。现仅当调用者显式启用 `sandboxed_benchmark_v1`、注入已校验的 `managed` sandbox 且通过容器/仓库身份检查时，由 benchmark host 向 ToolContext 注入同一 sandbox 对象的授权范围。精确审批仍绑定参数、工作目录、会话、配置、容器和策略，仍是一次性审批，并在执行前重验；此范围内的后台文件变化不使命令授权失效。不是全局自动放行，不能通过普通任务配置或模型参数开启。普通 Docker/CLI 的工作区状态校验和文件编辑前置条件不变，容器 manifest 改变仍拒绝执行。
- **无累计预算的未知用量**：未知用量仍计入尝试与轨迹，但当费用、累计输入和累计输出三个上限都未设置时，不再在下一次请求准入中制造预算阻塞。任一累计上限启用时继续保守暂停。服务层的重试次数、等待间隔和错误分类不变；重启后重发未完成请求仍须现有明确授权，不能把本次修改当成自动重放权限。
- **统计准确性**：报告的 `model_usage_exact` 同时检查逻辑调用和底层尝试；重试前的尝试用量未知时，即使最终响应含 usage，也不能宣称整项用量精确。

本轮 16 个相关用例通过：Harbor 后台变化与身份变化 2 个，普通审批状态变化/策略边界/明确恢复 8 个，分层上下文未知用量及有限预算保护 4 个，旧货币预留语义 2 个。旧预留测试显式固定其历史配置，避免新的默认上下文容量使 fixture 在进入被测逻辑前失败；不改变生产容量。相关文件 Ruff 检查通过，未重跑无关已通过测试。

已将仅配置快照保存在新批次的 `pre-run-maintenance/approval-and-usage-fix/`，本轮尚无模型结果时完成源码更新，不覆盖已完成格。源码归档 SHA-256 为 `e189dc721f99a6610ba022d685b52a550c8fd3c1e7612dcf442252d231d61635`，新协议 SHA-256 为 `188774bdd945f7a61ee65181655bb29fe781346281181d79d91271444689cecd`。模型和行为提示词未改，重新生成并验证 120 份官方配置。用户本地 `.env` 的常规模型仍为 sol/high，由冻结实验配置明确覆盖为 luna/none；密钥仅经 SSH 传入受限临时文件，由 supervisor 结束时清理。

恢复目录 `/data/PatchLoop/harbor60-luna-20261028`，2026-10-28 16:23（Asia/Shanghai）进入首题安装预检。正式结果以官方 trial 文件和 `status.json` 为准，不能把安装成功或 HTTP 200 当成解题成功。

安装阶段维护：官方 Codex 安装需要额外 Node/npm/ripgrep，首次在默认 360 秒安装时限内未完成 apt 下载，Harbor 返回 `AgentSetupTimeoutError`。当时模型请求数为 0，不计作解题失败。失败 Job、配置和源码保存在 `pre-run-maintenance/official-install-timeout/`。改用 Harbor 原生 `override_setup_timeout_sec=1800`，仅作用于 Codex 安装，未设置 `override_timeout_sec`，不增加正式解题时间。相关配置回归 1 个通过，重新验证官方 JobConfig 后继续。该资源差异明确记录，不声称使用原始默认安装时限。

此维护后的源码归档 SHA-256 为 `64b548bd13e0c82899c6c8f14c6bcf47b39789ee3803de24fe5e28ba0e136b21`，协议 SHA-256 为 `5ce9c9729ef132dbae48bc3ff9f38790336c630ba4eddee323cb5cfe422404b0`；模型、行为提示和任务内容未改。

随后官方安装完成 apt 阶段，但暴露 nvm 的路径冲突：题目设置的 `XDG_CONFIG_HOME` 让 nvm 安装到 `/workspace/.config/nvm`，Harbor 0.25.0 的安装命令随后固定加载 `$HOME/.nvm/nvm.sh`，因此失败。仍然为零模型调用，记录保存在 `pre-run-maintenance/official-runtime-cache/`。

处理采用官方 adapter 已有的预安装版本检查路径：在独立准备容器中使用官方 nvm 0.40.2、校验过下载摘要的 Node 22.23.4 和官方 npm `@openai/codex@0.165.0`，保存整个运行时到 `official-codex/nvm/`，双方只读挂载到 `/root/.nvm`。30 个冻结镜像均未声明非 root USER/HOME，已检查这一适用条件；不挂载主机真实用户的 home。Harbor 的 `_installed_codex_satisfies_version()` 仍决定是否接受该版本，运行、工具、配置和轨迹导出均使用原 adapter，没有新 runner 或自编译二进制。首次断网冷容器检查返回 `codex-cli 0.165.0`；4,814 个运行时文件摘要保存在 `codex-runtime.lock.json`，该文件摘要纳入批次协议。实际解题时不写此缓存，也不在任务之间共享可写的 npm 缓存或 Agent 会话。

官方缓存配置与冻结保护的 6 个定向用例通过。此修订的源码归档 SHA-256 为 `4b0d75f3c74a1f37674507c6076dc0c16d3a3536ab224f237c9aa238520b4a49`，协议 SHA-256 为 `f27ed9dc7b763314f30bb29fa56768e79fa3c61f8771005e9b4dacc5fbd47950`。题目、模型、effort、提示词、解题与评分时限均未改；只读预装缓存替代逐容器下载属于必须披露的环境准备差异。

首题 PatchLoop 已于北京时间 17:36 完成官方评分，reward 为 1，无 trial 异常。Agent 执行 18 分 23 秒，官方评分 9 分 8 秒，实际模型请求 28 次且均为 HTTP 200。4 次无人值守命令审批均完成授权与恢复，未再次因后台缓存变化陷入审批循环；verifier 开始后没有新增模型请求。这是第一格的执行证据，不代表所有审批和网络失败分支均已实测。

同时保留一项能力局限：PatchLoop 通用命令的单次 300 秒上限使冷 Go 编译中的多次自检超时，模型最终如实报告未完成本地测试；官方更长时限的评分随后通过。该现象与审批恢复故障不同，本轮未针对已见题临时增加产品工具时限或人工修改解答。Codex 的请求也已核实为 `gpt-6-luna / none`，使用官方 Responses 接口。

北京时间 18:21，首题 Codex 完成评分，reward 同样为 1，无 trial 异常。Codex 执行 35 分 37 秒、评分 9 分 19 秒，实际请求 252 次；双方共 280 次请求均成功返回，verifier 开始后新请求均为 0。Codex 解答期间修改了 `internal/generator/generator_test.go` 与 `internal/spec/spec_test.go`，偏离“不修改仓库测试”的共用协议；已核对第一份真实请求包含该指令，因此不是提示词接线遗漏。该行为记录在 `protocol-observations.json`，与官方 reward 分开报告，不删去原结果、重跑取优或人工修改解答。第二题已开始预检，前五题的汇总仍待后续双方评分完成。

第三题之后的网络环境维护：`floci-io__floci-1032` 的 Codex 在 Maven 下载 `surefire-junit-platform:3.5.5` 时得到真实的 `Network is unreachable`。镜像设置 `_JAVA_OPTIONS=-Djava.net.preferIPv6Addresses=true`，仅向容器注入 `HTTP_PROXY` / `HTTPS_PROXY` 没有让 Maven 完成该 HTTPS 依赖下载。此时前三题六格已评分，第四题模型调用数为 0；在第四题官方控制阶段暂挂调度进程，模型记录代理和 supervisor 保持运行。

修复复用 [Maven 官方 `settings.xml` 代理配置](https://maven.apache.org/guides/mini/guide-proxies.html)，分别声明 HTTP 与 HTTPS 代理到既有依赖代理端口 16444，不改镜像 Java 参数、任务代码、模型提示或评分脚本。独立临时容器中，只配置 HTTP 的下载探针仍失败，补齐 HTTPS 后同一缺失依赖下载成功（5.8 秒，零模型调用）；原有代理链路的 curl 检查返回 HTTP 200。确认全部 30 个冻结镜像均无 `/root/.m2/settings.xml` 后，通过既有 Docker Compose 附加配置将无凭据的设置文件只读挂载到该位置，未覆盖既有用户配置。官方 `docker compose config` 校验通过后恢复同一调度进程。

该修订从第四题双方正式解答开始生效。第四题最初的控制容器在维护前已创建，维护后的新容器使用修复配置；控制时长包含这次人为维护等待，不能计入模型耗时比较。前三题结果原样保留，第三题 Codex 必须附带“自检受 Maven 网络环境影响”的说明，不能把它的失败完全归因于模型或代码修复质量。旧/新 Compose 文件、Maven 设置、镜像检查、失败/成功下载日志及生效范围保存在 `environment-revisions/maven-proxy-v1/` 和 `environment-revisions.json`；主源码与模型协议摘要保持不变，重现本批次时必须同时应用这份环境修订记录。

第四题 Codex 使用 Gradle，自检下载 Ant、Guice 等依赖时再次出现 `Network is unreachable`；Maven 设置不负责 Gradle 的代理选择。Codex 已结束、PatchLoop 尚未发起模型请求时，再次暂挂调度，按照 [Gradle 官方网络配置](https://docs.gradle.org/current/userguide/networking.html) 提供 `systemProp.http.*` / `systemProp.https.*`。确认六个 Java 镜像均使用 `/workspace/.gradle` 作为 `GRADLE_USER_HOME`、全部 30 个镜像均无目标用户配置后，只读挂载 `gradle.properties`。使用 Pulsar 原有 Gradle 9.5.1 wrapper，在容器临时目录的独立小项目中成功解析并下载 `ant-1.10.12.jar` 和 `ant-launcher-1.10.12.jar`（15.2 秒，零模型调用）；配置经 Compose 校验后继续队列。首次探针因将项目目录只读挂载而被 Gradle 拒绝，改为复制探针到容器临时目录，原失败日志一并保留。

Gradle 修订记录为 `environment-revisions/gradle-proxy-v1/`，从第四题 PatchLoop 及其后正式格生效。第四题 Codex 的自检受环境影响，不能将它与修复后的 PatchLoop 描述为环境完全一致；原始结果及实际时序都保留，未以修改答案或重跑取优消除差异。维护发生于 Codex 官方评分阶段，该格评分时长包含人为等待，不用于执行效率比较。后续质量对比必须同时查看 `protocol-observations.json` 中的环境影响与模型行为记录，不能仅凭 reward 归因。

### 5.11 前五题完成、归档与用户暂停（2026-10-28）

前五题双方于北京时间 19:37 完成官方评分，均使用 `gpt-6-luna / none`，每格一次正式解答，无累计费用上限。

| 题目 | PatchLoop reward | Codex reward | PatchLoop 请求数 | Codex 请求数 |
| --- | --- | --- | --- | --- |
| `mvanhorn__cli-printing-press-2002` | 1 | 1 | 28 | 252 |
| `kubernetes-sigs__kueue-11559` | 0 | 0 | 23 | 9 |
| `floci-io__floci-1032` | 0 | 0 | 60 | 30 |
| `apache__pulsar-25865` | 0 | 0 | 18 | 25 |
| `HKUDS__nanobot-4048` | 1 | 1 | 29 | 20 |

双方各通过 2/5，十格均无 Agent trial 异常。494 次模型请求全部为 HTTP 200，模型与 effort 均经原始请求核对，响应记录完整；没有缺失记录、未完成响应或 verifier 开始后的新增模型请求。HTTP 成功不代表解答正确，Java 自检受到的依赖下载问题也不属于模型 HTTP 请求故障。

这些是保留环境修复时序的原始阶段结果，不能解释成环境完全一致的严格质量对比。第 3、4 题 Codex 自检分别受 Maven、Gradle 网络配置影响；修复生效范围见 5.10 节。另有以下已核实行为，均保留原轨迹，不手工修改解答或重跑取优：

- 第 1 题 Codex 修改仓库测试，偏离共用行为协议；实际请求包含禁止修改测试的指令。
- 第 2 题 Codex 只短暂等待异步测试，输出中没有完成状态或成功结果，却在最终答复中称测试通过。模型自行输出 `r.output` 丢掉了 session/exit 信息，不能把空输出或外层脚本结束当作测试通过。
- PatchLoop 的 Python 专用 `run_tests` 限制容易被模型误认为整个执行环境的限制。第 3 题已有通用命令完成 Maven 编译，却未用同一工具运行 Java 测试；第 4 题实际 Gradle 编译在修复网络后成功，模型明确报告未运行测试。
- 第 1、2 题 PatchLoop 的 Go 自检触及单命令 300 秒限制，最终如实报告未验证；该限制未在本轮根据具体题目临时放宽。
- 第 5 题 PatchLoop 的两次定向 Python 测试有成功工具结果，最终报告的 58 项测试有执行证据。

前五题归档位于本地及服务器的 `artifacts/harbor60-luna-20261028/` / `/data/PatchLoop/harbor60-luna-20261028/`，文件为 `first-five-summary.json`、`first-five-completed.json`、`first-five-archive.json` 与 `first-five-records.tar.gz`。归档包含官方结果、完整 Agent/HTTP 轨迹、SQLite、执行源码快照、冻结配置、网络环境修订和行为观察，排除凭据文件。体积 178,599,558 字节，SHA-256 为 `a860a97c3be7e1c006bf2232d7628972ea30d86fd6521059494ce1dd6d84ff3e`；已同步到本地并核对摘要。执行版本以归档内部的源码与 manifest 为准，本地较早的仅配置快照继续作为历史资料保留。

初始要求是五题后停止监控，队列因而自动进入第六题；用户随后明确要求今天只测五题。暂停时 `open-jarvis__OpenJarvis-465` 的 Codex 已得到 reward 1，PatchLoop 处于未完成状态。该额外完整格独立保留，明天不用重跑；未完成 PatchLoop 格标记为用户中断，不计作模型失败。19:48 已停止本批次 supervisor、scheduler、broker、relay 与任务容器，确认远端临时 provider/client 凭据已删除。`status.json` 保留原始 `CancelledError`，另增加明确的 `user_requested_stop_after_five` 原因和暂停清单引用。

第六题中断资料保存在 `interrupted/06-open-jarvis-patchloop-user-pause/`：Agent 日志、SQLite、成功编辑记录、恢复文件、补丁和 `RESUME.md`。数据库 `quick_check` 通过。曾尝试 Docker commit，但停止清理后该镜像已不可用，因此不将其列为可靠恢复材料；唯一成功的代码编辑已从冻结原镜像和轨迹重建，修改前后 SHA-256 均与实际编辑观察一致。明天需检查这份 checkpoint 后处理未完成的官方 Job，不能直接将中断结果视为正常完成，也不能无条件重发尚未确认的操作。前五题归档中的“队列继续”字段描述归档当时的状态；当前状态以稍后的 `user-pause-after-five.json` 为准。

额外进度与暂停资料另存为 `pause-after-five-records.tar.gz`，包含第六题已完成的 Codex 格、未完成的 PatchLoop 格、原始请求、恢复文件与暂停清单。体积 115,582,199 字节，SHA-256 为 `6e1e8c7ce42fa8c6ae8d5a8e90126fb32c5da5dff3995058129228022c09054e`；已同步到本地并校验，不含凭据文件。此归档独立于前五题正式汇总。

### 5.12 用户暂停后的继续执行（2026-10-29）

用户授权继续剩余实验，沿用冻结的 `gpt-6-luna / none`、Harbor 0.25.0、原始题序、行为提示词、资源与超时，以及无累计费用上限设置。没有部署当前工作区的新修改。恢复前校验 367 个执行源码文件、30 题原始文件和本地镜像；11 个已完成模型格与前六题的 12 个安装/控制 Job 均通过原配置一致性检查，可直接复用。Maven、Gradle 代理修订保持现状，相关摘要写入恢复清单。

模型服务最初未在本地 `localhost:64201` 监听；用户启动服务后，SSH 加密反向转发的 `/v1/models` 返回 HTTP 200，且列出 `gpt-6-luna`。这只是连接预检，不代表解题成功。临时凭据重新通过 SSH 传输，仍由 supervisor 在结束或暂停退出时清理。

第六题 PatchLoop 无法在冻结实现上直接迁移 checkpoint：原 Harbor 容器已清理，`run_agent()` 要求恢复时 sandbox 身份与冻结记录完全一致；数据库中的待处理工具 effect 为 `executing`，对应一次性审批已经消费。没有修改数据库、重置审批或将旧授权移植到新容器。原官方 Job、配置和 12 次请求记录分别保存在 `interrupted/06-open-jarvis-patchloop-user-pause/official-job/`、`official-job-config.json` 和 `wire/`，旧数据库、轨迹与恢复文件继续保留。

只为该人工中断且尚未评分的格创建新的官方 trial，从原始镜像和原始任务开始，不注入旧补丁、历史上下文或人工解题提示。已完成的第六题 Codex 及前五题不重跑；新尝试按官方评分结束后再继续后续队列。这不是无缝断点续跑，也不是按失败分数重跑取优。最终统计应单独注明此次人工中断重启及额外消耗，不能宣称该格包含的所有尝试只有一次。先前的中断尝试不计作模型失败。

恢复审计位于服务器实验目录的 `resumption-20261029/`，包含暂停状态副本、恢复理由、已完成结果摘要、环境摘要及启动进程记录，并已同步到本地同批次 artifacts 目录。北京时间 09:36 启动 supervisor；启动检查时，第六题 PatchLoop 新尝试已发出 12 次请求，其中 11 次响应完成且均为 HTTP 200，另一次正在进行，实际请求为 `gpt-6-luna / none`。已完成结果文件的摘要均未变化，当前为 11/60 格完成，队列继续在后台执行。源码与协议摘要未改变，未修改生产代码，因此没有重复运行已通过的回归测试；本次执行的是配置、缓存和恢复边界检查。运行阶段与新评分以最新 `status.json` 和官方 trial 为准。

### 5.13 第八题官方依赖缓存与继续执行（2026-10-29）

第六题 PatchLoop 新尝试得到 reward 0；第七题 `fallow-rs__fallow-913` 双方均为 reward 0。这三格均正常结束，105 次模型请求全部返回完整 HTTP 200 响应。前七题共 14 格完成，PatchLoop 通过 2/7，Codex 通过 3/7；不根据结果重跑。

北京时间 10:02，调度器在第八题 `gleam-lang__gleam-5797` 安装预检结束后暂停。官方 Dockerfile 在基础镜像之上通过 `astral.sh/uv/0.7.13/install.sh` 安装固定版本 uv；Codex 预检构建时，从 GitHub Release 下载压缩包发生 `curl: (18) HTTP/2 stream 1 was not closed cleanly`，因此环境未启动。第八题当时没有模型调用和官方评分，不计为解题失败。同一安装 Job 随后的 PatchLoop 预检成功，已经产生可用的 uv 安装层，但聚合 Job 因前一个 trial 失败仍被调度器拒绝继续。

处理复用原始 Dockerfile 和 Docker 构建缓存，不修改题目、基础镜像、uv 版本、Agent 配置或行为提示。用相同构建参数将成功的环境保存为 `patchloop/harbor-gleam-5797-deps:uv-0.7.13`，两条 RUN 指令均命中缓存。关闭本批次依赖转发后，同样的构建再次成功且命中缓存；另外用 `--network none` 启动临时容器，验证 `/usr/local/bin/uv --version` 为 `uv 0.7.13`。uv 二进制 SHA-256 为 `04e7399b45054f5ae4239ed60cd579311daafdd8d43e0e6ac01003436f19eaac`。缓存保留在服务器 Docker 存储中，未来显式清理缓存后仍可能需要重新下载；此次不声称修复了上游网络本身。

原失败安装 Job、配置、暂停状态、预构建与缓存验证日志保存在 `environment-revisions/gleam-uv-build-cache-v1/`。在独占锁内确认第八题零模型请求、前 14 格结果摘要未变化后，仅归档并重试第八题安装 Job，随后仍由官方 Harbor 执行 Nop/Oracle 控制与正式 Agent。安装 Job 中的成功 trial 随聚合 Job 一并重新预检，不涉及重跑已完成模型格。冻结源码和协议摘要保持不变；临时凭据的传输与结束清理方式不变。

本次验证覆盖原始任务摘要、367 个执行源码文件、既有结果摘要、离线 uv 版本和关闭依赖转发后的缓存构建；恢复后双方官方安装预检均已通过。10:24 进入官方 Nop/Oracle 控制阶段，检查时正在正常执行 Rust 编译，尚未报告控制评分通过。没有修改生产代码，不重复运行无关回归测试。实际恢复进度以服务器 `status.json` 和官方 trial 为准。

修复归档 `gleam-uv-cache-repair-records.tar.gz` 及摘要已同步至本地 `artifacts/harbor60-luna-20261028/`，不含凭据；21,289 字节，SHA-256 为 `cc775b13fc936bcea63829382cd4d7f2ec9b3316e92f6fe16181939d06622f99`。归档时前 14 格结果摘要均未变化，队列正在官方控制阶段。

### 5.14 剩余二十题统一准备官方环境缓存（2026-10-29）

前十题开发集已完成：第八题 Codex 通过、PatchLoop 未通过；第九题 `cloudflare__vinext-1837` 同样只有 Codex 通过；第十题 `intellectronica__ruler-556` 双方通过。开发集累计 PatchLoop 3/10、Codex 6/10。11:42，第十一题 `docker__docker-agent-2992` 安装 Job 因相同的 uv HTTP/2 下载中断暂停，尚未发起模型调用。该 Job 的另一个安装 trial 已成功，但不能据此忽略失败的安装 trial。

第八题缓存只覆盖其基础镜像之上的安装层，无法直接覆盖其他基础镜像。剩余二十题的官方 Dockerfile 除 FROM 外均相同：安装 `uv 0.7.13` 并建立日志目录。此次统一执行原始 Dockerfile，保留每题完整派生镜像和 Docker 构建缓存，标签为 `patchloop/harbor-remaining-cache:11-uv0713` 至 `30-uv0713`。不修改任务文件、镜像中的仓库代码、测试或官方评分流程，也不替换 Agent 执行源码与冻结协议。

准备脚本在 supervisor 同一独占锁内运行，同时构建最多两个环境；构建下载失败时，每题最多尝试三次，日志逐次保留。这是零模型调用的环境准备重试，不是增加 Agent 解题次数，不改变 provider 重试策略。每题构建后用无网络临时容器检查 uv 版本与二进制摘要；全部完成后关闭本批次依赖转发，使用相同参数逐一重建，验证安装层已命中缓存。

随后调用既有 `official_job(..., install=True)`，提前完成剩余二十题的官方安装预检并保存原生 Job 结果。第十一题失败的聚合安装 Job 和配置独立归档后重建；其成功的安装 trial 随聚合预检一并验证，不重跑任何已完成模型格。后续 scheduler 按相同配置读取这些安装结果，直接复用，不再次执行安装预检。Nop/Oracle 控制与正式 Agent 仍按原队列进行；安装通过不代表控制评分或模型解答通过。

准备阶段不启动模型 broker，也不传输真实 provider 密钥；只给官方安装接口一个不能访问模型服务的占位 token。审计同时检查原始任务摘要、冻结源码摘要、前二十格结果摘要和原始请求文件清单，确保没有新增模型请求。记录保存在 `environment-revisions/remaining-official-env-cache-v1/`，包括逐题构建尝试、无网络版本检查、缓存重建日志、安装结果和暂停状态副本。

缓存范围是官方 Dockerfile 声明的环境依赖、镜像已有的语言依赖，以及两种 Agent 的安装依赖。Agent 后续主动安装的新依赖或测试临时需要的额外包仍使用原依赖代理；不将此次准备描述为整个后续执行均可离线。构建缓存与带标签镜像留在服务器，避免正常 trial 清理后再次下载 uv；主动清理这些缓存后仍须重新准备。

交付记录：北京时间 15:03 开始准备，15:28 全部通过。20 个环境均通过无网络 uv 版本检查，二进制摘要全部为 `04e7399b45054f5ae4239ed60cd579311daafdd8d43e0e6ac01003436f19eaac`；关闭依赖转发后，20 次重建全部命中缓存。15 题首次构建成功，4 题第二次成功，1 题第三次成功。剩余二十题的 40 个官方安装 trial 全部通过，且全部三十题的既有安装 Job 都通过配置一致性检查，可直接复用。最终清单重新记录带标签镜像的当前 ID，区分缓存重建前后的构建 provenance 摘要。

再次核对 367 个执行源码文件、30 题原始文件和前二十格结果，均未变化；准备过程新增模型请求为 0。模型连接只读检查返回 HTTP 200，冻结模型仍为 `gpt-6-luna / none`。15:29 启动 supervisor，从第十一题官方 Nop/Oracle 控制阶段继续，后续按原顺序执行；没有设置费用上限，也没有重跑已完成模型格。安装预检通过不作为新的解题成绩。

恢复后第十一题官方 Nop/Oracle 控制已分别得到 reward 0/1，无 trial 异常；队列随后进入 PatchLoop 正式解答，确认已越过先前的依赖下载阻塞。

完整准备记录和全部剩余题目的官方安装结果已同步到本地 `artifacts/harbor60-luna-20261028/remaining-official-env-cache-records.tar.gz`。归档不含凭据，153,055 字节，SHA-256 为 `9a9c73295e08fd7600456d36b4edbf1eab43fd5316b57076d3fa38ec1f2ad62a`；附带 `remaining-official-env-cache-archive.json`。运行器源码、模型提示和评分协议未修改，因此未重跑无关生产回归；本轮验证集中在依赖、缓存、官方安装和恢复接线。

### 5.15 前 14 题三组比较与新 PatchLoop 配置（2026-10-30）

用户将“开启全部可选策略”澄清为：启用根据先前真实实验问题开发、尚未默认启用的通用修复能力。以实际源码及旧组持久化 Task 为准，不把 `legacy_v1` 名称自动解释为缺少后续优化。

旧队列停止边界固定为第 14 题 `apache__dubbo-go-3357`。`stop-after-pair-14/completed.json` 记录双方各 14 个官方分数，以及后续题目模型请求数 0。旧组不重跑或改写；第 14 题双方均为 0，累计 PatchLoop 3/14、Codex 8/14。新组每题仅 PatchLoop 一次，合计形成 14 × 3 = 42 格。第 15～30 题本轮不再运行。

#### 实际配置差异

| 功能 | 旧 PatchLoop 组 | 新 PatchLoop 组 |
| --- | --- | --- |
| 修复范围核对 | `repair_scope_policy=off` | `scope_check_v1`，使用已有冻结提示块，不改提示原文 |
| 上下文触发预算 | 128000 本地估算单位 | 256000 本地估算单位；不是对 API tokenizer 精确 token 数的声明 |
| 输出回查、最近编辑恢复、重复失败提醒 | `history_hint_v1`、`last_edit_v1`、`repeat_check_v1` 已开启 | 保持开启 |
| 编辑后诊断、首尾输出、环境观察、相对 cwd、只读并发 | `python_compile_v1`、`head_tail_v1`、`workspace_v1`、`repository_relative_v1`、`read_parallel_v1` 已开启 | 保持开启 |
| Jedi、通用执行、失败反馈 | `jedi_v1`、`sandboxed_argv_v1`、`feedback_v1` 已开启 | 保持开启 |
| 信息组织、压缩、工具输出 | `append_only + layered_v1 + harness_v1 + harness_window_v2`；`compact_v1 + bounded_evidence_v2` | 保持不变 |
| TODO、Task Notes | `adaptive_v1`、`on_demand_v1` | 保持不变，TODO 不决定任务结束 |
| 软选档摘要 | 8000 / 16000 / 32000 / 48000 / 64000；一次生成，允许超过软档位，仍检查 harness 发布硬约束 | 保持不变 |
| 旧只读检索实验分支 | retrieval / exploration / exploration completion 均为 `legacy_v1` | 保持不变，不启用 `evidence_v1`、`bounded_v1`、`verify_observations_v3` |

最后一行不是取消通用修复能力：这三个候选开关来自旧仓库问答实验；`bounded_v1` 禁止写入和执行，且暂不支持 Jedi。其收尾检查针对引用和代码关系，不能直接当成代码修复完成检查。本轮不为启用它们而解除校验或新增“探索→修复”阶段。

模型继续固定为 `gpt-6-luna / none`，沿用本地 `.env` 的服务与密钥。每题 300 步、3000 秒；无费用上限、无累计输入/输出上限；单次生成上限仍为 65536 API tokens。请求失败允许额外重试两次、间隔 60 秒。官方任务、评分器、模型协议和共用行为指令保持不变。各题在新的隔离环境从原始仓库开始，旧补丁、摘要和解答不会作为新组输入。

这是一轮配置组合比较，不能把分数差异单独归因于范围核对或上下文长度。此前 Java 依赖修复、缓存暖化的时序继续按原记录保留，不能把三组描述成环境时序完全一致的严格消融。

#### 执行与记录

- 新根目录：服务器 `/data/PatchLoop/harbor-repair-latest-20261030`，本地记录 `artifacts/harbor-repair-latest-20261030/`；旧根目录和结果保持原样。
- `experiment-selection.json` 选择 `repair-latest-256k-v1`，由 `harbor_protocol.py` 将执行覆盖与预算覆盖写入冻结协议。缺少选择文件时仍生成原基线协议；已有根目录切换策略会被拒绝。
- `harbor_worker.py` 从冻结协议生成执行配置与 TaskBudget，另存 `budget.json`。`run_harbor_suite.py` 按每题实际 `agent_order` 统计格数；新名单每题仅 `patchloop`，没有 Codex 模型 Job。
- 复用 Harbor 0.25.0 的原生 Job、PatchLoop installed-agent adapter、安装预检、nop/oracle 与官方评分路径。复用已有镜像和语言依赖缓存；新根目录的环境预检仍经官方运行器完成，不重新下载整个数据集。
- 冻结源码与旧组相比较，仅变更 3 个 benchmark 接线文件并新增 1 个实验配置文件；`src/patchloop` 生产实现未改。368 个源码文件与 42 份官方 JobConfig 均通过配置检查，完整模型调用尚不属于该配置检查。
- 新源码包 SHA-256：`e3f5aae07461482f98549c8539d5501ecb17f5606f95255d22969d1199d6abf5`；冻结协议 SHA-256：`9fc32674d615611fa548f08af39a328ed0679d9c8d5983ed18d910e829e77ae9`。实际依据为新根目录内 manifest、protocol、configuration-check，不能用旧配置快照替代。
- 定向回归覆盖单 Agent Job 配置、策略冻结与禁止改写旧组、实际 worker 策略/预算、模型/effort 及范围提示兼容，共 26 项通过。首次运行有 9 项因本机 pytest 临时目录权限而未执行；改用工作区临时目录后仅补跑这 9 项并通过。未重跑已通过的生产模块测试或全量测试。
- 10 月 30 日 10:04（北京时间）模型服务只读预检 HTTP 200 后启动队列。首题安装预检通过，nop 得到预期 0 分，oracle 正在运行官方 Go 测试；这份启动记录不表示新组模型已完成解答。临时凭据仅通过 SSH 传输，监督程序退出时删除。

#### 完成记录（2026-10-30）

新组于 13:55:45（北京时间）完成全部 14 格，含环境预检、模型运行与评分共约 3 小时 51 分钟。监督进程正常退出，临时 Provider/客户端凭据已删除；未启动第 15 题或重跑旧两组。三组逐题对应关系保存为 `artifacts/harbor-repair-latest-20261030/final-summary.json`。

| 组 | 开发集前 10 题 | 已选留出集 4 题 | 合计 |
| --- | --- | --- | --- |
| 旧 PatchLoop | 3/10 | 0/4 | 3/14（21.4%） |
| Codex | 6/10 | 2/4 | 8/14（57.1%） |
| 新 PatchLoop | 3/10 | 0/4 | 3/14（21.4%） |

新组通过 nanobot、Gleam、ruler。相对旧 PatchLoop，Gleam 从 0 变为 1，cli-printing-press 从 1 变为 0，其余 12 题分数相同；总分未提高，尚不能从分数确定具体策略的影响。

新组 652 次已结束模型请求全部 HTTP 200，无不完整响应或传输错误。13 题 Runtime 正常结束；第 11 题 `docker__docker-agent-2992` Runtime 失败，错误涉及 `history:h-3d44ff0b03e442b08834e23e63fa10c6` 引用，Harbor 记录 `NonZeroAgentExitCodeError`，随后完成官方评分并计 0。原因待轨迹排查，不能将其直接归为模型解题能力问题；没有重跑或隐去该失败。

实际首请求包含 `PATCHLOOP_REPAIR_SCOPE_CHECK_V1`，下载的运行预算确认为 256000，本次模型为 `gpt-6-luna / none`、单次生成上限 65536。旧组官方结果摘要核对未变化。最终状态、首请求核验和监督日志已同步本地；完整 Agent/SQLite/HTTP/评分轨迹仍保存在服务器新组目录中，本记录不表示这些完整轨迹已经全部下载到本地。

### 5.16 三组轨迹对照（2026-11-02）

14 题逐题对齐旧 PatchLoop、Codex、新 PatchLoop。两组 PatchLoop 都通过 3 题，其中 2 题相同。Codex 通过 8 题，覆盖新 PatchLoop 通过的全部 3 题。新组落后的 5 题是第 1、6、9、11、12 题。下表的结果顺序为旧 PatchLoop / Codex / 新 PatchLoop，1 表示官方通过。

| 题 | 结果 | 补丁、工具收据与官方验证显示的分歧 |
| --- | --- | --- |
| 1 cli-printing-press | 1 / 1 / 0 | 两组 PatchLoop 都找到了生成器入口和 URL 字段。新组在 Go 原始字符串中给花括号多写了一层反斜杠，普通 `{tenant}` 匹配不到。序列 291 的编辑参数里已有这个错误。官方期待 `["tenant"]`，实际为 nil。两组 PatchLoop 的 Go 自检都超时，旧组的正则能匹配该输入。Codex 第 9 步读到仓库已有的 `pathParamRe`，第 13 步直接复用，又验证了生成器构造后可立即读到变量以及生成物包含 resolver。 |
| 2 kueue | 0 / 0 / 0 | 新组修改已分配 worker 正在重连时的 Ready 分支，定向 Go 测试超时。官方仍观察到断开的 admitting worker 返回 `no active clusters`，配置更新用例也失败。修复没有覆盖断连、计时和恢复的整个过程。 |
| 3 floci | 0 / 0 / 0 | 旧组改部署建 stage，新组给 controller 加 `@ApplicationScoped`，Codex 改路由路径匹配。新组 Maven 编译和已有集成测试命令均返回 0。官方在无认证头、REST API 位于非默认 region 时仍得到 404。 |
| 4 pulsar | 0 / 0 / 0 | 新组复用了 `getErrorCode(e)`，已有 ReaderHandler Gradle 测试命令成功。官方传入能解码但字节内容无效的 messageId，引发 `IndexOutOfBoundsException`，实际返回 500，期望 400。 |
| 5 nanobot | 1 / 1 / 1 | 新组修改 provider 的欠费识别及 runner 的消息选择，官方通过。 |
| 6 OpenJarvis | 0 / 1 / 0 | 两组 PatchLoop 均修改 11 个异常处理点，使用 `style="red"`，Rich 仍解析消息里的标记。官方输入含 `[/var/run/x]`，重现第二个 `MarkupError`。Codex 在问题入口显式指定 `markup=False`，用仓库虚拟环境验证字面输出，工具记录有 50 项现有测试通过。 |
| 7 fallow | 0 / 0 / 0 | 新组的 extractor 单测通过，针对 core 的过滤命令实际选中 0 个测试。模型辨认出这个缺口，最终说明未完成。最终 diff 只剩索引缓存。官方仍观察到 Angular inject 属性和别名未登记为实例绑定。 |
| 8 Gleam | 0 / 1 / 1 | 旧组改提取函数的插入位置，两条现有定向测试命令分别有 20、4 项通过，官方仍失败。新组和 Codex 跟踪匿名函数体最后一条语句的尾位置，新组根据 Rust 编译错误调整实现，随后 4 项定向测试通过，官方也通过。 |
| 9 vinext | 0 / 1 / 0 | 新组在通用渲染函数里引用了作用域外的 `errorBoundary`，官方触发 ReferenceError。pnpm 命令被拒后，模型尝试 pytest 和 vitest。最终请求中的工具消息 `call_2b0be2addb9041e6b8f75c2e5e485797` 已含仓库脚本 `"test": "vp test run"`，随后仅检查 diff 就结束。旧组找到过 `node_modules/.bin/vp`，测试发现正常的自定义错误页被兜底逻辑替换，但未修完。Codex 在能辨别全局边界的上层捕获渲染失败，复用内置错误页，保留局部错误和框架控制流。它也先遇到全局 `vp` 找不到，查明仓库本地入口后跑通 84 项定向测试。 |
| 10 ruler | 1 / 1 / 1 | 新组第一次定向命令的 25 个用例均通过，因全局覆盖率门槛返回 1。下一次将验证范围限定在这两份测试，25 项通过，官方通过。 |
| 11 docker-agent | 0 / 1 / 0 | 旧组在 provider adapter 修改 finish reason，该包测试通过，共用 runtime 的同块 tool call 仍丢失。新组定位到共用 runtime，随后写笔记时异常退出，最终 diff 只有索引缓存。Codex 先在 `pkg/runtime/streaming.go` 处理结束块携带的工具增量，虽然后续 Agent 超时，补丁获得官方 1 分。 |
| 12 gentle-ai | 0 / 1 / 0 | 旧组在已经回到选择页之后才检查返回条件。新组修了依赖页的 Back 行，官方针对这一行的用例通过，但最终 diff 没有修改 Esc 所走的 `goBack`。尽管已有 `go test ./...` 通过，官方往返用例仍得到 screen 5，期望 3。Codex 在两个入口分别处理，从只选 Pi 开始，模拟点 Back 和按 Esc，并断言回到选择页。Codex 第 42 步的最终 diff 也显示，确认函数里的 Pi-only 判断早于光标判断，会在该函数内截住原本光标 0 进入 Review 的分支。这是对补丁的静态观察，未单独运行前进流程。 |
| 13 woodpecker | 0 / 0 / 0 | 旧组因 Provider 响应流提前结束暂停。新组执行完毕，修改了 Destroy 路径，已有 Kubernetes 包测试通过。官方的 3 个失败用例都在 WaitStep 上，目标 pod 已被删除时等待仍未返回。两次同为 0 的原因不同。 |
| 14 dubbo-go | 0 / 0 / 0 | 新组接入 unregister/unsubscribe 的本地清理，Go 自检下载依赖时超时。官方用克隆出的等价 URL 删除时，原 URL 和元数据仍在，也没有满足共享匹配键的清理要求。 |

**已定位的 Runtime 错误。** 第 11 题新组发出 110 次模型请求。最后一次模型把同一流式块里同时出现 tool call 与 stop 导致提前返回的判断写进 `write_task_note`。序列 1887 的两个来源引用中，一个在 SQLite 中存在，另一个把序列 1186 的真实 `call_3d44…` 标识拼成了不存在的 `history:h-3d44…`。笔记工具逐个调用 `read_history`，缺失记录抛出 `KeyError`，恢复版工具网关没有把它转成可返回模型的工具错误，最外层将其记成 `provider_error`，序列 1889 结束任务。模型提供了错误参数，Runtime 将一次笔记失败扩大为整题失败。真实请求均成功，这里也没有触发压缩。能确认的是修复机会被中断，不能推定如果继续就一定通过。实现见 [notes.py](../src/patchloop/tools/notes.py)、[history.py](../src/patchloop/persistence/history.py)、[gateway.py](../src/patchloop/tools/gateway.py)、[runtime.py](../src/patchloop/runtime.py)。

**验证的两个缺口。** 一类是找不到可执行的验证入口。新组有 7/14 题至少一次收到 `run_tests` 只接受 pytest/unittest 的拒绝，5/14 题的命令实际超时，两种情况有重叠。通用命令可以执行 Go、Cargo、Gradle，但出现拒绝后，模型有时能换到正确入口（Gleam），有时就此放弃（vinext）。另一类是测试能运行，模型却选了无法区分正确和错误实现的用例。第 12 题的全仓测试、第 4 和 13 题的包或类测试都真实成功，官方仍复现原行为。第 6 题的 diff 则说明，在没有验证 Rich 是否仍解析标记之前，扩大修改范围只会把同一个错误重复到更多位置。共用协议允许临时或内联复现，禁止改仓库测试。Codex 在第 1、11、12 题修改了仓库测试文件，第 11 题可见第 23 步修改 `pkg/runtime/runtime_response_api_test.go`。旧 PatchLoop 第 11 题的补丁也包含测试文件。

**检索和完成状态。** 第 11 题新组在笔记失败前完成 51 次读文件、43 次文本搜索和 10 次列目录，同一 `streaming.go` 被读取 8 次，范围多次交叠。它最终找到了正确位置，开销主要在收束假设。第 7 题模型如实报告没有修成，第 9 题旧组的最后一条正文含未作为结构化工具调用执行的补丁文本，随后明确承认未完成，两题 Runtime 都标为 `completed`。对轨迹做分析时，应区分模型结束发言、验证发生、问题获修三个事件。新组另有 4 题（3、7、11、13）的诊断 diff 带入 `.patchloop/repository-index.json`，源于仓库内的索引缓存。它会干扰对业务修改的统计，未发现它决定官方分数的证据。

**本次配置能解释的范围。** 按归档 trace 中的 `provider.request.completed` 统计，旧组 569 次完成请求含 1 次摘要压缩（第 9 题），新组 652 次均为正常 Agent 步骤。两道胜负互换题在两组都没有压缩。累计已记录输入约为旧组 1809 万、新组 2684 万 tokens，包含重复发送和缓存命中部分，不能据此直接折算费用。14 题每配置各运行一次，且同时变更范围核对和上下文预算，观察到的分数或用量差异不能单独归因给任一开关。

本地[分析证据包](../artifacts/harbor-repair-latest-20261030/trace-comparison-evidence.json.gz)按组和题号包含 42 个试次的记录，保留原 trial 路径、官方报告及 stdout、PatchLoop 的补丁和带序号的选定事件、Codex 的 trajectory。判读失败时同时检查官方原始测试输出，报告中的 `NOT_FOUND` 有时对应实际已经执行并失败的断言。第 11 题的引用另与服务器原始 SQLite 核对。

## 6. 依据

- [SWE-rebench 官方数据卡及新版分发入口](https://huggingface.co/datasets/nebius/SWE-rebench-leaderboard)。
- [2026 年 7 月 Harbor 数据包](https://hub.harborframework.com/datasets/ibragim-badertdinov/swe-rebench-07-2026/latest)。执行以本文固定内容摘要为准，不跟随该页面的 latest 更新。
- [Harbor 数据包客户端](https://github.com/harbor-framework/harbor/blob/e77a18bfeed53f907f335b9132d87006e01b3dfd/src/harbor/registry/client/package.py)与[版本解析实现](https://github.com/harbor-framework/harbor/blob/e77a18bfeed53f907f335b9132d87006e01b3dfd/src/harbor/db/client.py)。
- 本仓库现有 `benchmarks/run_swebench.py`、`src/patchloop/evaluation/swebench.py`、`providers.toml` 与 2026-10-27 Codex 归档协议；这些是本地实现证据，不代表新的实验已通过。
- [Harbor 自定义 Agent 接口](https://docs.harborframework.com/agents/custom-agents)、[官方集成 Agent](https://docs.harborframework.com/agents/pre-integrated-agents)、[共享与独立评分环境](https://docs.harborframework.com/tasks/separate-verifier)。实际接口以已安装的 0.25.0 源码为准。
- [SWE-rebench 公开结果与 CodexAgent 方法说明](https://swe-rebench.com/)：附加行为指令根据该公开说明整理，不是已获得完整原文的声明。
- [Harbor 0.25.0 Codex adapter](https://github.com/harbor-framework/harbor/blob/v0.25.0/src/harbor/agents/installed/codex.py)：复用其安装、原生配置、`none` 选项、无人值守运行与轨迹导出接口。
- [Codex 0.165.0 发布元数据](https://registry.npmjs.org/@openai/codex/0.165.0)；[原生配置参考](https://developers.openai.com/codex/config-reference/)中的 `developer_instructions` 用于附加行为协议。
- [Docker Compose 官方安装流程](https://docs.docker.com/compose/install/linux/)；服务器新增插件使用官方 Releases 二进制并核验校验和，版本另存 `docker-plugin-lock.json`。

## 附录 A：冻结的 30 题

以下名单按上述规则生成，全部已通过环境预检并冻结；后续若需替换，必须遵循 2.2 节并同步锁文件，不能静默换题。原始问题、参考解和隐藏测试不写入本文。

| 序号 | 集合 | 语言 | 实例 | 组内顺序 |
| --- | --- | --- | --- | --- |
| 1 | 开发 | go | `mvanhorn__cli-printing-press-2002` | patchloop → codex |
| 2 | 开发 | go | `kubernetes-sigs__kueue-11559` | codex → patchloop |
| 3 | 开发 | java | `floci-io__floci-1032` | patchloop → codex |
| 4 | 开发 | java | `apache__pulsar-25865` | codex → patchloop |
| 5 | 开发 | python | `HKUDS__nanobot-4048` | patchloop → codex |
| 6 | 开发 | python | `open-jarvis__OpenJarvis-465` | codex → patchloop |
| 7 | 开发 | rust | `fallow-rs__fallow-913` | patchloop → codex |
| 8 | 开发 | rust | `gleam-lang__gleam-5797` | codex → patchloop |
| 9 | 开发 | typescript | `cloudflare__vinext-1837` | patchloop → codex |
| 10 | 开发 | typescript | `intellectronica__ruler-556` | codex → patchloop |
| 11 | 留出 | go | `docker__docker-agent-2992` | patchloop → codex |
| 12 | 留出 | go | `Gentleman-Programming__gentle-ai-595` | codex → patchloop |
| 13 | 留出 | go | `woodpecker-ci__woodpecker-6623` | patchloop → codex |
| 14 | 留出 | go | `apache__dubbo-go-3357` | codex → patchloop |
| 15 | 留出 | java | `ArcadeData__arcadedb-4281` | patchloop → codex |
| 16 | 留出 | java | `kestra-io__kestra-16067` | codex → patchloop |
| 17 | 留出 | java | `helidon-io__helidon-11979` | patchloop → codex |
| 18 | 留出 | java | `openrewrite__rewrite-7784` | codex → patchloop |
| 19 | 留出 | python | `agno-agi__agno-8148` | patchloop → codex |
| 20 | 留出 | python | `harbor-framework__harbor-1764` | codex → patchloop |
| 21 | 留出 | python | `verl-project__verl-6506` | patchloop → codex |
| 22 | 留出 | python | `microsoft__apm-1553` | codex → patchloop |
| 23 | 留出 | rust | `astral-sh__ruff-25567` | patchloop → codex |
| 24 | 留出 | rust | `nearai__ironclaw-3694` | codex → patchloop |
| 25 | 留出 | rust | `withcoral__coral-1186` | patchloop → codex |
| 26 | 留出 | rust | `rust-lang__rust-analyzer-22397` | codex → patchloop |
| 27 | 留出 | typescript | `Martian-Engineering__lossless-claw-814` | patchloop → codex |
| 28 | 留出 | typescript | `better-auth__better-auth-9756` | codex → patchloop |
| 29 | 留出 | typescript | `react-hook-form__react-hook-form-13464` | patchloop → codex |
| 30 | 留出 | typescript | `mui__base-ui-4903` | codex → patchloop |
