"""Explicit and revisioned plan management for the Plan-Execute runtime."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field, field_validator

from patchloop.context.mutations import PreparedTaskMutation
from patchloop.domain import (
    ArgumentFailureDetails,
    Plan,
    PlanItem,
    StepStatus,
    ToolFailureV1,
    utc_now,
)
from patchloop.providers.base import ToolSpec
from patchloop.tools.base import Tool, ToolContext, ToolInputModel
from patchloop.tools.contracts import ToolContractError


class TodoInputError(ToolContractError):
    """Correctable TODO precondition failure, without a committed mutation."""

    def __init__(
        self,
        code: str,
        message: str,
        plan: Plan | None,
        expected: int,
        *,
        next_action: str | None = None,
        extra_feedback: dict[str, Any] | None = None,
        field_paths: list[str] | None = None,
    ) -> None:
        current = 0 if plan is None else plan.revision
        feedback = {
            "expected_revision": expected,
            "current_revision": current,
            "plan_ref": None if plan is None else f"plan:{current}",
            "committed": False,
            "items": []
            if plan is None
            else [
                {"id": item.id, "status": _external_item(item)["status"]} for item in plan.items[:8]
            ],
            "items_truncated": plan is not None and len(plan.items) > 8,
        }
        feedback.update(extra_feedback or {})
        action = (
            (
                "No plan exists. Create it with rewrite_todo_list using expected_revision=0; "
                "omit id for new TODOs. Use the returned IDs and revision for later updates."
            )
            if plan is None
            else next_action
            or (
                "Read plan_ref with read_history; copy current IDs and revision; "
                "omit id for new TODOs; use readable task history refs for evidence. "
                "Submit at most one plan revision per model turn."
            )
        )
        super().__init__(
            ToolFailureV1(
                code=code,
                phase="precondition",
                category="input",
                message=message,
                field_paths=field_paths or [],
                resource_key="task_plan",
                backend_invoked=False,
                effect_certainty="not_started",
                details=ArgumentFailureDetails(next_action=action, plan_feedback=feedback),
            )
        )

    @classmethod
    def invalid(
        cls, message: str, plan: Plan | None, expected: int, field: str, action: str
    ) -> TodoInputError:
        return cls(
            "invalid_arguments",
            message,
            plan,
            expected,
            field_paths=[field],
            next_action=action,
            extra_feedback={"items": [], "items_truncated": bool(plan and plan.items)},
        )


def _external_item(item: PlanItem) -> dict[str, object]:
    data = item.model_dump(mode="json")
    if item.status is StepStatus.RUNNING:
        data["status"] = "in_progress"
    elif item.status is StepStatus.FAILED:
        data["status"] = "pending"
        data["legacy_status"] = "failed"
        data["needs_recheck"] = True
    return data


def _result(plan: Plan, *, compact: bool = False) -> str:
    return json.dumps(
        {
            "revision": plan.revision,
            "plan_ref": f"plan:{plan.revision}",
            "items": [
                {"id": item.id, "status": _external_item(item)["status"]}
                if compact
                else _external_item(item)
                for item in plan.items
            ],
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
            raise TodoInputError(
                "revision_conflict",
                "plan revision conflict: no plan exists, current=0"
                if plan is None
                else f"plan revision conflict: current={actual}, ref=plan:{actual}",
                plan,
                expected,
            )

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
                raise TodoInputError(
                    "unknown_todo_id",
                    f"unknown or duplicate TODO ID: {item.id}",
                    previous,
                    request.expected_revision,
                )
            seen.add(item.id)
            old = old_items[item.id]
            if old.status in {StepStatus.COMPLETED, StepStatus.CANCELLED} and item.status in {
                "pending",
                "in_progress",
            }:
                raise TodoInputError.invalid(
                    "reopening a completed or cancelled TODO requires update_todo_status",
                    previous,
                    request.expected_revision,
                    "items",
                    "Use update_todo_status with the existing item_id and a reason to reopen. "
                    "Revision is unchanged; read plan_ref with read_history for current IDs.",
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
            raise TodoInputError.invalid(
                "duplicate removed TODO ID",
                previous,
                request.expected_revision,
                "removed_items",
                "Include each removed ID exactly once. Revision is unchanged; "
                "read plan_ref with read_history for current IDs.",
            )
        omitted = set(old_items) - seen
        if set(removed) != omitted:
            missing = sorted(omitted - set(removed))
            unexpected = sorted(set(removed) - omitted)
            # Keep full IDs, but reserve space for the recovery envelope and action.
            missing_feedback = [v for v in missing if len(v.encode("utf-8")) <= 64][:3]
            unexpected_feedback = [v for v in unexpected if len(v.encode("utf-8")) <= 64][:3]
            raise TodoInputError(
                "invalid_arguments",
                "removed_items must account for every omitted TODO",
                previous,
                request.expected_revision,
                field_paths=["removed_items"],
                extra_feedback={
                    "items": [],
                    "items_truncated": bool(old_items),
                    "missing_removed_ids": missing_feedback,
                    "unexpected_removed_ids": unexpected_feedback,
                    "removal_ids_truncated": (
                        len(missing_feedback) < len(missing)
                        or len(unexpected_feedback) < len(unexpected)
                    ),
                },
                next_action=(
                    "This replaces the whole list. Keep omitted IDs in items, or include each "
                    "in removed_items with a reason. Remove unexpected IDs from removed_items. "
                    "Keep IDs when renaming. Read plan_ref via read_history for the full list. "
                    "Revision is unchanged; use update_todo_status for a single status change."
                ),
            )
        for item_id, removal in removed.items():
            if removal.replaced_by is not None and removal.replaced_by not in {
                item.id for item in next_items
            }:
                raise TodoInputError.invalid(
                    "replacement TODO ID is not in the new plan",
                    previous,
                    request.expected_revision,
                    "removed_items.replaced_by",
                    "Use an existing ID retained in items as replaced_by, or omit replaced_by. "
                    "New IDs are generated on commit. Revision is unchanged.",
                )
            old = old_items[item_id]
            if (
                old.status not in {StepStatus.COMPLETED, StepStatus.CANCELLED}
                and not removal.reason
            ):
                raise TodoInputError.invalid(
                    "removing an unfinished TODO requires a cancellation reason",
                    previous,
                    request.expected_revision,
                    "removed_items.reason",
                    "Provide a cancellation reason for the removed unfinished TODO. "
                    "Revision is unchanged.",
                )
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
        ), _result(next_plan, compact=context.todo_policy == "adaptive_v1")

    @classmethod
    def update_status(
        cls, context: ToolContext, request: UpdateTodoStatusInput
    ) -> tuple[PreparedTaskMutation, str]:
        previous = context.plan
        cls._check_revision(previous, request.expected_revision)
        if previous is None:
            raise TodoInputError.invalid(
                "no TODO list exists",
                previous,
                request.expected_revision,
                "item_id",
                "Create the list with rewrite_todo_list using expected_revision=0 and no IDs. "
                "Then use the returned item_id and revision for status updates.",
            )
        old = next((item for item in previous.items if item.id == request.item_id), None)
        if old is None:
            raise TodoInputError(
                "unknown_todo_id", "unknown TODO ID", previous, request.expected_revision
            )
        status = _internal_status(request.status)
        if (
            old.status in {StepStatus.COMPLETED, StepStatus.CANCELLED}
            and status in {StepStatus.PENDING, StepStatus.RUNNING}
            and not request.reason
        ):
            raise TodoInputError.invalid(
                "reopening a completed or cancelled TODO requires a reason",
                previous,
                request.expected_revision,
                "reason",
                "Provide a reason for reopening the TODO and keep its existing ID. "
                "Revision is unchanged.",
            )
        if status is StepStatus.CANCELLED and not request.reason:
            raise TodoInputError.invalid(
                "cancelling a TODO requires a reason",
                previous,
                request.expected_revision,
                "reason",
                "Provide a cancellation reason and keep the existing item_id. "
                "Revision is unchanged.",
            )
        for ref in request.evidence_refs:
            if context.state_store is None or not context.task_id:
                raise TodoInputError(
                    "invalid_evidence_ref",
                    "evidence references require task history",
                    previous,
                    request.expected_revision,
                )
            try:
                page = context.state_store.read_history(context.task_id, ref, limit=1)
                if not page.content and page.capture_incomplete:
                    raise ValueError("evidence is not readable")
            except (ValueError, KeyError) as exc:
                raise TodoInputError(
                    "invalid_evidence_ref",
                    f"invalid evidence ref: {ref}",
                    previous,
                    request.expected_revision,
                ) from exc
        changed = status != old.status or bool(request.reason) or bool(request.evidence_refs)
        if not changed:
            return PreparedTaskMutation(
                kind="plan",
                expected_revision=previous.revision,
                next_plan=previous,
                history_content="{}",
                changed=False,
            ), _result(previous, compact=context.todo_policy == "adaptive_v1")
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
        ), _result(next_plan, compact=context.todo_policy == "adaptive_v1")


def _internal_status(status: str) -> StepStatus:
    return StepStatus.RUNNING if status == "in_progress" else StepStatus(status)


class RewriteTodoItemInput(ToolInputModel):
    id: str | None = Field(
        default=None,
        description=(
            "New TODO: omit id or use null. Existing TODO: copy the exact ID returned by the "
            "last committed TODO tool result; never invent a new ID."
        ),
    )
    description: str = Field(min_length=1, max_length=500)
    status: str = Field(default="pending", pattern=r"^(pending|in_progress|completed|cancelled)$")


class RemovedTodoInput(ToolInputModel):
    id: str
    reason: str = Field(min_length=1, max_length=500)
    replaced_by: str | None = None


class RewriteTodoListInput(ToolInputModel):
    expected_revision: int = Field(
        ge=0,
        description=(
            "Use 0 before the first TODO list. Afterwards copy revision from the most recent "
            "successfully committed result. Perform at most one plan revision per model turn."
        ),
    )
    items: list[RewriteTodoItemInput] = Field(min_length=1, max_length=50)
    removed_items: list[RemovedTodoInput] = Field(
        default_factory=list,
        description=(
            "This tool replaces the whole TODO list. Include every existing ID omitted from "
            "items exactly once here, with a reason; otherwise retain its original ID in items. "
            "Do not list IDs that remain in items or IDs that never existed."
        ),
    )


class UpdateTodoStatusInput(ToolInputModel):
    expected_revision: int = Field(
        ge=1, description=("Copy revision from the most recent successfully committed TODO result.")
    )
    item_id: str = Field(description="Copy the exact existing TODO ID returned by the tool.")
    status: str = Field(pattern=r"^(pending|in_progress|completed|cancelled)$")
    reason: str | None = Field(default=None, max_length=500)
    evidence_refs: list[str] = Field(
        default_factory=list,
        max_length=8,
        description=(
            "Readable history references from this task, such as history:h-...; not path:line. "
            "Changing status does not declare verification success."
        ),
    )


class RewriteTodoListTool(Tool):
    name = "rewrite_todo_list"
    description = (
        "Revise the single TODO list once per turn. First call example: "
        '{"expected_revision":0,"items":[{"description":"Inspect files"}]}. '
        "For existing items copy IDs and revision from the last committed result."
    )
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

    def specification(
        self, version: str = "legacy_v1", *, context: ToolContext | None = None
    ) -> ToolSpec:
        spec = super().specification(version, context=context)
        if context is not None and not context.legacy_limits_enforced:
            return spec.model_copy(
                update={
                    "description": (
                        "Create or replace an optional concise plan. Update when direction or "
                        "progress changes. A plan update is not required for editing or testing, "
                        "and TODO status "
                        "is not verification evidence. Keep at most one item running."
                    )
                }
            )
        return spec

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
        if context.legacy_limits_enforced and context.requires_replan:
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
