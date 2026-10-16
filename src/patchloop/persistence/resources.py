"""Shared resources; no transaction or business operations live here."""

from dataclasses import dataclass
from pathlib import Path

from patchloop.memory.store import SQLiteMemoryStore
from patchloop.providers.continuation import ContinuationCodec
from patchloop.security import SecretRedactor
from patchloop.sqlite_support import MigrationBackup


@dataclass
class StoreResources:
    path: Path
    redactor: SecretRedactor
    continuation_codec: ContinuationCodec
    memory: SQLiteMemoryStore
    last_migration_backup: MigrationBackup | None = None
