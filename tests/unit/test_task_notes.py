import json
from pathlib import Path

import pytest

import patchloop.persistence.task_mutations as task_mutations
from patchloop.context.builder import ContextBuilder, parse_context_block
from patchloop.context.engine import ContextEngine
from patchloop.context.history import HistoryPage, content_hash
from patchloop.context.models import ContextPublicationSnapshot, ExecutionStateV1
from patchloop.domain import Task, TaskExecutionConfig, ToolCall, ToolResult
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence import SQLiteStore, connect_write
from patchloop.providers.base import ModelMessage
from patchloop.tools import ReadHistoryTool, ToolContext, ToolGateway, WriteTaskNoteTool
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
        task_mutations.apply_note_mutation_tx(
            store._resources,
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
        task_mutations.apply_note_mutation_tx(
            store._resources,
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


def test_note_uses_task_local_tool_numbers_and_recovers_from_bad_sources(tmp_path, monkeypatch):
    from patchloop.execution.ownership import ExecutionOwnershipManager

    monkeypatch.setenv("PATCHLOOP_LOCK_DIR", str(tmp_path / "locks"))
    store = SQLiteStore(tmp_path / "state.db")
    task = store.prepare_task_execution(_task(tmp_path))
    manager = ExecutionOwnershipManager(store)
    owner = manager.acquire(session_id=task.session_id, task_id=task.id, owner_id="worker",
                            repository=tmp_path, workspace_writer=False)
    try:
        call = ToolCall(id="read-evidence", name="read_file")
        ordinal, _ = store.register_tool_call(task.id, call, lease_guard=owner.lease_guard)
        context = ToolContext(tmp_path)
        context.task_id, context.state_store = task.id, store
        gateway = ToolGateway(context, [WriteTaskNoteTool()])
        def write(**sources):
            return gateway.execute(task.id, ToolCall(name="write_task_note", arguments={
                "kind": "observation", "text": "A finding", **sources,
            }))
        assert not write(source_tool_calls=[ordinal]).success
        store.commit_tool_result(task.id, call, ToolResult(call_id=call.id, tool_name=call.name,
                                 success=True, output="evidence"), lease_guard=owner.lease_guard)
        assert write(source_tool_calls=[ordinal, ordinal]).success
        note = context.prepared_mutation.next_note
        entry, = store.list_task_history(task.id, kind="tool_result")
        assert note.source_refs == [entry.ref] and note.validity == "supported"
        for args in ({"source_tool_calls": [ordinal + 1]}, {"source_refs": [entry.ref[:-3]]}):
            failure = write(**args)
            assert not failure.success and "result in this task" in failure.output
        assert write(source_tool_calls=[ordinal]).success
        assert "source_refs" not in WriteTaskNoteInput.model_json_schema()["properties"]
    finally:
        manager.release(owner)


def test_on_demand_index_is_bounded_and_unchanged_bodies_are_not_republished():
    from patchloop.memory.notes import TaskNoteContentV1

    notes = [
        TaskNoteContentV1(note_id=f"note-{i}", kind="decision", text="large detail " * 150)
        for i in range(100)
    ]
    builder = ContextBuilder(ordinary_limit=4000, task_notes_policy="on_demand_v1")
    root = [
        ModelMessage(role="system", content="Protocol"),
        ModelMessage(role="user", content="Task"),
    ]
    state = ExecutionStateV1(goal_ref="history:h-" + "a" * 64)
    result = builder.build_checkpoint(
        epoch_id="new",
        root=root,
        user_messages=[],
        recent=[],
        suffix=[],
        tools=[],
        state=state,
        notes=notes,
        environment=None,
        summary="Earlier work",
    )
    assert result.decision.action == "continue"
    assert result.token_bill.task_notes <= 400
    assert all("large detail" not in m.content for m in result.messages)
    assert any("notes:current" in m.content for m in result.messages)
    again = builder.build(
        epoch_id="new",
        messages=result.messages,
        tools=[],
        state=state,
        notes=notes,
        publication=result.publication,
    )
    assert again.messages == result.messages


def test_on_demand_short_related_note_and_invalidation_notice():
    from patchloop.context.models import ExecutionTodoV1
    from patchloop.memory.notes import TaskNoteContentV1

    note = TaskNoteContentV1(
        note_id="decision",
        kind="decision",
        text="Keep the public API",
        related_todo_ids=["active"],
        validity="supported",
    )
    unrelated = TaskNoteContentV1(note_id="unrelated", kind="decision", text="Old detail " * 100)
    state = ExecutionStateV1(
        goal_ref="history:h-" + "a" * 64,
        active_todos=[ExecutionTodoV1(id="active", status="pending")],
    )
    builder = ContextBuilder(ordinary_limit=8000, task_notes_policy="on_demand_v1")
    root = [
        ModelMessage(role="system", content="Protocol"),
        ModelMessage(role="user", content="Task"),
    ]
    first = builder.build(
        epoch_id="epoch", messages=root, tools=[], state=state, notes=[unrelated, note]
    )
    assert any("Keep the public API" in m.content for m in first.messages)
    assert any('"validity":"source_referenced"' in m.content for m in first.messages)
    for archive in [False, True]:
        changed = note.model_copy(
            update={"revision": 2, "validity": "needs_recheck", "archived": archive}
        )
        next_build = builder.build(
            epoch_id="epoch",
            messages=first.messages,
            tools=[],
            state=state,
            notes=[changed, unrelated],
            publication=first.publication,
        )
        added = next_build.messages[len(first.messages) :]
        assert len(added) == 1
        notice = parse_context_block(added[0])["payload"]
        assert notice["validity"] == "needs_recheck" and notice["archived"] is archive
        assert notice["ref"] == changed.ref and notice["body_omitted"]
        assert "text" not in notice


def test_on_demand_optional_tag_and_paginated_legacy_revision_readback(tmp_path):
    from patchloop.memory.notes import file_hash

    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / "file.txt").write_text("before")
    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(
        Task(goal="Notes", repository=str(repository), execution=TaskExecutionConfig.for_new_task())
    )
    context = ToolContext(repository)
    context.task_id, context.state_store = task.id, store
    context.task_notes_policy = "on_demand_v1"
    gateway = ToolGateway(context, [WriteTaskNoteTool(), ReadHistoryTool()])
    result = gateway.execute(
        task.id, ToolCall(id="write", name="write_task_note", arguments={"text": "Keep API"})
    )
    assert result.success
    note = context.prepared_mutation.next_note
    assert note.kind == "observation"
    legacy_note = note.model_copy(
        update={"validity": "supported", "dependency_hashes": {"file.txt": file_hash(b"before")}}
    )
    mutation = context.prepared_mutation.model_copy(update={"next_note": legacy_note})
    with connect_write(store.path) as connection:
        task_mutations.apply_note_mutation_tx(
            store._resources,
            connection,
            task,
            ToolCall(id="write", name="write_task_note"),
            mutation,
        )
    (repository / "file.txt").write_text("after")
    read = gateway.execute(task.id, ToolCall(name="read_history", arguments={"ref": note.ref}))
    assert read.success
    page = json.loads(read.output)
    assert json.loads(page["content"])["validity"] == "source_referenced"
    assert page["evidence_metadata"]["current_validity"] == "needs_recheck"
    assert store.get_task_note(task.id, note.note_id, 1).validity == "supported"
    parts, offset = [], 0
    while True:
        indexed = gateway.execute(
            task.id,
            ToolCall(
                name="read_history",
                arguments={"ref": "notes:current", "offset": offset, "limit": 80},
            ),
        )
        assert indexed.success
        page = json.loads(indexed.output)
        parts.append(page["content"])
        if page["complete"]:
            break
        offset = page["next_offset"]
    assert json.loads("".join(parts))[0]["ref"] == note.ref
    context.task_notes_policy = "legacy_v1"
    legacy = gateway.execute(task.id, ToolCall(name="read_history", arguments={"ref": note.ref}))
    assert json.loads(json.loads(legacy.output)["content"])["validity"] == "supported"


def _read_note_messages(note, *, partial=False, envelope=True):
    content = note.model_dump_json()
    offset = content.index(note.text) if partial else 0
    body = content[offset : offset + 12] if partial else content
    page = HistoryPage(
        ref=note.ref,
        kind="note_revision",
        timestamp=note.created_at,
        hash=content_hash(content),
        content=body,
        next_offset=offset + len(body) if partial else None,
        complete=not partial,
        capture_incomplete=False,
    ).model_dump(mode="json")
    page["offset"] = offset
    result = ToolResult(
        call_id="read-note", tool_name="read_history", success=True, output=json.dumps(page)
    ).model_dump(mode="json")
    return [
        ModelMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="read-note",
                    name="read_history",
                    arguments={"ref": note.ref, "offset": offset},
                )
            ],
        ),
        ModelMessage(
            role="tool",
            tool_call_id="read-note",
            content=json.dumps({"metadata": {}, "result": result} if envelope else result),
        ),
    ]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("envelope", [False, True])
def test_on_demand_read_page_registers_exposure_without_republishing_body(partial, envelope):
    note = TaskNoteContentV1(note_id="read-note", kind="decision", text="Keep the interface")
    root = [
        ModelMessage(role="system", content="Protocol"),
        ModelMessage(role="user", content="Task"),
    ]
    messages = [*root, *_read_note_messages(note, partial=partial, envelope=envelope)]
    builder = ContextBuilder(ordinary_limit=4000, task_notes_policy="on_demand_v1")
    state = ExecutionStateV1(goal_ref="goal")
    result = builder.build(epoch_id="epoch", messages=messages, tools=[], state=state, notes=[note])
    assert result.publication.exposed_note_revisions[note.note_id] == note.revision
    assert not any(
        (parse_context_block(m) or {}).get("kind") == "task_notes"
        for m in result.messages[len(messages) :]
    )
    restored = ContextPublicationSnapshot.model_validate_json(result.publication.model_dump_json())
    again = builder.build(
        epoch_id="epoch",
        messages=result.messages,
        tools=[],
        state=state,
        notes=[note],
        publication=restored,
    )
    assert again.messages == result.messages


@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("rebuild", [False, True])
def test_on_demand_read_page_change_notice_precedes_optional_index(archive, rebuild):
    notes = [
        TaskNoteContentV1(note_id=f"n-{i:03}", revision=3, kind="decision", text="detail " * 200)
        for i in range(30)
    ]
    target = TaskNoteContentV1(note_id="target", kind="decision", text="The timeout is 100")
    root = [
        ModelMessage(role="system", content="Protocol"),
        ModelMessage(role="user", content="Task"),
    ]
    state = ExecutionStateV1(goal_ref="goal")
    builder = ContextBuilder(ordinary_limit=4000, task_notes_policy="on_demand_v1")
    first = builder.build(
        epoch_id="epoch",
        messages=root,
        tools=[],
        state=state,
        notes=[*notes, target],
        omit_note_bodies=True,
    )
    assert target.note_id not in first.publication.exposed_note_revisions
    read = _read_note_messages(target, partial=True)
    seen = builder.build(
        epoch_id="epoch",
        messages=[*first.messages, *read],
        tools=[],
        state=state,
        notes=[*notes, target],
        publication=first.publication,
    )
    changed = target.model_copy(
        update={"revision": 2, "validity": "needs_recheck", "archived": archive}
    )
    if rebuild:
        before = [*root, *read]
        after = builder.build_checkpoint(
            epoch_id="next",
            root=root,
            user_messages=[],
            recent=[],
            suffix=read,
            tools=[],
            state=state,
            notes=[*notes, changed],
            environment=None,
            summary="Earlier work",
        )
    else:
        before = seen.messages
        after = builder.build(
            epoch_id="epoch",
            messages=before,
            tools=[],
            state=state,
            notes=[*notes, changed],
            publication=ContextPublicationSnapshot.model_validate_json(
                seen.publication.model_dump_json()
            ),
        )
    blocks = [parse_context_block(m) for m in after.messages if m not in before]
    notices = [b["payload"] for b in blocks if b and b["kind"] == "task_notes"]
    assert notices[0]["ref"] == changed.ref
    assert notices[0]["validity"] == "needs_recheck"
    assert notices[0]["archived"] is archive
    assert notices[0]["body_omitted"] and "text" not in notices[0]
    assert after.decision.action == "continue"
    again = builder.build(
        epoch_id=after.publication.epoch_id,
        messages=after.messages,
        tools=[],
        state=state,
        notes=[*notes, changed],
        publication=after.publication,
    )
    assert (
        again.messages == after.messages
    )  # Old read receipts must not regress the visible version.
    dropped = builder.build(
        epoch_id="empty",
        messages=root,
        tools=[],
        state=state,
        notes=[],
        publication=after.publication,
    )
    assert target.note_id not in dropped.publication.exposed_note_revisions


@pytest.mark.parametrize(
    "case", ["failed", "mismatched_ref", "index", "empty", "malformed", "unpaired", "truncated"]
)
def test_on_demand_invalid_read_page_does_not_register_exposure(case):
    note = TaskNoteContentV1(note_id="archived", kind="decision", text="Old claim", archived=True)
    messages = _read_note_messages(note)
    envelope = json.loads(messages[-1].content)
    result = envelope["result"]
    page = json.loads(result["output"])
    if case == "failed":
        result["success"] = False
    elif case == "truncated":
        result["output_truncated"] = True
    elif case == "mismatched_ref":
        page["ref"] = "note:other:1"
    elif case == "index":
        page["ref"] = "notes:current"
        messages[0].tool_calls[0].arguments["ref"] = "notes:current"
    elif case == "empty":
        page["content"] = ""
    elif case == "unpaired":
        messages[0] = messages[0].model_copy(update={"tool_calls": []})
    result["output"] = "{broken" if case == "malformed" else json.dumps(page)
    messages[-1] = messages[-1].model_copy(update={"content": json.dumps(envelope)})
    builder = ContextBuilder(ordinary_limit=4000, task_notes_policy="on_demand_v1")
    built = builder.build(
        epoch_id="epoch",
        messages=messages,
        tools=[],
        state=ExecutionStateV1(goal_ref="goal"),
        notes=[note],
    )
    assert note.note_id not in built.publication.exposed_note_revisions


def test_on_demand_read_page_notification_overflow_requires_rebase():
    note = TaskNoteContentV1(note_id="target", kind="decision", text="Keep the public interface")
    root = [
        ModelMessage(role="system", content="Protocol"),
        ModelMessage(role="user", content="Task"),
    ]
    builder = ContextBuilder(ordinary_limit=4000, task_notes_policy="on_demand_v1")
    state = ExecutionStateV1(goal_ref="goal")
    seen = builder.build(
        epoch_id="epoch",
        messages=[*root, *_read_note_messages(note)],
        tools=[],
        state=state,
        notes=[note],
    )
    filler = ModelMessage(role="assistant", content="")
    available = 4000 - 64 - ContextEngine.estimate_messages([*seen.messages, filler])
    filler = filler.model_copy(update={"content": "x" * (available * 3)})
    changed = note.model_copy(update={"revision": 2, "validity": "needs_recheck"})
    blocked = builder.build(
        epoch_id="epoch",
        messages=[*seen.messages, filler],
        tools=[],
        state=state,
        notes=[changed],
        publication=seen.publication,
    )
    assert blocked.decision.action == "rebase"
    assert blocked.decision.reason == "note_invalidation_limit_exceeded"
    assert blocked.publication.exposed_note_revisions[note.note_id] == 1
