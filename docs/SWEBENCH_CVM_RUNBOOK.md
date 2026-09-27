# 首次 SWE-bench 基线：CVM 操作说明

准备日期：2026-09-27。目标机器：Ubuntu 24.04 LTS、x86_64、8 vCPU、16GB RAM、200GB 系统盘，无 GPU。此次是固定子集的诊断基线，不是完整 SWE-bench Verified 排行榜成绩，也不替代第二阶段全部验收。

最新进度：网络修复后的三题完整环境对照通过；真实模型 smoke 为 2/3 解决，固定 20 题诊断已完成，9/20（45%）解决。23 次任务运行合计估算 0.60720820 美元，结果/费用审计与临时凭据、转发清理均通过，CVM 保持开机。结果及已发现问题见 [首次真实评测记录](SWEBENCH_FIRST_BASELINE_RESULTS.md)。下方部署和代理流量小节保留了早期失败过程，不代表最新环境状态。

## 当前交付及边界

- `benchmarks/swebench/verified-first.lock.json`：数据集版本、文件 SHA-256、50 个任务身份与问题摘要、3 题 smoke 清单。
- `benchmarks/run_swebench.py`：无付费默认运行、主机预检、无模型环境对照、限预算 Agent 运行、官方评分和错误分类。
- `scripts/bootstrap_swebench_cvm.sh`：Ubuntu 安装入口，独立安装 PatchLoop 与固定版本官方评分器。
- `scripts/package_swebench_cvm.py`：打包当前工作树，记录提交号、dirty 状态及文件哈希，不依赖尚未提交的修改已进入 Git。
- 本地检查只覆盖确定性逻辑。Linux Docker、官方镜像可用性、公共测试依赖、gold/no-op 对照必须在新机器上验证后，才能发出真实模型请求。不能将本地通过写成服务器验收通过。

## 固定实验约定

数据源为 `princeton-nlp/SWE-bench_Verified` 的 test split，修订 `c104f840cc67f8b6eec6f759ebc8b2693d585d4a`。官方评分器固定发布版 **v4.1.0**，提交 `726c5461e2ef52d83cf1ea2107870a8bb3328d57`；不随 main 更新。Linux Python 3.12 的评分依赖另有哈希锁文件。

选择 `astropy/astropy`、`pydata/xarray`、`pytest-dev/pytest`、`sphinx-doc/sphinx`、`sympy/sympy`。这些仓库提供适合当前 pytest 工具的公开测试入口；第一轮不扩展通用 shell 或 Django 自定义测试入口。此选择偏向当前工具支持范围，报告必须披露。不能据此声称覆盖整个 Verified 分布。

每仓库先按 instance ID 排序，以 `20260926:仓库名` 为随机种子独立打乱，前 4 题组成诊断集，接下来的 6 题作为保留集。抽样不读取补丁内容、测试目标、成功率或难度。总计 20 题诊断、30 题保留。3 题 smoke 取自诊断集的三个不同仓库，不额外扩大数据集。保留集入口暂不开放。

流程为：3 题无模型环境对照 → 3 题模型 smoke → 修复评测基础设施并冻结版本 → 全部 20 题正式基线（含重新运行 smoke 题）。20 题运行期间不改提示词、模型、参数或代码；发生基础设施问题保留失败证据，修复后使用新批次。后续根据 trace 归因形成开发任务。每题首轮只运行一次，不能把该成绩称为稳定成功率。

Agent 固定使用 `append_only + balanced_v1`。默认预算为每题 60 步、1200 秒、500000 输入 token、50000 输出 token、24000 上下文 token；任务和批次费用上限必须显式传入。预算包含普通及压缩模型调用，实际以现有 Runtime/Provider 用量记录为准；未知费用/用量停止扩量。每批最多 N × 每题 token 上限。用户已确认沿用 local-openai / gpt-5.6-luna，单题最多 20 美元，整轮累计最多 100 美元（包含 3 题 smoke 和后续 20 题诊断）。同一 work-root 下的 evaluation-budget.json 跨批次保存费用账本，每题调用前先预留完整单题上限，结束后按已知费用结算；余额不足以覆盖下一题上限时停止，不缩小最后几题的预算。未知用量、遗留预留、重复任务或账本上限变化均阻止新调用，进程重启不会重置已用预算。

运行器复用 `AgentRuntime`、`SQLiteStore`、现有 coding benchmark 工具和计划约束，在一次性仓库内预授权 read/write/execute。它不模拟交互式审批用户体验；审批、Workspace/Git 的产品验收沿用独立回归。运行器没有放宽工具命令白名单，也不提供网络或依赖安装工具。执行容器为 4 CPU / 6GB RAM / 512 PID，使用已有 managed Docker 生命周期、只读根目录、无网络和能力限制。磁盘用量检查只是停机阈值，不等于独立工作区容量配额验收。

20 题官方镜像已于本地准备阶段查询 Docker Hub 元数据，全部存在；不可变 digest 与压缩大小已写入清单，服务器按 digest 拉取，不追随 latest。压缩大小约每题 1–2GB，不等于解压后的实际磁盘占用。镜像中的初始仓库复制到独立工作区，在该临时副本中将已跟踪文件恢复到 base_commit 并校验文件树及内容一致，移除原历史并建立新初始提交。为兼容 editable install，同一工作区挂载到 `/workspace` 与 `/testbed`；前者供现有沙箱身份探针，后者供测试依赖使用。此适配需要服务器无付费预检确认，不能从镜像能拉取推断测试能运行。

Agent 输入仅为问题描述与初始代码，不提供 `patch`、`test_patch`、`FAIL_TO_PASS`、`PASS_TO_PASS`、`hints_text`。完整数据、gold 与隐藏测试只在宿主评分目录；不挂载进 Agent 执行容器。评分器可访问这些数据，是信任边界不同的独立程序。

## 开机后的目录与部署

200GB 单盘不需要另买数据盘。所有大数据归档到 `/data/PatchLoop`。Docker 保留默认 `/var/lib/docker`，两者在这台单盘 CVM 上共享磁盘，因此不能把它们的空闲量相加。初始要求至少 120GiB 空闲；每题前还检查至少 30GiB。每题评分完成后只删除该任务锁定的镜像引用，不运行全局 prune。先串行；不并行拉取全部 50 个镜像。工作区和 trace 留存，按批次下载备份后再由操作者清理。

本地打包：

```powershell
.venv\Scripts\python.exe scripts/package_swebench_cvm.py
```

产物在 `.patchloop/prepared/patchloop-swebench-cvm.tar.gz` 与同名 `.sha256`。包内 `DEPLOYMENT_MANIFEST.json` 标记源码脏状态及各文件哈希；不包含 `.env`、个人 Provider 配置、Git 历史或本地结果数据库。

服务器开通后，提供 SSH 主机、端口、用户名与本地私钥路径即可；不要把私钥内容或 API Key 粘贴到聊天。通过 SSH 上传包与校验文件到空目录，先校验再解压：

```bash
sha256sum -c patchloop-swebench-cvm.tar.gz.sha256
tar -xzf patchloop-swebench-cvm.tar.gz
bash patchloop/scripts/bootstrap_swebench_cvm.sh
```

重新连接 SSH 使 docker 用户组生效。后续在解压得到的 `patchloop` 根目录执行，不需要 sudo 运行 Python。新 VM 尚无其他业务时才使用此安装脚本。

腾讯云国内网络可能无法直连 Docker Hub、Hugging Face 或 PyPI。安装脚本使用腾讯云官方 PyPI 源 `https://mirrors.cloud.tencent.com/pypi/simple`，保留锁定版本与包哈希；Docker 配置追加官方镜像加速地址 `https://mirror.ccs.tencentyun.com`，已有配置先备份再重启服务。脚本遇到正在运行的容器会停止。评分器仅浅克隆 `v4.1.0`，随后校验固定提交。若服务器无法下载数据集，可通过 SCP 上传本地已下载的文件到 `/data/PatchLoop/swebench/evaluator/verified.parquet`，预检仍必须校验固定 SHA-256。

```bash
.venv/bin/python benchmarks/run_swebench.py plan
.venv/bin/python benchmarks/run_swebench.py preflight
.venv/bin/python benchmarks/run_swebench.py environment-check
```

`preflight` 检查系统架构、内存、磁盘、Docker/cgroup v2、评分器实际加载路径和固定数据集哈希。`environment-check` 对 3 题执行真实 managed Docker 的 pytest 探针，再由官方评分器分别运行 gold 与无功能修改补丁：预期 gold resolved、no-op unresolved。原工作区不注入这些补丁。整个阶段 **零模型 API 调用**。镜像或依赖失败时先修复基础设施，不启用 local sandbox 绕过。

## 真实模型启动前

本轮 Provider/model 和费用上限已由用户确认，见固定实验约定；以后新评测需重新明确相应配置。服务器地域必须能访问配置中的模型 endpoint；本地 loopback 地址不能直接搬到 CVM。新机的 DNS、HTTPS、GitHub/Hugging Face/Docker Hub 拉取能力以预检结果为准。

凭据单独经 SSH 传输，放在代码目录和任务工作区之外，例如 `/data/PatchLoop/secrets/provider.env`，权限 600。只解析指定 Provider 的凭据并传给模型客户端，不传入测试容器；实验结束删除远端凭据。实例操作系统与普通文件都不是密钥备份。

以下参数由操作者确认后填入，示例不预授权付费：

```bash
.venv/bin/python benchmarks/run_swebench.py run --stage smoke \
  --provider "$PROFILE" --model "$MODEL" \
  --provider-config /data/PatchLoop/secrets/providers.toml \
  --env-file /data/PatchLoop/secrets/provider.env \
  --task-cost-usd 20 --batch-cost-usd 100 \
  --grading-proxy http://172.17.0.1:17896
```

该命令不带 `--execute-real`，只输出任务身份、源码摘要和策略。无付费环境对照通过且费用明确后，再增加该参数。smoke 跑通并审阅 trace 后，冻结相同配置，以 `--stage diagnostic` 启动 20 题新批次，继续使用相同 work-root 和 100 美元共享费用上限。SSH 长任务可在 tmux 中运行。

## 结果与故障处理

每批使用全新 UUID 目录；评分器每题也使用新 run ID，避免复用旧补丁评分缓存。文件包括：

- `configuration.json`：实际模型绑定、预算、源码摘要、任务清单与沙箱配置。
- `predictions.jsonl`：标准 `instance_id/model_name_or_path/model_patch` 格式；包含新文件、删除与二进制 diff，排除 `.patchloop`。
- `workspaces/*/.patchloop/`：SQLite 请求/恢复记录、JSONL trace；另保存最终 Task JSON。
- `grading/`：官方报告、输出与固定题目数据，仅供评测分析；含标准答案，不用于后续 Agent 提示词。
- `results.json`：以固定批次总题数为分母，区分 resolved、unresolved、empty_patch、patch_apply_failed、evaluation_error、infrastructure_error、not_run。Agent 自报完成不等于 resolved。

基础设施失败、评分器错误或未知用量时停止后续任务并保留证据；未执行题仍保留在清单。没有隐式重试或自动替换题目。当前 runner 不自动续跑被中断批次：先取回 SQLite/trace 审计在途用量，再决定恢复或新建批次，避免重复收费。gold 检查只覆盖 smoke 三题；其余题仍可能有独立环境问题，不能排除后再隐藏分母。

## 本地验证

### 2026-09-27 CVM 部署记录

Ubuntu 24.04.4、Python 3.12.3、Docker 29.1.3，实测 8 vCPU、15.12GiB 可用物理内存容量。代码位于 `/home/ubuntu/patchloop-deploy/patchloop`，评测数据位于 `/data/PatchLoop/swebench`。主机、评分器版本、导入路径与固定数据集校验通过；本地与 CVM 的评测适配单元测试均为 15 项通过。

部署中确认了两项官方实现细节并加入回归测试：镜像会增加空提交或依赖与测试参数的构建改动，因此先在一次性副本内恢复 base_commit，再严格校验文件树及已跟踪文件；已安装依赖与未跟踪的编译产物保留；v4.1.0 的逐题报告目录是 `logs/run_evaluation/<run_id>/.../report.json`。仍拒绝任何初始源码变化，不复用其他运行的报告。

无模型对照的最终结果以服务器 `environment-readiness.json` 为准。日志中 `gold=resolved`、`noop=unresolved` 均成立且源码摘要匹配，才允许进入真实模型阶段。最初环境准备没有上传 `.env`、没有调用模型；后续用户已确认模型及 20/100 美元预算，授权通过 SSH 临时传输评测凭据，实验结束后删除服务器凭据。

本次环境检查尚未通过：`pytest-dev__pytest-5840` 的 gold/no-op 对照均符合预期；`sphinx-doc__sphinx-8269` 的官方链接测试实际访问 `www.google.com`，CVM 的 HTTPS 连接探针返回 curl 28 超时。已停止等待中的评分容器并保留证据；Sphinx 的 no-op 和 SymPy 对照未执行。该情况是环境阻塞，不计为 Agent 解题失败，也没有真实模型成绩。详情保存为 `/data/PatchLoop/swebench/environment-blocker.json`。需要先解决官方测试所需外网的可达性，再对原三题完整重跑；不要通过替换题目或修改官方测试制造通过记录。

### 2026-09-27 单题代理流量实测

经用户授权，仅对 `sphinx-doc__sphinx-8269` 运行 gold/no-op 双对照，未扩量、未调用模型。临时链路为评分容器 → Docker 私有网桥转发器 → SSH 反向隧道 → 本机独立计量转发器 → 已有本机代理。Clash 连接记录确认到 CVM 的 SSH 使用 `DIRECT`。评分进程通过独立 `DOCKER_CONFIG` 的原生代理配置注入容器环境，localhost 保持直连；未修改官方测试、评分逻辑或 Agent 沙箱网络策略。

| 范围 | 发向代理的字节 | 从代理返回的字节 | 合计 |
| --- | ---: | ---: | ---: |
| gold 对照 | 19,219 | 139,679 | 158,898 |
| no-op 对照 | 18,255 | 158,508 | 176,763 |
| 本机转发器全程，含连通性探针 | 39,258 | 309,672 | 348,930 |

本次两轮评分合计约 0.336MB；包含探针的专用通道约 0.349MB。这里采用十进制 MB，计量的是 TCP 转发数据，不含 SSH 封装、代理传输协议与重传等开销。按数据在本机下载、上传各经过一次估算，网卡双向合计约 0.698MB 加协议开销；不是运营商或代理服务的实际账单，也不能外推为全部任务的固定用量。

代理连通性探针成功，容器拿到 Google 目标路径的预期 404 响应；但 gold 和 no-op 的官方结果均为 `unresolved`，因此环境仍未通过。gold 的目标修复测试 `test_raises_for_invalid_status` 通过，no-op 对应测试失败；两轮都有 3 个 PASS_TO_PASS 链接检查测试失败。gold 日志明确记录部分 Google 请求发生 `SSLV3_ALERT_HANDSHAKE_FAILURE`，完整根因尚未确定，不能据此判定 Agent 解题能力。转发器与 SSH 反向隧道已在测量结束后关闭，用户原代理配置未改动。

服务器结果：`/data/PatchLoop/swebench/proxy-controls/be85b98ee8c64b77ba96e40e43b31f63/result.json`。本地原始证据：`.patchloop/prepared/proxy-validation/`，包括双对照官方报告、gold 测试输出、两端流量计数及压缩归档。此次检查没有生成全三题通过的 readiness 记录；继续扩大测试前仍需解决 TLS 握手失败并重跑原定环境对照。

### 复核命令

```powershell
.venv\Scripts\python.exe -m pytest tests/unit/test_swebench.py -q
.venv\Scripts\python.exe -m ruff check src/patchloop/evaluation/swebench.py benchmarks/run_swebench.py scripts/package_swebench_cvm.py tests/unit/test_swebench.py
.venv\Scripts\python.exe -m mypy src/patchloop
.venv\Scripts\python.exe benchmarks/run_swebench.py plan
.venv\Scripts\python.exe scripts/package_swebench_cvm.py
git diff --check
```

参考：[官方 Docker 资源要求](https://www.swebench.com/SWE-bench/guides/docker_setup/)、[官方评分流程](https://www.swebench.com/SWE-bench/guides/evaluation/)、[固定评分器源码](https://github.com/SWE-bench/SWE-bench/tree/726c5461e2ef52d83cf1ea2107870a8bb3328d57)、[腾讯云 Docker 安装](https://intl.cloud.tencent.com/document/product/213/37516?lang=en)。AutoDL 普通容器不支持 Docker 的限制已通过改用 Linux CVM 避开。

## 当前网络修复与测试工具适配

原本机代理出口的 TLS 失败可在本机直接复现。独立临时代理关闭 TUN 并仅监听回环地址，不更改日常代理选择；SSH 到 CVM 保持 DIRECT。新加坡与日本的 WebSocket 节点仍有间歇 TLS EOF；单次对照通过不能证明链路稳定。尝试固定公共 DNS 返回的 Google 地址后仍复现，故已移除临时 hosts 映射。随后改用用户已有的香港 Hysteria2 节点，正常 DNS、完整证书验证下两组并发探针共 90 次全部返回目标路径预期的 404。原三题完整对照重新执行，所有历史失败证据保留；探针不替代官方对照。脱敏记录在 `.patchloop/prepared/network-repair-summary.json`。

实际模型服务已核对为本机 64201，CVM 仅通过回环 17414 的独立 SSH 隧道访问，模型列表鉴权已通过；原项目 .env 未改写。

修复后的三题完整对照均满足 gold=resolved、no-op=unresolved，记录位于 `/data/PatchLoop/swebench/controls/8ab7522138c54fff97d3cb32842fc1d3`。Linux 冻结源码摘要为 `7994790408de237a978015a4ba26271d0f2438e7ec2a3d9fa04ffe8196051973`，部署清单 410 个文件逐项哈希全部匹配。当前摘要函数按平台 Path 排序，Windows 直接计算的结果不同；将相同文件按 POSIX 路径排序可重现上述 Linux 摘要。此差异不代表代码变化，运行期间不改摘要算法。

SymPy 官方镜像未安装 pytest，Agent 的 pytest 工具需要补齐环境。仅在缺少 pytest 时，从锁定的官方 digest 派生 Agent 测试镜像；固定 pytest 7.4.4 与五个依赖的 wheel 经哈希校验后，在断网 Docker build 中安装到独立 /opt/patchloop-test-tools 路径。原有仓库和环境依赖不覆盖，官方评分继续使用原始官方镜像。基础 digest、Agent 镜像 ID 和工具层身份记入 images.lock.json；源摘要同时覆盖工具依赖锁与 Dockerfile。最终进入模型阶段仍以匹配当前源码及 grading-proxy 的三题完整 environment-readiness.json 为准。
