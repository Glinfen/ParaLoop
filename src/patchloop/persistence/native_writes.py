"""Install sealed command outputs and publish their ownership with the successful tool receipt."""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import uuid4

import patchloop.persistence.edit_sizes as edit_sizes
import patchloop.persistence.guards as guards
import patchloop.persistence.rows as rows
from patchloop.domain import Task, ToolCall, ToolResult
from patchloop.execution.models import Effect, EffectStatus
from patchloop.execution.ownership import workspace_id_for
from patchloop.execution.policy import ResourceKind
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import LeaseGuard, WorkspaceLeaseGuard
from patchloop.workspace.git import GitAdapter
from patchloop.workspace.models import (
    ChangeRecord,
    FileState,
    OwnershipKind,
    WorkspaceBaseline,
    WorkspaceHandle,
)
from patchloop.workspace.native_commands import (
    NativeCapture,
    NativeFile,
    native_reduction,
    private_root,
    save_json,
    selection_path,
    state_text,
)
from patchloop.workspace.native_submodules import below_module
from patchloop.workspace.ownership import (
    NativeInputConflict,
    WorkspaceConflict,
    file_state,
    safe_path,
)
from patchloop.workspace.store import save_change_tx


class NativeRecoveryStore(Protocol):
    path: Path

    def get_effect(self, effect_id: str) -> Effect: ...

    def commit_effect(
        self,
        effect: Effect,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
        call: ToolCall,
        result: ToolResult,
        result_ref: str | None,
        observation_ref: str | None,
        history_capture: tuple[str, bool, int] | None,
    ) -> Effect: ...


def _publish_new_file(source: Path, target: Path) -> None:
    """Publish only if the destination is still absent."""
    if os.name == "nt":
        os.rename(source, target)  # Windows rename refuses an existing destination.
    else:
        os.link(source, target, follow_symlinks=False)


def _install(root: Path, change: NativeFile, staging: Path) -> None:
    target = safe_path(root, change.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    prior = staging / "before"
    if change.before is not None:
        if not os.path.lexists(prior):
            if file_state(target).digest != change.before:
                raise WorkspaceConflict(f"native write input changed: {change.path}")
            # Capture the actual directory entry at the instant of replacement. A
            # check followed by os.replace(new, target) could overwrite an intervening edit.
            os.replace(target, prior)
        if file_state(prior).digest != change.before:
            if not os.path.lexists(target):
                _publish_new_file(prior, target)
                prior.unlink(missing_ok=True)
            raise WorkspaceConflict(f"external edit during native installation: {change.path}")
    if os.path.lexists(target):
        raise WorkspaceConflict(f"external file appeared during native installation: {change.path}")
    if change.after.kind == "missing":
        return
    temporary = staging / (uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as out:
            out.write(base64.b64decode(change.after.content_base64 or "", validate=True))
            out.flush()
            os.fsync(out.fileno())
        if change.after.mode is None or change.after.mode & ~0o777:
            raise WorkspaceConflict("invalid native file mode")
        temporary.chmod(change.after.mode)
        if file_state(temporary).digest != change.after.digest:
            raise WorkspaceConflict("sealed native bytes do not match their digest")
        _publish_new_file(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def install_selected(
    resources: StoreResources,
    db: sqlite3.Connection,
    guard: LeaseGuard,
    task: Task,
    effect: Effect,
    call: ToolCall,
    result: ToolResult,
    result_ref: str | None,
    observation_ref: str | None,
    history_capture: tuple[str, bool, int] | None,
) -> dict[str, object] | None:
    if effect.tool_name not in {"run_command", "accept_command_changes"} or not result.success:
        return None
    root = private_root(resources.path, task.id)
    selection = selection_path(root, effect.id)
    if not selection.is_file():
        return None
    choice = json.loads(selection.read_bytes())
    source = NativeCapture.model_validate_json(
        (root / "captures" / f"{int(choice['call'])}.json").read_bytes()
    )
    row = db.execute(
        "SELECT w.payload_json,w.baseline_json FROM workspaces w "
        "JOIN project_tasks j ON j.session_id=w.session_id "
        "WHERE w.id=? AND w.session_id=? AND 'project-dev-'||j.id=?",
        (source.workspace, task.session_id, task.id),
    ).fetchone()
    if row is None:
        raise WorkspaceConflict("native capture belongs to another worker")
    handle = WorkspaceHandle.model_validate_json(row[0])
    if (
        source.task != task.id
        or not handle.managed_worktree
        or handle.base_revision != source.base
        or handle.status != "open"
        or handle.effective_root.resolve() != Path(task.repository).resolve()
        or task.execution.command_execution_policy != "sandboxed_argv_v1"
        or "write" not in task.execution.allowed_permissions
    ):
        raise WorkspaceConflict("native capture no longer matches the managed worker")
    lease_row = db.execute(
        "SELECT * FROM workspace_leases WHERE workspace_id=?",
        (workspace_id_for(handle.effective_root),),
    ).fetchone()
    if lease_row is None:
        raise WorkspaceConflict("native write has no workspace lease")
    lease = rows.workspace_lease_from_row(lease_row)
    guards.assert_workspace_guard(
        resources,
        db,
        WorkspaceLeaseGuard(
            workspace_id=lease.workspace_id,
            execution_id=guard.execution_id,
            owner_id=guard.owner_id,
            generation=lease.generation,
            token=lease.lease_token,
        ),
        now=datetime.now(UTC),
    )
    original = rows.require_effect(resources, db, source.effect)
    ordinal = db.execute(
        "SELECT sequence FROM task_tool_sequences WHERE task_id=? AND call_id=?",
        (task.id, original.provider_call_id),
    ).fetchone()
    command = db.execute(
        "SELECT 1 FROM managed_commands c JOIN executions x ON x.id=c.execution_id "
        "WHERE c.id=? AND x.id=? AND x.task_id=? AND c.status='exited' AND c.backend='docker' "
        "AND json_extract(c.payload_json,'$.purpose')='workload'",
        (source.command, source.execution, task.id),
    ).fetchone()
    if (
        not command
        or not ordinal
        or source.call != ordinal[0]
        or original.task_id != task.id
        or original.tool_name != "run_command"
        or not effect.action_descriptor
    ):
        raise WorkspaceConflict("unverified native command receipt")
    numbers = choice["files"]
    if (
        not numbers
        or numbers != sorted(set(numbers))
        or min(numbers) < 1
        or max(numbers) > len(source.files)
    ):
        raise WorkspaceConflict("invalid native file selection")
    files = [source.files[n - 1] for n in numbers]
    if handle.worktree_git_dir is None:
        raise WorkspaceConflict("native write lost its trusted index")
    _, modules = GitAdapter().command_index(handle.effective_root, handle.worktree_git_dir)
    for f in files:
        if below_module(f.path, modules):
            raise WorkspaceConflict(f"submodule_read_only: {f.path}")
    if effect.tool_name == "run_command":
        allowed = set(effect.action_descriptor.native_write_paths)
        if source.effect != effect.id or len(files) != len(source.files):
            raise WorkspaceConflict("automatic write differs from its originating command")
    else:
        allowed = {
            r.value for r in effect.action_descriptor.resources if r.kind is ResourceKind.PATH
        }
        if (
            original.status != EffectStatus.SUCCEEDED
            or call.arguments.get("source_call") != source.call
            or not set(numbers) <= set(call.arguments.get("path_numbers", []))
        ):
            raise WorkspaceConflict("acceptance does not match its source command")
    if not {os.path.normcase(f.path) for f in files} <= {
        os.path.normcase(path) for path in allowed
    }:
        raise WorkspaceConflict("native write exceeds approved paths")

    journal = root / "install.json"
    staging = root / "staging"
    saved = json.loads(journal.read_bytes()) if journal.exists() else None
    started = saved["started"] if saved is not None else -1
    done = saved["done"] if saved is not None else 0
    conflict = NativeInputConflict if saved is None else WorkspaceConflict
    if saved is not None and (saved["effect"] != effect.id or saved["choice"] != choice):
        raise WorkspaceConflict("a different native file installation is unsettled")
    baseline = WorkspaceBaseline.model_validate_json(row[1])
    user_paths = {s.path for s in baseline.status.paths}
    records = []
    sizes = []
    reviews = []
    for index, f in enumerate(files):
        prior = db.execute(
            "SELECT payload_json FROM workspace_changes WHERE workspace_id=? AND path=?",
            (handle.id, f.path),
        ).fetchone()
        previous = ChangeRecord.model_validate_json(prior[0]) if prior else None
        initial = baseline.files.get(f.path, FileState())
        expected = previous.agent_expected_digest if previous else initial.digest
        if (
            expected != f.before
            or f.path in user_paths
            or (
                previous
                and (previous.ownership is not OwnershipKind.AGENT or not previous.effect_ids)
            )
        ):
            raise conflict(f"native file ownership changed: {f.path}")
        current_state = file_state(safe_path(handle.effective_root, f.path))
        current = current_state.digest
        if index < done and current != f.after.digest:
            raise WorkspaceConflict(f"previously installed native file changed: {f.path}")
        displaced = (
            index == started
            and current is None
            and f.before is not None
            and file_state(staging / str(index) / "before").digest == f.before
        )
        if (
            current != f.before
            and not displaced
            and not (index <= started and current == f.after.digest)
        ):
            raise conflict(f"external change blocks native installation: {f.path}")
        before = current_state
        if f.before is not None and current != f.before:
            before = file_state(staging / str(index) / "before")
            if before.digest != f.before:
                raise WorkspaceConflict(f"unconfirmed native input: {f.path}")
        if f.before is not None and before.kind == "text":
            reference = edit_sizes.reference(db, task.id, f.path)
            original = state_text(initial)
            if reference is None and original is not None:
                reference = len(original.splitlines())
            review = native_reduction(f, before, reference)
            if review is not None:
                reviews.append(review)
            sizes.append(
                (
                    f.path,
                    reference
                    if reference is not None
                    else len((state_text(before) or "").splitlines()),
                    review,
                )
            )
        records.append(
            ChangeRecord(
                workspace_id=handle.id,
                path=f.path,
                baseline=initial,
                current_digest=f.after.digest,
                agent_expected_digest=f.after.digest,
                ownership=OwnershipKind.AGENT,
                effect_ids=[*(previous.effect_ids if previous else []), effect.id],
                reason="verified managed command output",
            )
        )
    if tuple(reviews) != effect.action_descriptor.large_deletions or (
        reviews and not effect.consumed_exact_approval
    ):
        raise conflict("large deletion requires exact approval of the entire selection")
    if saved is None:
        saved = {
            "effect": effect.id,
            "choice": choice,
            "started": -1,
            "done": 0,
            "call": call.model_dump(mode="json"),
            "result": result.model_dump(mode="json"),
            "result_ref": result_ref,
            "observation_ref": observation_ref,
            "history_capture": (
                [resources.redactor.redact_text(history_capture[0]), *history_capture[1:]]
                if history_capture
                else None
            ),
        }
        save_json(journal, saved)
    for index, f in enumerate(files):
        if index < done:
            continue
        installed = (
            index == started
            and file_state(safe_path(handle.effective_root, f.path)).digest == f.after.digest
        )
        if not installed:
            saved["started"] = index
            save_json(journal, saved)
            _install(handle.effective_root, f, staging / str(index))
        saved["done"] = index + 1
        save_json(journal, saved)
    for index, (f, record) in enumerate(zip(files, records, strict=True)):
        if f.before is not None and file_state(staging / str(index) / "before").digest != f.before:
            raise WorkspaceConflict(f"displaced native input changed: {f.path}")
        if file_state(safe_path(handle.effective_root, f.path)).digest != f.after.digest:
            raise WorkspaceConflict(f"file changed after native installation: {f.path}")
        save_change_tx(db, record)
    for path, original_lines, review in sizes:
        edit_sizes.record(db, task.id, path, original_lines, review.after_lines if review else None)
    return {
        "source_effect": source.effect,
        "source_call": source.call,
        "command_id": source.command,
        "execution_id": source.execution,
        "image": source.image,
        "workspace_id": handle.id,
        "files": [{"path": f.path, "before": f.before, "after": f.after.digest} for f in files],
    }


def clear_installed(database: Path, effect: Effect) -> None:
    journal = private_root(database, effect.task_id) / "install.json"
    if journal.is_file() and json.loads(journal.read_bytes())["effect"] == effect.id:
        staging = journal.parent / "staging"
        if staging.is_dir() and not staging.is_symlink() and not staging.is_junction():
            shutil.rmtree(staging)
        journal.unlink()


def recover_install(store: NativeRecoveryStore, task: str, guard: LeaseGuard) -> None:
    journal = private_root(store.path, task) / "install.json"
    if not journal.is_file():
        return
    saved = json.loads(journal.read_bytes())
    effect = store.get_effect(saved["effect"])
    if effect.task_id != task:
        raise WorkspaceConflict("foreign native installation journal")
    if effect.status == EffectStatus.EXECUTING:
        captured = saved.get("history_capture")
        store.commit_effect(
            effect.model_copy(update={"status": EffectStatus.SUCCEEDED}),
            expected_version=effect.version,
            lease_guard=guard,
            call=ToolCall.model_validate(saved["call"]),
            result=ToolResult.model_validate(saved["result"]),
            result_ref=saved["result_ref"],
            observation_ref=saved["observation_ref"],
            history_capture=(captured[0], captured[1], captured[2]) if captured else None,
        )
    elif effect.status != EffectStatus.SUCCEEDED or not effect.reconciliation_evidence.get(
        "native_writes"
    ):
        raise WorkspaceConflict("native installation outcome requires reconciliation")
    clear_installed(store.path, effect)
