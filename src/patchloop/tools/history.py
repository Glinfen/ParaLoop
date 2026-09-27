"""Task-scoped access to immutable historical evidence."""

from __future__ import annotations

from pydantic import BaseModel, Field

from patchloop.context.history import READ_HISTORY_MAX_CHARS
from patchloop.tools.base import Tool, ToolContext, ToolInputModel


class ReadHistoryInput(ToolInputModel):
    ref: str = Field(pattern=r"^(?:history:h-[0-9a-f]{64}|plan:[0-9]+|note:[A-Za-z0-9-]+:[0-9]+)$")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=4_000, ge=1, le=READ_HISTORY_MAX_CHARS)


class ReadHistoryTool(Tool):
    name = "read_history"
    description = "Read one page of a historical reference belonging to this task."
    input_model = ReadHistoryInput

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = ReadHistoryInput.model_validate(arguments)
        if context.state_store is None or not context.task_id:
            raise RuntimeError("task history is unavailable")
        page = context.state_store.read_history(
            context.task_id, request.ref, offset=request.offset, limit=request.limit
        )
        return page.model_dump_json()
