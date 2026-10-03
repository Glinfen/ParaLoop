from pathlib import Path

import pytest

from patchloop.domain import Plan, PlanItem, StepStatus, ToolCall
from patchloop.tools.base import ToolContext
from patchloop.tools.gateway import ToolGateway
from patchloop.tools.plan import (
    PlanRevisionService,
    RemovedTodoInput,
    RewriteTodoItemInput,
    RewriteTodoListInput,
    RewriteTodoListTool,
    UpdateTodoStatusInput,
    UpdateTodoStatusTool,
)


def test_rewrite_preserves_item_identity_and_requires_explicit_removal(tmp_path: Path) -> None:
    context = ToolContext(tmp_path)
    context.plan = Plan(
        items=[
            PlanItem(id="first", description="Inspect", status=StepStatus.RUNNING),
            PlanItem(id="second", description="Test"),
        ]
    )
    with pytest.raises(ValueError, match="removed_items"):
        PlanRevisionService.rewrite(
            context,
            RewriteTodoListInput(
                expected_revision=1,
                items=[
                    RewriteTodoItemInput(
                        id="first", description="Inspect source", status="in_progress"
                    )
                ],
            ),
        )
    mutation, output = PlanRevisionService.rewrite(
        context,
        RewriteTodoListInput(
            expected_revision=1,
            items=[
                RewriteTodoItemInput(id="first", description="Inspect source", status="in_progress")
            ],
            removed_items=[RemovedTodoInput(id="second", reason="out of scope")],
        ),
    )
    assert mutation.next_plan is not None
    assert mutation.next_plan.items[0].id == "first"
    assert mutation.next_plan.revision == 2
    assert '"status":"in_progress"' in output
    assert context.plan.revision == 1  # preparation does not mutate live state


def test_completed_todo_reopen_requires_reason_and_conflicts(tmp_path: Path) -> None:
    context = ToolContext(tmp_path)
    context.plan = Plan(
        items=[PlanItem(id="done", description="Finish", status=StepStatus.COMPLETED)]
    )
    with pytest.raises(ValueError, match="reopening"):
        PlanRevisionService.update_status(
            context, UpdateTodoStatusInput(expected_revision=1, item_id="done", status="pending")
        )
    with pytest.raises(ValueError, match="revision conflict"):
        PlanRevisionService.update_status(
            context,
            UpdateTodoStatusInput(
                expected_revision=2, item_id="done", status="pending", reason="new evidence"
            ),
        )
    mutation, _ = PlanRevisionService.update_status(
        context,
        UpdateTodoStatusInput(
            expected_revision=1, item_id="done", status="pending", reason="new evidence"
        ),
    )
    assert mutation.next_plan is not None
    assert mutation.next_plan.items[0].status is StepStatus.PENDING


@pytest.mark.parametrize("contract", ["legacy_v1", "recovery_v1"])
@pytest.mark.parametrize("error", ["revision_conflict", "unknown_todo_id", "invalid_evidence_ref"])
def test_todo_errors_are_correctable_and_have_no_effect(tmp_path, contract, error):
    from patchloop.domain import Task
    from patchloop.persistence import SQLiteStore

    store = SQLiteStore(tmp_path / "state.sqlite")
    plan = Plan(items=[PlanItem(id="returned-id", description="Inspect")])
    task = Task(goal="Inspect", repository=str(tmp_path), plan=plan)
    store.save_task(task)
    context = ToolContext(tmp_path)
    context.plan = plan
    context.task_id = task.id
    context.state_store = store
    context.tool_contract_version = contract
    context.layered_context = True
    gateway = ToolGateway(context, [RewriteTodoListTool(), UpdateTodoStatusTool()])
    args = {"expected_revision": 1, "item_id": "returned-id", "status": "completed"}
    if error == "revision_conflict":
        args["expected_revision"] = 2
    elif error == "unknown_todo_id":
        args["item_id"] = "invented"
    else:
        args["evidence_refs"] = ["src/file.py:12"]
    result = gateway.execute(task.id, ToolCall(id="bad", name="update_todo_status", arguments=args))
    assert not result.success
    assert result.failure.code == error
    assert result.failure.effect_certainty == "not_started"
    assert result.failure.details.next_action
    assert result.failure.details.plan_feedback["current_revision"] == 1
    assert context.prepared_mutation is None
    assert store.get_task(task.id).plan == plan
    corrected = gateway.execute(
        task.id,
        ToolCall(
            id="fixed",
            name="update_todo_status",
            arguments={"expected_revision": 1, "item_id": "returned-id", "status": "completed"},
        ),
    )
    assert corrected.success
    assert context.prepared_mutation.next_plan.revision == 2


def test_todo_schema_explains_ids_revisions_and_history_refs():
    schema = RewriteTodoListInput.model_json_schema()
    assert "omit id" in schema["$defs"]["RewriteTodoItemInput"]["properties"]["id"]["description"]
    assert "Use 0" in schema["properties"]["expected_revision"]["description"]
    schema = UpdateTodoStatusInput.model_json_schema()
    assert "not path:line" in schema["properties"]["evidence_refs"]["description"]
    assert '"expected_revision":0' in RewriteTodoListTool.description


def test_custom_new_id_is_rejected_and_noop_keeps_revision(tmp_path):
    context = ToolContext(tmp_path)
    context.layered_context = True
    gateway = ToolGateway(context, [RewriteTodoListTool(), UpdateTodoStatusTool()])
    rejected = gateway.execute(
        "task",
        ToolCall(
            id="custom",
            name="rewrite_todo_list",
            arguments={
                "expected_revision": 0,
                "items": [{"id": "model-invented", "description": "Inspect"}],
            },
        ),
    )
    assert rejected.failure.code == "unknown_todo_id"
    created = gateway.execute(
        "task",
        ToolCall(
            id="create",
            name="rewrite_todo_list",
            arguments={"expected_revision": 0, "items": [{"description": "Inspect"}]},
        ),
    )
    assert created.success
    context.plan = context.prepared_mutation.next_plan
    result = gateway.execute(
        "task",
        ToolCall(
            id="noop",
            name="update_todo_status",
            arguments={
                "expected_revision": 1,
                "item_id": context.plan.items[0].id,
                "status": "pending",
            },
        ),
    )
    assert result.success
    assert not context.prepared_mutation.changed
    assert context.prepared_mutation.next_plan.revision == 1
