"""Transactional plan and note projections, including memory revisions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime

import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.history as history
import patchloop.persistence.rows as db_rows
from patchloop.context.history import (
    content_hash,
)
from patchloop.context.mutations import PreparedTaskMutation
from patchloop.domain import (
    Task,
    ToolCall,
    utc_now,
)
from patchloop.memory.models import (
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemorySource,
    MemorySourceKind,
    MemoryStatus,
)
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseGuard,
    StateConsistencyError,
)
from patchloop.sqlite_support import (
    connect,
    connect_write,
)


def apply_task_mutation_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task: Task,
    call: ToolCall,
    mutation: PreparedTaskMutation | None,
) -> None:
    if mutation is None:
        return
    if mutation.kind == "note":
        if not mutation.changed:
            return
        apply_note_mutation_tx(resources, connection, task, call, mutation)
        return
    if mutation.kind != "plan" or mutation.next_plan is None:
        raise ValueError("unsupported task mutation")
    actual = 0 if task.plan is None else task.plan.revision
    if actual != mutation.expected_revision:
        raise StateConsistencyError(
            f"plan state consistency conflict: current={actual}, ref=plan:{actual}",
            task_id=task.id,
            current_revision=actual,
            expected_revision=mutation.expected_revision,
        )
    if not mutation.changed:
        if mutation.next_plan != task.plan:
            raise StateConsistencyError("no-op plan state consistency conflict")
        return
    if mutation.next_plan.revision != actual + 1:
        raise StateConsistencyError("plan state consistency: invalid next revision")
    history.append_history_tx(
        resources,
        connection,
        task.id,
        source_key=f"plan-revision:{actual}",
        kind="plan_revision",
        content=mutation.history_content,
        call_id=call.id,
    )
    next_task = task.model_copy(update={"plan": mutation.next_plan})
    connection.execute(
        "UPDATE tasks SET payload_json = ?, updated_at = ? WHERE id = ?",
        (codec.redacted_json(resources, next_task), datetime.now(UTC).isoformat(), task.id),
    )
    row = connection.execute(
        "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task.id,)
    ).fetchone()
    if row is not None:
        payload = json.loads(row["payload_json"])
        plan = resources.continuation_codec.to_storage(mutation.next_plan.model_dump(mode="json"))
        if payload.get("schema_version") == "2.0":
            from patchloop.persistence.projection import SessionArchive

            payload["plan_ref"] = SessionArchive(connection, task.id).store(plan)
        else:
            payload["plan"] = plan
        payload["requires_replan"] = False
        connection.execute(
            "UPDATE checkpoints SET payload_json = ?, updated_at = ? WHERE task_id = ?",
            (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                datetime.now(UTC).isoformat(),
                task.id,
            ),
        )


def apply_note_mutation_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task: Task,
    call: ToolCall,
    mutation: PreparedTaskMutation,
) -> None:
    note = mutation.next_note
    if note is None:
        raise ValueError("note mutation is missing its revision")
    row = connection.execute(
        """SELECT record_id, payload_json FROM task_note_revisions
        WHERE task_id = ? AND note_id = ? ORDER BY revision DESC LIMIT 1""",
        (task.id, note.note_id),
    ).fetchone()
    current = None if row is None else TaskNoteContentV1.model_validate_json(row["payload_json"])
    actual = 0 if current is None else current.revision
    if actual != mutation.expected_revision or note.revision != actual + 1:
        raise ValueError(
            f"note revision conflict: current={actual}, ref=note:{note.note_id}:{actual}"
        )
    source = MemorySource(
        id=f"s-{hashlib.sha256((task.id + call.id).encode()).hexdigest()}",
        task_id=task.id,
        kind=MemorySourceKind.EVENT,
        evidence_hash=content_hash(note.model_dump_json()),
        event_id=call.id,
    )
    record = MemoryRecord(
        id=f"r-{hashlib.sha256((task.id + note.ref).encode()).hexdigest()}",
        task_id=task.id,
        kind=MemoryKind.TASK_NOTE,
        scope=MemoryScope.TASK,
        scope_id=task.id,
        content=note.model_dump(mode="json"),
        retrieval_text=note.text,
        source_ids=[source.id],
        supersedes_id=None if row is None else row["record_id"],
    )
    resources.memory.save_batch_in_transaction(connection, sources=[source], records=[record])
    if row is not None:
        previous_row = connection.execute(
            "SELECT payload_json FROM memory_records WHERE id = ?", (row["record_id"],)
        ).fetchone()
        if previous_row is None:
            raise ValueError("previous note memory record is missing")
        previous_record = MemoryRecord.model_validate_json(previous_row["payload_json"])
        superseded = previous_record.model_copy(
            update={
                "status": MemoryStatus.SUPERSEDED,
                "superseded_by_id": record.id,
            }
        )
        resources.memory.save_batch_in_transaction(connection, records=[superseded])
    connection.execute(
        """INSERT INTO task_note_revisions
        (task_id, note_id, revision, record_id, payload_json, archived)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (
            task.id,
            note.note_id,
            note.revision,
            record.id,
            codec.redacted_json(resources, note),
            int(note.archived),
        ),
    )
    history.append_history_tx(
        resources,
        connection,
        task.id,
        source_key=f"note-revision:{note.ref}",
        kind="note_revision",
        content=mutation.history_content,
        call_id=call.id,
    )


def list_task_notes(
    resources: StoreResources, task_id: str, *, include_archived: bool = False
) -> list[TaskNoteContentV1]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """SELECT n.payload_json FROM task_note_revisions n
            JOIN (SELECT note_id, MAX(revision) AS revision FROM task_note_revisions
                WHERE task_id = ? GROUP BY note_id) latest
            ON n.note_id = latest.note_id AND n.revision = latest.revision
            WHERE n.task_id = ? ORDER BY n.note_id""",
            (task_id, task_id),
        ).fetchall()
    notes = [TaskNoteContentV1.model_validate_json(row["payload_json"]) for row in rows]
    return notes if include_archived else [note for note in notes if not note.archived]


def invalidate_task_note(
    resources: StoreResources,
    task_id: str,
    note_id: str,
    *,
    expected_revision: int,
    lease_guard: LeaseGuard,
) -> TaskNoteContentV1:
    with connect_write(resources.path) as connection:
        guards.assert_guard(resources, connection, lease_guard, task_id=task_id)
        task = db_rows.require_task(resources, connection, task_id)
        row = connection.execute(
            """SELECT payload_json FROM task_note_revisions
            WHERE task_id = ? AND note_id = ? ORDER BY revision DESC LIMIT 1""",
            (task_id, note_id),
        ).fetchone()
        if row is None:
            raise KeyError(note_id)
        current = TaskNoteContentV1.model_validate_json(row["payload_json"])
        if current.revision != expected_revision:
            raise ValueError("note revision changed during invalidation")
        if current.validity == "needs_recheck":
            return current
        revised = current.model_copy(
            update={
                "revision": current.revision + 1,
                "validity": "needs_recheck",
                "author": "program",
                "created_at": utc_now(),
            }
        )
        call = ToolCall(
            id=f"program-note-invalidated-{note_id}-{revised.revision}",
            name="note_dependency_check",
        )
        mutation = PreparedTaskMutation(
            kind="note",
            expected_revision=current.revision,
            next_note=revised,
            history_content=current.model_dump_json(),
        )
        apply_note_mutation_tx(resources, connection, task, call, mutation)
        return revised


def get_task_note(
    resources: StoreResources, task_id: str, note_id: str, revision: int | None = None
) -> TaskNoteContentV1:
    with connect(resources.path) as connection:
        return db_rows.require_task_note(connection, task_id, note_id, revision)
