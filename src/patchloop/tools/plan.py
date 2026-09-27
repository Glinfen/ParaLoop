"""Explicit and revisioned plan management for the Plan-Execute runtime."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field, field_validator

from patchloop.context.mutations import PreparedTaskMutation
from patchloop.domain import Plan, PlanItem, StepStatus, utc_now
from patchloop.tools.base import Tool, ToolContext, ToolInputModel


def _external_item(item: PlanItem) -> dict[str, object]:
    data = item.model_dump(mode="json")
    if item.status is StepStatus.RUNNING:
        data["status"] = "in_progress"
    elif item.status is StepStatus.FAILED:
        data["status"] = "pending"
        data["legacy_status"] = "failed"
        data["needs_recheck"] = True
    return data


def _result(plan: Plan) -> str:
    return json.dumps(
        {
            "revision": plan.revision,
            "plan_ref": f"plan:{plan.revision}",
            "items": [_external_item(item) for item in plan.items],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


class PlanRevisionService:
    """Validate a candidate without changing the live ToolContext."""

    @staticmethod
    def _check_revision(plan: Plan | None, expected: int) -> None:
        actual = 0 if plan is None else plan.revision
        if actual != expected:
            raise ValueError(f"plan revision conflict: current={actual}, ref=plan:{actual}")

    @classmethod
    def rewrite(
        cls, context: ToolContext, request: RewriteTodoListInput
    ) -> tuple[PreparedTaskMutation, str]:
        previous = context.plan
        cls._check_revision(previous, request.expected_revision)
        old_items = {} if previous is None else {item.id: item for item in previous.items}
        if previous is not None and len(old_items) != len(previous.items):
            raise ValueError("plan contains duplicate item IDs")
        seen: set[str] = set()
        next_items: list[PlanItem] = []
        now = utc_now()
        for item in request.items:
            if item.id is None:
                next_items.append(
                    PlanItem(
                        description=item.description,
                        status=_internal_status(item.status),
                        created_at=now,
                        updated_at=now,
                    )
                )
                continue
            if item.id in seen or item.id not in old_items:
                raise ValueError(f"unknown or duplicate TODO ID: {item.id}")
            seen.add(item.id)
            old = old_items[item.id]
            if old.status in {StepStatus.COMPLETED, StepStatus.CANCELLED} and item.status in {
                "pending",
                "in_progress",
            }:
                raise ValueError(
                    "reopening a completed or cancelled TODO requires update_todo_status"
                )
            next_items.append(
                old.model_copy(
                    update={
                        "description": item.description,
                        "status": _internal_status(item.status),
                        "updated_at": now,
                    }
                )
            )
        removed = {item.id: item for item in request.removed_items}
        if len(removed) != len(request.removed_items):
            raise ValueError("duplicate removed TODO ID")
        omitted = set(old_items) - seen
        if set(removed) != omitted:
            raise ValueError("removed_items must account for every omitted TODO")
        for item_id, removal in removed.items():
            if removal.replaced_by is not None and removal.replaced_by not in {
                item.id for item in next_items
            }:
                raise ValueError("replacement TODO ID is not in the new plan")
            old = old_items[item_id]
            if (
                old.status not in {StepStatus.COMPLETED, StepStatus.CANCELLED}
                and not removal.reason
            ):
                raise ValueError("removing an unfinished TODO requires a cancellation reason")
        next_plan = Plan(items=next_items, revision=request.expected_revision + 1, updated_at=now)
        previous_json = "null" if previous is None else previous.model_dump_json()
        history = json.dumps(
            {
                "previous": json.loads(previous_json),
                "removed_items": [item.model_dump(mode="json") for item in request.removed_items],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return PreparedTaskMutation(
            kind="plan",
            expected_revision=request.expected_revision,
            next_plan=next_plan,
            history_content=history,
        ), _result(next_plan)

    @classmethod
    def update_status(
        cls, context: ToolContext, request: UpdateTodoStatusInput
    ) -> tuple[PreparedTaskMutation, str]:
        previous = context.plan
        cls._check_revision(previous, request.expected_revision)
        if previous is None:
            raise ValueError("no TODO list exists")
        old = next((item for item in previous.items if item.id == request.item_id), None)
        if old is None:
            raise ValueError("unknown TODO ID")
        status = _internal_status(request.status)
        if (
            old.status in {StepStatus.COMPLETED, StepStatus.CANCELLED}
            and status in {StepStatus.PENDING, StepStatus.RUNNING}
            and not request.reason
        ):
            raise ValueError("reopening a completed or cancelled TODO requires a reason")
        if status is StepStatus.CANCELLED and not request.reason:
            raise ValueError("cancelling a TODO requires a reason")
        for ref in request.evidence_refs:
            if context.state_store is None or not context.task_id:
                raise ValueError("evidence references require task history")
            context.state_store.read_history(context.task_id, ref, limit=1)
        changed = status != old.status or bool(request.reason) or bool(request.evidence_refs)
        if not changed:
            return PreparedTaskMutation(
                kind="plan",
                expected_revision=previous.revision,
                next_plan=previous,
                history_content="{}",
                changed=False,
            ), _result(previous)
        now = utc_now()
        revised = old.model_copy(
            update={
                "status": status,
                "updated_at": now,
                "cancel_reason": request.reason if status is StepStatus.CANCELLED else None,
                "evidence": [*old.evidence, *request.evidence_refs],
            }
        )
        next_plan = Plan(
            items=[revised if item.id == old.id else item for item in previous.items],
            revision=previous.revision + 1,
            updated_at=now,
        )
        return PreparedTaskMutation(
            kind="plan",
            expected_revision=previous.revision,
            next_plan=next_plan,
            history_content=previous.model_dump_json(),
        ), _result(next_plan)


def _internal_status(status: str) -> StepStatus:
    return StepStatus.RUNNING if status == "in_progress" else StepStatus(status)


class RewriteTodoItemInput(ToolInputModel):
    id: str | None = None
    description: str = Field(min_length=1, max_length=500)
    status: str = Field(default="pending", pattern=r"^(pending|in_progress|completed|cancelled)$")


class RemovedTodoInput(ToolInputModel):
    id: str
    reason: str = Field(min_length=1, max_length=500)
    replaced_by: str | None = None


class RewriteTodoListInput(ToolInputModel):
    expected_revision: int = Field(ge=0)
    items: list[RewriteTodoItemInput] = Field(min_length=1, max_length=50)
    removed_items: list[RemovedTodoInput] = Field(default_factory=list)


class UpdateTodoStatusInput(ToolInputModel):
    expected_revision: int = Field(ge=1)
    item_id: str
    status: str = Field(pattern=r"^(pending|in_progress|completed|cancelled)$")
    reason: str | None = Field(default=None, max_length=500)
    evidence_refs: list[str] = Field(default_factory=list, max_length=8)


class RewriteTodoListTool(Tool):
    name = "rewrite_todo_list"
    description = "Revise the single task TODO list using its current revision and stable item IDs."
    input_model = RewriteTodoListInput

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        mutation, output = PlanRevisionService.rewrite(
            context, RewriteTodoListInput.model_validate(arguments)
        )
        context.prepared_mutation = mutation
        return output


class UpdateTodoStatusTool(Tool):
    name = "update_todo_status"
    description = "Change one TODO status without declaring any verification result."
    input_model = UpdateTodoStatusInput

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        mutation, output = PlanRevisionService.update_status(
            context, UpdateTodoStatusInput.model_validate(arguments)
        )
        context.prepared_mutation = mutation
        return output


class PlanItemInput(ToolInputModel):
    description: str = Field(min_length=1)
    status: StepStatus = StepStatus.PENDING
    evidence: list[str] = Field(default_factory=list)

    @field_validator("status", mode="before")
    @classmethod
    def normalize_in_progress(cls, value: Any) -> Any:
        return StepStatus.RUNNING if value == "in_progress" else value


class UpdatePlanInput(ToolInputModel):
    items: list[PlanItemInput] = Field(min_length=1, max_length=50)


class UpdatePlanTool(Tool):
    name = "update_plan"
    description = (
        "Create or replace a concise execution plan. Prefer two to four short items, keep at most "
        "one item running, and attach brief evidence when completing an item. Update at phase "
        "changes, failure recovery, or completion instead of after every successful tool call."
    )
    input_model = UpdatePlanInput

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = UpdatePlanInput.model_validate(arguments)
        if context.layered_context:
            previous = context.plan
            descriptions = [item.description for item in previous.items] if previous else []
            if len(descriptions) != len(set(descriptions)):
                raise ValueError("legacy update_plan cannot match duplicate descriptions")
            previous_by_description = (
                {} if previous is None else {item.description: item.id for item in previous.items}
            )
            requested = {item.description for item in request.items}
            removed = (
                []
                if previous is None
                else [
                    RemovedTodoInput(id=item.id, reason="legacy_rewrite")
                    for item in previous.items
                    if item.description not in requested
                ]
            )
            mutation, output = PlanRevisionService.rewrite(
                context,
                RewriteTodoListInput(
                    expected_revision=0 if previous is None else previous.revision,
                    items=[
                        RewriteTodoItemInput(
                            id=previous_by_description.get(item.description),
                            description=item.description,
                            status="in_progress"
                            if item.status is StepStatus.RUNNING
                            else item.status.value,
                        )
                        for item in request.items
                    ],
                    removed_items=removed,
                ),
            )
            context.prepared_mutation = mutation
            return output
        revision = 1 if context.plan is None else context.plan.revision + 1
        if context.requires_replan:
            context.replan_count += 1
        context.plan = Plan(
            items=[
                PlanItem(
                    description=item.description,
                    status=item.status,
                    evidence=item.evidence,
                )
                for item in request.items
            ],
            revision=revision,
        )
        context.requires_replan = False
        return context.plan.model_dump_json()
