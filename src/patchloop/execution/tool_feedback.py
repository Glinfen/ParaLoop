"""Idempotent, evidence-based accounting of committed tool failures."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from patchloop.domain import ErrorKind, ToolCall, ToolResult
from patchloop.execution.models import PolicyFacts


class RecoveryGroupV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    tool_family: str
    failure_family: str
    category: str
    resource_key: str
    failure_count: int = 0
    counted_call_ids: list[str] = Field(default_factory=list)
    last_diagnostic_ref: str | None = None
    resource_version: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    observed_versions: list[str] = Field(default_factory=list)
    resolved_by_call_id: str | None = None


class RecoveryEventV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal[
        "failure_observed",
        "evidence_acquired",
        "resource_changed",
        "issue_resolved",
        "retry_limit_reached",
    ]
    call_id: str
    group_key: str
    diagnostic_ref: str | None = None


class ToolRecoveryStateV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    cursor: int = 0
    counted_call_ids: list[str] = Field(default_factory=list)
    groups: dict[str, RecoveryGroupV1] = Field(default_factory=dict)
    events: list[RecoveryEventV1] = Field(default_factory=list)


class RecoveryEvidenceV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    result_ref: str | None = None
    resource_version: str | None = None
    file_changed: bool = False


def _family(tool_name: str) -> str:
    return "edit" if tool_name in {"replace_text", "apply_patch"} else tool_name


def _failure_family(code: str) -> str:
    return "edit_match" if code in {"edit_match_missing", "edit_match_ambiguous"} else code


def group_key(call: ToolCall, result: ToolResult) -> str:
    failure = result.failure
    if failure is None:
        code = result.error_kind.value if result.error_kind is not None else "execution_error"
        category = "backend"
        resource = "unknown_resource"
        fields: list[str] = []
        exception_type = None
    else:
        code = failure.code
        category = failure.category
        resource = failure.resource_key
        fields = sorted(set(failure.field_paths))
        exception_type = (
            failure.details.exception_type if failure.details.kind == "backend" else None
        )
        if code == "empty_path":
            resource = "empty-path"
        elif category == "input" and resource == "unknown_resource":
            issue = failure.details.issue if failure.details.kind == "argument" else "invalid"
            resource = f"argument:{issue}"
    return json.dumps(
        [
            "recovery_v1",
            _family(call.name),
            _failure_family(code),
            category,
            resource,
            fields,
            exception_type,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def observe_committed_result(
    state: ToolRecoveryStateV1,
    call: ToolCall,
    result: ToolResult,
    evidence: RecoveryEvidenceV1,
    *,
    max_repeated_errors: int | None,
) -> tuple[ToolRecoveryStateV1, list[RecoveryEventV1]]:
    """Consume one committed logical call once; never infer progress from text."""

    if call.id != result.call_id:
        raise ValueError("recovery result does not belong to call")
    if call.id in state.counted_call_ids:
        return state, []
    next_state = state.model_copy(deep=True)
    next_state.cursor += 1
    next_state.counted_call_ids.append(call.id)
    emitted: list[RecoveryEventV1] = []
    if not result.success:
        key = group_key(call, result)
        failure = result.failure
        family = _failure_family(
            failure.code
            if failure is not None
            else result.error_kind.value
            if result.error_kind is not None
            else "execution_error"
        )
        group = next_state.groups.get(key)
        if group is None or group.resolved_by_call_id is not None:
            group = RecoveryGroupV1(
                key=key,
                tool_family=_family(call.name),
                failure_family=family,
                category=failure.category if failure is not None else "backend",
                resource_key=failure.resource_key if failure is not None else "unknown_resource",
            )
            next_state.groups[key] = group
        group.failure_count += 1
        group.counted_call_ids.append(call.id)
        group.last_diagnostic_ref = failure.diagnostic_ref if failure is not None else None
        if evidence.resource_version is not None:
            group.resource_version = evidence.resource_version
        emitted.append(
            RecoveryEventV1(
                kind="failure_observed",
                call_id=call.id,
                group_key=key,
                diagnostic_ref=group.last_diagnostic_ref,
            )
        )
        if max_repeated_errors is not None and group.failure_count >= max_repeated_errors:
            emitted.append(
                RecoveryEventV1(
                    kind="retry_limit_reached",
                    call_id=call.id,
                    group_key=key,
                    diagnostic_ref=group.last_diagnostic_ref,
                )
            )
    else:
        family = _family(call.name)
        path = call.arguments.get("path")
        resource = path.replace("\\", "/") if isinstance(path, str) else None
        for group in next_state.groups.values():
            if group.resolved_by_call_id is not None:
                continue
            related = resource is not None and resource == group.resource_key
            if call.name in {
                "read_file",
                "search_text",
                "read_history",
                "update_plan",
                "update_todo_status",
                "rewrite_todo_list",
            }:
                if (
                    related
                    or call.name == "read_history"
                    or call.name in {"update_plan", "update_todo_status", "rewrite_todo_list"}
                ):
                    if evidence.result_ref is not None and (
                        evidence.resource_version is None
                        or evidence.resource_version not in group.observed_versions
                    ):
                        group.evidence_refs.append(evidence.result_ref)
                        if evidence.resource_version is not None:
                            group.observed_versions.append(evidence.resource_version)
                        emitted.append(
                            RecoveryEventV1(
                                kind="evidence_acquired",
                                call_id=call.id,
                                group_key=group.key,
                                diagnostic_ref=group.last_diagnostic_ref,
                            )
                        )
                    if (
                        related
                        and evidence.resource_version is not None
                        and group.resource_version is not None
                        and evidence.resource_version != group.resource_version
                    ):
                        emitted.append(
                            RecoveryEventV1(
                                kind="resource_changed",
                                call_id=call.id,
                                group_key=group.key,
                            )
                        )
                continue
            solved_input = group.category == "input" and group.tool_family == family
            solved_edit = (
                group.failure_family == "edit_match"
                and family == "edit"
                and related
                and evidence.file_changed
            )
            if solved_input or solved_edit:
                group.resolved_by_call_id = call.id
                emitted.append(
                    RecoveryEventV1(
                        kind="issue_resolved",
                        call_id=call.id,
                        group_key=group.key,
                        diagnostic_ref=group.last_diagnostic_ref,
                    )
                )
    next_state.events.extend(emitted)
    return next_state, emitted


@dataclass(frozen=True)
class ResultDecision:
    failures: int
    repeated_errors: dict[str, int]
    error_kind: ErrorKind | None = None
    error: str | None = None


def observe_result(
    task: PolicyFacts, result: ToolResult, failures: int, repeated_errors: dict[str, int]
) -> ResultDecision:
    errors = dict(repeated_errors)
    failures += 1
    fingerprint = json.dumps(
        {"tool": result.tool_name, "kind": result.error_kind, "output": result.output[:1_000]},
        sort_keys=True,
    )
    if task.execution.tool_contract_version != "recovery_v1":
        errors[fingerprint] = errors.get(fingerprint, 0) + 1
        if (
            task.execution.legacy_limits_enforced
            and errors[fingerprint] >= task.budget.max_repeated_errors
        ):
            return ResultDecision(
                failures,
                errors,
                ErrorKind.NO_PROGRESS,
                f"the same tool error repeated {errors[fingerprint]} times",
            )
    if task.execution.legacy_limits_enforced and failures > task.budget.max_tool_failures:
        return ResultDecision(
            failures,
            errors,
            ErrorKind.BUDGET_EXCEEDED,
            f"tool failure budget exceeded ({task.budget.max_tool_failures})",
        )
    return ResultDecision(failures, errors)
