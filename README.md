# PatchLoop

PatchLoop 是一个在本地 Git 仓库中运行的命令行编码智能体，支持代码检索、文件编辑、测试执行和会话恢复。在同一仓库中，多个任务可以通过独立的 Git worktree 并行开发，再合并到一个本地分支。

## 快速开始

安装 [uv](https://docs.astral.sh/uv/) 和 Git，使用 Python 3.12 或更高版本。

```sh
git clone https://github.com/Glinfen/patch-loop.git
cd patch-loop
uv sync --frozen
```

默认使用 DeepSeek。在项目根目录的 `.env` 中设置 `DEEPSEEK_API_KEY`。其他模型配置见 [.env.example](.env.example) 和 [providers.toml](providers.toml)。

以 `../my-project` 为目标仓库，启动一个只读任务。

```sh
uv run patchloop run "查找订单导出的实现和相关测试" --repo ../my-project --provider-config providers.toml --env-file .env
```

使用 `--allow-write` 开启文件编辑，使用 `--allow-execute` 运行受限命令和测试。命令默认在 Docker 沙箱中执行。

## 并行任务

在一个终端中构建沙箱镜像、初始化项目并启动调度器。

```sh
docker build -f docker/sandbox.Dockerfile -t patchloop-sandbox:py313 .
uv run patchloop project --repo ../my-project init --provider-config providers.toml --env-file .env
uv run patchloop project --repo ../my-project run --review
```

在另一个终端中提交任务。每次 `session launch` 创建一个会话并立即返回，默认最多同时运行 8 个 Worker。

```sh
uv run patchloop session --repo ../my-project launch "支持按状态筛选订单"
uv run patchloop session --repo ../my-project launch "支持将订单导出为 CSV"
uv run patchloop project --repo ../my-project status
```

任务交付后，将集成结果导出为本地分支。

```sh
uv run patchloop project --repo ../my-project result --branch delivery/orders
```

## 工作原理

<!-- PlantUML 1.2025.4: java -jar plantuml.jar -charset UTF-8 -nometadata -tsvg assets/*.puml -->

### Runtime 与 AgentLoop

[AgentRuntime](src/patchloop/agent_loop/runtime.py) 负责启动和恢复任务。[AgentLoop](src/patchloop/agent_loop/loop.py) 在一次执行中可以连续推进多个步骤，直到任务结束、暂停或需要审批。图中实线表示模块调用，虚线表示写入会话记录。

[![Runtime 与 AgentLoop 的调用关系](assets/architecture.svg)](assets/architecture.puml)

### 协调者与 Worker

每个 Worker 在独立的工作区运行同一套 AgentLoop。[协调者](src/patchloop/project/runner.py) 会告知新会话其他未完成任务的目标。两个 Worker 修改同一文件时，如果检测到文本冲突，后写入的 Worker 会收到冲突片段。

[合并队列](src/patchloop/project/delivery.py) 按就绪顺序逐项集成改动，执行已配置的检查。遇到合并冲突或可复现的检查失败时，协调者会启动一个独立的 Worker，最多返工一次。

[![协调者、并行 Worker 与合并队列的交互时序](assets/parallel-delivery.svg)](assets/parallel-delivery.puml)
