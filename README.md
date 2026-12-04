# PatchLoop

PatchLoop 是在本地代码仓库中运行的命令行编程助手。你可以让它定位一段代码，也可以授权它修改文件、运行测试。每个任务的检查点、执行轨迹和报告都保存在目标仓库的 `.patchloop/` 目录，方便中断后继续工作或回看改动。

## 快速开始

准备好 Git、uv 和 Python 3.12 或更高版本，然后从源码安装依赖。

```sh
git clone https://github.com/Glinfen/patch-loop.git
cd patch-loop
uv sync --frozen
```

仓库默认使用 `deepseek` 配置。在 `patch-loop` 目录创建 `.env`，写入 `DEEPSEEK_API_KEY=你的密钥`。要切换模型服务，启动任务时用 `--provider` 指定名称。服务配置和密钥变量见 [providers.toml](providers.toml) 和 [.env.example](.env.example)。

下面的命令都在 `patch-loop` 目录执行。把 `../my-project` 换成目标仓库的路径。第一条命令在本地检查模型配置，第二条启动只读任务。

```sh
uv run --env-file .env patchloop provider check deepseek --provider-config providers.toml
uv run --env-file .env patchloop run "找到程序入口，给出文件路径和行号" --repo ../my-project --provider-config providers.toml
```

默认通过文件名和文本检索代码。处理 Python 项目时，可在 `run` 命令末尾加 `--python-index` 启用 AST 检索。

### 多语言代码索引

安装 `code-index` 可选依赖后，用 `--code-index` 在同一个仓库里搜索多种语言的函数、方法和类型。命中包含符号、源码路径和行号。关联测试按语言使用导入、静态调用和文件命名规则。

| 语言 | 文件扩展名 |
| --- | --- |
| Python | `.py` |
| Go | `.go` |
| Java | `.java` |
| JavaScript | `.js`、`.jsx`、`.mjs`、`.cjs` |
| TypeScript | `.ts`、`.tsx`、`.mts`、`.cts` |

~~~bash
uv sync --frozen --extra code-index
uv run --frozen --extra code-index patchloop search "calc.Calculator.Divide" --repo ../my-project --code-index
uv run --frozen --extra code-index --env-file .env patchloop run "定位 Divide 的实现和相关测试" --repo ../my-project --provider-config providers.toml --code-index
~~~

`search --code-index` 可以离线检索。`index --code-index` 可主动重建索引。`run` 和 `session start` 会保存索引选项，恢复任务时按该选项重建工具目录。

解析失败但可解码的文件以文件级文本候选参与检索。使用 `evidence_v1` 时，`search_code` 会汇报当前范围内各语言的索引覆盖和解析错误数。也可以用 `search_text` 查找其他源码或文档中的文本。

## 在同一仓库从多个会话提交任务

一个任务还在改代码时，可以另开终端提交下一个任务。每次 `session launch` 都会创建独立会话并立即返回 `session_id`。每个项目默认最多同时开发 **8 个任务**。名额用满后，新任务按提交顺序排队。每个开发任务都有独立的 Git worktree，用户工作目录里未提交的改动保留在原处。

**第一次使用**，在本功能分支的检出目录用 `python -m pip install -e .` 安装 PatchLoop，按下文准备沙箱和模型配置。进入已有提交的目标仓库，初始化项目并启动调度器。Git 需要支持 `merge-tree --write-tree`。`providers.toml` 和 `.env` 也可以使用绝对路径。

```bash
patchloop project init --provider-config providers.toml --env-file .env
patchloop project run --review
```

`init` 返回 `waiting_for_approval` 时，接着执行第二条命令。这个终端会显示操作、参数和工作区，由你逐项确认。看到 `Project ready` 后就可以发任务。调度器退出后，在同一仓库重新运行 `patchloop project run --review` 即可继续处理队列。

要调整并发数，可以在启动调度器时运行 `patchloop project run --review --max-workers 4`。这个正整数设置按项目保存，重启后沿用，可用 `patchloop project status` 的 `max_workers` 查看。冻结和集成各有一个独立名额，开发名额用满时也能继续验收、逐个发布已经就绪的任务。

**开发时**，在两个终端分别提交自然语言需求。两个终端可以在同一目录，也可以在该仓库的不同 worktree。工作者自行选择、编写和运行测试，并根据结果继续开发。

```bash
patchloop session launch "为导出命令增加 CSV 格式"
patchloop session launch "修复空结果分页"
```

如需检查起始版本，可在 `project init` 后加 `-- python -m pytest -q`，这条命令只对起始版本执行。某项任务需要固定的验收命令时，可在该次 `session launch` 后加 `-- python -m pytest -q tests/test_export.py`。

**取交付结果时**，下面的命令会把包含这批任务的集成提交保存为普通本地分支。可以在该版本上统一验收、审查或提 PR。

```bash
patchloop project status
patchloop project result --branch delivery/batch-1
git show --stat delivery/batch-1
```

`result` 默认检查调用时队列中所有未取消的任务。要取其中一批，可以重复传 `--session SESSION_ID`。仍在处理时返回 `in_progress`，需要人工处理时返回 `needs_attention`，只有全部选定任务都已交付才会创建分支。已经存在的同名分支只有在指向同一提交时才能复用。脚本在提交任务前可自定 `--request-id`，网络中断后用同一标识和相同输入重试，会取回原会话。

新项目默认使用 `--behavior-acceptance off`。开发工作者从实际用户入口自测，在正常收尾时简述用户动作、预期和本地结果。宿主把已有说明、测试文件线索和本地命令回执保存在该会话的产物清单中。即使只有文字或缺少材料，代码仍可进入合并队列。协调层只自动运行用户显式指定且在当前候选上已经到期的必过检查。

```mermaid
flowchart TD
    init["初始化项目，启动调度器"] --> queue["每个 session launch 提交一个需求，默认最多同时开发 8 项"]
    queue --> a["会话 A 在自己的 worktree 开发、自测"]
    queue --> b["会话 B 在自己的 worktree 开发、自测"]
    a -. A 尚在处理时，协调层向后启动的 B 提示其目标 .-> b
    a --> freeze["分别冻结改动、用户输入及测试交接资料，执行该任务指定的检查"]
    b --> freeze
    freeze --> merge["就绪队列逐项与最新已接受提交整合"]
    merge -->|文本可合并| checks{"本候选有到期的必过检查？"}
    checks -->|没有| publish["按审批策略发布候选，更新项目引用"]
    checks -->|有| verify["执行单项或联用检查"]
    verify -->|通过| publish
    merge -->|文本冲突| retry{"这项交付已经返工过？"}
    verify -->|检查失败且在干净候选复现| retry
    retry -->|没有| repair["返工会话依据双方原话、修订和失败证据修复"]
    repair -. 需要复现时用 read_history 回看 .-> records["对应工作者的冻结测试和本地回执"]
    repair --> freeze
    retry -->|已经返工| attention["保留已接受版本，报告原因"]
    verify -->|环境异常或失败未复现| attention
    freeze -->|改动来源无法确认或单项必过检查失败| attention
    publish --> result["project result 导出共同版本，列出各会话的验证回执"]
```

`project result` 的 `sessions[].status` 说明该会话的交付进度。`accepted_verification.status` 为 `checks_passed` 时，可用同一字段下的 `verification_ids` 对照 `accepted_checks` 查看具体哪条检查在当前已接受提交上通过。缺少适用于该会话的通过回执时显示 `unverified`，仍可取得已交付的代码。用 `patchloop task show <runtime_task_id>` 可查看该工作者在自己 worktree 的测试回执。需要审核每个工作者的测试并在候选上自动重放时，可在新项目初始化时显式选择 `--behavior-acceptance worker_v1`。已有项目继续沿用初始化时保存的策略。[严格行为验收与回归记录](src/patchloop/project/WORKER_BEHAVIOR_ACCEPTANCE_PLAN.md)

`sessions[].test_handoff` 随原会话返回工作者的收尾说明、测试源码版本、至多 4 个文件线索及最近 3 次相关本地命令的回执。默认返工首轮提供原始用户需求、后续修订、冲突或失败证据，以及可选的短引用。需要复现时，返工会话可使用 `read_history(ref="worker-tests:2")` 查阅本次集成中第 2 号工作者的本地资料。双方即使使用同名文件，也按各自的冻结版本和读取权限取证。合并候选的验证结果单列于 `accepted_verification`。较早的产物可能没有 `test_handoff`。

隔离和集成分别沿用 [Git worktree](https://git-scm.com/docs/git-worktree) 和 [GitHub 合并队列](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) 的做法。

并行会话和普通会话共用主分支的执行循环、工具、审批恢复与步数预算。普通任务默认 20 步。仓库基准评测初始化新项目时，传入 `--task-budget /path/to/patchloop/benchmarks/repository_task_budget.json`。ParallACT、SWE-rebench 和 Harbor 基线共用该文件，默认每个开发会话 300 步、3000 秒。预算按项目冻结，`project status` 的 `task_budget` 显示实际值。ParallACT 的容器入口使用 [评测操作脚本](benchmarks/parallact_observer.py)，部署时将它作为 `/pilot/observer.py`，把预算文件放在同一目录，初始化成功后脚本会核对生效值。

开发与返工会话在接近步数上限时会收到一次收尾提醒，提示优先核验用户能观察到的结果，并留一步报告已验证事项和缺口。提醒使用任务冻结的步数预算，剩余 10% 时触发，按整步向下取整，最少提前 1 步、最多 10 步。20 步任务在第 19 次模型请求收到，300 步任务在第 291 次收到，剩余步数均含当次请求。单步任务沿用正常工具调用。提醒随检查点保存，审批恢复后继续沿用同一条记录。

新项目默认开启协调提醒。A 先提交，B 开始开发时，如果 A 的工作仍未交付，B 的首轮模型请求会收到 A 的目标摘录、会话 ID 和快照时的状态。双方显式声明了同一目标的冲突操作时，快照也会列出相应目标。

两个仍在开发的工作者从同一基线修改同一个已有文本文件后，PatchLoop 在双方都有读取权限时，用 `git merge-file --diff3` 比较两份已确认的修改。若 Git 发现文本冲突，后写该文件的工作者会在下一次新的模型请求中收到该文件第一处冲突的三方片段。每对工作者在同一路径上最多收到一次，每轮最多两条。工作者可自行调整并继续开发。审批恢复和重启沿用已登记的输入。最终交付仍在冻结的 Git 候选上合并和验收。`--coordination off` 可同时关闭启动和冲突提醒。

要验证组合行为，给后提交的任务传 `--joint-checks joint.json`。下面的文件把 B 和 A 的会话关联起来。脚本应已存在于提交 B 时的已接受版本中，并能用断言验证两项功能一起工作。

```json
[{"with_session": "<A 的 session_id>", "command": ["python", "checks/pagination_and_export.py"]}]
```

先就绪的一项仍可单独交付。两项改动首次出现在同一候选提交时开始执行联用检查，此后每个包含二者的候选提交都继承它。`project result` 的 `accepted_checks` 给出已接受提交的 SHA、检查命令和回执。`joint_status` 为 `not_registered` 表示用户尚未登记专项联用检查，`passed` 表示相应断言在该提交确实通过。用户通过 `session send` 补充的要求随产物冻结，返工时可以按任务和消息 ID 找回原话。[协调与交付细节](src/patchloop/project/COORDINATION_PLAN.md)

## 修改代码和运行测试

启动任务时，`--allow-write` 允许修改文件，`--allow-execute` 允许运行受限命令和测试。命令默认在 Docker 沙箱中执行，首次使用前先构建镜像。

```sh
docker build -f docker/sandbox.Dockerfile -t patchloop-sandbox:py313 .
uv run --env-file .env patchloop run "修复失败的测试，并重新运行对应的用例" --repo ../my-project --provider-config providers.toml --allow-write --allow-execute
```

对受信任的仓库，也可以用 `--sandbox local` 在主机上运行命令。

## 审批、恢复与结果

`run` 的 JSON 输出包含 `task_id` 和 `session_id`。当状态为 `waiting_for_approval` 时，用任务 ID 查看待审批的文件或命令。确认后，用列表中的审批 ID 批准本次操作，再用会话 ID 继续任务。

```sh
uv run patchloop approval --repo ../my-project list TASK_ID
uv run patchloop approval --repo ../my-project decide APPROVAL_ID --approve
uv run --env-file .env patchloop session --repo ../my-project resume SESSION_ID
```

暂停后也可以用上面的 `session resume` 继续。用任务 ID 查看状态、代码改动和执行轨迹。

```sh
uv run patchloop status TASK_ID --repo ../my-project
uv run patchloop diff TASK_ID --repo ../my-project
uv run patchloop trace TASK_ID --repo ../my-project
```

## 开发测试

修改模型配置命令后，可在源码目录单独运行对应的离线测试。

```sh
uv run --frozen --extra dev pytest -q tests/integration/test_provider_cli.py
```
