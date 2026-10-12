"""Lookup misses remain recoverable tool results, including old plan:0 feedback."""

import json

import pytest

from patchloop.domain import (
    Plan,
    PlanItem,
    Task,
    TaskBudget,
    TaskExecutionConfig,
    TaskStatus,
    ToolCall,
)
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.tools import ReadHistoryTool, RewriteTodoListTool, ToolContext, ToolGateway
from patchloop.tools.plan import UpdateTodoStatusTool


@pytest.mark.parametrize("contract", ["legacy_v1", "recovery_v1"])
@pytest.mark.parametrize("output_policy", ["legacy_v1", "bounded_evidence_v2"])
@pytest.mark.parametrize("ref", ["plan:0", "note:missing:1", "history:h-" + "0" * 64])
def test_missing_history_returns_repair_and_valid_read_still_works(
    tmp_path, contract, output_policy, ref
):
    store = SQLiteStore(tmp_path / "state.sqlite")
    task = store.create_task(
        Task(
            goal="Inspect",
            repository=str(tmp_path),
            plan=Plan(items=[PlanItem(description="Inspect")]),
        )
    )
    context = ToolContext(tmp_path)
    context.state_store, context.task_id = store, task.id
    context.tool_contract_version = contract
    context.tool_output_policy = output_policy
    gateway = ToolGateway(context, [ReadHistoryTool()])
    result = gateway.execute(task.id, ToolCall(name="read_history", arguments={"ref": ref}))
    assert not result.success and result.failure.code == "invalid_evidence_ref"
    assert result.failure.field_paths == ["ref"]
    assert result.failure.backend_invoked is True
    assert result.failure.details.next_action
    corrected = gateway.execute(task.id, ToolCall(name="read_history", arguments={"ref": "plan:1"}))
    assert corrected.success
    assert "Inspect" in json.loads(corrected.output)["content"]


def test_corrupt_history_is_not_reported_as_missing_reference(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "state.sqlite")
    task = store.create_task(Task(goal="Inspect", repository=str(tmp_path)))
    context = ToolContext(tmp_path)
    context.state_store, context.task_id = store, task.id
    context.tool_contract_version = "recovery_v1"

    def corrupt(*args, **kwargs):
        raise ValueError("historical content hash mismatch")

    monkeypatch.setattr(store, "read_history", corrupt)
    result = ToolGateway(context, [ReadHistoryTool()]).execute(
        task.id, ToolCall(name="read_history", arguments={"ref": "history:h-" + "0" * 64})
    )
    assert not result.success and result.failure.code == "execution_error"


def test_runtime_recovers_from_no_plan_and_stale_reference(tmp_path):
    calls = [
        ToolCall(
            id="no-plan",
            name="update_todo_status",
            arguments={
                "expected_revision": 1,
                "item_id": "keep",
                "status": "pending",
            },
        ),
        ToolCall(id="old-ref", name="read_history", arguments={"ref": "plan:0"}),
        ToolCall(
            id="create",
            name="rewrite_todo_list",
            arguments={
                "expected_revision": 0,
                "items": [{"description": "Inspect"}],
            },
        ),
    ]
    provider = FakeProvider(
        [
            *[ModelResponse(tool_calls=[c]) for c in calls],
            ModelResponse(content="Created the plan."),
        ]
    )
    store = SQLiteStore(tmp_path / "state.sqlite")
    task = Task(
        goal="Create a plan",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=5),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1", tool_contract_version="recovery_v1"
        ),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(
            ToolContext(tmp_path),
            [
                UpdateTodoStatusTool(),
                ReadHistoryTool(),
                RewriteTodoListTool(),
            ],
        ),
        state_store=store,
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert store.get_task(task.id).plan.revision == 1
    first = store.get_tool_result(task.id, "no-plan")
    assert first.failure.details.plan_feedback["plan_ref"] is None
    assert store.get_tool_result(task.id, "old-ref").failure.code == "invalid_evidence_ref"
    assert store.get_tool_result(task.id, "create").success
    effects = store.list_effects(task.id)
    assert len(effects) == 3
    assert {e.provider_call_id: e.status.value for e in effects} == {
        "no-plan": "failed",
        "old-ref": "failed",
        "create": "succeeded",
    }
    last_messages = provider.requests[-1][0]
    assert {m.tool_call_id for m in last_messages if m.role == "tool"} == {c.id for c in calls}
