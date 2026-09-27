from pathlib import Path

import pytest

from patchloop.domain import Plan, PlanItem, StepStatus
from patchloop.tools.base import ToolContext
from patchloop.tools.plan import (
    PlanRevisionService,
    RemovedTodoInput,
    RewriteTodoItemInput,
    RewriteTodoListInput,
    UpdateTodoStatusInput,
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
