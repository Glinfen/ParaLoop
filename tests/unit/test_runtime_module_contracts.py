"""Persistence compatibility and ownership contracts for extracted runtime services."""

from datetime import UTC, datetime
from unittest.mock import Mock

from patchloop.execution.bootstrap import adapt_provider, binding_for_provider
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.model_call_contracts import ModelCallPort
from patchloop.execution.model_calls import ModelCallService
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import (
    ModelCallStore,
    ProviderAttemptRecord,
    ProviderAttemptStatus,
    ProviderUsageStatus,
)
from patchloop.providers import FakeProvider
from patchloop.providers.base import ModelResponse, ModelUsage


def model_calls(store: ModelCallStore | None = None) -> ModelCallService:
    provider = FakeProvider([])
    gateway = adapt_provider(provider)
    return ModelCallService(
        gateway,
        binding_for_provider(provider, gateway),
        store=store,
        provider_name="fake",
        lease_guard=lambda: None,
        assert_ownership=lambda: None,
        control=lambda: None,
    )


def test_old_ledger_checkpoint_round_trip_and_detached_snapshot():
    original = RuntimeCheckpoint(
        task_id="task",
        next_step_index=4,
        messages=[],
        pending_model_request_step=4,
        pending_provider_request_id="pending",
        input_tokens=120,
        output_tokens=30,
        cost_status="unknown",
        reserved_cost_usd=0.5,
        accounted_model_response_steps=[1],
        unknown_model_usage_steps=[3],
        accounted_provider_request_ids=["paid"],
        accounted_provider_attempt_ids=["attempt"],
        provider_requests=2,
        provider_attempts=2,
        unknown_usage_attempts=1,
    )
    service = model_calls()
    service.restore(ModelAccountingState.model_validate(original.model_dump()))
    detached = service.snapshot()
    round_trip = RuntimeCheckpoint.model_validate(
        {**original.model_dump(), **detached.checkpoint_fields()}
    )
    assert round_trip.model_dump_json() == original.model_dump_json()
    detached.accounted_provider_request_ids.append("uncommitted")
    detached.input_tokens = 9000
    assert service.snapshot().input_tokens == 120
    assert service.snapshot().accounted_provider_request_ids == ["paid"]
    assert not service.account_response("paid", ModelResponse(usage=ModelUsage(input_tokens=500)))
    assert service.snapshot().input_tokens == 120


def test_legacy_step_dedup_and_compression_request_dedup_remain_distinct():
    service = model_calls()
    service.restore(ModelAccountingState(accounted_model_response_steps=[2], input_tokens=7))
    response = ModelResponse(
        usage=ModelUsage(input_tokens=11, output_tokens=3, input_tokens_reported=False)
    )
    assert not service.account_response("old-agent", response, step_index=2, ordinary=True)
    assert service.account_response("compression", response, step_index=2)
    assert not service.account_response("compression", response, step_index=2)
    state = service.snapshot()
    assert state.input_tokens == 18
    assert state.unknown_model_usage_steps == [2]
    assert state.accounted_model_response_steps == [2]
    assert state.accounted_provider_request_ids == ["compression"]


def test_context_commit_merges_latest_execution_and_accounting_without_leaking_conflict():
    import pytest

    from patchloop.execution.context_commit import ContextCommitAdapter

    base = RuntimeCheckpoint(task_id="task", next_step_index=2, messages=[])
    saved = []
    reject = False

    def save(checkpoint):
        if reject:
            raise ValueError("publication conflict")
        saved.append(checkpoint)

    ledger = ModelAccountingState(input_tokens=140, accounted_provider_request_ids=["paid"])
    adapter = ContextCommitAdapter(
        base,
        save=save,
        load=lambda: saved[-1],
        accounting=lambda: ledger,
        has_new_input=lambda after: after < 7,
        refresh_execution=lambda current: current.model_copy(
            update={"event_sequence": 42, "tool_contract_version": "recovery_v1"}
        ),
    )
    from patchloop.context.runtime_contracts import ContextPreparationState

    # Even a wider preparation projection cannot overwrite execution coordinates.
    candidate = ContextPreparationState.from_checkpoint_fields(base.model_dump()).model_copy(
        update={"next_step_index": 99, "consumed_input_sequence": 999}
    )
    latest = base.model_copy(
        update={
            "next_step_index": 3,
            "pending_effect_ids": ["effect"],
            "consumed_input_sequence": 7,
            "pending_provider_request_id": "pending",
            "repeated_errors": {"read": 2},
            "elapsed_seconds": 12.0,
        }
    )
    adapter.accept_committed(latest)
    adapter.save_context(candidate, elapsed_seconds=10.0)
    assert saved[-1].next_step_index == 3
    assert saved[-1].pending_effect_ids == ["effect"]
    assert saved[-1].pending_provider_request_id == "pending"
    assert saved[-1].consumed_input_sequence == 7
    assert saved[-1].repeated_errors == {"read": 2}
    assert saved[-1].elapsed_seconds == 12
    assert saved[-1].input_tokens == 140
    assert saved[-1].accounted_provider_request_ids == ["paid"]
    assert saved[-1].event_sequence == 42
    assert saved[-1].tool_contract_version == "recovery_v1"
    assert not adapter.has_new_input(7)
    reject = True
    with pytest.raises(ValueError, match="publication conflict"):
        adapter.save_context(
            candidate.model_copy(update={"context_compactions": 1}), elapsed_seconds=18
        )
    assert adapter.load_context().context_compactions == 0
    reject = False
    adapter.save_context(candidate, elapsed_seconds=13)
    assert saved[-1].elapsed_seconds == 13


def test_tool_presentation_input_does_not_share_execution_facts():
    from patchloop.context.runtime_contracts import ToolPresentationInput
    from patchloop.domain import TaskBudget, TaskExecutionConfig, ToolResult

    result = ToolResult(call_id="call", tool_name="read_file", success=True, output="captured")
    execution = TaskExecutionConfig()
    arguments = {"paths": ["original"]}
    source = ToolPresentationInput(
        id="task",
        repository="repo",
        budget=TaskBudget(),
        execution=execution,
        result=result,
        arguments=arguments,
    )
    source.result.output = "candidate"
    source.arguments["paths"].append("candidate")
    source.execution.project_instructions = "candidate"
    assert result.output == "captured"
    assert arguments == {"paths": ["original"]}
    assert execution.project_instructions == ""


def test_context_snapshot_preserves_pending_intent_and_old_default_omission():
    from patchloop.context.models import ContextCompactionIntent
    from patchloop.context.runtime_contracts import ContextRuntimeSnapshot

    pending = ContextCompactionIntent(
        request_id="compact",
        source_epoch_id="initial",
        source_fingerprint="f" * 64,
        source_message_count=2,
        history_cursor=0,
        target_epoch_id="next",
        hard=True,
    )
    original = RuntimeCheckpoint(
        task_id="task",
        next_step_index=2,
        messages=[],
        pending_context_compaction=pending,
        pending_provider_request_id="ordinary",
        unknown_model_usage_steps=[1],
    )
    snapshot = ContextRuntimeSnapshot.from_checkpoint_fields(original.model_dump())
    restored = RuntimeCheckpoint.model_validate(
        {
            **original.model_dump(),
            **snapshot.checkpoint_fields(),
        }
    )
    assert restored.model_dump_json() == original.model_dump_json()
    fields = snapshot.model_copy(update={"pending_context_compaction": None}).checkpoint_fields()
    cleared = RuntimeCheckpoint.model_validate({**original.model_dump(), **fields})
    assert "pending_context_compaction" not in cleared.model_dump()
    assert cleared.pending_provider_request_id == "ordinary"
    assert cleared.unknown_model_usage_steps == [1]


def test_context_snapshot_constructor_detaches_message_and_tool_arguments():
    from patchloop.context.runtime_contracts import ContextRuntimeSnapshot
    from patchloop.domain import ToolCall
    from patchloop.providers.base import ModelMessage

    captured = ModelMessage(
        role="assistant",
        content="captured",
        tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "original"})],
    )
    snapshot = ContextRuntimeSnapshot(messages=[captured])
    snapshot.messages[0].content = "candidate"
    snapshot.messages[0].tool_calls[0].arguments["path"] = "candidate"
    assert captured.content == "captured"
    assert captured.tool_calls[0].arguments == {"path": "original"}


def test_failed_attempt_accounting_through_port_is_idempotent_after_restore():
    store = Mock(spec=ModelCallStore)
    store.list_provider_attempts.return_value = [
        ProviderAttemptRecord(
            attempt_id="reported",
            request_id="compression",
            execution_id="execution",
            ordinal=1,
            status=ProviderAttemptStatus.FAILED,
            finished_at=datetime.now(UTC),
            request_sent=True,
            usage_status=ProviderUsageStatus.REPORTED,
            usage=ModelUsage(
                input_tokens=11, output_tokens=3, cost_usd=0.01, cost_status="estimated"
            ),
        ),
        ProviderAttemptRecord(
            attempt_id="unknown",
            request_id="compression",
            execution_id="execution",
            ordinal=2,
            status=ProviderAttemptStatus.INTERRUPTED,
            finished_at=datetime.now(UTC),
            request_sent=True,
            usage_status=ProviderUsageStatus.UNKNOWN,
            budget_reservation_usd=0.25,
        ),
    ]
    calls: ModelCallPort = model_calls(store)
    calls.account_attempts("compression")
    state = calls.snapshot()
    assert (state.input_tokens, state.output_tokens, state.cost_usd) == (11, 3, 0.01)
    assert state.provider_attempts == 2
    assert state.unknown_usage_attempts == 1
    assert state.reserved_cost_usd == 0.25
    assert state.accounted_provider_attempt_ids == ["reported", "unknown"]
    assert state.accounted_provider_request_ids == []
    calls.account_attempts("compression")
    assert calls.snapshot().checkpoint_fields() == state.checkpoint_fields()
    restored = model_calls(store)
    restored.restore(ModelAccountingState.model_validate(state.checkpoint_fields()))
    recovered_port: ModelCallPort = restored
    recovered_port.account_attempts("compression")
    assert recovered_port.snapshot().checkpoint_fields() == state.checkpoint_fields()
