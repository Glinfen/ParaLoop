"""Version, owner, lease and task snapshot checks on the caller connection."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import patchloop.locking as locks
import patchloop.persistence.rows as db_rows
from patchloop.domain import (
    Task,
    TaskOutcome,
    TaskRuntimeCondition,
)
from patchloop.execution.models import (
    ControlStatus,
    Execution,
    ExecutionStatus,
    WorkspaceLease,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    ControlRequested,
    InputRevisionConflict,
    LeaseGuard,
    LeaseLost,
    RecoveryRequired,
    StaleVersion,
    StateConsistencyError,
    WorkspaceLeaseGuard,
)


def check_version(entity_id: str, actual: int, expected: int | None) -> None:
    if expected is not None and actual != expected:
        raise StaleVersion(entity_id, expected, actual)


def check_control_and_input(
    connection: sqlite3.Connection, task: Task, expected_input_sequence: int | None
) -> None:
    pending_control_row = connection.execute(
        """
        SELECT id FROM control_requests
        WHERE task_id = ? AND status IN (?, ?)
        ORDER BY requested_at, id LIMIT 1
        """,
        (
            task.id,
            ControlStatus.REQUESTED.value,
            ControlStatus.ACKNOWLEDGED.value,
        ),
    ).fetchone()
    if pending_control_row is not None:
        raise ControlRequested(task.id, str(pending_control_row["id"]))
    if expected_input_sequence is not None and task.session_id is not None:
        actual_input_sequence = int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM turns WHERE session_id = ?",
                (task.session_id,),
            ).fetchone()[0]
        )
        if actual_input_sequence != expected_input_sequence:
            raise InputRevisionConflict(
                task.session_id,
                expected_input_sequence,
                actual_input_sequence,
            )


def cleanup_blocker(connection: sqlite3.Connection, task_id: str) -> str | None:
    command = connection.execute(
        "SELECT c.id FROM managed_commands c JOIN executions x ON x.id=c.execution_id "
        "WHERE x.task_id=? AND c.status IN ('running','cleanup_failed') LIMIT 1",
        (task_id,),
    ).fetchone()
    if command:
        return f"managed command requires cleanup: {command[0]}"
    control = connection.execute(
        "SELECT id FROM control_requests WHERE task_id=? AND status='cleanup_failed' LIMIT 1",
        (task_id,),
    ).fetchone()
    return f"control cleanup failed: {control[0]}" if control else None


def can_repair_tool_tail(connection: sqlite3.Connection, task_id: str) -> bool:
    if (
        cleanup_blocker(connection, task_id)
        or connection.execute(
            "SELECT 1 FROM tasks t WHERE t.id=? AND "
            "(json_extract(t.payload_json,'$.error') LIKE 'physical cleanup required:%' OR "
            "EXISTS (SELECT 1 FROM workspaces w WHERE w.session_id=t.session_id "
            "AND w.status='recovery_required'))",
            (task_id,),
        ).fetchone()
    ):
        return False
    return (
        connection.execute(
            "SELECT 1 FROM effects WHERE task_id=? AND status IN ('unknown','executing') LIMIT 1",
            (task_id,),
        ).fetchone()
        is not None
    )


def validate_task_update(current: Task, requested: Task) -> None:
    validate_task_optimization(current, requested)
    validate_plan_snapshot(current, requested)
    if current.session_id != requested.session_id:
        raise ValueError("task session binding is immutable")
    if current.outcome is not TaskOutcome.ACTIVE and requested.outcome is not current.outcome:
        raise ValueError("terminal task outcome is immutable")
    if (
        current.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
        and requested.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED
    ):
        raise RecoveryRequired(current.id)


def validate_plan_snapshot(current: Task, requested: Task) -> None:
    if (
        current.execution.append_only_optimization == "layered_v1"
        and current.plan != requested.plan
    ):
        raise StateConsistencyError(
            "task plan state consistency conflict",
            task_id=current.id,
            current_revision=0 if current.plan is None else current.plan.revision,
            requested_revision=0 if requested.plan is None else requested.plan.revision,
        )


def validate_task_optimization(current: Task, requested: Task) -> None:
    if current.execution.task_notes_policy != requested.execution.task_notes_policy:
        raise ValueError("task notes policy is immutable")
    if current.execution.todo_policy != requested.execution.todo_policy:
        raise ValueError("task TODO policy is immutable")
    if "harness_v1" in {
        current.execution.compression_policy,
        requested.execution.compression_policy,
    } and (
        current.execution.model_copy(update={"provider": requested.execution.provider})
        != requested.execution
        or current.budget != requested.budget
        or (
            current.execution.provider is not None
            and current.execution.provider != requested.execution.provider
        )
    ):
        raise ValueError("layered harness configuration is immutable")
    if current.execution.append_only_optimization != requested.execution.append_only_optimization:
        raise ValueError("task append_only optimization is immutable")
    if current.execution.tool_contract_version != requested.execution.tool_contract_version:
        raise ValueError("task tool contract version is immutable")


def assert_guard(
    resources: StoreResources,
    connection: sqlite3.Connection,
    guard: LeaseGuard,
    *,
    task_id: str | None = None,
    now: datetime | None = None,
) -> Execution:
    if task_id is not None and guard.task_id != task_id:
        raise LeaseLost(task_id)
    row = connection.execute(
        "SELECT payload_json FROM executions WHERE id = ?", (guard.execution_id,)
    ).fetchone()
    if row is None:
        raise LeaseLost(guard.task_id)
    execution = Execution.model_validate_json(row["payload_json"])
    if (
        execution.task_id != guard.task_id
        or execution.lease_token != guard.token
        or execution.generation != guard.generation
        or execution.owner_id != guard.owner_id
        or (
            execution.lease_expires_at is None
            and not locks.holds(
                locks.session_path(resources.path, execution.session_id), guard.token
            )
        )
        or (
            execution.lease_expires_at is not None
            and execution.lease_expires_at <= (datetime.now(UTC) if now is None else now)
        )
        or execution.status
        not in {
            ExecutionStatus.CLAIMED,
            ExecutionStatus.RUNNING,
            ExecutionStatus.WAITING_FOR_APPROVAL,
            ExecutionStatus.PAUSED,
        }
    ):
        raise LeaseLost(guard.task_id)
    return execution


def assert_legacy_write_guard(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task_id: str,
    lease_guard: LeaseGuard | None,
) -> None:
    row = connection.execute("SELECT session_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None or row["session_id"] is None:
        return
    if lease_guard is None or lease_guard.task_id != task_id:
        raise LeaseLost(task_id)
    assert_guard(resources, connection, lease_guard)


def assert_workspace_guard(
    resources: StoreResources,
    connection: sqlite3.Connection,
    guard: WorkspaceLeaseGuard,
    *,
    now: datetime,
) -> WorkspaceLease:
    row = connection.execute(
        "SELECT * FROM workspace_leases WHERE workspace_id = ?", (guard.workspace_id,)
    ).fetchone()
    if row is None:
        raise LeaseLost(guard.workspace_id)
    lease = db_rows.workspace_lease_from_row(row)
    if (
        lease.execution_id != guard.execution_id
        or lease.owner_id != guard.owner_id
        or lease.lease_token != guard.token
        or lease.generation != guard.generation
        or (
            lease.lease_expires_at is None
            and not locks.holds(locks.workspace_path(lease.workspace_id), guard.token)
        )
        or (lease.lease_expires_at is not None and lease.lease_expires_at <= now)
    ):
        raise LeaseLost(guard.workspace_id)
    return lease
