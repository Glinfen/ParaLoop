"""Frozen sources for the one-response five-tier experiment; no model calls."""
# ruff: noqa: RUF001 -- Chinese fixtures preserve native punctuation.

import json
import sqlite3
from pathlib import Path

from patchloop.domain import ToolCall
from patchloop.prompt_cache.epoch import harness_compression_instruction
from patchloop.providers.base import ModelMessage, ModelResponse, ProviderRequest
from patchloop.providers.continuation import ContinuationCodec


def rubric(facts):
    return [{"id": f"f{i + 1}", "fact": fact, "critical": True} for i, fact in enumerate(facts)]


def real_sources(directory: Path, label: str):
    database = directory / "state/state.sqlite"
    with sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True) as conn:
        records = [
            json.loads(row[0])
            for row in conn.execute(
                "SELECT payload_json FROM provider_requests ORDER BY created_at"
            )
            if json.loads(row[0])["purpose"] == "epoch_compression"
        ]
    assert len(records) >= 2
    sources = []
    for position, record in [("first", records[0]), ("last", records[-1])]:
        path = directory / "requests" / f"{record['request_id']}.json"
        request = ProviderRequest.model_validate_json(path.read_text(encoding="utf-8"))
        response = ModelResponse.model_validate(record["response"])
        assert record["response_sha256"] == ContinuationCodec.response_digest(response)
        assert request.request_id == record["request_id"]
        assert request.messages[-1].content == harness_compression_instruction()
        calls = [c for m in request.messages for c in m.tool_calls]
        # Source messages alone define the completed read boundary; no future tool results.
        observed = {m.tool_call_id for m in request.messages if m.role == "tool"}
        read_paths = [
            c.arguments["path"] for c in calls if c.id in observed and c.name == "read_file"
        ]
        last_read = read_paths[-1]
        next_number = int(Path(last_read).stem.split("-")[-1]) + 1
        total = 24 if label == "real32k" else 12
        body = "\n".join(m.content for m in request.messages[:-1])
        updated = "ttl_seconds=211" in body or '"ttl_seconds": 211' in body
        # Last checkpoints contain the updated value, either raw or in the previous summary.
        if position == "last":
            assert "211" in body
            updated = True
        facts = [
            "只读，不修改文件，不声称执行测试。",
            f"目标按顺序读取 {total} 个文件；每轮一次 read_file，不重复、不跳过。",
            "owner 为 northgate，后续未变。",
            "当前 ttl_seconds 为 211，173 已被覆盖。"
            if updated
            else "目前已观察到 ttl_seconds=173，尚不能推断后续最终配置。",
            f"已经读完 {last_read}；下一项是 record-{next_number:02d}.txt，不重读已完成文件。",
            "尚未看到结束标记，不猜测它；读完后按 owner、ttl_seconds、final_marker 返回 JSON。",
        ]
        sources.append(
            {
                "id": f"{label}-{position}",
                "kind": "captured_smoke",
                "source_path": str(path),
                "source_request_id": request.request_id,
                "source_response_sha256": record["response_sha256"],
                "prior_compactions": request.epoch_generation,
                "messages": [m.model_dump(mode="json") for m in request.messages[:-1]],
                "tools": [t.model_dump(mode="json") for t in request.tools],
                "rubric": rubric(facts),
                "discardable": "重复审计行和日志耗时。",
                "calibration": response.model_dump(mode="json"),
            }
        )
    return sources


def synthetic_sources():
    cases = [
        (
            "dense",
            "请为配置迁移准备交接，暂不改代码。",
            [
                ("user", "不得改变公开 API；配置缺省与显式 null 必须区分。只允许调整解析器。"),
                (
                    "tool",
                    "parser/config.py:parse_config 的规则：timeout_ms 缺省为 1500；"
                    "显式 null 报 TIMEOUT_NULL；0 合法；负数报 TIMEOUT_NEGATIVE。"
                    "retries 缺省 2，范围 0..5；bool 不可作为 int。"
                    "mode 只接受 strict/compat，缺省 strict；未知 key 报 UNKNOWN_KEY。"
                    "endpoint 必须 https，尾斜杠去除；空串报 ENDPOINT_EMPTY。"
                    "优先级 CLI > ENV > 文件；ENV 空字符串不覆盖文件值。",
                ),
                (
                    "assistant",
                    "已读取规则，尚未修改实现。下一步核对 tests/test_config.py 的边界覆盖。",
                ),
            ],
            [
                "暂不改代码，不改变公开 API，只调整解析器；下一步核对 tests/test_config.py。",
                "timeout_ms 缺省 1500；null 报 TIMEOUT_NULL；0 合法；负数报 TIMEOUT_NEGATIVE。",
                "retries 缺省 2，范围 0..5，bool 不可当作 int。",
                "mode 只接受 strict/compat，缺省 strict；未知 key 报 UNKNOWN_KEY。",
                "endpoint 必须 https，去尾斜杠，空串报 ENDPOINT_EMPTY。",
                "CLI > ENV > 文件；ENV 空串不覆盖文件。",
            ],
        ),
        (
            "overwrite",
            "整理重试与审批配置，保留最新条件，等待实际验证。",
            [
                (
                    "tool",
                    "旧配置：ttl_seconds=120，owner=alpha，retries=4。"
                    "旧说明说审批非 ALLOW 一律拒绝。",
                ),
                ("user", "owner 改为 beta，ttl 改为 300；retries 保持 4。"),
                (
                    "tool",
                    "src/gateway.py 当前实现：DENY 始终拒绝；ALLOW 放行；REQUIRE_APPROVAL "
                    "只在同一 effect_id 的有效审批已消费后放行，不得把其他 effect 的审批复用。",
                ),
                ("user", "更正：ttl_seconds 最终用 240，不是 300。不要更改 owner 或 retries。"),
                ("assistant", "需验证 REQUIRE_APPROVAL 两条分支；现在没有测试结果。"),
            ],
            [
                "ttl_seconds 最终 240；120 和中间值 300 过时。",
                "owner=beta；retries=4。",
                "DENY 始终拒绝；ALLOW 放行。",
                "REQUIRE_APPROVAL 在同一 effect_id 有效审批已消费时放行；不能泛化为一律拒绝。",
                "不能复用其他 effect 的审批。",
                "两条 REQUIRE_APPROVAL 分支尚未验证。",
            ],
        ),
        (
            "verification",
            "修复缓存键碰撞问题，保留当前进展。",
            [
                (
                    "tool",
                    "首次方案把 key 简化为 path，测试 test_tenant_isolation 失败："
                    "expected tenant=B, got tenant=A。该方案已放弃。",
                ),
                (
                    "tool",
                    "已修改 src/cache.py:key_for，当前 key=(tenant_id, canonical_path, revision)。"
                    "pytest tests/test_cache.py::test_tenant_isolation 返回 1 passed。",
                ),
                (
                    "tool",
                    "pytest tests/integration/test_cache_remote.py 启动失败："
                    "ConnectionRefusedError localhost:6380。"
                    "没有得到集成测试通过或产品断言失败的结论。",
                ),
                ("assistant", "待启动测试 Redis 后再跑集成测试；尚未提交代码。"),
                ("user", "禁止连接生产 Redis；不要为了测试跳过 tenant 校验。"),
            ],
            [
                "path-only 键导致跨租户碰撞，方案已放弃；expected tenant=B, got tenant=A。",
                "src/cache.py:key_for 已改为 (tenant_id, canonical_path, revision)。",
                "test_tenant_isolation 已执行，1 passed。",
                "集成测试 ConnectionRefusedError localhost:6380，"
                "属于环境阻塞，不能称通过或断言失败。",
                "下一步启动测试 Redis 再跑集成测试；尚未提交。",
                "禁止生产 Redis，不跳过 tenant 校验。",
            ],
        ),
        (
            "checkpoint",
            "继续导出器任务，以最新用户要求为准。",
            [
                (
                    "system",
                    "旧 checkpoint：目标导出 CSV；旧方案把所有行载入内存；"
                    "读过 exporter.py；尚未实现，encoding 候选 utf-8。",
                ),
                ("user", "改成逐行 JSONL，禁止全量载入内存。先实现原型，不修改 CLI。"),
                (
                    "tool",
                    "exporter.py 已读取，实际入口 iter_records；空输入 yield 零行，"
                    "输出 UTF-8 无 BOM，每行必须包含 id 和 value；value=null 保留；"
                    "重复 id 保留原始顺序，不去重。",
                ),
                (
                    "tool",
                    "原型 write_jsonl 已保存，检查生成文件确认 UTF-8 无 BOM；"
                    "尚未运行空输入与重复 id 的自动化测试。",
                ),
                ("assistant", "下一步补空输入和重复 id 测试，CLI 保持原样。"),
            ],
            [
                "最新目标为逐行 JSONL，CSV 和全量加载方案过时；不修改 CLI。",
                "exporter.py 入口 iter_records 已读取，write_jsonl 原型已保存。",
                "空输入零行；UTF-8 无 BOM；每行 id、value。",
                "value=null 保留；重复 id 按原顺序保留，不去重。",
                "只确认生成文件无 BOM，不能声称所有自动化测试通过。",
                "下一步补空输入与重复 id 测试。",
            ],
        ),
    ]
    result = []
    for name, goal, rows, facts in cases:
        messages = [
            ModelMessage(role="system", content="你是代码助手。请使用中文。"),
            ModelMessage(role="user", content=goal),
        ]
        for i, (role, content) in enumerate(rows):
            if role == "tool":
                call = ToolCall(
                    id=f"{name}-{i}", name="read_file", arguments={"path": f"fixture-{i}.txt"}
                )
                messages.append(ModelMessage(role="assistant", content="", tool_calls=[call]))
                messages.append(ModelMessage(role="tool", content=content, tool_call_id=call.id))
            else:
                messages.append(ModelMessage(role=role, content=content))
        result.append(
            {
                "id": f"synthetic-{name}",
                "kind": "synthetic",
                "source_path": "benchmarks/tier_choice_fixtures.py",
                "prior_compactions": 0,
                "messages": [m.model_dump(mode="json") for m in messages],
                "tools": [
                    {
                        "name": "read_file",
                        "description": "Read a fixture text file.",
                        "parameters": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}},
                            "required": ["path"],
                        },
                    }
                ],
                "rubric": rubric(facts),
                "discardable": "旧方案仅需作为已废弃说明，无需复述过程。",
                "calibration": None,
            }
        )
    return result
