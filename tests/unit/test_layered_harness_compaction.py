import json

import pytest

from patchloop.context import harness_compaction as harness
from patchloop.context.builder import parse_context_block
from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.models import (
    ContextCompactionIntent,
    ExecutionStateV1,
    HarnessCompactionState,
)
from patchloop.context.presentation import semantic_hash
from patchloop.domain import TaskBudget, TaskExecutionConfig, ToolCall, ToolResult
from patchloop.providers.base import ModelMessage, ModelResponse, ProviderRequest
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import (
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderContinuation,
    ProviderGeneration,
    ProviderProtocol,
)
from patchloop.tools.contracts import backend_failure


def test_tool_facts_hash_matches_stored_nested_command_failure():
    codec = ContinuationCodec()
    failure = backend_failure("execution_error", "Password: fixture-value", invoked=True)
    live = ToolResult(
        call_id="command", tool_name="run_command", success=False, output="exit 1", failure=failure
    )
    stored = codec.to_storage(live)
    assert live.output == stored.output
    assert live.failure.message != stored.failure.message
    assert "[REDACTED]" in stored.failure.message
    expected = semantic_hash({"results": [stored.model_dump(mode="json")]})
    assert harness.tool_facts_hash([live], live_codec=codec) == expected
    assert harness.tool_facts_hash([stored]) == expected
    other = live.model_copy(update={"failure": failure.model_copy(update={"message": "Timeout"})})
    assert harness.tool_facts_hash([other], live_codec=codec) != expected


def binding(output=8192):
    return ProviderBinding(
        profile_id="fixture",
        model="fixture",
        base_url="https://fixture.invalid",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(context_window_tokens=100000, max_output_tokens=40000),
        generation=ProviderGeneration(max_output_tokens=output),
    )


def intent(mid=None):
    provider = binding()
    budget = harness.compute_harness_budget(
        TaskBudget(max_context_tokens=8000), provider, 8192, mid
    )
    messages = [
        ModelMessage(role="system", content="root"),
        ModelMessage(role="user", content="goal"),
        ModelMessage(role="user", content="same correction"),
        ModelMessage(
            role="assistant",
            content="old reasoning " * 350,
            tool_calls=[ToolCall(id="old", name="read_file", arguments={"path": "a"})],
            continuation=ProviderContinuation(deepseek_reasoning_content="native"),
        ),
        ModelMessage(role="tool", tool_call_id="old", content="old evidence " * 500),
        ModelMessage(role="user", content="same correction"),
        ModelMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="new", name="read_file", arguments={})],
        ),
        ModelMessage(role="tool", tool_call_id="new", content="UNSENT evidence"),
    ]
    request = ProviderRequest(
        request_id="summary",
        task_id="task",
        step_index=2,
        purpose="epoch_compression",
        max_output_tokens=8192,
        messages=(*messages[:6], ModelMessage(role="user", content=budget.instruction)),
    )
    state = HarnessCompactionState(
        request=request,
        request_hash=semantic_hash(request),
        source_request_id="ordinary",
        source_message_count=6,
        messages=tuple(messages),
        root_count=2,
        publication=None,
        user_refs={2: "history:one", 5: "history:two"},
        recent_indices=[],
        execution_state=ExecutionStateV1(goal_ref="goal"),
        notes=[],
        environment=None,
        plan_hash="p",
        facts_hash="f",
        config_hash="c",
        task_budget_hash="b",
        template_hash=harness.template_hash(mid),
        authority_hash="a",
        binding=provider,
        budget=budget,
    )
    return harness.prepare_candidate(
        ContextCompactionIntent(
            request_id="summary",
            source_epoch_id="initial",
            source_message_count=6,
            source_fingerprint=harness.source_hash("initial", messages, request),
            history_cursor=7,
            target_epoch_id="initial-layered-1",
            hard=False,
            mode="harness_checkpoint_v1",
            compression_policy="harness_v1",
            harness_state=state,
        )
    )


def summary(mid=None, **changes):
    value = json.loads(harness.MINIMUM_SUMMARY)
    value.update(next_step="Report evidence", **changes)
    return ModelResponse(
        content=json.dumps(value if mid is None else {"tier": "low", "summary": value})
    )


@pytest.mark.parametrize("mid", [None, 128])
def test_deterministic_partition_preserves_user_occurrences_and_unsent_pairs(mid):
    frozen = intent(mid)
    restored = ContextCompactionIntent.model_validate_json(frozen.model_dump_json())
    accepted, result = harness.accept_response(restored, summary(mid))
    assert harness.accept_response(frozen, summary(mid)) == (accepted, result)
    assert [m.content for m in result.messages[:4]] == [
        "root",
        "goal",
        "same correction",
        "same correction",
    ]
    assert parse_context_block(result.messages[4])["kind"] == "summary"
    assert result.messages[5:7] == list(frozen.harness_state.messages[-2:])
    ContextEngine._validate_tool_groups(result.messages)
    assert "UNSENT" not in repr(frozen.harness_state.request.messages)
    assert frozen.harness_state.request.max_output_tokens == 8192
    assert accepted.harness_state.budget.summary_limit < 8192
    if mid is not None:
        assert accepted.harness_state.observation["selected_target_exceeded"]


@pytest.mark.parametrize(
    "updates",
    [
        {"finish_reason": "length"},
        {"response_status": "incomplete"},
        {"incomplete_reason": "max_output_tokens"},
        {"content": ""},
        {"content": "{}"},
        {"tool_calls": [ToolCall(name="read_file", arguments={})]},
    ],
)
def test_invalid_receipts_cannot_publish(updates):
    with pytest.raises(ValueError):
        harness.accept_response(intent(), summary().model_copy(update=updates))


def test_hard_summary_limit_and_no_gain_are_rejected():
    frozen = intent()
    with pytest.raises(ValueError, match="hard_limit"):
        harness.accept_response(frozen, summary(paths=["long" * 10000]))
    messages = tuple(
        m.model_copy(update={"content": ""}) if i in {3, 4} else m
        for i, m in enumerate(frozen.harness_state.messages)
    )
    short = frozen.harness_state.model_copy(update={"messages": messages})
    with pytest.raises(ValueError, match="no_compression_gain"):
        harness.accept_response(frozen.model_copy(update={"harness_state": short}), summary())


def test_impossible_suffix_stops_before_a_request_plan():
    frozen = intent()
    state = frozen.harness_state
    messages = (
        *state.messages[:-1],
        state.messages[-1].model_copy(update={"content": "x" * 30000}),
    )
    with pytest.raises(ContextBudgetError, match="mandatory_context_overflow"):
        harness.prepare_candidate(
            frozen.model_copy(
                update={
                    "harness_state": state.model_copy(update={"messages": messages}),
                }
            )
        )


def test_actual_generation_reservation_is_not_clamped():
    budget = TaskBudget(max_context_tokens=8000)
    frozen = harness.compute_harness_budget(budget, binding(35000), 35000, None)
    assert frozen.input_limit == budget.single_window_tokens - 35000 - frozen.safety_units
    assert frozen.input_limit < budget.max_context_tokens
    assert frozen.output_limit == 35000
    with pytest.raises(ContextBudgetError, match="configuration_invalid"):
        harness.compute_harness_budget(budget, binding(40000), 40000, None)


def test_wide_window_capacity_and_old_defaults():
    from patchloop.domain import Task
    from patchloop.prompt_cache.epoch import WIDE_HARNESS_TIERS

    provider = binding().model_copy(
        update={
            "capabilities": ProviderCapabilities(
                context_window_tokens=1050000, max_output_tokens=128000
            ),
            "generation": ProviderGeneration(max_output_tokens=65536),
        }
    )
    provider = ProviderBinding.model_validate(provider.model_dump(exclude={"fingerprint"}))
    budget = TaskBudget.for_new_task()
    execution = TaskExecutionConfig.for_new_task(
        provider=provider, harness_summary_tiers_units=WIDE_HARNESS_TIERS
    )
    task = Task(goal="wide", repository=".", budget=budget, execution=execution)
    assert task.budget.max_context_tokens == 128000
    assert task.budget.max_input_tokens is task.budget.max_output_tokens is None
    assert TaskBudget.model_validate({}).max_context_tokens == 32000
    snapshot = harness.compute_harness_budget(
        budget, provider, 65536, None, policy="harness_window_v2", tiers=WIDE_HARNESS_TIERS
    )
    assert (snapshot.ordinary_limit, snapshot.soft_limit, snapshot.recovery_target) == (
        128000,
        102400,
        76800,
    )
    assert (
        snapshot.single_window_limit
        == 128000 + snapshot.instruction_reserve + 65536 + snapshot.safety_units
    )
    with pytest.raises(ContextBudgetError, match="minimum_capacity"):
        harness.compute_harness_budget(
            budget,
            provider.model_copy(
                update={
                    "capabilities": ProviderCapabilities(
                        context_window_tokens=128000, max_output_tokens=128000
                    )
                }
            ),
            65536,
            None,
            policy="harness_window_v2",
        )
    with pytest.raises(ValueError, match="disabled cumulative"):
        Task(goal="old", repository=".", budget=budget)


@pytest.mark.parametrize("soft", [False, True])
def test_wide_summary_above_64k_is_publishable_once(soft):
    from patchloop.prompt_cache.epoch import WIDE_HARNESS_TIERS

    frozen = intent()
    provider = binding().model_copy(
        update={
            "capabilities": ProviderCapabilities(
                context_window_tokens=1050000, max_output_tokens=128000
            ),
            "generation": ProviderGeneration(max_output_tokens=65536),
        }
    )
    budget = harness.compute_harness_budget(
        TaskBudget.for_new_task(),
        provider,
        65536,
        None,
        policy="harness_window_v2",
        tiers=WIDE_HARNESS_TIERS if soft else None,
    )
    state = frozen.harness_state
    messages = list(state.messages)
    messages[3] = messages[3].model_copy(update={"content": "x" * 300000, "continuation": None})
    request = state.request.model_copy(
        update={
            "messages": (*messages[:6], ModelMessage(role="user", content=budget.instruction)),
            "max_output_tokens": 65536,
        }
    )
    state = state.model_copy(
        update={
            "binding": provider,
            "budget": budget,
            "messages": tuple(messages),
            "request": request,
        }
    )
    frozen = harness.prepare_candidate(frozen.model_copy(update={"harness_state": state}))
    assert frozen.harness_state.budget.summary_limit > 64000
    value = json.loads(harness.MINIMUM_SUMMARY)
    value["decisions"] = ["x" * 195000]
    response = ModelResponse(
        content=json.dumps({"tier": "high", "summary": value} if soft else value)
    )
    accepted, result = harness.accept_response(frozen, response)
    observation = accepted.harness_state.observation
    assert observation["summary_units"] > 64000
    assert observation["after_input_units"] < observation["before_input_units"]
    assert observation["headroom_target_met"]
    assert observation["selected_target_exceeded"] is soft
    assert result.messages[-1].role != "assistant" or result.messages[-1].content != ""


def test_effective_wide_tiers_are_clipped_without_inventing_capacity():
    from patchloop.prompt_cache.epoch import WIDE_HARNESS_TIERS, effective_harness_tiers

    assert effective_harness_tiers(WIDE_HARNESS_TIERS, 80000) == WIDE_HARNESS_TIERS
    assert effective_harness_tiers(WIDE_HARNESS_TIERS, 20000) == {
        "low": 8000,
        "mid_low": 16000,
        "high": 20000,
    }
    assert effective_harness_tiers(WIDE_HARNESS_TIERS, 8000) == {"high": 8000}
    assert effective_harness_tiers(WIDE_HARNESS_TIERS, 512) == {"high": 512}


def test_ordinary_admission_is_stricter_than_summary_admission():
    state = intent().harness_state
    # A full request fits the compression reserve, but cannot be sent as an ordinary turn.
    for length in range(state.budget.ordinary_limit * 3 - 300, state.budget.input_limit * 3, 20):
        request = state.request.model_copy(
            update={"messages": (ModelMessage(role="user", content="x" * length),)}
        )
        if (
            harness.admission(request, state, ordinary=False).fits
            and not harness.admission(request, state, ordinary=True).fits
        ):
            break
    else:
        pytest.fail("fixture did not reach the reserved compression headroom")
    assert not harness.candidate_admission(
        harness.build_candidate(intent(), summary().content).model_copy(
            update={"messages": list(request.messages)}
        ),
        state,
    ).fits


@pytest.mark.parametrize(
    "options",
    [
        {"append_only_optimization": "harness_v1"},
        {"append_only_optimization": "baseline_v1"},
        {"prompt_cache_layout": "legacy", "append_only_optimization": "baseline_v1"},
        {"context_retention_policy": "uncompressed_v1"},
        {"context_budget_policy": "separated_v2"},
    ],
)
def test_invalid_harness_configurations_rejected(options):
    with pytest.raises(ValueError):
        TaskExecutionConfig(
            **{
                "append_only_optimization": "layered_v1",
                "compression_policy": "harness_v1",
                **options,
            }
        )


def test_new_factory_and_legacy_deserialization_are_separate():
    old = TaskExecutionConfig.model_validate_json("{}")
    assert old.append_only_optimization == "harness_v1" and old.compression_policy == "legacy_v1"
    assert "compression_policy" not in old.model_dump()
    assert old.todo_policy == old.task_notes_policy == "legacy_v1"
    new = TaskExecutionConfig.for_new_task(harness_summary_mid_units=256)
    assert new.append_only_optimization == "layered_v1" and new.compression_policy == "harness_v1"
    assert new.todo_policy == "adaptive_v1" and new.task_notes_policy == "on_demand_v1"
    assert new == TaskExecutionConfig.model_validate_json(new.model_dump_json())
    assert (
        TaskExecutionConfig.for_new_task(append_only_optimization="harness_v1").compression_policy
        == "legacy_v1"
    )
    assert (
        TaskExecutionConfig.for_new_task(prompt_cache_layout="stable").append_only_optimization
        == "baseline_v1"
    )


def test_intent_rejects_mixed_recovery_protocols():
    frozen = intent().model_dump()
    with pytest.raises(ValueError, match="cannot contain"):
        ContextCompactionIntent.model_validate({**frozen, "repair_state": "prepared"})
    legacy = ContextCompactionIntent.model_validate(
        {
            k: v
            for k, v in frozen.items()
            if k not in {"harness_state", "mode", "compression_policy"}
        }
    )
    assert "harness_state" not in legacy.model_dump()


@pytest.mark.parametrize(
    "field,value",
    [
        ("todo_policy", "legacy_v1"),
        ("task_notes_policy", "legacy_v1"),
        ("harness_summary_mid_units", 512),
        ("compression_policy", "legacy_v1"),
    ],
)
def test_new_task_configuration_is_frozen_after_creation(tmp_path, field, value):
    from patchloop.domain import Task
    from patchloop.persistence import SQLiteStore

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(
        Task(goal="Inspect", repository=str(tmp_path), execution=TaskExecutionConfig.for_new_task())
    )
    changed = task.model_copy(
        update={"execution": task.execution.model_copy(update={field: value})}
    )
    with pytest.raises(ValueError, match="immutable"):
        store.save_task(changed)
    assert store.get_task(task.id).execution == task.execution
