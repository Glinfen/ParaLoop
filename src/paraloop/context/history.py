"""Immutable, task-scoped references to redacted historical evidence."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

HISTORY_BODY_QUOTA_BYTES = 64 * 1024 * 1024
HISTORY_CAPTURE_LIMIT_BYTES = 2 * 1024 * 1024
READ_HISTORY_MAX_CHARS = 8_000

type HistoryKind = Literal[
    "user_input",
    "model_response",
    "tool_request",
    "tool_result",
    "tool_diagnostic",
    "program_publication",
    "plan_revision",
    "note_revision",
]


class HistoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    history_id: str
    sequence: int = Field(ge=1)
    source_key: str
    kind: HistoryKind
    created_at: datetime
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    content: str | None = None
    readable: bool = True
    capture_incomplete: bool = False
    missing_bytes: int = Field(default=0, ge=0)
    request_id: str | None = None
    call_id: str | None = None
    event_id: str | None = None

    @property
    def ref(self) -> str:
        return f"history:{self.history_id}"


class HistoryPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ref: str
    kind: HistoryKind
    timestamp: datetime
    hash: str
    content: str
    next_offset: int | None
    complete: bool
    capture_incomplete: bool
    evidence_metadata: dict | None = Field(default=None, exclude_if=lambda v: v is None)


def history_id(task_id: str, source_key: str) -> str:
    digest = hashlib.sha256(f"{task_id}\0{source_key}".encode()).hexdigest()
    return f"h-{digest}"


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()
