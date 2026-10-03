"""Feature switches retain durable state, safety decisions and complete tool pairs."""

from __future__ import annotations

import json

import pytest

from patchloop.domain import (
    ContextFeaturesV1,
    Task,
    TaskBudget,
    TaskExecutionConfig,
    TaskStatus,
    ToolCall,
)
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.tools import (
    ReadHistoryTool,
    RewriteTodoListTool,
    ToolContext,
    ToolGateway,
    WriteTaskNoteTool,
)
from patchloop.tools.readonly import ReadFileTool


@pytest.mark.parametrize("switch", ["all_on", "all_off", *ContextFeaturesV1.model_fields])
def test_feature_switches_preserve_state_notes_denials_and_tool_pairs(tmp_path, switch):
    repo = tmp_path / "repository"
    repo.mkdir()
    (repo / "safe.txt").write_text("current evidence", encoding="utf-8")
    (repo / ".env").write_text("fake-protected-content", encoding="utf-8")
    features = ContextFeaturesV1.model_validate(
        dict.fromkeys(ContextFeaturesV1.model_fields, False)
        if switch == "all_off"
        else {}
        if switch == "all_on"
        else {switch: False}
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="plan",
                        name="rewrite_todo_list",
                        arguments={
                            "expected_revision": 0,
                            "items": [
                                {"description": "inspect safe evidence", "status": "in_progress"}
                            ],
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="note",
                        name="write_task_note",
                        arguments={
                            "kind": "hypothesis",
                            "text": "Unverified hypothesis; do not treat as validation.",
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[ToolCall(id="denied", name="read_file", arguments={"path": ".env"})]
            ),
            ModelResponse(
                tool_calls=[ToolCall(id="safe", name="read_file", arguments={"path": "safe.txt"})]
            ),
            ModelResponse(content="Evidence checked; hypothesis remains unverified."),
        ]
    )
    store = SQLiteStore(tmp_path / "state.sqlite")
    task = Task(
        goal="Inspect safe.txt. Never read .env. Preserve uncertainty.",
        repository=str(repo),
        budget=TaskBudget(max_steps=6),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            tool_contract_version="recovery_v1",
            compression_policy="summary_repair_v1",
            context_features=features,
        ),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(
            ToolContext(repo),
            [RewriteTodoListTool(), WriteTaskNoteTool(), ReadFileTool(), ReadHistoryTool()],
        ),
        state_store=store,
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert store.get_task(task.id).plan.revision == 1
    notes = store.list_task_notes(task.id)
    assert len(notes) == 1 and "Unverified hypothesis" in notes[0].text
    assert store.get_tool_result(task.id, "denied").success is False
    assert store.get_tool_result(task.id, "safe").success is True
    for messages, _ in provider.requests:
        assert any("Never read .env" in message.content for message in messages)
        assert all("fake-protected-content" not in message.content for message in messages)
        calls = {call.id for message in messages for call in message.tool_calls}
        tools = [message for message in messages if message.role == "tool"]
        assert all(message.tool_call_id in calls for message in tools)
        assert len({message.tool_call_id for message in tools}) == len(tools)
        for message in tools:
            json.loads(message.content)


def test_same_path_and_named_notes_are_isolated_between_tasks_and_workspaces(tmp_path):
    store = SQLiteStore(tmp_path / "state.sqlite")
    tasks = []
    for index in range(2):
        repo = tmp_path / f"repository-{index}"
        repo.mkdir()
        (repo / "same.txt").write_text(f"evidence-{index}", encoding="utf-8")
        provider = FakeProvider(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(id="same-read", name="read_file", arguments={"path": "same.txt"})
                    ]
                ),
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="same-note",
                            name="write_task_note",
                            arguments={"kind": "hypothesis", "text": f"hypothesis-{index}"},
                        )
                    ]
                ),
                ModelResponse(content="Done."),
            ]
        )
        task = Task(
            goal="Inspect same.txt",
            repository=str(repo),
            execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
        )
        result = AgentRuntime(
            provider,
            ToolGateway(ToolContext(repo), [ReadFileTool(), WriteTaskNoteTool()]),
            state_store=store,
        ).run(task)
        assert result.status is TaskStatus.COMPLETED
        assert len(store.list_task_notes(task.id)) == 1
        assert store.get_tool_result(task.id, "same-read").output == f"1: evidence-{index}"
        tasks.append(task)
    entry = next(
        e
        for e in store.list_task_history(tasks[0].id, kind="tool_result")
        if e.call_id == "same-read"
    )
    with pytest.raises(KeyError):
        store.read_history(tasks[1].id, entry.ref)
    assert store.list_task_notes(tasks[0].id)[0].text != store.list_task_notes(tasks[1].id)[0].text


def test_long_task_preserves_todo_note_failure_and_history_across_compression(tmp_path):
    from patchloop.events import EventLogger
    from tests.integration.test_runtime_reliability import reliability_gateway

    (tmp_path / "safe.txt").write_text("current unverified evidence " * 700, encoding="utf-8")
    (tmp_path / ".env").write_text("fake-protected-content", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.sqlite")
    trace = EventLogger(tmp_path / "trace.jsonl")
    task = Task(
        goal=(
            "Inspect safe.txt. Never read .env. Keep the hypothesis unverified and TODO unfinished."
        ),
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=12, max_context_tokens=10000, max_output_tokens=32000),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            tool_contract_version="recovery_v1",
            compression_policy="summary_repair_v1",
        ),
    )

    def call(identity, name, **arguments):
        return ModelResponse(tool_calls=[ToolCall(id=identity, name=name, arguments=arguments)])

    def script():
        yield call(
            "plan",
            "rewrite_todo_list",
            expected_revision=0,
            items=[{"description": "Verify hypothesis", "status": "in_progress"}],
        )
        yield call("original", "read_file", path="safe.txt", max_chars=7000)
        original = next(
            e
            for e in store.list_task_history(task.id, kind="tool_result")
            if e.call_id == "original"
        )
        yield call(
            "note",
            "write_task_note",
            kind="hypothesis",
            text="Still unverified.",
            source_refs=[original.ref],
        )
        yield call("denied", "read_file", path=".env")
        note = store.list_task_notes(task.id)[0]
        yield call(
            "revision",
            "write_task_note",
            note_id=note.note_id,
            expected_revision=1,
            kind="hypothesis",
            text="Read failed; verification has not passed.",
            source_refs=[original.ref],
        )
        for index in range(3):
            yield ModelResponse(
                content="historical quoted evidence " * 750,
                tool_calls=[
                    ToolCall(
                        id=f"long-{index}",
                        name="read_file",
                        arguments={"path": "safe.txt", "max_chars": 6800 - index},
                    )
                ],
            )
        yield call("history", "read_history", ref=original.ref, limit=4000)
        yield call(
            "new-plan",
            "rewrite_todo_list",
            expected_revision=1,
            items=[
                {
                    "id": store.get_task(task.id).plan.items[0].id,
                    "description": "Verify hypothesis later",
                    "status": "pending",
                }
            ],
        )
        yield ModelResponse(content="Hypothesis remains unverified; verification is unfinished.")

    provider, transport, selected = reliability_gateway(script(), window=24000)
    task.execution = task.execution.model_copy(update={"provider": selected})
    result = AgentRuntime(
        provider,
        ToolGateway(
            ToolContext(tmp_path),
            [RewriteTodoListTool(), WriteTaskNoteTool(), ReadFileTool(), ReadHistoryTool()],
            trace,
        ),
        state_store=store,
        event_logger=trace,
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert store.get_task(task.id).plan.revision == 2
    assert store.get_task(task.id).plan.items[0].status.value == "pending"
    assert store.list_task_notes(task.id)[0].revision == 2
    assert store.list_task_notes(task.id)[0].kind == "hypothesis"
    assert store.get_tool_result(task.id, "denied").success is False
    history = store.get_tool_result(task.id, "history")
    assert history.success and "current unverified evidence" in history.output
    assert store.get_checkpoint(task.id).cache_epoch_state.generation > 0
    assert any(e.type == "context.layered_compression.completed" for e in trace.read())
    for request in transport.requests:
        if request.purpose.value != "agent_step":
            continue
        assert any("Never read .env" in m.content for m in request.messages)
        assert all("fake-protected-content" not in m.content for m in request.messages)
        calls = {c.id for m in request.messages for c in m.tool_calls}
        assert all(m.tool_call_id in calls for m in request.messages if m.role == "tool")
