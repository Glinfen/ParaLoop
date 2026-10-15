"""Task-scoped access to immutable historical evidence."""

from __future__ import annotations

import hashlib
import json
import re

from pydantic import BaseModel, Field

from patchloop.context.engine import ContextEngine
from patchloop.context.history import READ_HISTORY_MAX_CHARS, HistoryPage, content_hash
from patchloop.domain import ArgumentFailureDetails, ToolFailureV1
from patchloop.memory.notes import displayed_validity, file_hash, note_display, note_index_entry
from patchloop.providers.base import ModelMessage
from patchloop.tools.base import Tool, ToolContext, ToolInputModel
from patchloop.tools.contracts import ToolContractError


class ReadHistoryInput(ToolInputModel):
    ref: str = Field(pattern=r"^(?:history:h-[0-9a-f]{64}|plan:[0-9]+|note:[A-Za-z0-9-]+:[0-9]+)$")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=4_000, ge=1, le=READ_HISTORY_MAX_CHARS)


class ReadNotesHistoryInput(ReadHistoryInput):
    ref: str = Field(
        pattern=r"^(?:history:h-[0-9a-f]{64}|plan:[0-9]+|note:[A-Za-z0-9-]+:[0-9]+|notes:current)$"
    )


class ReadHistoryTool(Tool):
    name = "read_history"
    description = "Read one page of a historical reference belonging to this task."
    input_model = ReadHistoryInput

    def input_model_for_context(self, context: ToolContext) -> type[ReadHistoryInput]:
        return (
            ReadNotesHistoryInput
            if context.task_notes_policy == "on_demand_v1"
            else ReadHistoryInput
        )

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model_for_context(context).model_validate(arguments)
        if context.state_store is None or not context.task_id:
            raise RuntimeError("task history is unavailable")
        entry = None
        if (
            context.exploration_policy == "bounded_v1"
            and context.tool_output_policy != "bounded_evidence_v2"
        ):
            entries = context.state_store.list_task_history(context.task_id, kind="tool_result")
            entry = next((entry for entry in entries if entry.ref == request.ref), None)
        # Re-page the immutable source for every output policy, never slice its JSON shell.
        limit = request.limit
        while True:
            page = self._read_page(context, request, limit)
            value = {
                **page.model_dump(mode="json"),
                "offset": request.offset,
                "page_sha256": hashlib.sha256(page.content.encode()).hexdigest(),
                "effective_limit": limit,
            }
            if entry is not None and entry.content is not None:
                value["source_call_id"] = entry.call_id
                value["visible_source_output"] = visible_source_output(
                    entry.content, request.offset, page.content
                )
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

    @staticmethod
    def _read_page(context: ToolContext, request: ReadHistoryInput, limit: int) -> HistoryPage:
        assert context.state_store is not None
        try:
            if context.task_notes_policy == "on_demand_v1" and request.ref.startswith(
                ("note:", "notes:")
            ):
                return ReadHistoryTool._note_page(context, request, limit)
            return context.state_store.read_history(
                context.task_id, request.ref, offset=request.offset, limit=limit
            )
        except KeyError as exc:
            # The store's lookup-miss contract is a correctable reference error.
            # Do not mask unavailable/corrupt content (ValueError) as a missing ref.
            raise ToolContractError(
                ToolFailureV1(
                    code="invalid_evidence_ref",
                    phase="precondition",
                    category="input",
                    message="Historical reference does not exist in this task.",
                    field_paths=["ref"],
                    resource_key="task_history",
                    backend_invoked=True,
                    effect_certainty="confirmed",
                    details=ArgumentFailureDetails(
                        next_action=(
                            "Use an exact reference returned by this task's tools or context; "
                            "do not invent references or retry the same missing ref. "
                            "If no plan exists, create one with rewrite_todo_list using "
                            "expected_revision=0 and omit new item IDs; "
                            "then use its returned plan_ref."
                        )
                    ),
                )
            ) from exc

    @staticmethod
    def _note_page(context: ToolContext, request: ReadHistoryInput, limit: int) -> HistoryPage:
        store = context.state_store
        assert store is not None
        metadata: dict[str, object]
        if request.ref == "notes:current":
            notes = store.list_task_notes(context.task_id, include_archived=True)
            content = json.dumps(
                [note_index_entry(n) for n in notes], ensure_ascii=False, sort_keys=True
            )
            timestamp = max(
                (n.created_at for n in notes), default=store.get_task(context.task_id).created_at
            )
            metadata = {
                "current_index": True,
                "note_count": len(notes),
                "validity_semantics": "source links are not semantic verification",
            }
        else:
            _, note_id, revision = request.ref.split(":")
            note = store.get_task_note(context.task_id, note_id, int(revision))
            current = store.get_task_note(context.task_id, note_id)
            validity = displayed_validity(current)
            for path_text, digest in current.dependency_hashes.items():
                try:
                    if file_hash(context.resolve_path(path_text).read_bytes()) == digest:
                        continue
                except (OSError, ValueError):
                    pass
                validity = "needs_recheck"
                break
            content = json.dumps(note_display(note), ensure_ascii=False, sort_keys=True)
            timestamp = note.created_at
            metadata = {
                "current_ref": current.ref,
                "current_validity": validity,
                "current_archived": current.archived,
                "historical_revision": current.revision != note.revision,
                "validity_semantics": "source links are not semantic verification",
            }
        end = min(len(content), request.offset + limit)
        return HistoryPage(
            ref=request.ref,
            kind="note_revision",
            timestamp=timestamp,
            hash=content_hash(content),
            content=content[request.offset : end],
            next_offset=end if end < len(content) else None,
            complete=end == len(content),
            capture_incomplete=False,
            evidence_metadata=metadata,
        )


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
