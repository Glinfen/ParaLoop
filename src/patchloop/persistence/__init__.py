"""Compatibility imports for SQLite persistence (no initialization at import time)."""

from patchloop.persistence.checkpoint_models import RuntimeCheckpoint
from patchloop.persistence.migrations import RuntimeSchemaError, initialize_runtime_schema
from patchloop.persistence.schema import RUNTIME_SCHEMA_VERSION
from patchloop.persistence.sqlite_store import SQLiteStore
from patchloop.persistence_contracts import CheckpointSchemaError, StateConsistencyError
from patchloop.sqlite_support import connect_write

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
