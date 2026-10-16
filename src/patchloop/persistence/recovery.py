"""Control requests, unknown effects and recovery disposition transactions."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as db_rows
import patchloop.persistence.sessions as sessions
from patchloop.domain import (
    ErrorKind,
    Task,
    TaskOutcome,
    TaskReport,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
    ToolResult,
)
from patchloop.events import (
    journal_event_id,
)
from patchloop.execution.models import (
    Approval,
    ControlKind,
    ControlRequest,
    ControlStatus,
    Effect,
    EffectStatus,
    Execution,
    ExecutionStatus,
    RecoveryDisposition,
    RecoveryDispositionKind,
)
from patchloop.execution.recovery import validate_recovery_resolution
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    ApprovalConflict,
    EffectIdentityConflict,
    LeaseGuard,
    LeaseLost,
    RecoveryRequired,
)
from patchloop.sqlite_support import (
    connect,
    connect_write,
)
from patchloop.storage import TaskNotFoundError


def cancel_task(resources: StoreResources, task_id: str) -> Task:
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
        if task.status not in {TaskStatus.CREATED, TaskStatus.RUNNING}:
            return task
        existing = connection.execute(
            """
            SELECT payload_json FROM control_requests
            WHERE task_id = ? AND kind = ? AND status IN (?, ?)
            ORDER BY requested_at, id LIMIT 1
            """,
            (
                task_id,
                ControlKind.CANCEL.value,
                ControlStatus.REQUESTED.value,
                ControlStatus.ACKNOWLEDGED.value,
            ),
        ).fetchone()
        if existing is not None:
            return task
        now = datetime.now(UTC)
        active_row = connection.execute(
            """
            SELECT payload_json FROM executions
            WHERE task_id = ? AND status IN (?, ?, ?, ?)
            ORDER BY generation DESC LIMIT 1
            """,
            (
                task_id,
                ExecutionStatus.CLAIMED.value,
                ExecutionStatus.RUNNING.value,
                ExecutionStatus.WAITING_FOR_APPROVAL.value,
                ExecutionStatus.PAUSED.value,
            ),
        ).fetchone()
        active = (
            None
            if active_row is None
            else Execution.model_validate_json(active_row["payload_json"])
        )
        if active is not None and active.lease_expires_at <= now:
            active = None
        request = ControlRequest(
            task_id=task_id,
            execution_id=None if active is None else active.id,
            kind=ControlKind.CANCEL,
            requested_at=now,
        )
        if active is None:
            request.transition(ControlStatus.ACKNOWLEDGED)
            request.transition(ControlStatus.SETTLED)
        connection.execute(
            """
            INSERT INTO control_requests (
                id, task_id, execution_id, kind, status, version,
                requested_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.id,
                request.task_id,
                request.execution_id,
                request.kind.value,
                request.status.value,
                request.version,
                request.requested_at.isoformat(),
                codec.redacted_json(resources, request),
            ),
        )
        if active is not None:
            return task
        task.transition(TaskStatus.CANCELLED)
        terminal = task.model_copy(update={"version": task.version + 1})
        db_rows.write_task_row(resources, connection, terminal)
        if terminal.session_id is not None:
            session = db_rows.require_session(resources, connection, terminal.session_id)
            if session.active_task_id == terminal.id:
                db_rows.write_session_row(
                    resources,
                    connection,
                    session.model_copy(
                        update={
                            "active_task_id": None,
                            "version": session.version + 1,
                            "updated_at": now,
                        }
                    ),
                )
        return terminal


def is_cancelled(resources: StoreResources, task_id: str) -> bool:
    try:
        return sessions.get_task(resources, task_id).status is TaskStatus.CANCELLED
    except TaskNotFoundError:
        return False


def mark_effect_unknown(
    resources: StoreResources,
    effect_id: str,
    *,
    expected_version: int,
    evidence: dict[str, object],
    lease_guard: LeaseGuard,
) -> tuple[Effect, Task]:
    """Atomically stop uncertain execution and require an explicit disposition."""

    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        current = db_rows.require_effect(resources, connection, effect_id)
        if current.task_id != execution.task_id:
            raise LeaseLost(current.task_id)
        guards.check_version(effect_id, current.version, expected_version)
        if current.status not in {EffectStatus.EXECUTING, EffectStatus.UNKNOWN}:
            raise ValueError(f"Effect cannot require recovery from {current.status}")
        unknown = current
        if current.status is EffectStatus.EXECUTING:
            unknown = current.model_copy(
                update={
                    "status": EffectStatus.UNKNOWN,
                    "reconciliation_evidence": evidence,
                    "version": current.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            unknown = codec.redacted_model(resources, unknown, Effect)
            db_rows.write_effect_row(resources, connection, unknown)
        task = db_rows.require_task(resources, connection, current.task_id)
        recovery_task = task
        if task.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED:
            recovery_task = task.model_copy(
                update={
                    "runtime_condition": TaskRuntimeCondition.RECOVERY_REQUIRED,
                    "version": task.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            db_rows.write_task_row(resources, connection, recovery_task)
        if task.session_id is not None:
            event, _ = journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("effect.recovery_required", unknown.id, unknown.version),
                event_type="effect.recovery_required",
                task_id=task.id,
                trace_id=unknown.provider_call_id,
                data={"effect_id": unknown.id, "evidence": evidence},
            )
            journal.advance_checkpoint_event_cursor(
                resources,
                connection,
                task.id,
                event.sequence,
                completed_effect_id=unknown.id,
            )
        return unknown, recovery_task


def request_pause(
    resources: StoreResources, request: ControlRequest, *, expected_version: int
) -> ControlRequest:
    if request.kind is not ControlKind.PAUSE:
        raise ValueError("pause request must use the pause control kind")
    return request_control(resources, request, expected_version=expected_version)


def request_cancel(
    resources: StoreResources, request: ControlRequest, *, expected_version: int
) -> ControlRequest:
    if request.kind is not ControlKind.CANCEL:
        raise ValueError("cancel request must use the cancel control kind")
    return request_control(resources, request, expected_version=expected_version)


def request_control(
    resources: StoreResources, request: ControlRequest, *, expected_version: int
) -> ControlRequest:
    safe = codec.redacted_model(resources, request, ControlRequest)
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, safe.task_id)
        guards.check_version(task.id, task.version, expected_version)
        if connection.execute("SELECT 1 FROM control_requests WHERE id = ?", (safe.id,)).fetchone():
            raise ValueError(f"control request already exists: {safe.id}")
        connection.execute(
            """
            INSERT INTO control_requests (
                id, task_id, execution_id, kind, status, version,
                requested_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                safe.id,
                safe.task_id,
                safe.execution_id,
                safe.kind.value,
                safe.status.value,
                safe.version,
                safe.requested_at.isoformat(),
                codec.redacted_json(resources, safe),
            ),
        )
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("control.requested", safe.id, safe.version),
                event_type="control.requested",
                task_id=task.id,
                data={"control_id": safe.id, "kind": safe.kind.value},
            )
        return safe


def settle_control(
    resources: StoreResources,
    request_id: str,
    *,
    status: ControlStatus,
    expected_version: int,
    cleanup_info: str | None = None,
) -> ControlRequest:
    with connect_write(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM control_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"control request not found: {request_id}")
        current = ControlRequest.model_validate_json(row["payload_json"])
        guards.check_version(request_id, current.version, expected_version)
        current.transition(status, cleanup_info=cleanup_info)
        connection.execute(
            """
            UPDATE control_requests SET status = ?, version = ?, payload_json = ?
            WHERE id = ?
            """,
            (
                current.status.value,
                current.version,
                codec.redacted_json(resources, current),
                current.id,
            ),
        )
        task = db_rows.require_task(resources, connection, current.task_id)
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("control.updated", current.id, current.version),
                event_type="control.updated",
                task_id=task.id,
                data={"control_id": current.id, "status": current.status.value},
            )
        return current


def get_pending_control(resources: StoreResources, task_id: str) -> ControlRequest | None:
    with connect(resources.path) as connection:
        row = connection.execute(
            """
            SELECT payload_json FROM control_requests
            WHERE task_id = ? AND status IN (?, ?)
            ORDER BY requested_at, id LIMIT 1
            """,
            (task_id, ControlStatus.REQUESTED.value, ControlStatus.ACKNOWLEDGED.value),
        ).fetchone()
    return None if row is None else ControlRequest.model_validate_json(row["payload_json"])


def get_control_request(resources: StoreResources, request_id: str) -> ControlRequest:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM control_requests WHERE id = ?",
            (request_id,),
        ).fetchone()
    if row is None:
        raise KeyError(f"control request not found: {request_id}")
    return ControlRequest.model_validate_json(row["payload_json"])


def resolve_recovery(
    resources: StoreResources,
    disposition: RecoveryDisposition,
    *,
    task_id: str,
    expected_version: int,
    confirmed_call: ToolCall | None = None,
    confirmed_result: ToolResult | None = None,
    retry_effect: Effect | None = None,
    retry_approval: Approval | None = None,
) -> Task:
    safe = codec.redacted_model(resources, disposition, RecoveryDisposition)
    safe_call = (
        None
        if confirmed_call is None
        else codec.redacted_model(resources, confirmed_call, ToolCall)
    )
    safe_result = (
        None
        if confirmed_result is None
        else codec.redacted_model(resources, confirmed_result, ToolResult)
    )
    safe_retry = None if retry_effect is None else codec.redacted_effect(resources, retry_effect)
    safe_approval = (
        None
        if retry_approval is None
        else codec.redacted_model(resources, retry_approval, Approval)
    )
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
        existing_row = connection.execute(
            """
            SELECT payload_json FROM recovery_dispositions
            WHERE id = ? OR unknown_effect_id = ? LIMIT 1
            """,
            (safe.id, safe.unknown_effect_id),
        ).fetchone()
        if existing_row is not None:
            existing = RecoveryDisposition.model_validate_json(existing_row["payload_json"])
            if existing != safe:
                raise RecoveryRequired(task_id, safe.unknown_effect_id)
            return task
        guards.check_version(task_id, task.version, expected_version)
        if task.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED:
            raise RecoveryRequired(task_id, safe.unknown_effect_id)
        effect = db_rows.require_effect(resources, connection, safe.unknown_effect_id)
        if effect.task_id != task_id or effect.status is not EffectStatus.UNKNOWN:
            raise RecoveryRequired(task_id, safe.unknown_effect_id)
        target = validate_recovery_resolution(
            task,
            effect,
            safe,
            confirmed_call=safe_call,
            confirmed_result=safe_result,
            retry_effect=safe_retry,
            retry_approval=safe_approval,
        )
        if safe_call is not None and safe_result is not None:
            existing_result = connection.execute(
                """
                SELECT call_json, result_json FROM tool_calls
                WHERE task_id = ? AND call_id = ?
                """,
                (task.id, safe_call.id),
            ).fetchone()
            if existing_result is not None:
                if (
                    ToolCall.model_validate_json(existing_result["call_json"]) != safe_call
                    or ToolResult.model_validate_json(existing_result["result_json"]) != safe_result
                ):
                    raise ValueError(
                        f"tool call already committed with different content: {safe_call.id}"
                    )
            else:
                db_rows.insert_tool_result_tx(
                    resources, connection, task.id, safe_call, safe_result
                )
            reference = f"tool-result:{task.id}:{safe_call.id}"
            resolved_effect = effect.model_copy(
                update={
                    "status": (
                        EffectStatus.SUCCEEDED if safe_result.success else EffectStatus.FAILED
                    ),
                    "result_ref": reference,
                    "observation_ref": reference,
                    "reconciliation_evidence": safe.evidence,
                    "version": effect.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            db_rows.write_effect_row(resources, connection, resolved_effect)
        if safe_retry is not None and safe_approval is not None:
            existing_retry = db_rows.effect_by_id_or_identity(resources, connection, safe_retry)
            if existing_retry is not None:
                raise EffectIdentityConflict(safe_retry.id, safe_retry.identity_key())
            if connection.execute(
                "SELECT 1 FROM approvals WHERE id = ? OR effect_id = ?",
                (safe_approval.id, safe_retry.id),
            ).fetchone():
                raise ApprovalConflict(safe_approval.id, "pending", "pending")
            waiting_retry = safe_retry.model_copy(
                update={
                    "status": EffectStatus.WAITING_FOR_APPROVAL,
                    "approval_id": safe_approval.id,
                }
            )
            journal.insert_effect_tx(resources, connection, waiting_retry)
            db_rows.insert_approval_row(resources, connection, safe_approval)
            original_call = ToolCall(
                id=effect.provider_call_id,
                name=effect.tool_name,
                arguments=effect.arguments_summary,
            )
            original_observation = ToolResult(
                call_id=original_call.id,
                tool_name=original_call.name,
                success=False,
                error_kind=ErrorKind.PERMISSION_DENIED,
                output=json.dumps(
                    {
                        "backend_result": "unknown",
                        "effect_status": EffectStatus.UNKNOWN.value,
                        "next_action": "execute_explicit_retry_after_approval",
                        "recovery_disposition": safe.id,
                        "retry_effect_id": waiting_retry.id,
                    },
                    sort_keys=True,
                ),
            )
            db_rows.insert_tool_result_tx(
                resources, connection, task.id, original_call, original_observation
            )
        connection.execute(
            """
            INSERT INTO recovery_dispositions (
                id, unknown_effect_id, kind, retry_effect_id,
                decision_source, created_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                safe.id,
                safe.unknown_effect_id,
                safe.kind.value,
                safe.retry_effect_id,
                safe.decision_source,
                safe.created_at.isoformat(),
                codec.redacted_json(resources, safe),
            ),
        )
        task_updates: dict[str, object] = {
            "runtime_condition": target,
            "version": task.version + 1,
            "updated_at": datetime.now(UTC),
        }
        if safe.kind is RecoveryDispositionKind.ABANDON:
            task_updates.update(
                {
                    "outcome": TaskOutcome.CANCELLED,
                    "status": TaskStatus.CANCELLED,
                }
            )
        updated = task.model_copy(update=task_updates)
        db_rows.write_task_row(resources, connection, updated)
        if task.session_id is not None:
            session = db_rows.require_session(resources, connection, task.session_id)
            if safe.kind is RecoveryDispositionKind.ABANDON and session.active_task_id == task.id:
                session = session.model_copy(
                    update={
                        "active_task_id": None,
                        "version": session.version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
                db_rows.write_session_row(resources, connection, session)
            event, _ = journal.journal(
                resources,
                connection,
                session,
                event_id=journal_event_id("recovery.resolved", safe.id, safe.kind.value),
                event_type="recovery.resolved",
                task_id=task.id,
                data={
                    "disposition_id": safe.id,
                    "effect_id": safe.unknown_effect_id,
                    "kind": safe.kind.value,
                },
            )
            journal.advance_checkpoint_event_cursor(resources, connection, task.id, event.sequence)
        return updated


def get_recovery_disposition(resources: StoreResources, disposition_id: str) -> RecoveryDisposition:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM recovery_dispositions WHERE id = ?",
            (disposition_id,),
        ).fetchone()
    if row is None:
        raise KeyError(f"recovery disposition not found: {disposition_id}")
    return RecoveryDisposition.model_validate_json(row["payload_json"])


def get_recovery_disposition_for_effect(
    resources: StoreResources, effect_id: str
) -> RecoveryDisposition | None:
    with connect(resources.path) as connection:
        row = connection.execute(
            """
            SELECT payload_json FROM recovery_dispositions
            WHERE unknown_effect_id = ?
            """,
            (effect_id,),
        ).fetchone()
    return None if row is None else RecoveryDisposition.model_validate_json(row["payload_json"])


def fail_state_consistency(
    resources: StoreResources, task_id: str, message: str, *, lease_guard: LeaseGuard | None = None
) -> Task:
    """Fail under ownership without importing a stale plan or checkpoint."""
    with connect_write(resources.path) as connection:
        guards.assert_legacy_write_guard(resources, connection, task_id, lease_guard)
        task = db_rows.require_task(resources, connection, task_id)
        task.transition(TaskStatus.FAILED, message=message)
        task.report = TaskReport(summary=message, termination_kind=ErrorKind.STATE_CONSISTENCY)
        task.version += 1
        connection.execute(
            "UPDATE tasks SET status = ?, outcome = ?, runtime_condition = ?, "
            "payload_json = ?, version = ?, updated_at = ? WHERE id = ?",
            (
                task.status.value,
                task.outcome.value,
                task.runtime_condition.value,
                codec.redacted_json(resources, task),
                task.version,
                task.updated_at.isoformat(),
                task_id,
            ),
        )
        return task
