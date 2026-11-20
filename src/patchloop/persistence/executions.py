"""Execution and workspace writer leases, fencing and managed command records."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import patchloop.locking as locks
import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.journal as journal
import patchloop.persistence.recovery as recovery
import patchloop.persistence.rows as db_rows
from patchloop.domain import (
    Task,
    TaskOutcome,
    TaskRuntimeCondition,
)
from patchloop.events import (
    journal_event_id,
    lease_owner_summary,
)
from patchloop.execution.models import (
    ControlRequest,
    Execution,
    ExecutionStatus,
    WorkspaceLease,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseConflict,
    LeaseGuard,
    LeaseLost,
    RecoveryRequired,
    WorkspaceLeaseGuard,
)
from patchloop.sandbox import ManagedCommandIdentity, ManagedCommandStatus
from patchloop.sqlite_support import (
    connect,
    connect_write,
)
from patchloop.workspace.models import (
    WORKSPACE_IDENTITY_RECOVERY_PREFIX,
    WorkspaceHandle,
    WorkspaceStatus,
)


def _restore_workspace_identity(
    resources: StoreResources, connection: sqlite3.Connection, task: Task, workspace_token: str
) -> None:
    from patchloop.execution.ownership import workspace_id_for
    from patchloop.workspace.git import GitAdapter, GitError
    from patchloop.workspace.ownership import WorkspaceConflict, verify_workspace_identity

    row = connection.execute(
        "SELECT payload_json,baseline_json FROM workspaces WHERE session_id=? AND status!='closed'",
        (task.session_id,),
    ).fetchone()
    if row is None or row[1] is None or guards.cleanup_blocker(connection, task.id):
        raise RecoveryRequired(task.id, reason=task.error)
    handle = WorkspaceHandle.model_validate_json(row[0])
    try:
        workspace_id = workspace_id_for(task.repository)
        if workspace_id_for(handle.effective_root) != workspace_id or not locks.holds(
            locks.workspace_path(workspace_id), workspace_token
        ):
            raise WorkspaceConflict("workspace writer lock does not match the registered root")
        verify_workspace_identity(handle, GitAdapter())
    except (GitError, OSError, ValueError, WorkspaceConflict) as exc:
        raise RecoveryRequired(task.id, reason=task.error) from exc
    if handle.status is WorkspaceStatus.RECOVERY_REQUIRED:
        handle.status = WorkspaceStatus.OPEN
        handle.recovery_advice = (
            f"review and approve workspace close {handle.id}"
            if handle.cleanup_status == "approval_required"
            else None
        )
        handle.version += 1
        handle.updated_at = datetime.now(UTC)
        connection.execute(
            "UPDATE workspaces SET status=?,version=?,payload_json=? WHERE id=?",
            (handle.status, handle.version, handle.model_dump_json(), handle.id),
        )
        journal.append_once_tx(
            resources,
            connection,
            task,
            "workspace.identity_restored",
            f"{handle.id}:{handle.version}",
            {"workspace_id": handle.id},
        )


def claim_execution(
    resources: StoreResources,
    execution: Execution,
    *,
    expected_version: int | None = None,
    now: datetime | None = None,
    workspace_token: str | None = None,
) -> Execution:
    safe = codec.redacted_model(resources, execution, Execution)
    current_time = datetime.now(UTC) if now is None else now
    if safe.lease_expires_at is None and not locks.holds(
        locks.session_path(resources.path, safe.session_id), safe.lease_token
    ):
        raise LeaseLost(safe.task_id)
    if safe.lease_expires_at is not None and safe.lease_expires_at <= current_time:
        raise ValueError("execution lease must expire in the future")
    with connect_write(resources.path) as connection:
        session = db_rows.require_session(resources, connection, safe.session_id)
        takeover = False
        active_rows = connection.execute(
            """
            SELECT payload_json FROM executions
            WHERE session_id = ? AND status IN (?, ?, ?, ?)
            ORDER BY generation DESC
            """,
            (
                safe.session_id,
                ExecutionStatus.CLAIMED.value,
                ExecutionStatus.RUNNING.value,
                ExecutionStatus.WAITING_FOR_APPROVAL.value,
                ExecutionStatus.PAUSED.value,
            ),
        ).fetchall()
        for active_row in active_rows:
            active = Execution.model_validate_json(active_row["payload_json"])
            if (active.lease_expires_at is not None and active.lease_expires_at > current_time) or (
                safe.lease_expires_at is not None and active.lease_expires_at is None
            ):
                raise LeaseConflict(safe.session_id, active.owner_id)
            takeover = True
            db_rows.expire_execution_row(resources, connection, active, current_time)
        task = db_rows.require_task(resources, connection, safe.task_id)
        guards.check_version(task.id, task.version, expected_version)
        if task.outcome.value != "active" or session.active_task_id != task.id:
            raise LeaseConflict(safe.task_id)
        if task.session_id != safe.session_id:
            raise ValueError("execution session does not own its task")
        cleared_command = False
        cleared_workspace = False
        if safe.lease_expires_at is None:
            from patchloop.persistence.recovery import reopen_verified_controls

            reopen_verified_controls(resources, connection, task.id)
        if task.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED:
            if (
                (task.error or "").startswith(WORKSPACE_IDENTITY_RECOVERY_PREFIX)
                and safe.lease_expires_at is None
                and workspace_token is not None
            ):
                _restore_workspace_identity(resources, connection, task, workspace_token)
                cleared_workspace = True
            if (task.error or "").startswith(
                ("physical cleanup required:", "managed command requires cleanup:")
            ) and safe.lease_expires_at is None:
                cleared_command = (
                    guards.cleanup_blocker(connection, task.id) is None
                    and connection.execute(
                        "SELECT 1 FROM managed_commands c JOIN executions x ON x.id=c.execution_id "
                        "WHERE x.task_id=? AND c.status IN ('exited','terminated') AND "
                        "(?='managed command requires cleanup: '||c.id OR "
                        "instr(?,'physical cleanup required: '||c.id||':')=1) LIMIT 1",
                        (task.id, task.error, task.error),
                    ).fetchone()
                    is not None
                )
            if not (
                cleared_command
                or cleared_workspace
                or guards.can_repair_tool_tail(connection, task.id)
            ):
                raise RecoveryRequired(task.id)
        active_rows = connection.execute(
            """
            SELECT payload_json FROM executions
            WHERE task_id = ? AND status IN (?, ?, ?, ?)
            ORDER BY generation DESC
            """,
            (
                safe.task_id,
                ExecutionStatus.CLAIMED.value,
                ExecutionStatus.RUNNING.value,
                ExecutionStatus.WAITING_FOR_APPROVAL.value,
                ExecutionStatus.PAUSED.value,
            ),
        ).fetchall()
        for active_row in active_rows:
            active = Execution.model_validate_json(active_row["payload_json"])
            if (active.lease_expires_at is not None and active.lease_expires_at > current_time) or (
                safe.lease_expires_at is not None and active.lease_expires_at is None
            ):
                raise LeaseConflict(safe.task_id, active.owner_id)
            takeover = True
            db_rows.expire_execution_row(resources, connection, active, current_time)
        if connection.execute("SELECT 1 FROM executions WHERE id = ?", (safe.id,)).fetchone():
            raise ValueError(f"execution already exists: {safe.id}")
        if connection.execute(
            "SELECT 1 FROM executions WHERE lease_token = ?", (safe.lease_token,)
        ).fetchone():
            raise ValueError("execution lease token was already used")
        generation_row = connection.execute(
            "SELECT COALESCE(MAX(generation), 0) FROM executions WHERE task_id = ?",
            (safe.task_id,),
        ).fetchone()
        generation = int(generation_row[0]) + 1
        claimed = safe.model_copy(
            update={
                "generation": generation,
                "status": ExecutionStatus.RUNNING,
                "updated_at": current_time,
            }
        )
        db_rows.insert_execution_row(resources, connection, claimed)
        running_task = task.model_copy(
            update={
                "runtime_condition": TaskRuntimeCondition.RUNNING,
                "error": None if cleared_command or cleared_workspace else task.error,
                "version": task.version + 1,
                "updated_at": current_time,
            }
        )
        db_rows.write_task_row(resources, connection, running_task)
        event_type = "lease.takeover" if takeover else "lease.acquired"
        journal.journal(
            resources,
            connection,
            db_rows.require_session(resources, connection, safe.session_id),
            event_id=journal_event_id(event_type, claimed.id, claimed.generation),
            event_type=event_type,
            task_id=task.id,
            data={
                "execution_id": claimed.id,
                "scope": "execution",
                "prior_condition": task.runtime_condition.value,
                "resource_id": claimed.task_id,
                "owner_summary": lease_owner_summary(claimed.owner_id),
                "generation": claimed.generation,
                "recovery_advice": (
                    "verify prior managed commands before writes"
                    if takeover
                    else "held until the executing process releases its lock"
                ),
            },
        )
        return claimed


def can_reconcile_reads(resources: StoreResources, task_id: str) -> bool:
    with connect(resources.path) as connection:
        return guards.can_repair_tool_tail(connection, task_id)


def record_execution_interruption(resources: StoreResources, guard: LeaseGuard) -> None:
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, guard)
        task = db_rows.require_task(resources, connection, execution.task_id)
        journal.append_once_tx(
            resources,
            connection,
            task,
            "execution.interrupted",
            execution.id,
            {"execution_id": execution.id},
        )


def approval_continuations(
    resources: StoreResources, task_id: str, *, lease_guard: LeaseGuard
) -> set[str]:
    """An approval wait survives reconnects. A later stop or takeover invalidates that handoff."""
    with connect(resources.path) as connection:
        guards.assert_guard(resources, connection, lease_guard)
        if lease_guard.task_id != task_id:
            raise LeaseLost(task_id)
        rows = connection.execute(
            "SELECT a.effect_id FROM approvals a JOIN effects e ON e.id=a.effect_id "
            "JOIN session_events requested ON requested.task_id=e.task_id "
            "AND requested.type='approval.requested' "
            "AND json_extract(requested.payload_json,'$.data.approval_id')=a.id "
            "WHERE e.task_id=? AND a.status IN ('approved','pending','denied') AND NOT EXISTS ("
            "SELECT 1 FROM session_events interruption WHERE interruption.task_id=e.task_id "
            "AND interruption.sequence>requested.sequence "
            "AND interruption.type IN "
            "('control.requested','lease.takeover','execution.interrupted'))",
            (task_id,),
        ).fetchall()
        return {row[0] for row in rows}


def renew_execution(
    resources: StoreResources, lease_guard: LeaseGuard, *, now: datetime, lease_expires_at: datetime
) -> Execution:
    if lease_expires_at <= now:
        raise ValueError("renewed execution lease must expire in the future")
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard, now=now)
        if execution.lease_expires_at is None:
            return execution
        renewed = execution.model_copy(
            update={
                "lease_expires_at": lease_expires_at,
                "version": execution.version + 1,
                "updated_at": now,
            }
        )
        db_rows.write_execution_row(resources, connection, renewed)
        return renewed


def release_execution(resources: StoreResources, lease_guard: LeaseGuard, *, now: datetime) -> None:
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard, now=now)
        released = execution.model_copy(
            update={
                "status": ExecutionStatus.RELEASED,
                "version": execution.version + 1,
                "updated_at": now,
            }
        )
        db_rows.write_execution_row(resources, connection, released)
        task = db_rows.require_task(resources, connection, released.task_id)
        if task.runtime_condition is TaskRuntimeCondition.RUNNING:
            task = task.model_copy(
                update={
                    "runtime_condition": TaskRuntimeCondition.IDLE,
                    "version": task.version + 1,
                    "updated_at": now,
                }
            )
            db_rows.write_task_row(resources, connection, task)
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("lease.released", released.id, released.version),
                event_type="lease.released",
                task_id=task.id,
                data={
                    "execution_id": released.id,
                    "scope": "execution",
                    "resource_id": released.task_id,
                    "owner_summary": lease_owner_summary(released.owner_id),
                    "generation": released.generation,
                    "recovery_advice": "safe to acquire a new execution lease",
                },
            )
        if task.outcome is TaskOutcome.ACTIVE:
            pending = connection.execute(
                "SELECT payload_json FROM control_requests WHERE task_id=? AND kind='cancel' "
                "AND status IN ('requested','acknowledged') ORDER BY requested_at LIMIT 1",
                (task.id,),
            ).fetchone()
            if pending:
                recovery._cancel_tx(
                    resources, connection, task, ControlRequest.model_validate_json(pending[0])
                )


def assert_execution(
    resources: StoreResources, lease_guard: LeaseGuard, *, now: datetime
) -> Execution:
    with connect(resources.path) as connection:
        return guards.assert_guard(resources, connection, lease_guard, now=now)


def acquire_workspace_writer(
    resources: StoreResources, lease: WorkspaceLease, *, lease_guard: LeaseGuard, now: datetime
) -> WorkspaceLease:
    safe = codec.redacted_model(resources, lease, WorkspaceLease)
    if safe.lease_expires_at is None and not locks.holds(
        locks.workspace_path(safe.workspace_id), safe.lease_token
    ):
        raise LeaseLost(safe.workspace_id)
    if safe.lease_expires_at is not None and safe.lease_expires_at <= now:
        raise ValueError("workspace lease must expire in the future")
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard, now=now)
        if (
            safe.execution_id != execution.id
            or safe.session_id != execution.session_id
            or safe.task_id != execution.task_id
            or safe.owner_id != execution.owner_id
        ):
            raise LeaseLost(safe.workspace_id)
        existing_row = connection.execute(
            "SELECT * FROM workspace_leases WHERE workspace_id = ?",
            (safe.workspace_id,),
        ).fetchone()
        existing = None if existing_row is None else db_rows.workspace_lease_from_row(existing_row)
        if existing is not None and (
            (existing.lease_expires_at is not None and existing.lease_expires_at > now)
            or (safe.lease_expires_at is not None and existing.lease_expires_at is None)
        ):
            raise LeaseConflict(safe.workspace_id, existing.owner_id)
        if existing is not None and existing.lease_token == safe.lease_token:
            raise ValueError("workspace lease token was already used")
        takeover = False
        if existing is not None:
            prior_row = connection.execute(
                "SELECT payload_json FROM executions WHERE id = ?",
                (existing.execution_id,),
            ).fetchone()
            if prior_row is not None:
                prior = Execution.model_validate_json(prior_row["payload_json"])
                takeover = prior.status in {
                    ExecutionStatus.CLAIMED,
                    ExecutionStatus.RUNNING,
                    ExecutionStatus.WAITING_FOR_APPROVAL,
                    ExecutionStatus.PAUSED,
                }
        acquired = safe.model_copy(
            update={
                "generation": 1 if existing is None else existing.generation + 1,
                "acquired_at": now,
                "updated_at": now,
            }
        )
        connection.execute(
            """
            INSERT INTO workspace_leases (
                workspace_id, repository_path, session_id, task_id, execution_id,
                owner_id, token, generation, lease_expires_at, acquired_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workspace_id) DO UPDATE SET
                repository_path = excluded.repository_path,
                session_id = excluded.session_id,
                task_id = excluded.task_id,
                execution_id = excluded.execution_id,
                owner_id = excluded.owner_id,
                token = excluded.token,
                generation = excluded.generation,
                lease_expires_at = excluded.lease_expires_at,
                acquired_at = excluded.acquired_at,
                updated_at = excluded.updated_at
            """,
            (
                acquired.workspace_id,
                acquired.repository_path,
                acquired.session_id,
                acquired.task_id,
                acquired.execution_id,
                acquired.owner_id,
                acquired.lease_token,
                acquired.generation,
                None
                if acquired.lease_expires_at is None
                else acquired.lease_expires_at.isoformat(),
                acquired.acquired_at.isoformat(),
                acquired.updated_at.isoformat(),
            ),
        )
        event_type = "lease.takeover" if takeover else "lease.acquired"
        journal.journal(
            resources,
            connection,
            db_rows.require_session(resources, connection, acquired.session_id),
            event_id=journal_event_id(event_type, acquired.workspace_id, acquired.generation),
            event_type=event_type,
            task_id=acquired.task_id,
            data={
                "execution_id": acquired.execution_id,
                "scope": "workspace",
                "resource_id": acquired.workspace_id,
                "owner_summary": lease_owner_summary(acquired.owner_id),
                "generation": acquired.generation,
                "recovery_advice": (
                    "prior writer cleanup confirmed before takeover"
                    if takeover
                    else "release after managed command cleanup"
                ),
            },
        )
        return acquired


def renew_workspace_writer(
    resources: StoreResources,
    lease_guard: WorkspaceLeaseGuard,
    *,
    now: datetime,
    lease_expires_at: datetime,
) -> WorkspaceLease:
    if lease_expires_at <= now:
        raise ValueError("renewed workspace lease must expire in the future")
    with connect_write(resources.path) as connection:
        existing = guards.assert_workspace_guard(resources, connection, lease_guard, now=now)
        if existing.lease_expires_at is None:
            return existing
        renewed = existing.model_copy(
            update={"lease_expires_at": lease_expires_at, "updated_at": now}
        )
        db_rows.write_workspace_lease_row(resources, connection, renewed)
        return renewed


def release_workspace_writer(
    resources: StoreResources, lease_guard: WorkspaceLeaseGuard, *, now: datetime
) -> None:
    with connect_write(resources.path) as connection:
        existing = guards.assert_workspace_guard(resources, connection, lease_guard, now=now)
        cursor = connection.execute(
            """
            UPDATE workspace_leases SET lease_expires_at = ?, updated_at = ?
            WHERE workspace_id = ? AND execution_id = ? AND owner_id = ?
                AND token = ? AND generation = ?
            """,
            (
                now.isoformat(),
                now.isoformat(),
                lease_guard.workspace_id,
                lease_guard.execution_id,
                lease_guard.owner_id,
                lease_guard.token,
                lease_guard.generation,
            ),
        )
        if cursor.rowcount != 1:
            raise LeaseLost(lease_guard.workspace_id)
        journal.journal(
            resources,
            connection,
            db_rows.require_session(resources, connection, existing.session_id),
            event_id=journal_event_id(
                "lease.released",
                existing.workspace_id,
                f"{existing.generation}:{existing.execution_id}",
            ),
            event_type="lease.released",
            task_id=existing.task_id,
            data={
                "execution_id": existing.execution_id,
                "scope": "workspace",
                "resource_id": existing.workspace_id,
                "owner_summary": lease_owner_summary(existing.owner_id),
                "generation": existing.generation,
                "recovery_advice": "safe to acquire a new workspace writer",
            },
        )


def assert_workspace_writer(
    resources: StoreResources, lease_guard: WorkspaceLeaseGuard, *, now: datetime
) -> WorkspaceLease:
    with connect(resources.path) as connection:
        return guards.assert_workspace_guard(resources, connection, lease_guard, now=now)


def register_managed_command(
    resources: StoreResources, identity: ManagedCommandIdentity, *, lease_guard: LeaseGuard
) -> ManagedCommandIdentity:
    """Persist a verifiable process/container identity before command work proceeds."""

    safe = codec.redacted_model(resources, identity, ManagedCommandIdentity)
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        if safe.execution_id != execution.id:
            raise LeaseLost(execution.task_id)
        writer = connection.execute(
            "SELECT workspace_id,token FROM workspace_leases WHERE execution_id=?",
            (execution.id,),
        ).fetchone()
        if writer is not None and execution.lease_expires_at is None:
            if not locks.holds(locks.workspace_path(writer[0]), writer[1]):
                raise LeaseLost(execution.task_id)
            locks.register_command_ref(writer[0], resources.path, execution.id, safe.id)
        connection.execute(
            """
            INSERT INTO managed_commands (
                id, execution_id, backend, process_id, process_start_marker,
                container_name, status, started_at, updated_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                safe.id,
                safe.execution_id,
                safe.backend,
                safe.process_id,
                safe.process_start_marker,
                safe.container_name,
                safe.status.value,
                safe.started_at.isoformat(),
                safe.updated_at.isoformat(),
                codec.redacted_json(resources, safe),
            ),
        )
    return safe


def finish_managed_command(
    resources: StoreResources, identity: ManagedCommandIdentity
) -> ManagedCommandIdentity:
    """Record cleanup outcome using immutable identity, including after lease loss."""

    safe = codec.redacted_model(resources, identity, ManagedCommandIdentity)
    if safe.status is ManagedCommandStatus.RUNNING:
        raise ValueError("a finished managed command cannot remain running")
    with connect_write(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM managed_commands WHERE id = ?", (safe.id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"managed command not found: {safe.id}")
        current = ManagedCommandIdentity.model_validate_json(row["payload_json"])
        immutable_identity = (
            "execution_id",
            "backend",
            "process_id",
            "process_start_marker",
            "container_name",
            "container_id",
            "docker_host",
            "purpose",
        )
        if any(getattr(current, name) != getattr(safe, name) for name in immutable_identity):
            raise LeaseLost(safe.execution_id)
        if current.status not in {
            ManagedCommandStatus.RUNNING,
            ManagedCommandStatus.CLEANUP_FAILED,
        }:
            if current.status in {
                ManagedCommandStatus.EXITED,
                ManagedCommandStatus.TERMINATED,
            }:
                return current
            raise ValueError(f"managed command is already finished: {safe.id}")
        if (
            current.status is ManagedCommandStatus.CLEANUP_FAILED
            and safe.status is not ManagedCommandStatus.TERMINATED
        ):
            return current
        connection.execute(
            """
            UPDATE managed_commands SET status = ?, updated_at = ?, payload_json = ?
            WHERE id = ? AND status IN (?, ?)
            """,
            (
                safe.status.value,
                safe.updated_at.isoformat(),
                codec.redacted_json(resources, safe),
                safe.id,
                ManagedCommandStatus.RUNNING.value,
                ManagedCommandStatus.CLEANUP_FAILED.value,
            ),
        )
        writer = connection.execute(
            "SELECT workspace_id FROM workspace_leases WHERE execution_id=?", (safe.execution_id,)
        ).fetchone()
    if writer is not None and safe.status in {
        ManagedCommandStatus.EXITED,
        ManagedCommandStatus.TERMINATED,
    }:
        locks.command_marker(writer[0], resources.path, safe.execution_id, safe.id).unlink(
            missing_ok=True
        )
    return safe


def list_managed_commands(
    resources: StoreResources, execution_id: str, *, active_only: bool = False
) -> list[ManagedCommandIdentity]:
    query = "SELECT payload_json FROM managed_commands WHERE execution_id = ?"
    parameters: tuple[object, ...] = (execution_id,)
    if active_only:
        query += " AND status = ?"
        parameters += (ManagedCommandStatus.RUNNING.value,)
    query += " ORDER BY started_at, id"
    with connect(resources.path) as connection:
        rows = connection.execute(query, parameters).fetchall()
    return [ManagedCommandIdentity.model_validate_json(row["payload_json"]) for row in rows]


def recovery_commands_for_task(
    resources: StoreResources, task_id: str, *, now: datetime
) -> list[ManagedCommandIdentity]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT managed_commands.payload_json
            FROM managed_commands
            JOIN executions ON executions.id = managed_commands.execution_id
            WHERE executions.task_id = ?
                AND managed_commands.status IN (?, ?)
            ORDER BY managed_commands.started_at, managed_commands.id
            """,
            (
                task_id,
                ManagedCommandStatus.RUNNING.value,
                ManagedCommandStatus.CLEANUP_FAILED.value,
            ),
        ).fetchall()
    return [ManagedCommandIdentity.model_validate_json(row["payload_json"]) for row in rows]


def recovery_commands_for_workspace(
    resources: StoreResources, workspace_id: str, *, now: datetime
) -> list[ManagedCommandIdentity]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT managed_commands.payload_json
            FROM workspace_leases
            JOIN managed_commands
                ON managed_commands.execution_id = workspace_leases.execution_id
            WHERE workspace_leases.workspace_id = ?
                AND managed_commands.status IN (?, ?)
            ORDER BY managed_commands.started_at, managed_commands.id
            """,
            (
                workspace_id,
                ManagedCommandStatus.RUNNING.value,
                ManagedCommandStatus.CLEANUP_FAILED.value,
            ),
        ).fetchall()
    return [ManagedCommandIdentity.model_validate_json(row["payload_json"]) for row in rows]


def mark_command_recovery_required(
    resources: StoreResources, identity: ManagedCommandIdentity, *, cleanup_info: str
) -> str:
    with connect_write(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM executions WHERE id = ?", (identity.execution_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"execution not found: {identity.execution_id}")
        execution = Execution.model_validate_json(row["payload_json"])
        recovery_execution = execution.model_copy(
            update={
                "status": ExecutionStatus.RECOVERY_REQUIRED,
                "version": execution.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        db_rows.write_execution_row(resources, connection, recovery_execution)
        task = db_rows.require_task(resources, connection, execution.task_id)
        recovery_task = task.model_copy(
            update={
                "runtime_condition": TaskRuntimeCondition.RECOVERY_REQUIRED,
                "error": f"physical cleanup required: {identity.id}: {cleanup_info[:256]}",
                "version": task.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        db_rows.write_task_row(resources, connection, recovery_task)
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id(
                    "command.recovery_required", identity.id, recovery_task.version
                ),
                event_type="command.recovery_required",
                task_id=task.id,
                data={
                    "command_id": identity.id,
                    "execution_id": identity.execution_id,
                    "reason": cleanup_info[:256],
                },
            )
        return task.id


def get_execution(resources: StoreResources, execution_id: str) -> Execution:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
    if row is None:
        raise KeyError(f"execution not found: {execution_id}")
    return Execution.model_validate_json(row["payload_json"])


def list_executions(resources: StoreResources, task_id: str) -> list[Execution]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT payload_json FROM executions
            WHERE task_id = ? ORDER BY generation, created_at, id
            """,
            (task_id,),
        ).fetchall()
    return [Execution.model_validate_json(row["payload_json"]) for row in rows]
