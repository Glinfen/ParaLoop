"""Repository-scoped atomic write tools."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from pydantic import BaseModel, Field

from patchloop.domain import EditMatchDetails, FileFailureDetails, ToolFailureV1
from patchloop.tools.base import PermissionLevel, Tool, ToolContext, ToolInputModel
from patchloop.tools.contracts import ToolContractError

_UNSET_FILE_CONTENT = object()

if TYPE_CHECKING:
    from patchloop.execution.models import FileEffectPrecondition
    from patchloop.execution.policy import ActionDescriptor


def _file_error(code: str, raw_path: str, context: ToolContext) -> ToolContractError:
    resource = context.resolve_path(raw_path, must_exist=False).relative_to(context.repository)
    return ToolContractError(
        ToolFailureV1(
            code=code,
            phase="precondition",
            category="precondition",
            message=f"{code.replace('_', ' ')}: {raw_path}",
            resource_key=resource.as_posix(),
            backend_invoked=False,
            details=FileFailureDetails(path=resource.as_posix()),
        )
    )


def _match_error(
    *,
    path: Path,
    original: str,
    baseline: str | None,
    projected: str,
    old_text: str,
    expected: int,
    actual: int,
    edit_index: int,
    context: ToolContext,
) -> ToolContractError:
    relative = path.relative_to(context.repository).as_posix()
    code = "edit_match_missing" if actual == 0 else "edit_match_ambiguous"
    can_disclose = context.diagnostic_read_allowed
    offsets: list[int] = []
    if can_disclose:
        start = 0
        for _ in range(min(actual, 3)):
            at = projected.find(old_text, start)
            if at < 0:
                break
            offsets.append(projected.count("\n", 0, at) + 1)
            start = at + len(old_text)
    details = EditMatchDetails(
        path=relative,
        file_sha256=(
            None if baseline is None else hashlib.sha256(baseline.encode("utf-8")).hexdigest()
        ),
        projected_sha256=hashlib.sha256(projected.encode("utf-8")).hexdigest(),
        expected_occurrences=expected,
        actual_occurrences=actual,
        edit_index=edit_index,
        coordinate_space=(
            "original"
            if baseline is not None and projected == baseline
            else "projected_after_edits"
        ),
        positions=offsets,
        excerpt=old_text[:160] if can_disclose and actual == 0 else "",
    )
    return ToolContractError(
        ToolFailureV1(
            code=code,
            phase="precondition",
            category="precondition",
            message=f"edit {edit_index}: expected {expected} occurrences, found {actual}",
            resource_key=relative,
            backend_invoked=False,
            details=details,
        )
    )


def supports_file_mutation_preview(tool_name: str) -> bool:
    """Return whether a WRITE tool has a deterministic repository-file preview."""

    return tool_name in {
        CreateFileTool.name,
        WriteFileTool.name,
        ReplaceTextTool.name,
        ApplyPatchTool.name,
        RestoreFileTool.name,
        "apply_shared_work",
    }


def _atomic_write(path: Path, content: str, *, exact_utf8: bool = False) -> None:
    temporary = path.with_name(f".{path.name}.patchloop-{uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8", newline="" if exact_utf8 else None)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_with_ownership(
    context: ToolContext,
    path: Path,
    content: str,
    *,
    changed: bool = True,
    original_content: str | None = None,
) -> None:
    from patchloop.workspace.ownership import file_state, safe_path

    if context.review_interface_write is not None and content != original_content:
        context.review_interface_write(
            path.relative_to(context.repository).as_posix(),
            original_content,
            content,
            context.call_id or context.effect_id or "unknown",
        )
    ledger = context.ledger
    if ledger is None:
        _atomic_write(
            path, content, exact_utf8=context.post_edit_diagnostics == "python_compile_v1"
        )
    else:
        ledger.assert_owned()
        safe_path(context.repository, path.relative_to(context.repository).as_posix())
        before = file_state(path)
        _atomic_write(
            path, content, exact_utf8=context.post_edit_diagnostics == "python_compile_v1"
        )
        ledger.record_effect(context.effect_id or uuid4().hex, path, before, file_state(path))
    if context.edit_recovery_policy == "last_edit_v1":
        from patchloop.tools.edit_observation import observe_edit

        context.diagnostics["edit_observation"] = observe_edit(
            context.call_id or "unknown",
            path.relative_to(context.repository).as_posix(),
            original_content,
            content,
        ).model_dump(mode="json")
    if context.post_edit_diagnostics == "python_compile_v1":
        from patchloop.tools.syntax import check_python_edit

        context.post_edit_diagnostic = check_python_edit(
            context.call_id or "unknown",
            path.relative_to(context.repository).as_posix(),
            content,
            changed=changed,
        )


@dataclass(frozen=True)
class FileMutationPreview:
    path: Path
    relative_path: str
    original_content: str | None
    target_content: str


def preview_file_mutation(
    tool_name: str,
    arguments: BaseModel | dict[str, object],
    context: ToolContext,
    *,
    current_content: str | object | None = _UNSET_FILE_CONTENT,
    baseline_content: str | object | None = _UNSET_FILE_CONTENT,
) -> FileMutationPreview:
    """Validate a file mutation and calculate its result without writing it."""

    if tool_name == "apply_shared_work":
        request = SharedWorkInput.model_validate(arguments)
        if context.shared_work_target is None:
            raise ValueError("shared work is unavailable for this task")
        from patchloop.workspace.ownership import WorkspaceConflict, safe_path

        try:
            path = safe_path(context.repository, request.path)
        except WorkspaceConflict as exc:
            raise ValueError(str(exc)) from exc
        if not path.parent.is_dir() or (path.exists() and not path.is_file()):
            raise ValueError("shared work requires a regular file or an existing parent directory")
        original = (
            (path.read_text(encoding="utf-8") if path.exists() else None)
            if current_content is _UNSET_FILE_CONTENT
            else cast(str | None, current_content)
        )
        target = context.shared_work_target(request.peer, request.artifact, request.path, original)
    elif tool_name == RestoreFileTool.name:
        request = RestoreFileInput.model_validate(arguments)
        source = restore_source(request, context)
        path = context.resolve_path(request.path)
        original = (
            path.read_text(encoding="utf-8")
            if current_content is _UNSET_FILE_CONTENT
            else cast(str | None, current_content)
        )
        from patchloop.tools.edit_observation import content_sha256

        if original is None or content_sha256(original) != source.target_sha256:
            raise _restore_error("restore_conflict", request.path)
        assert source.original_content is not None
        target = source.original_content
    elif tool_name == CreateFileTool.name:
        create_request = CreateFileInput.model_validate(arguments)
        path = context.resolve_path(create_request.path, must_exist=False)
        exists = (
            path.exists() if current_content is _UNSET_FILE_CONTENT else current_content is not None
        )
        if exists:
            if context.structured_failures:
                raise _file_error("file_exists", create_request.path, context)
            raise ValueError(f"file already exists: {create_request.path}")
        if not path.parent.is_dir():
            if context.structured_failures:
                raise _file_error("file_not_found", create_request.path, context)
            raise ValueError(f"parent directory does not exist: {create_request.path}")
        original = None
        target = create_request.content
    elif tool_name == WriteFileTool.name:
        write_request = WriteFileInput.model_validate(arguments)
        path = context.resolve_path(
            write_request.path,
            must_exist=current_content is _UNSET_FILE_CONTENT and not context.structured_failures,
        )
        if current_content is _UNSET_FILE_CONTENT:
            if not path.is_file():
                if context.structured_failures:
                    raise _file_error(
                        "file_not_found" if not path.exists() else "not_a_file",
                        write_request.path,
                        context,
                    )
                raise ValueError(f"not a file: {write_request.path}")
            original = path.read_text(encoding="utf-8")
        elif current_content is None:
            if context.structured_failures:
                raise _file_error("file_not_found", write_request.path, context)
            raise ValueError(f"not a file: {write_request.path}")
        else:
            original = cast(str, current_content)
        target = write_request.content
    elif tool_name == ReplaceTextTool.name:
        replace_request = ReplaceTextInput.model_validate(arguments)
        path = context.resolve_path(
            replace_request.path,
            must_exist=current_content is _UNSET_FILE_CONTENT and not context.structured_failures,
        )
        if current_content is _UNSET_FILE_CONTENT:
            if not path.is_file():
                if context.structured_failures:
                    raise _file_error(
                        "file_not_found" if not path.exists() else "not_a_file",
                        replace_request.path,
                        context,
                    )
                raise ValueError(f"not a file: {replace_request.path}")
            original = path.read_text(encoding="utf-8")
        elif current_content is None:
            if context.structured_failures:
                raise _file_error("file_not_found", replace_request.path, context)
            raise ValueError(f"not a file: {replace_request.path}")
        else:
            original = cast(str, current_content)
        occurrences = original.count(replace_request.old_text)
        if occurrences != replace_request.expected_occurrences:
            if context.structured_failures:
                raise _match_error(
                    path=path,
                    original=original,
                    baseline=(
                        original
                        if baseline_content is _UNSET_FILE_CONTENT
                        else cast(str | None, baseline_content)
                    ),
                    projected=original,
                    old_text=replace_request.old_text,
                    expected=replace_request.expected_occurrences,
                    actual=occurrences,
                    edit_index=0,
                    context=context,
                )
            raise ValueError(
                f"expected {replace_request.expected_occurrences} occurrences, found {occurrences}"
            )
        target = original.replace(
            replace_request.old_text,
            replace_request.new_text,
            replace_request.expected_occurrences,
        )
    elif tool_name == ApplyPatchTool.name:
        patch_request = ApplyPatchInput.model_validate(arguments)
        path = context.resolve_path(
            patch_request.path,
            must_exist=current_content is _UNSET_FILE_CONTENT and not context.structured_failures,
        )
        if current_content is _UNSET_FILE_CONTENT:
            if not path.is_file():
                if context.structured_failures:
                    raise _file_error(
                        "file_not_found" if not path.exists() else "not_a_file",
                        patch_request.path,
                        context,
                    )
                raise ValueError(f"not a file: {patch_request.path}")
            original = path.read_text(encoding="utf-8")
        elif current_content is None:
            if context.structured_failures:
                raise _file_error("file_not_found", patch_request.path, context)
            raise ValueError(f"not a file: {patch_request.path}")
        else:
            original = cast(str, current_content)
        target = original
        for index, edit in enumerate(patch_request.edits):
            occurrences = target.count(edit.old_text)
            if occurrences != edit.expected_occurrences:
                if context.structured_failures:
                    raise _match_error(
                        path=path,
                        original=original,
                        baseline=(
                            original
                            if baseline_content is _UNSET_FILE_CONTENT
                            else cast(str | None, baseline_content)
                        ),
                        projected=target,
                        old_text=edit.old_text,
                        expected=edit.expected_occurrences,
                        actual=occurrences,
                        edit_index=index,
                        context=context,
                    )
                raise ValueError(
                    f"edit {index}: expected {edit.expected_occurrences} occurrences, "
                    f"found {occurrences}"
                )
            target = target.replace(edit.old_text, edit.new_text, edit.expected_occurrences)
    else:
        raise ValueError(f"not a file mutation tool: {tool_name}")
    return FileMutationPreview(
        path=path,
        relative_path=path.relative_to(context.repository).as_posix(),
        original_content=original,
        target_content=target,
    )


class SharedWorkInput(ToolInputModel):
    peer: str = Field(pattern=r"^[a-f0-9]{32}$")
    artifact: int = Field(ge=1, le=3)
    path: str = Field(min_length=1)


class ApplySharedWorkTool(Tool):
    name = "apply_shared_work"
    description = (
        "Reuse an accepted peer contribution in your own worktree. Use the peer, artifact "
        "number and exact path from its notice. Compatible local edits are preserved. "
        "A conflicting edit is refused. Verify the combined behavior."
    )
    input_model = SharedWorkInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        preview = preview_file_mutation(self.name, arguments, context)
        if preview.original_content == preview.target_content:
            return f"contribution already present in {preview.relative_path}"
        context.changes.capture_original(preview.path, preview.original_content)
        _write_with_ownership(
            context, preview.path, preview.target_content, original_content=preview.original_content
        )
        return f"applied peer contribution to {preview.relative_path}"


class CreateFileInput(ToolInputModel):
    path: str = Field(min_length=1)
    content: str


class CreateFileTool(Tool):
    name = "create_file"
    description = "Create a new UTF-8 file without overwriting an existing file."
    input_model = CreateFileInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = CreateFileInput.model_validate(arguments)
        preview = preview_file_mutation(self.name, request, context)
        context.changes.capture_original(preview.path, preview.original_content)
        _write_with_ownership(
            context,
            preview.path,
            preview.target_content,
            changed=preview.original_content != preview.target_content,
            original_content=preview.original_content,
        )
        return f"created {request.path} ({len(request.content)} characters)"


class WriteFileInput(ToolInputModel):
    path: str = Field(min_length=1)
    content: str


class WriteFileTool(Tool):
    name = "write_file"
    description = (
        "Atomically replace an existing UTF-8 file with complete content. Use this when "
        "an exact edit cannot match a redacted observation; it never creates new files."
    )
    input_model = WriteFileInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = WriteFileInput.model_validate(arguments)
        preview = preview_file_mutation(self.name, request, context)
        context.changes.capture_original(preview.path, preview.original_content)
        _write_with_ownership(
            context,
            preview.path,
            preview.target_content,
            changed=preview.original_content != preview.target_content,
            original_content=preview.original_content,
        )
        return f"wrote {request.path} ({len(request.content)} characters)"


class ReplaceTextInput(ToolInputModel):
    path: str = Field(min_length=1)
    old_text: str = Field(min_length=1)
    new_text: str
    expected_occurrences: int = Field(default=1, ge=1, le=1_000)


class ReplaceTextTool(Tool):
    name = "replace_text"
    description = "Atomically replace an exact text fragment with an occurrence-count guard."
    input_model = ReplaceTextInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = ReplaceTextInput.model_validate(arguments)
        preview = preview_file_mutation(self.name, request, context)
        if preview.original_content is None:
            raise ValueError(f"file does not exist: {request.path}")
        occurrences = preview.original_content.count(request.old_text)
        context.changes.capture_original(preview.path, preview.original_content)
        _write_with_ownership(
            context,
            preview.path,
            preview.target_content,
            changed=preview.original_content != preview.target_content,
            original_content=preview.original_content,
        )
        return f"updated {request.path} ({occurrences} replacement(s))"


class TextEditInput(ToolInputModel):
    old_text: str = Field(min_length=1)
    new_text: str
    expected_occurrences: int = Field(default=1, ge=1, le=1_000)


class ApplyPatchInput(ToolInputModel):
    path: str = Field(min_length=1)
    edits: list[TextEditInput] = Field(min_length=1, max_length=100)


class ApplyPatchTool(Tool):
    name = "apply_patch"
    description = (
        "Atomically apply multiple exact text edits to one file; if any occurrence guard "
        "fails, no edit is written."
    )
    input_model = ApplyPatchInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = ApplyPatchInput.model_validate(arguments)
        preview = preview_file_mutation(self.name, request, context)
        replacement_count = sum(edit.expected_occurrences for edit in request.edits)
        context.changes.capture_original(preview.path, preview.original_content)
        _write_with_ownership(
            context,
            preview.path,
            preview.target_content,
            changed=preview.original_content != preview.target_content,
            original_content=preview.original_content,
        )
        return (
            f"patched {request.path} ({len(request.edits)} edit(s), "
            f"{replacement_count} replacement(s))"
        )


class GetDiffInput(ToolInputModel):
    pass


class RestoreFileInput(ToolInputModel):
    path: str = Field(min_length=1)
    source_call_id: str = Field(min_length=1)


def _restore_error(code: str, path: str) -> ToolContractError:
    from patchloop.tools.contracts import file_failure

    # Do not resolve a now-unsafe path while constructing its conflict observation.
    return ToolContractError(file_failure(code, f"{code}: {path}", path, invoked=False))


def restore_source(request: RestoreFileInput, context: ToolContext) -> FileEffectPrecondition:
    """Verify a durable source and the current file, without changing either."""
    from patchloop.execution.models import EffectStatus
    from patchloop.tools.edit_observation import content_sha256
    from patchloop.workspace.ownership import WorkspaceConflict, safe_path

    if context.edit_recovery_policy != "last_edit_v1":
        raise _restore_error("unsupported_restore", request.path)
    try:
        path = safe_path(context.repository, request.path)
    except WorkspaceConflict as exc:
        raise _restore_error("restore_conflict", request.path) from exc
    relative = path.relative_to(context.repository).as_posix()
    store = context.state_store
    if store is None:
        raise _restore_error("snapshot_unavailable", request.path)
    effects = {effect.provider_call_id: effect for effect in store.list_effects(context.task_id)}
    committed = store.list_committed_tool_calls(context.task_id)
    source = effects.get(request.source_call_id)
    receipt = next(
        (result for call, result in committed if call.id == request.source_call_id), None
    )
    if (
        source is None
        or source.status != EffectStatus.SUCCEEDED
        or receipt is None
        or not receipt.success
    ):
        raise _restore_error("source_not_committed", request.path)
    if (
        source.tool_name not in {"write_file", "replace_text", "apply_patch"}
        or len(source.file_preconditions) != 1
    ):
        raise _restore_error("unsupported_restore", request.path)
    snapshot = source.file_preconditions[0]
    if snapshot.path != relative or not snapshot.existed:
        raise _restore_error("unsupported_restore", request.path)
    latest = next(
        (
            call.id
            for call, result in reversed(committed)
            if result.success
            and call.id in effects
            and any(item.path == relative for item in effects[call.id].file_preconditions)
        ),
        None,
    )
    if latest != request.source_call_id:
        raise _restore_error("restore_conflict", request.path)
    content = snapshot.original_content
    if (
        content is None
        or len(content.encode("utf-8")) > 1024 * 1024
        or content_sha256(content) != snapshot.original_sha256
    ):
        raise _restore_error("snapshot_unavailable", request.path)
    try:
        current_matches = (
            path.is_file()
            and content_sha256(path.read_text(encoding="utf-8")) == snapshot.target_sha256
        )
    except (OSError, UnicodeError):
        current_matches = False
    if not current_matches:
        raise _restore_error("restore_conflict", request.path)
    return snapshot


class RestoreFileTool(Tool):
    policy_state_optional = True
    name = "restore_file"
    description = (
        "Restore the pre-edit text of the most recent committed managed edit to one existing "
        "file. Requires its source_call_id; conflicts or unavailable snapshots are rejected. "
        "Verification must be rerun as needed."
    )
    input_model = RestoreFileInput
    permission = PermissionLevel.WRITE

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        from patchloop.execution.policy import digest

        descriptor = super().policy_descriptor(arguments, context, include_state=include_state)
        if include_state:
            source = restore_source(RestoreFileInput.model_validate(arguments), context)
            descriptor = descriptor.model_copy(
                update={
                    "resource_state_fingerprint": digest(
                        {
                            "file_state": descriptor.resource_state_fingerprint,
                            "source_call_id": RestoreFileInput.model_validate(
                                arguments
                            ).source_call_id,
                            "source_snapshot_sha256": source.original_sha256,
                        }
                    )
                }
            )
        return descriptor

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = RestoreFileInput.model_validate(arguments)
        preview = preview_file_mutation(self.name, request, context)
        context.changes.capture_original(preview.path, preview.original_content)
        _write_with_ownership(
            context,
            preview.path,
            preview.target_content,
            changed=preview.original_content != preview.target_content,
            original_content=preview.original_content,
        )
        return (
            f"restored {request.path} to text before {request.source_call_id}; "
            "verification needs recheck"
        )


class GetDiffTool(Tool):
    name = "get_diff"
    description = "Return a unified diff for files changed through this tool context."
    input_model = GetDiffInput

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        GetDiffInput.model_validate(arguments)
        return context.changes.diff() or "No changes."
