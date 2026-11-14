"""Transactional event sequencing and checkpoint event cursor updates."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import patchloop.persistence.codec as codec
import patchloop.persistence.rows as db_rows
from patchloop.domain import Task
from patchloop.events import (
    SessionEvent,
    journal_event_id,
)
from patchloop.execution.models import (
    Approval,
    Effect,
)
from patchloop.execution.policy import (
    ApprovalGrant,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    ProviderAttemptRecord,
    StateConsistencyError,
)
from patchloop.session.models import Session


def journal_grant(
    resources: StoreResources, connection: sqlite3.Connection, grant: ApprovalGrant, event_type: str
) -> None:
    row = connection.execute(
        "SELECT payload_json FROM approvals WHERE id = ?", (grant.source_approval_id,)
    ).fetchone()
    if row is None:
        raise KeyError("grant source approval is missing")
    approval = Approval.model_validate_json(row[0])
    effect = db_rows.require_effect(resources, connection, approval.effect_id)
    task = db_rows.require_task(resources, connection, effect.task_id)
    if task.session_id is not None:
        journal(
            resources,
            connection,
            db_rows.require_session(resources, connection, task.session_id),
            event_id=journal_event_id(event_type, grant.id, grant.version),
            event_type=event_type,
            task_id=task.id,
            data={"grant": grant.model_dump(mode="json")},
        )


def journal_provider_attempt(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task_id: str,
    attempt: ProviderAttemptRecord,
    event_type: str,
) -> None:
    task = db_rows.require_task(resources, connection, task_id)
    if task.session_id is None:
        return
    journal(
        resources,
        connection,
        db_rows.require_session(resources, connection, task.session_id),
        event_id=journal_event_id(event_type, attempt.attempt_id, attempt.ordinal),
        event_type=event_type,
        task_id=task.id,
        data={
            "request_id": attempt.request_id,
            "attempt_id": attempt.attempt_id,
            "ordinal": attempt.ordinal,
            "status": attempt.status.value,
            "usage_status": attempt.usage_status.value,
        },
    )


def journal_policy(
    resources: StoreResources,
    connection: sqlite3.Connection,
    effect: Effect,
    data: dict[str, object],
    phase: str,
) -> None:
    task = db_rows.require_task(resources, connection, effect.task_id)
    if task.session_id is not None:
        journal(
            resources,
            connection,
            db_rows.require_session(resources, connection, task.session_id),
            event_id=journal_event_id("policy.evaluated", effect.id, phase),
            event_type="policy.evaluated",
            task_id=task.id,
            data={"effect_id": effect.id, "phase": phase, "evaluation": data},
        )


def insert_event_row(
    resources: StoreResources, connection: sqlite3.Connection, event: SessionEvent
) -> None:
    connection.execute(
        """
        INSERT INTO session_events (
            id, session_id, sequence, type, task_id, trace_id,
            created_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event.id,
            event.session_id,
            event.sequence,
            event.type,
            event.task_id,
            event.trace_id,
            event.timestamp.isoformat(),
            codec.redacted_json(resources, event),
        ),
    )


def journal(
    resources: StoreResources,
    connection: sqlite3.Connection,
    session: Session,
    *,
    event_id: str,
    event_type: str,
    task_id: str | None = None,
    trace_id: str | None = None,
    data: dict[str, object] | None = None,
) -> tuple[SessionEvent, Session]:
    event = SessionEvent(
        id=event_id,
        session_id=session.id,
        type=event_type,
        task_id=task_id,
        trace_id=trace_id,
        sequence=session.event_sequence + 1,
        data={} if data is None else data,
    )
    insert_event_row(resources, connection, event)
    updated = session.model_copy(
        update={"event_sequence": event.sequence, "updated_at": datetime.now(UTC)}
    )
    db_rows.write_session_row(resources, connection, updated)
    return event, updated


def append_once_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task: Task,
    event_type: str,
    source: str,
    data: dict[str, object],
) -> SessionEvent | None:
    if task.session_id is None:
        return None
    session = db_rows.require_session(resources, connection, task.session_id)
    event_id = journal_event_id(event_type, task.id, source)
    row = connection.execute(
        "SELECT payload_json FROM session_events WHERE id=?", (event_id,)
    ).fetchone()
    if row is not None:
        event = SessionEvent.model_validate_json(row[0])
        safe_data = resources.continuation_codec.to_storage(data)
        if (
            event.session_id != session.id
            or event.task_id != task.id
            or event.type != event_type
            or event.data != safe_data
        ):
            raise StateConsistencyError(
                "session event identity conflict", task_id=task.id, event_id=event_id
            )
        return event
    event, _ = journal(
        resources,
        connection,
        session,
        event_id=event_id,
        event_type=event_type,
        task_id=task.id,
        data=data,
    )
    return event


def journal_approval(
    resources: StoreResources, connection: sqlite3.Connection, approval: Approval, event_type: str
) -> None:
    effect = db_rows.require_effect(resources, connection, approval.effect_id)
    task = db_rows.require_task(resources, connection, effect.task_id)
    if task.session_id is None:
        return
    journal(
        resources,
        connection,
        db_rows.require_session(resources, connection, task.session_id),
        event_id=journal_event_id(event_type, approval.id, approval.version),
        event_type=event_type,
        task_id=task.id,
        data={
            "approval_id": approval.id,
            "effect_id": effect.id,
            "status": approval.status.value,
            "supersedes_approval_id": approval.supersedes_approval_id,
            "scope_kind": approval.scope_kind.value,
            "grant_id": approval.grant_id,
            "policy_version": approval.policy_version,
            "config_version": approval.config_version,
            "resource_summary": approval.resource_summary,
        },
    )


def advance_checkpoint_event_cursor(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task_id: str,
    sequence: int,
    *,
    completed_effect_id: str | None = None,
) -> None:
    row = connection.execute(
        "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task_id,)
    ).fetchone()
    if row is None:
        return
    payload = json.loads(row["payload_json"])
    payload["event_sequence"] = sequence
    if completed_effect_id is not None:
        payload["pending_effect_ids"] = [
            effect_id
            for effect_id in payload.get("pending_effect_ids", [])
            if effect_id != completed_effect_id
        ]
    payload["updated_at"] = datetime.now(UTC).isoformat()
    connection.execute(
        """
        UPDATE checkpoints SET payload_json = ?, updated_at = ? WHERE task_id = ?
        """,
        (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            payload["updated_at"],
            task_id,
        ),
    )


def insert_effect_tx(
    resources: StoreResources, connection: sqlite3.Connection, effect: Effect
) -> None:
    db_rows.insert_effect_row(resources, connection, effect)
    if effect.policy_evaluation is not None:
        journal_policy(
            resources,
            connection,
            effect,
            effect.policy_evaluation.model_dump(mode="json"),
            "prepared",
        )
