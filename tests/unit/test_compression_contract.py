"""Replay real failures and check publication using the actual builder."""

import hashlib
import json
from pathlib import Path

import pytest

from patchloop.context.builder import ContextBuilder
from patchloop.context.compaction import check_publication, measure_summary
from patchloop.context.models import ExecutionStateV1
from patchloop.domain import TaskExecutionConfig
from patchloop.prompt_cache.epoch import validate_compression_summary
from patchloop.providers.base import ModelMessage, ModelResponse

FIXTURES = Path(__file__).parents[1] / "fixtures/context_builder/compression_overflow"


@pytest.mark.parametrize("arm,api,old,new", [("A", 1601, 2167, 2297), ("B0", 1935, 2667, 2787)])
def test_original_receipts_reproduce_overflow(arm, api, old, new):
    raw = (FIXTURES / f"{arm}.json").read_bytes()
    metadata = json.loads((FIXTURES / f"{arm}.meta.json").read_text())
    assert hashlib.sha256(raw).hexdigest() == metadata["fixture_sha256"]
    response = ModelResponse.model_validate_json(raw)
    assert response.usage.output_tokens == api
    with pytest.raises(ValueError, match=f"requires {old}"):
        validate_compression_summary(response.content, max_summary_tokens=2048)
    m = measure_summary(response.content, epoch_id=metadata["target_epoch_id"], limit=2048)
    assert m.content_estimated_units == old
    assert m.published_estimated_units == new
    builder = ContextBuilder(ordinary_limit=64000, summary_cap=2048)
    measured, candidate = check_publication(
        builder,
        response.content,
        epoch_id=metadata["target_epoch_id"],
        tools=[],
        messages=[
            ModelMessage(role="system", content="root"),
            ModelMessage(role="user", content="goal"),
        ],
        state=ExecutionStateV1(goal_ref="goal"),
    )
    assert measured.reason_code == "summary_capacity_exceeded"
    assert candidate.decision.reason == "summary_space_unavailable"


@pytest.mark.parametrize("text", ["", "中文" * 30, "a\\b\n" * 20, "src/a/" * 70])
@pytest.mark.parametrize("epoch", ["epoch", "e" * 120])
def test_wrapped_boundary_and_identical_builder_result(text, epoch):
    summary = json.dumps(
        {
            **{
                k: []
                for k in ("constraints", "paths", "decisions", "failures", "tests", "unfinished")
            },
            "next_step": text,
        },
        ensure_ascii=False,
    )
    m = measure_summary(summary, epoch_id=epoch, limit=64000)
    builder = ContextBuilder(ordinary_limit=64000, summary_cap=max(128, m.content_estimated_units))
    kw = dict(
        epoch_id=epoch,
        tools=[],
        messages=[ModelMessage(role="user", content="goal")],
        state=ExecutionStateV1(goal_ref="goal"),
    )
    checked, candidate = check_publication(builder, summary, **kw)
    assert candidate == builder.build(summary=m.normalized_summary, **kw)
    assert checked.reason_code == "summary_capacity_exceeded"
    assert validate_compression_summary(summary, max_summary_tokens=builder.summary_cap)


def test_mandatory_overflow_is_not_repairable():
    summary = (FIXTURES / "A.json").read_text(encoding="utf-8")
    measured, _ = check_publication(
        ContextBuilder(ordinary_limit=300, summary_cap=2048),
        json.loads(summary)["content"],
        epoch_id="epoch",
        tools=[],
        messages=[ModelMessage(role="user", content="mandatory" * 1000)],
        state=ExecutionStateV1(goal_ref="goal"),
    )
    assert measured.reason_code == "mandatory_context_overflow"


def test_policy_legacy_serialization_and_validation():
    assert "compression_policy" not in TaskExecutionConfig().model_dump()
    with pytest.raises(ValueError, match="requires"):
        TaskExecutionConfig(
            append_only_optimization="balanced_v1", compression_policy="summary_repair_v1"
        )


@pytest.mark.parametrize("case", ["json", "extra", "tools", "truncated", "unknown"])
def test_invalid_or_unknown_response_never_enters_repair(case):
    from types import SimpleNamespace

    from patchloop.context.compaction import CompressionFailure
    from patchloop.context.layered_workflow import LayeredWorkflow
    from patchloop.context.models import ContextCompactionIntent
    from patchloop.domain import ToolCall
    from patchloop.providers.base import ModelUsage, ProviderRequest

    response = ModelResponse.model_validate_json((FIXTURES / "A.json").read_bytes())
    if case == "json":
        response.content = "not json"
    if case == "extra":
        response.content = '{"extra":[]}'
    if case == "tools":
        response.tool_calls = [ToolCall(id="x", name="read_file", arguments={})]
    if case == "truncated":
        response.finish_reason = "length"
    if case == "unknown":
        response.usage = ModelUsage()
    intent = ContextCompactionIntent(
        request_id="intent",
        source_epoch_id="old",
        source_fingerprint="a" * 64,
        source_message_count=2,
        history_cursor=0,
        target_epoch_id="new",
        hard=True,
        compression_policy="summary_repair_v1",
    )
    runtime = SimpleNamespace(_pending_context_compaction=intent, _emit=lambda *a: None)
    original = ProviderRequest(
        request_id="original",
        task_id="fixture",
        step_index=1,
        purpose="epoch_compression",
        messages=(ModelMessage(role="user", content="history"),),
    )
    reason = "compression_usage_unknown" if case == "unknown" else "summary_schema_invalid"
    with pytest.raises(CompressionFailure, match=reason):
        LayeredWorkflow._validate_or_repair_summary(
            runtime,
            None,
            response,
            original,
            "segment_capacity",
            ContextBuilder(ordinary_limit=64000, summary_cap=2048),
            {},
            2048,
            lambda: pytest.fail("persisted repair"),
        )
