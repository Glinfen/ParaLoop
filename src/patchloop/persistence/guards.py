"""Version, owner, lease and task snapshot checks on the caller connection."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import patchloop.persistence.rows as db_rows
from patchloop.domain import (
    Task,
    TaskOutcome,
    TaskRuntimeCondition,
)
from patchloop.execution.models import (
    Execution,
    ExecutionStatus,
    WorkspaceLease,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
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
    now: datetime | None = None,
) -> Execution:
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
        or execution.lease_expires_at <= (datetime.now(UTC) if now is None else now)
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
        or lease.lease_expires_at <= now
    ):
        raise LeaseLost(guard.workspace_id)
    return lease
