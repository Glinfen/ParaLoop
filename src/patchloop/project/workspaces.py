"""Run project maintenance under a workspace writer and the frozen execution environment."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from patchloop.domain import Task, TaskOutcome, TaskRuntimeCondition, TaskStatus
from patchloop.execution.models import EffectStatus
from patchloop.execution.ownership import ExecutionOwnershipManager, LeaseHeartbeat
from patchloop.persistence import SQLiteStore
from patchloop.project.models import Project
from patchloop.sandbox import ManagedCommandIdentity, create_command_sandbox
from patchloop.session.service import SessionService
from patchloop.storage import TaskNotFoundError
from patchloop.workspace.cli import _settle_maintenance_cancel
from patchloop.workspace.models import WorkspaceHandle
from patchloop.workspace.ownership import WorkspaceConflict, is_run_output
from patchloop.workspace.service import WorkspaceService


@contextmanager
def maintenance_workspace(
    store: SQLiteStore, project: Project, task: Task, *, artifact_checks: bool = False
) -> Iterator[WorkspaceService]:
    if task.session_id is None or task.execution != project.execution:
        raise WorkspaceConflict("maintenance task has a different execution binding")
    sandbox = create_command_sandbox(
        task.execution, temp_directory=store.path.parent / "tmp" / task.id
    )
    manager = ExecutionOwnershipManager(store)
    owner = manager.acquire(
        session_id=task.session_id,
        task_id=task.id,
        owner_id="project-maintenance-" + uuid4().hex,
        repository=task.repository,
    )
    heartbeat = LeaseHeartbeat(manager, owner)
    heartbeat.start()

    def interruption() -> str | None:
        if heartbeat.failure is not None:
            return "lease_lost"
        control = store.get_pending_control(task.id)
        return control.kind.value if control else None

    def command_started(command: ManagedCommandIdentity) -> None:
        store.register_managed_command(command, lease_guard=owner.lease_guard)

    def command_finished(command: ManagedCommandIdentity) -> None:
        store.finish_managed_command(command)

    try:
        sandbox.bind_execution(
            owner.execution.id,
            command_started=command_started,
            command_finished=command_finished,
            interruption_probe=interruption,
        )
        if interruption():
            raise WorkspaceConflict("project maintenance was interrupted")
        yield WorkspaceService(
            store,
            manager=manager,
            ownership=owner,
            sandbox=sandbox,
            config_version=project.config_digest,
            artifact_checks=artifact_checks,
        )
    finally:
        heartbeat.stop()
        try:
            sandbox.terminate_all("project_verification_exit")
            _settle_maintenance_cancel(store, task.id, owner.lease_guard)
        finally:
            sandbox.unbind_execution()
            manager.release(owner)


def complete_maintenance(workspace: WorkspaceService, task: Task) -> None:
    owner = workspace.ownership
    if owner is None or workspace.store.get_pending_control(task.id):
        raise WorkspaceConflict("project maintenance was interrupted")
    current = workspace.store.get_task(task.id)
    workspace.store.update_task(
        current.model_copy(
            update={
                "status": TaskStatus.COMPLETED,
                "outcome": TaskOutcome.COMPLETED,
                "runtime_condition": TaskRuntimeCondition.ENDED,
            }
        ),
        expected_version=current.version,
        lease_guard=owner.lease_guard,
    )


def maintenance_task(
    store: SQLiteStore, project: Project, handle: WorkspaceHandle, task_id: str, goal: str
) -> Task:
    if not handle.managed_worktree or handle.status != "open":
        raise WorkspaceConflict("interrupted workspace operation requires reconciliation")
    try:
        task = store.get_task(task_id)
    except TaskNotFoundError:
        active = store.get_session(handle.session_id).active_task_id
        if active is not None:
            raise WorkspaceConflict(
                f"project workspace has another active task: {active}"
            ) from None
        task = SessionService(store).start_task(
            handle.session_id,
            goal,
            task_id=task_id,
            execution=project.execution,
        )
    if task.session_id != handle.session_id or Path(task.repository) != handle.effective_root:
        raise WorkspaceConflict("project maintenance task has a different execution root")
    if task.status in (TaskStatus.CANCELLED, TaskStatus.FAILED):
        raise WorkspaceConflict(f"project maintenance task is {task.status.value}")
    return task


def settled_workspace(
    workspace: WorkspaceService, handle: WorkspaceHandle, task: Task
) -> WorkspaceHandle:
    # The action may be settled in SQLite before the workspace marker is cleared.
    store = workspace.store
    handle = store.get_workspace(handle.id)
    if handle.active_effect_id:
        effect = store.get_effect(handle.active_effect_id)
        if (
            effect.status != EffectStatus.SUCCEEDED
            or effect.result_ref != handle.id
            or effect.task_id != task.id
            or effect.tool_name
            not in {
                "workspace.verify",
                "workspace.commit",
                "workspace.pin_project_input",
                "workspace.publish_project",
            }
        ):
            raise WorkspaceConflict("unsettled workspace effect requires reconciliation")
        workspace.check_managed_identity(handle)
        if workspace.ownership is None:
            raise WorkspaceConflict("workspace writer lease required")
        workspace.manager.assert_owned(workspace.ownership)
        handle.active_effect_id = None
        handle = store.update_workspace(handle)
    return handle


def check_clean(workspace: WorkspaceService, handle: WorkspaceHandle, revision: str) -> None:
    workspace.check_managed_identity(handle)
    if handle.base_revision != revision or handle.active_effect_id or handle.status != "open":
        raise WorkspaceConflict("project workspace has a different revision or an unsettled effect")
    for entry in workspace.git.status(handle.effective_root).paths:
        if entry.path.split("/")[0] != ".patchloop" and not (
            entry.untracked and is_run_output(entry.path)
        ):
            raise WorkspaceConflict(f"project workspace has an unexpected change: {entry.path}")
