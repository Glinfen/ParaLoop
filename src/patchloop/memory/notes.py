"""Explicit, task-scoped note revisions and dependency identities."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from patchloop.domain import utc_now


class TaskNoteContentV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    note_id: str = Field(default_factory=lambda: str(uuid4()))
    revision: int = Field(default=1, ge=1)
    kind: Literal["hypothesis", "decision", "rejected_option", "open_question", "observation"]
    text: str = Field(min_length=1, max_length=2_000)
    source_refs: list[str] = Field(default_factory=list, max_length=8)
    related_todo_ids: list[str] = Field(default_factory=list)
    dependency_hashes: dict[str, str] = Field(default_factory=dict)
    environment_ref: str | None = None
    author: Literal["model", "program"] = "model"
    validity: Literal["unverified", "needs_recheck", "supported"] = "unverified"
    archived: bool = False
    created_at: datetime = Field(default_factory=utc_now)

    @property
    def ref(self) -> str:
        return f"note:{self.note_id}:{self.revision}"


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def displayed_validity(note: TaskNoteContentV1) -> str:
    """A source link never attests to the semantics of a model-authored claim."""
    return "source_referenced" if note.validity == "supported" else note.validity


def note_index_entry(note: TaskNoteContentV1) -> dict[str, object]:
    return {
        "note_id": note.note_id,
        "revision": note.revision,
        "ref": note.ref,
        "kind": note.kind,
        "validity": displayed_validity(note),
        "archived": note.archived,
    }


def note_display(note: TaskNoteContentV1) -> dict[str, object]:
    return {**note.model_dump(mode="json"), "validity": displayed_validity(note), "ref": note.ref}
