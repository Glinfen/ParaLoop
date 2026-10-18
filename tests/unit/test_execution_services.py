"""Execution boundaries work with narrow ports, without AgentRuntime."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig
from patchloop.execution.checkpointing import ExecutionStateWriter
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.run_policies import (
    ExplorationEvidence,
    PolicyFacts,
    RunPolicyState,
    before_request,
    exploration_reminders,
    model_budget_decision,
    review_final,
)
from patchloop.execution.scope import RuntimeExecutionScope, ScopeStore
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.sandbox import ManagedCommandSandbox, SandboxCleanupError
from patchloop.tools import ToolContext, ToolGateway


class Lease:
    def lease_guard(self):
        return None

    def assert_owned(self):
        pass


def test_wide_cumulative_limits_and_actual_generation_are_independent():
    from patchloop.execution.model_call_contracts import ModelCallPolicy
    from patchloop.execution.model_calls import ModelCallService
    from patchloop.providers.contracts import ProviderError
    from tests.support.layered_harness_fixtures import fixture_binding

    binding = fixture_binding()
    calls = ModelCallService(
        Mock(),
        binding,
        store=None,
        provider_name="fake",
        lease_guard=lambda: None,
        assert_ownership=lambda: None,
        control=lambda: None,
    )
    budget = TaskBudget.for_new_task()
    policy = ModelCallPolicy(
        task_id="wide",
        budget=budget,
        task_binding=binding,
        append_only_optimization="layered_v1",
        context_budget_policy="harness_window_v2",
        exploration_policy="legacy_v1",
        deadline_monotonic=None,
        compression_policy="harness_v1",
    )
    accounting = ModelAccountingState(input_tokens=600000, output_tokens=150000)
    calls.restore(accounting)
    task = Task(
        goal="continue", repository=".", budget=budget, execution=TaskExecutionConfig.for_new_task()
    )
    assert model_budget_decision(PolicyFacts.from_task(task), accounting).error is None
    assert calls.generation_limit(policy) == binding.generation.max_output_tokens
    assert calls.generation_limit(policy, 256) == 256
    from dataclasses import replace

    finite = replace(policy, budget=budget.model_copy(update={"max_output_tokens": 150123}))
    assert calls.generation_limit(finite) == 123
    bounded = replace(policy, exploration_policy="bounded_v1")
    assert calls.ordinary_output_limit(bounded) == binding.generation.max_output_tokens
    reserve = calls.final_output_reserve(bounded)
    bounded = replace(
        bounded,
        budget=budget.model_copy(update={"max_output_tokens": 150000 + reserve + 123}),
    )
    assert calls.ordinary_output_limit(bounded) == 123
    assert calls.ordinary_output_limit(replace(bounded, finalization_pending=True)) == reserve
    exhausted = replace(
        bounded, budget=budget.model_copy(update={"max_output_tokens": 150000 + reserve})
    )
    with pytest.raises(ProviderError, match="exhausted"):
        calls.ordinary_output_limit(exhausted)
    assert calls.ordinary_output_limit(replace(exhausted, finalization_pending=True)) == reserve
    with pytest.raises(ProviderError, match="exhausted"):
        calls.generation_limit(
            replace(policy, budget=budget.model_copy(update={"max_output_tokens": 150000}))
        )
    accounting.cost_usd = 6
    assert (
        model_budget_decision(PolicyFacts.from_task(task), accounting).event["resource"]
        == "cost_usd"
    )
    assert not before_request(
        PolicyFacts.from_task(task),
        {},
        step_index=0,
        accounting=accounting,
        logical_calls=0,
        final_output_reserve=8192,
        request_output_limit=8192,
        pending_effects=False,
        fresh_request=True,
    ).finalizing


def test_writer_accepts_only_after_real_store_commit(tmp_path):
    class RejectStore(SQLiteStore):
        reject = False

        def save_checkpoint(self, checkpoint, **kwargs):
            if self.reject:
                raise RuntimeError("before transaction")
            return super().save_checkpoint(checkpoint, **kwargs)

    store = RejectStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="inspect", repository=str(tmp_path)))
    writer = ExecutionStateWriter(store, Lease())
    accepted = []

    def accept(checkpoint):
        assert store.get_checkpoint(task.id) == checkpoint
        accepted.append(checkpoint)

    writer.accepted = SimpleNamespace(accept_committed=accept)
    first = RuntimeCheckpoint(task_id=task.id, next_step_index=0, messages=[])
    writer.save_checkpoint(first)
    store.reject = True
    with pytest.raises(RuntimeError, match="before transaction"):
        writer.save_checkpoint(first.model_copy(update={"next_step_index": 1}))
    assert accepted == [first]
    assert store.get_checkpoint(task.id) == first


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_scope_cleanup_order_and_lease_protection(tmp_path, monkeypatch, cleanup_fails):
    order = []
    task = Task(id="scope", goal="inspect", repository=str(tmp_path))
    store = Mock(spec=ScopeStore)
    store.prepare_task_execution.return_value = task
    store.get_task.return_value = task
    store.get_session.return_value = SimpleNamespace(config_version=1)
    ownership = SimpleNamespace(execution=SimpleNamespace(id="execution"))
    manager = Mock()
    manager.acquire.side_effect = lambda **kw: order.append("acquire") or ownership
    manager.release.side_effect = lambda owned: order.append("release")
    sandbox = Mock(spec=ManagedCommandSandbox)
    sandbox.bind_execution.side_effect = lambda *a, **kw: order.append("bind")
    sandbox.unbind_execution.side_effect = lambda: order.append("unbind")

    def terminate(reason):
        order.append("terminate")
        if cleanup_fails:
            raise SandboxCleanupError("cannot terminate")

    sandbox.terminate_all.side_effect = terminate

    class Heartbeat:
        def __init__(self, manager, owned):
            self.ownership = owned

        def start(self):
            order.append("start")

        def stop(self):
            order.append("stop")

    monkeypatch.setattr("patchloop.execution.scope.LeaseHeartbeat", Heartbeat)
    gateway = ToolGateway(ToolContext(tmp_path, sandbox=sandbox), [])
    scope = RuntimeExecutionScope(
        gateway, store, manager=manager, owner_id="owner", clock=lambda: 0
    )
    scope.record_cleanup_failure = lambda reason: order.append("recovery")
    if cleanup_fails:
        with pytest.raises(SandboxCleanupError), scope.execution(task):
            order.append("action")
        assert order == ["acquire", "bind", "start", "action", "stop", "terminate", "recovery"]
    else:
        with scope.execution(task):
            order.append("action")
        assert order == [
            "acquire",
            "bind",
            "start",
            "action",
            "stop",
            "terminate",
            "unbind",
            "release",
        ]
    assert gateway.ownership_assertion is None


def test_pure_budget_and_finalization_boundaries_keep_unknown_usage():
    task = Task(
        goal="inspect", repository=".", budget=TaskBudget(max_input_tokens=100, max_steps=6)
    )
    assert (
        model_budget_decision(
            PolicyFacts.from_task(task), ModelAccountingState(input_tokens=100)
        ).error
        is None
    )
    exceeded = model_budget_decision(
        PolicyFacts.from_task(task), ModelAccountingState(input_tokens=101)
    )
    assert exceeded.event["overage"] == 1
    for pending, unknown in [(True, 0), (False, 1)]:
        decision = before_request(
            PolicyFacts.from_task(task),
            {},
            step_index=5,
            accounting=ModelAccountingState(unknown_usage_attempts=unknown),
            logical_calls=0,
            final_output_reserve=100,
            request_output_limit=100,
            pending_effects=pending,
            fresh_request=True,
        )
        assert decision.kind == "fail"
        replay = before_request(
            PolicyFacts.from_task(task),
            {},
            step_index=5,
            accounting=ModelAccountingState(unknown_usage_attempts=unknown),
            logical_calls=0,
            final_output_reserve=100,
            request_output_limit=100,
            pending_effects=pending,
            fresh_request=False,
        )
        assert replay.kind == "continue"


def test_policy_snapshot_preserves_reminder_and_review_cursors_after_restore():
    task = Task(
        goal="inspect",
        repository=".",
        budget=TaskBudget(max_steps=6, max_logical_tool_calls=40),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            tool_contract_version="recovery_v1",
            exploration_policy="bounded_v1",
            exploration_completion_policy="verify_once_v1",
        ),
    )
    first = exploration_reminders(
        PolicyFacts.from_task(task),
        {},
        logical_calls=20,
        evidence=ExplorationEvidence(),
        finalizing=False,
    )
    owner = RunPolicyState()
    owner.restore(first.state)
    copied = owner.snapshot()
    copied["reminders"].clear()
    repeated = exploration_reminders(
        PolicyFacts.from_task(task),
        owner.snapshot(),
        logical_calls=20,
        evidence=ExplorationEvidence(),
        finalizing=False,
    )
    assert not repeated.messages
    review = review_final(
        PolicyFacts.from_task(task),
        repeated.state,
        content="draft",
        step_index=0,
        finalizing=False,
        unknown_usage=False,
        events=[],
    )
    owner.restore(review.state)
    assert review.kind == "review"
    assert (
        review_final(
            PolicyFacts.from_task(task),
            owner.snapshot(),
            content="final",
            step_index=1,
            finalizing=False,
            unknown_usage=False,
            events=[],
        ).kind
        == "complete"
    )


def test_tool_receipt_replays_real_committed_result_without_external_action(tmp_path):
    from patchloop.domain import ToolCall, ToolResult
    from patchloop.execution.memory_runtime import RuntimeMemoryAdapter
    from patchloop.execution.runtime_events import RuntimeEvents
    from patchloop.execution.tool_execution import ToolExecutionService
    from tests.support.session_faults import AuditedExternalWriteTool, FaultBarrier

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="write", repository=str(tmp_path)))
    call = ToolCall(
        id="committed", name="legacy_external_write", arguments={"path": "external.txt"}
    )
    saved = ToolResult(
        call_id=call.id, tool_name=call.name, success=True, output="already committed"
    )
    store.commit_tool_result(task.id, call, saved)
    audit = tmp_path / "audit.jsonl"
    gateway = ToolGateway(
        ToolContext(tmp_path), [AuditedExternalWriteTool(FaultBarrier(audit), "again")]
    )
    events = RuntimeEvents(None)
    memory = RuntimeMemoryAdapter(store=None, lease_guard=lambda: None, events=events)
    tools = ToolExecutionService(gateway, store, lease=Lease(), memory=memory, events=events)
    for _ in range(2):
        receipt = tools.execute_or_replay(task, call)
        assert receipt.replayed and receipt.result == saved
    assert gateway.history == [saved]
    assert not audit.exists()
    assert not (tmp_path / "external.txt").exists()


def test_context_trace_counts_deduplicate_replayed_receipts():
    from patchloop.events import Event
    from patchloop.execution.reporting import context_event_counts

    completed = Event(
        type="context.layered_harness.completed", task_id="task", data={"request_id": "compression"}
    )
    clipped = Event(
        type="context.compression.failed",
        task_id="task",
        data={"request_id": "clipped", "reason_code": "generation_limit"},
    )
    counts = context_event_counts(
        [
            completed,
            completed.model_copy(update={"id": "replayed"}),
            clipped,
            clipped,
            Event(
                type="context.layered_harness.completed",
                task_id="other",
                data={"request_id": "other"},
            ),
        ],
        "task",
    )
    assert counts["successful_compactions"] == counts["generation_truncations"] == 1
