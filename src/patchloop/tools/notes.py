"""Explicit task-note revision tool."""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema

from patchloop.context.mutations import PreparedTaskMutation
from patchloop.domain import ArgumentFailureDetails, ToolFailureV1
from patchloop.memory.notes import TaskNoteContentV1, displayed_validity, file_hash
from patchloop.tools.base import Tool, ToolContext, ToolInputModel
from patchloop.tools.contracts import ToolContractError


class WriteTaskNoteInput(ToolInputModel):
    note_id: str | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    kind: str = Field(pattern=r"^(hypothesis|decision|rejected_option|open_question|observation)$")
    text: str = Field(min_length=1, max_length=2_000)
    source_tool_calls: list[Annotated[int, Field(gt=0, strict=True)]] = Field(
        default_factory=list, max_length=8,
        description="Optional source_tool_call numbers from this task's tool results, in order.",
    )
    # Accept previously persisted calls during recovery without advertising raw references.
    source_refs: SkipJsonSchema[list[str]] = Field(default_factory=list, max_length=8)
    related_todo_ids: list[str] = Field(default_factory=list)
    dependency_paths: list[str] = Field(default_factory=list)
    archive: bool = False


class OnDemandTaskNoteInput(WriteTaskNoteInput):
    kind: str = Field(
        default="observation",
        pattern=r"^(hypothesis|decision|rejected_option|open_question|observation)$",
    )


class WriteTaskNoteTool(Tool):
    name = "write_task_note"
    description = (
        "Create or revise one sourced task note; archived notes remain readable by revision."
    )
    input_model = WriteTaskNoteInput

    def input_model_for_context(self, context: ToolContext) -> type[WriteTaskNoteInput]:
        return (
            OnDemandTaskNoteInput
            if context.task_notes_policy == "on_demand_v1"
            else self.input_model
        )

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model_for_context(context).model_validate(arguments)
        store = context.state_store
        if store is None or not context.task_id:
            raise ValueError("task note storage is unavailable")
        if request.note_id is None:
            if request.expected_revision is not None:
                raise ValueError("new notes cannot specify an expected revision")
            if len(store.list_task_notes(context.task_id)) >= 100 and not request.archive:
                raise ValueError("active task note limit reached; revise or archive a note")
            previous = None
        else:
            if request.expected_revision is None:
                raise ValueError("note revisions require expected_revision")
            previous = store.get_task_note(context.task_id, request.note_id)
            if previous.revision != request.expected_revision:
                raise ValueError(
                    f"note revision conflict: current={previous.revision}, ref={previous.ref}"
                )
        refs = list(dict.fromkeys(request.source_refs))
        supported = False
        if refs and request.source_tool_calls:
            raise ValueError("choose only source_tool_calls for new note evidence")
        try:
            if refs:
                for ref in refs:
                    store.read_history(context.task_id, ref, limit=1)
                supported = any(
                    entry.ref in refs and entry.call_id is not None
                    and (result := store.get_tool_result(context.task_id, entry.call_id))
                    and result.success
                    for entry in store.list_task_history(context.task_id, kind="tool_result")
                )
            elif request.source_tool_calls:
                ordinals = list(dict.fromkeys(request.source_tool_calls))
                sources = store.note_tool_sources(context.task_id, ordinals)
                refs = [sources[n][0] for n in ordinals]
                supported = any(sources[n][1] for n in ordinals)
        except KeyError as exc:
            raise ToolContractError(ToolFailureV1(
                code="invalid_evidence_ref", phase="precondition", category="input",
                message="This note source does not identify a recorded result in this task.",
                field_paths=["source_refs" if request.source_refs else "source_tool_calls"],
                resource_key="task_history", backend_invoked=True, effect_certainty="confirmed",
                details=ArgumentFailureDetails(next_action=(
                    "Select the source_tool_call number shown in a tool result, or omit sources."
                )),
            )) from exc
        plan_ids = set() if context.plan is None else {item.id for item in context.plan.items}
        if not set(request.related_todo_ids).issubset(plan_ids):
            raise ValueError("related_todo_ids must belong to the current task plan")
        dependencies: dict[str, str] = {}
        for path_text in request.dependency_paths:
            path = context.resolve_path(path_text)
            if not path.is_file():
                raise ValueError(f"note dependency is not a file: {path_text}")
            dependencies[path.relative_to(context.repository).as_posix()] = file_hash(
                path.read_bytes()
            )
        refs = refs or [f"model-call:{context.call_id or 'unknown'}"]
        note_data: dict[str, object] = {
            "revision": 1 if previous is None else previous.revision + 1,
            "kind": request.kind,
            "text": request.text,
            "source_refs": refs,
            "related_todo_ids": request.related_todo_ids,
            "dependency_hashes": dependencies,
            "validity": "supported" if supported else "unverified",
            "archived": request.archive,
        }
        if request.note_id is not None:
            note_data["note_id"] = request.note_id
        note = TaskNoteContentV1.model_validate(note_data)
        context.prepared_mutation = PreparedTaskMutation(
            kind="note",
            expected_revision=0 if previous is None else previous.revision,
            next_note=note,
            history_content=("null" if previous is None else previous.model_dump_json()),
        )
        return json.dumps(
            {
                "note_id": note.note_id,
                "revision": note.revision,
                "ref": note.ref,
                "validity": displayed_validity(note)
                if context.task_notes_policy == "on_demand_v1"
                else note.validity,
                "archived": note.archived,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
