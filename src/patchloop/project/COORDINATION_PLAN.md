# 并行任务的意图提醒与合并验收

状态为待开发。现有可运行版本的入口见[多会话提交与交付](../../../README.md#在同一仓库从多个会话提交任务)。

## 目标与取舍

用户发出任务 A 后，可以随时另开会话发 B。两项工作照常在各自的 worktree 开发。共享接口可能发生变化时，让两边尽早知道。交付时保留两边用户实际提出的要求，在同一个 Git 提交上检查两项功能能否一起使用。

最值得先补的是合并失败后的信息缺口。当前 `repair_spec()` 已带入当前任务的初始目标、已交付任务的目标摘录、检查和失败现场，但用户通过 `session send` 增补的要求未随原任务进入返工。另一个缺口是单项验收无法表达某些组合行为。以 Click 的旧案例为例，分别验证多文件编辑和进程优先级，无法回答一次调用同时使用二者时的结果。此前可选和强制回执各返工一次，每组只运行了一次，结果保存在主工作区 `artifacts/parallel-receipt-20261121-r1/实验解读.md`。首版优先补齐原话和可执行证据。[返工实现](rework.py) · [回执实验协议](../../../scripts/experiments/directed_handoff/INTERFACE_RECEIPTS.md)

## 运行流程

| 时刻 | 协调层的动作 | 用户能看到什么 |
| --- | --- | --- |
| 只有一个原始开发任务 | 调度器沿用单任务路径 | 正常开发，协调层不产生提醒或模型请求 |
| 同一项目的第二个原始任务可以并行开发 | 在现有工作者的请求边界，由协调层在进程内比较两项任务对同一目标声明的操作。排队任务开始开发时再参加比较 | 命中规则后给双方各一条可忽略的提醒，开发继续 |
| 任一任务先完成 | 按就绪顺序将冻结产物合入最新已接受版本，在候选提交上跑到期检查 | 可以先取第一个结果。该时点只交付一个任务 |
| 后一个任务进入集成 | 在含两项成果的候选提交上重跑项目、两项任务及已登记的联用检查 | 通过后可用 `project result --branch` 取走共同版本，并查到检查对应的提交 |
| 出现文本冲突或可复现的检查失败 | 原有返工工作者得到双方需求原文、版本和失败证据，最多修一次。仍失败或确需产品取舍时，仅此项进入 `needs_attention` | 可查看两条原话、失败命令或冲突路径，以及上一次通过的提交。其他任务继续 |

协调按同一 Git 项目内的原始任务计算。空会话、返工、冻结和验收用的内部会话均不计数。事后验收由现有合并队列负责，即使另一名工作者已经退出也照常进行。这个职责划分沿用在最新目标版本上验证待合入改动的做法。[GitHub 合并队列](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)

## 实施任务

### 1. 让返工工作者拿到各任务的真实用户输入

修改 `ProjectTask` / `ArtifactManifest`、`ArtifactFreezer` 和 `repair_spec()`。初始请求取原始 `TaskSpec.goal`，提交者提供的 `plan_text` 单列为附件，检查命令继续作为验收条件。补充消息从原工作者 session 的持久化 `Turn` 取，只纳入与原始 `runtime_id` 绑定的 `TurnRole.USER`。当前 `SessionInputService.consume()` 也会把协调观察包装成发给模型的 `role="user"` 消息，按模型消息的角色回扫会误把同伴建议认成用户需求。[任务启动](runner.py) · [会话输入](../execution/session_inputs.py) · [入模来源记录](../persistence/checkpoints.py)

- 在冻结原始产物时固定任务输入摘要值、用户 turn 的 ID／顺序／内容摘要值和已消费序号，与产物 SHA 关联。沿用启动时的提交幂等键。老产物缺少这份记录时，使用已冻结的初始目标和检查，注明历史补充无法确认。
- `session send` 的入账事务校验预期活动任务。它先于完成操作提交时，复用已有的 `InputRevisionConflict`，让工作者消费新增输入后再完成。完成操作先提交时，发送端提示另发任务。只有发现确已接收却无法证实消费的异常记录，才列出具体消息、标记该产物待处理。恢复直接读取冻结快照。[会话持久化](../persistence/sessions.py) · [输入版本检查](../persistence/guards.py)
- 修复输入按当前任务、受冲突路径或失败命令影响的已交付任务分别列出原话和来源，保留同一任务内明确更正的先后关系。进度询问仍保留其问句语气。同伴推断、工具日志和模型总结单列为证据。沿用现有返工上下文预算，若摘录有省略，给出可定位的任务和 turn ID。两个 session 的提交先后不决定产品优先级。

验收用一个实际会触发返工的双任务夹具。A 中途补充“旧调用仍要可用”，B 的返工输入必须能定位这条原话，同时排除模拟成 `role="user"` 的协调通知。再覆盖 `send` 与冻结相撞、进程恢复、旧记录缺字段。无冲突的交付不增加模型调用。

### 2. 在两个任务真正相遇的提交上验证联用行为

沿用 `DeliveryStore.claim()`、`IntegrationAttempt`、`bind_check_sources()` 和 `ProjectIntegrator._verify()`。允许后提交的任务在 `TaskSpec.joint_checks` 中附一条联用命令，引用前一项的 `session_id`。普通 `session launch` 仍可只给一句任务描述。高级入口 `project submit --spec` 直接接受此字段，为 `session launch` 增加可选 `--joint-checks FILE`。下面是该文件的示例，`with_session` 使用 A 提交后返回的会话 ID。

```json
[
  {
    "with_session": "<A 的 session_id>",
    "command": ["python", "checks/multi_file_low_priority.py"]
  }
]
```

- 在提交事务中解析同项目的原始同伴任务，冻结命令、可选 `check_paths` 和声明方的 `checks_source_sha`。旧规格序列化时省略空字段。联用检查采用用户提供、在可信版本中已有的断言。例中的脚本由两任务齐备时单独选取，项目初始化和任一工作者单独冻结时均不要求它通过。
- 每次集成按“此前已交付任务加本次候选”计算到期集合，与 A、B 谁先交付无关。把到期命令及路径并入**声明方已有的** `CheckSource`，保留现有 owner、来源顺序和检查保护。此后每个包含二者的候选都继承该检查。沿用 SHA、交付序号、检查来源摘要值、审批和发布回执。目标版本前移时重新构造候选并验证。[候选选取与来源](../persistence/project_delivery.py) · [检查绑定](checks.py) · [发布路径](delivery.py)
- 结果分别列出已执行的单项和联用检查、候选 SHA 和回执。没有联用用例时如实显示“未登记专项联用检查”，已通过现行验收的版本可以照常交付。模型提出的测试可按原工具策略运行，取得用户认可并固定来源后才能成为发布条件。如果 A 要求同一模式输出数组、B 要求输出对象，模型的怀疑先作提醒。当两条明确要求和可信检查显示无法同时满足，或用户明确要求裁决时，列出原话和证据交给用户。更换已经交付的验收约定需要用户显式建立新基线。

验收用同一组固定 Git 产物构造一个能干净合并、单测全绿、联用断言失败的版本。只有 A 时可独立交付。含 A、B 的坏版本必须被拦住，修复后只有实际通过联用断言的 SHA 可以发布。交换到达后的完成顺序并覆盖一次恢复，已通过分支和无关任务都应能继续使用。

### 3. 在 PatchLoop 协调层内判断意图冲突

在 `project/coordination.py` 中写一个纯 Python 函数。输入是两项任务各自声明的目标和操作，输出是值得提醒的目标、双方操作及命中的规则。函数只比较传入的数据。Foremerge 在这里提供两条规则的设计依据，运行所需的数据、事件和投递均由 PatchLoop 提供。[Foremerge 的 FM-C001 和 FM-C002](https://github.com/naw103/foremerge/blob/v0.7.0/docs/conflict-detection.md#rules)

**声明从哪里来。** 给 `TaskSpec` 增加可选 `scopes`，采用 `{kind, key, operation}`。提交者可以用 `--scope KIND:KEY=OPERATION` 指定。启用提醒的工作者从启动时固定工具 schema，可以在已有的 `update_plan` 或 `rewrite_todo_list` 中顺带声明。用户声明随任务冻结。成功入账的计划更新若提供 `scopes`，就替换工作者自己的声明，空列表表示撤回，省略字段则沿用。两种来源分别注明，同一目标以用户显式声明为准。用户仍可只写自然语言，缺少声明时按“范围未知”继续。旧规格序列化时省略空字段，保持原提交摘要值。[任务规格](models.py) · [计划工具](../tools/plan.py)

**怎样判断。** 首版只比较 `symbol`、`api`、`schema`、`contract`。目标相同要求 `kind` 相同、完整 `key` 去除首尾空白后逐字符相同，保留命名空间、路径和大小写。例如 `billing.Report::render` 和 `admin.Report::render` 属于不同目标。将 `remove / rename / replace / migrate` 归为可能破坏已有用法的操作，将 `add / extend / modify` 归为保留现有目标的操作。按下表对称匹配，交换 A、B 顺序得到同一结论。

| 两项任务对同一目标的声明 | 协调层行为 |
| --- | --- |
| 一方为 `remove / rename / replace / migrate`，另一方为 `add / extend / modify` | 提醒扩展可能失去原入口。例如 A 重命名 `GET /reports`，B 给同一接口加分页 |
| 双方都可能破坏已有用法 | 提醒双方核对最终接口。例如 A 删除一个字段，B 要迁移同一字段。提醒中保留两方各自的目标，不裁定谁优先 |
| 双方均为 `add / extend / modify` | 静默，组合行为仍由候选提交上的检查验证 |

不同目标、缺少操作、仅文件相同或目标描述相似，都不足以产生意图提醒。已写出的改动若出现文本冲突，沿用原有 `ConflictProbe` 的独立证据。声明的比较从双方进入开发时即可进行，不必等两个 worktree 都有文件改动。[文本冲突探测](conflict_probe.py)

**怎样送达。** 在 `_session_runtime_service()` 为 `intent_advisory_v1` 单独装配提醒通道。复用 `is_live()` 选出同一项目中并行开发的原始任务，通过 `step_observations` 把提醒放在各自下一次模型请求中。去重键使用项目 ID、按任务 ID 排序的两方及其对应声明版本、目标和规则。声明版本只在该目标的有效声明变化时更新。沿用 `SessionEvent` 和 `input/admitted` 回执，每个接收方只看到同一提醒一次。投递前重新核对任务与声明，取消或过期则跳过。工作者可忽略提醒，合并与发布继续使用原有队列和验收结果。[协调事件](coordination.py) · [运行时装配](../cli.py)

验收用表驱动测试覆盖两条规则、交换任务顺序、只改同一文件以及同名不同命名空间。双会话用例在双方已声明且工作区尚无改动时触发比较，验证下一次各自请求中均有提醒。更新无关 TODO 或重启后不会重复，撤回声明后待投递提醒失效。再验证单个任务或范围未知时协调模型请求数为零，忽略提醒的任务可以正常进入合并验收。

## 交付顺序

先做第 1、2 项，直接演示“用户补充传到了返工”和“单独正确、组合错误的版本被挡住”。再用 `--coordination intent_advisory_v1` 小范围开启第 3 项。对上述夹具验证通过后，才考虑把提醒作为新建并行项目的默认。已有项目重开仍读取已固定的模式和配置摘要值。发布说明只写实际观测到的拦截、重复提醒数和额外模型请求数。

实现时将新断言加入现有[双会话交付测试](../../../tests/e2e/test_parallel_task_delivery.py)和[协调测试](../../../tests/integration/test_project_coordination.py)。原有候选前移及一次返工的回归可用 `uv run --frozen pytest -q tests/e2e/test_parallel_task_delivery.py -k text_repair_from_accepted_head` 验证。此次归档的实验实现已有严格类型检查欠账，启用生产入口前要区分既有诊断与新增诊断。
