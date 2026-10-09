import json
from itertools import pairwise

import pytest
from pydantic import ValidationError

from patchloop.compaction_config import tiered_experiment_profile
from patchloop.context import tiered
from patchloop.context.builder import ContextBuilder, context_block
from patchloop.context.engine import ContextEngine
from patchloop.context.models import ExecutionStateV1, TieredCompactionState
from patchloop.context.presentation import semantic_hash
from patchloop.domain import TaskExecutionConfig
from patchloop.providers.base import ModelMessage, ProviderRequest
from patchloop.runtime import AgentRuntime
from tests.support.tiered_fixtures import config, selected, summary


@pytest.mark.parametrize(
    "updates",
    [
        {"tier_limits_local_units": {"small": 128, "medium": 128, "large": 300}},
        {"tier_limits_local_units": {"small": 128, "medium": 256}},
        {"tier_limits_local_units": {"small": True, "medium": 256, "large": 300}},
        {"summary_output_token_limits": (1, 3, 2)},
        {"summary_output_token_limits": (1, 2)},
        {"selection_max_output_tokens": 0},
    ],
)
def test_invalid_config(updates):
    with pytest.raises(ValidationError):
        config(**updates)


def test_strategy_config_and_legacy_serialization():
    assert "tiered_compaction" not in TaskExecutionConfig().model_dump()
    for kwargs in ({"tiered_compaction": config()}, {"compression_policy": "tiered_summary_v1"}):
        with pytest.raises(ValidationError):
            TaskExecutionConfig(**kwargs)
    profile = tiered_experiment_profile("tiers-1024-2048-4096-v1")
    assert profile.summary_output_token_limits == (4096, 8192, 8192)


@pytest.mark.parametrize(
    "text",
    [
        '{"status":"selected","tier":"large","reason":"x"}',
        '{"status":"selected","tier":"small","reason":"x","extra":1}',
        '{"status":"selected","tier":"small","reason":1}',
        '{"status":"selected","tier":"small","reason":"' + "x" * 513 + '"}',
        '{"status":"selected","status":"selected","tier":"small","reason":"x"}',
        '{"status":"summary","tier":"small","summary":{}}',
    ],
)
def test_strict_selection(text):
    with pytest.raises(ValueError):
        tiered.parse_response(text, selected_tier=None, available=["small"])


def make_state(*, ordinary=12000, binding=None):
    binding = binding or AgentRuntime._binding_for_provider(None, None)
    builder = ContextBuilder(
        ordinary_limit=ordinary, provider_binding=binding, max_output_tokens=512, summary_cap=4096
    )
    cfg = config()
    layout = builder.build(
        epoch_id="target",
        messages=[ModelMessage(role="system", content="fixed")],
        tools=[],
        state=ExecutionStateV1(goal_ref="goal"),
    )
    capacity = tiered.publication_capacity(builder, layout, [], cfg, binding)
    digest = semantic_hash(layout.model_dump(mode="json"))
    state = TieredCompactionState(
        config=cfg,
        config_hash=semantic_hash(cfg.model_dump(mode="json")),
        template_hash=tiered.template_hash(cfg),
        layout_hash=digest,
        snapshot_hash=digest,
        layout=layout,
        capacity=capacity,
        available_tiers=capacity["available_tiers"],
        dialogue=(
            ModelMessage(role="system", content=tiered.system_instruction(cfg)),
            ModelMessage(role="user", content="quoted original source"),
        ),
    )
    base = ProviderRequest(
        request_id="intent", task_id="task", step_index=1, purpose="epoch_compression", messages=()
    )
    return state, base, builder, binding


@pytest.mark.parametrize(
    "ordinary,allowed",
    [
        (1000, []),
        (1800, ["small"]),
        (3000, ["small", "medium"]),
        (6000, ["small", "medium", "large"]),
    ],
)
def test_capacity_uses_complete_tiers(ordinary, allowed):
    state, _, _, _ = make_state(ordinary=ordinary)
    assert state.available_tiers == allowed


@pytest.mark.parametrize("text", ["中" * 600, '"\\\n' * 700, "x" * 3000])
def test_guard_increment_covers_actual_serialization(text):
    binding = AgentRuntime._binding_for_provider(None, None)
    base = ProviderRequest(
        request_id="b", task_id="t", step_index=0, purpose="agent_step", messages=()
    )
    block = context_block("summary", "e" * 128, 12345678901234567890, {"text": text})
    actual = base.model_copy(update={"messages": (block,)})
    delta = tiered.projection_units(actual)[1] - tiered.projection_units(base)[1]
    limit = ContextEngine.estimate_message(block)
    assert delta <= tiered.summary_guard_increment(limit)
    assert binding.capabilities.context_window_tokens > delta


def test_append_only_session_and_publication():
    state, base, builder, binding = make_state()
    requests = []
    for answer in (selected(), summary("x" * 6000), summary("y" * 6000), summary()):
        state = tiered.prepare_request(state, base)
        tiered.verify_prefix(state, binding)
        requests.append(tiered.encoded_prefix(state.requests[-1].request, binding))
        state = tiered.accept_response(state, answer, epoch_id="target")
    assert state.phase == "accepted" and state.attempts_used == 3
    for prior, current in pairwise(requests):
        assert current[: len(prior)] == prior
    assert "quoted original source" in state.requests[-1].request.messages[1].content
    result = tiered.publish_candidate(state, builder, [], binding)
    assert result.messages[:-1] == state.layout.messages
    published = json.loads(result.messages[-1].content.split("\n", 1)[1])["payload"]["text"]
    assert "status" not in json.loads(published)
    assert state.dialogue[-1].content == summary().content


def test_generation_tokens_do_not_change_available_tiers():
    state, _, builder, binding = make_state()
    other = config(summary_output_token_limits=(2048, 4096, 8192))
    assert tiered.publication_capacity(builder, state.layout, [], other, binding) == state.capacity


def test_precise_feedback():
    feedback = tiered.capacity_feedback(2600, 2000, "medium", 1)
    assert feedback["excess_estimated_units"] == 600
    assert feedback["required_reduction_percent"] == 23.08
    assert feedback["attempts_remaining"] == 2


def test_guard_can_exclude_a_tier_that_estimated_units_allow():
    from patchloop.providers.contracts import ProviderBinding

    original = AgentRuntime._binding_for_provider(None, None)
    data = original.model_dump(mode="json")
    data["capabilities"].update(context_window_tokens=2500, max_output_tokens=2048)
    data["generation"]["max_output_tokens"] = 2048
    data["fingerprint"] = ""
    state, _, _, _ = make_state(ordinary=12000, binding=ProviderBinding.model_validate(data))
    assert state.available_tiers == ["small"]
    assert state.capacity["baseline_estimated_units"] + 4096 < 12000
    assert state.capacity["tiers"]["medium"]["limiting_constraints"] == ["model_window_limit"]


def test_publication_wrapper_is_included_in_measurement():
    from patchloop.context.compaction import measure_summary
    from tests.support.tiered_fixtures import SUMMARY

    measured = measure_summary(json.dumps(SUMMARY), epoch_id="long-epoch" * 10, limit=200)
    assert measured.content_estimated_units <= 200
    assert measured.published_estimated_units > 200
    assert measured.reason_code == "summary_capacity_exceeded"


@pytest.mark.parametrize("part", ["tier-select", "summary-1", "summary-2", "summary-3"])
def test_new_request_parts_round_trip_without_changing_old_digests(part):
    from patchloop.persistence_contracts import ProviderRequestRecord
    from patchloop.providers.continuation import ContinuationCodec

    request = ProviderRequest(
        request_id="new",
        task_id="task",
        step_index=1,
        purpose="epoch_compression",
        compression_part=part,
        messages=(),
    )
    assert ProviderRequest.model_validate_json(request.model_dump_json()) == request
    record = ProviderRequestRecord(
        request_id="new",
        task_id="task",
        step_index=1,
        purpose="epoch_compression",
        compression_part=part,
        binding_fingerprint="1" * 64,
        input_digest="2" * 64,
    )
    assert ProviderRequestRecord.model_validate_json(record.model_dump_json()) == record
    old = request.model_copy(update={"compression_part": ""})
    payload = old.model_dump(mode="json")
    assert "compression_part" not in payload
    assert ContinuationCodec.input_digest(payload) == ContinuationCodec.input_digest(
        {k: v for k, v in payload.items() if k != "compression_part"}
    )


@pytest.mark.parametrize("change", ["retries", "output"])
def test_bound_provider_limits_cannot_be_clamped(change):
    from patchloop.providers.contracts import ProviderBinding

    data = AgentRuntime._binding_for_provider(None, None).model_dump(mode="json")
    data["fingerprint"] = ""
    if change == "retries":
        data["transport"]["max_retries"] = 1
    else:
        data["generation"]["max_output_tokens"] = 1024
    with pytest.raises(ValidationError):
        TaskExecutionConfig(
            append_only_optimization="layered_v1",
            compression_policy="tiered_summary_v1",
            tiered_compaction=config(),
            provider=ProviderBinding.model_validate(data),
        )


@pytest.mark.parametrize("text", ["中文" * 100, '\\"\n' * 100])
def test_v2_publication_guard_covers_wrapping_and_full_target(text):
    from patchloop.context.compaction import measure_summary
    from patchloop.providers.context_budget import projection_units, window_budget
    from tests.support.tiered_fixtures import SUMMARY
    from tests.unit.test_context_window_policy import v2_config, wide_binding

    value = {**SUMMARY, "unfinished": [text]}
    measured = measure_summary(json.dumps(value, ensure_ascii=False), epoch_id="target", limit=4096)
    block = context_block("summary", "target", 1, {"text": measured.normalized_summary})
    request = ProviderRequest(
        request_id="measure", task_id="task", step_index=0, purpose="agent_step", messages=(block,)
    )
    assert projection_units(request, version="request_projection_v3")[
        0
    ] <= tiered.summary_guard_increment(measured.published_estimated_units)
    state, _base, builder, binding = make_state(binding=wide_binding())
    window = window_budget(32000, binding, v2_config())
    builder.window_budget = window.model_copy(update={"L": 1})
    assert (
        tiered.publication_capacity(builder, state.layout, [], v2_config(), binding)[
            "available_tiers"
        ]
        == []
    )
    accepted = state.model_copy(
        update={
            "phase": "accepted",
            "accepted_summary": measured.normalized_summary,
            "selected_tier": "large",
            "window_budget": builder.window_budget,
        }
    )
    with pytest.raises(ValueError):
        tiered.publish_candidate(accepted, builder, [], binding)
