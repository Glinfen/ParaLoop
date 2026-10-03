# 压缩可靠性 E1a-v2 实验结果

日期：2026-10-02。用户在了解仓库证据发送范围后明确回复“可以，开始实验”。本次执行冻结清单中的九例，没有追加重跑，E1b／E2 未执行。

## 结论

**阶段未通过：九例中六例完成、三例因 Provider 响应截断暂停，三次请求用量未知。真实 repair 发出一次，但未成功返回或发布摘要，不能宣称修复可靠性或摘要保真已验证。**

另有实验执行器缺陷：三个连续未知用量失败应在第六例后停止，但缺失回执被先归为普通 unknown，覆盖了 unknown_usage，后三个 r01 trial 仍被执行。发现问题时该批次已结束，中断没有阻止这三例。此为本次实现与回归覆盖的遗漏，不能把九例齐全当作协议执行正确。后三例保留为偏离协议后的诊断数据，不用于推动阶段通过。

## 冻结与证据

- 服务器：已授权的腾讯云实例；模型、参数、工具和压缩策略保持冻结清单配置。
- 执行源码 SHA256：`8e481d5da5159a8381f3fa1d42a3ff2d176445be08d72c0dcc943bd75638b5ac`。
- [实际授权和清单](../.patchloop/retrieval-improvement-deepseek-cny-v2/E1a/authorization.json)、[原始逐例结果](../.patchloop/retrieval-improvement-deepseek-cny-v2/E1a/results.json)、[原始 summary](../.patchloop/retrieval-improvement-deepseek-cny-v2/E1a/summary.json)。原始文件没有用新分析覆盖。
- [离线重分析](../.patchloop/retrieval-improvement-deepseek-cny-v2/analysis.json)、[原始证据文件哈希](../.patchloop/retrieval-improvement-deepseek-cny-v2/raw-evidence-sha256.json)、[连续人民币账本](../.patchloop/retrieval-improvement-deepseek-cny-v2/ledger-cny.json)。重分析前后逐文件哈希相同。
- 请求开始时间为北京时间 21:07:35 至 21:12:22，共 88 个唯一请求身份；全部开始时间及已结算请求结束时间均通过冻结空闲时段检查，无重复付费请求身份。
- 凭据经 SSH stdin 进入进程；远端未保存项目 `.env`。实验进程已结束。云主机本身未关机或释放，云主机费用不在 LLM 账本内。

## 逐例结果

费用为按冻结人民币费率计算的已知用量金额；未知请求的实际费用不能从缺失回执推算。

| 题目 | 组 | 结果 | 本例已知请求费用（CNY） | 备注 |
| --- | --- | --- | ---: | --- |
| d01 | A | completed | 0.03991200 | 可评分 |
| d01 | B0 | completed | 0.03751236 | 可评分 |
| d01 | B1 | completed | 0.03479716 | 可评分 |
| p01 | A | paused | 0.06731768 | 首次摘要超发布预算；repair 响应截断、用量未知 |
| p01 | B0 | paused | 0.03215408 | 首次压缩响应截断、用量未知 |
| p01 | B1 | paused | 0.03518820 | 首次压缩响应截断、用量未知；应在此停止 |
| r01 | A | completed | 0.02681684 | 停止门槛后误执行，仅诊断 |
| r01 | B0 | completed | 0.01793496 | 停止门槛后误执行，仅诊断 |
| r01 | B1 | completed | 0.02499060 | 停止门槛后误执行，仅诊断 |

所有完成例的机械检查均发现完整证据组可见且被引用，没有无效引用；三组表面上均为 2/3 可评分，但其中每组一例在停止门槛后执行。未做独立盲评，机械检查不能替代正确性、完整性或检索收益结论。

v1 为 7 completed／2 压缩暂停；v2 为 6 completed／3 Provider 截断暂停。小样本、随机性与本次执行偏差均妨碍因果判断，不能将差异全部归因于补丁。

## 压缩链路

p01-A 原始摘要响应已提交：API 输出 1485 tokens，正文 5859 bytes，本地正文估算 2006 单位；带真实发布包装后为 2120 单位，超过 2048 限额。新校验正确阻止发布并发出一次 repair：

`compression-repair-e3b9cc555fb2fb3f336b8088847136acf5b185e872ecf70a16d710c7ed65ff45`

repair 没有可提交的完成响应，Provider 记录 `truncated`，消息为 `provider response ended before generation completed`。没有成功 repair 后文本或发布块，因此无法进行前后保真审查。B0、B1 的首次压缩请求即截断，未进入 repair。三例均未提交新压缩 epoch。现有证据不足以确定服务端截断的更深原因，不将输出预算或其他猜测写成定论。

原始诊断只统计 `context.compression.usage` 成功事件，因此漏计失败 repair，把 real_repair_coverage 写为 false。新只读分析将数据库中的 compression_part 与实际 attempt 事件关联：**repair 尝试 1、已提交用量 0**；准备但未发送的 intent 不计为尝试。这里的“路径触发”不等于“修复成功”。

## 费用核对

| 项目 | CNY |
| --- | ---: |
| 本轮全部已知请求费用，含暂停例的已知部分 | 0.31662388 |
| 其中六个完整结算 trial | 0.18196392 |
| 三个未知 trial 保留的整例上限，占用 3 × 2.75 | 8.25000000 |
| 先前 v1 与预检占用 | 0.49045772 |
| 连续账本保守占用 | **8.92242164** |
| 距 25 CNY 上限剩余预算 | 16.07757836 |

三次未知请求的真实费用尚不明确，上表不是供应商账单核销。暂停例已有费用包含在该例 2.75 的保守预留中，不能再次加到总占用上。门槛后执行三例的已知费用合计 0.06974240 CNY，已纳入账本。未释放未知预留、未补发请求、未增加总上限。

## 事后修复与验证

本地评估版本更新为 `compression-reliability.v2.1`，与已运行的冻结源码区分；没有更新远程实验源码或授权清单，也没有重新付费运行：

1. 明确的状态一致性故障和未知用量证据优先于“回执缺失”。runner 同时保留 CNY guard 的未知用量判断，避免被普通 unknown 覆盖。
2. 压缩诊断统计实际失败尝试，另列已提交用量；不再只凭成功事件判断 repair 是否发出。
3. 新增真实评估链路回归：模拟 Provider 错误由 Runtime 转为 paused Task，使用实际 `_result_row` 与 `assess_trial`，验证连续三例后停止及未知预算不释放；另测缺失回执优先级、失败 repair 与未发送 intent 的区别。

[事后回归](../.patchloop/compression-reliability-v2/postrun-regression.xml)：scoring、CNY、runner、improvement 共 **61 passed**。修改范围 Ruff 与 `git diff --check` 通过。实验前本地／远程各 200 项通过的记录仍保留；它们未覆盖此次暴露的返回暂停任务路径，不能作为该缺陷不存在的证据。原类型检查基线问题仍以 E0 交付记录为准，本次未声称全仓类型检查通过。

原 summary 的旧兼容字段 `reliability_gate=true` 不代表通过；新 runtime_reliability_gate 与 stage_gate 均为 false。事后校正分类同样判为不通过，并确认应停止于第六例。**E1b／E2 不推进，本次补丁没有新的真实模型验证。**
