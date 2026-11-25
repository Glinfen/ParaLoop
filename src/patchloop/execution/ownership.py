"""Ordered Session, Task, and Workspace execution ownership acquisition."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from patchloop.events import (
    SessionEvent,
    journal_event_id,
    lease_owner_summary,
)
from patchloop.execution.models import Execution, WorkspaceLease
from patchloop.locking import ProcessLock, register_command_ref, session_path, workspace_path
from patchloop.persistence_contracts import (
    LeaseConflict,
    LeaseGuard,
    LeaseLost,
    RecoveryRequired,
    WorkspaceLeaseGuard,
)
from patchloop.sandbox import (
    InterruptionProbe,
    LocalProcessSandbox,
    ManagedCommandIdentity,
    ManagedCommandSandbox,
    ManagedCommandStatus,
    reconcile_managed_command,
)

DEFAULT_LEASE_TTL = timedelta(seconds=60)
DEFAULT_HEARTBEAT_INTERVAL = timedelta(seconds=20)

Clock = Callable[[], datetime]
IdFactory = Callable[[], str]
TokenFactory = Callable[[], str]


@dataclass(frozen=True)
class LeasePolicy:
    ttl: timedelta = DEFAULT_LEASE_TTL
    heartbeat_interval: timedelta = DEFAULT_HEARTBEAT_INTERVAL

    def __post_init__(self) -> None:
        if self.ttl <= timedelta(0):
            raise ValueError("lease ttl must be positive")
        if self.heartbeat_interval <= timedelta(0):
            raise ValueError("heartbeat interval must be positive")
        if self.heartbeat_interval >= self.ttl:
            raise ValueError("heartbeat interval must be shorter than lease ttl")


def canonical_workspace_path(repository: Path | str) -> Path:
    """Resolve aliases and normalize platform case for workspace identity."""

    resolved = Path(repository).resolve(strict=True)
    return Path(os.path.normcase(str(resolved)))


def workspace_id_for(repository: Path | str) -> str:
    canonical = canonical_workspace_path(repository)
    return hashlib.sha256(os.fsencode(str(canonical))).hexdigest()


class OwnershipStore(Protocol):
    def claim_execution(
        self,
        execution: Execution,
        *,
        expected_version: int | None = None,
        now: datetime | None = None,
    ) -> Execution: ...

    def renew_execution(
        self, lease_guard: LeaseGuard, *, now: datetime, lease_expires_at: datetime
    ) -> Execution: ...

    def release_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> None: ...

    def assert_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> Execution: ...

    def acquire_workspace_writer(
        self, lease: WorkspaceLease, *, lease_guard: LeaseGuard, now: datetime
    ) -> WorkspaceLease: ...

    def renew_workspace_writer(
        self,
        lease_guard: WorkspaceLeaseGuard,
        *,
        now: datetime,
        lease_expires_at: datetime,
    ) -> WorkspaceLease: ...

    def release_workspace_writer(
        self, lease_guard: WorkspaceLeaseGuard, *, now: datetime
    ) -> None: ...

    def assert_workspace_writer(
        self, lease_guard: WorkspaceLeaseGuard, *, now: datetime
    ) -> WorkspaceLease: ...

    def register_managed_command(
        self, identity: ManagedCommandIdentity, *, lease_guard: LeaseGuard
    ) -> ManagedCommandIdentity: ...

    def list_managed_commands(self, execution_id: str) -> list[ManagedCommandIdentity]: ...

    def recovery_commands_for_task(
        self, task_id: str, *, now: datetime
    ) -> list[ManagedCommandIdentity]: ...

    def recovery_commands_for_workspace(
        self, workspace_id: str, *, now: datetime
    ) -> list[ManagedCommandIdentity]: ...

    def finish_managed_command(
        self, identity: ManagedCommandIdentity
    ) -> ManagedCommandIdentity: ...

    def mark_command_recovery_required(
        self, identity: ManagedCommandIdentity, *, cleanup_info: str
    ) -> str: ...

    def append_event(
        self, event: SessionEvent, *, expected_sequence: int | None = None
    ) -> SessionEvent: ...


@dataclass(frozen=True)
class ExecutionOwnership:
    execution: Execution
    workspace_lease: WorkspaceLease | None = None
    session_lock: ProcessLock | None = None
    workspace_lock: ProcessLock | None = None

    def assert_held(self) -> None:
        if (
            self.session_lock is None
            or not self.session_lock.held
            or self.session_lock.token != self.execution.lease_token
        ):
            raise LeaseLost(self.execution.task_id)
        if self.workspace_lease is not None and (
            self.workspace_lock is None
            or not self.workspace_lock.held
            or self.workspace_lock.token != self.workspace_lease.lease_token
        ):
            raise LeaseLost(self.workspace_lease.workspace_id)

    def close_handles(self) -> None:
        if self.workspace_lock is not None:
            self.workspace_lock.close()
        if self.session_lock is not None:
            self.session_lock.close()

    @property
    def lease_guard(self) -> LeaseGuard:
        return LeaseGuard(
            execution_id=self.execution.id,
            task_id=self.execution.task_id,
            token=self.execution.lease_token,
            generation=self.execution.generation,
            owner_id=self.execution.owner_id,
        )

    @property
    def workspace_guard(self) -> WorkspaceLeaseGuard | None:
        if self.workspace_lease is None:
            return None
        return WorkspaceLeaseGuard(
            workspace_id=self.workspace_lease.workspace_id,
            execution_id=self.workspace_lease.execution_id,
            token=self.workspace_lease.lease_token,
            generation=self.workspace_lease.generation,
            owner_id=self.workspace_lease.owner_id,
        )


def bind_command_sandbox(
    store: OwnershipStore,
    sandbox: ManagedCommandSandbox,
    ownership: ExecutionOwnership,
    probe: InterruptionProbe,
) -> None:
    def started(identity: ManagedCommandIdentity) -> None:
        store.register_managed_command(identity, lease_guard=ownership.lease_guard)

    def finished(identity: ManagedCommandIdentity) -> None:
        store.finish_managed_command(identity)

    sandbox.bind_execution(
        ownership.execution.id,
        command_started=started,
        command_finished=finished,
        interruption_probe=probe,
    )
    database = getattr(store, "path", None)
    if isinstance(sandbox, LocalProcessSandbox) and database is not None:

        def reserve(command_id: str) -> Callable[[], None]:
            ownership.assert_held()
            if ownership.workspace_lease is None:
                raise LeaseLost(command_id)
            marker = register_command_ref(
                ownership.workspace_lease.workspace_id,
                database,
                ownership.execution.id,
                command_id,
            )
            return partial(marker.unlink, missing_ok=True)

        sandbox.reserve_launch = reserve


class ExecutionOwnershipManager:
    """Acquire ownership in Session -> Task -> Workspace order."""

    def __init__(
        self,
        store: OwnershipStore,
        *,
        policy: LeasePolicy | None = None,
        clock: Clock | None = None,
        id_factory: IdFactory | None = None,
        token_factory: TokenFactory | None = None,
    ) -> None:
        self.store = store
        self.policy = policy or LeasePolicy()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.id_factory = id_factory or (lambda: str(uuid4()))
        self.token_factory = token_factory or (lambda: uuid4().hex)

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("lease clock must return a timezone-aware datetime")
        return now.astimezone(UTC)

    def _token(self, *, different_from: str | None = None) -> str:
        token = self.token_factory()
        if not token or token == different_from:
            raise ValueError("lease token factory must return a new non-empty token")
        return token

    def acquire(
        self,
        *,
        session_id: str,
        task_id: str,
        owner_id: str,
        repository: Path | str,
        expected_version: int | None = None,
        workspace_writer: bool = True,
    ) -> ExecutionOwnership:
        canonical = canonical_workspace_path(repository) if workspace_writer else None
        now = self._now()
        database = getattr(self.store, "path", Path(f"in-memory-{id(self.store)}"))
        execution_token = self._token()
        session_lock = None
        workspace_lock = None
        execution = None
        workspace_id = workspace_id_for(canonical) if canonical is not None else None
        candidate = Execution(
            id=self.id_factory(),
            session_id=session_id,
            task_id=task_id,
            owner_id=owner_id,
            lease_token=execution_token,
        )
        try:
            try:
                session_lock = ProcessLock.acquire(
                    session_path(database, session_id), execution_token
                )
            except FileExistsError as exc:
                raise LeaseConflict(session_id) from exc
            if workspace_id is not None:
                try:
                    workspace_lock = ProcessLock.acquire(
                        workspace_path(workspace_id), self._token(different_from=execution_token)
                    )
                except FileExistsError as exc:
                    raise LeaseConflict(workspace_id) from exc
            self._reconcile_commands(self.store.recovery_commands_for_task(task_id, now=now))
            if workspace_id is not None:
                self._reconcile_workspace_refs(candidate, workspace_id)
                self._reconcile_commands(
                    self.store.recovery_commands_for_workspace(workspace_id, now=now)
                )
            from patchloop.persistence import SQLiteStore

            if workspace_lock is not None and isinstance(self.store, SQLiteStore):
                execution = self.store.claim_execution(
                    candidate,
                    expected_version=expected_version,
                    now=now,
                    workspace_token=workspace_lock.token,
                )
            else:
                execution = self.store.claim_execution(
                    candidate, expected_version=expected_version, now=now
                )
            workspace_lease = None
            if workspace_lock is not None and workspace_id is not None:
                workspace_lease = self.store.acquire_workspace_writer(
                    WorkspaceLease(
                        workspace_id=workspace_id,
                        repository_path=str(canonical),
                        session_id=session_id,
                        task_id=task_id,
                        execution_id=execution.id,
                        owner_id=owner_id,
                        lease_token=workspace_lock.token,
                        generation=1,
                        acquired_at=now,
                        updated_at=now,
                    ),
                    lease_guard=ExecutionOwnership(execution).lease_guard,
                    now=now,
                )
            return ExecutionOwnership(execution, workspace_lease, session_lock, workspace_lock)
        except BaseException as exc:
            try:
                if execution is not None:
                    self.store.release_execution(ExecutionOwnership(execution).lease_guard, now=now)
                if isinstance(exc, LeaseConflict):
                    with suppress(Exception):
                        self._record_lease_event(
                            candidate,
                            event_type="lease.contended",
                            scope="workspace" if exc.resource_id == workspace_id else "session",
                            resource_id=exc.resource_id,
                            generation=candidate.generation,
                            now=now,
                            recovery_advice="wait for the current writer to exit",
                            holder_id=exc.owner_id,
                        )
            finally:
                if workspace_lock is not None:
                    workspace_lock.close()
                if session_lock is not None:
                    session_lock.close()
            raise

    def _reconcile_workspace_refs(self, candidate: Execution, workspace_id: str) -> None:
        from patchloop.locking import command_refs
        from patchloop.persistence import SQLiteStore

        try:
            for marker, database, execution_id, command_id in command_refs(workspace_id):
                owner = (
                    self.store
                    if getattr(self.store, "path", None) == database
                    else SQLiteStore(database)
                )
                records = owner.list_managed_commands(execution_id)
                identity = next((item for item in records if item.id == command_id), None)
                if identity is None:
                    raise ValueError("managed command registration is incomplete")
                if identity.status in {
                    ManagedCommandStatus.RUNNING,
                    ManagedCommandStatus.CLEANUP_FAILED,
                }:
                    if identity not in owner.recovery_commands_for_workspace(
                        workspace_id, now=self._now()
                    ):
                        raise ValueError("managed command workspace identity changed")
                    self._reconcile_commands([identity], store=owner)
                marker.unlink(missing_ok=True)
        except RecoveryRequired:
            raise
        except (OSError, ValueError, KeyError, sqlite3.DatabaseError) as exc:
            reason = f"managed command reference: {exc}"[:320]
            self.store.append_event(
                SessionEvent(
                    id=journal_event_id(
                        "workspace.recovery_required", candidate.task_id, candidate.id
                    ),
                    type="workspace.recovery_required",
                    session_id=candidate.session_id,
                    task_id=candidate.task_id,
                    data={"workspace_id": workspace_id, "reason": reason},
                )
            )
            raise RecoveryRequired(candidate.task_id, reason=reason) from exc

    def _reconcile_commands(
        self, commands: list[ManagedCommandIdentity], *, store: OwnershipStore | None = None
    ) -> None:
        owner = store or self.store
        for identity in commands:
            try:
                reconciled = reconcile_managed_command(identity)
                owner.finish_managed_command(reconciled)
            except Exception as exc:
                failed = identity.model_copy(
                    update={
                        "status": ManagedCommandStatus.CLEANUP_FAILED,
                        "cleanup_reason": str(exc)[:256],
                        "updated_at": self._now(),
                    }
                )
                recorded = owner.finish_managed_command(failed)
                if recorded.status in {
                    ManagedCommandStatus.EXITED,
                    ManagedCommandStatus.TERMINATED,
                }:
                    continue
                task_id = owner.mark_command_recovery_required(failed, cleanup_info=str(exc)[:256])
                raise RecoveryRequired(
                    task_id, identity.id, reason=f"{identity.id}: {str(exc)[:256]}"
                ) from exc

    def renew(self, ownership: ExecutionOwnership) -> ExecutionOwnership:
        """Compatibility entry. A live kernel lock needs no periodic write."""
        self.assert_owned(ownership)
        return ownership

    def assert_owned(self, ownership: ExecutionOwnership) -> None:
        ownership.assert_held()

    def release(self, ownership: ExecutionOwnership) -> None:
        self.assert_owned(ownership)
        now = self._now()
        try:
            if ownership.workspace_guard is not None:
                self.store.release_workspace_writer(ownership.workspace_guard, now=now)
            self.store.release_execution(ownership.lease_guard, now=now)
        finally:
            ownership.close_handles()

    def _record_lease_event(
        self,
        execution: Execution,
        *,
        event_type: str,
        scope: str,
        resource_id: str,
        generation: int,
        now: datetime,
        recovery_advice: str,
        holder_id: str | None = None,
        error_type: str | None = None,
    ) -> None:
        data: dict[str, object] = {
            "execution_id": execution.id,
            "scope": scope,
            "resource_id": resource_id,
            "owner_summary": lease_owner_summary(execution.owner_id),
            "generation": generation,
            "recovery_advice": recovery_advice,
        }
        if holder_id is not None:
            data["holder_summary"] = lease_owner_summary(holder_id)
        if error_type is not None:
            data["error_type"] = error_type
        self.store.append_event(
            SessionEvent(
                id=journal_event_id(
                    event_type,
                    execution.id,
                    f"{scope}:{resource_id}:{generation}:{now.isoformat()}",
                ),
                session_id=execution.session_id,
                task_id=execution.task_id,
                type=event_type,
                data=data,
                timestamp=now,
            )
        )


__all__ = [
    "DEFAULT_HEARTBEAT_INTERVAL",
    "DEFAULT_LEASE_TTL",
    "ExecutionOwnership",
    "ExecutionOwnershipManager",
    "LeasePolicy",
    "OwnershipStore",
    "canonical_workspace_path",
    "workspace_id_for",
]
