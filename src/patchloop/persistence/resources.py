"""Shared resources; no transaction or business operations live here."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from patchloop.memory.store import SQLiteMemoryStore
from patchloop.providers.continuation import ContinuationCodec
from patchloop.security import SecretRedactor
from patchloop.sqlite_support import MigrationBackup

if TYPE_CHECKING:
    from patchloop.persistence.projection import ProjectionCache


@dataclass
class StoreResources:
    path: Path
    redactor: SecretRedactor
    continuation_codec: ContinuationCodec
    memory: SQLiteMemoryStore
    last_migration_backup: MigrationBackup | None = None
    checkpoint_cache: ProjectionCache | None = None
    request_cache: ProjectionCache | None = None
