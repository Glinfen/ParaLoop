# 默认压缩 baseline 真实模型验收结果

## 结论与范围

2026-10-12 在 `lab-pc` 使用 `local-openai / gpt-6.1-sol` 完成一次真实任务。新的默认 `append_only + harness_v1` 通过本轮 14 项工程检查：4 次压缩均成功，压缩后继续执行，近期原始工具结果得到保留，首次摘要持久化后的中断恢复没有重复调用模型。

本轮仅验证这次默认策略改动及其直接影响的恢复链路，没有重跑此前通过的 TODO、task notes、检索、history read、sandbox 等专项场景，也没有运行 benchmark 或全量回归。本轮没有修改生产实现。

这是一条受控连续读取任务的工程 smoke，不代表复杂任务正确率或摘要语义保真已经全面达标。任务所需三个最终值均正确；模型多返回了 `sources`，严格输出对象相等检查为 false，原始检查结果保留不改。

## 冻结配置与工作区

| 项目 | 本轮配置 |
| --- | --- |
| 服务端目录 | `/home/glinfen/patchloop-harness-baseline-20261012` |
| Python | 复用工程收尾目录中的 Python 3.12.3 虚拟环境；`PYTHONPATH=src` 指向本轮代码 |
| 代码 | 基于 `3491dc1` 的当前工作区快照，包含未提交的默认 baseline 实现；不是该提交本身的验收 |
| 快照 | 609 个文件，逐文件 SHA-256 校验通过，清单见 `source-manifest.json` |
| Provider | `local-openai`，Chat Completions，`gpt-6.1-sol`，reasoning effort 为 `high` |
| 网络 | 通过 SSH 将服务器 `127.0.0.1:16421` 转发至本机代理 `127.0.0.1:64201` |
| 默认策略 | 使用 `TaskExecutionConfig(provider=binding)` 的默认值；没有开启选档或覆盖为实验策略 |
| 上下文窗口 | 默认 32,000 本地估算单位 |
| 普通请求上限 / 软触发线 | 31,653 / 25,322 本地估算单位 |
| 摘要发布上限 | 7,913 本地估算单位 |
| 单次生成上限 | 8,192 API tokens，普通调用与压缩调用一致 |
| Provider 容量配置 | 本次 binding 冻结为 128,000；这是验收配置，并非官方最大容量声明 |
| 任务防护 | 32 步、1,200 秒、累计输入 2,000,000 / 输出 262,144 tokens；无紧费用限额 |
| 自动请求重试 | 0 |

binding 沿用旧 smoke 的占位计价，只用于预算预留，不能作为实际账单。

## 任务与检查方法

入口为 `benchmarks/harness_baseline_smoke.py`。生成 24 个只读记录文件，每个包含一条业务信息和 72 行无关审计数据。模型按顺序、每轮一次 `read_file` 完整读取，最后汇总 owner、发生过覆盖更新的 TTL、结束标记。测试使用真实 Runtime、ProviderFactory、工具网关与 SQLite 持久化。

在首次压缩响应已保存、epoch 尚未替换时，测试 Runtime 注入一次中断，然后从保存的 task/checkpoint 恢复。检查 Provider 请求、attempt、响应哈希和后继消息列表，而不是仅凭最终回答判断恢复成功。

本次检查确认：

- 24 个文件按顺序各读取一次，24 个工具 effect 全部成功，文件哈希未变。
- 4 个压缩请求均保留上一次普通请求的原始消息前缀和工具定义，仅在末尾追加压缩指令。
- 每个新 epoch 只保留一份合并摘要，继续执行时保留完整近期工具调用/结果。
- 摘要生成额度继承普通请求的 8,192，而不使用较小的本地摘要额度替代。
- 首次恢复直接复用已保存响应，未重复发送压缩请求。
- 29 个请求对应 29 次 attempt；持久化响应可通过 ContinuationCodec 校验，usage 无未知项。

本轮进入真实模型前，仅运行新增入口的离线自检：`tests/integration/test_harness_baseline_smoke.py`，1 passed。Ruff 检查、格式检查及 `git diff --check` 通过。此前已通过的生产单元/集成测试未重复运行。

## 实际运行结果

时间为北京时间 11:48:11 至 11:53:03，约 4 分 53 秒。共 25 次普通调用、4 次压缩调用，无选档调用。

以下长度均为本地估算单位，不是 Provider usage tokens；压缩后长度包含新摘要、保留的近期消息、尚未发送的后缀及重建状态。

| 压缩序号 | 触发步骤 | 候选长度 | 压缩后长度 | 摘要长度 | 保留的旧工具结果数 |
| --- | --- | --- | --- | --- | --- |
| 1 | 6 | 27,362 | 11,402 | 1,079 | 1 |
| 2 | 10 | 26,436 | 11,296 | 1,322 | 1 |
| 3 | 15 | 27,723 | 10,938 | 1,469 | 1 |
| 4 | 21 | 26,184 | 11,744 | 1,487 | 2 |

4 次均在软阈值处成功完成，无摘要超限、截断、硬窗口暂停或无收益拒绝。恢复日志中的额外 `recovering_compression` 决策不是第五次模型压缩调用。

Provider 报告累计输入 **456,843** tokens、输出 **5,094** tokens，缓存命中 **317,824** tokens，报告命中率约 **69.57%**。这只是本条 smoke 的观测，不是缓存命中率验收目标，也不证明真实计费优惠；实际账单未知。

模型最终返回：

```json
{"owner":"northgate","ttl_seconds":211,"final_marker":"BASELINE-END-7429","sources":{"owner":"record-02.txt:1","ttl_seconds":"record-06.txt:1","final_marker":"record-24.txt:1"}}
```

三个要求的值全部正确，额外字段导致 `fixture_answer_matches=false`。独立审计记录 `requested_answer_values_match=true` 和 `extra_answer_fields=["sources"]`；不将输出形状偏差描述为事实丢失，也不将此单例作为全面语义保真结论。本轮未开展独立语义审核或无压缩配对实验。

## 预检查发现的限制

最初尝试用 8,000 窗口和 12 个文件缩短测试时，离线自检在调用压缩模型前暂停。夹具使用大量重复的 `audit-row=...` 键值，旧语义记忆抽取路径产生了大量 superseded 值和失效记录。第 3 步的重建快照为 2,821 单位，超过该配置的快照上限 765，调度器返回 `insufficient_rebase_headroom`，约束为 `memory_snapshot_limit_exceeded`。

这不是一次真实模型摘要失败。正式 smoke 改为默认 32,000 窗口，并用自然语言审计行替代重复键值，避免把记忆事实抽取压力混入压缩机制测试。两项条件同时改变，因此本轮不能断言仅增大窗口就能解决原始夹具问题。

这条“小窗口 + 大量记忆失效记录”的限制仍未修复，也没有验证默认窗口下同一原始夹具的表现。不能据本轮通过而宣称任意任务/窗口都不会被记忆快照阻塞。原始诊断保留在 `.patchloop/pytest-harness-live-runner-v2/test_live_runner_requires_comp0/run/`。

## 证据、复现与清理

本地归档目录：`.patchloop/harness-baseline-live-20261012/`。

- `source.tar.gz`、`source-manifest.json`：测试源代码和清单。
- `binding.json`：无凭据的冻结配置。
- `results/live-v1/engineering-checks.json`：14 项机械检查及压缩事件。
- `results/live-v1/task-result.json`：最终结果和完整计数。
- `results/live-v1/requests/`、`results/live-v1/state/`：原始请求、SQLite、trace、checkpoint。
- `results/live-v1/injected-interruption.json`：受控中断点与响应哈希。
- `results/audit.json`：下载后独立核对、业务值检查与凭据扫描。

结果包 `live-v1-results.tar.gz` 两端 SHA-256 一致：

```text
191fd6234a3d34cf93ed1eae8d5316970470e5a2d5918cc88d365e90d043e26b
```

重放真实验收需要重新配置凭据及本地代理隧道，并选择不存在的新输出目录；不要覆盖这次证据。对应命令如下（没有自动再次执行）：

```bash
PYTHONPATH=src /home/glinfen/patchloop-closeout-20261012/.venv/bin/python -u \
  -m benchmarks.harness_baseline_smoke \
  --binding binding.json --env-file credential.env \
  --output live-new --execute-authorized
```

临时凭据已从服务器和本地测试目录删除，SSH 转发已关闭；归档文件扫描未发现本轮 API key。根目录原有 `.env` 保持不变。原始证据位于已忽略的 `.patchloop/`，无需新增 gitignore 规则。
