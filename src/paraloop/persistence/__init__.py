"""Compatibility imports for SQLite persistence (no initialization at import time)."""

from paraloop.persistence.checkpoint_models import RuntimeCheckpoint
from paraloop.persistence.migrations import RuntimeSchemaError, initialize_runtime_schema
from paraloop.persistence.schema import RUNTIME_SCHEMA_VERSION
from paraloop.persistence.sqlite_store import SQLiteStore
from paraloop.persistence_contracts import CheckpointSchemaError, StateConsistencyError
from paraloop.sqlite_support import connect_write

__all__ = [
    "RUNTIME_SCHEMA_VERSION",
    "CheckpointSchemaError",
    "RuntimeCheckpoint",
    "RuntimeSchemaError",
    "SQLiteStore",
    "StateConsistencyError",
    "connect_write",
    "initialize_runtime_schema",
]
