# P3-06：软选档与 Jedi 组件对照评测

日期：2026-10-13。状态：入口与部署已完成，评分网络故障已处理，官方环境门禁通过并重启正式实验；尚无组件收益结论。

## 1. Goal

P3-05 已完成工程收尾，现在回到真实修复任务：评估五档单次软选档和 Jedi 最小导航是否值得保留为候选配置。先比较一个模块，再比较另一个，不继续扩展压缩机制，不以解决所有语义错误为前提。

本轮已获用户授权：lab-pc，使用本地 `.env` 配置的 `local-openai / gpt-6.1-sol`，不设置单题或批次费用上限。授权仅覆盖本轮冻结诊断，不自动开启保留集、无限重试或新一轮调参实验。

## 2. 冻结协议

### 2.1 样本和分组

沿用 `benchmarks/swebench/verified-first.lock.json` 的 20 个 diagnostic 实例，各组两次独立运行，共 120 个任务。每次使用新的工作目录、数据库和历史；不复用答案、补丁、Task Notes 或任务状态。30 个 holdout 保持未使用。

| 组 | 压缩 | Jedi | 作用 |
|---|---|---|---|
| A | 当前 `harness_v1` 直接摘要 | disabled | 共同 baseline |
| B | `harness_v1` 五档单次软选档 | disabled | 与 A 比较软选档整套策略 |
| C | 当前 `harness_v1` 直接摘要 | jedi_v1 | 与 A 比较提供导航工具的收益 |

先完成 A/B 的 80 格，再执行 C 的 40 格；A 原样复用。A/B 在任务和重复间交替先后顺序。C 后执行，存在时间/服务漂移混杂，须报告；如服务绑定、镜像、代码或环境发生变化，停止复用 A，另立协议，不能拼成同一对照。所有原始结果保留，禁止挑最佳一次。

不要求模型强制调用 Jedi，也不人为塞入日志强制压缩。提示、工具能力、初始上下文差异就是待测策略的一部分。B 的一次响应同时给档位和摘要；软超档不重试，共用 harness 硬约束。本轮不能据此证明“模型选择档位”优于同容量固定提示，后者需要另外的消融。

### 2.2 档位、预算与 Provider

- B 的 mid 固定为 1024 本地估算单位；五档为 512 / 768 / 1024 / 1280 / 1536。参考上次独立实验中 A 的 22 份摘要合计 21425 单位、均值约 974，以及真实来源约 806–1513 的预校准 mid，取便于复现的 1024。它是预先冻结的初值，不声称是每个 SWE-bench 历史的最佳容量；不根据本轮答案好坏调档。
- 三组均为 append_only / harness_v1、recovery_v1，其他生产默认配置保持相同。harness 沿用 `update_plan` 工具与生产运行语义；不借本次实验改为 layered TODO 管理。C 仅额外提供 `navigate_python`，Jedi 版本为 0.20.0。
- 每题最多 60 步、1200 秒，累计输入 1500000 API tokens、累计输出 100000 API tokens，上下文预算 24000 本地估算单位。Token 限制避免无限运行；累计输入上限高于旧诊断的 500000，减小“先耗尽累计输入而未观察到组件”的风险，三组相同。
- 单次生成额度 8192，reasoning effort=high；复用此前验收的本地代理能力声明。这些是本地运行设置，不是对模型官方容量的声明。冻结实际 `ProviderBinding`、版本及指纹；代理隐藏后端变化不能由本地完全证明未发生，应列为限制。
- 显式 `--no-cost-limit`：`TaskBudget.max_cost_usd=null`，不建立批次美元预留账本，不用大额占位上限冒充无限。照常记录 token、缓存及已知费用；缺少可靠价格时不报告实际美元成本。未知请求用量、传输不确定性与已有恢复门禁仍然生效。
- B 的选档提示较长，会改变实际指令预留和派生摘要硬上限；两组使用同一算法，不伪造数值完全相同。报告实际压缩事件和预算。

### 2.3 环境与隔离

复用 `run_swebench.py` 的官方 SWE-bench v4.1.0 评分器、数据/镜像锁、独立评分工作目录、公开环境探针与补丁导出，避免平行评分实现。Gold、隐藏测试和 FAIL_TO_PASS 只进入评分器，不进入 Agent 工作区或提示。

在本次冻结代码和网络配置下，三个既定 smoke 实例各跑 gold/noop 环境对照（共六次评分，无模型调用）。必须全部符合 gold resolved / noop unresolved 才能发送模型请求；这是新服务器的评分环境校准，不是重复以前的功能 smoke。本轮不额外执行付费 smoke。每个诊断任务仍先执行已有的沙箱探针；未配置的公开命令明确记为未配置，不伪造测试通过。

数据、Registry 缓存、源码快照及结果放在 `/data/PatchLoop/p306-20261013/`。复用服务器现有 Docker daemon，不重启或修改全局配置。若 Docker Hub 直连失败，使用官方 CNCF Distribution pull-through cache，经现有代理下载、只监听本机；可选 `--image-registry` 只改下载位置，保留锁文件的 manifest digest，并冻结缓存地址和实际镜像 ID。实现参考 [Distribution 官方缓存文档](https://distribution.github.io/distribution/recipes/mirror/)。Docker daemon 自身解压后的全局镜像缓存仍在既有 `/var/lib/docker`，每题检查其余量；不迁移服务器全局 Docker 数据。

模型流量通过 SSH 回环反向转发访问本机 `.env` 的代理。密钥仅放本轮权限 600 的临时文件，不写入报告，不挂载到 Agent/评分容器；退出时删除。源码快照基于 `5b235b1` 加本轮相关更改，排除工作区已有未提交的另一组上下文实验改动。归档逐文件哈希、依赖版本、环境门禁、协议及日志。

## 3. Implementation Tasks

### BENCH-01：补齐生产组件接入

文件：`benchmarks/run_swebench.py`、`src/patchloop/evaluation/coding.py`。

增加 harness 选项、mid 和 Jedi 参数；将开关同时传入 `TaskExecutionConfig` 与实际工具注册。保留旧参数默认值，避免旧脚本默默改变行为。归档完整执行配置、实际实例集合和组件触发记录。通过 FakeTransport + 实际 Runtime 验证 A/B/C 能执行计划和写文件、提供的工具集合正确，gold 不泄漏。

### BENCH-02：显式关闭费用限制

文件：`src/patchloop/domain.py`、`src/patchloop/runtime.py`、benchmark 入口。

允许 `max_cost_usd=None`，仅跳过美元预留拦截、美元超额终止和为美元上限服务的价格必填；计量、Token/时间/步数门禁继续保留。默认仍为 5 美元，旧收费上限行为不变。`--no-cost-limit` 与美元上限参数冲突时，在读取凭据前拒绝。

### BENCH-03：复用现有运行器组织配对

文件：`benchmarks/run_component_ablation.py`。

生成固定 120 格 schedule、逐题组别/重复标签和不可覆盖的目录；每格调用现有 runner。允许中断后跳过明确完成的格子；部分目录、未知用量、评分基础设施错误一律停下调查，禁止自动删除重跑。协议或源码发生变化时拒绝续跑。保留镜像缓存以避免三组重复下载，不共享任务工作区。

### BENCH-04：官方评分和组件观察

主指标：固定 20 题每组每次重复的官方 resolved/20，另给两次合计 resolved/40、按任务的重复结果和 A/B、A/C 四格配对表。输出失败、空补丁、运行门禁停止与 infrastructure/evaluation error 单列；缺格报告未完成，不能只按成功运行的子集计算总体分数。

次指标：输入/输出 token、明确报告的 cache hit、耗时、工具调用/失败、验证证据、压缩请求/失败/发布数、摘要本地长度、选档与超档记录、Jedi 调用/成功/候选与失败回退。导航工具 `success=true` 只表示接口成功，不能直接解释为找对代码；必要时回读对应来源审核。

全样本结果为主。额外给“实际发生压缩”“实际使用 Jedi”的描述统计，并写明这是执行后分组，不能把它当随机对照的因果结论。若组件在不足 5 个不同任务中触发/使用，结论为覆盖不足；不因零调用宣称 Jedi 没用，不因未压缩宣称两种摘要等效。

预先固定候选筛选标准：没有新的可复现工程阻塞，且两次重复均无 resolved 数下降；在此前提下，若合计至少多解决 2 格，或全样本输入 token 中位数至少下降 10% 且总输入未增加，可列为后续保留集候选。其他情况保留为无明确收益/需更多证据；不自动修改默认配置。这是工程筛选阈值，不是统计显著性证明。20 题小样本和历史使用均限制外推，不报告全 SWE-bench 排名。

最终失败归因分别记录：模型任务能力、检索/工具局限、压缩相关证据、环境、资源门禁。只凭最终答错不能认定压缩丢失；A 也失败时仍需要查差异轨迹。本轮未设“不压缩”能力上限组，不能分离所有模型本身局限。摘要语义问题在结果后独立审核，不再作为本轮启动前提。

## 4. 验证与启动

本地定向回归：`tests/unit/test_component_ablation.py`、`tests/unit/test_swebench.py` 中受影响入口，以及原有 Runtime 美元/Token 门禁用例。镜像缓存仅改变拉取地址，验证其不能改变 digest 或注入认证 URL。

服务器先运行 `run_swebench.py environment-check --stage smoke`，保持 registry/grading proxy 与正式入口一致；成功后运行：

```bash
python benchmarks/run_component_ablation.py \
  --work-root /data/PatchLoop/p306-20261013/swebench \
  --provider local-openai --model gpt-6.1-sol \
  --provider-config /data/PatchLoop/p306-20261013/providers.toml \
  --env-file /data/PatchLoop/p306-20261013/secrets/provider.env \
  --harness-python /data/PatchLoop/p306-20261013/harness-venv/bin/python \
  --image-registry 127.0.0.1:25413 \
  --grading-proxy http://172.17.0.1:25417 \
  --mid-units 1024 --no-cost-limit --execute-real
```

启动状态、实际命令、退出码、阻塞及证据路径在本节后续更新。未通过环境门禁前，不写“真实模型实验已运行”。

## 5. 实施与部署记录

2026-10-13：BENCH-01～04 入口已实现。Linux Python 3.12.3 冻结源码定向回归 **37 项通过**，新增进度汇总用例 **1 项通过**；本地 Ruff 和 diff 空白检查通过。普通 Windows 沙箱的 pytest 临时目录权限错误不计为功能失败；已通过授权环境及实际 Linux 部署验证。

- 复用当前生产工具注册语义：harness 的 plan 仍是 `update_plan`，Jedi 作为唯一可选新增工具；未把 layered 的 TODO 工具直接塞入另一套执行语义。
- `max_cost_usd=null` 能运行并计量，原有美元上限、Token 门禁和 bounded finalization 的回归通过。没有可靠美元价格时保留 unknown，不能把占位估价当账单。
- 原 Docker Hub 直连超时；启用本轮回环 Distribution 3.1.2 缓存后，成功获取锁定的 pytest 镜像 digest。评分容器代理复用已有 TCP relay，仅监听 Docker 网桥；Agent 沙箱仍为 network=none。
- Provider 模型清单确认 gpt-6.1-sol 存在；Jedi=0.20.0；临时凭据权限 600。此连接检查为零生成调用。
- 759 个冻结源文件逐一通过哈希校验。最终源码归档 `.patchloop/p306-20261013/source-final.tar.gz` 的 SHA-256：`d94ea14b6b198489868e1319009763db00d46905bd116cd12f8fd3d111152bed`。归档排除原有未提交的上下文实验改动；本节执行记录在冻结后补充，不回写已冻结源码包。
- 本地回归与连接证据：`.patchloop/p306-20261013/offline-tests-312.xml`、`offline-tests-312.log`、`summary-test.log`、`connection-preflight.json`、`binding.json`。服务器目录 `/data/PatchLoop/p306-20261013/`，环境门禁日志 `controls.log`，正式启动日志 `experiment.log`，逐格状态/结果在 `swebench/component-*.json` 和 `swebench/runs/`。

**启动快照（2026-10-13 11:12，Asia/Shanghai）：** 后台流程 PID 58343 已确认存活，日志为 `Waiting for the official gold/noop environment controls.`。pytest-5840 的 gold/noop 已分别得到 resolved/unresolved，Sphinx 对照仍在运行，SymPy 尚待执行；截至此快照正式模型调用为零。启动脚本等待门禁全部成功后自动执行 120 格 schedule；门禁失败或两小时内未结束则停止并删除临时凭据，不越过检查发送模型请求。正式任务成功或失败退出也删除凭据。

启动证据为服务器同目录 `launch-status.json`、`experiment.pid`、`experiment.log`。本机专用 SSH 转发 PID 119504（记录在 `.patchloop/p306-20261013/model-tunnel.pid`），正式实验期间须保持本机模型代理和转发在线。环境对照和源码部署完成不等于组件收益已经验证；正式状态以追加的执行日志为准。

### 5.1 网络修复与重启（2026-10-13）

首次环境校准最终停止：pytest 与 SymPy 正反对照正常，Sphinx 标准补丁未通过。其目标 FAIL_TO_PASS 测试通过，但三个 PASS_TO_PASS 测试因访问 Google 的 TLS 握手失败/EOF 失败；未调用模型，临时 API 凭据按约定删除。

用户开启服务器 VPN TUN 后授权重启，并要求监控到首题完成。原代理的顺序探针恢复正常，但并发请求仍出现 TLS 错误；首次 TUN 下复验只剩一个原有测试失败，仍未满足门禁。复用此前网络排障经验及服务器已安装的 `/usr/bin/verge-mihomo`，另建本轮专用 Hysteria2 代理，不修改用户日常 VPN 配置、官方测试或 TLS 证书校验。原 Sphinx 容器 30 次并发访问全部返回预期结果（10 次 200、20 次 404）。

仅重跑失败的 Sphinx gold/noop，结果分别为 resolved/unresolved；pytest 与 SymPy 复用原通过记录，并校验源码、镜像身份及评分器版本未变。有效 readiness 显式保存继承来源与网络变更，未覆盖原始失败证据。

- 当前评分代理：`http://172.17.0.1:25417`，转发至本轮回环隔离代理；镜像缓存与模型回环转发保持原配置。
- Sphinx 通过证据：`swebench/controls/sphinx-tun-2030fb9e520448ea921db2ac1599b9d1/`。网络探针：`tun-network-probe.json`、`tun-concurrent-probe.json`、`isolated-concurrent-probe.json`。
- 旧失败启动记录移入 `restarts/`，重启依据保存在 `restart-provenance.json`。正式评测在新评分代理下冻结协议；此前正式模型调用为零，不存在混合网络配置的 A/B/C 成绩。
- 启动脚本退出时删除临时 API 凭据，并停止本轮隔离代理、删除其私有配置；代理凭据不加入源码或结果归档。日常 VPN/TUN 保持用户设置。
- 首个监控目标为 `astropy__astropy-14365-r1-A`，要求完成模型任务及官方评分后才停止本轮监控；其余任务继续由后台脚本顺序执行。

### 5.2 首题完成与监控结束（2026-10-13）

11:42（Asia/Shanghai）确认 `astropy__astropy-14365-r1-A` 完成模型执行及官方评分，耗时约 302 秒；后台已进入同题 B 组，按用户要求结束主动监控，不停止实验进程。

- 官方结果为 **unresolved**，评分器 completed=1、error=0，补丁成功应用。8 项 PASS_TO_PASS 全部通过，目标 `test_roundtrip[True]` 失败：代码仅使行类型识别忽略大小写，后续数值读取仍不能处理小写缺失值 `no`，报 `ValueError: could not convert string to float: 'no'`。这是本次补丁覆盖不足的有效结果，不作为网络故障重跑，不向后续 Agent 注入评分答案。
- Agent 自选测试为 12 passed，与官方测试覆盖不同；不能据此认定任务已解决。仅凭这一结果也不能归因于上下文压缩。
- Provider 请求 12 次，输入 110159 tokens、输出 3717 tokens；13 次工具调用均成功。两次压缩均发布，摘要分别为 1310、1154 本地估算单位，压缩失败为 0，未知用量为 0。美元价格未配置，费用保留 unknown。
- 本地证据：`.patchloop/p306-20261013/first-completed/` 下的 `results.json`、`official-report.json`、`environment-readiness.json`、`component-protocol.json`；服务器保留完整轨迹和评分日志。当前仅确认首个 A 格完成，不能据此判断 A/B/C 组件收益。
- 后台继续依赖本机模型代理和 SSH 反向转发在线；不新增定时监控。退出时由启动脚本清理本轮临时凭据及隔离评分代理。

### 5.3 Provider 中断后的显式续跑（2026-10-13）

12:29（Asia/Shanghai），第 10 格 `pydata__xarray-4094-r1-B` 的第 4 次模型请求约 120 秒后超时，响应流未完整返回。该请求已发送、用量未知，Runtime 暂停并使批次退出；当时未发生压缩，三次工具调用均成功。`empty_patch` 为中断时的产物状态，不计作正常完成的解题失败。退出清理正常执行。

截至中断，共完成 9/120 格：A 完成 5 格、解决 4 格；B 完成 4 格、解决 3 格；C 未开始。前四道完整 A/B 配对的结果一致，不能据此认定两种压缩等效。

服务器和本机代理恢复后，用户明确要求重新运行。此次作为**基础设施中断重试**，不修改冻结代码、参数、分组、评分规则或已完成结果，也不按成绩择优重跑：

- 原中断单元目录、日志、旧进度/汇总及文件哈希完整保存在服务器 `restarts/provider-timeout-20261013T072942Z/`；`amendment.json` 和根目录 `resume-amendment.json` 记录理由、授权、原单元路径及九个已完成结果的哈希。
- 从 `pydata__xarray-4094-r1-B` 新建任务重新执行该格，后续沿原 schedule 运行。九格完成结果直接复用，不重跑；本次不是从模型流中断处无损恢复。
- 原中断尝试已观测输入 13021、输出 146 tokens，另有一次未知用量。最终报告须把原尝试及重试单独列出，计入资源开销与基础设施中断统计；驱动当前汇总仅读取活动 `runs/`，不能独自代表所有尝试或完整费用，未知用量不得记零。
- 恢复同端口的模型 SSH 转发和此前通过验证的独立评分代理。模型清单与评分容器 9 次并发网络探针全部通过，未为连接检查产生模型生成调用；不重复已通过的 gold/noop。证据为 `resume-preflight.json`。
- 启动时间约 15:31，具体启动和执行状态以服务器 `experiment.log`、`experiment.pid`、`swebench/component-progress.json` 为准。仍不设置美元费用上限，原非费用门禁和退出清理继续生效。

### 5.4 资源预下载与本地镜像复用修复（2026-10-13）

16:05 批次停在 `pydata__xarray-6992-r1-B` 的镜像准备阶段：上游 Docker Hub 请求 EOF，使本轮镜像缓存返回 HTTP 500，尚未开始该格模型执行。此前已有 14 格结束，A/B 各 7 格、各解决 5 格。`xarray-3095` 两组均因 `insufficient_rebase_headroom` 产生空补丁，是待分析的上下文预算停止，不能混同本次镜像下载故障。

用户授权一次准备本轮所需资源，并修复每次都拉取镜像的问题；此授权不启动新模型评测。范围为锁文件的 20 个 diagnostic 镜像（包含 3 个 smoke 镜像），不下载未启用的 30 题保留集。开始时 10 个镜像已在本地；缺失 10 个的锁定压缩体积合计约 10.73 GiB，实际下载量受共享层去重影响。

资源继续保存在服务器，供多轮实验复用：

- 数据与 SHA-256 校验：`swebench/evaluator/verified.parquet`。
- Registry 压缩层缓存：`/data/PatchLoop/p306-20261013/registry-cache/`；Docker 可运行镜像仍由既有 daemon 保存在 `/var/lib/docker`，本次不迁移全局存储。
- 预下载脚本和结果：`prefetch-images.py`、`prefetch.log`、`prefetch/report.json`，逐镜像记录固定 digest、实际 image ID、原先是否缓存、拉取次数及离线工具准备状态。只下载缺失镜像，两个并发任务；网络失败最多三次尝试，不运行模型或官方评分。
- 沿用 Distribution 缓存，把本轮专用缓存进程的下载流量切换到已验证的专用代理，不修改用户日常 VPN 或系统 Docker 配置。

`prepare_workspace()` 改为先 inspect 精确的 `repository@sha256:...`。本地存在且 RepoDigests 与已有 image ID 锁一致时直接复用；只有明确的镜像不存在错误才执行 pull，随后再次验证。Daemon/权限错误、digest 不符或身份冲突均直接报错，不借下载掩盖问题。`latest` 标签不能替代锁定 digest。

定向回归 7 项通过，Ruff 通过。服务器真实 Docker 工作区创建验证通过，校验任务源码基线且 `docker pull` 调用数为 0、模型调用数为 0；证据为 `cache-fix-verification/workspace-check.json`。原实验冻结源码和协议不覆盖，修复版单独放在 `cache-fix-verification/run_swebench.py` 验证；后续重新部署应显式记录版本变更，不能绕过冻结指纹检查。

**完成结果：** 20/20 个官方镜像及对应离线测试工具均已就绪，其中新增下载 10 个、复用原有 10 个。使用修复版对全部 20 个镜像执行本地身份校验，全部通过，`docker pull` 调用数为 0；证据为 `cache-fix-verification/all-images-check.json`。Registry 缓存约 11 GiB，Docker 全局镜像统计约 51.41 GB（含既有镜像及工具层，不能相加当作独立下载量）。缓存和镜像保留供重复评测使用；本轮临时代理与私有配置已清理，专用 Registry 恢复原有代理设置。本次模型调用为 0，未重启 benchmark，未修改上下文压缩预算。

清单、两项服务器验证记录及仅含缓存修复的补丁已同步到本地 `.patchloop/p306-20261013/cache-fix-verification/`。原实验镜像拉取失败记录保持原样，后续恢复时再单独记录重试与代码版本。

### 5.5 缓存修复版续跑（2026-10-13）

用户授权继续实验后，新建服务器 `source-cache-v2/` 与 `swebench-cache-v2/`，不覆盖原冻结版本和结果。新源码相对旧源码仅改变 `run_swebench.py` 的本地镜像复用逻辑，逐段反向还原校验通过；新源码指纹为 `671486d4c5c2a49e23da1263e9027df6d7f3f668c85a248ddd727139d89fea78`。共享的 Python 环境及实际 runtime 源码未变，Provider 配置与绑定均与原协议一致，继续使用 gpt-6.1-sol、原非费用门禁和无美元上限配置。

- 14 个已结束单元通过目录链接引用原始结果，并记录结果 SHA-256；包含 `xarray-3095` 两组压缩空间不足的空补丁结果，不重跑或改判。
- 从 `pydata__xarray-6992-r1-B` 开始新任务。原镜像准备失败单元保留在旧 `swebench/runs/`，此次故障发生在模型调用前。更早 Provider 超时及未知用量记录继续保留。
- 新协议由原驱动在新目录生成，保留冻结源码/配置检查。环境对照显式继承旧通过证据，校验三个控制镜像身份未变；依据是仅镜像获取策略变化、20 个本地镜像及工作区准备已验证、官方评分器未变。启动前再次确认模型清单可访问、评分容器 9 次网络探针通过，不重复 gold/noop。
- 新旧工程版本混合使用必须在最终报告中披露；模型、任务处理、评分逻辑及镜像内容不变，不据此隐去历史中断或筛选最佳结果。合计资源统计仍需包含活动结果目录以外的失败尝试。
- 版本变更和结果继承证据：`swebench-cache-v2/resume-amendment.json`；当前目录指针：`active-experiment.json`；启动脚本：`run-experiment-cache-v2.sh`。`status.py` 已改为读取当前目录指针，旧启动日志归档于 `restarts/cache-v2-*/`。本轮继续后台顺序运行，退出清理临时 API 凭据与评分代理。

### 5.6 有界请求重试与续跑（2026-10-13）

缓存修复版推进至 25 格结束后，在 `sphinx-doc__sphinx-8269-r1-B` 的后续压缩请求收到 HTTP 408。该格此前已成功发布一次压缩，失败请求用量未知；虽导出了补丁并评分为 unresolved，批次标记 complete=false，不能直接用它认定 B 比 A 差。原任务和所有失败请求保留。

用户要求“请求 LLM 失败后隔一分钟重试一次，允许重试两次”。复用 ProviderGateway 的单一重试循环与请求/尝试账本，不增加任务级自动重跑器。配置仅在本轮 Provider 显式启用：

```toml
[profiles.local-openai.transport]
streaming = false
max_retries = 2
retry_delay_seconds = 60.0
retry_ambiguous_transport_errors = true
idle_timeout_seconds = 120.0
attempt_timeout_seconds = 180.0
total_timeout_seconds = 720.0
```

- 每个逻辑请求最多三次发送，失败后固定等待 60 秒；HTTP 408、429、服务端临时错误及网络超时/断流适用。认证、配置、无效响应结构、生成额度截断和用户取消不作无效重试。失败尝试不发布工具调用，工具不会因同一请求重试被重复执行。
- 请求总期限包含三次尝试和两次等待；仍服从任务剩余时间、取消及原预算门禁，不承诺任务时间不足时一定能用满三次。原默认保守重试行为不变，新字段默认不改变旧绑定序列化及指纹。
- 网络层已发送但未返回用量的失败仍记 unknown。只有显式启用本策略、无美元上限、任务已完成、最终模型用量正常，且轨迹证明每一次未知用量的失败请求都随后收到完整成功响应，才允许 benchmark 继续下一格。结果新增 `usage_complete=false` 和 `continued_after_recovered_request=true`，不伪造完整费用。未恢复、连续三次失败或最终响应缺少用量时仍停止批次。
- 普通任务步骤及上下文压缩均经过同一个 Gateway。仅调整请求失败恢复，不调整摘要策略、档位、上下文预算或已结束结果。

定向验证：配置、指纹及重试相关 23 项通过；完整 Runtime 408/503 恢复用例通过，保留两次未知用量并完成工具执行；传输超时、断流、取消及重试边界 22 项通过（与前一组选例有交集，不合并计数）。Ruff 通过。实际 Linux 部署再次运行完整恢复用例，1 项通过；等待由假时钟验证，不发送真实故障注入请求。Windows 沙箱 socketpair 和默认临时目录权限问题分别通过授权环境、独立临时目录排除。

新版本目录为 `source-retry-v3/`、`swebench-retry-v3/`，配置为 `providers-retry-v3.toml`。启动脚本显式设置新版本 `src` 的 PYTHONPATH，验证实际加载新 Provider 源码。25 个已结束结果直接引用并锁定 SHA-256；从此前失败的 Sphinx B 格新建任务重跑，原失败格不删除。新旧重试策略混合的限制必须在最终报告披露；历史失败的已知/未知资源开销单列，不能只汇总活动结果目录。

协议、环境对照继承依据、源码指纹与启动前检查保存在新目录的 `component-protocol.json`、`resume-amendment.json`、`environment-readiness.json`、`resume-preflight.json`。模型、评分器、镜像及其他执行配置不变；复用原 gold/noop，重新检查模型清单与评分容器网络后启动。退出清理临时凭据与专用评分代理继续生效。

### 5.7 后续取消重复运行（2026-10-13）

用户要求当前题目的 A/B 对照结束后，其余题目每组只运行一次。收到指令并检查服务器时，第一轮 20 题的 A/B 已全部结束，正在执行 `astropy__astropy-14365-r2-B`。因此保留这道题的第二轮 B，并补齐对应 A；取消其他题目的第二轮 A/B，以及全部第二轮 C。新总量为 62 格：A、B 各 21 格，C 共 20 格。

- 调度器增加 `--repeats` 和 `--retain-ab-pair INSTANCE_ID REPEAT`；本轮使用 `--repeats 1 --retain-ab-pair astropy__astropy-14365 2`。通用默认仍为两轮，避免暗中修改其他实验。保留配对去重、校验实例及轮数，不改变单格运行参数。
- 等当前 B 完成后切换至 `swebench-single-v4/`，41 个已结束结果通过目录链接继承并锁定哈希，不重跑。原冻结 Runtime、Provider 配置、评分器及镜像不变；独立调度器为 `source-retry-v3/benchmarks/run_component_single_v4.py`，启动脚本为 `run-experiment-single-v4.sh`，活动目录指针同步更新。
- 主比较统一只使用 20 题的第一轮配对结果。额外保留的一题第二轮仅作补充观察，不能选取最佳结果或让这道题获得更高权重。总进度的 62 格与主分析的 60 格分开理解。
- 调度切换首次启动因把 benchmarks 加入 PYTHONPATH 而遮蔽官方 swebench 包，在模型调用前被原检查阻止。已恢复仅包含冻结 src 的 PYTHONPATH，并把独立调度器与 runner 放在同一目录；保留失败日志和修正说明，不改变模型或评分逻辑。
- 定向调度与汇总测试共 3 项通过，Ruff 通过。一个汇总用例最初被 Windows 系统临时目录权限阻塞，改用工作区临时目录后通过。未重跑模型验收或 gold/noop。

切换时剩余 21 格，41 个已结束结果平均约 370 秒、中位数约 315 秒。按均值估算约剩 2 小时 10 分钟；C 组尚无本轮耗时样本，结合模型延迟和有界重试，预计约 2～3 小时，不视为完成时间保证。调度变更与全部继承结果哈希记录在新目录 `resume-amendment.json`。

### 5.8 完成与本地证据归档（2026-10-13）

北京时间 23:39 实验正常结束，`component-progress.json` 标记 complete、62 格全部结束，`experiment-exit.txt` 为 0。临时 Provider 凭据和实验专用代理配置已自动清理，未启动额外模型实验。

第一轮 20 题的官方解题结果：A 为 13/20（65%），B 为 12/20（60%），C 为 14/20（70%）。A/B 各有一题为空补丁；额外保留的 `astropy-14365` 第二轮 A/B 均 unresolved，仅作补充记录。单次结果差异尚不能直接归因为组件改进，后续应结合轨迹分析。

用户要求将必要记录拉到本地，已完成：

- 本地入口：`.patchloop/p306-20261013/analysis/README.md`；解压资料位于同目录 `evidence/`。
- 包含完整 62 格结果、事件轨迹、SQLite 状态、补丁和官方评分日志，以及历史失败尝试、环境对照、源码快照、依赖锁、配置、数据集、镜像身份和调度修订记录。服务器原始文件继续保留。
- 不复制凭据、私密代理配置、镜像缓存、虚拟环境和每格可重建的完整仓库副本。目录链接以 manifest 的相对路径映射保存，不要求 Windows 创建链接。
- 压缩包 659078232 字节，SHA-256 为 `6faf55647d4712acf80852e8a791815a8d71358d645a4cb953b540804c351247`。4975 个原始文件大小与哈希全部通过，62 份结果和 JSONL 轨迹可读，62 份 SQLite quick_check 通过；校验回执为本地 `verification.json`。

本节仅记录完成和归档事实，尚未完成组件收益及失败原因的归因分析。资源统计仍需纳入早期中断尝试，不能把未知用量记为零。
