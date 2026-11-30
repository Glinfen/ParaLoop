"""Inspect and accept host-sealed command results by task-local ordinal."""

import base64
import difflib
import json

from pydantic import BaseModel, Field

from patchloop.execution.edit_size import LargeDeletionRequired
from patchloop.execution.policy import ActionDescriptor, PolicyAction, digest, normalize_path
from patchloop.security import RiskLevel
from patchloop.tools.base import PermissionLevel, Tool, ToolContext, ToolInputModel
from patchloop.tools.contracts import ToolContractError, file_failure
from patchloop.workspace.native_commands import NativeCapture, NativeCommandWorkspace
from patchloop.workspace.ownership import file_state, safe_path


def workspace(context: ToolContext) -> NativeCommandWorkspace:
    if context.native_workspace is None:
        raise ValueError("command changes require a managed project worktree")
    return context.native_workspace


def page(capture: NativeCapture, offset: int = 0) -> dict[str, object]:
    return {
        "source_call": capture.call,
        "file_count": len(capture.files),
        "files": [
            {"number": i, "path": f.path}
            for i, f in enumerate(capture.files[offset : offset + 25], offset + 1)
        ],
        "next_offset": offset + 25 if offset + 25 < len(capture.files) else None,
    }


class InspectChangesInput(ToolInputModel):
    source_call: int = Field(ge=1)
    offset: int = Field(default=0, ge=0)
    path_number: int | None = Field(default=None, ge=1)


class AcceptChangesInput(ToolInputModel):
    source_call: int = Field(ge=1)
    path_numbers: list[int] = Field(min_length=1)
    review_large_deletion: bool = Field(default=False, exclude_if=lambda v: not v)


def selected(capture: NativeCapture, numbers: list[int]) -> list[int]:
    picked = sorted(set(numbers))
    if len(picked) != len(numbers) or any(n < 1 or n > len(capture.files) for n in picked):
        raise ValueError("use distinct path numbers from this tool call")
    return picked


class InspectCommandChangesTool(Tool):
    name = "inspect_command_changes"
    description = "List sealed file changes for one command, or show a bounded diff by path number."
    input_model = InspectChangesInput

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        request = InspectChangesInput.model_validate(arguments)
        capture = workspace(context).load(request.source_call)
        files = capture.files[request.offset : request.offset + 25]
        if request.path_number is not None:
            number = selected(capture, [request.path_number])[0]
            files = (capture.files[number - 1],)
        descriptor = super().policy_descriptor(arguments, context, include_state=False)
        return descriptor.model_copy(
            update={
                "resources": tuple(normalize_path(f.path, context) for f in files)
                or descriptor.resources
            }
        )

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = InspectChangesInput.model_validate(arguments)
        capture = workspace(context).load(request.source_call)
        if request.path_number is None:
            return json.dumps(page(capture, request.offset))
        number = selected(capture, [request.path_number])[0]
        f = capture.files[number - 1]
        before = file_state(safe_path(context.repository, f.path))
        if before.digest != f.before:
            return f"{f.path}: current file differs from the sealed input"
        if any(s.kind not in {"text", "missing"} for s in (before, f.after)):
            return f"{f.path}: binary file changed"
        before_lines = base64.b64decode(before.content_base64 or "").decode().splitlines(True)
        after_lines = base64.b64decode(f.after.content_base64 or "").decode().splitlines(True)
        return (
            "".join(
                difflib.unified_diff(before_lines, after_lines, fromfile=f.path, tofile=f.path)
            )[:8000]
            or f"{f.path}: file mode or existence changed"
        )


class AcceptCommandChangesTool(Tool):
    name = "accept_command_changes"
    description = (
        "Apply sealed files from a successful command using source_call and path_numbers "
        "from its receipt. The command runs only once."
    )
    input_model = AcceptChangesInput
    permission = PermissionLevel.WRITE
    policy_state_optional = True

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        request = AcceptChangesInput.model_validate(arguments)
        capture = workspace(context).load(request.source_call)
        numbers = selected(capture, request.path_numbers)
        files = [capture.files[n - 1] for n in numbers]
        reviews = ()
        if include_state and request.review_large_deletion:
            reviews = workspace(context).large_deletions(capture, numbers)
            if not reviews:
                raise ValueError(
                    "large-deletion candidate changed; inspect the sealed changes again"
                )
        return ActionDescriptor(
            action=PolicyAction.EDIT,
            tool_name=self.name,
            workspace_ref=str(context.repository),
            session_id=context.session_id,
            resources=tuple(normalize_path(f.path, context) for f in files),
            arguments_fingerprint=digest(request.model_dump(mode="json")),
            resource_state_fingerprint=digest([(f.path, f.before, f.after.digest) for f in files]),
            side_effect=True,
            large_deletions=reviews,
            risk=RiskLevel.MEDIUM,
        )

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = AcceptChangesInput.model_validate(arguments)
        native = workspace(context)
        capture = native.load(request.source_call)
        if not context.effect_id:
            raise ValueError("accepting changes requires a claimed effect")
        numbers = selected(capture, request.path_numbers)
        try:
            native.select(context.effect_id, capture, numbers)
        except LargeDeletionRequired as exc:
            raise ToolContractError(
                file_failure("large_deletion", str(exc), exc.path, invoked=False)
            ) from exc
        return json.dumps(
            {"accepted": [capture.files[n - 1].path for n in numbers], "source_call": capture.call}
        )
