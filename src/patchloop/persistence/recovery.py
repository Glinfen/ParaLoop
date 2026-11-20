"""Control requests, unknown effects and recovery disposition transactions."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import patchloop.persistence.codec as codec
import patchloop.persistence.effects as effect_ops
import patchloop.persistence.guards as guards
import patchloop.persistence.history as history
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as db_rows
import patchloop.persistence.sessions as sessions
from patchloop.domain import (
    AgentStep,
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
    ApprovalStatus,
    ControlKind,
    ControlRequest,
    ControlStatus,
    Effect,
    EffectStatus,
    RecoveryDisposition,
    RecoveryDispositionKind,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
    RecoveryRequired,
)
from patchloop.session.models import Turn, TurnRole
from patchloop.session.recovery import missing_tool_result, validate_recovery_resolution
from patchloop.sqlite_support import (
    connect,
    connect_write,
)
from patchloop.storage import TaskNotFoundError
from patchloop.workspace.models import WORKSPACE_IDENTITY_RECOVERY_PREFIX


def _retry_input(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task: Task,
    effect: Effect,
    disposition: RecoveryDisposition,
) -> None:
    if task.session_id is None:
        raise ValueError("recovery retry requires a persistent session")
    sessions._append_turn_tx(
        resources,
        connection,
        Turn(
            session_id=task.session_id,
            task_id=task.id,
            role=TurnRole.USER,
            client_submission_id=f"recover-retry:{disposition.id}",
            content=(
                f"Please reconsider the earlier {effect.tool_name} call "
                f"({effect.provider_call_id}). "
                "Its outcome was unknown. Check the current state "
                "and decide whether a new action is needed."
            ),
        ),
        expected_version=None,
    )


def _convert_legacy_retries(
    resources: StoreResources, connection: sqlite3.Connection, task: Task
) -> None:
    rows = connection.execute(
        "SELECT e.payload_json,d.payload_json FROM effects e JOIN recovery_dispositions d "
        "ON d.retry_effect_id=e.id WHERE e.task_id=? "
        "AND e.status IN ('prepared','waiting_for_approval')",
        (task.id,),
    ).fetchall()
    for payload, decision in rows:
        retry = Effect.model_validate_json(payload)
        disposition = RecoveryDisposition.model_validate_json(decision)
        original = db_rows.require_effect(resources, connection, disposition.unknown_effect_id)
        _retry_input(resources, connection, task, original, disposition)
        db_rows.write_effect_row(
            resources,
            connection,
            retry.model_copy(
                update={
                    "status": EffectStatus.CANCELLED,
                    "version": retry.version + 1,
                }
            ),
        )
        if retry.approval_id:
            row = connection.execute(
                "SELECT payload_json FROM approvals WHERE id=?", (retry.approval_id,)
            ).fetchone()
            if row:
                approval = Approval.model_validate_json(row[0])
                if approval.status in {ApprovalStatus.PENDING, ApprovalStatus.APPROVED}:
                    db_rows.write_approval_row(
                        resources,
                        connection,
                        approval.model_copy(
                            update={
                                "status": ApprovalStatus.EXPIRED,
                                "version": approval.version + 1,
                            }
                        ),
                    )


def pair_claimed_effect_tx(
    resources: StoreResources, connection: sqlite3.Connection, task: Task, effect: Effect
) -> None:
    call = ToolCall(
        id=effect.provider_call_id, name=effect.tool_name, arguments=effect.arguments_summary
    )
    stored = connection.execute(
        "SELECT result_json FROM tool_calls WHERE task_id=? AND call_id=?", (task.id, call.id)
    ).fetchone()
    if stored:
        result = ToolResult.model_validate_json(stored[0])
        if connection.execute(
            "SELECT 1 FROM recovery_dispositions WHERE unknown_effect_id=? AND kind='create_retry'",
            (effect.id,),
        ).fetchone():
            status, source = EffectStatus.UNKNOWN, "interrupted_unknown"
        else:
            status = EffectStatus.SUCCEEDED if result.success else EffectStatus.FAILED
            source = "persisted_tool_result"
    else:
        source, result = missing_tool_result(effect)
        status = EffectStatus.UNKNOWN
        db_rows.insert_tool_result_tx(resources, connection, task.id, call, result)
        if (
            task.execution.append_only_optimization == "layered_v1"
            or task.execution.tool_contract_version == "recovery_v1"
        ):
            history.append_history_tx(
                resources,
                connection,
                task.id,
                source_key=f"tool-result:{call.id}",
                kind="tool_result",
                content=codec.redacted_json(resources, result),
                call_id=call.id,
            )
    reference = f"tool-result:{task.id}:{call.id}"
    closed = effect.model_copy(
        update={
            "status": status,
            "observation_ref": reference,
            "result_ref": reference,
            "reconciliation_evidence": {"source": source},
            "version": effect.version + 1,
            "updated_at": datetime.now(UTC),
        }
    )
    db_rows.write_effect_row(resources, connection, closed)
    if task.session_id is not None:
        event, _ = journal.journal(
            resources,
            connection,
            db_rows.require_session(resources, connection, task.session_id),
            event_type="effect.reconciled",
            event_id=journal_event_id("effect.reconciled", effect.id, closed.version),
            task_id=task.id,
            trace_id=call.id,
            data={"effect_id": effect.id, "source": source, "status": status.value},
        )
        journal.advance_checkpoint_event_cursor(
            resources, connection, task.id, event.sequence, completed_effect_id=effect.id
        )


def _pair_interrupted_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task: Task,
    *,
    defer_step_index: int | None = None,
) -> None:
    _convert_legacy_retries(resources, connection, task)
    # An open response is repaired by its step-closing transaction. Legacy orphaned
    # effects can be paired here even when no corresponding AgentStep survived.
    rows = connection.execute(
        "SELECT e.payload_json FROM effects e WHERE e.task_id=? "
        "AND e.status IN ('executing','unknown') "
        "AND json_extract(e.payload_json,'$.result_ref') IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM agent_steps s WHERE s.task_id=e.task_id "
        "AND json_extract(s.payload_json,'$.id')=e.step_id "
        "AND s.step_index=? AND json_extract(s.payload_json,'$.model_response') IS NOT NULL) "
        "ORDER BY e.step_id, e.batch_position",
        (task.id, defer_step_index),
    )
    for row in rows.fetchall():
        pair_claimed_effect_tx(resources, connection, task, Effect.model_validate_json(row[0]))


def pair_interrupted_results(
    resources: StoreResources,
    task_id: str,
    *,
    lease_guard: LeaseGuard,
    defer_step_index: int | None = None,
) -> None:
    with connect_write(resources.path) as connection:
        guards.assert_guard(resources, connection, lease_guard, task_id=task_id)
        _pair_interrupted_tx(
            resources,
            connection,
            db_rows.require_task(resources, connection, task_id),
            defer_step_index=defer_step_index,
        )


def close_tool_tail_tx(
    resources: StoreResources, connection: sqlite3.Connection, task: Task, step: AgentStep
) -> None:
    """Commit the same receipts that the checkpoint presents, in declaration order."""
    results = {item.call_id: item for item in step.tool_results}
    for effect_id in step.effect_ids:
        effect = db_rows.require_effect(resources, connection, effect_id)
        if effect.step_id != step.id or effect.task_id != task.id:
            raise ValueError("recovered Effect belongs to a different step")
        if effect.result_ref is not None:
            continue
        result = results[effect.provider_call_id]
        if effect.status in {EffectStatus.EXECUTING, EffectStatus.UNKNOWN}:
            pair_claimed_effect_tx(resources, connection, task, effect)
        else:
            status = (
                EffectStatus.DENIED
                if effect.status is EffectStatus.DENIED
                else EffectStatus.CANCELLED
            )
            call = ToolCall(
                id=effect.provider_call_id,
                name=effect.tool_name,
                arguments=effect.arguments_summary,
            )
            history.ensure_diagnostic_ref(task.id, result)
            effect_ops.settle_unexecuted_tx(
                resources,
                connection,
                effect,
                call,
                codec.redacted_model(resources, result, ToolResult),
                status=status,
                expected_version=effect.version,
                result=result,
            )
        stored = connection.execute(
            "SELECT result_json FROM tool_calls WHERE task_id=? AND call_id=?",
            (task.id, effect.provider_call_id),
        ).fetchone()
        if stored is None or ToolResult.model_validate_json(stored[0]) != codec.redacted_model(
            resources, result, ToolResult
        ):
            raise ValueError("interrupted receipt changed during step closure")


def _active_writer(resources: StoreResources, connection: sqlite3.Connection, task: Task) -> bool:
    from patchloop.locking import occupied, session_path

    row = connection.execute(
        "SELECT lease_expires_at FROM executions WHERE task_id=? AND status IN "
        "('claimed','running','waiting_for_approval','paused') ORDER BY generation DESC LIMIT 1",
        (task.id,),
    ).fetchone()
    if row is None:
        return False
    if row[0] is not None:
        return datetime.fromisoformat(row[0]) > datetime.now(UTC)
    return task.session_id is not None and occupied(session_path(resources.path, task.session_id))


def _cancel_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task: Task,
    request: ControlRequest,
    *,
    lease_guard: LeaseGuard | None = None,
) -> tuple[Task, ControlRequest]:
    if lease_guard is not None:
        guards.assert_guard(resources, connection, lease_guard, task_id=task.id)
    existing = connection.execute(
        "SELECT payload_json FROM control_requests WHERE id=?", (request.id,)
    ).fetchone()
    if existing:
        saved = ControlRequest.model_validate_json(existing[0])
        if (
            saved.task_id != task.id
            or saved.kind is not ControlKind.CANCEL
            or (request.execution_id is not None and request.execution_id != saved.execution_id)
        ):
            raise ValueError("cancel request identity conflict")
        request = saved
    else:
        pending = connection.execute(
            "SELECT payload_json FROM control_requests WHERE task_id=? AND kind='cancel' "
            "AND status IN ('requested','acknowledged','cleanup_failed') "
            "ORDER BY requested_at LIMIT 1",
            (task.id,),
        ).fetchone()
        if not pending and task.outcome is not TaskOutcome.ACTIVE:
            raise ValueError(f"task already ended: {task.id}")
        request = (
            ControlRequest.model_validate_json(pending[0])
            if pending
            else _request_control_tx(resources, connection, request, task.version)
        )
    if task.outcome is not TaskOutcome.ACTIVE or request.status not in {
        ControlStatus.REQUESTED,
        ControlStatus.ACKNOWLEDGED,
    }:
        return task, request
    if lease_guard is None and _active_writer(resources, connection, task):
        return task, request

    cleanup_failure = guards.cleanup_blocker(connection, task.id)
    if lease_guard is None and (
        (cleanup_failure or "").startswith("managed command requires cleanup:")
        or (task.error or "").startswith(
            ("physical cleanup required:", "managed command requires cleanup:")
        )
    ):
        # The coordinator verifies process identity under the OS locks outside SQLite.
        return task, request
    reason = cleanup_failure
    if cleanup_failure or (
        task.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
        and not guards.can_repair_tool_tail(connection, task.id)
    ):
        reason = reason or task.error or "existing physical recovery requirement must be resolved"
        updated = task.model_copy(
            update={
                "runtime_condition": TaskRuntimeCondition.RECOVERY_REQUIRED,
                "error": reason,
                "version": task.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        if task.runtime_condition is not updated.runtime_condition or task.error != reason:
            db_rows.write_task_row(resources, connection, updated)
            journal.append_once_tx(
                resources,
                connection,
                updated,
                "cancel.recovery_required",
                f"{request.id}:{updated.version}",
                {"reason": reason},
            )
        else:
            updated = task
        if cleanup_failure:
            request = _settle_control_tx(
                resources,
                connection,
                request.id,
                ControlStatus.CLEANUP_FAILED,
                request.version,
                reason,
            )
        elif request.status is ControlStatus.REQUESTED:
            request = _settle_control_tx(
                resources,
                connection,
                request.id,
                ControlStatus.ACKNOWLEDGED,
                request.version,
                reason,
            )
        return updated, request

    _pair_interrupted_tx(resources, connection, task)
    rows = connection.execute(
        "SELECT payload_json FROM effects WHERE task_id=? "
        "AND status IN ('prepared','waiting_for_approval','denied') "
        "ORDER BY step_id,batch_position",
        (task.id,),
    ).fetchall()
    for row in rows:
        effect = Effect.model_validate_json(row[0])
        if effect.result_ref:
            continue
        call = ToolCall(
            id=effect.provider_call_id, name=effect.tool_name, arguments=effect.arguments_summary
        )
        status = (
            EffectStatus.DENIED if effect.status is EffectStatus.DENIED else EffectStatus.CANCELLED
        )
        result = ToolResult(
            call_id=call.id,
            tool_name=call.name,
            success=False,
            error_kind=ErrorKind.PERMISSION_DENIED,
            output=json.dumps(
                {
                    "effect_status": status.value,
                    "backend_invoked": False,
                    "reason": "task cancelled before backend execution",
                }
            ),
        )
        effect_ops.settle_unexecuted_tx(
            resources,
            connection,
            effect,
            call,
            result,
            status=status,
            expected_version=effect.version,
            result=result,
        )
    if request.status is ControlStatus.REQUESTED:
        request = _settle_control_tx(
            resources, connection, request.id, ControlStatus.ACKNOWLEDGED, request.version
        )
    request = _settle_control_tx(
        resources, connection, request.id, ControlStatus.SETTLED, request.version
    )
    task.transition(TaskStatus.CANCELLED)
    task.report = (
        task.report.model_copy(update={"summary": "task cancelled"})
        if task.report
        else TaskReport(summary="task cancelled")
    )
    terminal = task.model_copy(
        update={
            "version": task.version + 1,
            "runtime_condition": TaskRuntimeCondition.ENDED,
        }
    )
    db_rows.write_task_row(resources, connection, terminal)
    if terminal.session_id:
        session = db_rows.require_session(resources, connection, terminal.session_id)
        if session.active_task_id == terminal.id:
            journal.journal(
                resources,
                connection,
                session.model_copy(update={"active_task_id": None, "version": session.version + 1}),
                event_type="task.updated",
                event_id=journal_event_id("task.updated", terminal.id, terminal.version),
                task_id=task.id,
                data={
                    "outcome": terminal.outcome.value,
                    "condition": terminal.runtime_condition.value,
                    "version": terminal.version,
                },
            )
    return terminal, request


def cancel_after_cleanup(
    resources: StoreResources,
    request: ControlRequest,
    guard: LeaseGuard,
) -> ControlRequest:
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, request.task_id)
        return _cancel_tx(resources, connection, task, request, lease_guard=guard)[1]


def needs_cancel_cleanup(resources: StoreResources, task: Task) -> bool:
    with connect(resources.path) as connection:
        return not _active_writer(resources, connection, task) and (
            (guards.cleanup_blocker(connection, task.id) or "").startswith(
                "managed command requires cleanup:"
            )
            or (task.error or "").startswith(
                (
                    "physical cleanup required:",
                    "managed command requires cleanup:",
                    WORKSPACE_IDENTITY_RECOVERY_PREFIX,
                )
            )
        )


def reopen_verified_controls(
    resources: StoreResources, connection: sqlite3.Connection, task_id: str
) -> None:
    """An old cleanup failure can be retried once its exact command is known to have stopped."""
    rows = connection.execute(
        "SELECT r.payload_json,c.id FROM control_requests r "
        "JOIN executions x ON x.task_id=r.task_id "
        "JOIN managed_commands c ON c.execution_id=x.id "
        "WHERE r.task_id=? AND r.status='cleanup_failed' AND c.status IN ('exited','terminated') "
        "AND json_extract(r.payload_json,'$.cleanup_info')="
        "'managed command requires cleanup: '||c.id",
        (task_id,),
    ).fetchall()
    for payload, command_id in rows:
        control = ControlRequest.model_validate_json(payload)
        reopened = control.model_copy(
            update={
                "status": ControlStatus.REQUESTED,
                "version": control.version + 1,
                "cleanup_info": f"verified stopped: {command_id}",
                "settled_at": None,
            }
        )
        connection.execute(
            "UPDATE control_requests SET status=?,version=?,payload_json=? WHERE id=?",
            (
                reopened.status.value,
                reopened.version,
                codec.redacted_json(resources, reopened),
                reopened.id,
            ),
        )
        task = db_rows.require_task(resources, connection, task_id)
        journal.append_once_tx(
            resources,
            connection,
            task,
            "control.cleanup_verified",
            reopened.id,
            {"control_id": reopened.id, "command_id": command_id},
        )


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
            event_id = journal_event_id("effect.recovery_required", unknown.id, unknown.version)
            if connection.execute(
                "SELECT 1 FROM session_events WHERE id=?", (event_id,)
            ).fetchone():
                return unknown, recovery_task
            event, _ = journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=event_id,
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
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, request.task_id)
        # Recheck ownership while holding the write lock. A new owner handles pending controls.
        if expected_version != task.version:
            prior = connection.execute(
                "SELECT id FROM control_requests WHERE id=? AND task_id=?",
                (request.id, task.id),
            ).fetchone()
            # A newer execution can win acquisition after the version was read. Keep the
            # cancel bound to the same active task and let that owner claim it.
            owner = _active_writer(resources, connection, task)
            if not prior and not (owner and task.version > expected_version):
                guards.check_version(task.id, task.version, expected_version)
        return _cancel_tx(resources, connection, task, request)[1]


def request_control(
    resources: StoreResources, request: ControlRequest, *, expected_version: int
) -> ControlRequest:
    safe = codec.redacted_model(resources, request, ControlRequest)
    with connect_write(resources.path) as connection:
        return _request_control_tx(resources, connection, safe, expected_version)


def _request_control_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    safe: ControlRequest,
    expected_version: int,
) -> ControlRequest:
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
        return _settle_control_tx(
            resources, connection, request_id, status, expected_version, cleanup_info
        )


def _settle_control_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    request_id: str,
    status: ControlStatus,
    expected_version: int,
    cleanup_info: str | None = None,
) -> ControlRequest:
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
        effect = db_rows.require_effect(resources, connection, safe.unknown_effect_id)
        if effect.task_id != task_id:
            raise RecoveryRequired(task_id, effect.id)
        if existing_row is not None:
            existing = RecoveryDisposition.model_validate_json(existing_row["payload_json"])
            if existing != safe and not (
                existing.kind is safe.kind
                and existing.decision_source == safe.decision_source
                and existing.evidence == safe.evidence
                and existing.unknown_effect_id == safe.unknown_effect_id
            ):
                raise RecoveryRequired(task_id, safe.unknown_effect_id)
            if existing.kind is RecoveryDispositionKind.CONFIRM_RESULT:
                saved = connection.execute(
                    "SELECT json_extract(payload_json,'$.data.confirmed_result') "
                    "FROM session_events WHERE id=?",
                    (journal_event_id("recovery.resolved", existing.id, existing.kind.value),),
                ).fetchone()
                if not saved or saved[0] is None:
                    saved = connection.execute(
                        "SELECT result_json FROM tool_calls WHERE task_id=? AND call_id=?",
                        (task.id, effect.provider_call_id),
                    ).fetchone()
                if (
                    safe_call is None
                    or safe_call.id != effect.provider_call_id
                    or not saved
                    or ToolResult.model_validate_json(saved[0]) != safe_result
                ):
                    raise RecoveryRequired(task_id, effect.id)
            return task
        guards.check_version(task_id, task.version, expected_version)
        if effect.status is not EffectStatus.UNKNOWN:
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
        if (
            safe.kind is not RecoveryDispositionKind.ABANDON
            and task.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
            and not guards.can_repair_tool_tail(connection, task.id)
        ):
            raise RecoveryRequired(task.id)
        if safe_call is not None and safe_result is not None and effect.result_ref is None:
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
        if safe.kind is RecoveryDispositionKind.CREATE_RETRY:
            if effect.result_ref is None:
                pair_claimed_effect_tx(resources, connection, task, effect)
            _retry_input(resources, connection, task, effect, safe)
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
        updated = task
        if safe.kind is RecoveryDispositionKind.ABANDON:
            updated, _ = _cancel_tx(
                resources,
                connection,
                task,
                ControlRequest(
                    id=journal_event_id("recover.abandon", safe.id, 1),
                    task_id=task.id,
                    kind=ControlKind.CANCEL,
                ),
            )
        elif task.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED:
            updated = task.model_copy(
                update={
                    "runtime_condition": target,
                    "version": task.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            db_rows.write_task_row(resources, connection, updated)
        if task.session_id is not None:
            session = db_rows.require_session(resources, connection, task.session_id)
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
                    **(
                        {"confirmed_result": safe_result.model_dump(mode="json")}
                        if safe_result
                        else {}
                    ),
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
