"""Task-scoped access to immutable historical evidence."""

from __future__ import annotations

import hashlib
import json
import re

from pydantic import BaseModel, Field

from patchloop.context.engine import ContextEngine
from patchloop.context.history import READ_HISTORY_MAX_CHARS
from patchloop.providers.base import ModelMessage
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
        if context.tool_output_policy == "bounded_evidence_v2":
            # Re-page the immutable source, never slice its serialized JSON shell.
            limit = min(request.limit, 8000)
            while True:
                page = context.state_store.read_history(
                    context.task_id, request.ref, offset=request.offset, limit=limit
                )
                value = {
                    **page.model_dump(mode="json"),
                    "offset": request.offset,
                    "page_sha256": hashlib.sha256(page.content.encode()).hexdigest(),
                    "effective_limit": limit,
                }
                rendered = json.dumps(value, ensure_ascii=False)
                # Leave capacity for the program-owned batch receipt and source reference.
                if (
                    ContextEngine.estimate_message(
                        ModelMessage(role="tool", tool_call_id=context.call_id, content=rendered)
                    )
                    <= 2000
                ):
                    return rendered
                if limit == 1:
                    raise ValueError("tool_envelope_unfit")
                limit = max(1, limit // 2)
        page = context.state_store.read_history(
            context.task_id, request.ref, offset=request.offset, limit=request.limit
        )
        if context.exploration_policy == "bounded_v1":
            value = {
                **page.model_dump(mode="json"),
                "offset": request.offset,
                "page_sha256": hashlib.sha256(page.content.encode()).hexdigest(),
            }
            entries = context.state_store.list_task_history(context.task_id, kind="tool_result")
            entry = next((entry for entry in entries if entry.ref == request.ref), None)
            if entry is not None and entry.content is not None:
                value["source_call_id"] = entry.call_id
                value["visible_source_output"] = visible_source_output(
                    entry.content, request.offset, page.content
                )
            return json.dumps(value, ensure_ascii=False)
        return page.model_dump_json()


def visible_source_output(content: str, offset: int, page: str) -> str:
    """Map only complete output rows actually contained in an immutable JSON page."""
    if content[offset : offset + len(page)] != page:
        return ""
    try:
        payload = json.loads(content)
        result = payload.get("result", payload)
        output = result.get("output", "")
        encoded = json.dumps(output, ensure_ascii=False)
        start = content.find(encoded)
        if start < 0 or not isinstance(output, str):
            return ""
        if offset <= start and start + len(encoded) <= offset + len(page):
            return output
        if result.get("tool_name") not in {"read_file", "search_text"}:
            return ""
        cursor = start + 1
        visible = []
        for row in output.splitlines(keepends=True):
            text = row.rstrip("\r\n")
            length = len(json.dumps(text, ensure_ascii=False)) - 2
            if (
                offset <= cursor
                and cursor + length <= offset + len(page)
                and re.match(r"^(?:\d+: |[^:]+:\d+:)", text)
            ):
                visible.append(text)
            cursor += len(json.dumps(row, ensure_ascii=False)) - 2
        return "\n".join(visible)
    except (ValueError, TypeError, AttributeError):
        return ""
