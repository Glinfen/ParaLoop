"""Shared row readers and writers; connection ownership stays with the caller."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from pydantic import ValidationError

import patchloop.persistence.codec as codec
import patchloop.persistence.journal as journal
from patchloop.domain import (
    Task,
    ToolCall,
    ToolResult,
)
from patchloop.execution.models import (
    Approval,
    Effect,
    Execution,
    ExecutionStatus,
    WorkspaceLease,
)
from patchloop.execution.policy import (
    ApprovalGrant,
)
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseLost,
    ProviderAttemptRecord,
    ProviderAttemptStatus,
    ProviderRequestConflict,
    ProviderRequestRecord,
)
from patchloop.providers.continuation import (
    ContinuationUnavailable,
)
from patchloop.session.models import Session, Turn
from patchloop.storage import TaskNotFoundError


def insert_tool_result_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task_id: str,
    call: ToolCall,
    result: ToolResult,
    *,
    ignore_existing: bool = False,
) -> None:
    """Commit a receipt and its ordered next-step inbox references on one connection."""
    statement = """
        INSERT INTO tool_calls (call_id, task_id, call_json, result_json, completed_at)
        VALUES (?, ?, ?, ?, ?)
    """
    if ignore_existing:
        statement += " ON CONFLICT(task_id, call_id) DO NOTHING"
    inserted = connection.execute(
        statement,
        (
            call.id,
            task_id,
            codec.redacted_json(resources, call),
            codec.redacted_json(resources, result),
            datetime.now(UTC).isoformat(),
        ),
    )
    if inserted.rowcount == 0:
        # The original receipt owns its inbox entries, even on the legacy retry path.
        return

    task = require_task(resources, connection, task_id)
    if task.session_id is not None:
        effect = connection.execute(
            "SELECT e.batch_position, s.step_index FROM effects e JOIN agent_steps s "
            "ON e.task_id=s.task_id AND e.step_id=json_extract(s.payload_json,'$.id') "
            "WHERE e.task_id=? AND e.provider_call_id=? ORDER BY s.step_index DESC LIMIT 1",
            (task_id, call.id),
        ).fetchone()
        if effect:
            step, position = effect["step_index"], effect["batch_position"]
        else:
            row = connection.execute(
                "SELECT MAX(step_index) FROM agent_steps WHERE task_id=?", (task_id,)
            ).fetchone()
            step, position = row[0] or 0, 0
        journal.append_once_tx(
            resources,
            connection,
            task,
            "tool/result",
            call.id,
            {"step": step, "position": position, "call_id": call.id, "success": result.success},
        )
        for ordinal, item in enumerate(result.additional_contexts):
            journal.append_once_tx(
                resources,
                connection,
                task,
                "inbox/queued",
                codec.canonical_payload([call.id, item.source, ordinal]),
                {
                    "step": step,
                    "available_step": step + 1,
                    "position": position,
                    "call_id": call.id,
                    "source": item.source,
                    "ordinal": ordinal,
                },
            )


def write_grant(connection: sqlite3.Connection, grant: ApprovalGrant) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO approval_grants VALUES (?, ?, ?, ?, ?, ?)",
        (
            grant.id,
            grant.workspace_ref,
            grant.session_id,
            grant.status,
            grant.version,
            grant.model_dump_json(),
        ),
    )


def require_grant(
    resources: StoreResources, connection: sqlite3.Connection, grant_id: str
) -> ApprovalGrant:
    row = connection.execute(
        "SELECT payload_json FROM approval_grants WHERE id = ?", (grant_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"grant not found: {grant_id}")
    grant = ApprovalGrant.model_validate_json(row[0])
    expired = grant.expire()
    if expired != grant:
        write_grant(connection, expired)
        journal.journal_grant(resources, connection, expired, "approval.expired")
    return expired


def provider_request_row(
    resources: StoreResources, connection: sqlite3.Connection, request_id: str
) -> ProviderRequestRecord | None:
    row = connection.execute(
        """
        SELECT payload_json, response_json, response_sha256, status
        FROM provider_requests WHERE id = ?
        """,
        (request_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        record = ProviderRequestRecord.model_validate_json(row["payload_json"])
    except ValidationError as exc:
        raise ProviderRequestConflict(request_id, "stored provider request is invalid") from exc
    if record.status.value != row["status"] or record.response_sha256 != row["response_sha256"]:
        raise ProviderRequestConflict(
            request_id, "stored provider request projection is inconsistent"
        )
    if record.response is None:
        if row["response_json"] is not None:
            raise ProviderRequestConflict(request_id, "unexpected stored provider response")
    else:
        encoded = codec.canonical_payload(record.response.model_dump(mode="json"))
        if row["response_json"] != encoded:
            raise ProviderRequestConflict(
                request_id, "stored provider response projection is inconsistent"
            )
        if resources.continuation_codec.response_digest(record.response) != record.response_sha256:
            raise ContinuationUnavailable("stored provider response failed integrity check")
    return record


def write_provider_request(
    resources: StoreResources, connection: sqlite3.Connection, record: ProviderRequestRecord
) -> None:
    safe = codec.redacted_model(resources, record, ProviderRequestRecord)
    response_json = (
        None
        if safe.response is None
        else codec.canonical_payload(safe.response.model_dump(mode="json"))
    )
    connection.execute(
        """
        INSERT INTO provider_requests (
            id, task_id, purpose, step_index, epoch_generation, input_revision,
            binding_fingerprint, input_digest, status, response_json, response_sha256,
            usage_json, created_at, updated_at, payload_json
            , compression_part
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            status = excluded.status,
            response_json = excluded.response_json,
            response_sha256 = excluded.response_sha256,
            usage_json = excluded.usage_json,
            updated_at = excluded.updated_at,
            payload_json = excluded.payload_json
        """,
        (
            safe.request_id,
            safe.task_id,
            safe.purpose.value,
            safe.step_index,
            safe.epoch_generation,
            safe.input_revision,
            safe.binding_fingerprint,
            safe.input_digest,
            safe.status.value,
            response_json,
            safe.response_sha256,
            None
            if safe.usage is None
            else codec.canonical_payload(safe.usage.model_dump(mode="json")),
            safe.created_at.isoformat(),
            safe.updated_at.isoformat(),
            codec.redacted_json(resources, safe),
            safe.compression_part,
        ),
    )


def provider_attempt_row(
    resources: StoreResources, connection: sqlite3.Connection, attempt_id: str
) -> ProviderAttemptRecord | None:
    row = connection.execute(
        "SELECT payload_json, status FROM provider_attempts WHERE id = ?", (attempt_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        record = ProviderAttemptRecord.model_validate_json(row["payload_json"])
    except ValidationError as exc:
        raise ProviderRequestConflict(attempt_id, "stored provider attempt is invalid") from exc
    if record.status.value != row["status"]:
        raise ProviderRequestConflict(
            attempt_id, "stored provider attempt projection is inconsistent"
        )
    return record


def provider_attempts_for_request(
    resources: StoreResources, connection: sqlite3.Connection, request_id: str
) -> list[ProviderAttemptRecord]:
    rows = connection.execute(
        """
        SELECT payload_json FROM provider_attempts
        WHERE provider_request_id = ? ORDER BY ordinal
        """,
        (request_id,),
    ).fetchall()
    return [ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows]


def active_provider_attempt(
    resources: StoreResources, connection: sqlite3.Connection, request_id: str, execution_id: str
) -> ProviderAttemptRecord | None:
    return next(
        (
            attempt
            for attempt in reversed(
                provider_attempts_for_request(resources, connection, request_id)
            )
            if attempt.execution_id == execution_id
            and attempt.status is ProviderAttemptStatus.RUNNING
        ),
        None,
    )


def write_provider_attempt(
    resources: StoreResources, connection: sqlite3.Connection, record: ProviderAttemptRecord
) -> None:
    safe = codec.redacted_model(resources, record, ProviderAttemptRecord)
    connection.execute(
        """
        INSERT INTO provider_attempts (
            id, provider_request_id, execution_id, ordinal, status, started_at,
            finished_at, error_kind, usage_status, budget_reservation_usd, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            status = excluded.status,
            finished_at = excluded.finished_at,
            error_kind = excluded.error_kind,
            usage_status = excluded.usage_status,
            budget_reservation_usd = excluded.budget_reservation_usd,
            payload_json = excluded.payload_json
        """,
        (
            safe.attempt_id,
            safe.request_id,
            safe.execution_id,
            safe.ordinal,
            safe.status.value,
            safe.started_at.isoformat(),
            None if safe.finished_at is None else safe.finished_at.isoformat(),
            safe.error_kind,
            safe.usage_status.value,
            safe.budget_reservation_usd,
            codec.redacted_json(resources, safe),
        ),
    )


def same_turn_submission(existing: Turn, requested: Turn) -> bool:
    return (
        existing.role is requested.role
        and existing.content == requested.content
        and existing.resource_refs == requested.resource_refs
        and (requested.task_id is None or existing.task_id == requested.task_id)
    )


def task_row(connection: sqlite3.Connection, task_id: str) -> Task | None:
    row = connection.execute("SELECT payload_json FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return None if row is None else codec._decode_task_payload(row["payload_json"])


def require_task(resources: StoreResources, connection: sqlite3.Connection, task_id: str) -> Task:
    task = task_row(connection, task_id)
    if task is None:
        raise TaskNotFoundError(task_id)
    return task


def session_row(connection: sqlite3.Connection, session_id: str) -> Session | None:
    row = connection.execute(
        "SELECT payload_json FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    return None if row is None else Session.model_validate_json(row["payload_json"])


def require_session(
    resources: StoreResources, connection: sqlite3.Connection, session_id: str
) -> Session:
    session = session_row(connection, session_id)
    if session is None:
        raise KeyError(f"session not found: {session_id}")
    return session


def turn_by_submission(
    connection: sqlite3.Connection, session_id: str, client_submission_id: str
) -> Turn | None:
    row = connection.execute(
        """
        SELECT payload_json FROM turns
        WHERE session_id = ? AND client_submission_id = ?
        """,
        (session_id, client_submission_id),
    ).fetchone()
    return None if row is None else Turn.model_validate_json(row["payload_json"])


def insert_session_row(
    resources: StoreResources, connection: sqlite3.Connection, session: Session
) -> None:
    connection.execute(
        """
        INSERT INTO sessions (
            id, workspace_ref, status, active_task_id, config_version,
            version, event_sequence, created_at, updated_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session.id,
            session.workspace_ref,
            session.status.value,
            session.active_task_id,
            session.config_version,
            session.version,
            session.event_sequence,
            session.created_at.isoformat(),
            session.updated_at.isoformat(),
            codec.redacted_json(resources, session),
        ),
    )


def write_session_row(
    resources: StoreResources, connection: sqlite3.Connection, session: Session
) -> None:
    connection.execute(
        """
        UPDATE sessions SET
            workspace_ref = ?, status = ?, active_task_id = ?, config_version = ?,
            version = ?, event_sequence = ?, created_at = ?, updated_at = ?,
            payload_json = ?
        WHERE id = ?
        """,
        (
            session.workspace_ref,
            session.status.value,
            session.active_task_id,
            session.config_version,
            session.version,
            session.event_sequence,
            session.created_at.isoformat(),
            session.updated_at.isoformat(),
            codec.redacted_json(resources, session),
            session.id,
        ),
    )


def write_task_row(resources: StoreResources, connection: sqlite3.Connection, task: Task) -> None:
    cursor = connection.execute(
        """
        UPDATE tasks SET
            status = ?, payload_json = ?, updated_at = ?, session_id = ?,
            outcome = ?, runtime_condition = ?, version = ?
        WHERE id = ?
        """,
        (
            task.status,
            codec.redacted_json(resources, task),
            task.updated_at.isoformat(),
            task.session_id,
            task.outcome.value,
            task.runtime_condition.value,
            task.version,
            task.id,
        ),
    )
    if cursor.rowcount != 1:
        raise TaskNotFoundError(task.id)


def insert_execution_row(
    resources: StoreResources, connection: sqlite3.Connection, execution: Execution
) -> None:
    connection.execute(
        """
        INSERT INTO executions (
            id, session_id, task_id, owner_id, lease_token, generation,
            lease_expires_at, status, version, created_at, updated_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            execution.id,
            execution.session_id,
            execution.task_id,
            execution.owner_id,
            execution.lease_token,
            execution.generation,
            None if execution.lease_expires_at is None else execution.lease_expires_at.isoformat(),
            execution.status.value,
            execution.version,
            execution.created_at.isoformat(),
            execution.updated_at.isoformat(),
            codec.redacted_json(resources, execution),
        ),
    )


def write_execution_row(
    resources: StoreResources, connection: sqlite3.Connection, execution: Execution
) -> None:
    cursor = connection.execute(
        """
        UPDATE executions SET
            owner_id = ?, lease_token = ?, generation = ?, lease_expires_at = ?,
            status = ?, version = ?, updated_at = ?, payload_json = ?
        WHERE id = ?
        """,
        (
            execution.owner_id,
            execution.lease_token,
            execution.generation,
            None if execution.lease_expires_at is None else execution.lease_expires_at.isoformat(),
            execution.status.value,
            execution.version,
            execution.updated_at.isoformat(),
            codec.redacted_json(resources, execution),
            execution.id,
        ),
    )
    if cursor.rowcount != 1:
        raise LeaseLost(execution.task_id)


def expire_execution_row(
    resources: StoreResources, connection: sqlite3.Connection, execution: Execution, now: datetime
) -> None:
    if execution.status not in {
        ExecutionStatus.CLAIMED,
        ExecutionStatus.RUNNING,
        ExecutionStatus.WAITING_FOR_APPROVAL,
        ExecutionStatus.PAUSED,
    }:
        return
    write_execution_row(
        resources,
        connection,
        execution.model_copy(
            update={
                "status": ExecutionStatus.RELEASED,
                "version": execution.version + 1,
                "updated_at": now,
            }
        ),
    )


def workspace_lease_from_row(row: sqlite3.Row) -> WorkspaceLease:
    return WorkspaceLease(
        workspace_id=str(row["workspace_id"]),
        repository_path=str(row["repository_path"]),
        session_id=str(row["session_id"]),
        task_id=str(row["task_id"]),
        execution_id=str(row["execution_id"]),
        owner_id=str(row["owner_id"]),
        lease_token=str(row["token"]),
        generation=int(row["generation"]),
        lease_expires_at=datetime.fromisoformat(row["lease_expires_at"])
        if row["lease_expires_at"]
        else None,
        acquired_at=datetime.fromisoformat(str(row["acquired_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
    )


def write_workspace_lease_row(
    resources: StoreResources, connection: sqlite3.Connection, lease: WorkspaceLease
) -> None:
    cursor = connection.execute(
        """
        UPDATE workspace_leases SET
            lease_expires_at = ?, updated_at = ?
        WHERE workspace_id = ? AND execution_id = ? AND owner_id = ?
            AND token = ? AND generation = ?
        """,
        (
            None if lease.lease_expires_at is None else lease.lease_expires_at.isoformat(),
            lease.updated_at.isoformat(),
            lease.workspace_id,
            lease.execution_id,
            lease.owner_id,
            lease.lease_token,
            lease.generation,
        ),
    )
    if cursor.rowcount != 1:
        raise LeaseLost(lease.workspace_id)


def effect_row(connection: sqlite3.Connection, effect_id: str) -> Effect | None:
    row = connection.execute(
        "SELECT payload_json FROM effects WHERE id = ?", (effect_id,)
    ).fetchone()
    return None if row is None else Effect.model_validate_json(row["payload_json"])


def require_effect(
    resources: StoreResources, connection: sqlite3.Connection, effect_id: str
) -> Effect:
    effect = effect_row(connection, effect_id)
    if effect is None:
        raise KeyError(f"effect not found: {effect_id}")
    return effect


def effect_by_id_or_identity(
    resources: StoreResources, connection: sqlite3.Connection, effect: Effect
) -> Effect | None:
    row = connection.execute(
        """
        SELECT payload_json FROM effects
        WHERE id = ? OR (task_id = ? AND step_id = ? AND batch_position = ?)
        LIMIT 1
        """,
        (effect.id, effect.task_id, effect.step_id, effect.batch_position),
    ).fetchone()
    return None if row is None else Effect.model_validate_json(row["payload_json"])


def write_effect_row(
    resources: StoreResources, connection: sqlite3.Connection, effect: Effect
) -> None:
    cursor = connection.execute(
        """
        UPDATE effects SET
            status = ?, approval_id = ?, version = ?, updated_at = ?, payload_json = ?
        WHERE id = ?
        """,
        (
            effect.status.value,
            effect.approval_id,
            effect.version,
            effect.updated_at.isoformat(),
            codec.redacted_json(resources, effect),
            effect.id,
        ),
    )
    if cursor.rowcount != 1:
        raise KeyError(f"effect not found: {effect.id}")


def insert_approval_row(
    resources: StoreResources, connection: sqlite3.Connection, approval: Approval
) -> None:
    connection.execute(
        """
        INSERT INTO approvals (
            id, effect_id, status, decision_source, decided_at,
            version, created_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            approval.id,
            approval.effect_id,
            approval.status.value,
            approval.decision_source,
            None if approval.decided_at is None else approval.decided_at.isoformat(),
            approval.version,
            approval.created_at.isoformat(),
            codec.redacted_json(resources, approval),
        ),
    )


def write_approval_row(
    resources: StoreResources, connection: sqlite3.Connection, approval: Approval
) -> None:
    cursor = connection.execute(
        """
        UPDATE approvals SET
            status = ?, decision_source = ?, decided_at = ?,
            version = ?, payload_json = ?
        WHERE id = ?
        """,
        (
            approval.status.value,
            approval.decision_source,
            None if approval.decided_at is None else approval.decided_at.isoformat(),
            approval.version,
            codec.redacted_json(resources, approval),
            approval.id,
        ),
    )
    if cursor.rowcount != 1:
        raise KeyError(f"approval not found: {approval.id}")


def insert_task_row(resources: StoreResources, connection: sqlite3.Connection, task: Task) -> None:
    connection.execute(
        """
        INSERT INTO tasks (
            id, status, payload_json, updated_at,
            session_id, outcome, runtime_condition, version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task.id,
            task.status,
            codec.redacted_json(resources, task),
            task.updated_at.isoformat(),
            task.session_id,
            task.outcome.value,
            task.runtime_condition.value,
            task.version,
        ),
    )


def insert_effect_row(
    resources: StoreResources, connection: sqlite3.Connection, effect: Effect
) -> None:
    connection.execute(
        """
        INSERT INTO effects (
            id, task_id, step_id, batch_position, provider_call_id,
            retry_of_effect_id, status, approval_id, version,
            created_at, updated_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            effect.id,
            effect.task_id,
            effect.step_id,
            effect.batch_position,
            effect.provider_call_id,
            effect.retry_of_effect_id,
            effect.status.value,
            effect.approval_id,
            effect.version,
            effect.created_at.isoformat(),
            effect.updated_at.isoformat(),
            codec.redacted_json(resources, effect),
        ),
    )


def require_task_note(
    connection: sqlite3.Connection, task_id: str, note_id: str, revision: int | None = None
) -> TaskNoteContentV1:
    if revision is None:
        row = connection.execute(
            """SELECT payload_json FROM task_note_revisions WHERE task_id = ?
            AND note_id = ? ORDER BY revision DESC LIMIT 1""",
            (task_id, note_id),
        ).fetchone()
    else:
        row = connection.execute(
            """SELECT payload_json FROM task_note_revisions WHERE task_id = ?
            AND note_id = ? AND revision = ?""",
            (task_id, note_id, revision),
        ).fetchone()
    if row is None:
        raise KeyError(f"note:{note_id}:{revision}")
    return TaskNoteContentV1.model_validate_json(row["payload_json"])
