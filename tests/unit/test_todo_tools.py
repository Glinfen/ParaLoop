import json
from pathlib import Path

import pytest

from patchloop.domain import Plan, PlanItem, StepStatus, ToolCall
from patchloop.tools import CreateFileTool, PermissionLevel, ToolPolicy, WriteFileTool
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


def test_adaptive_todo_single_file_scope_and_permission_are_independent(tmp_path):
    context = ToolContext(tmp_path)
    context.todo_policy = "adaptive_v1"
    gateway = ToolGateway(
        context,
        [CreateFileTool(), WriteFileTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    first = gateway.execute(
        "task", ToolCall(name="create_file", arguments={"path": "a.py", "content": "a"})
    )
    assert first.success, first
    assert context.plan is None
    second = gateway.prepare_call(
        "task", ToolCall(name="create_file", arguments={"path": "b.py", "content": "b"})
    )
    assert second.failure.code == "plan_required"
    assert not (tmp_path / "b.py").exists()
    context.plan = Plan(items=[PlanItem(description="Edit both files")])
    assert (
        gateway.prepare_call(
            "task", ToolCall(name="create_file", arguments={"path": "b.py", "content": "b"})
        ).error
        is None
    )
    denied = ToolGateway(context, [WriteFileTool()]).execute(
        "task", ToolCall(name="write_file", arguments={"path": "a.py", "content": "c"})
    )
    assert not denied.success
    assert (tmp_path / "a.py").read_text() == "a"


def test_adaptive_local_path_correction_does_not_require_plan(tmp_path):
    context = ToolContext(tmp_path)
    context.todo_policy = "adaptive_v1"
    context.layered_context = True
    gateway = ToolGateway(
        context,
        [WriteFileTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    missing = gateway.execute(
        "task", ToolCall(name="write_file", arguments={"path": "missing.py", "content": "x"})
    )
    assert not missing.success
    assert missing.failure.code == "file_not_found"
    assert not context.requires_replan
    (tmp_path / "a.py").write_text("old")
    fixed = gateway.execute(
        "task", ToolCall(name="write_file", arguments={"path": "a.py", "content": "new"})
    )
    assert fixed.success, fixed
    assert context.plan is None


def test_adaptive_backend_failure_still_requires_replanning(tmp_path):
    from patchloop.domain import ErrorKind, ToolResult
    from patchloop.tools.contracts import backend_failure

    context = ToolContext(tmp_path)
    context.todo_policy = "adaptive_v1"
    result = ToolResult(
        call_id="test",
        tool_name="run_tests",
        success=False,
        error_kind=ErrorKind.TEST_FAILURE,
        output="failed",
        failure=backend_failure("test_failure", "failed", invoked=True),
    )
    assert ToolPolicy.failure_requires_replan(result, context)
    context.requires_replan = True
    gateway = ToolGateway(
        context,
        [CreateFileTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    blocked = gateway.prepare_call(
        "task", ToolCall(name="create_file", arguments={"path": "a.py", "content": "x"})
    )
    assert blocked.failure.code == "replan_required"


def test_adaptive_todo_receipt_omits_repeated_descriptions(tmp_path):
    context = ToolContext(tmp_path)
    context.todo_policy = "adaptive_v1"
    mutation, output = PlanRevisionService.rewrite(
        context,
        RewriteTodoListInput(
            expected_revision=0,
            items=[
                RewriteTodoItemInput(description="A detailed instruction", status="in_progress")
            ],
        ),
    )
    receipt = json.loads(output)
    assert receipt["items"] == [{"id": mutation.next_plan.items[0].id, "status": "in_progress"}]
    assert receipt["revision"] == 1
    assert "A detailed instruction" not in output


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


@pytest.mark.parametrize("contract", ["legacy_v1", "recovery_v1"])
@pytest.mark.parametrize("unexpected", [False, True])
def test_omitted_todo_returns_actionable_feedback_without_mutation(tmp_path, contract, unexpected):
    context = ToolContext(tmp_path)
    context.layered_context = True
    context.tool_contract_version = contract
    context.plan = Plan(
        items=[
            PlanItem(id="keep", description="Inspect"),
            PlanItem(id="omitted", description="Answer"),
        ]
    )
    original = context.plan.model_dump(mode="json")
    gateway = ToolGateway(context, [RewriteTodoListTool()])
    args = {
        "expected_revision": 1,
        "items": [
            {"id": "keep", "description": "Inspect", "status": "completed"},
            {"description": "New task"},
        ],
        "removed_items": [{"id": "keep", "reason": "incorrect"}] if unexpected else [],
    }
    result = gateway.execute("task", ToolCall(id="bad", name="rewrite_todo_list", arguments=args))
    assert not result.success and result.failure.code == "invalid_arguments"
    assert result.failure.effect_certainty == "not_started"
    assert result.failure.backend_invoked is False
    assert result.failure.field_paths == ["removed_items"]
    feedback = result.failure.details.plan_feedback
    assert feedback["missing_removed_ids"] == ["omitted"]
    assert feedback["unexpected_removed_ids"] == (["keep"] if unexpected else [])
    assert feedback["current_revision"] == 1 and feedback["committed"] is False
    assert "whole list" in result.failure.details.next_action
    assert context.prepared_mutation is None
    assert context.plan.model_dump(mode="json") == original
    args["removed_items"] = [{"id": "omitted", "reason": "replaced by new task"}]
    corrected = gateway.execute(
        "task", ToolCall(id="fixed", name="rewrite_todo_list", arguments=args)
    )
    assert corrected.success
    assert context.prepared_mutation.next_plan.revision == 2
    assert context.plan.model_dump(mode="json") == original


def test_large_removal_feedback_fits_recovery_observation(tmp_path):
    import json

    from patchloop.context.presentation import recovery_tool_observation
    from patchloop.domain import ContextFeaturesV1, Task, utc_now

    context = ToolContext(tmp_path)
    context.layered_context = True
    context.tool_contract_version = "recovery_v1"
    context.plan = Plan(items=[PlanItem(id=f"{n:064d}", description="Inspect") for n in range(50)])
    task = Task(goal="Inspect", repository=str(tmp_path), plan=context.plan)
    result = ToolGateway(context, [RewriteTodoListTool()]).execute(
        task.id,
        ToolCall(
            id="bad",
            name="rewrite_todo_list",
            arguments={
                "expected_revision": 1,
                "items": [{"description": "New"}],
                "removed_items": [{"id": f"{n:064d}", "reason": "wrong"} for n in range(50, 53)],
            },
        ),
    )
    body = json.loads(
        recovery_tool_observation(
            task,
            result,
            diagnostic=None,
            capture_status="captured",
            features=ContextFeaturesV1(),
            ordinal=1,
            event_time=utc_now(),
            max_chars=6000,
        )
    )
    feedback = body["result"]["diagnostic"]["plan_feedback"]
    assert feedback["missing_removed_ids"] == [f"{n:064d}" for n in range(3)]
    assert feedback["removal_ids_truncated"] is True
    assert body["result"]["diagnostic"]["next_action"]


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


@pytest.mark.parametrize("contract", ["legacy_v1", "recovery_v1"])
@pytest.mark.parametrize(
    "case",
    [
        "duplicates",
        "replacement",
        "rewrite_reopen",
        "missing_plan",
        "reopen_reason",
        "cancel_reason",
    ],
)
def test_todo_preconditions_return_bounded_repair_and_can_be_corrected(tmp_path, contract, case):
    import json

    from patchloop.context.presentation import recovery_tool_observation
    from patchloop.domain import ContextFeaturesV1, Task, utc_now

    context = ToolContext(tmp_path)
    context.layered_context = True
    context.tool_contract_version = contract
    context.plan = (
        Plan(
            items=[
                PlanItem(id="keep", description="Inspect", status=StepStatus.COMPLETED),
                PlanItem(id="remove", description="Optional"),
            ]
        )
        if case != "missing_plan"
        else None
    )
    original = context.plan.model_copy(deep=True) if context.plan else None
    revision = 1 if original else 0
    name = "update_todo_status"
    args = {"expected_revision": revision, "item_id": "keep", "status": "pending"}
    fixed_name = name
    fixed = {**args, "reason": "new evidence"}
    if case == "missing_plan":
        args["expected_revision"] = 1
        fixed_name = "rewrite_todo_list"
        fixed = {"expected_revision": 0, "items": [{"description": "Inspect"}]}
    elif case == "cancel_reason":
        args["status"] = fixed["status"] = "cancelled"
    elif case in {"duplicates", "replacement", "rewrite_reopen"}:
        name = fixed_name = "rewrite_todo_list"
        args = {
            "expected_revision": 1,
            "items": [{"id": "keep", "description": "Inspect", "status": "completed"}],
            "removed_items": [{"id": "remove", "reason": "not needed"}],
        }
        fixed = json.loads(json.dumps(args))
        if case == "duplicates":
            args["removed_items"] *= 2
        elif case == "replacement":
            args["removed_items"][0]["replaced_by"] = "invented"
            fixed["removed_items"][0]["replaced_by"] = "keep"
        else:
            args["items"][0]["status"] = "pending"
            fixed_name = "update_todo_status"
            fixed = {
                "expected_revision": 1,
                "item_id": "keep",
                "status": "pending",
                "reason": "new evidence",
            }
    task = Task(goal="Inspect", repository=str(tmp_path))
    gateway = ToolGateway(context, [RewriteTodoListTool(), UpdateTodoStatusTool()])
    result = gateway.execute(task.id, ToolCall(id="bad", name=name, arguments=args))
    assert result.failure.code == (
        "revision_conflict" if case == "missing_plan" else "invalid_arguments"
    )
    assert result.failure.phase == "precondition" and result.failure.category == "input"
    assert not result.failure.backend_invoked
    assert result.failure.effect_certainty == "not_started"
    assert context.prepared_mutation is None and context.plan == original
    shown = json.loads(
        recovery_tool_observation(
            task,
            result,
            diagnostic=None,
            capture_status="captured",
            features=ContextFeaturesV1(),
            ordinal=1,
            event_time=utc_now(),
            max_chars=6000,
        )
    )["result"]["diagnostic"]
    assert shown["next_action"]
    if case != "missing_plan":
        assert result.failure.field_paths
    assert shown["plan_feedback"]["current_revision"] == revision
    assert shown["plan_feedback"]["committed"] is False
    if case == "missing_plan":
        assert shown["plan_feedback"]["plan_ref"] is None
        assert "rewrite_todo_list" in shown["next_action"]
        assert "expected_revision=0" in shown["next_action"]
        assert "plan:0" not in result.output
    corrected = gateway.execute(task.id, ToolCall(id="fixed", name=fixed_name, arguments=fixed))
    assert corrected.success
    assert context.prepared_mutation.next_plan.revision == revision + 1
    assert context.plan == original


def test_corrupt_plan_is_not_classified_as_model_input(tmp_path):
    context = ToolContext(tmp_path)
    context.layered_context = True
    context.tool_contract_version = "recovery_v1"
    context.plan = Plan(
        items=[PlanItem(id="same", description="A"), PlanItem(id="same", description="B")]
    )
    result = ToolGateway(context, [RewriteTodoListTool()]).execute(
        "task",
        ToolCall(
            id="bad",
            name="rewrite_todo_list",
            arguments={
                "expected_revision": 1,
                "items": [{"description": "New"}],
            },
        ),
    )
    assert not result.success and result.failure.code == "execution_error"
    assert context.prepared_mutation is None


@pytest.mark.parametrize("entry", ["prepare", "execute"])
@pytest.mark.parametrize("todo_policy", ["legacy_v1", "adaptive_v1"])
def test_feedback_gateway_has_no_todo_gate_but_preserves_permissions(tmp_path, entry, todo_policy):
    context = ToolContext(tmp_path)
    context.todo_policy = todo_policy
    context.tool_recovery_policy = "feedback_v1"
    context.requires_replan = True  # Even a stale marker cannot gate execution.
    gateway = ToolGateway(
        context, [CreateFileTool()], policy=ToolPolicy(frozenset({PermissionLevel.WRITE}))
    )
    for name in ["a.py", "b.py"]:
        call = ToolCall(name="create_file", arguments={"path": name, "content": "x"})
        if entry == "prepare":
            assert gateway.prepare_call("task", call).error is None
        result = gateway.execute("task", call)
        assert result.success, result
    denied = ToolGateway(context, [CreateFileTool()]).execute(
        "task", ToolCall(name="create_file", arguments={"path": "c.py", "content": "x"})
    )
    assert not denied.success
    assert not (tmp_path / "c.py").exists()
    escaped = gateway.execute(
        "task", ToolCall(name="create_file", arguments={"path": "../escape.py", "content": "x"})
    )
    assert not escaped.success


def test_feedback_policy_fingerprint_preserves_legacy_hash(tmp_path):
    import hashlib

    policy = ToolPolicy()
    payload = {
        "allowed_permissions": ["read"],
        "approval_threshold": None,
        "require_plan_for_mutations": True,
    }
    expected = (
        "tool-policy-v1:"
        + hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    assert policy.version == expected
    context = ToolContext(tmp_path)
    context.tool_recovery_policy = "feedback_v1"
    ToolGateway(context, [CreateFileTool()], policy=policy).specifications()
    assert policy.version != expected
