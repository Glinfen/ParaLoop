from pathlib import Path

import pytest

from patchloop.context.builder import ContextBuilder, parse_context_block
from patchloop.context.models import ExecutionStateV1
from patchloop.domain import Task, TaskExecutionConfig, ToolCall, ToolResult
from patchloop.persistence import SQLiteStore, connect_write
from patchloop.providers.base import ModelMessage
from patchloop.tools import ToolContext, WriteTaskNoteTool
from patchloop.tools.notes import WriteTaskNoteInput


def _task(repository: Path) -> Task:
    return Task(
        goal="Inspect notes",
        repository=str(repository),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )


def test_note_revision_archive_scope_and_old_body_readback(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(repository))
    context = ToolContext(repository)
    context.state_store = store
    context.task_id = task.id
    context.layered_context = True
    tool = WriteTaskNoteTool()
    context.call_id = "note-create"
    context._run_policy_checked(
        tool,
        WriteTaskNoteInput(kind="hypothesis", text="Possible cause"),
    )
    first = context.prepared_mutation.next_note
    assert first.validity == "unverified"
    assert first.source_refs == ["model-call:note-create"]
    assert store.list_task_notes(task.id) == []  # Tool.run only prepares a mutation.
    with connect_write(store.path) as connection:
        store._apply_note_mutation_tx(
            connection,
            task,
            ToolCall(id="note-create", name="write_task_note"),
            context.prepared_mutation,
        )

    context.call_id = "note-archive"
    context._run_policy_checked(
        tool,
        WriteTaskNoteInput(
            note_id=first.note_id,
            expected_revision=1,
            kind="decision",
            text="Superseded cause",
            archive=True,
        ),
    )
    with connect_write(store.path) as connection:
        store._apply_note_mutation_tx(
            connection,
            task,
            ToolCall(id="note-archive", name="write_task_note"),
            context.prepared_mutation,
        )

    assert store.list_task_notes(task.id) == []
    latest = store.get_task_note(task.id, first.note_id)
    assert latest.revision == 2 and latest.archived
    assert store.read_history(task.id, first.ref).content
    assert "Possible cause" in store.read_history(task.id, first.ref).content
    other = store.create_task(_task(repository))
    with pytest.raises(KeyError):
        store.get_task_note(other.id, first.note_id)
    with pytest.raises(KeyError):
        store.read_history(other.id, first.ref)


def test_archived_note_publishes_notice_only_when_old_revision_was_exposed() -> None:
    from patchloop.memory.notes import TaskNoteContentV1

    builder = ContextBuilder(ordinary_limit=2_400)
    root = [
        ModelMessage(role="system", content="Protocol."),
        ModelMessage(role="user", content="Keep the requirement."),
    ]
    state = ExecutionStateV1(goal_ref="history:h-" + "a" * 64)
    initial_note = TaskNoteContentV1(
        note_id="stable-note", kind="hypothesis", text="Original claim"
    )
    first = builder.build(
        epoch_id="epoch", messages=root, tools=[], state=state, notes=[initial_note]
    )
    archived = initial_note.model_copy(
        update={"revision": 2, "text": "Original claim" * 100, "archived": True}
    )
    second = builder.build(
        epoch_id="epoch",
        messages=first.messages,
        tools=[],
        state=state,
        notes=[archived],
        publication=first.publication,
    )
    notice = parse_context_block(second.messages[-1])
    assert notice["kind"] == "task_notes"
    assert notice["payload"]["archived"] is True
    assert notice["payload"]["body_omitted"] is True
    assert second.publication.layer_revisions["execution_state"] == 1
    fresh = builder.build(epoch_id="next", messages=root, tools=[], state=state, notes=[archived])
    assert all(parse_context_block(item)["kind"] != "task_notes" for item in fresh.messages[2:])


def test_explicit_successful_tool_source_marks_only_evidence_link_supported(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(repository))
    store.commit_tool_result(
        task.id,
        ToolCall(id="read-evidence", name="read_file"),
        ToolResult(
            call_id="read-evidence", tool_name="read_file", success=True, output="observation"
        ),
    )
    source = next(
        entry.ref
        for entry in store.list_task_history(task.id, kind="tool_result")
        if entry.call_id == "read-evidence"
    )
    context = ToolContext(repository)
    context.state_store = store
    context.task_id = task.id
    context.call_id = "write-linked-note"
    context._run_policy_checked(
        WriteTaskNoteTool(),
        WriteTaskNoteInput(kind="observation", text="Linked observation", source_refs=[source]),
    )
    assert context.prepared_mutation.next_note.validity == "supported"
