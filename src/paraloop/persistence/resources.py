"""Shared resources; no transaction or business operations live here."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from paraloop.memory.store import SQLiteMemoryStore
from paraloop.providers.continuation import ContinuationCodec
from paraloop.security import SecretRedactor
from paraloop.sqlite_support import MigrationBackup

if TYPE_CHECKING:
    from paraloop.persistence.projection import ProjectionCache


@dataclass
class StoreResources:
    path: Path
    redactor: SecretRedactor
    continuation_codec: ContinuationCodec
    memory: SQLiteMemoryStore
    last_migration_backup: MigrationBackup | None = None
    checkpoint_cache: ProjectionCache | None = None
    request_cache: ProjectionCache | None = None
