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
