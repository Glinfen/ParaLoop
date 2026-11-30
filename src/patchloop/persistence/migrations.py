"""Atomic schema upgrades, legacy adapters and migration backup coordination."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import patchloop.persistence.codec as codec
import patchloop.persistence.schema as schema
from patchloop.domain import (
    AgentStep,
    Task,
    TaskOutcome,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
    ToolResult,
)
from patchloop.events import (
    SessionEvent,
    journal_event_id,
)
from patchloop.execution.models import (
    Effect,
    EffectStatus,
)
from patchloop.memory.store import initialize_memory_schema
from patchloop.security import SecretRedactor, persist_tool_arguments
from patchloop.session.models import Session
from patchloop.sqlite_support import (
    MigrationBackup,
    create_migration_backup,
    has_runtime_data,
    open_connection,
    runtime_schema_version,
)
from patchloop.workspace.store import WORKSPACE_MIGRATION


class RuntimeSchemaError(RuntimeError):
    """Raised when the runtime schema cannot be migrated or is unusable."""


def initialize_runtime_schema(connection: sqlite3.Connection) -> None:
    """Apply runtime schema migrations atomically, before memory migrations."""

    connection.execute("SAVEPOINT patchloop_runtime_migration")
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS patchloop_schema_migrations (
                component TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        row = connection.execute(
            "SELECT version FROM patchloop_schema_migrations WHERE component = 'runtime'"
        ).fetchone()
        version = 0 if row is None else int(row[0])
        if version > schema.RUNTIME_SCHEMA_VERSION:
            raise RuntimeSchemaError(
                f"runtime schema {version} is newer than supported {schema.RUNTIME_SCHEMA_VERSION}"
            )
        if version < 1:
            for statement in schema._RUNTIME_MIGRATION_V1:
                connection.execute(statement)
            connection.execute(
                """
                INSERT INTO patchloop_schema_migrations (component, version, updated_at)
                VALUES ('runtime', ?, ?)
                """,
                (1, datetime.now(UTC).isoformat()),
            )
            version = 1
        if version < 2:
            _migrate_legacy_runtime_v0(connection)
            connection.execute(
                """
                UPDATE patchloop_schema_migrations
                SET version = ?, updated_at = ? WHERE component = 'runtime'
                """,
                (2, datetime.now(UTC).isoformat()),
            )
            version = 2
        if version < 3:
            for statement in schema._RUNTIME_MIGRATION_V3:
                connection.execute(statement)
            connection.execute(
                """
                UPDATE patchloop_schema_migrations
                SET version = ?, updated_at = ? WHERE component = 'runtime'
                """,
                (3, datetime.now(UTC).isoformat()),
            )
            version = 3
        if version < 4:
            for statement in schema._RUNTIME_MIGRATION_V4:
                connection.execute(statement)
            connection.execute(
                """
                UPDATE patchloop_schema_migrations
                SET version = ?, updated_at = ? WHERE component = 'runtime'
                """,
                (4, datetime.now(UTC).isoformat()),
            )
            version = 4
        if version < 5:
            for statement in schema._RUNTIME_MIGRATION_V5:
                connection.execute(statement)
            connection.execute(
                """
                UPDATE patchloop_schema_migrations
                SET version = ?, updated_at = ? WHERE component = 'runtime'
                """,
                (5, datetime.now(UTC).isoformat()),
            )
        if version < 6:
            for statement in schema._RUNTIME_MIGRATION_V6:
                connection.execute(statement)
            connection.execute(
                """UPDATE patchloop_schema_migrations SET version = ?, updated_at = ?
                WHERE component = 'runtime'""",
                (6, datetime.now(UTC).isoformat()),
            )
        if version < 7:
            for statement in WORKSPACE_MIGRATION:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (7, datetime.now(UTC).isoformat()),
            )
        if version < 8:
            for statement in schema._RUNTIME_MIGRATION_V8:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (8, datetime.now(UTC).isoformat()),
            )
        if version < 9:
            for statement in schema._RUNTIME_MIGRATION_V9:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (9, datetime.now(UTC).isoformat()),
            )
        if version < 10:
            for statement in schema._RUNTIME_MIGRATION_V10:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (10, datetime.now(UTC).isoformat()),
            )
        if version < 11:
            # Rebuild the existing ledger atomically; retain attempts and receipts.
            requests_sql = (
                schema._RUNTIME_MIGRATION_V5[0]
                .replace("CREATE TABLE provider_requests", "CREATE TABLE provider_requests_v11")
                .replace(
                    "UNIQUE (task_id, purpose, step_index, epoch_generation, input_revision)",
                    "compression_part TEXT NOT NULL DEFAULT '', "
                    "UNIQUE (task_id, purpose, step_index, epoch_generation, input_revision, "
                    "compression_part)",
                )
            )
            attempts_sql = (
                schema._RUNTIME_MIGRATION_V5[1]
                .replace("CREATE TABLE provider_attempts", "CREATE TABLE provider_attempts_v11")
                .replace("REFERENCES provider_requests(id)", "REFERENCES provider_requests_v11(id)")
            )
            connection.execute(requests_sql)
            connection.execute(attempts_sql)
            columns = ",".join(
                str(row[1]) for row in connection.execute("PRAGMA table_info(provider_requests)")
            )
            connection.execute(
                f"INSERT INTO provider_requests_v11 ({columns}) "
                f"SELECT {columns} FROM provider_requests"
            )
            connection.execute("INSERT INTO provider_attempts_v11 SELECT * FROM provider_attempts")
            connection.execute("DROP TABLE provider_attempts")
            connection.execute("DROP TABLE provider_requests")
            connection.execute("ALTER TABLE provider_requests_v11 RENAME TO provider_requests")
            connection.execute("ALTER TABLE provider_attempts_v11 RENAME TO provider_attempts")
            for statement in schema._RUNTIME_MIGRATION_V5[2:]:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (11, datetime.now(UTC).isoformat()),
            )
        if version < 12:
            for statement in schema._RUNTIME_MIGRATION_V12:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version=?,updated_at=? "
                "WHERE component='runtime'",
                (12, datetime.now(UTC).isoformat()),
            )
        if version < 13:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_effects_call ON effects(task_id, provider_call_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_effects_supersedes "
                "ON effects(task_id,json_extract(payload_json,'$.supersedes_effect_id'))"
            )
            # Other tables reference execution identities. Change just the expiry
            # columns in-place so their foreign keys, indexes and history survive.
            for table in ("executions", "workspace_leases"):
                connection.execute(
                    f"ALTER TABLE {table} RENAME COLUMN lease_expires_at TO legacy_expiry"
                )
                connection.execute(f"ALTER TABLE {table} ADD COLUMN lease_expires_at TEXT")
                connection.execute(f"UPDATE {table} SET lease_expires_at=legacy_expiry")
                connection.execute(f"ALTER TABLE {table} DROP COLUMN legacy_expiry")
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version=?,updated_at=? "
                "WHERE component='runtime'",
                (13, datetime.now(UTC).isoformat()),
            )
        if version < 14:
            # Both branches shipped a v12. Old parallel databases lack the session
            # projection tables, ordinary v12/v13 databases lack the project tables.
            for statement in (*schema._RUNTIME_MIGRATION_V12, *schema._RUNTIME_MIGRATION_V14):
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version=?,updated_at=? "
                "WHERE component='runtime'",
                (14, datetime.now(UTC).isoformat()),
            )
        if version < 15:
            connection.execute(schema._RUNTIME_MIGRATION_V15)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version=?,updated_at=? "
                "WHERE component='runtime'",
                (15, datetime.now(UTC).isoformat()),
            )
        tables = {
            str(table[0])
            for table in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        required_tables = schema._RUNTIME_TABLES | {
            "workspaces",
            "workspace_changes",
            "workspace_verifications",
            "workspace_commit_plans",
        }
        if not required_tables.issubset(tables):
            missing = ", ".join(sorted(required_tables - tables))
            raise RuntimeSchemaError(f"runtime schema is incomplete; missing: {missing}")
        task_columns = {
            str(column[1]) for column in connection.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if not schema._RUNTIME_TASK_COLUMNS.issubset(task_columns):
            missing = ", ".join(sorted(schema._RUNTIME_TASK_COLUMNS - task_columns))
            raise RuntimeSchemaError(
                f"runtime tasks table is incomplete; missing columns: {missing}"
            )
        workspace_lease_columns = {
            str(column[1])
            for column in connection.execute("PRAGMA table_info(workspace_leases)").fetchall()
        }
        if not schema._RUNTIME_WORKSPACE_LEASE_COLUMNS.issubset(workspace_lease_columns):
            missing = ", ".join(
                sorted(schema._RUNTIME_WORKSPACE_LEASE_COLUMNS - workspace_lease_columns)
            )
            raise RuntimeSchemaError(
                f"runtime workspace_leases table is incomplete; missing columns: {missing}"
            )
        connection.execute("RELEASE SAVEPOINT patchloop_runtime_migration")
    except Exception as exc:
        connection.execute("ROLLBACK TO SAVEPOINT patchloop_runtime_migration")
        connection.execute("RELEASE SAVEPOINT patchloop_runtime_migration")
        if isinstance(exc, RuntimeSchemaError):
            raise
        raise RuntimeSchemaError(f"runtime schema migration failed: {exc}") from exc


def _migrate_legacy_runtime_v0(connection: sqlite3.Connection) -> None:
    """Map each pre-Session Task to one deterministic legacy Session."""

    rows = connection.execute(
        "SELECT id, payload_json FROM tasks WHERE session_id IS NULL ORDER BY id"
    ).fetchall()
    for row in rows:
        task = codec._decode_task_payload(row["payload_json"])
        session_id = f"legacy-session-{task.id}"
        condition = {
            TaskStatus.CREATED: TaskRuntimeCondition.IDLE,
            TaskStatus.RUNNING: TaskRuntimeCondition.RECOVERY_REQUIRED,
            TaskStatus.COMPLETED: TaskRuntimeCondition.ENDED,
            TaskStatus.FAILED: TaskRuntimeCondition.ENDED,
            TaskStatus.CANCELLED: TaskRuntimeCondition.ENDED,
        }[task.status]
        migrated_task = task.model_copy(
            update={
                "session_id": session_id,
                "runtime_condition": condition,
                "version": 1,
            }
        )
        effects = _legacy_effects(connection, migrated_task)
        session = Session(
            id=session_id,
            workspace_ref=migrated_task.repository or ".",
            active_task_id=(
                migrated_task.id if migrated_task.outcome is TaskOutcome.ACTIVE else None
            ),
            event_sequence=1,
            created_at=migrated_task.created_at,
            updated_at=migrated_task.updated_at,
        )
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
                session.model_dump_json(),
            ),
        )
        connection.execute(
            """
            UPDATE tasks SET
                session_id = ?, outcome = ?, runtime_condition = ?,
                version = ?, payload_json = ?
            WHERE id = ?
            """,
            (
                session.id,
                migrated_task.outcome.value,
                migrated_task.runtime_condition.value,
                migrated_task.version,
                migrated_task.model_dump_json(),
                migrated_task.id,
            ),
        )
        for effect in effects:
            _insert_legacy_effect(connection, effect)
        _adapt_legacy_checkpoint(connection, migrated_task.id, session.id, session.event_sequence)
        event = SessionEvent(
            id=journal_event_id("legacy.session.migrated", migrated_task.id, 1),
            session_id=session.id,
            task_id=migrated_task.id,
            trace_id=migrated_task.id,
            sequence=1,
            type="legacy.session.migrated",
            data={
                "legacy_task_id": migrated_task.id,
                "legacy_status": migrated_task.status.value,
                "effect_ids": [effect.id for effect in effects],
                "requires_recovery_review": condition is TaskRuntimeCondition.RECOVERY_REQUIRED,
            },
            timestamp=migrated_task.updated_at,
        )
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
                event.model_dump_json(),
            ),
        )


def _legacy_effects(connection: sqlite3.Connection, task: Task) -> list[Effect]:
    step_rows = connection.execute(
        "SELECT payload_json FROM agent_steps WHERE task_id = ? ORDER BY step_index",
        (task.id,),
    ).fetchall()
    call_locations: dict[str, tuple[str, int]] = {}
    for step_row in step_rows:
        step = AgentStep.model_validate_json(step_row["payload_json"])
        for position, result in enumerate(step.tool_results):
            call_locations[result.call_id] = (step.id, position)
    call_rows = connection.execute(
        """
        SELECT call_id, call_json, result_json, completed_at
        FROM tool_calls WHERE task_id = ? ORDER BY completed_at, call_id
        """,
        (task.id,),
    ).fetchall()
    effects: list[Effect] = []
    redactor = SecretRedactor()
    for position, call_row in enumerate(call_rows):
        call = ToolCall.model_validate_json(call_row["call_json"])
        result = ToolResult.model_validate_json(call_row["result_json"])
        step_id, batch_position = call_locations.get(call.id, (f"legacy-step-{call.id}", position))
        completed_at = datetime.fromisoformat(str(call_row["completed_at"]).replace("Z", "+00:00"))
        persisted_arguments = persist_tool_arguments(call.arguments, redactor=redactor)
        effects.append(
            Effect(
                id=journal_event_id("legacy.effect", f"{task.id}:{call.id}", 1),
                task_id=task.id,
                step_id=step_id,
                batch_position=batch_position,
                provider_call_id=call.id,
                tool_name=call.name,
                action_kind="legacy",
                arguments_summary=persisted_arguments.arguments,
                credential_bindings=persisted_arguments.credential_bindings,
                redacted_argument_paths=persisted_arguments.redacted_paths,
                status=EffectStatus.SUCCEEDED if result.success else EffectStatus.FAILED,
                result_ref=f"tool-result:{task.id}:{call.id}",
                observation_ref=f"tool-result:{task.id}:{call.id}",
                created_at=completed_at,
                updated_at=completed_at,
            )
        )
    return effects


def _insert_legacy_effect(connection: sqlite3.Connection, effect: Effect) -> None:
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
            effect.model_dump_json(),
        ),
    )


def _adapt_legacy_checkpoint(
    connection: sqlite3.Connection, task_id: str, session_id: str, event_sequence: int
) -> None:
    row = connection.execute(
        "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task_id,)
    ).fetchone()
    if row is None:
        return
    payload = json.loads(row["payload_json"])
    payload.update(
        {
            "schema_version": "1.0",
            "session_id": session_id,
            "turn_id": None,
            "consumed_input_sequence": 0,
            "event_sequence": event_sequence,
            "pending_effect_ids": [],
        }
    )
    connection.execute(
        "UPDATE checkpoints SET payload_json = ? WHERE task_id = ?",
        (json.dumps(payload, ensure_ascii=False, separators=(",", ":")), task_id),
    )


def initialize(path: Path) -> MigrationBackup | None:
    backup = None
    connection = open_connection(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        source_version = runtime_schema_version(connection)
        if source_version < schema.RUNTIME_SCHEMA_VERSION and has_runtime_data(connection):
            with sqlite3.connect(path) as snapshot_source:
                backup = create_migration_backup(
                    snapshot_source,
                    path,
                    source_runtime_schema=source_version,
                    target_runtime_schema=schema.RUNTIME_SCHEMA_VERSION,
                )
        connection.execute("SAVEPOINT patchloop_schema_upgrade")
        try:
            initialize_runtime_schema(connection)
            initialize_memory_schema(connection)
        except Exception:
            connection.execute("ROLLBACK TO SAVEPOINT patchloop_schema_upgrade")
            connection.execute("RELEASE SAVEPOINT patchloop_schema_upgrade")
            raise
        connection.execute("RELEASE SAVEPOINT patchloop_schema_upgrade")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return backup
