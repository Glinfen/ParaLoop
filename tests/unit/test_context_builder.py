from patchloop.context.builder import ContextBuilder, parse_context_block
from patchloop.context.models import ExecutionStateV1
from patchloop.domain import ToolCall
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.providers import ModelMessage


def _root() -> list[ModelMessage]:
    return [
        ModelMessage(role="system", content="Protocol."),
        ModelMessage(role="user", content="Preserve the exact original requirement."),
    ]


def test_unchanged_state_is_not_republished_when_note_changes() -> None:
    builder = ContextBuilder(ordinary_limit=8_000)
    state = ExecutionStateV1(goal_ref="history:h-" + "a" * 64, goal_label="Inspect")
    first = builder.build(epoch_id="epoch", messages=_root(), tools=[], state=state)
    assert first.decision.action == "continue"
    assert [parse_context_block(item)["kind"] for item in first.messages[2:]] == ["execution_state"]
    second = builder.build(
        epoch_id="epoch",
        messages=first.messages,
        tools=[],
        state=state,
        publication=first.publication,
        notes=[TaskNoteContentV1(kind="hypothesis", text="A possible cause")],
    )
    assert len(second.messages) == len(first.messages) + 1
    assert parse_context_block(second.messages[-1])["kind"] == "task_notes"
    assert second.publication.layer_revisions["execution_state"] == 1


def test_long_note_does_not_overflow_state_or_truncate_json() -> None:
    builder = ContextBuilder(ordinary_limit=2_400)
    state = ExecutionStateV1(goal_ref="history:h-" + "b" * 64, goal_label="Inspect")
    note = TaskNoteContentV1(kind="hypothesis", text="x" * 2_000)
    result = builder.build(epoch_id="epoch", messages=_root(), tools=[], state=state, notes=[note])
    assert result.decision.action == "continue"
    assert result.omitted_refs == [note.ref]
    assert result.messages[-1].content.startswith("PATCHLOOP_CONTEXT_V1")


def test_mandatory_user_requirement_stops_when_context_cannot_fit() -> None:
    builder = ContextBuilder(ordinary_limit=350)
    state = ExecutionStateV1(goal_ref="history:h-" + "c" * 64)
    result = builder.build(
        epoch_id="epoch",
        messages=[
            ModelMessage(role="system", content="Protocol."),
            ModelMessage(role="user", content="Required " * 500),
        ],
        tools=[],
        state=state,
    )
    assert result.decision.action == "pause"
    assert result.decision.reason == "mandatory_context_limit_exceeded"


def test_note_revision_visible_in_tool_group_is_not_republished() -> None:
    note = TaskNoteContentV1(note_id="note-1", kind="hypothesis", text="Possible cause")
    messages = [
        *_root(),
        ModelMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="write-note",
                    name="write_task_note",
                    arguments={"kind": "hypothesis", "text": "Possible cause"},
                )
            ],
        ),
        ModelMessage(
            role="tool",
            tool_call_id="write-note",
            content=('{"result":{"output":"{\\"note_id\\":\\"note-1\\",\\"revision\\":1}"}}'),
        ),
    ]
    result = ContextBuilder(ordinary_limit=8_000).build(
        epoch_id="epoch",
        messages=messages,
        tools=[],
        state=ExecutionStateV1(goal_ref="history:h-" + "a" * 64),
        notes=[note],
    )
    assert result.selected_refs == [note.ref]
    assert [
        parse_context_block(message)["kind"] for message in result.messages[len(messages) :]
    ] == ["execution_state"]
