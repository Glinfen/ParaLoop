"""Non-interactive workspace commands with durable approval retries."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import typer

from patchloop.domain import Task, TaskOutcome, TaskRuntimeCondition, TaskStatus
from patchloop.execution.approvals import ApprovalPending
from patchloop.execution.models import ControlKind, ControlStatus, EffectStatus
from patchloop.execution.ownership import ExecutionOwnershipManager, LeaseHeartbeat
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import LeaseGuard
from patchloop.security import SecretRedactor
from patchloop.workspace.models import VerificationInput, WorkspaceMode
from patchloop.workspace.service import WorkspaceService

workspace_app = typer.Typer(help="Review, verify and manage persistent Git workspaces.")


def worktree_checkout_message(revision: str) -> str:
    return f"Worktree at {revision}. Uncommitted changes stay in the source checkout."


def _settle_maintenance_cancel(store: SQLiteStore, task_id: str, guard: LeaseGuard) -> bool:
    control = store.get_pending_control(task_id)
    if control is None or control.kind != ControlKind.CANCEL:
        return False
    if any(
        e.status in {EffectStatus.UNKNOWN, EffectStatus.EXECUTING}
        for e in store.list_effects(task_id)
    ):
        return True
    if control.status == ControlStatus.REQUESTED:
        control = store.settle_control(
            control.id, status=ControlStatus.ACKNOWLEDGED, expected_version=control.version
        )
    current = store.get_task(task_id)
    if current.outcome == TaskOutcome.ACTIVE:
        current.transition(TaskStatus.CANCELLED)
        store.update_task(current, expected_version=current.version, lease_guard=guard)
    store.settle_control(
        control.id,
        status=ControlStatus.SETTLED,
        expected_version=control.version,
        cleanup_info="workspace maintenance reached a settled Git boundary",
    )
    return True


def prepare_session_workspace(
    store: SQLiteStore,
    session_id: str,
    mode: WorkspaceMode,
    base_revision: str | None,
    *,
    maintenance_id: str | None = None,
) -> None:
    """Materialize a Session's selected mode before creating its runtime task."""
    session = store.get_session(session_id)
    handles = [item for item in store.list_workspaces(session_id) if item.status != "closed"]
    if handles:
        if handles[0].mode != mode or handles[0].status != "open":
            raise ValueError("workspace mode differs or workspace requires recovery")
        if handles[0].cleanup_status != "creating" and (
            maintenance_id is None or session.active_task_id != maintenance_id
        ):
            return
    if session.active_task_id is None:
        task = store.start_task(
            session.id,
            Task(
                id=maintenance_id or "workspace-maintenance-" + uuid4().hex,
                goal="workspace maintenance",
                repository=session.workspace_ref,
            ),
            expected_version=session.version,
        )
    else:
        task = store.get_task(session.active_task_id)
        if not task.id.startswith("workspace-maintenance-") or (
            maintenance_id is not None and task.id != maintenance_id
        ):
            raise ValueError("session already has an active task")
    manager = ExecutionOwnershipManager(store)
    ownership = manager.acquire(
        session_id=session.id,
        task_id=task.id,
        owner_id="workspace-cli-" + uuid4().hex,
        repository=session.workspace_ref,
    )
    heartbeat = LeaseHeartbeat(manager, ownership)
    heartbeat.start()
    try:
        if maintenance_id and _settle_maintenance_cancel(store, task.id, ownership.lease_guard):
            return
        service = WorkspaceService(
            store, manager=manager, ownership=ownership, config_version=session.config_version
        )
        if handles and handles[0].cleanup_status != "creating":
            # A previous process settled the open effect before completing this task.
            handle = handles[0]
            if handle.active_effect_id or not handle.managed_worktree:
                raise ValueError("interrupted workspace operation requires reconciliation")
            store.get_baseline(handle.id)
            service.check_managed_identity(handle)
        else:
            service.open(
                session.id, Path(session.workspace_ref), mode=mode, base_revision=base_revision
            )
        current = store.get_task(task.id)
        if maintenance_id and _settle_maintenance_cancel(store, task.id, ownership.lease_guard):
            return
        store.update_task(
            current.model_copy(
                update={
                    "outcome": TaskOutcome.COMPLETED,
                    "status": TaskStatus.COMPLETED,
                    "runtime_condition": TaskRuntimeCondition.ENDED,
                }
            ),
            expected_version=current.version,
            lease_guard=ownership.lease_guard,
        )
    finally:
        try:
            if maintenance_id:
                _settle_maintenance_cancel(store, task.id, ownership.lease_guard)
        finally:
            heartbeat.stop()
            manager.release(ownership)


def workspace_command(
    context: typer.Context,
    identifier: Annotated[
        str | None, typer.Argument(help="Workspace ID (Session ID for open).")
    ] = None,
    repo: Annotated[Path, typer.Option("--repo")] = Path("."),
    json_output: Annotated[bool, typer.Option("--json/--human")] = True,
    mode: Annotated[WorkspaceMode | None, typer.Option("--mode")] = None,
    base_revision: Annotated[
        str | None,
        typer.Option(
            "--base-revision",
            help="Starting commit or ref for a worktree. Defaults to HEAD.",
        ),
    ] = None,
    scope: Annotated[str, typer.Option("--scope")] = "default",
    paths: Annotated[list[str] | None, typer.Option("--path")] = None,
    command: Annotated[list[str] | None, typer.Option("--arg")] = None,
    message: Annotated[str | None, typer.Option("--message")] = None,
    plan_id: Annotated[str | None, typer.Option("--plan-id")] = None,
) -> None:
    """Use --path repeatedly for selectors and --arg repeatedly for a test argument vector."""
    action = context.info_name or "status"
    manager = None
    ownership = None
    heartbeat = None
    output: dict[str, Any] = {"schema_version": "1.0", "status": "ok"}
    exit_code = 0
    try:
        store = SQLiteStore(repo.resolve() / ".patchloop" / "patchloop.db")
        if identifier is None:
            if action != "status":
                raise ValueError("workspace identifier is required")
            output["data"] = [item.model_dump(mode="json") for item in store.list_workspaces()]
        elif action == "show" or (
            action == "status" and store.get_workspace(identifier).status != "open"
        ):
            output["data"] = store.get_workspace(identifier).model_dump(mode="json")
        elif action == "close" and store.get_workspace(identifier).status == "closed":
            output["data"] = {"workspace_id": identifier, "status": "closed"}
        else:
            if action == "open":
                session = store.get_session(identifier)
                root = Path(session.workspace_ref)
                existing = [
                    item
                    for item in store.list_workspaces(session.id)
                    if item.status != "closed" and item.cleanup_status != "creating"
                ]
                if existing:
                    root = existing[0].effective_root
            else:
                handle = store.get_workspace(identifier)
                WorkspaceService(store).check_project_action(handle, action)
                session = store.get_session(handle.session_id)
                root = handle.effective_root
            if session.active_task_id is None:
                task = store.start_task(
                    session.id,
                    Task(
                        id="workspace-maintenance-" + uuid4().hex,
                        goal="workspace maintenance",
                        repository=str(root),
                    ),
                    expected_version=session.version,
                )
            else:
                task = store.get_task(session.active_task_id)
                if Path(task.repository).resolve() != root.resolve():
                    raise ValueError("active task is bound to another execution root")
                project_job = store.projects.task_for_session(session.id)
                if project_job and (
                    session.id.startswith("project-candidate-")
                    or task.id
                    in (
                        project_job.freeze_id,
                        project_job.check_open_id,
                        project_job.check_task_id,
                    )
                ):
                    raise ValueError(
                        "artifact maintenance belongs to project run. Inspect with workspace show"
                    )
            manager = ExecutionOwnershipManager(store)
            ownership = manager.acquire(
                session_id=session.id,
                task_id=task.id,
                owner_id="workspace-cli-" + uuid4().hex,
                repository=root,
            )
            heartbeat = LeaseHeartbeat(manager, ownership)
            heartbeat.start()
            service = WorkspaceService(
                store, manager=manager, ownership=ownership, config_version=session.config_version
            )
            if action == "open":
                handle = service.open(
                    session.id,
                    Path(session.workspace_ref),
                    mode=mode or WorkspaceMode(session.workspace_mode),
                    base_revision=base_revision or session.workspace_base_revision,
                )
                output["data"] = handle.model_dump(mode="json")
                if handle.managed_worktree and handle.base_revision:
                    output["message"] = worktree_checkout_message(handle.base_revision)
            elif action == "status":
                output["data"] = service.status(identifier)
            elif action == "diff":
                output["data"] = service.diff(identifier, scope)
            elif action == "accept":
                service.accept(identifier, paths or [])
                output["data"] = {"accepted": paths or []}
            elif action == "revert":
                output["data"] = service.revert(identifier, paths or [])
            elif action == "verify":
                output["data"] = service.verify(
                    identifier, VerificationInput(command=command or [])
                ).model_dump(mode="json")
            elif action == "commit":
                if plan_id is not None:
                    output["data"] = service.commit(identifier, plan_id)
                elif message is not None:
                    output["data"] = service.prepare_commit(identifier, message).model_dump(
                        mode="json"
                    )
                else:
                    raise ValueError("provide --message to prepare, or --plan-id to commit")
            elif action == "close":
                service.close(identifier)
                output["data"] = {"workspace_id": identifier, "status": "closed"}
            if task.id.startswith("workspace-maintenance-"):
                current = store.get_task(task.id)
                store.update_task(
                    current.model_copy(
                        update={
                            "outcome": TaskOutcome.COMPLETED,
                            "status": TaskStatus.COMPLETED,
                            "runtime_condition": TaskRuntimeCondition.ENDED,
                        }
                    ),
                    expected_version=current.version,
                    lease_guard=ownership.lease_guard,
                )
    except ApprovalPending as exc:
        output.update(
            status="approval_required",
            approval_id=exc.approval.id,
            next_command=f"patchloop approval --repo {repo} approve {exc.approval.id}",
        )
        if action == "open":
            effect = store.get_effect(exc.approval.effect_id)
            output["message"] = worktree_checkout_message(effect.arguments_summary["revision"])
        exit_code = 3
    except (RuntimeError, ValueError, KeyError, OSError) as exc:
        output.update(
            status="error",
            error={
                "code": getattr(exc, "code", type(exc).__name__),
                "message": SecretRedactor().redact_text(str(exc)),
            },
        )
        exit_code = 1
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        if manager is not None and ownership is not None:
            manager.release(ownership)
    typer.echo(
        json.dumps(output, ensure_ascii=False, default=str)
        if json_output
        else json.dumps(output, ensure_ascii=False, indent=2, default=str)
    )
    if exit_code:
        raise typer.Exit(exit_code)


for _name in ("open", "status", "show", "diff", "accept", "revert", "verify", "commit", "close"):
    workspace_app.command(_name)(workspace_command)
