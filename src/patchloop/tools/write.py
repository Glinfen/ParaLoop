"""Repository-scoped atomic write tools."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import BaseModel, Field

from patchloop.domain import EditMatchDetails, FileFailureDetails, ToolFailureV1
from patchloop.tools.base import PermissionLevel, Tool, ToolContext, ToolInputModel
from patchloop.tools.contracts import ToolContractError

if TYPE_CHECKING:
    from patchloop.execution.edit_size import LargeDeletion
    from patchloop.execution.models import FileEffectPrecondition
    from patchloop.execution.policy import ActionDescriptor


_LINE_ENDING = re.compile(r"\r\n|[\r\n]")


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
    original_hash = hashlib.sha256(original.encode("utf-8")).hexdigest()
    details = EditMatchDetails(
        path=relative,
        file_sha256=original_hash,
        projected_sha256=(
            original_hash
            if projected == original
            else hashlib.sha256(projected.encode()).hexdigest()
        ),
        expected_occurrences=expected,
        actual_occurrences=actual,
        edit_index=edit_index,
        coordinate_space="original" if projected == original else "projected_after_edits",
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


def _atomic_write(path: Path, content: str, *, expected_sha256: str | None = None) -> None:
    temporary = path.with_name(f".{path.name}.patchloop-{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(content.encode("utf-8"))
        if (
            expected_sha256 is not None
            and hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha256
        ):
            raise ValueError("file changed after large-deletion review; original retained")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _large_deletion(
    context: ToolContext, path: Path, before: str | None, after: str
) -> LargeDeletion | None:
    from patchloop.execution.edit_size import LargeDeletion

    relative = path.relative_to(context.repository).as_posix()
    reference = None
    if context.state_store is not None:
        reference = context.state_store.edit_reference_lines(context.task_id, relative)
    if reference is None:
        reference = context.changes.original_lines(path)
    return LargeDeletion.inspect(relative, before, after, reference)


def _write_with_ownership(
    context: ToolContext,
    path: Path,
    content: str,
    *,
    original_content: str | None,
    review_large_deletion: bool = False,
    verified_restore: bool = False,
) -> None:
    from patchloop.workspace.ownership import file_state, safe_path

    changed = original_content != content
    reviewed_hash = None
    if (changed or review_large_deletion) and original_content is not None and not verified_restore:
        from patchloop.execution.edit_size import removal_preview
        from patchloop.tools.contracts import file_failure

        reduction = _large_deletion(context, path, original_content, content)
        if reduction is not None:
            authorized = False
            if review_large_deletion and context.state_store is not None and context.effect_id:
                effect = context.state_store.get_effect(context.effect_id)
                authorized = bool(
                    effect.task_id == context.task_id
                    and effect.consumed_exact_approval
                    and effect.action_descriptor
                    and effect.action_descriptor.large_deletions == (reduction,)
                )
            if not authorized:
                message = (
                    f"large_deletion: {reduction.describe()}. Original retained. Use a local edit, "
                    "or request exact one-time approval with review_large_deletion=true."
                )
                if context.diagnostic_read_allowed:
                    message += "\n" + removal_preview(reduction.path, original_content, content)
                raise ToolContractError(
                    file_failure("large_deletion", message, reduction.path, invoked=False)
                )
            reviewed_hash = reduction.before_hash
        elif review_large_deletion:
            raise ValueError("large-deletion candidate changed; prepare a fresh edit")
    context.changes.capture_original(path, original_content)
    ledger = context.ledger
    if ledger is not None:
        ledger.assert_owned()
        safe_path(context.repository, path.relative_to(context.repository).as_posix())
        before = file_state(path)
    if reviewed_hash is not None:
        _atomic_write(path, content, expected_sha256=reviewed_hash)
    else:
        _atomic_write(path, content)
    if ledger is not None:
        after = file_state(path)
        if context.effect_id is not None and context.state_store is not None:
            context.workspace_change = ledger.prepare_change(context.effect_id, path, before, after)
        else:
            ledger.record_effect(context.effect_id or uuid4().hex, path, before, after)
    if context.edit_recovery_policy == "last_edit_v1":
        from patchloop.tools.edit_observation import observe_edit

        observation = observe_edit(
            context.call_id or "unknown",
            path.relative_to(context.repository).as_posix(),
            original_content,
            content,
        )
        context.diagnostics["edit_observation"] = observation.model_dump(mode="json")
        before_hash, after_hash = observation.before_sha256, observation.after_sha256
    elif context.state_store is not None or (changed and context.structured_failures):
        from patchloop.tools.edit_observation import content_sha256

        before_hash = None if original_content is None else content_sha256(original_content)
        after_hash = content_sha256(content)
    else:
        before_hash = after_hash = None
    if after_hash is not None:
        if changed and context.structured_failures:
            context.diagnostics["resource_version"] = after_hash
        if context.state_store is not None:
            from patchloop.execution.models import FileEffectPrecondition

            context.edit_snapshot = FileEffectPrecondition(
                path=path.relative_to(context.repository).as_posix(),
                existed=original_content is not None,
                original_content=original_content,
                original_sha256=before_hash,
                target_sha256=after_hash,
                byte_exact=True,
                first_edit_lines=context.changes.original_lines(path),
            )
    if context.post_edit_diagnostics == "python_compile_v1":
        from patchloop.tools.syntax import check_python_edit

        context.post_edit_diagnostic = check_python_edit(
            context.call_id or "unknown",
            path.relative_to(context.repository).as_posix(),
            content,
            changed=changed,
        )


def _read_edit_target(context: ToolContext, relative: str) -> tuple[Path, str]:
    path = context.resolve_path(relative, must_exist=not context.structured_failures)
    if not path.is_file():
        if context.structured_failures:
            raise _file_error(
                "file_not_found" if not path.exists() else "not_a_file", relative, context
            )
        raise ValueError(f"not a file: {relative}")
    return path, path.read_bytes().decode("utf-8")


def _replace_fragment(
    context: ToolContext,
    path: Path,
    original: str,
    current: str,
    edit: ReplaceTextInput | TextEditInput,
    index: int | None = None,
) -> str:
    old, new = edit.old_text, edit.new_text
    flexible = "\r" in current and "\r" not in old and ("\n" in old or "\n" in new)
    pattern = (
        re.compile(r"(?:\r\n|\r|\n)".join(map(re.escape, old.split("\n")))) if flexible else None
    )
    occurrences = sum(1 for _ in pattern.finditer(current)) if pattern else current.count(old)
    if occurrences != edit.expected_occurrences:
        if context.structured_failures:
            raise _match_error(
                path=path,
                original=original,
                projected=current,
                old_text=old,
                expected=edit.expected_occurrences,
                actual=occurrences,
                edit_index=0 if index is None else index,
                context=context,
            )
        prefix = "" if index is None else f"edit {index}: "
        raise ValueError(
            f"{prefix}expected {edit.expected_occurrences} occurrences, found {occurrences}"
        )
    if pattern is None:
        return current.replace(old, new, occurrences)

    def replace_match(match: re.Match[str]) -> str:
        if "\r" in new or "\n" not in new:
            return new
        local = _LINE_ENDING.search(match.group()) or _LINE_ENDING.search(current, match.end())
        ending = local.group() if local else _LINE_ENDING.findall(current)[-1]
        return new.replace("\n", ending)

    return pattern.sub(replace_match, current)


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
        path = context.resolve_path(request.path, must_exist=False)
        if path.exists():
            if context.structured_failures:
                raise _file_error("file_exists", request.path, context)
            raise ValueError(f"file already exists: {request.path}")
        if not path.parent.is_dir():
            if context.structured_failures:
                raise _file_error("file_not_found", request.path, context)
            raise ValueError(f"parent directory does not exist: {request.path}")
        _write_with_ownership(context, path, request.content, original_content=None)
        return f"created {request.path} ({len(request.content)} characters)"


class ReviewedEditInput(ToolInputModel):
    path: str = Field(min_length=1)
    review_large_deletion: bool = Field(
        default=False,
        exclude_if=lambda v: not v,
        description="Request one-time operator approval for an intentional large net deletion.",
    )


class ExistingFileEdit(Tool):
    policy_state_optional = True

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        descriptor = super().policy_descriptor(arguments, context, include_state=include_state)
        if (
            not include_state
            or not isinstance(arguments, ReviewedEditInput)
            or not arguments.review_large_deletion
        ):
            return descriptor
        path, original = _read_edit_target(context, arguments.path)
        target = _proposed_text(arguments, context, path, original)
        review = _large_deletion(context, path, original, target)
        if review is None:
            raise ValueError("large-deletion candidate changed; prepare a fresh edit")
        return descriptor.model_copy(update={"large_deletions": (review,)})


class WriteFileInput(ReviewedEditInput):
    content: str


class WriteFileTool(ExistingFileEdit):
    name = "write_file"
    description = (
        "Atomically replace an existing UTF-8 file with complete content. Use this when "
        "an exact edit cannot match a redacted observation; it never creates new files."
    )
    input_model = WriteFileInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = WriteFileInput.model_validate(arguments)
        path, original = _read_edit_target(context, request.path)
        _write_with_ownership(
            context,
            path,
            request.content,
            original_content=original,
            review_large_deletion=request.review_large_deletion,
        )
        return f"wrote {request.path} ({len(request.content)} characters)"


class ReplaceTextInput(ReviewedEditInput):
    old_text: str = Field(min_length=1)
    new_text: str
    expected_occurrences: int = Field(default=1, ge=1, le=1_000)


class ReplaceTextTool(ExistingFileEdit):
    name = "replace_text"
    description = "Atomically replace an exact text fragment with an occurrence-count guard."
    input_model = ReplaceTextInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = ReplaceTextInput.model_validate(arguments)
        path, original = _read_edit_target(context, request.path)
        target = _replace_fragment(context, path, original, original, request)
        _write_with_ownership(
            context,
            path,
            target,
            original_content=original,
            review_large_deletion=request.review_large_deletion,
        )
        return f"updated {request.path} ({request.expected_occurrences} replacement(s))"


class TextEditInput(ToolInputModel):
    old_text: str = Field(min_length=1)
    new_text: str
    expected_occurrences: int = Field(default=1, ge=1, le=1_000)


class ApplyPatchInput(ReviewedEditInput):
    edits: list[TextEditInput] = Field(min_length=1, max_length=100)


def _proposed_text(
    request: ReviewedEditInput, context: ToolContext, path: Path, original: str
) -> str:
    if isinstance(request, WriteFileInput):
        return request.content
    if isinstance(request, ReplaceTextInput):
        return _replace_fragment(context, path, original, original, request)
    if not isinstance(request, ApplyPatchInput):
        raise ValueError("unknown edit input")
    target = original
    for index, edit in enumerate(request.edits):
        target = _replace_fragment(context, path, original, target, edit, index)
    return target


class ApplyPatchTool(ExistingFileEdit):
    name = "apply_patch"
    description = (
        "Atomically apply multiple exact text edits to one file; if any occurrence guard "
        "fails, no edit is written."
    )
    input_model = ApplyPatchInput
    permission = PermissionLevel.WRITE

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = ApplyPatchInput.model_validate(arguments)
        path, original = _read_edit_target(context, request.path)
        target = _proposed_text(request, context, path, original)
        _write_with_ownership(
            context,
            path,
            target,
            original_content=original,
            review_large_deletion=request.review_large_deletion,
        )
        replacement_count = sum(edit.expected_occurrences for edit in request.edits)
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
    """Return the verified source snapshot for an explicit restore or a context hint."""
    _, _, snapshot = _verified_restore(request, context)
    return snapshot


def _verified_restore(
    request: RestoreFileInput, context: ToolContext
) -> tuple[Path, str, FileEffectPrecondition]:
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
    candidate = store.committed_edit_for_restore(context.task_id, request.source_call_id, relative)
    if candidate is None:
        raise _restore_error("source_not_committed", request.path)
    source, superseded = candidate
    if source.tool_name not in {"write_file", "replace_text", "apply_patch"} or (
        source.edit_snapshot is None and len(source.file_preconditions) != 1
    ):
        raise _restore_error("unsupported_restore", request.path)
    snapshot = source.edit_snapshot or source.file_preconditions[0]
    if snapshot.path != relative or not snapshot.existed:
        raise _restore_error("unsupported_restore", request.path)
    if superseded:
        raise _restore_error("restore_conflict", request.path)
    content = snapshot.original_content
    if (
        content is None
        or len(content.encode("utf-8")) > 1024 * 1024
        or content_sha256(content) != snapshot.original_sha256
    ):
        raise _restore_error("snapshot_unavailable", request.path)
    try:
        current = path.read_bytes().decode("utf-8") if path.is_file() else None
    except (OSError, UnicodeError) as exc:
        raise _restore_error("restore_conflict", request.path) from exc
    if current is None or (
        content_sha256(current) != snapshot.target_sha256
        and (
            snapshot.byte_exact
            or content_sha256(current.replace("\r\n", "\n").replace("\r", "\n"))
            != snapshot.target_sha256
        )
    ):
        raise _restore_error("restore_conflict", request.path)
    return path, current, snapshot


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
        path, current, snapshot = _verified_restore(request, context)
        assert snapshot.original_content is not None
        _write_with_ownership(
            context,
            path,
            snapshot.original_content,
            original_content=current,
            verified_restore=True,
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
