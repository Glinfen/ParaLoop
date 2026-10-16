# P3：持久化模块整理开发方案

日期：2026-10-16。状态：TASK-01 至 TASK-07 已完成；定向验证 425 项通过、1 项原有失败已复现，交付证据见第 5 节。

实现基线：`463e7f7940b6066648eedb98f577c4bd63f8af42`。本方案承接[模块隔离与渐进重构方案](PHASE_3_MODULE_ISOLATION_REFACTOR_PLAN.md)中的持久化内部拆分，范围为 `persistence.py`、`persistence_contracts.py` 及其直接相关的导入、测试调整。第 1 至 4 节保留原设计和验收要求，第 5 节记录实际交付。

## 1. Goal

把持久化的不同职责分开放置，使历史记录、模型请求账本、执行租约、工具事务和 checkpoint 各有明确的实现位置。对调用方继续提供现有 `SQLiteStore`，保持行为、数据格式和恢复保障。

当前代码中：

- `persistence.py` 约 6,856 行，包含 schema/migration、checkpoint 模型、行编解码、历史与笔记、session/task、execution、effect、approval、Provider 账本及跨表提交。
- `persistence_contracts.py` 约 3,130 行，其中 `FakeStore` 及其支持代码占两千余行。契约本身并没有同等程度地膨胀。
- `sqlite_support.py` 已管理连接、事务基础设施与迁移备份；`workspace/store.py` 已有 `SQLiteWorkspaceMixin`；`events.py` 已负责事件模型与 JSONL 导出。应复用这些边界。

完成后的变化主要是代码归属和依赖关系。普通模型调用、压缩、TODO、Task Notes、工具执行、恢复、历史分页的外部行为保持一致。

本轮不整理 `runtime.py`、`cli.py`，不改变 context/prompt cache 的分工，不简化 TODO/Task Notes，不调整默认压缩策略、预算和提示词。不引入 ORM、事件溯源框架、新数据库、异步落盘队列或新的存储后端；不把历史、checkpoint 和事件重新设计成一种统一数据结构。

## 2. Design

### 2.1 复用依据与适用边界

沿用上一轮已完成的调研，采用以下边界，而不照搬其技术栈：

| 参考 | 已确认的设计 | 本轮采用方式 |
| --- | --- | --- |
| Codex [`history`](https://github.com/openai/codex/blob/main/codex-rs/history/src/lib.rs)、[`rollout`](https://github.com/openai/codex/blob/main/codex-rs/rollout/src/lib.rs)、[`state/runtime`](https://github.com/openai/codex/blob/main/codex-rs/state/src/runtime.rs) | 历史类型、轨迹持久化和 SQLite 状态实现分开组织；存储入口内部再按职责组织 | 保留 facade；把格式、迁移、读写与事务实现分开。文件长度不作为拆分成功的单独标准 |
| Codex [`core/rollout`](https://github.com/openai/codex/blob/main/codex-rs/core/src/rollout.rs) | 旧入口可通过重导出承接新的实现位置 | 保持 `from patchloop.persistence import SQLiteStore, RuntimeCheckpoint` 等现有入口 |
| Claude Code [session](https://code.claude.com/docs/en/how-claude-code-works#work-with-sessions)、[checkpointing](https://code.claude.com/docs/en/checkpointing) | 会话记录与文件回退快照具有不同职责 | 保留 PatchLoop 已有的历史、运行 checkpoint、Workspace/Git 边界。公开文档不足以证明 Claude Code 内部源码目录结构，不据此推断 |
| DeepSeek Harness 本地源码 `packages/core/session`、`packages/session/session-persistence`、`session-persistence-jsonl`、`session-checkpoint-policy` | session 维护事件与消息投影，持久化通过独立接口接入，flush 有明确的持久性边界 | 借鉴职责隔离与明确提交点。PatchLoop 继续使用 SQLite 原子事务，不改成异步 append/flush |

DeepSeek 参考版本为本地 `D:/codes/git/deepseek-harness` 的 `5badb15009ae1756c3afe0ae0cef1faafc290ccc`。关键位置为 `packages/core/session/src/index.ts`、`packages/session/session-persistence/src/index.ts` 和 `packages/session/session-checkpoint-policy/src/index.ts`。Codex 链接指向调研时读取的公开源码入口；不把上游后续变化自动纳入本方案。

### 2.2 目标目录与职责

`persistence.py` 转为包；`persistence_contracts.py` 保留为后端无关契约文件，先移出 FakeStore，不再为七百余行的关联契约增加一层包与兼容转发。

```text
src/patchloop/
├── persistence_contracts.py       异常、guard、Provider 记录与现有 Protocol
├── persistence/
│   ├── __init__.py                兼容导出，不执行初始化或 SQL
│   ├── sqlite_store.py            SQLiteStore 门面、组装、现有 Workspace mixin
│   ├── resources.py               显式的存储资源引用，不承载业务方法
│   ├── schema.py                  现有版本、DDL 和必需列/表声明
│   ├── migrations.py              迁移、旧数据适配、初始化与备份协调
│   ├── checkpoint_models.py       RuntimeCheckpoint 的唯一类定义
│   ├── codec.py                   脱敏、continuation、JSON 编解码
│   ├── rows.py                    复用的行读写，不拥有事务
│   ├── guards.py                  版本、租约、任务更新等存储校验
│   ├── journal.py                 事务内事件、序号与 checkpoint 游标更新
│   ├── history.py                 原始历史、分页、证据目录、工具展示及诊断
│   ├── task_mutations.py          plan/note mutation 与笔记查询、失效写入
│   ├── sessions.py                session/turn/task、step、artifact 登记
│   ├── executions.py              执行租约、workspace writer、managed command
│   ├── provider_requests.py       request/attempt/usage/response 账本事务
│   ├── approvals.py               approval/grant/policy 持久化事务
│   ├── effects.py                 effect 批次、claim、结果与工具结果提交
│   ├── recovery.py                pause/cancel/control、unknown 与恢复处置
│   └── checkpoints.py             两类 checkpoint 读写与发布的事务内复核
└── ...                           其他模块保留现有归属

tests/support/fake_store.py        从契约文件迁出的测试后端
```

这是一组责任边界，不设“每文件必须小于 N 行”的门槛。`checkpoints.py`、`effects.py` 仍可能较长；一个原子操作不得因为行数目标被拆成多次提交。`rows.py` 只承接当前已复用的行级 helpers，不要求把所有内联 SQL 改成通用 CRUD。

以下归属保持不变：`sqlite_support.py` 管理连接配置与事务上下文；`storage.py` 管理原有 JSON TaskStore 和磁盘 artifacts；`memory/store.py` 管理 memory 表；`events.py` 管理事件模型及导出；`observability.py` 管理回放/统计；`workspace/store.py` 管理已有 workspace 表操作。

### 2.3 组装与依赖规则

采用显式委托和模块函数，不新增多个 SQLite mixin，不通过 `__getattr__`、动态绑定或 `Any` 实现方法转发。

1. `SQLiteStore` 保留构造参数、公开方法签名、默认值、返回值和异常语义。方法体只委托给相应职责模块；继承现有 `SQLiteWorkspaceMixin`。运行时、session、context、CLI 的生产调用点不需要批量更换入口。
2. 内部操作函数采用 `operation(resources, ...原参数...)`。`StoreResources` 只包含 `path`、`redactor`、`continuation_codec`、`memory` 等实际资源，不提供业务回调或任意组件查找。组件不得持有整个 `SQLiteStore`。
3. facade 和内部实现共享同一份资源。保留 `store.path/redactor/continuation_codec/memory/last_migration_backup` 的既有访问方式；转发属性时保留现有赋值能力，尤其 `store.memory = ...` 必须立即影响后续内部操作。禁止在组装时把 memory 缓存在各组件，形成替换后仍使用旧实例的情况。
4. 初始化保持现有顺序：创建目录、runtime/memory schema 升级及必要备份、创建 `SQLiteMemoryStore`、完成资源组装。`import patchloop.persistence` 不创建数据库。连接仍按现有操作生命周期打开和关闭，不新增全局长连接。
5. `persistence_contracts.py` 不导入 `persistence` 实现或测试目录；包内部从契约文件导入同一批类型。`RuntimeCheckpoint` 只在 `checkpoint_models.py` 定义，旧入口重导出同一个类，不能复制定义或通过继承模拟兼容。
6. 包内部直接导入所属子模块，不回到 `persistence.__init__` 取类型或函数。codec、rows、guards、journal 不反向导入 facade 或高层事务操作；迁移不依赖 facade。保留既有领域算法依赖，不在这轮重写审批规则、恢复规则或压缩校验算法。

内部协作分两级：

```text
调用方
  → SQLiteStore.公开方法
    → 职责模块的操作函数（保留该方法原有事务入口）
      → 同一 connection 上的 rows / guards / journal / *_tx helpers
```

跨职责写入通过显式 `connection: sqlite3.Connection` 参数复用 helpers。`*_tx` 不开连接、不 commit/rollback，不调用会另开事务的公开操作。典型依赖是 effect/provider/checkpoint → history，effect/recovery → task mutation，task mutation → history 和 `memory.save_batch_in_transaction`。审批消费在 effect claim 内调用事务内 helper。

公开操作中原本存在的先后阶段仍按原顺序保留，不为实现上述结构合并阶段。确需共享的低层 helper 放在唯一 owner；不得通过模块互相调用公开入口形成循环。

### 2.4 必须保留的提交与恢复边界

“同一事务”指原有方法里的整段原子操作。异常检查的先后顺序、幂等返回的位置、锁取得时机也属于兼容范围。

| 原入口/阶段 | 新 owner | 保留的边界 |
| --- | --- | --- |
| `_initialize`、`initialize_runtime_schema` | migrations | `BEGIN IMMEDIATE`、备份、runtime 先于 memory 升级、savepoint/rollback；失败不留下部分升级 |
| `append_turn`、`start_task`、`update_task` | sessions | submission 去重、输入序号、任务版本及已有 journal 与关联记录更新 |
| execution/workspace writer claim/renew/release | executions | 原 owner、token、generation、有效期检查及 fencing；不把取状态和写状态放到不同连接 |
| Provider begin/finish/commit | provider_requests | request/attempt 幂等身份、usage、响应完整性、相关 history/journal；failed response 不变成可回放成功响应 |
| `prepare_effect_batch` | effects | step、顺序固定的 effects、request 状态推进与 journal 原子提交 |
| `claim_effect`、approval resolution/grant consumption | effects / approvals | claim 的策略复核与 grant 消耗仍在原事务中，不通过独立 `consume_grant` 提前提交 |
| `commit_effect`、`commit_tool_result`、`settle_unexecuted_effect` | effects | 结果、call、plan/note mutation、history/display/diagnostic、journal 与既有 checkpoint 游标推进 |
| plan/note mutation | task_mutations | plan revision、任务/checkpoint 投影；note revision、memory source/record、旧记录 supersede 和 history 共用调用者连接 |
| `mark_effect_unknown`、control、`resolve_recovery` | recovery | effect/task/recovery/control 与事件的既有联动，未知结果不得被当作可安全重试 |
| `save_checkpoint(RuntimeCheckpoint)` | checkpoints | guard、harness/reduction/tiered 发布复核、新输入、笔记版本、证据及响应收据检查、checkpoint 和 program publication history 同一事务 |
| `commit_checkpoint(SessionCheckpoint)` | checkpoints | guard、task version、session 归属、引用完整性、checkpoint 与事件提交 |

两类 checkpoint 当前使用同一张 `checkpoints` 表，但具有不同接口和解析语义。本轮不合并模型、不互相改用另一类 API；保留 `save/get_checkpoint` 与 `commit/get_session_checkpoint`。

还须保留事务之间的恢复点：Provider 响应提交后、effect 批次建立前；压缩收据落盘后、checkpoint 发布前；工具执行后、结果提交前。不得把网络调用或真实工具执行包含进 SQLite 写事务，也不得在拆分中增加自动重试来掩盖原有错误。

### 2.5 格式与导入兼容

- Runtime schema 保持版本 **11**；DDL、索引、列、迁移顺序不变。本轮不新增数据库迁移。
- `RuntimeCheckpoint` 字段、validator、JSON 序列化规则和默认值保持；checkpoint 的 `schema_version="1.0"` 及 legacy 适配不变。事件名、序号、history/source key、hash、request/effect identity 不变。
- 沿用 `SecretRedactor`、`ContinuationCodec` 和 `persist_tool_arguments`。搬迁不能把脱敏替换成普通 `model_dump_json`，不能破坏可回放的 continuation 数据。
- `patchloop.persistence` 继续导出原有调用方使用的 `SQLiteStore`、`RuntimeCheckpoint`、`RuntimeSchemaError`、`initialize_runtime_schema`、`RUNTIME_SCHEMA_VERSION`、`CheckpointSchemaError` 等正式入口。异常与契约保持对象身份，不能建立同名新异常。
- 原 `persistence_contracts.py` 的正式模型、异常、Protocol 保持路径和身份，包括当前未列进 `__all__` 但已使用的 `ModelCallStore`、`PolicyStore`、`StateConsistencyError`、`TieredPublicationConflict`。清理 `__all__` 时纳入实际正式导出。
- **FakeStore 是本轮明确迁移的测试入口**：仓库使用点改为 `tests.support.fake_store.FakeStore`，契约文件删除对应导出，不从生产代码反向导入 tests 维持别名。当前检索到的消费者均在测试中。FakeStore 本轮只搬迁，不拆成第二套新架构，不补齐原本未支持的功能。
- 私有 helper、DDL 常量和故障注入的 monkeypatch 路径不承诺不变；测试改为新 owner。公开 facade 方法的 monkeypatch 继续有效，不通过保存早期绑定方法绕过它。

## 3. Implementation Tasks

### TASK-01：固定兼容面并移出 FakeStore

**Goal**：分离契约与测试实现，先固定后续拆分所依据的接口和行为。

**Files / Symbols**

```text
src/patchloop/persistence_contracts.py
tests/support/fake_store.py                         新增
tests/unit/test_persistence_contracts.py
tests/unit/test_session_store.py
tests/unit/test_session_store_transactions.py
tests/unit/test_recovery_service.py
tests/integration/test_execution_ownership.py
tests/integration/test_policy_persistence.py
```

**Changes**

1. 对当前公开 Store 方法、构造参数、实际导入符号及实例属性使用点做一次清单核对，记录基线 commit 和本地变更。本轮不扩张已有 Protocol，也不修改 `execution/model_call_contracts.py` 的消费者边界。
2. 移动 `FakeStore`、`_policy_atomic` 及 fake 专用支持代码到测试目录；保留锁、深拷贝、脱敏、幂等、错误类型和状态转移行为。源文件里的 `_provider_request_identity/_provider_usage_status` 作为 fake 使用的私有 helpers 一起移动；SQLite 中的对应实现随其 owner 搬迁，不借本轮强行合并两个后端。
3. 保留契约的唯一类型定义和现有 Protocol 继承关系；只清理搬迁后无用的 imports/类型变量并整理正式导出。更新上列测试里的 FakeStore 导入。
4. 复用 fake/SQLite 参数化契约测试，不另建逐方法镜像测试。先记录定向测试基线；若已有失败，标注原因，不能靠删断言或更改业务行为取得通过。

**Tests / Done When**

- 执行上列 6 个测试文件；两种后端原有共享契约均通过。
- `src/patchloop` 中无 FakeStore 实现、无 tests 依赖；契约文件不导入 SQLite 实现。
- 已通过基线且随后未受影响的用例不重复运行；后续按实际迁移影响补测。

### TASK-02：建立 persistence 包和基础支持层

**Depends on**：TASK-01。

**Goal**：完成文件转包与基础搬迁，保留唯一 SQLiteStore 和可继续工作的旧入口。

**Files / Symbols**

```text
src/patchloop/persistence.py                       删除，内容迁入包
src/patchloop/persistence/{__init__,sqlite_store,resources}.py
src/patchloop/persistence/{schema,migrations,checkpoint_models,codec,rows,guards,journal}.py
tests/unit/test_sqlite_support.py
tests/integration/test_session_migration.py
tests/integration/test_session_backup.py
tests/unit/test_persistence_layout.py               新增，兼容/依赖专项
```

**Changes**

1. 在同一个变更步骤中把原文件改成包，先把尚未迁出的 Store 方法保留在 `sqlite_store.py`，不并存第二个旧 SQLiteStore 或以 feature flag 切换实现。
2. schema 承接 `_RUNTIME_*` 声明；migrations 承接初始化、`_migrate_legacy_runtime_v0/_legacy_effects/_insert_legacy_effect/_adapt_legacy_checkpoint`。保留 `WORKSPACE_MIGRATION` 的现有来源和顺序。读取 DDL 使用 `schema.<常量>`，方便迁移失败测试在唯一 owner 注入故障。
3. 搬迁 `RuntimeCheckpoint`、`_adapt_checkpoint_json`、行级编解码和脱敏；复用 `storage.decode_task_payload`。不改变 JSON 字段顺序/省略规则等可能影响 digest 的行为。
4. rows 承接现有 `_task/_session/_effect/_provider_*_row`、insert/write helpers；guards 承接版本、任务更新、租约与 owner 校验；journal 承接 `_journal*`、事件插入和 `_advance_checkpoint_event_cursor`。有连接的 helpers 显式接收原 connection。checkpoint 专属发布/引用校验留到 TASK-06。
5. 组装 `StoreResources`，按 2.3 保留属性访问/替换与初始化行为。尚未迁出的私有方法可以暂时薄委托到新支持层；最终删除无生产用途的私有转发。
6. 调整 `_legacy_effects`、`_RUNTIME_MIGRATION_V1/V5` 的测试注入目标至 migrations/schema；不在包入口伪造可写全局变量来同步多个模块。

**Tests / Done When**

- 执行 `test_sqlite_support.py`、`test_session_migration.py`、`test_session_backup.py` 和新增 layout 测试。
- layout 测试覆盖旧导出入口及同一类型身份、生产导入不依赖 tests、不同首个导入模块的冷启动不循环；导入不产生数据库，构造后 schema 与备份行为不变。
- 覆盖正式 `__all__` 和已有实际导入，保留未知新 schema 拒绝启动、legacy 升级失败全回滚、备份可恢复。

### TASK-03：迁移历史、任务变更和会话存取

**Depends on**：TASK-02。

**Goal**：独立放置历史与会话实现，同时保留工具提交所需的事务内 mutation 接口。

**Files / Symbols**

```text
persistence/history.py
  append_history / read_history / list_task_history / get_history_cursor
  store_evidence_catalog / register_tool_call / get_tool_call_sequence / get_registered_tool_call
  append_history_tx / append_tool_display_tx / append_tool_diagnostic_tx / tool_history_content
persistence/task_mutations.py
  apply_task_mutation_tx / apply_note_mutation_tx / get_task_note / list_task_notes
  invalidate_task_note
persistence/sessions.py
  session/turn/task CRUD、append/list_events、prepare_task_execution
  record/list_steps、artifact 登记
```

上列均在 `src/patchloop/` 下；公开 facade 方法仍使用原名。`cancel_task/is_cancelled/fail_state_consistency` 归 TASK-04，工具结果读写归 TASK-05，避免重复 owner。

**Changes**

1. 保持 history 分页、quota、截断/缺失标记、任务隔离、哈希检查、工具序号与证据目录存储行为；`get_tool_diagnostic` 归 history。不要把原始历史替换成模型可见摘要。
2. plan/note 更新继续使用 `PreparedTaskMutation`。传入同一事务 connection 调用 `memory.save_batch_in_transaction`，保留 plan/checkpoint 投影、note revision 和 supersede 的原子性。
3. session/turn/task 方法搬迁时保留 optimistic version、submission 去重、输入修订和 event sequence 的次序；禁止通过 facade 多次调用拼装原本单一事务。
4. 调整 quota 测试从原模块入口转向 `history.HISTORY_BODY_QUOTA_BYTES`；更新历史、诊断故障注入到实际执行的 helper。故障仍在第一次相关写入后触发，断言整体回滚。

**Tests / Done When**

- 执行 `tests/unit/test_session_store.py`、`tests/integration/test_context_history.py`、`tests/unit/test_context_fragments.py`、`tests/integration/test_tool_diagnostics_persistence.py`。
- 执行 `tests/integration/test_verification_runtime.py::test_validation_transaction_rolls_back_and_conflicts_are_not_overwritten` 和 `::test_report_uses_only_readable_archive_references`，保留计划回滚与验证证据断言；不因 monkeypatch 路径变化删掉故障注入。
- 在既有事务测试中补齐缺口：note/memory 或 history 写入失败时，无半条工具回执、半个 note revision 或仅更新的 task/checkpoint plan。若既有用例已覆盖则不新增重复用例。
- `tests/e2e/test_memory_manager_runtime.py` 中替换 `store.memory` 的故障测试仍有效，证明资源替换未被组装缓存绕过。

### TASK-04：迁移执行所有权、控制和恢复

**Depends on**：TASK-03。

**Goal**：执行租约与恢复事务有独立位置，保持跨进程竞争和未知副作用的处理方式。

**Files / Symbols**

```text
src/patchloop/persistence/executions.py
  claim/renew/release/assert_execution、workspace writer
  managed command 登记、查询、终结与 recovery-required 标记
src/patchloop/persistence/recovery.py
  request_pause/cancel/control、settle_control、control 查询
  cancel_task/is_cancelled/fail_state_consistency
  mark_effect_unknown、resolve_recovery、recovery disposition 查询
```

**Changes**

- 完整搬迁原有事务与 guard 校验，使用公共 rows/guards/journal；不移动业务控制决策到 persistence。
- `resolve_recovery` 当前跨 task/effect/approval/tool result/checkpoint 的原子更新保留。与 TASK-05 共用的结果提交片段提成接收 connection 的 helper，禁止改成调用完整公开提交方法。
- `SQLiteWorkspaceMixin` 保持原有继承与资源访问；不重构 workspace 表读写，不修改锁算法、租约时间或自动接管策略。

**Tests / Done When**

- 执行 `tests/integration/test_execution_ownership.py`、`test_execution_takeover_recovery.py`、`tests/unit/test_recovery_service.py`，以及 `tests/unit/test_session_store_transactions.py` 中 unknown/control/recovery 对应测试。
- 执行 `tests/e2e/test_workspace_ownership.py` 与 `test_ownership_contention_matrix.py`，验证继承入口、writer 竞争、旧 owner fencing；测试无需真实模型或服务器。
- 原 journal 插入失败的恢复回滚测试继续断言所有关联表不变，不能只检查抛出异常。

### TASK-05：迁移 Provider、审批与工具提交事务

**Depends on**：TASK-03、TASK-04。

**Goal**：把三类账本各自定位，并保留跨账本原子提交与账本之间的恢复阶段。

**Files / Symbols**

```text
src/patchloop/persistence/provider_requests.py
  begin/finish/invalidate/get/list_provider_*、record_provider_usage
  commit_provider_response、record_provider_failed_response、list_task_provider_attempts
src/patchloop/persistence/approvals.py
  decide/request/replace/resolve_effect_approval、approval 查询
  policy rule、grant 查询/消费/撤销、request_effect_approval_transaction
src/patchloop/persistence/effects.py
  prepare_effects/prepare_effect_batch、claim/commit/get/list_effects
  settle_unexecuted_effect、commit_tool_result、record_tool_call
  get/list_tool_results、list_committed_tool_calls
```

**Changes**

1. 按 2.4 整段搬迁原子操作；跨模块共享审批、结果、history、journal 操作只走事务内 helper。
2. 保留 request 的 purpose、input revision、epoch、compression part 等身份维度；保留 attempt 状态、usage 的 reported/unknown 区分与 continuation 校验。
3. Provider 响应已保存但 effect 批次未建立时仍可恢复，不能为了文件整齐把二者合成一次方法调用或重复请求模型。`prepare_effect_batch` 里的 request 状态推进仍属于 effect 批次事务。
4. `commit_effect/commit_tool_result` 的工具 mutation、历史、诊断和事件失败都必须回滚。按原路径决定是否推进 checkpoint 游标，不给所有提交路径新增相同副作用。
5. grant 消费、approval supersede 和 claim 的校验顺序保持；保留模型/工具原始结果、展示结果及失败响应的区别。

**Tests / Done When**

- 执行 `tests/integration/test_provider_persistence.py`、`test_provider_runtime.py`、`test_policy_persistence.py`、`tests/unit/test_session_store_transactions.py` 中本次受影响的事务测试。
- 保留重复提交相同值成功、相同 identity 不同内容拒绝、旧 owner 拒绝、grant 仅消费一次；失败重放不能生成第二份 effect/history/journal。
- 原 `store._journal` 和 `store._append_tool_diagnostic_tx` 故障注入改到对应模块实际执行位置；SQL trigger 类故障用例继续保留。不能只修改 mock 目标但没有实际触发失败。

### TASK-06：迁移 checkpoint 发布与读取

**Depends on**：TASK-05。

**Goal**：把复杂的 checkpoint 校验留在存储提交边界，迁出 Store 主体而不弱化一致性保证。

**Files / Symbols**

```text
src/patchloop/persistence/checkpoints.py
  save_checkpoint / get_checkpoint / commit_checkpoint / get_session_checkpoint
  verify_reduction_publication_tx / verify_harness_checkpoint_tx
  validate_checkpoint_references、save_checkpoint 内现有 tiered 复核
tests/integration/test_context_recovery.py
tests/integration/test_tiered_compaction_recovery.py
tests/integration/test_fragment_compaction_runtime.py
```

**Changes**

- 将原 `save_checkpoint` 的发布验证和写入整体搬迁，调用现有 context 算法；不把最终复核移到 ContextService 或事务外预检查。
- 保留 receipt、source/history hash、notes snapshot、输入序号、partition/budget、candidate 和 plan 的一致性判断，以及原异常 code/details。现有不同压缩模式的验证范围不变。
- 保留 publication history 与 checkpoint 写入原子性；`commit_checkpoint` 继续采用 SessionCheckpoint 专属引用校验。
- 持久化内部 helper 不调用 `ContextService`、`AgentRuntime`、Provider 网络入口或 ToolGateway。对既有纯算法与数据模型的依赖可以继续保留。

**Tests / Done When**

- 执行上列 3 个集成测试文件，以及 `tests/integration/test_prompt_prefix_recovery.py`、`test_missing_history_recovery.py`、`tests/e2e/test_checkpoint_resume.py`。
- 验证旧 checkpoint 加载及重新保存；压缩响应已落盘后的恢复不重复请求；新输入/笔记/证据变化仍阻止旧候选发布；发布写入异常后数据库保持旧 checkpoint 和旧 publication history。
- 对后者优先复用现有故障测试；若缺失，在真实临时 SQLite 数据库上注入 history 或 journal 写入失败补一项关键回归。FakeStore 的成功不能替代 SQLite 回滚证据。

### TASK-07：收口门面、依赖与交付证据

**Depends on**：TASK-01 至 TASK-06。

**Goal**：确认完成了职责迁移，且没有靠隐藏转发或放宽测试掩盖问题。

**Files / Symbols**

```text
src/patchloop/persistence/sqlite_store.py
src/patchloop/persistence/__init__.py
src/patchloop/persistence_contracts.py
tests/unit/test_persistence_layout.py
tests/unit/test_runtime_module_boundaries.py         保留已有门禁，按需扩展
本文末尾交付记录                                   实施完成后补充
```

**Changes**

1. 清理迁移中临时私有转发；门面只留下组装、资源兼容、公开委托与原 Workspace mixin。不得保留整段 SQL/提交校验，又在子模块复制相同逻辑。
2. 扩展有限的架构门禁：契约不依赖具体持久化/测试，生产包不依赖 tests，基础支持层不反向依赖 facade，高层服务原有禁入 SQLite 门禁继续有效。测试检查关键边界，不对每个文件名、方法行数建立脆弱断言。
3. 用两个独立解释器进程验证先导入 contracts、先导入 persistence 的常见冷启动路径；确认旧入口指向新唯一实现。通过 `uv build --wheel --out-dir .tmp/persistence-refactor-dist` 生成 wheel，用 `zipfile` 核查新包文件和契约文件已打包、没有旧 `patchloop/persistence.py` 或 tests/FakeStore；不修改本机安装环境。
4. 交付记录列出：旧符号到新 owner、实际保留的兼容入口、FakeStore 导入迁移、故障注入位置变化、事务等价证据、已运行命令/数量、基线失败与新增失败的区分。

**Tests / Done When**

- 新增 layout 测试和既有 runtime 模块边界测试通过。
- 对上述原子路径完成回归覆盖；之前通过但此后迁移了依赖 helper 的用例属于受影响范围，需要复验。尚未受影响的实验场景不运行。
- facade 不另存第二份业务状态，不持有跨请求连接，无新增 schema migration，无生产代码对 FakeStore 的依赖。

## 4. Final Verification

按 Task 执行测试并记录结果，最后只补尚未覆盖或被后续修改再次影响的用例，不在结尾机械重跑全部测试。不运行 benchmark、真实 Provider、Docker 验收或 lab-pc 实验；本轮验收目标是确定性的结构、事务和恢复等价。

命令在仓库根目录执行，pytest 路径按各 Task 明确列出的文件/用例组成。例如基础阶段：

```powershell
uv run --frozen pytest tests/unit/test_sqlite_support.py tests/integration/test_session_migration.py tests/integration/test_session_backup.py tests/unit/test_persistence_layout.py
```

静态检查覆盖新生产包、契约、迁出的 fake 和实际修改的测试文件；后者在命令中显式补充：

```powershell
uv run --frozen ruff check src/patchloop/persistence src/patchloop/persistence_contracts.py tests/support/fake_store.py tests/unit/test_persistence_layout.py
uv run --frozen ruff format --check src/patchloop/persistence src/patchloop/persistence_contracts.py tests/support/fake_store.py tests/unit/test_persistence_layout.py
uv run --frozen mypy src/patchloop/persistence src/patchloop/persistence_contracts.py
git diff --check
```

迁移前记录原两个文件的类型检查基线，迁移后区分原有问题与新增问题。新模块边界、委托和函数参数必须有可用类型；不以扩大 `Any`、整文件 ignore 或删除 Protocol 通过检查。原有与整理无关的类型问题单独记录，不把本轮扩大为全仓库类型清理。

| 验收项 | 必须提供的证据 |
| --- | --- |
| 接口兼容 | 正式导入和对象身份、方法参数、属性替换、Workspace 继承入口均保持 |
| 格式兼容 | runtime schema 仍为 11；旧 task/checkpoint/continuation 正常读写，事件和 history 标识不变 |
| 原子性 | SQLite 故障注入显示相关表整体回滚，包含工具结果、mutation、诊断、事件及 checkpoint |
| 幂等与竞争 | 重复提交、身份冲突、旧 owner、grant 消费和并发 writer 用例保持原结果 |
| 恢复 | 响应→effect、收据→发布等中断点仍可恢复，无多余模型调用或重复副作用 |
| 模块隔离 | 契约与 FakeStore 分离；Store 为明确门面；内部没有通过 facade 回调或另开事务拼接原子操作 |

当前没有需要额外实验才能解除的设计阻塞。实施中若发现必须改变现有业务语义才能搬迁，应单独记录具体问题和受影响 Task；先完成不依赖该改变的部分，不把语义修复混入目录整理。

## 5. 实施交付记录

### 5.1 基线与兼容面

实施基线为 `463e7f7940b6066648eedb98f577c4bd63f8af42`。开始时生产代码和测试没有本地修改，只有本文处于未跟踪状态。未修改 runtime、CLI、context 策略、Provider 调用策略或 Workspace mixin；未新增迁移。

对迁移前源文件与最终源文件做了 AST 核对：

- 构造函数及 98 个公开方法的参数、默认值和返回注解全部一致，合计 99 个签名。
- `RuntimeCheckpoint` 的完整类定义、字段顺序、默认值、validator 和序列化配置一致。
- schema 常量和 DDL 的 AST 一致，runtime schema 仍为 11。
- 31 个契约模型、异常和 Protocol 的定义及继承关系一致；`FakeStore` 的完整类定义一致。
- 163 个原操作/helper 中，151 个在归一化资源参数、模块委托和 SQL 缩进后，方法体 AST 一致。其余 12 个逐项核查了初始化返回备份、task/effect 复合插入拆分、note/task 查询和工具回执写入 helper 提取，以及 reduction 参数注解与枚举类型收紧；没有移动 guard、幂等返回、写入顺序或提交点。

实际兼容入口为 `patchloop.persistence` 的 `SQLiteStore`、`RuntimeCheckpoint`、`RuntimeSchemaError`、`initialize_runtime_schema`、`RUNTIME_SCHEMA_VERSION`、`CheckpointSchemaError`、`StateConsistencyError`、`connect_write`。包入口仅重导出对象。正式契约继续位于 `patchloop.persistence_contracts`，`__all__` 补入实际正式类型，包括 `ModelCallStore`、`PolicyStore`、`CheckpointSchemaError`、`StateConsistencyError`、`TieredPublicationConflict` 和已有 `WorkspaceStore`。

`path`、`redactor`、`continuation_codec`、`memory`、`last_migration_backup` 均通过可赋值属性访问同一份 `StoreResources`。初始化顺序仍为建目录、runtime/memory schema 初始化及备份、创建 memory store、组装资源。没有长连接、业务回调注册表、额外 SQLite mixin、动态方法绑定或私有兼容转发。

### 5.2 符号归属和测试入口迁移

下表目录均相对 `src/patchloop/persistence/`。公开方法保留在 `sqlite_store.py`，方法体显式委托到表中 owner；内部原 `_helper` 通常改为不带前导下划线的模块函数，必要时显式接收 `StoreResources` 和原 connection。

| 原符号/职责 | 最终 owner | 补充说明 |
| --- | --- | --- |
| `SQLiteStore` 构造和公开方法 | `sqlite_store.py`、`resources.py` | 98 个公开委托；继承原 `SQLiteWorkspaceMixin` |
| `_RUNTIME_*`、`RUNTIME_SCHEMA_VERSION` | `schema.py` | 唯一 DDL owner |
| `_initialize`、`initialize_runtime_schema`、legacy helpers、`RuntimeSchemaError` | `migrations.py` | `initialize(path)` 返回原迁移备份记录 |
| `RuntimeCheckpoint` | `checkpoint_models.py` | 唯一定义，旧入口重导出同一类 |
| `_adapt_checkpoint_json`、`_decode_task_payload`、脱敏/continuation helpers | `codec.py` | 继续使用 `ContinuationCodec`、`SecretRedactor`、`decode_task_payload` |
| `_task/_session/_effect/_provider_*_row`、insert/write helpers | `rows.py` | 无自有连接/事务；共用 `require_task_note`、`insert_tool_result_tx` |
| `_check_version`、task/owner/lease 校验 | `guards.py` | 调用者连接内复核 |
| `_journal*`、`_insert_event_row`、checkpoint cursor | `journal.py` | `insert_effect_tx` 保留 effect 行与原 policy event 的顺序 |
| history、分页、证据、tool sequence、display、diagnostic | `history.py` | `_redacted_tool_call` 因需要查任务也归这里，codec 不反向依赖业务操作 |
| plan/note mutation、note 查询和失效 | `task_mutations.py` | memory revision/supersede 复用调用者 connection |
| session/turn/task、event、step、artifact | `sessions.py` | `insert_task_tx` 保留 task 行与 root-goal history 的顺序 |
| execution、workspace writer、managed command | `executions.py` | 原 fencing 与租约算法不变 |
| Provider request/attempt/usage/response | `provider_requests.py` | response 与 effects 的提交阶段保持独立 |
| approval、policy、grant | `approvals.py` | claim 中的 grant 消耗没有提前单独提交 |
| effect 批次、claim/commit/settle、工具结果 | `effects.py` | 与 recovery 共用 `rows.insert_tool_result_tx`；只负责回执行，不附加事件或 cursor 副作用 |
| pause/cancel/control、unknown、recovery disposition | `recovery.py` | 保留跨表原子更新和不确定结果处理 |
| 两类 checkpoint 及发布复核 | `checkpoints.py` | 最终验证仍位于写事务内，不合并两类 checkpoint API |

`FakeStore`、`_policy_atomic`、fake 专用 `_provider_request_identity/_provider_usage_status` 和相关支持 imports 迁至 `tests/support/fake_store.py`。原 6 个消费者文件都改从 `tests.support.fake_store` 导入；生产契约不保留 fake 别名，也不依赖 tests。SQLite 的 Provider 私有 helpers 保持独立。

故障注入与私有测试调用的变化：

- `_RUNTIME_MIGRATION_V1/V5` → `persistence.schema`；`_legacy_effects` → `persistence.migrations`。
- `HISTORY_BODY_QUOTA_BYTES` → `persistence.history`。
- `store._journal` → `journal.journal`；`store._insert_event_row` 子类覆盖 → `journal.insert_event_row` 的受控 monkeypatch。
- `_append_history_tx/_append_tool_diagnostic_tx` → `history.append_history_tx/append_tool_diagnostic_tx`。
- `_apply_task_mutation_tx/_apply_note_mutation_tx` → `task_mutations` 对应函数；`_write_grant` → `rows.write_grant`。
- `_decode_task_payload` 的测试导入改到 codec；未删除旧用例的异常与回滚断言。公开 `save_checkpoint`、`store_evidence_catalog` 等测试覆盖仍经过 facade。
- 离线证据索引脚本 `tests/support/collect_framework_execution_proof.py` 改为收录新包全部源文件，避免继续引用已删除的 `persistence.py`；未执行实验。

### 5.3 原子性、恢复和模块边界证据

复用了原有 SQLite/FakeStore 参数化契约、SQL trigger、journal 和 diagnostic 故障测试。5 个原 event 插入故障测试改为在实际 event 行插入后抛错，继续断言 turn/session、effect/result、unknown/task、recovery disposition/event 的整体回滚。

新增的 `test_tool_mutation_failure_restores_all_related_tables` 有 3 个场景：note memory supersede 后失败、note 与工具回执写入后 history 失败、plan/task/checkpoint 更新及工具回执写入后 history 失败。比较真实临时 SQLite 数据库的完整 `iterdump()`，并断言无新工具结果、note 保持旧 revision、task/checkpoint plan 一致。替换后的 `store.memory` 在同一 connection 上完成两次写入后触发故障，验证内部操作没有缓存旧 memory 实例。

新增 `test_checkpoint_publication_atomicity.py`：保留已有 publication history，保存新 checkpoint 并写入新 publication history 后抛错，证明 checkpoint 与全部数据库内容都恢复到原值。

`test_persistence_layout.py` 包含 7 项检查：兼容导出/类型身份和正式 `__all__`、两种首导入顺序的独立进程、导入禁止打开数据库且不加载 tests、共享可赋值资源、生产/契约/基础层依赖、facade 仅组装和显式委托、事务内 helpers 不打开或提交连接。原 20 项 runtime 模块隔离门禁保持通过。

### 5.4 验证命令与结果

所有 pytest 均为离线定向用例，默认排除 `full_evaluation`。运行使用工作区缓存和临时目录，避免当前 Windows 沙箱的系统缓存/临时目录权限问题；各组使用不同的 `--basetemp`，没有并发复用临时目录。公共命令前缀为：

```powershell
$env:UV_CACHE_DIR = Join-Path (Get-Location) '.tmp/uv-cache'
$env:TEMP = Join-Path (Get-Location) '.tmp/process-temp'
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Force $env:TEMP | Out-Null
# 下列各组均以此形式运行，路径见表：
uv run --frozen pytest --basetemp .tmp/<组名> -o cache_dir=.tmp/<缓存名> <用例路径> --tb=short
```

表中的 `unit/`、`integration/`、`e2e/` 路径均位于 `tests/` 下。

| 组别 | 显式指定的文件/用例 | 结果 |
| --- | --- | --- |
| 迁移前基线 | TASK-01 列出的 6 个文件 | 121 passed |
| 契约、schema、迁移、备份 | 上述 6 个文件，加 `unit/test_sqlite_support.py`、`integration/test_session_migration.py`、`integration/test_session_backup.py` | 144 passed；5 个旧私有注入位置失效，修正后在事务组复验通过 |
| 历史、mutation、兼容读取 | `unit/test_session_store_transactions.py`、`integration/test_context_history.py`、`unit/test_context_fragments.py`、`integration/test_tool_diagnostics_persistence.py`、TASK-03 指定的 2 个 verification 用例、`e2e/test_memory_manager_runtime.py`、`unit/test_task_notes.py`、`unit/test_storage.py`、`unit/test_engineering_properties.py` | 111 passed；1 个系统临时目录权限失败，设置 TEMP/TMP 后单独复验 1 passed |
| 执行、竞争、Provider | `integration/test_execution_takeover_recovery.py`、`e2e/test_workspace_ownership.py`、`e2e/test_ownership_contention_matrix.py`、`integration/test_provider_persistence.py`、`integration/test_provider_runtime.py` | 21 passed，1 个已复现的基线失败，见下文 |
| checkpoint/压缩恢复 | `integration/test_context_recovery.py`、`test_tiered_compaction_recovery.py`、`test_fragment_compaction_runtime.py`、`test_prompt_prefix_recovery.py`、`test_missing_history_recovery.py`、`e2e/test_checkpoint_resume.py` | 初轮 135 passed；共用回执 helper 收口后再次 135 passed（383.27 秒） |
| 新门禁及关键回归 | `unit/test_persistence_layout.py`、`unit/test_runtime_module_boundaries.py`、`unit/test_checkpoint_publication_atomicity.py`、3 个新增 mutation 场景、`integration/test_runtime_reliability.py` 的 plan conflict 和 v10 migration 用例 | 前 32 项通过；v10 用例在沙箱内的 asyncio socketpair 初始化停住，诊断后单独在沙箱外运行 1 passed |
| 共用工具回执 helper 复验 | `unit/test_session_store_transactions.py`、`unit/test_recovery_service.py`、`integration/test_execution_takeover_recovery.py`、`integration/test_tool_diagnostics_persistence.py`、`unit/test_storage.py` | 74 passed |
| note/evidence 冲突测试入口复验 | `integration/test_compaction_fidelity_runtime.py::test_authority_and_note_conflicts_do_not_advance_epoch` | 3 passed |
| 最终历史及边界复验 | layout、publication atomicity、context history、TASK-03 的 2 个 verification 用例、provider persistence、memory manager e2e | 30 passed |
| task 插入 owner 收口复验 | `unit/test_session_store.py` | 40 passed |

各组含必要复验，不能相加作为独立用例数。对上述路径统一 `--collect-only` 去重后为 **426 项**；最终为 **425 项通过、1 项已复现的基线失败，无新增失败**。

唯一业务基线失败是 `tests/integration/test_provider_runtime.py::test_retry_reservation_releases_only_a_confirmed_unsent_attempt[True]`：断言要求任务完成，但运行时在已发送请求用量未知时暂停，report 为 `provider usage is unknown; automatic continuation is paused`。在独立解释器中加载迁移前保存的原 `persistence.py` 并只运行该用例，得到相同失败。未改断言、未增加 xfail，也未更改 Provider/runtime 语义；它不属于本轮目录整理引入的回归。

初始 uv 缓存失败、pytest 系统临时目录失败和 asyncio 本机 socketpair 阻塞均单独定位为环境限制。socketpair 阻塞用 `faulthandler_timeout=20` 取得调用栈后中断原进程，再申请沙箱外执行单个离线用例。另有一次用例选择拼写错误，未收集到测试，随后按实际用例名运行通过；不计入通过数量。

静态检查：

```powershell
$changedTests = @(git diff --name-only --diff-filter=M -- tests | Where-Object { $_ -like '*.py' })
uv run --frozen ruff check src/patchloop/persistence src/patchloop/persistence_contracts.py tests/support/fake_store.py tests/unit/test_persistence_layout.py tests/unit/test_checkpoint_publication_atomicity.py $changedTests
uv run --frozen ruff format --check src/patchloop/persistence src/patchloop/persistence_contracts.py tests/support/fake_store.py tests/unit/test_persistence_layout.py tests/unit/test_checkpoint_publication_atomicity.py $changedTests
uv run --frozen mypy src/patchloop/persistence src/patchloop/persistence_contracts.py
git diff --check
```

Ruff 覆盖 44 个新增/修改 Python 文件。mypy 检查新包及契约共 20 个文件，结果为 `Success: no issues found`。迁移前两文件有 3 个已有类型错误：证据目录返回 Any、reduction 发布 helper 参数缺少注解、ProviderRequest 的 purpose 使用普通字符串。迁移中通过内部参数注解和既有枚举解决；公开 facade 参数仍保持原签名，没有扩大 Any、整文件 ignore 或删除 Protocol。

打包命令为 `uv build --wheel --out-dir .tmp/persistence-refactor-dist`。首次因沙箱网络限制无法获取 setuptools，按权限机制重试后成功，最终以 `uv build --offline --wheel --out-dir .tmp/persistence-refactor-dist` 复用缓存构建，避免依赖元数据重新校验网络。通过 `zipfile` 逐字节比对确认 wheel 与最终源码一致，并核查其包含 19 个新 persistence 包文件和契约文件，不含旧 `patchloop/persistence.py`、tests、FakeStore 或工作区缓存；没有安装 wheel 或修改本机安装环境。

没有运行 benchmark、真实模型请求、Docker 验收或服务器实验。没有修改工具/模型默认策略，也没有提交或推送 Git。
