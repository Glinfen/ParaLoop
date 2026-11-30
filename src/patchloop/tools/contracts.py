"""Versioned tool input validation and stable failure construction."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from patchloop.domain import (
    ArgumentFailureDetails,
    BackendFailureDetails,
    ErrorKind,
    FileFailureDetails,
    PolicyFailureDetails,
    ToolFailureV1,
)
from patchloop.security import UnresolvedToolArgument, assert_executable_tool_arguments

ERROR_KINDS: dict[str, ErrorKind] = {
    "unknown_tool": ErrorKind.UNKNOWN_TOOL,
    "invalid_arguments": ErrorKind.INVALID_ARGUMENTS,
    "revision_conflict": ErrorKind.INVALID_ARGUMENTS,
    "unknown_todo_id": ErrorKind.INVALID_ARGUMENTS,
    "invalid_evidence_ref": ErrorKind.INVALID_ARGUMENTS,
    "empty_path": ErrorKind.INVALID_ARGUMENTS,
    "invalid_line_range": ErrorKind.INVALID_ARGUMENTS,
    "path_outside_workspace": ErrorKind.PATH_DENIED,
    "protected_resource": ErrorKind.PATH_DENIED,
    "permission_denied": ErrorKind.PERMISSION_DENIED,
    "approval_denied": ErrorKind.PERMISSION_DENIED,
    "plan_required": ErrorKind.PERMISSION_DENIED,
    "replan_required": ErrorKind.PERMISSION_DENIED,
    "file_not_found": ErrorKind.EXECUTION_ERROR,
    "not_a_file": ErrorKind.EXECUTION_ERROR,
    "file_exists": ErrorKind.EXECUTION_ERROR,
    "file_precondition_changed": ErrorKind.EXECUTION_ERROR,
    "large_deletion": ErrorKind.EXECUTION_ERROR,
    "submodule_unavailable": ErrorKind.EXECUTION_ERROR,
    "source_not_committed": ErrorKind.EXECUTION_ERROR,
    "snapshot_unavailable": ErrorKind.EXECUTION_ERROR,
    "restore_conflict": ErrorKind.EXECUTION_ERROR,
    "unsupported_restore": ErrorKind.EXECUTION_ERROR,
    "edit_match_missing": ErrorKind.EXECUTION_ERROR,
    "edit_match_ambiguous": ErrorKind.EXECUTION_ERROR,
    "timeout": ErrorKind.TIMEOUT,
    "command_failure": ErrorKind.COMMAND_FAILURE,
    "test_failure": ErrorKind.TEST_FAILURE,
    "syntax_error": ErrorKind.SYNTAX_ERROR,
    "execution_error": ErrorKind.EXECUTION_ERROR,
    "effect_outcome_unknown": ErrorKind.EXECUTION_ERROR,
}


class ToolContractError(ValueError):
    def __init__(self, failure: ToolFailureV1) -> None:
        super().__init__(failure.message)
        self.failure = failure


def argument_failure(
    code: str,
    message: str,
    *,
    field_paths: list[str] | None = None,
    issue: Literal["empty", "missing", "wrong_type", "invalid", "range"] = "invalid",
    resource_key: str = "unknown_resource",
    next_action: str | None = None,
) -> ToolFailureV1:
    return ToolFailureV1(
        code=code,
        phase="arguments",
        category="input",
        message=message[:2_000],
        field_paths=field_paths or [],
        resource_key=resource_key,
        backend_invoked=False,
        details=ArgumentFailureDetails(issue=issue, next_action=next_action),
    )


def policy_failure(
    code: str, message: str, *, resource_key: str = "unknown_resource"
) -> ToolFailureV1:
    return ToolFailureV1(
        code=code,
        phase="policy",
        category="control" if code in {"plan_required", "replan_required"} else "security",
        message=message[:2_000],
        resource_key=resource_key,
        backend_invoked=False,
        details=PolicyFailureDetails(),
    )


def backend_failure(
    code: str,
    message: str,
    *,
    invoked: bool,
    exception_type: str | None = None,
    resource_key: str = "unknown_resource",
) -> ToolFailureV1:
    return ToolFailureV1(
        code=code,
        phase="execution",
        category="backend",
        message=message[:2_000],
        resource_key=resource_key,
        backend_invoked=invoked,
        effect_certainty="unknown" if invoked else "not_started",
        details=BackendFailureDetails(exception_type=exception_type),
    )


def file_failure(
    code: str,
    message: str,
    path: str,
    *,
    invoked: bool,
    file_sha256: str | None = None,
    resource_key: str | None = None,
) -> ToolFailureV1:
    return ToolFailureV1(
        code=code,
        phase="precondition",
        category="precondition",
        message=message[:2_000],
        resource_key=resource_key or path.replace("\\", "/"),
        backend_invoked=invoked,
        effect_certainty="confirmed" if invoked else "not_started",
        details=FileFailureDetails(path=path.replace("\\", "/"), file_sha256=file_sha256),
    )


def validate_arguments(
    model: type[BaseModel],
    arguments: dict[str, Any],
    arguments_error: str | None,
    *,
    next_action: str | None = None,
) -> tuple[BaseModel | None, ToolFailureV1 | None]:
    if arguments_error is not None:
        return None, argument_failure("invalid_arguments", arguments_error, next_action=next_action)
    for name, value in arguments.items():
        if name.casefold().endswith("path") and isinstance(value, str) and not value.strip():
            return None, argument_failure(
                "empty_path",
                "Root directory: use '.', or provide a repository path.",
                field_paths=[name],
                issue="empty",
                resource_key="empty-path",
                next_action=next_action,
            )
    try:
        assert_executable_tool_arguments(arguments)
        return model.model_validate(arguments), None
    except UnresolvedToolArgument as exc:
        return None, argument_failure("invalid_arguments", str(exc), next_action=next_action)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        fields = [".".join(str(part) for part in error["loc"]) for error in errors]
        code = "invalid_arguments"
        issue: Literal["empty", "missing", "wrong_type", "invalid", "range"] = "invalid"
        if any(error["type"] == "missing" for error in errors):
            issue = "missing"
        elif any(error["type"] in {"string_type", "int_type", "bool_type"} for error in errors):
            issue = "wrong_type"
        if any("empty_path" in str(error.get("ctx", {})) for error in errors):
            code, issue = "empty_path", "empty"
        elif any("invalid_line_range" in str(error.get("ctx", {})) for error in errors):
            code, issue = "invalid_line_range", "range"
        message = (
            "Root directory: use '.', or provide a repository path."
            if code == "empty_path"
            else "end_line must be greater than or equal to start_line"
            if code == "invalid_line_range"
            else str(exc)
        )
        if next_action is not None:
            # Show actionable fields without echoing the worker's argument payload.
            message = " ".join(
                f"{field or 'arguments'}: {error['msg']}"
                for field, error in zip(fields[:4], errors[:4], strict=True)
            )
        if any(
            error["loc"] == ("max_output_chars",) and error.get("ctx", {}).get("le") == 8000
            for error in errors
        ):
            message = (
                "max_output_chars must be between 1000 and 8000. This is the first "
                "display limit; context budgets may reduce it further. Narrow the query "
                "or use read_history for a previous result instead of rerunning it."
            )
        return None, argument_failure(
            code,
            message,
            field_paths=fields,
            issue=issue,
            resource_key="empty-path" if code == "empty_path" else "unknown_resource",
            next_action=next_action,
        )
