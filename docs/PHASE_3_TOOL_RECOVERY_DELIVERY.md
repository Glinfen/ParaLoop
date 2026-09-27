# P3-03 工具契约与错误恢复交付记录

## 实施范围

本地完成 [TR-01～07](PHASE_3_TOOL_RECOVERY_PLAN.md)：

| 任务 | 已交付内容 |
| --- | --- |
| TR-01 | `legacy_v1` 默认兼容，显式 `recovery_v1`，类型化失败及缺陷矩阵；旧结果和 Effect 在缺少新字段时保持旧序列化与指纹。 |
| TR-02 | schema、准备、Policy 和直接执行共用版本化参数校验；空白路径拒绝并提示 `.`，路径边界先于内容探测。 |
| TR-03 | 准备失败随 Effect 保存；结果、完整诊断与历史引用在同一事务提交；重启后按已提交结果重放。 |
| TR-04 | 编辑失配记录文件基线、匹配数量、位置及虚拟编辑坐标；建议由固定规则生成，失败时不写文件。 |
| TR-05 | 成功和失败保留原结果引用；恢复版失败以有界 JSON 展示 code、类别和完整诊断引用，`read_history` 按 Task 回读；非分层布局也登记历史。 |
| TR-06 | 恢复状态按稳定故障组与已提交调用游标推进；读文件、回读历史或更新 Plan 只增加证据，不算问题解决；达到重复上限停止后续模型调用。 |
| TR-07 | CLI、coding benchmark、SWE-bench runner 显式选择契约版本；报告增加失败码、类别和恢复事件，保留旧统计。FakeProvider 覆盖空路径、编辑、重复改参、文件变化、安全拒绝、审批拒绝与崩溃恢复。 |

## 启用方式与兼容性

CLI 的 `run`、`session start`、`benchmark-code` 和 `tools` 命令支持 `--tool-contract-version recovery_v1`；SWE-bench runner 也支持同名选项。省略选项时保持 `legacy_v1`，已有任务和检查点继续按原契约读取。恢复版任务需要 SQLiteStore，恢复时不能切换契约版本；其诊断引用可通过当前 Task 的 `read_history` 回读。

## 本地验证

- 方案第 5 节列出的定向测试组：220 通过，1 跳过，1 预期失败。跳过项是此 Windows 主机无法创建符号链接；预期失败属于 P3-04 索引复用。
- 全量 `pytest -q -x`：1173 通过，4 跳过，1 预期失败，耗时 571.56 秒。跳过项为未配置的 PGW 真实 Provider、POSIX ownership，以及两个此 Windows 主机不能创建的符号链接场景；预期失败仍属于 P3-04。
- 新增契约、诊断、持久化及恢复测试单独复核：33 通过。
- `ruff check src tests benchmarks`、`ruff format --check src tests benchmarks`、`mypy`：通过。

这些结果仅验证本地规则、持久化与 FakeProvider 流程。Windows 符号链接、真实 Linux 路径及 Docker 链路需在对应环境验收；没有运行付费模型评测。真实解题收益仍由 P3-06 的冻结配置对照评估。
