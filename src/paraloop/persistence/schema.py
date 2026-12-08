"""Runtime schema version, DDL and required table/column declarations."""

from __future__ import annotations

RUNTIME_SCHEMA_VERSION = 15

_RUNTIME_MIGRATION_V15 = """
    CREATE TABLE IF NOT EXISTS task_edit_size_references (
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        path TEXT NOT NULL,
        original_lines INTEGER NOT NULL,
        reference_lines INTEGER NOT NULL,
        PRIMARY KEY(task_id, path)
    )
"""

_RUNTIME_MIGRATION_V14 = (
    """CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL UNIQUE,
        version INTEGER NOT NULL, payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS project_tasks (
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
        request_id TEXT NOT NULL, sequence INTEGER NOT NULL, session_id TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL, version INTEGER NOT NULL, payload_json TEXT NOT NULL,
        cancel_requested INTEGER NOT NULL DEFAULT 0, approval_id TEXT REFERENCES approvals(id),
        UNIQUE(project_id, request_id), UNIQUE(project_id, sequence))""",
    "CREATE INDEX IF NOT EXISTS project_tasks_queue ON project_tasks(project_id,status,sequence)",
    """CREATE TABLE IF NOT EXISTS project_dispatchers (
        project_id TEXT PRIMARY KEY REFERENCES projects(id), owner TEXT NOT NULL,
        generation INTEGER NOT NULL, expires_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS project_integration_attempts (
        id TEXT PRIMARY KEY, project_task_id TEXT NOT NULL REFERENCES project_tasks(id),
        expected_sha TEXT NOT NULL, candidate_sha TEXT, checks_json TEXT,
        repair_task_id TEXT, publication_id TEXT UNIQUE)""",
)


_RUNTIME_TABLES = {
    "task_edit_size_references",
    "projects",
    "project_tasks",
    "project_dispatchers",
    "project_integration_attempts",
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
    "session_content",
    "session_window_nodes",
    "session_request_inputs",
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
    CREATE INDEX IF NOT EXISTS idx_effects_supersedes
    ON effects(task_id, json_extract(payload_json, '$.supersedes_effect_id'))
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


_RUNTIME_MIGRATION_V12 = (
    """CREATE TABLE IF NOT EXISTS session_content (
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(task_id, id)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS session_window_nodes (
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        id TEXT NOT NULL, parent TEXT NOT NULL, item TEXT NOT NULL,
        PRIMARY KEY(task_id, id)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS session_request_inputs (
        request_id TEXT PRIMARY KEY REFERENCES provider_requests(id) ON DELETE CASCADE,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        boundary TEXT NOT NULL, replayable INTEGER NOT NULL
    )""",
)
