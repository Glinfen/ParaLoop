"""Resource scope for a single run/resume, sharing existing ownership machinery.

execution/acquire/close own process locks, command callbacks and deadline.
Controls are acknowledged and settled at explicit coordinator boundaries.
Store methods own their transactions. LeaseLost and SandboxCleanupError escape;
cleanup failures persist recovery-required and protect the lease from release.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Protocol

from patchloop.domain import (
    Task,
    TaskRuntimeCondition,
)
from patchloop.execution.models import (
    ControlRequest,
    ControlStatus,
)
from patchloop.execution.ownership import (
    ExecutionOwnership,
    ExecutionOwnershipManager,
    OwnershipStore,
    bind_command_sandbox,
)
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
)
from patchloop.providers.base import (
    ControlAction,
)
from patchloop.sandbox import (
    ManagedCommandSandbox,
    SandboxCleanupError,
    create_command_sandbox,
)
from patchloop.session.models import Session
from patchloop.tools.base import PermissionLevel
from patchloop.tools.gateway import ToolGateway
from patchloop.workspace.models import WORKSPACE_IDENTITY_RECOVERY_PREFIX


class ScopeStore(OwnershipStore, Protocol):
    def prepare_task_execution(self, task: Task) -> Task: ...

    def get_task(self, task_id: str) -> Task: ...

    def get_session(self, session_id: str) -> Session: ...

    def record_execution_interruption(self, guard: LeaseGuard) -> None: ...

    def update_task(
        self,
        task: Task,
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> Task: ...

    def get_pending_control(self, task_id: str) -> ControlRequest | None: ...

    def settle_control(
        self,
        request_id: str,
        *,
        status: ControlStatus,
        expected_version: int,
        cleanup_info: str | None = None,
    ) -> ControlRequest: ...


class RuntimeExecutionScope:
    def __init__(
        self,
        gateway: ToolGateway,
        store: ScopeStore | None,
        *,
        manager: ExecutionOwnershipManager | None,
        owner_id: str,
        clock: Callable[[], float],
    ) -> None:
        self.gateway = gateway
        self.state_store = store
        self.manager = manager
        self.owner_id = owner_id
        self.clock = clock
        self.deadline_monotonic: float | None = None
        self.claimed_task_version: int | None = None
        self._ownership: ExecutionOwnership | None = None
        self._managed_sandbox: ManagedCommandSandbox | None = None

    @contextmanager
    def execution(self, task: Task) -> Iterator[Task]:
        prepared = self.acquire(task)
        cleanup_error: SandboxCleanupError | None = None
        try:
            if self.state_store is not None and self._ownership is not None:
                permissions = self.gateway.policy.allowed_permissions
                if permissions & {PermissionLevel.WRITE, PermissionLevel.EXECUTE}:
                    assert self.manager is not None
                    self.bind_workspace(prepared, self._ownership, self.manager)
            yield prepared
        except SandboxCleanupError as exc:
            cleanup_error = exc
            self.record_cleanup_failure(str(exc))
            raise
        except BaseException:
            with suppress(LeaseLost):
                self.record_interruption()
            raise
        finally:
            self.close(cleanup_error)

    def acquire(self, task: Task) -> Task:
        if self.state_store is None:
            if self.gateway.context.sandbox is None:
                self.gateway.context.sandbox = create_command_sandbox(task.execution)
            return task
        prepared = self.state_store.prepare_task_execution(task)
        manager = self.manager or ExecutionOwnershipManager(self.state_store)
        permissions = self.gateway.policy.allowed_permissions
        workspace_writer = bool(permissions & {PermissionLevel.WRITE, PermissionLevel.EXECUTE}) or (
            prepared.error or ""
        ).startswith(WORKSPACE_IDENTITY_RECOVERY_PREFIX)
        ownership = manager.acquire(
            session_id=prepared.session_id or "",
            task_id=prepared.id,
            owner_id=self.owner_id,
            repository=prepared.repository,
            expected_version=prepared.version,
            workspace_writer=workspace_writer,
        )
        self.manager = manager
        self._ownership = ownership
        try:
            self.claimed_task_version = prepared.version
            prepared = self.state_store.get_task(prepared.id)
            self.gateway.context.session_id = prepared.session_id or ""
            self.gateway.context.task_id = prepared.id
            self.gateway.context.config_version = self.state_store.get_session(
                prepared.session_id or ""
            ).config_version
            self.gateway.ownership_assertion = self.assert_tool_ownership
            if self.gateway.context.sandbox is None:
                self.gateway.context.sandbox = create_command_sandbox(prepared.execution)
            managed_sandbox = (
                self.gateway.context.sandbox
                if isinstance(self.gateway.context.sandbox, ManagedCommandSandbox)
                else None
            )
            if managed_sandbox is not None:
                bind_command_sandbox(
                    self.state_store, managed_sandbox, ownership, self.sandbox_interruption_reason
                )
            self._managed_sandbox = managed_sandbox
            return prepared
        except BaseException:
            self.close()
            raise

    def close(self, cleanup_error: SandboxCleanupError | None = None) -> None:
        if self.state_store is None:
            return
        manager = self.manager
        assert manager is not None
        managed_sandbox = self._managed_sandbox
        self.gateway.ownership_assertion = None
        if managed_sandbox is not None:
            try:
                managed_sandbox.terminate_all("runtime_exit")
            except SandboxCleanupError as exc:
                cleanup_error = exc
                self.record_cleanup_failure(str(exc))
            if cleanup_error is None:
                managed_sandbox.unbind_execution()
        if cleanup_error is None and self._ownership is not None:
            with suppress(LeaseLost):
                manager.release(self._ownership)
        if cleanup_error is not None and self._ownership is not None:
            self._ownership.close_handles()
        self._ownership = None
        if cleanup_error is not None:
            raise cleanup_error

    def bind_workspace(
        self,
        task: Task,
        ownership: ExecutionOwnership,
        manager: ExecutionOwnershipManager,
    ) -> None:
        from pathlib import Path

        from patchloop.workspace.models import WorkspaceMode
        from patchloop.workspace.service import WorkspaceService

        if not isinstance(self.state_store, SQLiteStore):
            return
        root = Path(task.repository)
        if not (root / ".git").exists() and self.state_store.projects.for_session(task.session_id):
            raise ValueError("project worktree Git identity is missing; recovery required")
        session = self.state_store.get_session(task.session_id or "")
        service = WorkspaceService(
            self.state_store,
            manager=manager,
            ownership=ownership,
            config_version=session.config_version,
        )
        handles = [
            item for item in self.state_store.list_workspaces(session.id) if item.status != "closed"
        ]
        if handles:
            handle = handles[0]
        else:
            if session.workspace_mode == "worktree":
                raise ValueError("open and approve the isolated workspace before starting the task")
            if not (root / ".git").exists():
                return
            handle = service.open(session.id, root, mode=WorkspaceMode.DIRECT, legacy_direct=True)
        self.gateway.context.workspace = handle
        try:
            self.gateway.context.ledger = service.ledger(handle.id)
        except Exception as exc:
            if self.state_store.get_workspace(handle.id).status != "recovery_required":
                raise
            from patchloop.persistence_contracts import RecoveryRequired

            reason = f"{WORKSPACE_IDENTITY_RECOVERY_PREFIX} {exc}"
            self.state_store.update_task(
                task.model_copy(
                    update={
                        "runtime_condition": TaskRuntimeCondition.RECOVERY_REQUIRED,
                        "error": reason,
                    }
                ),
                expected_version=task.version,
                lease_guard=ownership.lease_guard,
            )
            raise RecoveryRequired(task.id, reason=reason) from exc
        project = self.state_store.projects.for_session(session.id)
        self.gateway.context.native_workspace = None
        self.gateway.context.native_workspace_required = bool(
            project and task.execution.command_execution_policy == "sandboxed_argv_v1"
        )
        if project:
            if self.gateway.context.native_workspace_required:
                from patchloop.persistence.native_writes import recover_install
                from patchloop.sandbox import DockerSandbox
                from patchloop.workspace.native_commands import NativeCommandWorkspace

                sandbox = self.gateway.context.sandbox
                service.check_managed_identity(handle)
                service.project_source(project)
                service.policy_configuration(handle)
                recover_install(self.state_store, task.id, ownership.lease_guard)
                if isinstance(sandbox, DockerSandbox) and handle.managed_worktree:
                    self.gateway.context.native_workspace = NativeCommandWorkspace(
                        self.state_store,
                        self.gateway.context.ledger,
                        task.id,
                        sandbox,
                        ownership.lease_guard,
                    )

            def assert_project_tool(permission: PermissionLevel) -> None:
                self.assert_tool_ownership(permission)
                if permission in {PermissionLevel.WRITE, PermissionLevel.EXECUTE}:
                    service.check_managed_identity(handle)
                    service.project_source(project)
                    service.policy_configuration(handle)

            self.gateway.ownership_assertion = assert_project_tool
        self.gateway.context.changes.import_workspace_changes(
            self.state_store.list_changes(handle.id)
        )

    def lease_guard(self) -> LeaseGuard | None:
        return None if self._ownership is None else self._ownership.lease_guard

    def record_interruption(self) -> None:
        guard = self.lease_guard()
        if self.state_store is not None and guard is not None:
            self.state_store.record_execution_interruption(guard)

    def assert_owned(self) -> None:
        if self._ownership is not None and self.manager is not None:
            self.manager.assert_owned(self._ownership)

    def assert_tool_ownership(self, permission: PermissionLevel) -> None:
        self.assert_owned()
        if permission in {PermissionLevel.WRITE, PermissionLevel.EXECUTE} and (
            self._ownership is None or self._ownership.workspace_guard is None
        ):
            task_id = "unknown" if self._ownership is None else self._ownership.execution.task_id
            raise LeaseLost(task_id)

    def sandbox_interruption_reason(self) -> str | None:
        try:
            self.assert_owned()
        except LeaseLost:
            return "lease_lost"
        if self.state_store is None or self._ownership is None:
            return None
        control = self.state_store.get_pending_control(self._ownership.execution.task_id)
        if control is None:
            return None
        self.acknowledge_control(control)
        return control.kind.value

    def record_cleanup_failure(self, cleanup_info: str) -> None:
        if self.state_store is None or self._ownership is None:
            return
        control = self.state_store.get_pending_control(self._ownership.execution.task_id)
        if control is not None:
            self.state_store.settle_control(
                control.id,
                status=ControlStatus.CLEANUP_FAILED,
                expected_version=control.version,
                cleanup_info=cleanup_info[:256],
            )
        task = self.state_store.get_task(self._ownership.execution.task_id)
        if task.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED:
            task = task.model_copy(
                update={
                    "runtime_condition": TaskRuntimeCondition.RECOVERY_REQUIRED,
                    "error": f"physical cleanup required: {cleanup_info[:256]}",
                }
            )
            self.state_store.update_task(
                task,
                expected_version=task.version,
                lease_guard=self.lease_guard(),
            )

    def acknowledge_control(self, control: ControlRequest) -> ControlRequest:
        if self.state_store is None:
            return control
        if control.status is ControlStatus.REQUESTED:
            return self.state_store.settle_control(
                control.id,
                status=ControlStatus.ACKNOWLEDGED,
                expected_version=control.version,
            )
        return control

    def settle_control(self, control: ControlRequest) -> None:
        if self.state_store is None:
            return
        current = control
        if current.status is ControlStatus.REQUESTED:
            current = self.acknowledge_control(current)
        self.state_store.settle_control(
            current.id,
            status=ControlStatus.SETTLED,
            expected_version=current.version,
        )

    def cleanup(self, reason: str) -> None:
        sandbox = self.gateway.context.sandbox
        if isinstance(sandbox, ManagedCommandSandbox):
            sandbox.terminate_all(reason)

    def provider_control(self) -> ControlAction | None:
        try:
            self.assert_owned()
        except LeaseLost:
            return "lease_lost"
        if self.state_store is None or self._ownership is None:
            return None
        control = self.state_store.get_pending_control(self._ownership.execution.task_id)
        if control is None:
            return None
        return control.kind.value

    def pending_control(self, task: Task) -> ControlRequest | None:
        return None if self.state_store is None else self.state_store.get_pending_control(task.id)
