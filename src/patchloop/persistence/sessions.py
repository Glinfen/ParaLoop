"""Session, turn, task, step and artifact operations."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.history as history
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as db_rows
from patchloop.context.presentation import semantic_hash
from patchloop.domain import (
    AgentStep,
    SessionStatus,
    Task,
    TaskOutcome,
)
from patchloop.events import (
    SessionEvent,
    journal_event_id,
)
from patchloop.persistence.projects import guard_task_start
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseConflict,
    LeaseGuard,
    LeaseLost,
    StaleVersion,
    SubmissionConflict,
)
from patchloop.session.models import Session, Turn, TurnRole
from patchloop.sqlite_support import (
    connect,
    connect_write,
)
from patchloop.storage import TaskNotFoundError


def save_task(
    resources: StoreResources, task: Task, *, lease_guard: LeaseGuard | None = None
) -> None:
    with connect_write(resources.path) as connection:
        guards.assert_legacy_write_guard(resources, connection, task.id, lease_guard)
        existing = connection.execute(
            "SELECT payload_json FROM tasks WHERE id = ?", (task.id,)
        ).fetchone()
        if existing is not None:
            guards.validate_task_optimization(
                codec._decode_task_payload(existing["payload_json"]),
                task,
            )
            guards.validate_plan_snapshot(
                codec._decode_task_payload(existing["payload_json"]), task
            )
        connection.execute(
            """
            INSERT INTO tasks (
                id, status, payload_json, updated_at,
                session_id, outcome, runtime_condition, version
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at,
                session_id = excluded.session_id,
                outcome = excluded.outcome,
                runtime_condition = excluded.runtime_condition,
                version = excluded.version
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


def get_task(resources: StoreResources, task_id: str) -> Task:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    if row is None:
        raise TaskNotFoundError(task_id)
    return codec._decode_task_payload(row["payload_json"])


def record_step(
    resources: StoreResources, step: AgentStep, *, lease_guard: LeaseGuard | None = None
) -> None:
    with connect_write(resources.path) as connection:
        return _record_step_tx(resources, connection, step, lease_guard=lease_guard)


def _record_step_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    step: AgentStep,
    *,
    lease_guard: LeaseGuard | None,
) -> None:
    guards.assert_legacy_write_guard(resources, connection, step.task_id, lease_guard)
    connection.execute(
        """
        INSERT INTO agent_steps (task_id, step_index, payload_json)
        VALUES (?, ?, ?)
        ON CONFLICT(task_id, step_index) DO UPDATE SET
            payload_json = excluded.payload_json
        """,
        (step.task_id, step.index, codec.redacted_json(resources, step)),
    )


def list_steps(resources: StoreResources, task_id: str) -> list[AgentStep]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT payload_json FROM agent_steps
            WHERE task_id = ? ORDER BY step_index
            """,
            (task_id,),
        ).fetchall()
    return [AgentStep.model_validate_json(row["payload_json"]) for row in rows]


def record_artifact(
    resources: StoreResources, task_id: str, path: Path, *, lease_guard: LeaseGuard | None = None
) -> None:
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
        if task.outcome is TaskOutcome.ACTIVE or lease_guard is not None:
            guards.assert_legacy_write_guard(resources, connection, task_id, lease_guard)
        connection.execute(
            """
            INSERT INTO artifacts (task_id, name, path, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(task_id, name) DO UPDATE SET
                path = excluded.path,
                created_at = excluded.created_at
            """,
            (task_id, path.name, str(path), datetime.now(UTC).isoformat()),
        )


def list_artifacts(resources: StoreResources, task_id: str) -> list[Path]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            "SELECT path FROM artifacts WHERE task_id = ? ORDER BY name",
            (task_id,),
        ).fetchall()
    return [Path(row["path"].replace("\\", "/")) for row in rows]


def delete_task(resources: StoreResources, task_id: str) -> None:
    """Delete runtime and memory state through SQLite foreign-key cascades."""

    with connect(resources.path) as connection:
        cursor = connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    if cursor.rowcount == 0:
        raise TaskNotFoundError(task_id)


def create_session(resources: StoreResources, session: Session) -> Session:
    safe = codec.redacted_session(resources, session)
    with connect_write(resources.path) as connection:
        if db_rows.session_row(connection, safe.id) is not None:
            raise ValueError(f"session already exists: {safe.id}")
        db_rows.insert_session_row(resources, connection, safe)
        _, safe = journal.journal(
            resources,
            connection,
            safe,
            event_id=journal_event_id("session.created", safe.id, safe.version),
            event_type="session.created",
            data={"workspace_ref": safe.workspace_ref},
        )
        return safe


def list_sessions(resources: StoreResources, workspace_ref: str | None = None) -> list[Session]:
    query = "SELECT payload_json FROM sessions"
    parameters: tuple[str, ...] = ()
    if workspace_ref is not None:
        query += " WHERE workspace_ref = ?"
        parameters = (workspace_ref,)
    query += " ORDER BY created_at, id"
    with connect(resources.path) as connection:
        rows = connection.execute(query, parameters).fetchall()
    return [Session.model_validate_json(row["payload_json"]) for row in rows]


def get_session(resources: StoreResources, session_id: str) -> Session:
    with connect(resources.path) as connection:
        session = db_rows.session_row(connection, session_id)
    if session is None:
        raise KeyError(f"session not found: {session_id}")
    return session


def close_session(resources: StoreResources, session_id: str, *, expected_version: int) -> Session:
    with connect_write(resources.path) as connection:
        session = db_rows.require_session(resources, connection, session_id)
        if session.version != expected_version:
            raise StaleVersion(session_id, expected_version, session.version)
        if session.active_task_id is not None:
            raise ValueError("cannot close a session with an active task")
        closed = session.model_copy(
            update={
                "status": SessionStatus.CLOSED,
                "version": session.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        _, closed = journal.journal(
            resources,
            connection,
            closed,
            event_id=journal_event_id("session.closed", closed.id, closed.version),
            event_type="session.closed",
        )
        return closed


def append_turn(
    resources: StoreResources,
    turn: Turn,
    *,
    expected_version: int | None = None,
    expected_task_id: str | None = None,
) -> Turn:
    safe = codec.redacted_turn(resources, turn)
    with connect_write(resources.path) as connection:
        return _append_turn_tx(
            resources,
            connection,
            safe,
            expected_version=expected_version,
            expected_task_id=expected_task_id,
        )


def _append_turn_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    safe: Turn,
    *,
    expected_version: int | None,
    expected_task_id: str | None = None,
) -> Turn:
    session = db_rows.require_session(resources, connection, safe.session_id)
    if session.status is SessionStatus.CLOSED and expected_task_id is None:
        raise ValueError("cannot append a turn to a closed session")
    if safe.client_submission_id is not None:
        existing = db_rows.turn_by_submission(
            connection, safe.session_id, safe.client_submission_id
        )
        if existing is not None:
            if db_rows.same_turn_submission(existing, safe) and expected_task_id in (
                None,
                existing.task_id,
            ):
                return existing
            raise SubmissionConflict(session.id, safe.client_submission_id)
    if expected_task_id is not None and (
        session.status is SessionStatus.CLOSED
        or session.active_task_id != expected_task_id
        or safe.task_id not in (None, expected_task_id)
    ):
        raise ValueError("session has no active task for this delivery; launch a follow-up task")
    if expected_version is not None and session.version != expected_version:
        raise StaleVersion(session.id, expected_version, session.version)
    if safe.task_id is not None:
        task = db_rows.require_task(resources, connection, safe.task_id)
        if task.session_id != session.id:
            raise ValueError("turn task does not belong to its session")
    sequence = int(
        connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM turns WHERE session_id = ?",
            (safe.session_id,),
        ).fetchone()[0]
    )
    assigned = safe.model_copy(
        update={
            "sequence": sequence,
            "task_id": safe.task_id or session.active_task_id,
        }
    )
    connection.execute(
        """
        INSERT INTO turns (
            id, session_id, task_id, sequence, client_submission_id,
            created_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            assigned.id,
            assigned.session_id,
            assigned.task_id,
            assigned.sequence,
            assigned.client_submission_id,
            assigned.created_at.isoformat(),
            codec.redacted_json(resources, assigned),
        ),
    )
    if assigned.task_id is not None and assigned.role.value == "user":
        task = db_rows.require_task(resources, connection, assigned.task_id)
        if task.execution.append_only_optimization == "layered_v1":
            history.append_history_tx(
                resources,
                connection,
                assigned.task_id,
                source_key=f"turn:{assigned.id}",
                kind="user_input",
                content=assigned.content,
                created_at=assigned.created_at,
                event_id=assigned.id,
            )
    _, _ = journal.journal(
        resources,
        connection,
        session.model_copy(
            update={
                "version": session.version + 1,
                "updated_at": datetime.now(UTC),
            }
        ),
        event_id=journal_event_id("turn.appended", assigned.id, assigned.sequence),
        event_type="turn.appended",
        task_id=assigned.task_id,
        data={"turn_id": assigned.id, "role": assigned.role.value},
    )
    return assigned


def list_turns(
    resources: StoreResources, session_id: str, *, after_sequence: int = 0
) -> list[Turn]:
    with connect(resources.path) as connection:
        db_rows.require_session(resources, connection, session_id)
        rows = connection.execute(
            """
            SELECT payload_json FROM turns
            WHERE session_id = ? AND sequence > ? ORDER BY sequence
            """,
            (session_id, after_sequence),
        ).fetchall()
    return [Turn.model_validate_json(row["payload_json"]) for row in rows]


def start_task(
    resources: StoreResources, session_id: str, task: Task, *, expected_version: int
) -> Task:
    safe = codec.redacted_task(resources, task)
    with connect_write(resources.path) as connection:
        session = db_rows.require_session(resources, connection, session_id)
        guard_task_start(connection, session_id, safe.id)
        if session.version != expected_version:
            raise StaleVersion(session_id, expected_version, session.version)
        if session.status is SessionStatus.CLOSED:
            raise ValueError("cannot start a task in a closed session")
        if session.active_task_id is not None:
            raise LeaseConflict(session_id, session.active_task_id)
        if safe.outcome is not TaskOutcome.ACTIVE:
            raise ValueError("a new session task must have an active outcome")
        if connection.execute("SELECT 1 FROM tasks WHERE id = ?", (safe.id,)).fetchone():
            raise ValueError(f"task already exists: {safe.id}")
        bound = safe.model_copy(update={"session_id": session_id})
        insert_task_tx(resources, connection, bound)
        _, _ = journal.journal(
            resources,
            connection,
            session.model_copy(
                update={
                    "active_task_id": bound.id,
                    "version": session.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            ),
            event_id=journal_event_id("task.started", bound.id, bound.version),
            event_type="task.started",
            task_id=bound.id,
            data={"outcome": bound.outcome.value, "condition": bound.runtime_condition.value},
        )
        return bound


def prepare_task_execution(resources: StoreResources, task: Task) -> Task:
    """Persist and Session-bind a legacy Task before ownership acquisition."""

    safe = codec.redacted_task(resources, task)
    with connect_write(resources.path) as connection:
        current = db_rows.task_row(connection, safe.id)
        if current is None:
            insert_task_tx(resources, connection, safe)
            current = safe
        if current.session_id is not None:
            session = db_rows.require_session(resources, connection, current.session_id)
            if session.active_task_id != current.id:
                raise LeaseConflict(session.id, session.active_task_id)
            return current
        session_id = f"runtime-session-{current.id}"
        runtime_session = db_rows.session_row(connection, session_id)
        if runtime_session is None:
            runtime_session = Session(
                id=session_id,
                workspace_ref=current.repository,
                active_task_id=current.id,
            )
            db_rows.insert_session_row(resources, connection, runtime_session)
        elif runtime_session.active_task_id not in {None, current.id}:
            raise LeaseConflict(runtime_session.id, runtime_session.active_task_id)
        bound = current.model_copy(
            update={
                "session_id": runtime_session.id,
                "version": current.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        db_rows.write_task_row(resources, connection, bound)
        if runtime_session.active_task_id is None:
            db_rows.write_session_row(
                resources,
                connection,
                runtime_session.model_copy(
                    update={
                        "active_task_id": bound.id,
                        "version": runtime_session.version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                ),
            )
        return bound


def create_task(resources: StoreResources, task: Task) -> Task:
    """Create a Task without the legacy upsert semantics."""

    safe = codec.redacted_task(resources, task)
    with connect_write(resources.path) as connection:
        if db_rows.task_row(connection, safe.id) is not None:
            raise ValueError(f"task already exists: {safe.id}")
        if safe.session_id is not None:
            session = db_rows.require_session(resources, connection, safe.session_id)
        insert_task_tx(resources, connection, safe)
        if safe.session_id is not None:
            journal.journal(
                resources,
                connection,
                session,
                event_id=journal_event_id("task.created", safe.id, safe.version),
                event_type="task.created",
                task_id=safe.id,
            )
    return safe


def update_task(
    resources: StoreResources,
    task: Task,
    *,
    expected_version: int,
    lease_guard: LeaseGuard | None = None,
) -> Task:
    """Conditionally replace a Task and fence stale writers."""

    safe = codec.redacted_task(resources, task)
    with connect_write(resources.path) as connection:
        return update_task_tx(
            resources, connection, safe, expected_version=expected_version, lease_guard=lease_guard
        )


def update_task_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    safe: Task,
    *,
    expected_version: int,
    lease_guard: LeaseGuard | None,
) -> Task:
    current = db_rows.require_task(resources, connection, safe.id)
    guards.check_version(safe.id, current.version, expected_version)
    if current.session_id is not None:
        if lease_guard is None:
            raise LeaseLost(current.id)
        guards.assert_guard(resources, connection, lease_guard)
    guards.validate_task_update(current, safe)
    updated = safe.model_copy(
        update={"version": current.version + 1, "updated_at": datetime.now(UTC)}
    )
    db_rows.write_task_row(resources, connection, updated)
    session: Session | None = None
    if updated.outcome is not TaskOutcome.ACTIVE and updated.session_id is not None:
        session = db_rows.require_session(resources, connection, updated.session_id)
        if session.active_task_id == updated.id:
            session = session.model_copy(
                update={
                    "active_task_id": None,
                    "version": session.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
    elif updated.session_id is not None:
        session = db_rows.require_session(resources, connection, updated.session_id)
    if session is not None:
        journal.journal(
            resources,
            connection,
            session,
            event_id=journal_event_id("task.updated", updated.id, updated.version),
            event_type="task.updated",
            task_id=updated.id,
            data={
                "outcome": updated.outcome.value,
                "condition": updated.runtime_condition.value,
                "version": updated.version,
            },
        )
    return updated


def complete_task(
    resources: StoreResources,
    task: Task,
    step: AgentStep,
    summary: str,
    *,
    lease_guard: LeaseGuard | None,
) -> Task:
    safe = codec.redacted_task(resources, task)
    with connect_write(resources.path) as connection:
        current = db_rows.require_task(resources, connection, task.id)
        guards.assert_legacy_write_guard(resources, connection, task.id, lease_guard)
        if current.outcome is TaskOutcome.COMPLETED and current.result == safe.result:
            return current
        guards.check_version(current.id, current.version, task.version)
        if current.outcome is not TaskOutcome.ACTIVE or step.task_id != task.id:
            raise LeaseConflict(task.id)
        if task.session_id is not None:
            session = db_rows.require_session(resources, connection, task.session_id)
            if session.active_task_id != task.id:
                raise LeaseConflict(task.id)
        guards.check_control_and_input(connection, current, step.consumed_input_sequence)
        _record_step_tx(resources, connection, step, lease_guard=lease_guard)
        if task.session_id is not None and summary.strip():
            turn = Turn(
                session_id=task.session_id,
                task_id=task.id,
                role=TurnRole.ASSISTANT,
                content=summary,
                client_submission_id=f"task-completion:{task.id}",
            )
            _append_turn_tx(
                resources, connection, codec.redacted_turn(resources, turn), expected_version=None
            )
        return update_task_tx(
            resources, connection, safe, expected_version=task.version, lease_guard=lease_guard
        )


def append_event(
    resources: StoreResources, event: SessionEvent, *, expected_sequence: int | None = None
) -> SessionEvent:
    safe = codec.redacted_model(resources, event, SessionEvent)
    with connect_write(resources.path) as connection:
        session = db_rows.require_session(resources, connection, safe.session_id)
        existing = connection.execute(
            "SELECT payload_json FROM session_events WHERE id = ?", (safe.id,)
        ).fetchone()
        if existing is not None:
            persisted = SessionEvent.model_validate_json(existing["payload_json"])
            comparable = safe.model_copy(
                update={"sequence": persisted.sequence, "timestamp": persisted.timestamp}
            )
            if persisted.model_dump() == comparable.model_dump():
                return persisted
            raise ValueError(f"event already exists with different content: {safe.id}")
        if expected_sequence is not None and session.event_sequence != expected_sequence:
            raise StaleVersion(safe.session_id, expected_sequence, session.event_sequence)
        assigned = safe.model_copy(update={"sequence": session.event_sequence + 1})
        journal.insert_event_row(resources, connection, assigned)
        db_rows.write_session_row(
            resources,
            connection,
            session.model_copy(
                update={
                    "event_sequence": assigned.sequence,
                    "updated_at": datetime.now(UTC),
                }
            ),
        )
        return assigned


def get_event(resources: StoreResources, event_id: str) -> SessionEvent | None:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM session_events WHERE id=?", (event_id,)
        ).fetchone()
    return SessionEvent.model_validate_json(row[0]) if row else None


def list_events(
    resources: StoreResources, session_id: str, *, after_sequence: int = 0
) -> list[SessionEvent]:
    with connect(resources.path) as connection:
        db_rows.require_session(resources, connection, session_id)
        rows = connection.execute(
            """
            SELECT payload_json FROM session_events
            WHERE session_id = ? AND sequence > ? ORDER BY sequence
            """,
            (session_id, after_sequence),
        ).fetchall()
    return [SessionEvent.model_validate_json(row["payload_json"]) for row in rows]


def prepare_request_history(
    resources: StoreResources,
    task_id: str,
    step: int,
    epoch: int,
    revision: int,
    header: dict[str, Any],
    context: dict[str, Any],
    *,
    lease_guard: LeaseGuard,
) -> None:
    """Publish configuration changes before the prompt window is constructed."""
    with connect_write(resources.path) as connection:
        guards.assert_guard(resources, connection, lease_guard)
        if lease_guard.task_id != task_id:
            raise LeaseLost(task_id)
        task = db_rows.require_task(resources, connection, task_id)
        if task.session_id is None:
            return
        for kind, value in (("request/context", context), ("request/header", header)):
            row = connection.execute(
                "SELECT payload_json FROM session_events WHERE session_id=? AND type=? "
                "ORDER BY sequence DESC LIMIT 1",
                (task.session_id, kind),
            ).fetchone()
            prior = SessionEvent.model_validate_json(row[0]).data if row else {}
            safe = resources.continuation_codec.to_storage(value)
            same_series = (prior.get("execution_id"), prior.get("epoch")) == (
                lease_guard.execution_id,
                epoch,
            )
            if prior.get("value") == safe and (kind == "request/context" or same_series):
                continue
            source = f"{lease_guard.execution_id}:{step}:{epoch}:{revision}:{semantic_hash(safe)}"
            if kind == "request/header" and prior:
                old = {spec["name"] for spec in prior["value"]["tools"]}
                new = {spec["name"] for spec in value["tools"]}
                if old != new:
                    added, removed = sorted(new - old), sorted(old - new)
                    content = "Available tools changed. " + " ".join(
                        f"{label}: {', '.join(names)}."
                        for label, names in (("Added", added), ("Removed", removed))
                        if names
                    )
                    journal.append_once_tx(
                        resources,
                        connection,
                        task,
                        "developer/message",
                        source,
                        {
                            "step": step,
                            "available_step": step,
                            "added": added,
                            "removed": removed,
                            "content": content,
                        },
                    )
            journal.append_once_tx(
                resources,
                connection,
                task,
                kind,
                source,
                {
                    "step": step,
                    "epoch": epoch,
                    "execution_id": lease_guard.execution_id,
                    "value": safe,
                },
            )


def pending_step_messages(resources: StoreResources, task_id: str, step: int) -> list[SessionEvent]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            "SELECT e.payload_json FROM session_events e WHERE e.task_id=? "
            "AND (e.type IN ('inbox/queued','developer/message') OR "
            "(e.type='assistant/message' AND json_extract(e.payload_json,'$.data.interrupted')=1)) "
            "AND json_extract(e.payload_json,'$.data.available_step')<=? "
            "AND NOT EXISTS (SELECT 1 FROM session_events a WHERE a.task_id=e.task_id "
            "AND a.type='input/admitted' AND json_extract(a.payload_json,'$.data.event_id')=e.id) "
            "ORDER BY json_extract(e.payload_json,'$.data.available_step'), "
            "json_extract(e.payload_json,'$.data.position'), "
            "json_extract(e.payload_json,'$.data.ordinal'), e.sequence",
            (task_id, step),
        ).fetchall()
        return [SessionEvent.model_validate_json(row[0]) for row in rows]


def insert_task_tx(resources: StoreResources, connection: sqlite3.Connection, task: Task) -> None:
    db_rows.insert_task_row(resources, connection, task)
    if task.execution.append_only_optimization == "layered_v1":
        history.append_history_tx(
            resources,
            connection,
            task.id,
            source_key="root-goal",
            kind="user_input",
            content=task.goal,
            created_at=task.created_at,
        )
