"""Prepared task-local changes applied with their replayable tool result."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from patchloop.domain import Plan
from patchloop.memory.notes import TaskNoteContentV1


class PreparedTaskMutation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["plan", "note"]
    expected_revision: int | None = None
    next_plan: Plan | None = None
    next_note: TaskNoteContentV1 | None = None
    history_content: str
    changed: bool = True
