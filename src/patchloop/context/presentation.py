"""Bounded, evidence-aware model presentation for layered context."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.history import history_id
from patchloop.context.models import (
    ExecutionStateV1,
    ExecutionTodoV1,
    VerificationProjectionV1,
)
from patchloop.domain import ContextFeaturesV1, Plan, StepStatus, TaskRuntimeCondition, ToolResult
from patchloop.providers.base import ModelMessage
from patchloop.verification import LIMITATION, verification_summary


class TaskIdentity(Protocol):
    @property
    def id(self) -> str: ...


class ExecutionTaskProjection(TaskIdentity, Protocol):
    """Facts needed by execution presentation, without task mutation methods."""

    @property
    def goal(self) -> str: ...

    @property
    def plan(self) -> Plan | None: ...

    @property
    def runtime_condition(self) -> TaskRuntimeCondition: ...


def semantic_hash(
    value: BaseModel | Mapping[str, object] | Sequence[Mapping[str, object]],
) -> str:
    payload = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class ToolDiagnosticV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: str
    message: str
    arguments: dict[str, object] = Field(default_factory=dict)
    stack: str | None = None
    suggestions: list[str] = Field(default_factory=list)
    history_ref: str
    producer_version: Literal["p3-02", "p3-03"] = "p3-02"
    code: str | None = Field(default=None, exclude_if=lambda value: value is None)
    phase: str | None = Field(default=None, exclude_if=lambda value: value is None)
    resource_key: str | None = Field(default=None, exclude_if=lambda value: value is None)
    details: dict[str, object] | None = Field(default=None, exclude_if=lambda value: value is None)
    diagnostic_ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    capture_incomplete: bool = False


class VerificationEvidenceV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: str
    command: list[str] | None = None
    exit_code: int | None = None
    workspace_ref: str
    observed_code_revision: str | None = None
    environment_ref: str | None = None
    scope: str = "unknown"
    classification: str = "not_classified"
    history_ref: str
    command_kind: str = Field(default="unknown", exclude_if=lambda v: v == "unknown")
    termination: str = Field(default="unknown", exclude_if=lambda v: v == "unknown")
    command_outcome: str = Field(default="unknown", exclude_if=lambda v: v == "unknown")
    revision_scope: str = Field(default="not_observed", exclude_if=lambda v: v == "not_observed")


class ExecutionEnvironmentV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    backend: str
    workspace_ref: str
    cwd: str
    os: str = "unknown"
    shell: str = "unknown"
    interpreter_path: str = "unknown"
    interpreter_version: str = "unknown"
    captured_at: datetime
    availability: Literal["available", "partial", "unknown"] = "partial"


def timestamp_label(value: datetime) -> str:
    return value.astimezone(UTC).strftime("[%Y-%m-%d %H:%M:%S] UTC")


def project_execution_state(
    task: ExecutionTaskProjection,
    *,
    tool_results: Sequence[ToolResult] = (),
    requires_replan: bool = False,
    include_todos: bool = True,
    restored_call_ids: set[str] | None = None,
    current_workspace: dict[str, str] | None = None,
    readable_verification_refs: dict[str, str] | None = None,
) -> ExecutionStateV1:
    plan = task.plan
    active = (
        []
        if plan is None
        else [
            item
            for item in plan.items
            if item.status in {StepStatus.PENDING, StepStatus.RUNNING, StepStatus.FAILED}
        ]
    )
    active.sort(key=lambda item: 0 if item.status is StepStatus.RUNNING else 1)
    todos = (
        [
            ExecutionTodoV1(
                id=item.id,
                description=item.description[:160],
                status="in_progress" if item.status is StepStatus.RUNNING else "pending",
            )
            for item in active[:3]
        ]
        if include_todos
        else []
    )
    summary = verification_summary(
        tool_results, restored_call_ids=restored_call_ids, current_workspace=current_workspace
    )
    verification = VerificationProjectionV1(
        status=summary["status"],
        freshness=summary["freshness"],
        limitation=LIMITATION
        + (
            "; bounded_output: readable validation archive unavailable"
            if any(
                entry["command_kind"] == "test"
                and entry["call_id"] not in (readable_verification_refs or {})
                for entry in summary["observations"]
            )
            else ""
        ),
        evidence_refs=[
            readable_verification_refs[entry["call_id"]]
            for entry in summary["observations"]
            if entry["command_kind"] == "test"
            and readable_verification_refs
            and entry["call_id"] in readable_verification_refs
        ][-3:],
    )
    step = next((item.id for item in active if item.status is StepStatus.RUNNING), None)
    return ExecutionStateV1(
        goal_ref=f"history:{history_id(task.id, 'root-goal')}",
        goal_label=task.goal[:160],
        active_todos=todos,
        omitted_todo_count=max(0, len(active) - len(todos)) if include_todos else 0,
        plan_ref=None if plan is None else f"plan:{plan.revision}",
        current_step=step or task.runtime_condition.value,
        verification=verification,
        blocker={"kind": "runtime", "reason": "requires_replan"} if requires_replan else None,
        plan_revision=None if plan is None else plan.revision,
    )


def project_execution_facts(
    task: ExecutionTaskProjection,
    *,
    tool_results: Sequence[ToolResult] = (),
    requires_replan: bool = False,
    include_todos: bool = True,
    current_workspace: dict[str, str] | None = None,
) -> ExecutionStateV1:
    """Frozen identity, preserving the original pre-resume snapshot representation.

    Result IDs here are identity fields, never model-facing readable references.
    Recovery freshness and archive availability are presentation-only inputs.
    """
    state = project_execution_state(
        task,
        tool_results=tool_results,
        requires_replan=requires_replan,
        include_todos=include_todos,
        current_workspace=current_workspace,
    )
    summary = verification_summary(tool_results, current_workspace=current_workspace)
    return state.model_copy(
        update={
            "verification": state.verification.model_copy(
                update={
                    "limitation": LIMITATION,
                    "evidence_refs": [
                        entry["output_ref"]
                        for entry in summary["observations"]
                        if entry["command_kind"] == "test"
                    ][-3:],
                }
            )
        }
    )


def tool_observation_envelope(
    task: TaskIdentity,
    result: ToolResult,
    *,
    compacted_output: str,
    features: ContextFeaturesV1,
    ordinal: int,
    event_time: datetime,
    verification: VerificationEvidenceV1 | None = None,
    diagnostic_arguments: dict[str, object] | None = None,
) -> str:
    ref = f"history:{history_id(task.id, f'tool-result:{result.call_id}')}"
    metadata: dict[str, object] = {"version": "1.0"}
    if features.message_timestamps:
        metadata["timestamp_label"] = timestamp_label(event_time)
    if features.tool_call_counter:
        metadata["toolcall_label"] = f"Toolcall #{ordinal} for {result.tool_name}"
    try:
        payload: object = json.loads(compacted_output)
    except json.JSONDecodeError:
        payload = compacted_output
    if not result.success:
        diagnostic = ToolDiagnosticV1(
            type=str(result.error_kind or "execution_error"),
            message=result.output[:1_600] if features.detailed_errors else result.output[:250],
            arguments=(diagnostic_arguments or {}) if features.detailed_errors else {},
            history_ref=ref,
        )
        diagnostic_data = diagnostic.model_dump(mode="json")
        while (
            ContextEngine.estimate_message(
                ModelMessage(role="tool", content=json.dumps(diagnostic_data, ensure_ascii=False))
            )
            > 512
        ):
            if len(diagnostic_data["message"]) > 80:
                diagnostic_data["message"] = diagnostic_data["message"][
                    : len(diagnostic_data["message"]) // 2
                ]
            elif diagnostic_data["arguments"]:
                diagnostic_data["arguments"] = {}
            elif diagnostic_data["stack"] is not None:
                diagnostic_data["stack"] = None
            else:
                break
        payload = {"diagnostic": diagnostic_data}
    envelope: dict[str, object] = {
        "metadata": metadata, "result": payload, "history_ref": ref, "source_tool_call": ordinal,
    }
    if verification is not None:
        envelope["verification"] = verification.model_dump(mode="json")
    return json.dumps(
        envelope,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def recovery_tool_observation(
    task: TaskIdentity,
    result: ToolResult,
    *,
    diagnostic: ToolDiagnosticV1 | None,
    capture_status: str,
    features: ContextFeaturesV1,
    ordinal: int,
    event_time: datetime,
    max_chars: int,
) -> str:
    """Render a complete JSON envelope by removing optional evidence first."""

    failure = result.failure
    if failure is None:
        raise ValueError("recovery observation requires a structured failure")
    result_ref = f"history:{history_id(task.id, f'tool-result:{result.call_id}')}"
    metadata: dict[str, object] = {"version": "1.0"}
    if features.message_timestamps:
        metadata["timestamp_label"] = timestamp_label(event_time)
    if features.tool_call_counter:
        metadata["toolcall_label"] = f"Toolcall #{ordinal} for {result.tool_name}"
    body: dict[str, object] = {
        "code": failure.code,
        "category": failure.category,
        "phase": failure.phase,
        "message": failure.message,
        "diagnostic_ref": failure.diagnostic_ref,
        "capture_status": capture_status,
    }
    if failure.details.kind == "argument" and failure.details.next_action is not None:
        body["next_action"] = failure.details.next_action
        body["plan_feedback"] = failure.details.plan_feedback
    if features.detailed_errors and diagnostic is not None:
        body["suggestions"] = diagnostic.suggestions[:3]
        body["field_paths"] = failure.field_paths
        body["resource_key"] = failure.resource_key
        body["details"] = diagnostic.details
        body["arguments"] = diagnostic.arguments
        body["stack"] = diagnostic.stack
    envelope = {
        "_tool_contract": "recovery_v1",
        "metadata": metadata,
        "source_tool_call": ordinal,
        "result": {"diagnostic": body},
        "history_ref": result_ref,
    }

    def encoded() -> str:
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))

    def fits(value: str) -> bool:
        return (
            len(value) <= max_chars
            and ContextEngine.estimate_message(
                ModelMessage(role="tool", content=value, tool_call_id=result.call_id)
            )
            <= 512
        )

    rendered = encoded()
    for optional in ("stack", "arguments", "details", "resource_key", "field_paths", "suggestions"):
        if fits(rendered):
            return rendered
        body.pop(optional, None)
        rendered = encoded()
    if fits(rendered):
        return rendered
    metadata.pop("timestamp_label", None)
    metadata.pop("toolcall_label", None)
    rendered = encoded()
    if fits(rendered):
        return rendered
    message = str(body["message"])
    while len(message) > 32:
        message = message[: max(32, len(message) // 2)]
        body["message"] = message
        rendered = encoded()
        if fits(rendered):
            return rendered
    raise ContextBudgetError("minimum recovery diagnostic exceeds the tool observation budget")
