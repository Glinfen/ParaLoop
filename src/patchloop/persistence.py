"""SQLite persistence for runtime state, artifacts, and layered memory."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, Field, ValidationError, model_validator

from patchloop.context.builder import parse_context_block
from patchloop.context.history import (
    HISTORY_BODY_QUOTA_BYTES,
    HISTORY_CAPTURE_LIMIT_BYTES,
    READ_HISTORY_MAX_CHARS,
    HistoryEntry,
    HistoryKind,
    HistoryPage,
    content_hash,
    history_id,
)
from patchloop.context.models import ContextCompactionIntent, ContextPublicationSnapshot
from patchloop.context.mutations import PreparedTaskMutation
from patchloop.context.presentation import ToolDiagnosticV1, semantic_hash
from patchloop.domain import (
    AgentStep,
    ErrorKind,
    Plan,
    SessionStatus,
    Task,
    TaskOutcome,
    TaskReport,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
    ToolContractVersion,
    ToolResult,
    utc_now,
)
from patchloop.events import (
    SessionEvent,
    effect_commit_event_id,
    journal_event_id,
    lease_owner_summary,
)
from patchloop.execution.approvals import (
    ApprovalResolution,
    evaluate_claim_policy,
    scope_approval,
    supersede_approval,
    validate_grant_consumption,
)
from patchloop.execution.models import (
    Approval,
    ApprovalStatus,
    ControlKind,
    ControlRequest,
    ControlStatus,
    Effect,
    EffectStatus,
    Execution,
    ExecutionStatus,
    RecoveryDisposition,
    RecoveryDispositionKind,
    WorkspaceLease,
)
from patchloop.execution.policy import (
    ActionDescriptor,
    ApprovalGrant,
    ApprovalScopeKind,
    PolicyEvaluation,
    PolicyRule,
)
from patchloop.execution.recovery import validate_recovery_resolution
from patchloop.execution.tool_recovery import ToolRecoveryStateV1
from patchloop.memory.episodic import EpisodicMemorySnapshot
from patchloop.memory.manager import MemoryManagerSnapshot
from patchloop.memory.models import (
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemorySource,
    MemorySourceKind,
    MemoryStatus,
)
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.memory.store import SQLiteMemoryStore, initialize_memory_schema
from patchloop.memory.working import WorkingMemorySnapshot
from patchloop.persistence_contracts import (
    ApprovalConflict,
    CheckpointSchemaError,
    ControlRequested,
    EffectIdentityConflict,
    InputRevisionConflict,
    LeaseConflict,
    LeaseGuard,
    LeaseLost,
    ProviderAttemptOutcome,
    ProviderAttemptRecord,
    ProviderAttemptStatus,
    ProviderRequestConflict,
    ProviderRequestRecord,
    ProviderRequestStatus,
    ProviderUsageStatus,
    RecoveryRequired,
    StaleVersion,
    StateConsistencyError,
    SubmissionConflict,
    WorkspaceLeaseGuard,
)
from patchloop.prompt_cache import (
    AppendOnlyPromptState,
    CacheDiagnosticsSnapshot,
    CacheEpochSnapshot,
    MemoryPublicationSnapshot,
)
from patchloop.providers.base import (
    ModelMessage,
    ModelResponse,
    ModelUsage,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.continuation import (
    ContinuationCodec,
    ContinuationUnavailable,
)
from patchloop.providers.contracts import termination_details
from patchloop.sandbox import ManagedCommandIdentity, ManagedCommandStatus
from patchloop.security import SecretRedactor, persist_tool_arguments
from patchloop.session.models import Session, SessionCheckpoint, Turn
from patchloop.sqlite_support import (
    MigrationBackup,
    connect,
    connect_write,
    create_migration_backup,
    has_runtime_data,
    open_connection,
    runtime_schema_version,
)
from patchloop.storage import TaskNotFoundError, decode_task_payload
from patchloop.tools.diagnostics import suggestions_for
from patchloop.workspace.store import WORKSPACE_MIGRATION, SQLiteWorkspaceMixin

RUNTIME_SCHEMA_VERSION = 11
_RUNTIME_TABLES = {
    "tasks",
    "agent_steps",
    "tool_calls",
    "checkpoints",
    "artifacts",
    "sessions",
    "turns",
    "executions",
    "effects",
    "approvals",
    "control_requests",
    "recovery_dispositions",
    "session_events",
    "workspace_leases",
    "managed_commands",
    "provider_requests",
    "provider_attempts",
    "policy_rules",
    "approval_grants",
    "task_history",
    "task_note_revisions",
    "task_tool_sequences",
}

_RUNTIME_TASK_COLUMNS = {"session_id", "outcome", "runtime_condition", "version"}
_RUNTIME_WORKSPACE_LEASE_COLUMNS = {
    "workspace_id",
    "repository_path",
    "session_id",
    "task_id",
    "execution_id",
    "owner_id",
    "token",
    "generation",
    "lease_expires_at",
    "acquired_at",
    "updated_at",
}

_RUNTIME_MIGRATION_V1 = (
    # Legacy runtime tables keep their historical shape; a fresh database
    # creates them here and the session projection columns are appended below,
    # so legacy v0 databases and fresh databases follow the same statements.
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_steps (
        task_id TEXT NOT NULL,
        step_index INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (task_id, step_index),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_calls (
        task_id TEXT NOT NULL,
        call_id TEXT NOT NULL,
        call_json TEXT NOT NULL,
        result_json TEXT NOT NULL,
        completed_at TEXT NOT NULL,
        PRIMARY KEY (task_id, call_id),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS checkpoints (
        task_id TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS artifacts (
        task_id TEXT NOT NULL,
        name TEXT NOT NULL,
        path TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (task_id, name),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        workspace_ref TEXT NOT NULL,
        status TEXT NOT NULL,
        active_task_id TEXT,
        config_version TEXT NOT NULL,
        version INTEGER NOT NULL,
        event_sequence INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        FOREIGN KEY (active_task_id) REFERENCES tasks(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS turns (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        task_id TEXT,
        sequence INTEGER NOT NULL,
        client_submission_id TEXT,
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (session_id, sequence),
        UNIQUE (session_id, client_submission_id),
        FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS executions (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        lease_token TEXT NOT NULL,
        generation INTEGER NOT NULL,
        lease_expires_at TEXT NOT NULL,
        status TEXT NOT NULL,
        version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS effects (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        step_id TEXT NOT NULL,
        batch_position INTEGER NOT NULL,
        provider_call_id TEXT NOT NULL,
        retry_of_effect_id TEXT,
        status TEXT NOT NULL,
        approval_id TEXT,
        version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (task_id, step_id, batch_position),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
        FOREIGN KEY (retry_of_effect_id) REFERENCES effects(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approvals (
        id TEXT PRIMARY KEY,
        effect_id TEXT NOT NULL,
        status TEXT NOT NULL,
        decision_source TEXT,
        decided_at TEXT,
        version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (effect_id),
        FOREIGN KEY (effect_id) REFERENCES effects(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS control_requests (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        execution_id TEXT,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        version INTEGER NOT NULL,
        requested_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
        FOREIGN KEY (execution_id) REFERENCES executions(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recovery_dispositions (
        id TEXT PRIMARY KEY,
        unknown_effect_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        retry_effect_id TEXT,
        decision_source TEXT NOT NULL,
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (unknown_effect_id),
        FOREIGN KEY (unknown_effect_id) REFERENCES effects(id) ON DELETE CASCADE,
        FOREIGN KEY (retry_effect_id) REFERENCES effects(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS session_events (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        type TEXT NOT NULL,
        task_id TEXT,
        trace_id TEXT,
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (session_id, sequence),
        FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workspace_leases (
        workspace_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        token TEXT NOT NULL,
        generation INTEGER NOT NULL,
        lease_expires_at TEXT NOT NULL,
        acquired_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    # Task projections are appended after sessions exists so the reference is
    # valid; both fresh and legacy v0 databases reach this point without them.
    "ALTER TABLE tasks ADD COLUMN session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL",
    "ALTER TABLE tasks ADD COLUMN outcome TEXT NOT NULL DEFAULT 'active'",
    "ALTER TABLE tasks ADD COLUMN runtime_condition TEXT NOT NULL DEFAULT 'idle'",
    "ALTER TABLE tasks ADD COLUMN version INTEGER NOT NULL DEFAULT 1",
    # Legacy rows keep their payload as the source of truth; the projection
    # columns are backfilled from the legacy status following the SRF-01
    # compatibility projection before any session mapping happens (SRF-02).
    """
    UPDATE tasks SET runtime_condition = 'running'
    WHERE status = 'running'
    """,
    """
    UPDATE tasks SET outcome = 'completed', runtime_condition = 'ended'
    WHERE status = 'completed'
    """,
    """
    UPDATE tasks SET outcome = 'failed', runtime_condition = 'ended'
    WHERE status = 'failed'
    """,
    """
    UPDATE tasks SET outcome = 'cancelled', runtime_condition = 'ended'
    WHERE status = 'cancelled'
    """,
    "CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_workspace ON sessions(workspace_ref)",
    "CREATE INDEX IF NOT EXISTS idx_executions_task ON executions(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_effects_task ON effects(task_id)",
)

_RUNTIME_MIGRATION_V3 = (
    "ALTER TABLE workspace_leases ADD COLUMN repository_path TEXT",
    "ALTER TABLE workspace_leases ADD COLUMN session_id TEXT REFERENCES sessions(id)",
    "ALTER TABLE workspace_leases ADD COLUMN task_id TEXT REFERENCES tasks(id)",
    "ALTER TABLE workspace_leases ADD COLUMN execution_id TEXT REFERENCES executions(id)",
    "CREATE INDEX IF NOT EXISTS idx_executions_session ON executions(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_workspace_leases_task ON workspace_leases(task_id)",
)

_RUNTIME_MIGRATION_V4 = (
    """
    CREATE TABLE managed_commands (
        id TEXT PRIMARY KEY,
        execution_id TEXT NOT NULL,
        backend TEXT NOT NULL,
        process_id INTEGER NOT NULL,
        process_start_marker TEXT NOT NULL,
        container_name TEXT,
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        FOREIGN KEY (execution_id) REFERENCES executions(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX idx_managed_commands_execution ON managed_commands(execution_id)",
    "CREATE INDEX idx_managed_commands_status ON managed_commands(status)",
)

_RUNTIME_MIGRATION_V5 = (
    """
    CREATE TABLE provider_requests (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        purpose TEXT NOT NULL,
        step_index INTEGER NOT NULL,
        epoch_generation INTEGER NOT NULL,
        input_revision INTEGER NOT NULL,
        binding_fingerprint TEXT NOT NULL,
        input_digest TEXT NOT NULL,
        status TEXT NOT NULL,
        response_json TEXT,
        response_sha256 TEXT,
        usage_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (task_id, purpose, step_index, epoch_generation, input_revision),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE provider_attempts (
        id TEXT PRIMARY KEY,
        provider_request_id TEXT NOT NULL,
        execution_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        error_kind TEXT,
        usage_status TEXT NOT NULL,
        budget_reservation_usd REAL NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (provider_request_id, ordinal),
        FOREIGN KEY (provider_request_id) REFERENCES provider_requests(id) ON DELETE CASCADE,
        FOREIGN KEY (execution_id) REFERENCES executions(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX idx_provider_requests_task ON provider_requests(task_id, status)",
    "CREATE INDEX idx_provider_attempts_execution ON provider_attempts(execution_id)",
)


_RUNTIME_MIGRATION_V6 = (
    """CREATE TABLE policy_rules (
        id TEXT PRIMARY KEY, workspace_ref TEXT NOT NULL, session_id TEXT,
        policy_version TEXT NOT NULL, payload_json TEXT NOT NULL
    )""",
    """CREATE TABLE approval_grants (
        id TEXT PRIMARY KEY, workspace_ref TEXT NOT NULL, session_id TEXT,
        status TEXT NOT NULL, version INTEGER NOT NULL, payload_json TEXT NOT NULL
    )""",
    "CREATE INDEX idx_policy_rules_scope ON policy_rules(workspace_ref, session_id)",
    "CREATE INDEX idx_approval_grants_scope ON approval_grants(workspace_ref, session_id, status)",
)

_RUNTIME_MIGRATION_V8 = (
    """CREATE TABLE IF NOT EXISTS task_history (
        task_id TEXT NOT NULL,
        history_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        source_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        created_at TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        content TEXT,
        readable INTEGER NOT NULL,
        capture_incomplete INTEGER NOT NULL,
        missing_bytes INTEGER NOT NULL,
        request_id TEXT,
        call_id TEXT,
        event_id TEXT,
        PRIMARY KEY (task_id, history_id),
        UNIQUE (task_id, sequence),
        UNIQUE (task_id, source_key),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_task_history_kind ON task_history(task_id, kind, sequence)",
)

_RUNTIME_MIGRATION_V9 = (
    """CREATE TABLE IF NOT EXISTS task_note_revisions (
        task_id TEXT NOT NULL,
        note_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        record_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        archived INTEGER NOT NULL,
        PRIMARY KEY (task_id, note_id, revision),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
        FOREIGN KEY (record_id) REFERENCES memory_records(id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_task_notes_current "
    "ON task_note_revisions(task_id, note_id, revision DESC)",
)

_RUNTIME_MIGRATION_V10 = (
    """CREATE TABLE IF NOT EXISTS task_tool_sequences (
        task_id TEXT NOT NULL,
        call_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        call_json TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        PRIMARY KEY (task_id, call_id),
        UNIQUE (task_id, sequence),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )""",
)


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
        if version > RUNTIME_SCHEMA_VERSION:
            raise RuntimeSchemaError(
                f"runtime schema {version} is newer than supported {RUNTIME_SCHEMA_VERSION}"
            )
        if version < 1:
            for statement in _RUNTIME_MIGRATION_V1:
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
            for statement in _RUNTIME_MIGRATION_V3:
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
            for statement in _RUNTIME_MIGRATION_V4:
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
            for statement in _RUNTIME_MIGRATION_V5:
                connection.execute(statement)
            connection.execute(
                """
                UPDATE patchloop_schema_migrations
                SET version = ?, updated_at = ? WHERE component = 'runtime'
                """,
                (5, datetime.now(UTC).isoformat()),
            )
        if version < 6:
            for statement in _RUNTIME_MIGRATION_V6:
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
            for statement in _RUNTIME_MIGRATION_V8:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (8, datetime.now(UTC).isoformat()),
            )
        if version < 9:
            for statement in _RUNTIME_MIGRATION_V9:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (9, datetime.now(UTC).isoformat()),
            )
        if version < 10:
            for statement in _RUNTIME_MIGRATION_V10:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (10, datetime.now(UTC).isoformat()),
            )
        if version < 11:
            # Rebuild the existing ledger atomically; retain attempts and receipts.
            requests_sql = (
                _RUNTIME_MIGRATION_V5[0]
                .replace("CREATE TABLE provider_requests", "CREATE TABLE provider_requests_v11")
                .replace(
                    "UNIQUE (task_id, purpose, step_index, epoch_generation, input_revision)",
                    "compression_part TEXT NOT NULL DEFAULT '', "
                    "UNIQUE (task_id, purpose, step_index, epoch_generation, input_revision, "
                    "compression_part)",
                )
            )
            attempts_sql = (
                _RUNTIME_MIGRATION_V5[1]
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
            for statement in _RUNTIME_MIGRATION_V5[2:]:
                connection.execute(statement)
            connection.execute(
                "UPDATE patchloop_schema_migrations SET version = ?, updated_at = ? "
                "WHERE component = 'runtime'",
                (11, datetime.now(UTC).isoformat()),
            )
        tables = {
            str(table[0])
            for table in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        required_tables = _RUNTIME_TABLES | {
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
        if not _RUNTIME_TASK_COLUMNS.issubset(task_columns):
            missing = ", ".join(sorted(_RUNTIME_TASK_COLUMNS - task_columns))
            raise RuntimeSchemaError(
                f"runtime tasks table is incomplete; missing columns: {missing}"
            )
        workspace_lease_columns = {
            str(column[1])
            for column in connection.execute("PRAGMA table_info(workspace_leases)").fetchall()
        }
        if not _RUNTIME_WORKSPACE_LEASE_COLUMNS.issubset(workspace_lease_columns):
            missing = ", ".join(sorted(_RUNTIME_WORKSPACE_LEASE_COLUMNS - workspace_lease_columns))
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
        task = _decode_task_payload(row["payload_json"])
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


class RuntimeCheckpoint(BaseModel):
    exploration_state: dict[str, Any] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    schema_version: str = Field(default="1.0", pattern=r"^1\.0$")
    task_id: str
    session_id: str | None = None
    tool_contract_version: ToolContractVersion = Field(
        default="legacy_v1", exclude_if=lambda value: value == "legacy_v1"
    )
    turn_id: str | None = None
    consumed_input_sequence: int = Field(default=0, ge=0)
    event_sequence: int = Field(default=0, ge=0)
    pending_effect_ids: list[str] = Field(default_factory=list)
    pending_model_request_step: int | None = Field(default=None, ge=0)
    pending_provider_request_id: str | None = Field(default=None, min_length=1, max_length=256)
    accounted_model_response_steps: list[int] = Field(default_factory=list)
    accounted_provider_request_ids: list[str] = Field(default_factory=list)
    accounted_provider_attempt_ids: list[str] = Field(default_factory=list)
    unknown_model_usage_steps: list[int] = Field(default_factory=list)
    provider_requests: int = Field(default=0, ge=0)
    provider_attempts: int = Field(default=0, ge=0)
    unknown_usage_attempts: int = Field(default=0, ge=0)
    cost_status: str = Field(default="legacy", pattern=r"^(estimated|unknown|legacy)$")
    reserved_cost_usd: float = Field(default=0.0, ge=0.0)
    next_step_index: int = Field(ge=0)
    messages: list[ModelMessage]
    tool_specifications: list[ToolSpec] | None = None
    prompt_prefix_message_count: int = Field(default=2, ge=2)
    cache_epoch_state: CacheEpochSnapshot | None = None
    memory_publication_state: MemoryPublicationSnapshot | None = None
    append_only_state: AppendOnlyPromptState | None = None
    context_publication_state: ContextPublicationSnapshot | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    context_history_cursor: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    pending_context_compaction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    last_tiered_compaction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    last_harness_compaction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    context_config_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )
    plan: Plan | None = None
    requires_replan: bool = False
    replan_count: int = Field(default=0, ge=0)
    change_snapshot: dict[str, str | None] = Field(default_factory=dict)
    tool_history: list[ToolResult] = Field(default_factory=list)
    previous_fingerprint: str | None = None
    repeated_actions: int = Field(default=0, ge=0)
    repeated_errors: dict[str, int] = Field(default_factory=dict)
    tool_recovery_state: ToolRecoveryStateV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    diagnostic_presentation_tokens: int = Field(
        default=0, ge=0, exclude_if=lambda value: value == 0
    )
    diagnostic_presented_call_ids: list[str] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    tool_failures: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0)
    cache_hit_tokens: int = Field(default=0, ge=0)
    cache_miss_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    cache_usage_reported_calls: int = Field(default=0, ge=0)
    cache_usage_unreported_calls: int = Field(default=0, ge=0)
    cache_usage_inconsistent_calls: int = Field(default=0, ge=0)
    cache_write_reported_calls: int = Field(default=0, ge=0)
    cache_diagnostics: CacheDiagnosticsSnapshot | None = None
    elapsed_seconds: float = Field(default=0.0, ge=0)
    context_windows: int = Field(default=0, ge=0)
    context_compactions: int = Field(default=0, ge=0)
    context_reductions: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    last_context_reduction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    max_context_tokens_used: int = Field(default=0, ge=0)
    truncated_tool_outputs: int = Field(default=0, ge=0)
    working_memory: WorkingMemorySnapshot | None = None
    episodic_memory: EpisodicMemorySnapshot | None = None
    semantic_facts_created: int = Field(default=0, ge=0)
    semantic_facts_superseded: int = Field(default=0, ge=0)
    semantic_conflicts_rejected: int = Field(default=0, ge=0)
    semantic_duplicates_suppressed: int = Field(default=0, ge=0)
    memory_retrievals: int = Field(default=0, ge=0)
    memory_retrieval_hits: int = Field(default=0, ge=0)
    memory_retrieval_tokens: int = Field(default=0, ge=0)
    memory_stale_hits: int = Field(default=0, ge=0)
    memory_security_filters: int = Field(default=0, ge=0)
    max_memory_context_tokens_used: int = Field(default=0, ge=0)
    max_memory_context_occupancy: float = Field(default=0.0, ge=0.0, le=1.0)
    memory_manager: MemoryManagerSnapshot | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def validate_append_only_transcript(self) -> Self:
        if self.append_only_state is not None:
            self.append_only_state.validate_message_boundaries(len(self.messages))
        if len(self.accounted_provider_request_ids) != len(
            set(self.accounted_provider_request_ids)
        ):
            raise ValueError("accounted provider request IDs must be unique")
        if len(self.accounted_provider_attempt_ids) != len(
            set(self.accounted_provider_attempt_ids)
        ):
            raise ValueError("accounted provider attempt IDs must be unique")
        return self


def _provider_request_identity(record: ProviderRequestRecord) -> tuple[object, ...]:
    return (
        record.request_id,
        record.task_id,
        record.purpose,
        record.step_index,
        record.epoch_generation,
        record.input_revision,
        record.compression_part,
        record.binding_fingerprint,
        record.input_digest,
    )


def _provider_usage_status(usage: ModelUsage) -> ProviderUsageStatus:
    if usage.input_tokens_reported is True or usage.output_tokens_reported is True:
        return ProviderUsageStatus.REPORTED
    return ProviderUsageStatus.UNKNOWN


def _decode_task_payload(payload_json: str) -> Task:
    return decode_task_payload(payload_json)


def _adapt_checkpoint_json[ModelT: BaseModel](
    payload_json: str, model_type: type[ModelT]
) -> ModelT:
    try:
        payload = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError) as exc:
        raise CheckpointSchemaError("checkpoint payload is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise CheckpointSchemaError("checkpoint payload must be a JSON object")
    schema_version = payload.get("schema_version", "1.0")
    if schema_version != "1.0":
        raise CheckpointSchemaError(f"checkpoint schema {schema_version} is not supported")
    payload["schema_version"] = "1.0"
    try:
        return model_type.model_validate(payload)
    except ValidationError as exc:
        raise CheckpointSchemaError(
            f"checkpoint payload does not satisfy the {model_type.__name__} schema"
        ) from exc


class SQLiteStore(SQLiteWorkspaceMixin):
    def __init__(self, path: Path, redactor: SecretRedactor | None = None) -> None:
        self.path = path
        self.redactor = redactor or SecretRedactor()
        self.continuation_codec = ContinuationCodec(self.redactor)
        self.last_migration_backup: MigrationBackup | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        self.memory = SQLiteMemoryStore(self.path, self.redactor)

    def _redacted_json(self, model: BaseModel) -> str:
        payload = self.continuation_codec.to_storage(model.model_dump(mode="json"))
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def _append_history_tx(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        *,
        source_key: str,
        kind: HistoryKind,
        content: str | None,
        created_at: datetime | None = None,
        readable: bool = True,
        capture_incomplete: bool = False,
        missing_bytes: int = 0,
        request_id: str | None = None,
        call_id: str | None = None,
        event_id: str | None = None,
    ) -> HistoryEntry:
        self._require_task(connection, task_id)
        redacted = None if content is None else self.redactor.redact_text(content)
        source_hash = content_hash(redacted or "")
        key = history_id(task_id, source_key)
        existing = connection.execute(
            "SELECT * FROM task_history WHERE task_id = ? AND source_key = ?",
            (task_id, source_key),
        ).fetchone()
        if existing is not None:
            entry = HistoryEntry.model_validate(dict(existing))
            quota_omitted = (
                kind in {"tool_result", "tool_diagnostic"}
                and redacted is not None
                and entry.content is None
                and not entry.readable
                and entry.capture_incomplete
                and entry.missing_bytes == missing_bytes + len(redacted.encode("utf-8"))
                and entry.content_sha256 == source_hash
            )
            if (
                entry.history_id != key
                or entry.kind != kind
                or (not quota_omitted and entry.content != redacted)
                or (not quota_omitted and entry.readable != readable)
                or (not quota_omitted and entry.capture_incomplete != capture_incomplete)
                or (not quota_omitted and entry.missing_bytes != missing_bytes)
                or entry.request_id != request_id
                or entry.call_id != call_id
                or entry.event_id != event_id
            ):
                raise ValueError(f"history source changed: {source_key}")
            return entry
        if redacted is not None:
            used = int(
                connection.execute(
                    "SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) "
                    "FROM task_history WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0]
            )
            body_size = len(redacted.encode("utf-8"))
            if used + body_size > HISTORY_BODY_QUOTA_BYTES:
                if kind not in {"tool_result", "tool_diagnostic"}:
                    raise ValueError("task history body quota exceeded for core content")
                missing_bytes += body_size
                redacted = None
                capture_incomplete = True
                readable = False
        sequence = int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM task_history WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
        )
        entry = HistoryEntry(
            task_id=task_id,
            history_id=key,
            sequence=sequence,
            source_key=source_key,
            kind=kind,
            created_at=created_at or datetime.now(UTC),
            content_sha256=source_hash,
            content=redacted,
            readable=readable,
            capture_incomplete=capture_incomplete,
            missing_bytes=missing_bytes,
            request_id=request_id,
            call_id=call_id,
            event_id=event_id,
        )
        connection.execute(
            """INSERT INTO task_history (
                task_id, history_id, sequence, source_key, kind, created_at,
                content_sha256, content, readable, capture_incomplete, missing_bytes,
                request_id, call_id, event_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.task_id,
                entry.history_id,
                entry.sequence,
                entry.source_key,
                entry.kind,
                entry.created_at.isoformat(),
                entry.content_sha256,
                entry.content,
                int(entry.readable),
                int(entry.capture_incomplete),
                entry.missing_bytes,
                entry.request_id,
                entry.call_id,
                entry.event_id,
            ),
        )
        return entry

    def _apply_task_mutation_tx(
        self,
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
            self._apply_note_mutation_tx(connection, task, call, mutation)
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
        self._append_history_tx(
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
            (self._redacted_json(next_task), datetime.now(UTC).isoformat(), task.id),
        )
        row = connection.execute(
            "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task.id,)
        ).fetchone()
        if row is not None:
            payload = json.loads(row["payload_json"])
            payload["plan"] = mutation.next_plan.model_dump(mode="json")
            payload["requires_replan"] = False
            connection.execute(
                "UPDATE checkpoints SET payload_json = ?, updated_at = ? WHERE task_id = ?",
                (
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    datetime.now(UTC).isoformat(),
                    task.id,
                ),
            )

    def _apply_note_mutation_tx(
        self,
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
        current = (
            None if row is None else TaskNoteContentV1.model_validate_json(row["payload_json"])
        )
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
        self.memory.save_batch_in_transaction(connection, sources=[source], records=[record])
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
            self.memory.save_batch_in_transaction(connection, records=[superseded])
        connection.execute(
            """INSERT INTO task_note_revisions
            (task_id, note_id, revision, record_id, payload_json, archived)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (
                task.id,
                note.note_id,
                note.revision,
                record.id,
                self._redacted_json(note),
                int(note.archived),
            ),
        )
        self._append_history_tx(
            connection,
            task.id,
            source_key=f"note-revision:{note.ref}",
            kind="note_revision",
            content=mutation.history_content,
            call_id=call.id,
        )

    def get_task_note(
        self, task_id: str, note_id: str, revision: int | None = None
    ) -> TaskNoteContentV1:
        with connect(self.path) as connection:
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

    def register_tool_call(
        self, task_id: str, call: ToolCall, *, lease_guard: LeaseGuard
    ) -> tuple[int, datetime]:
        safe_call = self._redacted_tool_call(task_id, call)
        with connect_write(self.path) as connection:
            self._assert_guard(connection, lease_guard)
            if lease_guard.task_id != task_id:
                raise LeaseLost(task_id)
            self._require_task(connection, task_id)
            row = connection.execute(
                "SELECT sequence, call_json, registered_at FROM task_tool_sequences "
                "WHERE task_id = ? AND call_id = ?",
                (task_id, safe_call.id),
            ).fetchone()
            if row is not None:
                if ToolCall.model_validate_json(row["call_json"]) != safe_call:
                    raise ValueError("logical tool call ID conflicts with stored arguments")
                return int(row["sequence"]), datetime.fromisoformat(row["registered_at"])
            sequence = int(
                connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 "
                    "FROM task_tool_sequences WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0]
            )
            now = datetime.now(UTC)
            connection.execute(
                """INSERT INTO task_tool_sequences
                (task_id, call_id, sequence, call_json, registered_at)
                VALUES (?, ?, ?, ?, ?)""",
                (task_id, safe_call.id, sequence, self._redacted_json(safe_call), now.isoformat()),
            )
            self._append_history_tx(
                connection,
                task_id,
                source_key=f"tool-request:{safe_call.id}",
                kind="tool_request",
                content=self._redacted_json(safe_call),
                created_at=now,
                call_id=safe_call.id,
            )
            return sequence, now

    def get_tool_call_sequence(self, task_id: str, call_id: str) -> tuple[int, datetime]:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT sequence, registered_at FROM task_tool_sequences "
                "WHERE task_id = ? AND call_id = ?",
                (task_id, call_id),
            ).fetchone()
        if row is None:
            raise KeyError(call_id)
        return int(row["sequence"]), datetime.fromisoformat(row["registered_at"])

    def get_registered_tool_call(self, task_id: str, call_id: str) -> ToolCall:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT call_json FROM task_tool_sequences WHERE task_id = ? AND call_id = ?",
                (task_id, call_id),
            ).fetchone()
        if row is None:
            raise KeyError(call_id)
        return ToolCall.model_validate_json(row["call_json"])

    def list_task_provider_attempts(self, task_id: str) -> list[ProviderAttemptRecord]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """SELECT a.payload_json FROM provider_attempts a
                JOIN provider_requests r ON r.id = a.provider_request_id
                WHERE r.task_id = ? ORDER BY a.started_at, a.id""",
                (task_id,),
            ).fetchall()
        return [ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows]

    def list_task_notes(
        self, task_id: str, *, include_archived: bool = False
    ) -> list[TaskNoteContentV1]:
        with connect(self.path) as connection:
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
        self,
        task_id: str,
        note_id: str,
        *,
        expected_revision: int,
        lease_guard: LeaseGuard,
    ) -> TaskNoteContentV1:
        with connect_write(self.path) as connection:
            self._assert_guard(connection, lease_guard)
            task = self._require_task(connection, task_id)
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
            self._apply_note_mutation_tx(connection, task, call, mutation)
            return revised

    def append_history(
        self,
        task_id: str,
        *,
        source_key: str,
        kind: HistoryKind,
        content: str | None,
        created_at: datetime | None = None,
        readable: bool = True,
        capture_incomplete: bool = False,
        missing_bytes: int = 0,
        request_id: str | None = None,
        call_id: str | None = None,
        event_id: str | None = None,
        lease_guard: LeaseGuard | None = None,
    ) -> HistoryEntry:
        with connect_write(self.path) as connection:
            task = self._require_task(connection, task_id)
            if task.session_id is not None:
                if lease_guard is None:
                    raise LeaseLost(task_id)
                self._assert_guard(connection, lease_guard)
            return self._append_history_tx(
                connection,
                task_id,
                source_key=source_key,
                kind=kind,
                content=content,
                created_at=created_at,
                readable=readable,
                capture_incomplete=capture_incomplete,
                missing_bytes=missing_bytes,
                request_id=request_id,
                call_id=call_id,
                event_id=event_id,
            )

    def store_evidence_catalog(
        self,
        task_id: str,
        catalog: Any,
        fragments: Any,
        sources: Any,
        *,
        lease_guard: LeaseGuard | None = None,
    ) -> str:
        """Atomically verify and append a frozen manifest and its readable fragments."""
        from patchloop.context.fragments import (
            segment_source,
            verify_catalog,
            verify_frozen_sources,
        )
        from patchloop.context.summary_evidence import digest
        from patchloop.security import UntrustedContentGuard

        verify_catalog(catalog, fragments)
        verify_frozen_sources(catalog, fragments, sources)
        if catalog.task_id != task_id or catalog.source_fingerprint != digest(
            [source.model_dump(mode="json") for source in sources]
        ):
            raise ValueError("evidence source manifest mismatch")
        source_refs: dict[str, list[tuple[str, str]]] = {}
        for source in sources:
            for item in segment_source(source):
                source_refs.setdefault(item.identity, []).extend(source.ref_hashes.items())
        with connect_write(self.path) as connection:
            task = self._require_task(connection, task_id)
            if task.session_id is not None:
                if lease_guard is None:
                    raise LeaseLost(task_id)
                self._assert_guard(connection, lease_guard)
            records = []
            for fragment in fragments:
                if fragment.identity not in source_refs or (
                    UntrustedContentGuard(self.redactor).inspect(fragment.visible_text).safe_text
                    != fragment.visible_text
                ):
                    raise ValueError("evidence fragment source mismatch or unsafe text")
                references = [*fragment.ref_hashes.items(), *source_refs[fragment.identity]]
                for ref, expected in references:
                    if not ref.startswith("history:h-"):
                        raise ValueError("evidence requires immutable task history references")
                    row = connection.execute(
                        "SELECT content, content_sha256, readable FROM task_history "
                        "WHERE task_id = ? AND history_id = ?",
                        (task_id, ref[8:]),
                    ).fetchone()
                    if (
                        row is None
                        or not row["readable"]
                        or row["content"] is None
                        or row["content_sha256"] != expected
                        or content_hash(row["content"]) != expected
                    ):
                        raise ValueError("evidence_storage_unavailable: source unreadable")
                records.append(
                    ("evidence-fragment:" + fragment.identity, fragment.model_dump_json())
                )
            records.append(("evidence-catalog:" + catalog.catalog_hash, catalog.model_dump_json()))
            used = connection.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) "
                "FROM task_history WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
            additional = 0
            for key, body in records:
                if self.redactor.redact_text(body) != body:
                    raise ValueError("evidence contains unfiltered metadata")
                previous = connection.execute(
                    "SELECT content, content_sha256, readable FROM task_history "
                    "WHERE task_id = ? AND source_key = ?",
                    (task_id, key),
                ).fetchone()
                if previous is None:
                    additional += len(body.encode("utf-8"))
                elif (
                    previous["content"] != body
                    or not previous["readable"]
                    or previous["content_sha256"] != content_hash(body)
                ):
                    raise ValueError("evidence immutable record changed")
            if used + additional > HISTORY_BODY_QUOTA_BYTES:
                raise ValueError("evidence_storage_unavailable: task quota")
            for key, body in records:
                self._append_history_tx(
                    connection, task_id, source_key=key, kind="program_publication", content=body
                )
        return catalog.history_ref

    def list_task_history(
        self, task_id: str, *, kind: HistoryKind | None = None
    ) -> list[HistoryEntry]:
        with connect(self.path) as connection:
            self._require_task(connection, task_id)
            if kind is None:
                rows = connection.execute(
                    "SELECT * FROM task_history WHERE task_id = ? ORDER BY sequence",
                    (task_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM task_history WHERE task_id = ? AND kind = ? ORDER BY sequence",
                    (task_id, kind),
                ).fetchall()
        return [HistoryEntry.model_validate(dict(row)) for row in rows]

    def get_history_cursor(self, task_id: str) -> int:
        with connect(self.path) as connection:
            self._require_task(connection, task_id)
            return int(
                connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) FROM task_history WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0]
            )

    def read_history(
        self, task_id: str, ref: str, *, offset: int = 0, limit: int = 4_000
    ) -> HistoryPage:
        if (
            isinstance(offset, bool)
            or offset < 0
            or isinstance(limit, bool)
            or not 1 <= limit <= READ_HISTORY_MAX_CHARS
        ):
            raise ValueError("invalid history page bounds")
        if ref.startswith("note:"):
            parts = ref.split(":")
            if len(parts) != 3 or not parts[2].isdigit():
                raise ValueError("unsupported note reference")
            note = self.get_task_note(task_id, parts[1], int(parts[2]))
            return self._history_page_for_content(
                ref, "note_revision", note.created_at, note.model_dump_json(), offset, limit
            )
        if ref.startswith("plan:"):
            revision_text = ref[5:]
            if not revision_text.isdigit():
                raise ValueError("unsupported plan reference")
            revision = int(revision_text)
            with connect(self.path) as connection:
                row = connection.execute(
                    "SELECT content, created_at FROM task_history "
                    "WHERE task_id = ? AND source_key = ?",
                    (task_id, f"plan-revision:{revision}"),
                ).fetchone()
            if row is not None and row["content"] is not None:
                return self._history_page_for_content(
                    ref,
                    "plan_revision",
                    datetime.fromisoformat(row["created_at"]),
                    row["content"],
                    offset,
                    limit,
                )
            task = self.get_task(task_id)
            if task.plan is None or task.plan.revision != revision:
                raise KeyError(ref)
            return self._history_page_for_content(
                ref,
                "plan_revision",
                task.plan.updated_at,
                task.plan.model_dump_json(),
                offset,
                limit,
            )
        if not ref.startswith("history:h-"):
            raise ValueError("unsupported history reference")
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT * FROM task_history WHERE task_id = ? AND history_id = ?",
                (task_id, ref[8:]),
            ).fetchone()
        if row is None:
            raise KeyError(ref)
        entry = HistoryEntry.model_validate(dict(row))
        if not entry.readable or entry.content is None:
            raise ValueError("historical content is unavailable")
        if content_hash(entry.content) != entry.content_sha256:
            raise ValueError("historical content hash mismatch")
        if entry.source_key.startswith("evidence-fragment:"):
            from patchloop.context.fragments import EvidenceFragment, verify_fragment

            fragment = EvidenceFragment.model_validate_json(entry.content)
            verify_fragment(fragment)
            if entry.source_key != "evidence-fragment:" + fragment.identity:
                raise ValueError("evidence fragment identity mismatch")
            page = self._history_page_for_content(
                ref, entry.kind, entry.created_at, fragment.visible_text, offset, limit
            )
            return page.model_copy(
                update={
                    "capture_incomplete": fragment.capture_incomplete,
                    "complete": page.complete and not fragment.capture_incomplete,
                    "evidence_metadata": fragment.model_dump(exclude={"visible_text"}),
                }
            )
        if offset > len(entry.content):
            raise ValueError("history offset is beyond content")
        end = min(len(entry.content), offset + limit)
        return HistoryPage(
            ref=ref,
            kind=entry.kind,
            timestamp=entry.created_at,
            hash=entry.content_sha256,
            content=entry.content[offset:end],
            next_offset=None if end == len(entry.content) else end,
            complete=end == len(entry.content) and not entry.capture_incomplete,
            capture_incomplete=entry.capture_incomplete,
        )

    @staticmethod
    def _history_page_for_content(
        ref: str,
        kind: HistoryKind,
        timestamp: datetime,
        content: str,
        offset: int,
        limit: int,
    ) -> HistoryPage:
        if offset > len(content):
            raise ValueError("history offset is beyond content")
        end = min(len(content), offset + limit)
        return HistoryPage(
            ref=ref,
            kind=kind,
            timestamp=timestamp,
            hash=content_hash(content),
            content=content[offset:end],
            next_offset=None if end == len(content) else end,
            complete=end == len(content),
            capture_incomplete=False,
        )

    def _initialize(self) -> None:
        connection = open_connection(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            source_version = runtime_schema_version(connection)
            if source_version < RUNTIME_SCHEMA_VERSION and has_runtime_data(connection):
                with sqlite3.connect(self.path) as snapshot_source:
                    self.last_migration_backup = create_migration_backup(
                        snapshot_source,
                        self.path,
                        source_runtime_schema=source_version,
                        target_runtime_schema=RUNTIME_SCHEMA_VERSION,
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

    def save_task(self, task: Task, *, lease_guard: LeaseGuard | None = None) -> None:
        with connect_write(self.path) as connection:
            self._assert_legacy_write_guard(connection, task.id, lease_guard)
            existing = connection.execute(
                "SELECT payload_json FROM tasks WHERE id = ?", (task.id,)
            ).fetchone()
            if existing is not None:
                self._validate_task_optimization(
                    _decode_task_payload(existing["payload_json"]),
                    task,
                )
                self._validate_plan_snapshot(_decode_task_payload(existing["payload_json"]), task)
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
                    self._redacted_json(task),
                    task.updated_at.isoformat(),
                    task.session_id,
                    task.outcome.value,
                    task.runtime_condition.value,
                    task.version,
                ),
            )

    def get_task(self, task_id: str) -> Task:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise TaskNotFoundError(task_id)
        return _decode_task_payload(row["payload_json"])

    def record_step(self, step: AgentStep, *, lease_guard: LeaseGuard | None = None) -> None:
        with connect_write(self.path) as connection:
            self._assert_legacy_write_guard(connection, step.task_id, lease_guard)
            connection.execute(
                """
                INSERT INTO agent_steps (task_id, step_index, payload_json)
                VALUES (?, ?, ?)
                ON CONFLICT(task_id, step_index) DO UPDATE SET
                    payload_json = excluded.payload_json
                """,
                (step.task_id, step.index, self._redacted_json(step)),
            )

    def list_steps(self, task_id: str) -> list[AgentStep]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM agent_steps
                WHERE task_id = ? ORDER BY step_index
                """,
                (task_id,),
            ).fetchall()
        return [AgentStep.model_validate_json(row["payload_json"]) for row in rows]

    def record_tool_call(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        lease_guard: LeaseGuard | None = None,
    ) -> None:
        with connect_write(self.path) as connection:
            self._assert_legacy_write_guard(connection, task_id, lease_guard)
            connection.execute(
                """
                INSERT INTO tool_calls
                    (call_id, task_id, call_json, result_json, completed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(task_id, call_id) DO NOTHING
                """,
                (
                    call.id,
                    task_id,
                    self._redacted_json(call),
                    self._redacted_json(result),
                    datetime.now(UTC).isoformat(),
                ),
            )

    def get_tool_result(self, task_id: str, call_id: str) -> ToolResult | None:
        with connect(self.path) as connection:
            row = connection.execute(
                """
                SELECT result_json FROM tool_calls
                WHERE task_id = ? AND call_id = ?
                """,
                (task_id, call_id),
            ).fetchone()
        return None if row is None else ToolResult.model_validate_json(row["result_json"])

    def list_tool_results(self, task_id: str) -> list[ToolResult]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT result_json FROM tool_calls
                WHERE task_id = ? ORDER BY completed_at, call_id
                """,
                (task_id,),
            ).fetchall()
        return [ToolResult.model_validate_json(row["result_json"]) for row in rows]

    def list_committed_tool_calls(self, task_id: str) -> list[tuple[ToolCall, ToolResult]]:
        """Return committed calls in registration order for recovery cursor replay."""

        with connect(self.path) as connection:
            rows = connection.execute(
                """SELECT c.call_json, c.result_json FROM tool_calls AS c
                   JOIN task_tool_sequences AS s
                     ON s.task_id = c.task_id AND s.call_id = c.call_id
                   WHERE c.task_id = ? ORDER BY s.sequence""",
                (task_id,),
            ).fetchall()
        return [
            (
                ToolCall.model_validate_json(row["call_json"]),
                ToolResult.model_validate_json(row["result_json"]),
            )
            for row in rows
        ]

    def get_tool_diagnostic(
        self,
        task_id: str,
        call_id: str,
    ) -> tuple[ToolDiagnosticV1 | None, str]:
        """Read only the task's recorded diagnostic; never reconstruct old failures."""

        with connect(self.path) as connection:
            row = connection.execute(
                """SELECT * FROM task_history
                   WHERE task_id = ? AND source_key = ? AND kind = 'tool_diagnostic'""",
                (task_id, f"tool-diagnostic:{call_id}"),
            ).fetchone()
        if row is None:
            return None, "not_recorded"
        entry = HistoryEntry.model_validate(dict(row))
        if entry.content is None or not entry.readable:
            return None, "capture_incomplete"
        if content_hash(entry.content) != entry.content_sha256:
            raise ValueError("historical diagnostic hash mismatch")
        diagnostic = ToolDiagnosticV1.model_validate_json(entry.content)
        return diagnostic, "capture_incomplete" if entry.capture_incomplete else "recorded"

    def _verify_reduction_publication_tx(self, connection, checkpoint, current) -> None:
        from patchloop.context.fragments import verify_fragment_state
        from patchloop.context.reduction import can_commit_reduction, plan_reduction
        from patchloop.persistence_contracts import TieredPublicationConflict
        from patchloop.providers.base import ProviderRequest
        from patchloop.providers.context_budget import admit_context, window_budget

        completed = checkpoint.last_context_reduction
        if completed is None:
            return
        row = connection.execute(
            "SELECT payload_json FROM checkpoints WHERE task_id=?", (checkpoint.task_id,)
        ).fetchone()
        old = RuntimeCheckpoint.model_validate_json(row[0]) if row else None
        if old is not None and old.last_context_reduction == completed:
            return
        try:
            frozen = completed.tiered_state
            if (
                old is None
                or frozen is None
                or frozen.reduction_state is None
                or frozen.fragment_state is None
                or frozen.reduction_plan is None
                or frozen.publication_kind != "history_reduction"
                or frozen.phase != "accepted"
                or frozen.reduction_state.phase != "committed"
                or frozen.requests
                or frozen.accepted_response_ref is not None
            ):
                raise ValueError("invalid reduction publication")
            prepared = completed.model_copy(
                update={
                    "tiered_state": frozen.model_copy(
                        update={
                            "reduction_state": frozen.reduction_state.model_copy(
                                update={"phase": "prepared"}
                            ),
                        }
                    )
                }
            )
            if old.pending_context_compaction != prepared:
                raise ValueError("reduction intent CAS mismatch")
            if (
                old.cache_epoch_state is None
                or checkpoint.cache_epoch_state is None
                or old.cache_epoch_state.epoch_id != completed.source_epoch_id
                or checkpoint.cache_epoch_state.epoch_id != completed.target_epoch_id
                or checkpoint.cache_epoch_state.generation != old.cache_epoch_state.generation + 1
                or frozen.layout.publication.epoch_id != completed.target_epoch_id
                or frozen.layout.publication.publication_kind != "history_reduction"
            ):
                raise ValueError("reduction epoch changed")
            if (
                current.session_id is not None
                and connection.execute(
                    "SELECT 1 FROM turns WHERE session_id=? "
                    "AND json_extract(payload_json,'$.role')='user' "
                    "AND sequence>? LIMIT 1",
                    (current.session_id, checkpoint.consumed_input_sequence),
                ).fetchone()
            ):
                raise TieredPublicationConflict("tiered_input_changed", current.id)
            if (
                checkpoint.consumed_input_sequence != old.consumed_input_sequence
                or frozen.config != current.execution.tiered_compaction
                or frozen.config_hash != semantic_hash(frozen.config.model_dump(mode="json"))
                or (frozen.partition or {}).get("execution_hash")
                != semantic_hash(current.execution)
                or checkpoint.context_compactions != old.context_compactions
                or checkpoint.context_reductions != old.context_reductions + 1
                or checkpoint.last_tiered_compaction != old.last_tiered_compaction
                or checkpoint.tool_specifications != old.tool_specifications
            ):
                raise ValueError("reduction authority/accounting changed")
            source_hash = semantic_hash(
                {
                    "epoch": completed.source_epoch_id,
                    "messages": [m.model_dump(mode="json") for m in old.messages],
                    "tools": [t.model_dump(mode="json") for t in old.tool_specifications or ()],
                }
            )
            if (
                source_hash != completed.source_fingerprint
                or source_hash != frozen.reduction_state.source_hash
                or len(old.messages) != completed.source_message_count
            ):
                raise ValueError("reduction source changed")
            notes = connection.execute(
                "SELECT n.payload_json FROM task_note_revisions n JOIN "
                "(SELECT note_id,MAX(revision) revision FROM task_note_revisions WHERE task_id=? "
                "GROUP BY note_id) l ON n.note_id=l.note_id AND n.revision=l.revision "
                "WHERE n.task_id=? ORDER BY n.note_id",
                (current.id, current.id),
            ).fetchall()
            if frozen.notes_snapshot_hash != semantic_hash(
                {
                    "notes": [
                        TaskNoteContentV1.model_validate_json(note[0]).model_dump(mode="json")
                        for note in notes
                    ]
                }
            ):
                raise ValueError("reduction notes changed")
            manifest = frozen.fragment_state
            verify_fragment_state(manifest)
            if manifest.catalog.task_id != current.id:
                raise ValueError("reduction catalog task mismatch")
            records = [
                (manifest.catalog.history_ref, content_hash(manifest.catalog.model_dump_json()))
            ]
            fragments = {fragment.identity: fragment for fragment in manifest.fragments}
            records.extend(
                (entry.history_ref, content_hash(fragments[entry.identity].model_dump_json()))
                for entry in manifest.catalog.entries
            )
            records.extend(
                pair for source in manifest.sources for pair in source.ref_hashes.items()
            )
            for ref, expected in records:
                row = connection.execute(
                    "SELECT content, content_sha256, readable FROM task_history "
                    "WHERE task_id=? AND history_id=?",
                    (current.id, ref[8:]),
                ).fetchone()
                if (
                    row is None
                    or not row["readable"]
                    or row["content"] is None
                    or row["content_sha256"] != expected
                    or content_hash(row["content"]) != expected
                ):
                    raise ValueError("reduction evidence unavailable")
            binding = current.execution.provider
            if binding is None or frozen.window_budget != window_budget(
                current.budget.max_context_tokens, binding, frozen.config
            ):
                raise ValueError("reduction budget changed")
            request = ProviderRequest(
                request_id="verify-reduction",
                task_id=current.id,
                step_index=old.next_step_index,
                purpose="agent_step",
                messages=tuple(old.messages),
                tools=tuple(old.tool_specifications or ()),
                max_output_tokens=frozen.window_budget.G,
            )
            expected_plan = plan_reduction(
                request,
                frozen.config,
                manifest.catalog,
                manifest.fragments,
                manifest.sources,
                rule_version=frozen.reduction_plan.schema_version,
            )
            admission = admit_context(
                request.model_copy(update={"messages": tuple(checkpoint.messages)}),
                binding,
                request_input_limit=frozen.window_budget.B,
            )
            if (
                expected_plan != frozen.reduction_plan
                or checkpoint.messages != expected_plan.messages
                or checkpoint.context_publication_state != frozen.layout.publication
                or semantic_hash([m.model_dump(mode="json") for m in checkpoint.messages])
                != frozen.reduction_state.candidate_hash
                or frozen.layout_hash != semantic_hash(frozen.layout.model_dump(mode="json"))
                or not can_commit_reduction(
                    frozen.config,
                    original_units=expected_plan.original_units,
                    candidate_units=admission.estimated_input_tokens,
                    trigger_units=frozen.window_budget.C,
                    admission_fits=admission.fits,
                    integrity_valid=True,
                )
            ):
                raise ValueError("reduction candidate changed or does not fit")
        except (ValueError, KeyError) as exc:
            raise TieredPublicationConflict("state_consistency", checkpoint.task_id) from exc

    def _verify_harness_checkpoint_tx(
        self,
        connection: sqlite3.Connection,
        checkpoint: RuntimeCheckpoint,
        current: Task,
    ) -> None:
        """Validate both freeze and publication inside the existing checkpoint transaction."""
        from patchloop.context import harness_compaction as harness
        from patchloop.context.presentation import semantic_hash

        row = connection.execute(
            "SELECT payload_json FROM checkpoints WHERE task_id=?", (current.id,)
        ).fetchone()
        old = RuntimeCheckpoint.model_validate_json(row[0]) if row else None
        completed = checkpoint.last_harness_compaction
        publishing = completed is not None and (
            old is None or old.last_harness_compaction != completed
        )
        intent = completed if publishing else checkpoint.pending_context_compaction
        if intent is None or intent.harness_state is None:
            if old is not None and old.last_harness_compaction != completed:
                raise StateConsistencyError(
                    "harness publication journal changed", task_id=current.id
                )
            return
        try:
            frozen = intent.harness_state
            if old is None or old.append_only_state is None or old.cache_epoch_state is None:
                raise ValueError("missing committed harness source")
            prefix = old.append_only_state
            request = frozen.request
            budget = harness.compute_harness_budget(
                current.budget,
                frozen.binding,
                frozen.budget.output_limit,
                current.execution.harness_summary_mid_units,
            )
            if (
                current.execution.compression_policy != "harness_v1"
                or frozen.todo_policy != current.execution.todo_policy
                or frozen.task_notes_policy != current.execution.task_notes_policy
                or current.execution.provider != frozen.binding
                or frozen.config_hash != semantic_hash(current.execution)
                or frozen.task_budget_hash != semantic_hash(current.budget)
                or frozen.template_hash
                != harness.template_hash(current.execution.harness_summary_mid_units)
                or frozen.request_hash != semantic_hash(request)
                or request.request_id != intent.request_id
                or request.task_id != current.id
                or request.purpose is not ProviderRequestPurpose.EPOCH_COMPRESSION
                or request.input_revision != old.consumed_input_sequence
                or request.epoch_generation != old.cache_epoch_state.generation
                or frozen.messages != tuple(old.messages)
                or request.tools != tuple(old.tool_specifications or ())
                or checkpoint.tool_specifications != old.tool_specifications
                or intent.source_epoch_id != old.cache_epoch_state.epoch_id
                or intent.source_message_count != frozen.source_message_count
                or frozen.source_message_count != prefix.last_submitted_message_count
                or frozen.source_request_id != prefix.last_submitted_request_id
                or frozen.root_count != prefix.root_prefix_message_count
                or intent.source_fingerprint
                != harness.source_hash(intent.source_epoch_id, old.messages, request)
                or frozen.publication != old.context_publication_state
                or request.messages
                != (
                    *frozen.messages[: frozen.source_message_count],
                    ModelMessage(role="user", content=budget.instruction),
                )
                or request.max_output_tokens != budget.output_limit
                or not harness.admission(request, frozen, ordinary=False).fits
                or frozen.plan_hash
                != semantic_hash(
                    {"plan": None if current.plan is None else current.plan.model_dump(mode="json")}
                )
                or frozen.facts_hash
                != semantic_hash({"results": [r.model_dump(mode="json") for r in old.tool_history]})
            ):
                raise ValueError("harness source/configuration/authority changed")
            source = self._provider_request_row(connection, frozen.source_request_id)
            if (
                source is None
                or source.task_id != current.id
                or source.purpose is not ProviderRequestPurpose.AGENT_STEP
                or source.response is None
                or source.binding_fingerprint != frozen.binding.fingerprint
            ):
                raise ValueError("harness source request is not committed")
            if [
                semantic_hash(m) for m in request.messages[:-1]
            ] != prefix.last_submitted_message_fingerprints:
                raise ValueError("harness submitted prefix changed")
            note_rows = connection.execute(
                "SELECT n.payload_json FROM task_note_revisions n JOIN "
                "(SELECT note_id,MAX(revision) revision FROM task_note_revisions WHERE task_id=? "
                "GROUP BY note_id) l ON n.note_id=l.note_id AND n.revision=l.revision "
                "WHERE n.task_id=? ORDER BY n.note_id",
                (current.id, current.id),
            ).fetchall()
            if frozen.notes != [
                TaskNoteContentV1.model_validate_json(n[0]).model_dump(mode="json")
                for n in note_rows
            ]:
                raise ValueError("harness note revisions changed")
            user_rows = connection.execute(
                "SELECT * FROM task_history WHERE task_id=? AND kind='user_input' AND sequence<=? "
                "ORDER BY sequence",
                (current.id, intent.history_cursor),
            ).fetchall()
            if frozen.user_refs != harness.user_message_refs(
                old.messages,
                [HistoryEntry.model_validate(dict(r)) for r in user_rows],
                root_count=frozen.root_count,
                source_count=frozen.source_message_count,
                publication_indices=set(
                    frozen.publication.message_indices if frozen.publication else ()
                ),
                timestamps=bool(
                    current.execution.context_features
                    and current.execution.context_features.message_timestamps
                ),
            ):
                raise ValueError("harness user identity changed")
            initial = intent.model_copy(
                update={
                    "accepted_response_ref": None,
                    "harness_state": frozen.model_copy(
                        update={
                            "budget": budget,
                            "normalized_summary": None,
                            "observation": {},
                            "recent_indices": [],
                            "omit_note_bodies": False,
                        }
                    ),
                }
            )
            prepared = harness.prepare_candidate(initial)
            if old.pending_context_compaction is not None:
                prior = old.pending_context_compaction
                if prior.harness_state is None:
                    raise ValueError("harness replaced a different intent")
                if (
                    prior.model_copy(
                        update={
                            "accepted_response_ref": None,
                            "harness_state": prior.harness_state.model_copy(
                                update={"normalized_summary": None, "observation": {}}
                            ),
                        }
                    )
                    != prepared
                ):
                    raise ValueError("harness frozen intent changed")
            expected = prepared
            result = None
            if intent.accepted_response_ref is not None:
                receipt = self._provider_request_row(connection, intent.request_id)
                if (
                    receipt is None
                    or receipt.task_id != current.id
                    or receipt.response is None
                    or receipt.binding_fingerprint != frozen.binding.fingerprint
                    or receipt.input_digest
                    != ContinuationCodec.input_digest(
                        request.model_dump(
                            mode="json", exclude={"request_id", "total_timeout_seconds"}
                        )
                    )
                    or receipt.request_id not in checkpoint.accounted_provider_request_ids
                    or receipt.response.usage.input_tokens_reported is not True
                    or receipt.response.usage.output_tokens_reported is not True
                ):
                    raise ValueError("harness receipt missing or changed")
                expected, result = harness.accept_response(prepared, receipt.response)
            if expected != intent:
                raise ValueError("harness candidate authority cannot be reconstructed")
            if publishing:
                control = connection.execute(
                    "SELECT id FROM control_requests WHERE task_id=? AND status IN (?,?) LIMIT 1",
                    (current.id, ControlStatus.REQUESTED.value, ControlStatus.ACKNOWLEDGED.value),
                ).fetchone()
                if control is not None:
                    raise ControlRequested(current.id, control["id"])
                if (
                    old.pending_context_compaction != completed
                    or result is None
                    or checkpoint.pending_context_compaction is not None
                    or checkpoint.messages != result.messages
                    or checkpoint.context_publication_state != result.publication
                    or checkpoint.cache_epoch_state is None
                    or checkpoint.cache_epoch_state.epoch_id != intent.target_epoch_id
                    or checkpoint.cache_epoch_state.generation
                    != old.cache_epoch_state.generation + 1
                    or checkpoint.consumed_input_sequence != old.consumed_input_sequence
                    or checkpoint.context_compactions != old.context_compactions + 1
                ):
                    raise ValueError("harness publication CAS mismatch")
        except (ValueError, KeyError) as exc:
            raise StateConsistencyError(
                "harness publication consistency conflict", task_id=current.id
            ) from exc

    def save_checkpoint(
        self, checkpoint: RuntimeCheckpoint, *, lease_guard: LeaseGuard | None = None
    ) -> None:
        with connect_write(self.path) as connection:
            self._assert_legacy_write_guard(connection, checkpoint.task_id, lease_guard)
            current = self._require_task(connection, checkpoint.task_id)
            self._verify_harness_checkpoint_tx(connection, checkpoint, current)
            self._verify_reduction_publication_tx(connection, checkpoint, current)
            completed = checkpoint.last_tiered_compaction
            if completed is not None:
                from patchloop.persistence_contracts import TieredPublicationConflict

                old_row = connection.execute(
                    "SELECT payload_json FROM checkpoints WHERE task_id=?", (checkpoint.task_id,)
                ).fetchone()
                old = RuntimeCheckpoint.model_validate_json(old_row[0]) if old_row else None
                if old is None or old.last_tiered_compaction != completed:
                    frozen = completed.tiered_state
                    if (
                        old is None
                        or frozen is None
                        or frozen.phase != "accepted"
                        or old.pending_context_compaction != completed
                    ):
                        raise TieredPublicationConflict("state_consistency", checkpoint.task_id)
                    if current.session_id is not None:
                        pending = connection.execute(
                            "SELECT 1 FROM turns WHERE session_id=? "
                            "AND json_extract(payload_json,'$.role')='user' "
                            "AND sequence>? LIMIT 1",
                            (current.session_id, checkpoint.consumed_input_sequence),
                        ).fetchone()
                        if pending:
                            raise TieredPublicationConflict(
                                "tiered_input_changed", checkpoint.task_id
                            )
                    note_rows = connection.execute(
                        "SELECT n.payload_json FROM task_note_revisions n JOIN "
                        "(SELECT note_id,MAX(revision) revision FROM task_note_revisions "
                        "WHERE task_id=? GROUP BY note_id) l "
                        "ON n.note_id=l.note_id AND n.revision=l.revision "
                        "WHERE n.task_id=? ORDER BY n.note_id",
                        (current.id, current.id),
                    ).fetchall()
                    note_hash = semantic_hash(
                        {
                            "notes": [
                                TaskNoteContentV1.model_validate_json(r[0]).model_dump(mode="json")
                                for r in note_rows
                            ]
                        }
                    )
                    if frozen.notes_snapshot_hash != note_hash:
                        raise TieredPublicationConflict("state_consistency", checkpoint.task_id)
                    from patchloop.context.tiered import verify_evidence_publication

                    try:
                        verify_evidence_publication(frozen)
                        if frozen.fragment_state is not None:
                            from patchloop.context.tiered import parse_response

                            manifest = frozen.fragment_state
                            if manifest.catalog.task_id != checkpoint.task_id:
                                raise ValueError("fragment catalog belongs to a different task")
                            records = [
                                (manifest.catalog.history_ref, manifest.catalog.model_dump_json())
                            ]
                            fragment_map = {f.identity: f for f in manifest.fragments}
                            records.extend(
                                (entry.history_ref, fragment_map[entry.identity].model_dump_json())
                                for entry in manifest.catalog.entries
                            )
                            for ref, expected_body in records:
                                row = connection.execute(
                                    "SELECT content, content_sha256, readable FROM task_history "
                                    "WHERE task_id=? AND history_id=?",
                                    (checkpoint.task_id, ref[8:]),
                                ).fetchone()
                                if (
                                    row is None
                                    or not row["readable"]
                                    or row["content"] != expected_body
                                    or row["content_sha256"] != content_hash(expected_body)
                                ):
                                    raise ValueError(
                                        "frozen evidence record is unreadable or changed"
                                    )
                            for source in manifest.sources:
                                for ref, expected_hash in source.ref_hashes.items():
                                    row = connection.execute(
                                        "SELECT content, content_sha256, readable "
                                        "FROM task_history "
                                        "WHERE task_id=? AND history_id=?",
                                        (checkpoint.task_id, ref[8:]),
                                    ).fetchone()
                                    if (
                                        row is None
                                        or not row["readable"]
                                        or row["content"] is None
                                        or content_hash(row["content"]) != expected_hash
                                        or row["content_sha256"] != expected_hash
                                    ):
                                        raise ValueError("frozen fragment source changed")
                            accepted = next(
                                (
                                    record
                                    for record in frozen.requests
                                    if record.response_ref == frozen.accepted_response_ref
                                ),
                                None,
                            )
                            if accepted is None or not accepted.settled:
                                raise ValueError("fragment publication requires accepted receipt")
                            receipt = self._provider_request_row(
                                connection, accepted.request.request_id
                            )
                            if (
                                receipt is None
                                or receipt.task_id != checkpoint.task_id
                                or receipt.response is None
                                or receipt.request_id
                                not in checkpoint.accounted_provider_request_ids
                                or parse_response(
                                    receipt.response.content,
                                    selected_tier=frozen.selected_tier,
                                    available=frozen.available_tiers,
                                    phase="summary",
                                    prompt_version=frozen.config.prompt_version,
                                    publication_policy=frozen.config.publication_policy,
                                )
                                != manifest.accepted_candidate
                            ):
                                raise ValueError("accepted fragment receipt changed")
                        if frozen.window_budget is not None:
                            from patchloop.context.builder import ContextBuilder
                            from patchloop.context.tiered import publish_candidate
                            from patchloop.providers.context_budget import window_budget

                            binding = current.execution.provider
                            if binding is None or frozen.partition is None:
                                raise ValueError("missing frozen budget binding/partition")
                            if (
                                frozen.partition_hash != semantic_hash(frozen.partition)
                                or frozen.partition["execution_hash"]
                                != semantic_hash(current.execution)
                                or frozen.partition["message_digests"]
                                != [semantic_hash(m) for m in old.messages]
                                or frozen.window_budget
                                != window_budget(
                                    current.budget.max_context_tokens, binding, frozen.config
                                )
                            ):
                                raise ValueError("frozen budget/source/authority changed")
                            builder = ContextBuilder(
                                ordinary_limit=frozen.window_budget.B,
                                provider_binding=binding,
                                max_output_tokens=frozen.window_budget.G,
                                summary_cap=frozen.config.tier_limits_local_units["large"],
                                window_budget=frozen.window_budget,
                            )
                            if checkpoint.tool_specifications is None:
                                raise ValueError("publication omitted frozen tools")
                            published = publish_candidate(
                                frozen, builder, checkpoint.tool_specifications, binding
                            )
                            expected = published.publication.model_copy(
                                update={"compaction_cursor": completed.history_cursor}
                            )
                            if (
                                checkpoint.messages != published.messages
                                or checkpoint.context_publication_state != expected
                            ):
                                raise ValueError("publication differs from frozen admitted layout")
                        if frozen.evidence_state is not None:
                            from patchloop.context.summary_evidence import verify_state

                            if frozen.evidence_state.task_id != checkpoint.task_id:
                                raise ValueError("evidence belongs to a different task")
                            history_rows = connection.execute(
                                "SELECT * FROM task_history WHERE task_id=? ORDER BY sequence",
                                (checkpoint.task_id,),
                            ).fetchall()
                            verify_state(
                                frozen.evidence_state,
                                entries=[
                                    HistoryEntry.model_validate(dict(r)) for r in history_rows
                                ],
                                notes=[
                                    TaskNoteContentV1.model_validate_json(r[0]) for r in note_rows
                                ],
                            )
                    except ValueError as exc:
                        raise TieredPublicationConflict(
                            "state_consistency", checkpoint.task_id
                        ) from exc
            if (
                current.execution.append_only_optimization == "layered_v1"
                and checkpoint.plan != current.plan
            ):
                raise StateConsistencyError(
                    "checkpoint plan state consistency conflict", task_id=current.id
                )
            connection.execute(
                """
                INSERT INTO checkpoints (task_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    checkpoint.task_id,
                    self._redacted_json(checkpoint),
                    checkpoint.updated_at.isoformat(),
                ),
            )
            publication = checkpoint.context_publication_state
            if publication is not None:
                for index in publication.message_indices:
                    if index >= len(checkpoint.messages):
                        raise ValueError("context publication index exceeds checkpoint transcript")
                    message = checkpoint.messages[index]
                    if parse_context_block(message) is None:
                        raise ValueError("context publication index is not a program block")
                    self._append_history_tx(
                        connection,
                        checkpoint.task_id,
                        source_key=f"publication:{publication.epoch_id}:{index}",
                        kind="program_publication",
                        content=message.content,
                        created_at=checkpoint.updated_at,
                    )

    def get_checkpoint(self, task_id: str) -> RuntimeCheckpoint:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise TaskNotFoundError(f"checkpoint:{task_id}")
        return _adapt_checkpoint_json(row["payload_json"], RuntimeCheckpoint)

    def record_artifact(
        self, task_id: str, path: Path, *, lease_guard: LeaseGuard | None = None
    ) -> None:
        with connect_write(self.path) as connection:
            task = self._require_task(connection, task_id)
            if task.outcome is TaskOutcome.ACTIVE or lease_guard is not None:
                self._assert_legacy_write_guard(connection, task_id, lease_guard)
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

    def list_artifacts(self, task_id: str) -> list[Path]:
        with connect(self.path) as connection:
            rows = connection.execute(
                "SELECT path FROM artifacts WHERE task_id = ? ORDER BY name",
                (task_id,),
            ).fetchall()
        return [Path(row["path"].replace("\\", "/")) for row in rows]

    def cancel_task(self, task_id: str) -> Task:
        with connect_write(self.path) as connection:
            task = self._require_task(connection, task_id)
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
                    self._redacted_json(request),
                ),
            )
            if active is not None:
                return task
            task.transition(TaskStatus.CANCELLED)
            terminal = task.model_copy(update={"version": task.version + 1})
            self._write_task_row(connection, terminal)
            if terminal.session_id is not None:
                session = self._require_session(connection, terminal.session_id)
                if session.active_task_id == terminal.id:
                    self._write_session_row(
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

    def is_cancelled(self, task_id: str) -> bool:
        try:
            return self.get_task(task_id).status is TaskStatus.CANCELLED
        except TaskNotFoundError:
            return False

    def delete_task(self, task_id: str) -> None:
        """Delete runtime and memory state through SQLite foreign-key cascades."""

        with connect(self.path) as connection:
            cursor = connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        if cursor.rowcount == 0:
            raise TaskNotFoundError(task_id)

    # -- Session store surface (SRF-02) -------------------------------------

    def create_session(self, session: Session) -> Session:
        safe = self._redacted_session(session)
        with connect_write(self.path) as connection:
            if self._session_row(connection, safe.id) is not None:
                raise ValueError(f"session already exists: {safe.id}")
            self._insert_session_row(connection, safe)
            _, safe = self._journal(
                connection,
                safe,
                event_id=journal_event_id("session.created", safe.id, safe.version),
                event_type="session.created",
                data={"workspace_ref": safe.workspace_ref},
            )
            return safe

    def list_sessions(self, workspace_ref: str | None = None) -> list[Session]:
        query = "SELECT payload_json FROM sessions"
        parameters: tuple[str, ...] = ()
        if workspace_ref is not None:
            query += " WHERE workspace_ref = ?"
            parameters = (workspace_ref,)
        query += " ORDER BY created_at, id"
        with connect(self.path) as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [Session.model_validate_json(row["payload_json"]) for row in rows]

    def get_session(self, session_id: str) -> Session:
        with connect(self.path) as connection:
            session = self._session_row(connection, session_id)
        if session is None:
            raise KeyError(f"session not found: {session_id}")
        return session

    def close_session(self, session_id: str, *, expected_version: int) -> Session:
        with connect_write(self.path) as connection:
            session = self._require_session(connection, session_id)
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
            _, closed = self._journal(
                connection,
                closed,
                event_id=journal_event_id("session.closed", closed.id, closed.version),
                event_type="session.closed",
            )
            return closed

    def append_turn(self, turn: Turn, *, expected_version: int | None = None) -> Turn:
        safe = self._redacted_turn(turn)
        with connect_write(self.path) as connection:
            session = self._require_session(connection, safe.session_id)
            if session.status is SessionStatus.CLOSED:
                raise ValueError("cannot append a turn to a closed session")
            if safe.client_submission_id is not None:
                existing = self._turn_by_submission(
                    connection, safe.session_id, safe.client_submission_id
                )
                if existing is not None:
                    if self._same_turn_submission(existing, safe):
                        return existing
                    raise SubmissionConflict(session.id, safe.client_submission_id)
            if expected_version is not None and session.version != expected_version:
                raise StaleVersion(session.id, expected_version, session.version)
            if safe.task_id is not None:
                task = self._require_task(connection, safe.task_id)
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
                    self._redacted_json(assigned),
                ),
            )
            if assigned.task_id is not None and assigned.role.value == "user":
                task = self._require_task(connection, assigned.task_id)
                if task.execution.append_only_optimization == "layered_v1":
                    self._append_history_tx(
                        connection,
                        assigned.task_id,
                        source_key=f"turn:{assigned.id}",
                        kind="user_input",
                        content=assigned.content,
                        created_at=assigned.created_at,
                        event_id=assigned.id,
                    )
            _, _ = self._journal(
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

    def list_turns(self, session_id: str, *, after_sequence: int = 0) -> list[Turn]:
        with connect(self.path) as connection:
            self._require_session(connection, session_id)
            rows = connection.execute(
                """
                SELECT payload_json FROM turns
                WHERE session_id = ? AND sequence > ? ORDER BY sequence
                """,
                (session_id, after_sequence),
            ).fetchall()
        return [Turn.model_validate_json(row["payload_json"]) for row in rows]

    def start_task(self, session_id: str, task: Task, *, expected_version: int) -> Task:
        safe = self._redacted_task(task)
        with connect_write(self.path) as connection:
            session = self._require_session(connection, session_id)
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
            self._insert_task_row(connection, bound)
            _, _ = self._journal(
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

    # -- Conditional runtime store surface (SRF-02) ------------------------

    def prepare_task_execution(self, task: Task) -> Task:
        """Persist and Session-bind a legacy Task before ownership acquisition."""

        safe = self._redacted_task(task)
        with connect_write(self.path) as connection:
            current = self._task_row(connection, safe.id)
            if current is None:
                self._insert_task_row(connection, safe)
                current = safe
            if current.session_id is not None:
                session = self._require_session(connection, current.session_id)
                if session.active_task_id != current.id:
                    raise LeaseConflict(session.id, session.active_task_id)
                return current
            session_id = f"runtime-session-{current.id}"
            runtime_session = self._session_row(connection, session_id)
            if runtime_session is None:
                runtime_session = Session(
                    id=session_id,
                    workspace_ref=current.repository,
                    active_task_id=current.id,
                )
                self._insert_session_row(connection, runtime_session)
            elif runtime_session.active_task_id not in {None, current.id}:
                raise LeaseConflict(runtime_session.id, runtime_session.active_task_id)
            bound = current.model_copy(
                update={
                    "session_id": runtime_session.id,
                    "version": current.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            self._write_task_row(connection, bound)
            if runtime_session.active_task_id is None:
                self._write_session_row(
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

    def create_task(self, task: Task) -> Task:
        """Create a Task without the legacy upsert semantics."""

        safe = self._redacted_task(task)
        with connect_write(self.path) as connection:
            if self._task_row(connection, safe.id) is not None:
                raise ValueError(f"task already exists: {safe.id}")
            if safe.session_id is not None:
                session = self._require_session(connection, safe.session_id)
            self._insert_task_row(connection, safe)
            if safe.session_id is not None:
                self._journal(
                    connection,
                    session,
                    event_id=journal_event_id("task.created", safe.id, safe.version),
                    event_type="task.created",
                    task_id=safe.id,
                )
        return safe

    def update_task(
        self,
        task: Task,
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> Task:
        """Conditionally replace a Task and fence stale writers."""

        safe = self._redacted_task(task)
        with connect_write(self.path) as connection:
            current = self._require_task(connection, safe.id)
            self._check_version(safe.id, current.version, expected_version)
            if current.session_id is not None:
                if lease_guard is None:
                    raise LeaseLost(current.id)
                self._assert_guard(connection, lease_guard)
            self._validate_task_update(current, safe)
            updated = safe.model_copy(
                update={"version": current.version + 1, "updated_at": datetime.now(UTC)}
            )
            self._write_task_row(connection, updated)
            session: Session | None = None
            if updated.outcome is not TaskOutcome.ACTIVE and updated.session_id is not None:
                session = self._require_session(connection, updated.session_id)
                if session.active_task_id == updated.id:
                    session = session.model_copy(
                        update={
                            "active_task_id": None,
                            "version": session.version + 1,
                            "updated_at": datetime.now(UTC),
                        }
                    )
            elif updated.session_id is not None:
                session = self._require_session(connection, updated.session_id)
            if session is not None:
                self._journal(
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

    def claim_execution(
        self,
        execution: Execution,
        *,
        expected_version: int | None = None,
        now: datetime | None = None,
    ) -> Execution:
        safe = self._redacted_model(execution, Execution)
        current_time = datetime.now(UTC) if now is None else now
        if safe.lease_expires_at <= current_time:
            raise ValueError("execution lease must expire in the future")
        with connect_write(self.path) as connection:
            session = self._require_session(connection, safe.session_id)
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
                if active.lease_expires_at > current_time:
                    raise LeaseConflict(safe.session_id, active.owner_id)
                takeover = True
                self._expire_execution_row(connection, active, current_time)
            task = self._require_task(connection, safe.task_id)
            self._check_version(task.id, task.version, expected_version)
            if task.session_id != safe.session_id:
                raise ValueError("execution session does not own its task")
            if task.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED:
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
                if active.lease_expires_at > current_time:
                    raise LeaseConflict(safe.task_id, active.owner_id)
                takeover = True
                self._expire_execution_row(connection, active, current_time)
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
            self._insert_execution_row(connection, claimed)
            running_task = task.model_copy(
                update={
                    "runtime_condition": TaskRuntimeCondition.RUNNING,
                    "version": task.version + 1,
                    "updated_at": current_time,
                }
            )
            self._write_task_row(connection, running_task)
            event_type = "lease.takeover" if takeover else "lease.acquired"
            self._journal(
                connection,
                session,
                event_id=journal_event_id(event_type, claimed.id, claimed.generation),
                event_type=event_type,
                task_id=task.id,
                data={
                    "execution_id": claimed.id,
                    "scope": "execution",
                    "resource_id": claimed.task_id,
                    "owner_summary": lease_owner_summary(claimed.owner_id),
                    "generation": claimed.generation,
                    "recovery_advice": (
                        "verify prior managed commands before writes"
                        if takeover
                        else "renew before lease expiry"
                    ),
                },
            )
            return claimed

    def renew_execution(
        self, lease_guard: LeaseGuard, *, now: datetime, lease_expires_at: datetime
    ) -> Execution:
        if lease_expires_at <= now:
            raise ValueError("renewed execution lease must expire in the future")
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard, now=now)
            renewed = execution.model_copy(
                update={
                    "lease_expires_at": lease_expires_at,
                    "version": execution.version + 1,
                    "updated_at": now,
                }
            )
            self._write_execution_row(connection, renewed)
            return renewed

    def release_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> None:
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard, now=now)
            released = execution.model_copy(
                update={
                    "status": ExecutionStatus.RELEASED,
                    "version": execution.version + 1,
                    "updated_at": now,
                }
            )
            self._write_execution_row(connection, released)
            task = self._require_task(connection, released.task_id)
            if task.runtime_condition is TaskRuntimeCondition.RUNNING:
                idle_task = task.model_copy(
                    update={
                        "runtime_condition": TaskRuntimeCondition.IDLE,
                        "version": task.version + 1,
                        "updated_at": now,
                    }
                )
                self._write_task_row(connection, idle_task)
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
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

    def assert_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> Execution:
        with connect(self.path) as connection:
            return self._assert_guard(connection, lease_guard, now=now)

    def acquire_workspace_writer(
        self, lease: WorkspaceLease, *, lease_guard: LeaseGuard, now: datetime
    ) -> WorkspaceLease:
        safe = self._redacted_model(lease, WorkspaceLease)
        if safe.lease_expires_at <= now:
            raise ValueError("workspace lease must expire in the future")
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard, now=now)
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
            existing = (
                None if existing_row is None else self._workspace_lease_from_row(existing_row)
            )
            if existing is not None and existing.lease_expires_at > now:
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
                    acquired.lease_expires_at.isoformat(),
                    acquired.acquired_at.isoformat(),
                    acquired.updated_at.isoformat(),
                ),
            )
            event_type = "lease.takeover" if takeover else "lease.acquired"
            self._journal(
                connection,
                self._require_session(connection, acquired.session_id),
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
        self,
        lease_guard: WorkspaceLeaseGuard,
        *,
        now: datetime,
        lease_expires_at: datetime,
    ) -> WorkspaceLease:
        if lease_expires_at <= now:
            raise ValueError("renewed workspace lease must expire in the future")
        with connect_write(self.path) as connection:
            existing = self._assert_workspace_guard(connection, lease_guard, now=now)
            renewed = existing.model_copy(
                update={"lease_expires_at": lease_expires_at, "updated_at": now}
            )
            self._write_workspace_lease_row(connection, renewed)
            return renewed

    def release_workspace_writer(self, lease_guard: WorkspaceLeaseGuard, *, now: datetime) -> None:
        with connect_write(self.path) as connection:
            existing = self._assert_workspace_guard(connection, lease_guard, now=now)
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
            self._journal(
                connection,
                self._require_session(connection, existing.session_id),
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
        self, lease_guard: WorkspaceLeaseGuard, *, now: datetime
    ) -> WorkspaceLease:
        with connect(self.path) as connection:
            return self._assert_workspace_guard(connection, lease_guard, now=now)

    def register_managed_command(
        self, identity: ManagedCommandIdentity, *, lease_guard: LeaseGuard
    ) -> ManagedCommandIdentity:
        """Persist a verifiable process/container identity before command work proceeds."""

        safe = self._redacted_model(identity, ManagedCommandIdentity)
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            if safe.execution_id != execution.id:
                raise LeaseLost(execution.task_id)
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
                    self._redacted_json(safe),
                ),
            )
        return safe

    def finish_managed_command(self, identity: ManagedCommandIdentity) -> ManagedCommandIdentity:
        """Record cleanup outcome using immutable identity, including after lease loss."""

        safe = self._redacted_model(identity, ManagedCommandIdentity)
        if safe.status is ManagedCommandStatus.RUNNING:
            raise ValueError("a finished managed command cannot remain running")
        with connect_write(self.path) as connection:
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
                    self._redacted_json(safe),
                    safe.id,
                    ManagedCommandStatus.RUNNING.value,
                    ManagedCommandStatus.CLEANUP_FAILED.value,
                ),
            )
        return safe

    def list_managed_commands(
        self, execution_id: str, *, active_only: bool = False
    ) -> list[ManagedCommandIdentity]:
        query = "SELECT payload_json FROM managed_commands WHERE execution_id = ?"
        parameters: tuple[object, ...] = (execution_id,)
        if active_only:
            query += " AND status = ?"
            parameters += (ManagedCommandStatus.RUNNING.value,)
        query += " ORDER BY started_at, id"
        with connect(self.path) as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [ManagedCommandIdentity.model_validate_json(row["payload_json"]) for row in rows]

    def recovery_commands_for_task(
        self, task_id: str, *, now: datetime
    ) -> list[ManagedCommandIdentity]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT managed_commands.payload_json
                FROM managed_commands
                JOIN executions ON executions.id = managed_commands.execution_id
                WHERE executions.task_id = ? AND executions.lease_expires_at <= ?
                    AND managed_commands.status IN (?, ?)
                ORDER BY managed_commands.started_at, managed_commands.id
                """,
                (
                    task_id,
                    now.isoformat(),
                    ManagedCommandStatus.RUNNING.value,
                    ManagedCommandStatus.CLEANUP_FAILED.value,
                ),
            ).fetchall()
        return [ManagedCommandIdentity.model_validate_json(row["payload_json"]) for row in rows]

    def recovery_commands_for_workspace(
        self, workspace_id: str, *, now: datetime
    ) -> list[ManagedCommandIdentity]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT managed_commands.payload_json
                FROM workspace_leases
                JOIN managed_commands
                    ON managed_commands.execution_id = workspace_leases.execution_id
                WHERE workspace_leases.workspace_id = ?
                    AND workspace_leases.lease_expires_at <= ?
                    AND managed_commands.status IN (?, ?)
                ORDER BY managed_commands.started_at, managed_commands.id
                """,
                (
                    workspace_id,
                    now.isoformat(),
                    ManagedCommandStatus.RUNNING.value,
                    ManagedCommandStatus.CLEANUP_FAILED.value,
                ),
            ).fetchall()
        return [ManagedCommandIdentity.model_validate_json(row["payload_json"]) for row in rows]

    def mark_command_recovery_required(
        self, identity: ManagedCommandIdentity, *, cleanup_info: str
    ) -> str:
        with connect_write(self.path) as connection:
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
            self._write_execution_row(connection, recovery_execution)
            task = self._require_task(connection, execution.task_id)
            recovery_task = task.model_copy(
                update={
                    "runtime_condition": TaskRuntimeCondition.RECOVERY_REQUIRED,
                    "version": task.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            self._write_task_row(connection, recovery_task)
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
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

    def get_execution(self, execution_id: str) -> Execution:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM executions WHERE id = ?", (execution_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"execution not found: {execution_id}")
        return Execution.model_validate_json(row["payload_json"])

    def list_executions(self, task_id: str) -> list[Execution]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM executions
                WHERE task_id = ? ORDER BY generation, created_at, id
                """,
                (task_id,),
            ).fetchall()
        return [Execution.model_validate_json(row["payload_json"]) for row in rows]

    def prepare_effects(
        self,
        effects: Sequence[Effect],
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> list[Effect]:
        if not effects:
            return []
        safe_effects = [self._redacted_effect(effect) for effect in effects]
        task_ids = {effect.task_id for effect in safe_effects}
        if len(task_ids) != 1:
            raise ValueError("one prepare batch must belong to one task")
        task_id = next(iter(task_ids))
        with connect_write(self.path) as connection:
            task = self._require_task(connection, task_id)
            if task.session_id is not None:
                if lease_guard is None:
                    raise LeaseLost(task_id)
                self._assert_guard(connection, lease_guard)
            prepared: list[Effect] = []
            new_effects: list[Effect] = []
            for effect in safe_effects:
                existing = self._effect_by_id_or_identity(connection, effect)
                if existing is not None:
                    existing.assert_identity_compatible(effect)
                    prepared.append(existing)
                    continue
                pending = next(
                    (
                        candidate
                        for candidate in new_effects
                        if candidate.id == effect.id
                        or candidate.identity_key() == effect.identity_key()
                    ),
                    None,
                )
                if pending is not None:
                    pending.assert_identity_compatible(effect)
                    prepared.append(pending)
                    continue
                new_effects.append(effect)
                prepared.append(effect)
            if new_effects:
                self._check_version(task_id, task.version, expected_version)
                for effect in new_effects:
                    self._insert_effect_row(connection, effect)
                if task.session_id is not None:
                    effect_ids = [effect.id for effect in new_effects]
                    self._journal(
                        connection,
                        self._require_session(connection, task.session_id),
                        event_id=journal_event_id(
                            "effects.prepared", task.id, ",".join(effect_ids)
                        ),
                        event_type="effects.prepared",
                        task_id=task.id,
                        data={"effect_ids": effect_ids},
                    )
            return prepared

    def prepare_effect_batch(
        self,
        step: AgentStep,
        effects: Sequence[Effect],
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
        provider_request_id: str | None = None,
    ) -> list[Effect]:
        """Atomically persist one provider response and its ordered Effect identities."""

        if step.model_response is None:
            raise ValueError("an Effect batch requires a persisted model response")
        if step.effect_ids != [effect.id for effect in effects]:
            raise ValueError("step Effect IDs must preserve batch order")
        if any(
            effect.task_id != step.task_id
            or effect.step_id != step.id
            or effect.batch_position != position
            for position, effect in enumerate(effects)
        ):
            raise ValueError("Effect batch does not match its Step")
        safe_step = self._redacted_model(step, AgentStep)
        safe_effects = [self._redacted_effect(effect) for effect in effects]
        with connect_write(self.path) as connection:
            task = self._require_task(connection, step.task_id)
            self._assert_legacy_write_guard(connection, step.task_id, lease_guard)
            self._check_version(task.id, task.version, expected_version)
            provider_request = None
            if provider_request_id is not None:
                if lease_guard is None or lease_guard.task_id != step.task_id:
                    raise LeaseLost(step.task_id)
                self._assert_guard(connection, lease_guard)
                provider_request = self._provider_request_row(connection, provider_request_id)
                if provider_request is None:
                    raise KeyError(f"provider request not found: {provider_request_id}")
                if provider_request.task_id != step.task_id:
                    raise ProviderRequestConflict(
                        provider_request_id, "provider request belongs to another task"
                    )
                if provider_request.status not in {
                    ProviderRequestStatus.RESPONSE_READY,
                    ProviderRequestStatus.COMPLETED,
                }:
                    raise ProviderRequestConflict(
                        provider_request_id, "provider response is not complete"
                    )
                if provider_request.response is None or self._canonical_payload(
                    provider_request.response.model_dump(mode="json")
                ) != self._canonical_payload(safe_step.model_response):
                    raise ProviderRequestConflict(
                        provider_request_id, "Step response differs from provider response"
                    )
            existing_step_row = connection.execute(
                "SELECT payload_json FROM agent_steps WHERE task_id = ? AND step_index = ?",
                (step.task_id, step.index),
            ).fetchone()
            if existing_step_row is not None:
                existing_step = AgentStep.model_validate_json(existing_step_row["payload_json"])
                if (
                    existing_step.id != safe_step.id
                    or (
                        existing_step.model_response is not None
                        and existing_step.model_response != safe_step.model_response
                    )
                    or (
                        existing_step.effect_ids
                        and existing_step.effect_ids != safe_step.effect_ids
                    )
                ):
                    from patchloop.persistence_contracts import EffectIdentityConflict

                    raise EffectIdentityConflict(
                        safe_step.id, (safe_step.task_id, safe_step.id, safe_step.index)
                    )
            prepared: list[Effect] = []
            new_effects: list[Effect] = []
            for effect in safe_effects:
                existing = self._effect_by_id_or_identity(connection, effect)
                if existing is not None:
                    existing.assert_identity_compatible(effect)
                    prepared.append(existing)
                else:
                    new_effects.append(effect)
                    prepared.append(effect)
            connection.execute(
                """
                INSERT INTO agent_steps (task_id, step_index, payload_json)
                VALUES (?, ?, ?)
                ON CONFLICT(task_id, step_index) DO UPDATE SET
                    payload_json = excluded.payload_json
                """,
                (safe_step.task_id, safe_step.index, self._redacted_json(safe_step)),
            )
            for effect in new_effects:
                self._insert_effect_row(connection, effect)
            if new_effects and task.session_id is not None:
                effect_ids = [effect.id for effect in new_effects]
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id("effects.prepared", task.id, ",".join(effect_ids)),
                    event_type="effects.prepared",
                    task_id=task.id,
                    data={"effect_ids": effect_ids, "step_id": safe_step.id},
                )
            if (
                provider_request is not None
                and provider_request.status is ProviderRequestStatus.RESPONSE_READY
            ):
                assert provider_request_id is not None
                completed = provider_request.model_copy(
                    update={
                        "status": ProviderRequestStatus.COMPLETED,
                        "updated_at": datetime.now(UTC),
                    }
                )
                self._write_provider_request(connection, completed)
                if task.session_id is not None:
                    self._journal(
                        connection,
                        self._require_session(connection, task.session_id),
                        event_id=journal_event_id(
                            "provider.request.completed",
                            provider_request_id,
                            completed.updated_at.isoformat(),
                        ),
                        event_type="provider.request.completed",
                        task_id=task.id,
                        data={"request_id": provider_request_id},
                    )
            return prepared

    def begin_provider_request(
        self, record: ProviderRequestRecord, *, lease_guard: LeaseGuard
    ) -> ProviderRequestRecord:
        if record.status is not ProviderRequestStatus.PENDING or record.response is not None:
            raise ValueError("new provider request must be pending and have no response")
        with connect_write(self.path) as connection:
            self._assert_guard(connection, lease_guard)
            if lease_guard.task_id != record.task_id:
                raise LeaseLost(record.task_id)
            self._require_task(connection, record.task_id)
            existing = self._provider_request_row(connection, record.request_id)
            if existing is not None:
                if _provider_request_identity(existing) != _provider_request_identity(record):
                    raise ProviderRequestConflict(record.request_id)
                if existing.status is ProviderRequestStatus.INVALIDATED:
                    raise ProviderRequestConflict(
                        record.request_id, "provider request was invalidated"
                    )
                return existing
            logical = connection.execute(
                """
                SELECT payload_json FROM provider_requests
                WHERE task_id = ? AND purpose = ? AND step_index = ?
                    AND epoch_generation = ? AND input_revision = ? AND compression_part = ?
                """,
                (
                    record.task_id,
                    record.purpose.value,
                    record.step_index,
                    record.epoch_generation,
                    record.input_revision,
                    record.compression_part,
                ),
            ).fetchone()
            if logical is not None:
                current = ProviderRequestRecord.model_validate_json(logical["payload_json"])
                if _provider_request_identity(current) != _provider_request_identity(record):
                    raise ProviderRequestConflict(
                        record.request_id,
                        "logical provider request already exists with different input",
                    )
                if current.status is ProviderRequestStatus.INVALIDATED:
                    raise ProviderRequestConflict(
                        record.request_id, "provider request was invalidated"
                    )
                return current
            self._write_provider_request(connection, record)
            task = self._require_task(connection, record.task_id)
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id("provider.request.started", record.request_id, 1),
                    event_type="provider.request.started",
                    task_id=task.id,
                    data={"request_id": record.request_id, "purpose": record.purpose.value},
                )
            return record

    def begin_provider_attempt(
        self, record: ProviderAttemptRecord, *, lease_guard: LeaseGuard
    ) -> ProviderAttemptRecord:
        if record.status is not ProviderAttemptStatus.RUNNING:
            raise ValueError("new provider attempt must be running")
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            if (
                record.execution_id != execution.id
                or record.execution_id != lease_guard.execution_id
            ):
                raise LeaseLost(lease_guard.task_id)
            request = self._provider_request_row(connection, record.request_id)
            if request is None:
                raise KeyError(f"provider request not found: {record.request_id}")
            if request.task_id != execution.task_id:
                raise LeaseLost(lease_guard.task_id)
            if request.status is not ProviderRequestStatus.PENDING:
                raise ProviderRequestConflict(
                    request.request_id, "provider request is not awaiting an attempt"
                )
            current = connection.execute(
                "SELECT payload_json FROM provider_attempts WHERE id = ?", (record.attempt_id,)
            ).fetchone()
            if current is not None:
                existing = ProviderAttemptRecord.model_validate_json(current["payload_json"])
                if existing == record:
                    return existing
                raise ProviderRequestConflict(
                    record.request_id, "provider attempt identity conflict"
                )
            rows = connection.execute(
                """
                SELECT payload_json FROM provider_attempts
                WHERE provider_request_id = ? ORDER BY ordinal
                """,
                (record.request_id,),
            ).fetchall()
            existing_attempts = [
                ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows
            ]
            if record.ordinal != len(existing_attempts) + 1:
                raise ProviderRequestConflict(
                    record.request_id, "provider attempt ordinal is not sequential"
                )
            now = datetime.now(UTC)
            for prior in existing_attempts:
                if prior.status is ProviderAttemptStatus.RUNNING:
                    interrupted = prior.model_copy(
                        update={
                            "status": ProviderAttemptStatus.INTERRUPTED,
                            "finished_at": now,
                            "usage_status": (
                                ProviderUsageStatus.REPORTED
                                if prior.usage is not None and not prior.usage_conflict
                                else ProviderUsageStatus.UNKNOWN
                            ),
                        }
                    )
                    self._write_provider_attempt(connection, interrupted)
                    self._journal_provider_attempt(
                        connection,
                        request.task_id,
                        interrupted,
                        "provider.attempt.interrupted",
                    )
            self._write_provider_attempt(connection, record)
            self._journal_provider_attempt(
                connection, request.task_id, record, "provider.attempt.started"
            )
            return record

    def record_provider_usage(
        self,
        attempt_id: str,
        usage: ModelUsage | None,
        *,
        lease_guard: LeaseGuard,
        diagnostics: dict[str, str] | None = None,
    ) -> ProviderAttemptRecord:
        """Persist a final usage candidate before its response is accepted or failed."""
        if usage is not None and (
            usage.input_tokens_reported is not True
            or usage.output_tokens_reported is not True
            or not usage.usage_consistent
        ):
            raise ValueError("final usage requires complete consistent counts")
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            attempt = self._provider_attempt_row(connection, attempt_id)
            if attempt is None:
                raise KeyError(attempt_id)
            request = self._provider_request_row(connection, attempt.request_id)
            if (
                request is None
                or request.task_id != execution.task_id
                or attempt.execution_id != execution.id
            ):
                raise LeaseLost(lease_guard.task_id)
            if attempt.status is not ProviderAttemptStatus.RUNNING:
                raise ProviderRequestConflict(
                    attempt.request_id, "usage requires an active attempt"
                )
            conflict = (
                attempt.usage_conflict
                or usage is None
                or (attempt.usage is not None and attempt.usage != usage)
            )
            if conflict:
                usage = None
            if attempt.usage == usage and attempt.usage_conflict == conflict:
                return attempt
            updated = attempt.model_copy(
                update={
                    **termination_details(**(diagnostics or {})),
                    "usage": usage,
                    "usage_conflict": conflict,
                    "usage_status": ProviderUsageStatus.UNKNOWN
                    if conflict
                    else ProviderUsageStatus.REPORTED,
                    "request_sent": True,
                }
            )
            self._write_provider_attempt(connection, updated)
            self._journal_provider_attempt(
                connection,
                request.task_id,
                updated,
                "provider.attempt.usage_conflict" if conflict else "provider.attempt.usage",
            )
            return updated

    def finish_provider_attempt(
        self,
        attempt_id: str,
        outcome: ProviderAttemptOutcome,
        *,
        lease_guard: LeaseGuard,
    ) -> ProviderAttemptRecord:
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            attempt = self._provider_attempt_row(connection, attempt_id)
            if attempt is None:
                raise KeyError(f"provider attempt not found: {attempt_id}")
            request = self._provider_request_row(connection, attempt.request_id)
            if request is None or request.task_id != execution.task_id:
                raise LeaseLost(lease_guard.task_id)
            if attempt.execution_id != execution.id:
                raise LeaseLost(lease_guard.task_id)
            if attempt.status is not ProviderAttemptStatus.RUNNING:
                if attempt.status is outcome.status:
                    return attempt
                raise ProviderRequestConflict(
                    attempt.request_id, "provider attempt already has another outcome"
                )
            finished = attempt.model_copy(
                update={
                    "status": outcome.status,
                    "finished_at": datetime.now(UTC),
                    "error_kind": outcome.error_kind,
                    "safe_message": self.redactor.redact_text(outcome.safe_message or "") or None,
                    "usage_status": outcome.usage_status,
                    "usage": outcome.usage,
                    "request_sent": outcome.request_sent,
                    "finish_reason": outcome.finish_reason or attempt.finish_reason,
                    "response_status": outcome.response_status or attempt.response_status,
                    "incomplete_reason": outcome.incomplete_reason or attempt.incomplete_reason,
                }
            )
            self._write_provider_attempt(connection, finished)
            self._journal_provider_attempt(
                connection,
                request.task_id,
                finished,
                f"provider.attempt.{finished.status.value}",
            )
            return finished

    def commit_provider_response(
        self,
        request_id: str,
        response: ModelResponse,
        *,
        lease_guard: LeaseGuard,
    ) -> ProviderRequestRecord:
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            if execution.task_id != lease_guard.task_id:
                raise LeaseLost(lease_guard.task_id)
            request = self._provider_request_row(connection, request_id)
            if request is None:
                raise KeyError(f"provider request not found: {request_id}")
            if request.task_id != execution.task_id:
                raise LeaseLost(lease_guard.task_id)
            safe_response = self.continuation_codec.to_storage(response)
            if request.status in {
                ProviderRequestStatus.RESPONSE_READY,
                ProviderRequestStatus.COMPLETED,
            }:
                if request.response == safe_response:
                    return request
                raise ProviderRequestConflict(
                    request_id, "provider response conflicts with committed response"
                )
            attempt = self._active_provider_attempt(connection, request_id, execution.id)
            if attempt is None:
                raise ProviderRequestConflict(request_id, "complete response has no active attempt")
            digest = self.continuation_codec.response_digest(safe_response)
            status = (
                ProviderRequestStatus.COMPLETED
                if request.purpose.value == "epoch_compression"
                else ProviderRequestStatus.RESPONSE_READY
            )
            updated = request.model_copy(
                update={
                    "status": status,
                    "response": safe_response,
                    "response_sha256": digest,
                    "usage": safe_response.usage,
                    "updated_at": datetime.now(UTC),
                }
            )
            succeeded = attempt.model_copy(
                update={
                    **termination_details(
                        finish_reason=safe_response.finish_reason,
                        response_status=safe_response.response_status,
                        incomplete_reason=safe_response.incomplete_reason,
                    ),
                    "status": ProviderAttemptStatus.SUCCEEDED,
                    "finished_at": updated.updated_at,
                    "usage_status": _provider_usage_status(safe_response.usage),
                    "usage": safe_response.usage,
                    "request_sent": True,
                }
            )
            self._write_provider_request(connection, updated)
            self._write_provider_attempt(connection, succeeded)
            task = self._require_task(connection, request.task_id)
            if task.execution.append_only_optimization == "layered_v1":
                model_content = json.dumps(
                    {
                        "content": safe_response.content,
                        "tool_calls": [
                            call.model_dump(mode="json") for call in safe_response.tool_calls
                        ],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                self._append_history_tx(
                    connection,
                    request.task_id,
                    source_key=f"provider-response:{request_id}",
                    kind="model_response",
                    content=model_content,
                    created_at=updated.updated_at,
                    request_id=request_id,
                )
            self._journal_provider_attempt(
                connection, request.task_id, succeeded, "provider.attempt.succeeded"
            )
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id(
                        "provider.response.saved", request_id, updated.updated_at.isoformat()
                    ),
                    event_type="provider.response.saved",
                    task_id=task.id,
                    data={
                        "request_id": request_id,
                        "status": status.value,
                        "response_sha256": digest,
                    },
                )
            return updated

    def record_provider_failed_response(
        self, attempt_id: str, response: ModelResponse, *, lease_guard: LeaseGuard
    ) -> None:
        """Failure evidence is stored separately and can never become a committed assistant."""
        safe = self.continuation_codec.to_storage(response)
        with connect_write(self.path) as connection:
            attempt = self._provider_attempt_row(connection, attempt_id)
            if attempt is None:
                raise KeyError(attempt_id)
            request = self._provider_request_row(connection, attempt.request_id)
            if request is None:
                raise KeyError(attempt.request_id)
            self._assert_legacy_write_guard(connection, request.task_id, lease_guard)
            digest = ContinuationCodec.response_digest(safe)
            if attempt.failed_response_sha256 not in {None, digest}:
                raise ValueError("failed response evidence changed")
            updated = attempt.model_copy(
                update={"failed_response": safe, "failed_response_sha256": digest}
            )
            connection.execute(
                "UPDATE provider_attempts SET payload_json=? WHERE id=?",
                (self._redacted_json(updated), attempt_id),
            )

    def get_provider_request(self, request_id: str) -> ProviderRequestRecord:
        with connect(self.path) as connection:
            record = self._provider_request_row(connection, request_id)
        if record is None:
            raise KeyError(f"provider request not found: {request_id}")
        return record

    def list_provider_attempts(self, request_id: str) -> list[ProviderAttemptRecord]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM provider_attempts
                WHERE provider_request_id = ? ORDER BY ordinal
                """,
                (request_id,),
            ).fetchall()
        return [ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows]

    def invalidate_provider_request(
        self, request_id: str, *, lease_guard: LeaseGuard
    ) -> ProviderRequestRecord:
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            request = self._provider_request_row(connection, request_id)
            if request is None:
                raise KeyError(f"provider request not found: {request_id}")
            if request.task_id != execution.task_id:
                raise LeaseLost(lease_guard.task_id)
            if request.status is ProviderRequestStatus.INVALIDATED:
                return request
            if request.status is ProviderRequestStatus.COMPLETED:
                raise ProviderRequestConflict(
                    request_id, "completed provider request cannot be invalidated"
                )
            now = datetime.now(UTC)
            for attempt in self._provider_attempts_for_request(connection, request_id):
                if attempt.status is ProviderAttemptStatus.RUNNING:
                    interrupted = attempt.model_copy(
                        update={
                            "status": ProviderAttemptStatus.INTERRUPTED,
                            "finished_at": now,
                            "usage_status": (
                                ProviderUsageStatus.REPORTED
                                if attempt.usage is not None and not attempt.usage_conflict
                                else ProviderUsageStatus.UNKNOWN
                            ),
                        }
                    )
                    self._write_provider_attempt(connection, interrupted)
                    self._journal_provider_attempt(
                        connection,
                        request.task_id,
                        interrupted,
                        "provider.attempt.interrupted",
                    )
            invalidated = request.model_copy(
                update={
                    "status": ProviderRequestStatus.INVALIDATED,
                    "response": None,
                    "response_sha256": None,
                    "usage": None,
                    "updated_at": now,
                }
            )
            self._write_provider_request(connection, invalidated)
            task = self._require_task(connection, request.task_id)
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id(
                        "provider.request.invalidated", request_id, request.input_revision
                    ),
                    event_type="provider.request.invalidated",
                    task_id=task.id,
                    data={"request_id": request_id, "input_revision": request.input_revision},
                )
            return invalidated

    def get_effect(self, effect_id: str) -> Effect:
        with connect(self.path) as connection:
            effect = self._effect_row(connection, effect_id)
        if effect is None:
            raise KeyError(f"effect not found: {effect_id}")
        return effect

    def list_effects(self, task_id: str) -> list[Effect]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM effects
                WHERE task_id = ? ORDER BY step_id, batch_position
                """,
                (task_id,),
            ).fetchall()
        return [Effect.model_validate_json(row["payload_json"]) for row in rows]

    def decide_approval(
        self, approval: Approval, *, expected_version: int | None = None
    ) -> Approval:
        safe = self._redacted_model(approval, Approval)
        with connect_write(self.path) as connection:
            self._require_effect(connection, safe.effect_id)
            row = connection.execute(
                "SELECT payload_json FROM approvals WHERE effect_id = ?", (safe.effect_id,)
            ).fetchone()
            if row is None:
                self._insert_approval_row(connection, safe)
                self._journal_approval(connection, safe, "approval.requested")
                return safe
            existing = Approval.model_validate_json(row["payload_json"])
            if existing.id != safe.id:
                raise ApprovalConflict(safe.id, existing.status.value, safe.status.value)
            if existing == safe:
                return existing
            self._check_version(safe.id, existing.version, expected_version)
            if existing.status is not ApprovalStatus.PENDING or safe.status not in {
                ApprovalStatus.APPROVED,
                ApprovalStatus.DENIED,
                ApprovalStatus.EXPIRED,
            }:
                raise ApprovalConflict(safe.id, existing.status.value, safe.status.value)
            if safe.version != existing.version + 1:
                raise StaleVersion(safe.id, existing.version + 1, safe.version)
            connection.execute(
                """
                UPDATE approvals SET
                    status = ?, decision_source = ?, decided_at = ?,
                    version = ?, payload_json = ?
                WHERE id = ?
                """,
                (
                    safe.status.value,
                    safe.decision_source,
                    None if safe.decided_at is None else safe.decided_at.isoformat(),
                    safe.version,
                    self._redacted_json(safe),
                    safe.id,
                ),
            )
            self._journal_approval(connection, safe, "approval.decided")
            return safe

    def request_effect_approval(
        self,
        effect_id: str,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]:
        """Atomically persist an approval request and yield Runtime ownership state."""

        safe_approval = self._redacted_model(approval, Approval)
        with connect_write(self.path) as connection:
            return self._request_effect_approval_transaction(
                connection,
                effect_id,
                safe_approval,
                expected_version=expected_version,
                lease_guard=lease_guard,
            )

    def replace_effect_approval(
        self,
        effect_id: str,
        replacement: Effect,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]:
        from patchloop.execution.approvals import validate_replacement

        safe = self._redacted_effect(replacement)
        safe_approval = self._redacted_model(approval, Approval)
        with connect_write(self.path) as connection:
            self._assert_guard(connection, lease_guard)
            original = self._require_effect(connection, effect_id)
            self._check_version(original.id, original.version, expected_version)
            validate_replacement(original, safe, safe_approval)
            if self._effect_by_id_or_identity(connection, safe) is not None:
                raise EffectIdentityConflict(safe.id, safe.identity_key())
            self._insert_effect_row(connection, safe)
            return self._request_effect_approval_transaction(
                connection,
                safe.id,
                safe_approval,
                expected_version=safe.version,
                lease_guard=lease_guard,
            )

    def _request_effect_approval_transaction(
        self,
        connection: sqlite3.Connection,
        effect_id: str,
        safe_approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]:
        execution = self._assert_guard(connection, lease_guard)
        current = self._require_effect(connection, effect_id)
        if current.task_id != execution.task_id:
            raise LeaseLost(current.task_id)
        self._check_version(effect_id, current.version, expected_version)
        if safe_approval.effect_id != effect_id:
            raise ValueError("approval does not belong to the Effect")
        if current.status is EffectStatus.WAITING_FOR_APPROVAL:
            row = connection.execute(
                "SELECT payload_json FROM approvals WHERE id = ?",
                (current.approval_id,),
            ).fetchone()
            existing = None if row is None else Approval.model_validate_json(row["payload_json"])
            if existing is not None and existing.same_request(safe_approval):
                task = self._require_task(connection, current.task_id)
                now = datetime.now(UTC)
                waiting_execution = execution.model_copy(
                    update={
                        "status": ExecutionStatus.WAITING_FOR_APPROVAL,
                        "version": execution.version + 1,
                        "updated_at": now,
                    }
                )
                waiting_task = task.model_copy(
                    update={
                        "runtime_condition": TaskRuntimeCondition.WAITING_FOR_APPROVAL,
                        "version": task.version + 1,
                        "updated_at": now,
                    }
                )
                self._write_execution_row(connection, waiting_execution)
                self._write_task_row(connection, waiting_task)
                return current, existing, waiting_task
            raise ApprovalConflict(safe_approval.id, "pending", "pending")
        if current.status is not EffectStatus.PREPARED:
            raise ValueError(f"Effect cannot request approval from {current.status}")
        if safe_approval.status is not ApprovalStatus.PENDING:
            raise ValueError("new approval request must be pending")
        if connection.execute(
            "SELECT 1 FROM approvals WHERE id = ? OR effect_id = ?",
            (safe_approval.id, effect_id),
        ).fetchone():
            raise ApprovalConflict(safe_approval.id, "pending", "pending")
        task = self._require_task(connection, current.task_id)
        if task.runtime_condition is not TaskRuntimeCondition.RUNNING:
            raise ValueError("approval can only pause a running Task")
        if safe_approval.supersedes_approval_id is not None:
            row = connection.execute(
                "SELECT payload_json FROM approvals WHERE id = ?",
                (safe_approval.supersedes_approval_id,),
            ).fetchone()
            if row is None:
                raise KeyError("superseded approval is missing")
            previous = Approval.model_validate_json(row[0])
            original = self._require_effect(connection, previous.effect_id)
            expired, cancelled = supersede_approval(previous, original, current)
            self._write_approval_row(connection, expired)
            self._write_effect_row(connection, cancelled)
            if previous.grant_id is not None:
                grant = self._require_grant(connection, previous.grant_id)
                if grant.status == "active":
                    revoked = grant.model_copy(
                        update={
                            "status": "revoked",
                            "version": grant.version + 1,
                            "revoked_at": datetime.now(UTC),
                            "revoked_by": "superseded",
                        }
                    )
                    self._write_grant(connection, revoked)
                    self._journal_grant(connection, revoked, "approval.grant_revoked")
        now = datetime.now(UTC)
        waiting_effect = current.model_copy(
            update={
                "status": EffectStatus.WAITING_FOR_APPROVAL,
                "approval_id": safe_approval.id,
                "version": current.version + 1,
                "updated_at": now,
            }
        )
        waiting_execution = execution.model_copy(
            update={
                "status": ExecutionStatus.WAITING_FOR_APPROVAL,
                "version": execution.version + 1,
                "updated_at": now,
            }
        )
        waiting_task = task.model_copy(
            update={
                "runtime_condition": TaskRuntimeCondition.WAITING_FOR_APPROVAL,
                "version": task.version + 1,
                "updated_at": now,
            }
        )
        self._write_effect_row(connection, waiting_effect)
        self._insert_approval_row(connection, safe_approval)
        self._write_execution_row(connection, waiting_execution)
        self._write_task_row(connection, waiting_task)
        self._journal_approval(connection, safe_approval, "approval.requested")
        if safe_approval.supersedes_approval_id is not None:
            self._journal_approval(connection, safe_approval, "approval.superseded")
        return waiting_effect, safe_approval, waiting_task

    def resolve_effect_approval(
        self,
        approval_id: str,
        *,
        approved: bool,
        source: str,
        expected_version: int,
        workspace_ref: str,
        policy_version: str,
        config_version: str,
        scope_kind: ApprovalScopeKind = ApprovalScopeKind.ONCE,
        expires_at: datetime | None = None,
        reason: str | None = None,
    ) -> ApprovalResolution:
        """Decide one request after atomically rechecking its exact binding."""

        self.get_approval(approval_id)
        with connect_write(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"approval not found: {approval_id}")
            current = Approval.model_validate_json(row["payload_json"])
            effect = self._require_effect(connection, current.effect_id)
            task = self._require_task(connection, effect.task_id)
            target = ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED
            if current.status is not ApprovalStatus.PENDING:
                if current.scope_kind != scope_kind or current.expires_at != expires_at:
                    raise ApprovalConflict(current.id, "scope_mismatch", target.value)
                if (
                    approved
                    and current.status is ApprovalStatus.CONSUMED
                    and current.decision_source == source
                ):
                    return ApprovalResolution(
                        current,
                        effect,
                        task,
                        None
                        if current.grant_id is None
                        else self._require_grant(connection, current.grant_id),
                    )
                if current.status is target and current.decision_source == source:
                    return ApprovalResolution(
                        current,
                        effect,
                        task,
                        None
                        if current.grant_id is None
                        else self._require_grant(connection, current.grant_id),
                    )
                raise ApprovalConflict(current.id, current.status.value, target.value)
            self._check_version(current.id, current.version, expected_version)
            actual_config = (
                config_version
                if task.session_id is None
                else self._require_session(connection, task.session_id).config_version
            )
            matches = (
                workspace_ref == task.repository
                and config_version == actual_config
                and current.matches_execution_conditions(
                    effect,
                    workspace_ref=workspace_ref,
                    policy_version=policy_version,
                    config_version=config_version,
                )
            )
            if not matches:
                decided = current.model_copy(
                    update={
                        "status": ApprovalStatus.EXPIRED,
                        "decision_source": source,
                        "decided_at": datetime.now(UTC),
                        "version": current.version + 1,
                    }
                )
                released_effect = effect.model_copy(
                    update={
                        "status": EffectStatus.PREPARED,
                        "approval_id": None,
                        "version": effect.version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
                released_task = task
                if task.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL:
                    released_task = task.model_copy(
                        update={
                            "runtime_condition": TaskRuntimeCondition.IDLE,
                            "version": task.version + 1,
                            "updated_at": datetime.now(UTC),
                        }
                    )
                self._write_approval_row(connection, decided)
                self._write_effect_row(connection, released_effect)
                if released_task is not task:
                    self._write_task_row(connection, released_task)
                self._journal_approval(connection, decided, "approval.expired")
                return ApprovalResolution(decided, released_effect, released_task)
            scoped, grant = scope_approval(
                current,
                effect,
                task,
                scope_kind=scope_kind if approved else ApprovalScopeKind.ONCE,
                expires_at=expires_at,
                reason=reason,
            )
            decided = scoped.decide(approved, source)
            next_effect_status = EffectStatus.PREPARED if approved else EffectStatus.DENIED
            resolved_effect = effect.model_copy(
                update={
                    "status": next_effect_status,
                    "version": effect.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            resolved_task = task
            if task.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL:
                resolved_task = task.model_copy(
                    update={
                        "runtime_condition": TaskRuntimeCondition.IDLE,
                        "version": task.version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
            self._write_approval_row(connection, decided)
            self._write_effect_row(connection, resolved_effect)
            if resolved_task is not task:
                self._write_task_row(connection, resolved_task)
            self._journal_approval(connection, decided, "approval.decided")
            if grant is not None:
                self._write_grant(connection, grant)
                self._journal_grant(connection, grant, "approval.grant_created")
            return ApprovalResolution(decided, resolved_effect, resolved_task, grant)

    def put_policy_rule(self, rule: PolicyRule) -> PolicyRule:
        with connect_write(self.path) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO policy_rules VALUES (?, ?, ?, ?, ?)",
                (
                    rule.id,
                    rule.workspace_ref,
                    rule.session_id,
                    rule.policy_version,
                    rule.model_dump_json(),
                ),
            )
        return rule

    def list_policy_rules(self, workspace_ref: str) -> list[PolicyRule]:
        with connect(self.path) as connection:
            rows = connection.execute(
                "SELECT payload_json FROM policy_rules WHERE workspace_ref = ? ORDER BY id",
                (workspace_ref,),
            ).fetchall()
        return [PolicyRule.model_validate_json(row[0]) for row in rows]

    @staticmethod
    def _write_grant(connection: sqlite3.Connection, grant: ApprovalGrant) -> None:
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

    def _journal_grant(
        self, connection: sqlite3.Connection, grant: ApprovalGrant, event_type: str
    ) -> None:
        row = connection.execute(
            "SELECT payload_json FROM approvals WHERE id = ?", (grant.source_approval_id,)
        ).fetchone()
        if row is None:
            raise KeyError("grant source approval is missing")
        approval = Approval.model_validate_json(row[0])
        effect = self._require_effect(connection, approval.effect_id)
        task = self._require_task(connection, effect.task_id)
        if task.session_id is not None:
            self._journal(
                connection,
                self._require_session(connection, task.session_id),
                event_id=journal_event_id(event_type, grant.id, grant.version),
                event_type=event_type,
                task_id=task.id,
                data={"grant": grant.model_dump(mode="json")},
            )

    def _require_grant(self, connection: sqlite3.Connection, grant_id: str) -> ApprovalGrant:
        row = connection.execute(
            "SELECT payload_json FROM approval_grants WHERE id = ?", (grant_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"grant not found: {grant_id}")
        grant = ApprovalGrant.model_validate_json(row[0])
        expired = grant.expire()
        if expired != grant:
            self._write_grant(connection, expired)
            self._journal_grant(connection, expired, "approval.expired")
        return expired

    def get_grant(self, grant_id: str) -> ApprovalGrant:
        with connect_write(self.path) as connection:
            return self._require_grant(connection, grant_id)

    def list_grants(self, scope_id: str) -> list[ApprovalGrant]:
        with connect_write(self.path) as connection:
            rows = connection.execute(
                "SELECT id FROM approval_grants "
                "WHERE workspace_ref = ? OR session_id = ? ORDER BY id",
                (scope_id, scope_id),
            ).fetchall()
            return [self._require_grant(connection, row[0]) for row in rows]

    def consume_grant(
        self,
        grant_id: str,
        descriptor: ActionDescriptor,
        *,
        expected_version: int,
        policy_version: str,
        config_version: str,
        configured_rules: tuple[PolicyRule, ...] = (),
    ) -> ApprovalGrant:
        # Commit lazy expiry before raising a binding conflict in the consuming transaction.
        self.get_grant(grant_id)
        with connect_write(self.path) as connection:
            grant = self._require_grant(connection, grant_id)
            self._check_version(grant.id, grant.version, expected_version)
            rules = tuple(
                PolicyRule.model_validate_json(row[0])
                for row in connection.execute(
                    "SELECT payload_json FROM policy_rules WHERE workspace_ref = ?",
                    (descriptor.workspace_ref,),
                ).fetchall()
            )
            validate_grant_consumption(
                grant,
                descriptor,
                rules=(*configured_rules, *rules),
                policy_version=policy_version,
                config_version=config_version,
            )
            consumed = grant.consume(
                descriptor, policy_version=policy_version, config_version=config_version
            )
            self._write_grant(connection, consumed)
            self._journal_grant(connection, consumed, "approval.grant_consumed")
            return consumed

    def revoke_grant(
        self, grant_id: str, *, source: str, reason: str | None = None, expected_version: int
    ) -> ApprovalGrant:
        self.get_grant(grant_id)
        with connect_write(self.path) as connection:
            grant = self._require_grant(connection, grant_id)
            self._check_version(grant.id, grant.version, expected_version)
            if grant.status != "active":
                raise ApprovalConflict(grant.id, grant.status, "revoked")
            revoked = grant.model_copy(
                update={
                    "status": "revoked",
                    "revoked_at": datetime.now(UTC),
                    "revoked_by": SecretRedactor().redact_text(source),
                    "revoked_reason": None
                    if reason is None
                    else SecretRedactor().redact_text(reason),
                    "version": grant.version + 1,
                }
            )
            self._write_grant(connection, revoked)
            self._journal_grant(connection, revoked, "approval.grant_revoked")
            return revoked

    def get_approval(self, approval_id: str) -> Approval:
        with connect_write(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"approval not found: {approval_id}")
            approval = Approval.model_validate_json(row["payload_json"])
            expired = approval.expire()
            if expired != approval:
                self._write_approval_row(connection, expired)
                self._journal_approval(connection, expired, "approval.expired")
            return expired

    def list_approvals(self, task_id: str) -> list[Approval]:
        with connect(self.path) as connection:
            rows = connection.execute(
                """
                SELECT approvals.payload_json FROM approvals
                JOIN effects ON effects.id = approvals.effect_id
                WHERE effects.task_id = ? ORDER BY approvals.created_at, approvals.id
                """,
                (task_id,),
            ).fetchall()
        return [
            self.get_approval(Approval.model_validate_json(row["payload_json"]).id) for row in rows
        ]

    def claim_effect(
        self,
        effect_id: str,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
        effect_fingerprint: str | None = None,
        workspace_ref: str | None = None,
        policy_version: str | None = None,
        config_version: str | None = None,
        policy_decision: str | None = None,
        configured_rules: tuple[PolicyRule, ...] = (),
        current_evaluation: PolicyEvaluation | None = None,
        expected_input_sequence: int | None = None,
    ) -> Effect:
        # Expiry is a lifecycle event even when the following claim is rejected.
        observed = self.get_effect(effect_id)
        if observed.approval_id is not None:
            self.get_approval(observed.approval_id)
        self.list_grants(self.get_task(observed.task_id).repository)
        with connect_write(self.path) as connection:
            self._assert_guard(connection, lease_guard)
            current = self._require_effect(connection, effect_id)
            self._check_version(effect_id, current.version, expected_version)
            if current.status is not EffectStatus.PREPARED:
                raise LeaseConflict(effect_id)
            task = self._require_task(connection, current.task_id)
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
            actual_workspace = task.repository
            if task.execution.tool_contract_version != current.tool_contract_version:
                raise LeaseConflict(effect_id)
            actual_config = (
                config_version
                if task.session_id is None
                else self._require_session(connection, task.session_id).config_version
            ) or "1"
            if (
                effect_fingerprint is not None
                and current.content_fingerprint() != effect_fingerprint
            ):
                raise EffectIdentityConflict(current.id, current.identity_key())
            if workspace_ref is not None and workspace_ref != actual_workspace:
                raise LeaseConflict(effect_id)
            if config_version is not None and config_version != actual_config:
                raise LeaseConflict(effect_id)
            persisted_decision = str(current.policy_result.get("decision", "allow"))
            if (
                current.preparation_error is not None
                or current.preparation_failure is not None
                or persisted_decision == "deny"
            ):
                raise ValueError(f"Effect is not executable: {effect_id}")
            if policy_decision is not None and policy_decision != persisted_decision:
                raise ValueError(f"Effect policy changed before execution: {effect_id}")
            rules = tuple(
                PolicyRule.model_validate_json(row[0])
                for row in connection.execute(
                    "SELECT payload_json FROM policy_rules WHERE workspace_ref = ?",
                    (actual_workspace,),
                ).fetchall()
            )
            grants = tuple(
                ApprovalGrant.model_validate_json(row[0])
                for row in connection.execute(
                    "SELECT payload_json FROM approval_grants WHERE workspace_ref = ?",
                    (actual_workspace,),
                ).fetchall()
            )
            policy_effect = current
            if current.action_descriptor is None and current_evaluation is not None:
                policy_effect = current.model_copy(
                    update={"action_descriptor": current_evaluation.descriptor}
                )
            claim_evaluation = evaluate_claim_policy(
                policy_effect,
                task,
                rules=(*configured_rules, *rules),
                grants=grants if current.action_descriptor is not None else (),
                policy_version=policy_version or "",
                config_version=config_version or actual_config,
            )
            matched_grant = next(
                (
                    grant
                    for grant in grants
                    if claim_evaluation is not None
                    and grant.id == claim_evaluation.matched_grant_id
                ),
                None,
            )
            consumed_grant = None
            consumed_approval = None
            if current.approval_id is not None:
                row = connection.execute(
                    "SELECT payload_json FROM approvals WHERE id = ?",
                    (current.approval_id,),
                ).fetchone()
                if row is None:
                    raise ApprovalConflict(current.approval_id, "missing", "consumed")
                approval = Approval.model_validate_json(row["payload_json"])
                if approval.grant_id is not None:
                    bound_grant = next(
                        (grant for grant in grants if grant.id == approval.grant_id), None
                    )
                    if (
                        bound_grant is None
                        or current.action_descriptor is None
                        or not bound_grant.matches(
                            current.action_descriptor,
                            policy_version or approval.policy_version,
                            config_version or actual_config,
                        )
                    ):
                        raise ApprovalConflict(approval.id, "grant_invalid", "consumed")
                    matched_grant = bound_grant
                consumed_approval = approval.consume(
                    current,
                    workspace_ref=workspace_ref or actual_workspace,
                    policy_version=policy_version or approval.policy_version,
                    config_version=config_version or actual_config,
                )
            elif persisted_decision == "require_approval" and matched_grant is None:
                raise ApprovalConflict(effect_id, "missing", "consumed")
            if matched_grant is not None and current.action_descriptor is not None:
                consumed_grant = matched_grant.consume(
                    current.action_descriptor,
                    policy_version=policy_version or "",
                    config_version=config_version or actual_config,
                )
            claimed = current.model_copy(
                update={
                    "status": EffectStatus.EXECUTING,
                    "action_descriptor": policy_effect.action_descriptor,
                    "policy_evaluation": current.policy_evaluation or current_evaluation,
                    "approval_id": None,
                    "approval_consumed": consumed_approval is not None
                    or consumed_grant is not None,
                    "consumed_grant_id": None if consumed_grant is None else consumed_grant.id,
                    "version": current.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            self._write_effect_row(connection, claimed)
            if consumed_grant is not None:
                self._write_grant(connection, consumed_grant)
                self._journal_grant(connection, consumed_grant, "approval.grant_consumed")
            if consumed_approval is not None:
                self._write_approval_row(connection, consumed_approval)
                self._journal_approval(connection, consumed_approval, "approval.consumed")
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id("effect.claimed", claimed.id, claimed.version),
                    event_type="effect.claimed",
                    task_id=task.id,
                    trace_id=claimed.provider_call_id,
                    data={"effect_id": claimed.id},
                )
            if claim_evaluation is not None:
                self._journal_policy(
                    connection, claimed, claim_evaluation.model_dump(mode="json"), "claimed"
                )
            return claimed

    def commit_effect(
        self,
        effect: Effect,
        *,
        expected_version: int,
        result_ref: str | None,
        observation_ref: str | None,
        lease_guard: LeaseGuard,
        call: ToolCall | None = None,
        result: ToolResult | None = None,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
    ) -> Effect:
        """Atomically persist an Effect result, replay cursor, and journal event."""

        safe = self._redacted_model(effect, Effect)
        with connect_write(self.path) as connection:
            self._assert_guard(connection, lease_guard)
            current = self._require_effect(connection, safe.id)
            self._check_version(safe.id, current.version, expected_version)
            current.assert_identity_compatible(safe)
            if current.status is not EffectStatus.EXECUTING:
                raise ValueError(f"effect is not executing: {safe.id}")
            if safe.status not in {
                EffectStatus.SUCCEEDED,
                EffectStatus.FAILED,
                EffectStatus.UNKNOWN,
            }:
                raise ValueError(f"effect commit requires a terminal status: {safe.id}")
            if (call is None) is not (result is None):
                raise ValueError("Effect commit requires both call and result")
            safe_call = None if call is None else self._redacted_tool_call(safe.task_id, call)
            if result is not None:
                self._ensure_diagnostic_ref(safe.task_id, result)
            safe_result = None if result is None else self._redacted_model(result, ToolResult)
            if safe_call is not None and safe_result is not None:
                if safe_call.id != current.provider_call_id or safe_result.call_id != safe_call.id:
                    raise ValueError("tool observation does not belong to the Effect")
                existing = connection.execute(
                    """
                    SELECT call_json, result_json FROM tool_calls
                    WHERE task_id = ? AND call_id = ?
                    """,
                    (safe.task_id, safe_call.id),
                ).fetchone()
                if existing is not None and (
                    ToolCall.model_validate_json(existing["call_json"]) != safe_call
                    or ToolResult.model_validate_json(existing["result_json"]) != safe_result
                ):
                    raise ValueError(
                        f"tool call already committed with different content: {safe_call.id}"
                    )
            committed = safe.model_copy(
                update={
                    "result_ref": result_ref,
                    "observation_ref": observation_ref,
                    "version": current.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            self._write_effect_row(connection, committed)
            if safe_call is not None and safe_result is not None:
                task = self._require_task(connection, safe.task_id)
                if task.execution.append_only_optimization == "layered_v1":
                    self._apply_task_mutation_tx(connection, task, safe_call, mutation)
                connection.execute(
                    """
                    INSERT INTO tool_calls
                        (call_id, task_id, call_json, result_json, completed_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(task_id, call_id) DO NOTHING
                    """,
                    (
                        safe_call.id,
                        safe.task_id,
                        self._redacted_json(safe_call),
                        self._redacted_json(safe_result),
                        datetime.now(UTC).isoformat(),
                    ),
                )
                task = self._require_task(connection, safe.task_id)
                if (
                    task.execution.append_only_optimization == "layered_v1"
                    or task.execution.tool_contract_version == "recovery_v1"
                ):
                    display_ref = self._append_tool_display_tx(
                        connection, safe.task_id, safe_call, safe_result, history_capture
                    )
                    self._append_history_tx(
                        connection,
                        safe.task_id,
                        source_key=f"tool-result:{safe_call.id}",
                        kind="tool_result",
                        content=self._tool_history_content(
                            safe_result, history_capture, display_ref
                        ),
                        capture_incomplete=(
                            False if history_capture is None else history_capture[1]
                        ),
                        missing_bytes=0 if history_capture is None else history_capture[2],
                        call_id=safe_call.id,
                    )
                    if result is not None:
                        self._append_tool_diagnostic_tx(
                            connection,
                            safe.task_id,
                            safe_call,
                            safe_result,
                            stack=result._captured_stack,
                            available_tools=result._available_tools,
                        )
            task = self._require_task(connection, committed.task_id)
            if task.session_id is None:
                raise ValueError("effect task is not bound to a session")
            session = self._require_session(connection, task.session_id)
            sequence = session.event_sequence + 1
            event = SessionEvent(
                id=effect_commit_event_id(committed.id, committed.version),
                session_id=session.id,
                task_id=task.id,
                trace_id=committed.provider_call_id,
                sequence=sequence,
                type="effect.committed",
                data={
                    "effect_id": committed.id,
                    "status": committed.status.value,
                    "result_ref": result_ref,
                    "observation_ref": observation_ref,
                },
            )
            self._insert_event_row(connection, event)
            advanced_session = session.model_copy(
                update={"event_sequence": sequence, "updated_at": datetime.now(UTC)}
            )
            self._write_session_row(connection, advanced_session)
            self._advance_checkpoint_event_cursor(
                connection,
                task.id,
                sequence,
                completed_effect_id=committed.id,
            )
            return committed

    def mark_effect_unknown(
        self,
        effect_id: str,
        *,
        expected_version: int,
        evidence: dict[str, object],
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Task]:
        """Atomically stop uncertain execution and require an explicit disposition."""

        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            current = self._require_effect(connection, effect_id)
            if current.task_id != execution.task_id:
                raise LeaseLost(current.task_id)
            self._check_version(effect_id, current.version, expected_version)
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
                unknown = self._redacted_model(unknown, Effect)
                self._write_effect_row(connection, unknown)
            task = self._require_task(connection, current.task_id)
            recovery_task = task
            if task.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED:
                recovery_task = task.model_copy(
                    update={
                        "runtime_condition": TaskRuntimeCondition.RECOVERY_REQUIRED,
                        "version": task.version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
                self._write_task_row(connection, recovery_task)
            if task.session_id is not None:
                event, _ = self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id(
                        "effect.recovery_required", unknown.id, unknown.version
                    ),
                    event_type="effect.recovery_required",
                    task_id=task.id,
                    trace_id=unknown.provider_call_id,
                    data={"effect_id": unknown.id, "evidence": evidence},
                )
                self._advance_checkpoint_event_cursor(
                    connection,
                    task.id,
                    event.sequence,
                    completed_effect_id=unknown.id,
                )
            return unknown, recovery_task

    def settle_unexecuted_effect(
        self,
        effect_id: str,
        *,
        status: EffectStatus,
        expected_version: int,
        call: ToolCall,
        result: ToolResult,
        lease_guard: LeaseGuard,
    ) -> Effect:
        """Atomically pair a denied or cancelled Effect with its observation."""

        if status not in {EffectStatus.DENIED, EffectStatus.CANCELLED}:
            raise ValueError("unexecuted Effect must be denied or cancelled")
        safe_call = self._redacted_tool_call(self.get_effect(effect_id).task_id, call)
        with connect_write(self.path) as connection:
            execution = self._assert_guard(connection, lease_guard)
            current = self._require_effect(connection, effect_id)
            self._ensure_diagnostic_ref(current.task_id, result)
            safe_result = self._redacted_model(result, ToolResult)
            if current.task_id != execution.task_id:
                raise LeaseLost(current.task_id)
            self._check_version(effect_id, current.version, expected_version)
            if current.status not in {
                EffectStatus.PREPARED,
                EffectStatus.WAITING_FOR_APPROVAL,
                status,
            }:
                raise ValueError(f"Effect cannot be settled from {current.status}")
            if safe_call.id != current.provider_call_id or safe_result.call_id != safe_call.id:
                raise ValueError("tool observation does not belong to the Effect")
            existing = connection.execute(
                """
                SELECT call_json, result_json FROM tool_calls
                WHERE task_id = ? AND call_id = ?
                """,
                (current.task_id, safe_call.id),
            ).fetchone()
            if existing is not None:
                if (
                    ToolCall.model_validate_json(existing["call_json"]) != safe_call
                    or ToolResult.model_validate_json(existing["result_json"]) != safe_result
                    or current.status is not status
                ):
                    raise ValueError(
                        f"tool call already committed with different content: {safe_call.id}"
                    )
                return current
            reference = f"tool-result:{current.task_id}:{safe_call.id}"
            settled = current.model_copy(
                update={
                    "status": status,
                    "result_ref": reference,
                    "observation_ref": reference,
                    "version": current.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            settled = self._redacted_model(settled, Effect)
            self._write_effect_row(connection, settled)
            if current.approval_id is not None:
                row = connection.execute(
                    "SELECT payload_json FROM approvals WHERE id = ?",
                    (current.approval_id,),
                ).fetchone()
                if row is not None:
                    approval = Approval.model_validate_json(row["payload_json"])
                    if approval.status is ApprovalStatus.PENDING:
                        self._write_approval_row(
                            connection,
                            approval.model_copy(
                                update={
                                    "status": ApprovalStatus.EXPIRED,
                                    "decision_source": "effect_settled",
                                    "decided_at": datetime.now(UTC),
                                    "version": approval.version + 1,
                                }
                            ),
                        )
            connection.execute(
                """
                INSERT INTO tool_calls
                    (call_id, task_id, call_json, result_json, completed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    safe_call.id,
                    current.task_id,
                    self._redacted_json(safe_call),
                    self._redacted_json(safe_result),
                    datetime.now(UTC).isoformat(),
                ),
            )
            task = self._require_task(connection, current.task_id)
            if (
                task.execution.append_only_optimization == "layered_v1"
                or task.execution.tool_contract_version == "recovery_v1"
            ):
                self._append_history_tx(
                    connection,
                    current.task_id,
                    source_key=f"tool-result:{safe_call.id}",
                    kind="tool_result",
                    content=self._redacted_json(safe_result),
                    call_id=safe_call.id,
                )
                self._append_tool_diagnostic_tx(
                    connection,
                    current.task_id,
                    safe_call,
                    safe_result,
                    stack=result._captured_stack,
                    available_tools=result._available_tools,
                )
            if task.session_id is not None:
                event, _ = self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id("effect.settled", settled.id, settled.version),
                    event_type="effect.settled",
                    task_id=task.id,
                    trace_id=settled.provider_call_id,
                    data={"effect_id": settled.id, "status": settled.status.value},
                )
                self._advance_checkpoint_event_cursor(
                    connection,
                    task.id,
                    event.sequence,
                    completed_effect_id=settled.id,
                )
            return settled

    def append_event(
        self, event: SessionEvent, *, expected_sequence: int | None = None
    ) -> SessionEvent:
        safe = self._redacted_model(event, SessionEvent)
        with connect_write(self.path) as connection:
            session = self._require_session(connection, safe.session_id)
            existing = connection.execute(
                "SELECT payload_json FROM session_events WHERE id = ?", (safe.id,)
            ).fetchone()
            if existing is not None:
                persisted = SessionEvent.model_validate_json(existing["payload_json"])
                comparable = safe.model_copy(update={"sequence": persisted.sequence})
                if persisted.model_dump() == comparable.model_dump():
                    return persisted
                raise ValueError(f"event already exists with different content: {safe.id}")
            if expected_sequence is not None and session.event_sequence != expected_sequence:
                raise StaleVersion(safe.session_id, expected_sequence, session.event_sequence)
            assigned = safe.model_copy(update={"sequence": session.event_sequence + 1})
            self._insert_event_row(connection, assigned)
            self._write_session_row(
                connection,
                session.model_copy(
                    update={
                        "event_sequence": assigned.sequence,
                        "updated_at": datetime.now(UTC),
                    }
                ),
            )
            return assigned

    def list_events(self, session_id: str, *, after_sequence: int = 0) -> list[SessionEvent]:
        with connect(self.path) as connection:
            self._require_session(connection, session_id)
            rows = connection.execute(
                """
                SELECT payload_json FROM session_events
                WHERE session_id = ? AND sequence > ? ORDER BY sequence
                """,
                (session_id, after_sequence),
            ).fetchall()
        return [SessionEvent.model_validate_json(row["payload_json"]) for row in rows]

    def request_pause(self, request: ControlRequest, *, expected_version: int) -> ControlRequest:
        if request.kind is not ControlKind.PAUSE:
            raise ValueError("pause request must use the pause control kind")
        return self.request_control(request, expected_version=expected_version)

    def request_cancel(self, request: ControlRequest, *, expected_version: int) -> ControlRequest:
        if request.kind is not ControlKind.CANCEL:
            raise ValueError("cancel request must use the cancel control kind")
        return self.request_control(request, expected_version=expected_version)

    def request_control(self, request: ControlRequest, *, expected_version: int) -> ControlRequest:
        safe = self._redacted_model(request, ControlRequest)
        with connect_write(self.path) as connection:
            task = self._require_task(connection, safe.task_id)
            self._check_version(task.id, task.version, expected_version)
            if connection.execute(
                "SELECT 1 FROM control_requests WHERE id = ?", (safe.id,)
            ).fetchone():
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
                    self._redacted_json(safe),
                ),
            )
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id("control.requested", safe.id, safe.version),
                    event_type="control.requested",
                    task_id=task.id,
                    data={"control_id": safe.id, "kind": safe.kind.value},
                )
            return safe

    def settle_control(
        self,
        request_id: str,
        *,
        status: ControlStatus,
        expected_version: int,
        cleanup_info: str | None = None,
    ) -> ControlRequest:
        with connect_write(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM control_requests WHERE id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"control request not found: {request_id}")
            current = ControlRequest.model_validate_json(row["payload_json"])
            self._check_version(request_id, current.version, expected_version)
            current.transition(status, cleanup_info=cleanup_info)
            connection.execute(
                """
                UPDATE control_requests SET status = ?, version = ?, payload_json = ?
                WHERE id = ?
                """,
                (current.status.value, current.version, self._redacted_json(current), current.id),
            )
            task = self._require_task(connection, current.task_id)
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id("control.updated", current.id, current.version),
                    event_type="control.updated",
                    task_id=task.id,
                    data={"control_id": current.id, "status": current.status.value},
                )
            return current

    def get_pending_control(self, task_id: str) -> ControlRequest | None:
        with connect(self.path) as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM control_requests
                WHERE task_id = ? AND status IN (?, ?)
                ORDER BY requested_at, id LIMIT 1
                """,
                (task_id, ControlStatus.REQUESTED.value, ControlStatus.ACKNOWLEDGED.value),
            ).fetchone()
        return None if row is None else ControlRequest.model_validate_json(row["payload_json"])

    def get_control_request(self, request_id: str) -> ControlRequest:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM control_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"control request not found: {request_id}")
        return ControlRequest.model_validate_json(row["payload_json"])

    def resolve_recovery(
        self,
        disposition: RecoveryDisposition,
        *,
        task_id: str,
        expected_version: int,
        confirmed_call: ToolCall | None = None,
        confirmed_result: ToolResult | None = None,
        retry_effect: Effect | None = None,
        retry_approval: Approval | None = None,
    ) -> Task:
        safe = self._redacted_model(disposition, RecoveryDisposition)
        safe_call = (
            None if confirmed_call is None else self._redacted_model(confirmed_call, ToolCall)
        )
        safe_result = (
            None if confirmed_result is None else self._redacted_model(confirmed_result, ToolResult)
        )
        safe_retry = None if retry_effect is None else self._redacted_effect(retry_effect)
        safe_approval = (
            None if retry_approval is None else self._redacted_model(retry_approval, Approval)
        )
        with connect_write(self.path) as connection:
            task = self._require_task(connection, task_id)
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
            self._check_version(task_id, task.version, expected_version)
            if task.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED:
                raise RecoveryRequired(task_id, safe.unknown_effect_id)
            effect = self._require_effect(connection, safe.unknown_effect_id)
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
                        or ToolResult.model_validate_json(existing_result["result_json"])
                        != safe_result
                    ):
                        raise ValueError(
                            f"tool call already committed with different content: {safe_call.id}"
                        )
                else:
                    connection.execute(
                        """
                        INSERT INTO tool_calls
                            (call_id, task_id, call_json, result_json, completed_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            safe_call.id,
                            task.id,
                            self._redacted_json(safe_call),
                            self._redacted_json(safe_result),
                            datetime.now(UTC).isoformat(),
                        ),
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
                self._write_effect_row(connection, resolved_effect)
            if safe_retry is not None and safe_approval is not None:
                existing_retry = self._effect_by_id_or_identity(connection, safe_retry)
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
                self._insert_effect_row(connection, waiting_retry)
                self._insert_approval_row(connection, safe_approval)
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
                connection.execute(
                    """
                    INSERT INTO tool_calls
                        (call_id, task_id, call_json, result_json, completed_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        original_call.id,
                        task.id,
                        self._redacted_json(original_call),
                        self._redacted_json(original_observation),
                        datetime.now(UTC).isoformat(),
                    ),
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
                    self._redacted_json(safe),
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
            self._write_task_row(connection, updated)
            if task.session_id is not None:
                session = self._require_session(connection, task.session_id)
                if (
                    safe.kind is RecoveryDispositionKind.ABANDON
                    and session.active_task_id == task.id
                ):
                    session = session.model_copy(
                        update={
                            "active_task_id": None,
                            "version": session.version + 1,
                            "updated_at": datetime.now(UTC),
                        }
                    )
                    self._write_session_row(connection, session)
                event, _ = self._journal(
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
                self._advance_checkpoint_event_cursor(connection, task.id, event.sequence)
            return updated

    def get_recovery_disposition(self, disposition_id: str) -> RecoveryDisposition:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM recovery_dispositions WHERE id = ?",
                (disposition_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"recovery disposition not found: {disposition_id}")
        return RecoveryDisposition.model_validate_json(row["payload_json"])

    def get_recovery_disposition_for_effect(self, effect_id: str) -> RecoveryDisposition | None:
        with connect(self.path) as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM recovery_dispositions
                WHERE unknown_effect_id = ?
                """,
                (effect_id,),
            ).fetchone()
        return None if row is None else RecoveryDisposition.model_validate_json(row["payload_json"])

    def commit_checkpoint(
        self,
        checkpoint: SessionCheckpoint,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> SessionCheckpoint:
        safe = self._redacted_model(checkpoint, SessionCheckpoint)
        with connect_write(self.path) as connection:
            self._assert_guard(connection, lease_guard)
            task = self._require_task(connection, safe.task_id)
            self._check_version(task.id, task.version, expected_version)
            if task.session_id != safe.session_id:
                raise ValueError("checkpoint session does not own its task")
            session = self._require_session(connection, safe.session_id)
            self._validate_checkpoint_references(connection, safe, session)
            connection.execute(
                """
                INSERT INTO checkpoints (task_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (safe.task_id, self._redacted_json(safe), safe.updated_at.isoformat()),
            )
            self._journal(
                connection,
                session,
                event_id=journal_event_id(
                    "checkpoint.committed", safe.task_id, safe.updated_at.isoformat()
                ),
                event_type="checkpoint.committed",
                task_id=safe.task_id,
                data={"consumed_input_sequence": safe.consumed_input_sequence},
            )
            return safe

    def get_session_checkpoint(self, task_id: str) -> SessionCheckpoint:
        with connect(self.path) as connection:
            row = connection.execute(
                "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise TaskNotFoundError(f"checkpoint:{task_id}")
        return _adapt_checkpoint_json(row["payload_json"], SessionCheckpoint)

    def commit_tool_result(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        expected_version: int | None = None,
        lease_guard: LeaseGuard | None = None,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
    ) -> ToolResult:
        """Persist a replayable legacy tool observation with conflict checks."""

        self._ensure_diagnostic_ref(task_id, result)
        safe_call = self._redacted_tool_call(task_id, call)
        safe_result = self._redacted_model(result, ToolResult)
        if safe_result.call_id != safe_call.id:
            raise ValueError("tool result does not belong to the call")
        with connect_write(self.path) as connection:
            task = self._require_task(connection, task_id)
            if task.session_id is not None:
                if lease_guard is None:
                    raise LeaseLost(task_id)
                self._assert_guard(connection, lease_guard)
            row = connection.execute(
                """
                SELECT call_json, result_json FROM tool_calls
                WHERE task_id = ? AND call_id = ?
                """,
                (task_id, safe_call.id),
            ).fetchone()
            if row is not None:
                persisted_call = ToolCall.model_validate_json(row["call_json"])
                persisted_result = ToolResult.model_validate_json(row["result_json"])
                if persisted_call != safe_call or persisted_result != safe_result:
                    raise ValueError(
                        f"tool call already committed with different content: {safe_call.id}"
                    )
                return persisted_result
            self._check_version(task_id, task.version, expected_version)
            if task.execution.append_only_optimization == "layered_v1":
                self._apply_task_mutation_tx(connection, task, safe_call, mutation)
            connection.execute(
                """
                INSERT INTO tool_calls
                    (call_id, task_id, call_json, result_json, completed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    safe_call.id,
                    task_id,
                    self._redacted_json(safe_call),
                    self._redacted_json(safe_result),
                    datetime.now(UTC).isoformat(),
                ),
            )
            if (
                task.execution.append_only_optimization == "layered_v1"
                or task.execution.tool_contract_version == "recovery_v1"
            ):
                display_ref = self._append_tool_display_tx(
                    connection, task_id, safe_call, safe_result, history_capture
                )
                self._append_history_tx(
                    connection,
                    task_id,
                    source_key=f"tool-result:{safe_call.id}",
                    kind="tool_result",
                    content=self._tool_history_content(safe_result, history_capture, display_ref),
                    capture_incomplete=(False if history_capture is None else history_capture[1]),
                    missing_bytes=0 if history_capture is None else history_capture[2],
                    call_id=safe_call.id,
                )
                self._append_tool_diagnostic_tx(
                    connection,
                    task_id,
                    safe_call,
                    safe_result,
                    stack=result._captured_stack,
                    available_tools=result._available_tools,
                )
            if task.session_id is not None:
                self._journal(
                    connection,
                    self._require_session(connection, task.session_id),
                    event_id=journal_event_id("tool_result.committed", safe_call.id, task_id),
                    event_type="tool_result.committed",
                    task_id=task_id,
                    trace_id=safe_call.id,
                    data={
                        "call_id": safe_call.id,
                        "tool_name": safe_call.name,
                        "success": safe_result.success,
                    },
                )
            return safe_result

    def _append_tool_display_tx(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        capture: tuple[str, bool, int] | None,
    ) -> str | None:
        if capture is None:
            return None
        captured = json.loads(capture[0])
        display = captured.get("display_observation")
        if not isinstance(display, dict):
            return None
        from patchloop.security import UntrustedContentGuard

        guard = UntrustedContentGuard(self.redactor)
        display = {
            key: guard.inspect(value).safe_text if isinstance(value, str) else value
            for key, value in display.items()
        }
        entry = self._append_history_tx(
            connection,
            task_id,
            source_key=f"tool-display:{call.id}",
            kind="tool_result",
            call_id=call.id,
            content=json.dumps(
                {
                    "schema_version": "tool_display_observation_v1",
                    "source_kind": "tool_result",
                    "call_id": call.id,
                    "tool_name": call.name,
                    "arguments": call.arguments,
                    "success": result.success,
                    "error_kind": result.error_kind,
                    "observation": display,
                    "full_capture_incomplete": capture[1],
                    "part_of_capture_prefix": False,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
        return entry.ref

    def _tool_history_content(
        self,
        result: ToolResult,
        capture: tuple[str, bool, int] | None,
        display_ref: str | None = None,
    ) -> str:
        if capture is None:
            return self._redacted_json(result)
        captured = json.loads(capture[0])
        if display_ref is not None:
            captured["display_observation"] = {"ref": display_ref, "part_of_capture_prefix": False}
        return json.dumps(
            {"result": json.loads(self._redacted_json(result)), "capture": captured},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @staticmethod
    def _ensure_diagnostic_ref(task_id: str, result: ToolResult) -> None:
        if result.failure is None:
            return
        reference = f"history:{history_id(task_id, f'tool-diagnostic:{result.call_id}')}"
        if result.failure.diagnostic_ref != reference:
            result.failure = result.failure.model_copy(update={"diagnostic_ref": reference})

    def _append_tool_diagnostic_tx(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        stack: str | None,
        available_tools: set[str],
    ) -> None:
        failure = result.failure
        if failure is None:
            return
        diagnostic = ToolDiagnosticV1(
            type=result.error_kind.value if result.error_kind is not None else "execution_error",
            message=failure.message,
            arguments=call.arguments,
            stack=stack,
            suggestions=suggestions_for(failure, available_tools)[:3],
            history_ref=f"history:{history_id(task_id, f'tool-result:{call.id}')}",
            producer_version="p3-03",
            code=failure.code,
            phase=failure.phase,
            resource_key=failure.resource_key,
            details=failure.details.model_dump(mode="json"),
            diagnostic_ref=failure.diagnostic_ref,
        )
        content = self.redactor.redact_text(diagnostic.model_dump_json())
        capture_incomplete = False
        missing_bytes = 0
        if len(content.encode("utf-8")) > HISTORY_CAPTURE_LIMIT_BYTES:
            original_size = len(content.encode("utf-8"))
            diagnostic = diagnostic.model_copy(
                update={
                    "arguments": {},
                    "stack": None,
                    "capture_incomplete": True,
                    "message": diagnostic.message[:400],
                    "resource_key": None
                    if diagnostic.resource_key is None
                    else diagnostic.resource_key[:256],
                    "details": {"kind": failure.details.kind},
                }
            )
            content = self.redactor.redact_text(diagnostic.model_dump_json())
            missing_bytes = max(0, original_size - len(content.encode("utf-8")))
            capture_incomplete = True
        self._append_history_tx(
            connection,
            task_id,
            source_key=f"tool-diagnostic:{call.id}",
            kind="tool_diagnostic",
            content=content,
            capture_incomplete=capture_incomplete,
            missing_bytes=missing_bytes,
            call_id=call.id,
        )

    @staticmethod
    def _check_version(entity_id: str, actual: int, expected: int | None) -> None:
        if expected is not None and actual != expected:
            raise StaleVersion(entity_id, expected, actual)

    @staticmethod
    def _validate_task_update(current: Task, requested: Task) -> None:
        SQLiteStore._validate_task_optimization(current, requested)
        SQLiteStore._validate_plan_snapshot(current, requested)
        if current.session_id != requested.session_id:
            raise ValueError("task session binding is immutable")
        if current.outcome is not TaskOutcome.ACTIVE and requested.outcome is not current.outcome:
            raise ValueError("terminal task outcome is immutable")
        if (
            current.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
            and requested.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED
        ):
            raise RecoveryRequired(current.id)

    @staticmethod
    def _validate_plan_snapshot(current: Task, requested: Task) -> None:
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

    def fail_state_consistency(
        self, task_id: str, message: str, *, lease_guard: LeaseGuard | None = None
    ) -> Task:
        """Fail under ownership without importing a stale plan or checkpoint."""
        with connect_write(self.path) as connection:
            self._assert_legacy_write_guard(connection, task_id, lease_guard)
            task = self._require_task(connection, task_id)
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
                    self._redacted_json(task),
                    task.version,
                    task.updated_at.isoformat(),
                    task_id,
                ),
            )
            return task

    @staticmethod
    def _validate_task_optimization(current: Task, requested: Task) -> None:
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
        if (
            current.execution.append_only_optimization
            != requested.execution.append_only_optimization
        ):
            raise ValueError("task append_only optimization is immutable")
        if current.execution.tool_contract_version != requested.execution.tool_contract_version:
            raise ValueError("task tool contract version is immutable")

    @staticmethod
    def _validate_checkpoint_references(
        connection: sqlite3.Connection,
        checkpoint: SessionCheckpoint,
        session: Session,
    ) -> None:
        if checkpoint.event_sequence > session.event_sequence:
            raise ValueError("checkpoint event cursor is ahead of the session journal")
        max_turn_sequence = int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM turns WHERE session_id = ?",
                (session.id,),
            ).fetchone()[0]
        )
        if checkpoint.consumed_input_sequence > max_turn_sequence:
            raise ValueError("checkpoint input cursor is ahead of persisted turns")
        if checkpoint.turn_id is not None:
            turn = connection.execute(
                "SELECT session_id, task_id FROM turns WHERE id = ?", (checkpoint.turn_id,)
            ).fetchone()
            if (
                turn is None
                or turn["session_id"] != session.id
                or turn["task_id"] not in {None, checkpoint.task_id}
            ):
                raise ValueError("checkpoint turn is not part of its session/task")
        if len(checkpoint.pending_effect_ids) != len(set(checkpoint.pending_effect_ids)):
            raise ValueError("checkpoint pending Effect IDs must be unique")
        for effect_id in checkpoint.pending_effect_ids:
            row = connection.execute(
                "SELECT task_id FROM effects WHERE id = ?", (effect_id,)
            ).fetchone()
            if row is None or row["task_id"] != checkpoint.task_id:
                raise ValueError("checkpoint references an Effect outside its task")
        referenced_requests = set(checkpoint.accounted_provider_request_ids)
        if checkpoint.pending_provider_request_id is not None:
            referenced_requests.add(checkpoint.pending_provider_request_id)
        for request_id in referenced_requests:
            row = connection.execute(
                "SELECT task_id, status, response_json FROM provider_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
            if row is None or row["task_id"] != checkpoint.task_id:
                raise ValueError("checkpoint references a provider request outside its task")
            if (
                request_id in checkpoint.accounted_provider_request_ids
                and row["response_json"] is None
            ):
                raise ValueError("checkpoint accounts for a provider request without a response")
            if (
                request_id == checkpoint.pending_provider_request_id
                and row["status"] == ProviderRequestStatus.INVALIDATED.value
            ):
                raise ValueError("checkpoint references an invalidated provider request")
        for attempt_id in checkpoint.accounted_provider_attempt_ids:
            row = connection.execute(
                """
                SELECT requests.task_id FROM provider_attempts AS attempts
                JOIN provider_requests AS requests ON requests.id = attempts.provider_request_id
                WHERE attempts.id = ?
                """,
                (attempt_id,),
            ).fetchone()
            if row is None or row["task_id"] != checkpoint.task_id:
                raise ValueError("checkpoint references a provider attempt outside its task")

    def _redacted_model[ModelT: BaseModel](
        self, model: BaseModel, model_type: type[ModelT]
    ) -> ModelT:
        return model_type.model_validate(
            self.continuation_codec.to_storage(model.model_dump(mode="json"))
        )

    def _redacted_tool_call(self, task_id: str, call: ToolCall) -> ToolCall:
        safe = self._redacted_model(call, ToolCall)
        if self.get_task(task_id).execution.tool_contract_version == "recovery_v1":
            safe = safe.model_copy(update={"arguments": self.redactor.redact(safe.arguments)})
        return safe

    def _provider_request_row(
        self, connection: sqlite3.Connection, request_id: str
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
            encoded = self._canonical_payload(record.response.model_dump(mode="json"))
            if row["response_json"] != encoded:
                raise ProviderRequestConflict(
                    request_id, "stored provider response projection is inconsistent"
                )
            if self.continuation_codec.response_digest(record.response) != record.response_sha256:
                raise ContinuationUnavailable("stored provider response failed integrity check")
        return record

    def _write_provider_request(
        self, connection: sqlite3.Connection, record: ProviderRequestRecord
    ) -> None:
        safe = self._redacted_model(record, ProviderRequestRecord)
        response_json = (
            None
            if safe.response is None
            else self._canonical_payload(safe.response.model_dump(mode="json"))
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
                else self._canonical_payload(safe.usage.model_dump(mode="json")),
                safe.created_at.isoformat(),
                safe.updated_at.isoformat(),
                self._redacted_json(safe),
                safe.compression_part,
            ),
        )

    def _provider_attempt_row(
        self, connection: sqlite3.Connection, attempt_id: str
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

    def _provider_attempts_for_request(
        self, connection: sqlite3.Connection, request_id: str
    ) -> list[ProviderAttemptRecord]:
        rows = connection.execute(
            """
            SELECT payload_json FROM provider_attempts
            WHERE provider_request_id = ? ORDER BY ordinal
            """,
            (request_id,),
        ).fetchall()
        return [ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows]

    def _active_provider_attempt(
        self, connection: sqlite3.Connection, request_id: str, execution_id: str
    ) -> ProviderAttemptRecord | None:
        return next(
            (
                attempt
                for attempt in reversed(self._provider_attempts_for_request(connection, request_id))
                if attempt.execution_id == execution_id
                and attempt.status is ProviderAttemptStatus.RUNNING
            ),
            None,
        )

    def _write_provider_attempt(
        self, connection: sqlite3.Connection, record: ProviderAttemptRecord
    ) -> None:
        safe = self._redacted_model(record, ProviderAttemptRecord)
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
                self._redacted_json(safe),
            ),
        )

    @staticmethod
    def _canonical_payload(value: object) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def _journal_provider_attempt(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        attempt: ProviderAttemptRecord,
        event_type: str,
    ) -> None:
        task = self._require_task(connection, task_id)
        if task.session_id is None:
            return
        self._journal(
            connection,
            self._require_session(connection, task.session_id),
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

    def _redacted_session(self, session: Session) -> Session:
        return Session.model_validate(self.redactor.redact(session.model_dump(mode="json")))

    def _redacted_turn(self, turn: Turn) -> Turn:
        return Turn.model_validate(self.redactor.redact(turn.model_dump(mode="json")))

    @staticmethod
    def _same_turn_submission(existing: Turn, requested: Turn) -> bool:
        return (
            existing.role is requested.role
            and existing.content == requested.content
            and existing.resource_refs == requested.resource_refs
            and (requested.task_id is None or existing.task_id == requested.task_id)
        )

    def _redacted_task(self, task: Task) -> Task:
        return Task.model_validate(self.redactor.redact(task.model_dump(mode="json")))

    def _redacted_effect(self, effect: Effect) -> Effect:
        persisted = persist_tool_arguments(
            effect.arguments_summary,
            credential_bindings=effect.credential_bindings,
            redactor=self.redactor,
        )
        normalized = effect.model_copy(
            update={
                "arguments_summary": persisted.arguments,
                "credential_bindings": persisted.credential_bindings,
                "redacted_argument_paths": persisted.redacted_paths,
            }
        )
        return self._redacted_model(normalized, Effect)

    @staticmethod
    def _task_row(connection: sqlite3.Connection, task_id: str) -> Task | None:
        row = connection.execute(
            "SELECT payload_json FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        return None if row is None else _decode_task_payload(row["payload_json"])

    def _require_task(self, connection: sqlite3.Connection, task_id: str) -> Task:
        task = self._task_row(connection, task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return task

    @staticmethod
    def _session_row(connection: sqlite3.Connection, session_id: str) -> Session | None:
        row = connection.execute(
            "SELECT payload_json FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return None if row is None else Session.model_validate_json(row["payload_json"])

    def _require_session(self, connection: sqlite3.Connection, session_id: str) -> Session:
        session = self._session_row(connection, session_id)
        if session is None:
            raise KeyError(f"session not found: {session_id}")
        return session

    @staticmethod
    def _turn_by_submission(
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

    def _insert_session_row(self, connection: sqlite3.Connection, session: Session) -> None:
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
                self._redacted_json(session),
            ),
        )

    def _write_session_row(self, connection: sqlite3.Connection, session: Session) -> None:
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
                self._redacted_json(session),
                session.id,
            ),
        )

    def _insert_task_row(self, connection: sqlite3.Connection, task: Task) -> None:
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
                self._redacted_json(task),
                task.updated_at.isoformat(),
                task.session_id,
                task.outcome.value,
                task.runtime_condition.value,
                task.version,
            ),
        )
        if task.execution.append_only_optimization == "layered_v1":
            self._append_history_tx(
                connection,
                task.id,
                source_key="root-goal",
                kind="user_input",
                content=task.goal,
                created_at=task.created_at,
            )

    def _write_task_row(self, connection: sqlite3.Connection, task: Task) -> None:
        cursor = connection.execute(
            """
            UPDATE tasks SET
                status = ?, payload_json = ?, updated_at = ?, session_id = ?,
                outcome = ?, runtime_condition = ?, version = ?
            WHERE id = ?
            """,
            (
                task.status,
                self._redacted_json(task),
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

    def _insert_execution_row(self, connection: sqlite3.Connection, execution: Execution) -> None:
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
                execution.lease_expires_at.isoformat(),
                execution.status.value,
                execution.version,
                execution.created_at.isoformat(),
                execution.updated_at.isoformat(),
                self._redacted_json(execution),
            ),
        )

    def _write_execution_row(self, connection: sqlite3.Connection, execution: Execution) -> None:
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
                execution.lease_expires_at.isoformat(),
                execution.status.value,
                execution.version,
                execution.updated_at.isoformat(),
                self._redacted_json(execution),
                execution.id,
            ),
        )
        if cursor.rowcount != 1:
            raise LeaseLost(execution.task_id)

    def _expire_execution_row(
        self, connection: sqlite3.Connection, execution: Execution, now: datetime
    ) -> None:
        if execution.status not in {
            ExecutionStatus.CLAIMED,
            ExecutionStatus.RUNNING,
            ExecutionStatus.WAITING_FOR_APPROVAL,
            ExecutionStatus.PAUSED,
        }:
            return
        self._write_execution_row(
            connection,
            execution.model_copy(
                update={
                    "status": ExecutionStatus.RELEASED,
                    "version": execution.version + 1,
                    "updated_at": now,
                }
            ),
        )

    def _assert_guard(
        self,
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

    def _assert_legacy_write_guard(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        lease_guard: LeaseGuard | None,
    ) -> None:
        row = connection.execute("SELECT session_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None or row["session_id"] is None:
            return
        if lease_guard is None or lease_guard.task_id != task_id:
            raise LeaseLost(task_id)
        self._assert_guard(connection, lease_guard)

    @staticmethod
    def _workspace_lease_from_row(row: sqlite3.Row) -> WorkspaceLease:
        return WorkspaceLease(
            workspace_id=str(row["workspace_id"]),
            repository_path=str(row["repository_path"]),
            session_id=str(row["session_id"]),
            task_id=str(row["task_id"]),
            execution_id=str(row["execution_id"]),
            owner_id=str(row["owner_id"]),
            lease_token=str(row["token"]),
            generation=int(row["generation"]),
            lease_expires_at=datetime.fromisoformat(str(row["lease_expires_at"])),
            acquired_at=datetime.fromisoformat(str(row["acquired_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
        )

    def _assert_workspace_guard(
        self,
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
        lease = self._workspace_lease_from_row(row)
        if (
            lease.execution_id != guard.execution_id
            or lease.owner_id != guard.owner_id
            or lease.lease_token != guard.token
            or lease.generation != guard.generation
            or lease.lease_expires_at <= now
        ):
            raise LeaseLost(guard.workspace_id)
        return lease

    def _write_workspace_lease_row(
        self, connection: sqlite3.Connection, lease: WorkspaceLease
    ) -> None:
        cursor = connection.execute(
            """
            UPDATE workspace_leases SET
                lease_expires_at = ?, updated_at = ?
            WHERE workspace_id = ? AND execution_id = ? AND owner_id = ?
                AND token = ? AND generation = ?
            """,
            (
                lease.lease_expires_at.isoformat(),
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

    @staticmethod
    def _effect_row(connection: sqlite3.Connection, effect_id: str) -> Effect | None:
        row = connection.execute(
            "SELECT payload_json FROM effects WHERE id = ?", (effect_id,)
        ).fetchone()
        return None if row is None else Effect.model_validate_json(row["payload_json"])

    def _require_effect(self, connection: sqlite3.Connection, effect_id: str) -> Effect:
        effect = self._effect_row(connection, effect_id)
        if effect is None:
            raise KeyError(f"effect not found: {effect_id}")
        return effect

    def _effect_by_id_or_identity(
        self, connection: sqlite3.Connection, effect: Effect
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

    def _insert_effect_row(self, connection: sqlite3.Connection, effect: Effect) -> None:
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
                self._redacted_json(effect),
            ),
        )

        if effect.policy_evaluation is not None:
            self._journal_policy(
                connection, effect, effect.policy_evaluation.model_dump(mode="json"), "prepared"
            )

    def _journal_policy(
        self, connection: sqlite3.Connection, effect: Effect, data: dict[str, object], phase: str
    ) -> None:
        task = self._require_task(connection, effect.task_id)
        if task.session_id is not None:
            self._journal(
                connection,
                self._require_session(connection, task.session_id),
                event_id=journal_event_id("policy.evaluated", effect.id, phase),
                event_type="policy.evaluated",
                task_id=task.id,
                data={"effect_id": effect.id, "phase": phase, "evaluation": data},
            )

    def _write_effect_row(self, connection: sqlite3.Connection, effect: Effect) -> None:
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
                self._redacted_json(effect),
                effect.id,
            ),
        )
        if cursor.rowcount != 1:
            raise KeyError(f"effect not found: {effect.id}")

    def _insert_approval_row(self, connection: sqlite3.Connection, approval: Approval) -> None:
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
                self._redacted_json(approval),
            ),
        )

    def _write_approval_row(self, connection: sqlite3.Connection, approval: Approval) -> None:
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
                self._redacted_json(approval),
                approval.id,
            ),
        )
        if cursor.rowcount != 1:
            raise KeyError(f"approval not found: {approval.id}")

    def _insert_event_row(self, connection: sqlite3.Connection, event: SessionEvent) -> None:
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
                self._redacted_json(event),
            ),
        )

    def _journal(
        self,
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
        self._insert_event_row(connection, event)
        updated = session.model_copy(
            update={"event_sequence": event.sequence, "updated_at": datetime.now(UTC)}
        )
        self._write_session_row(connection, updated)
        return event, updated

    def _journal_approval(
        self, connection: sqlite3.Connection, approval: Approval, event_type: str
    ) -> None:
        effect = self._require_effect(connection, approval.effect_id)
        task = self._require_task(connection, effect.task_id)
        if task.session_id is None:
            return
        self._journal(
            connection,
            self._require_session(connection, task.session_id),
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

    def _advance_checkpoint_event_cursor(
        self,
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
