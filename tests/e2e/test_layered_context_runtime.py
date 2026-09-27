from pathlib import Path

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.providers.base import ModelUsage
from patchloop.runtime import AgentRuntime
from patchloop.tools import (
    ReadHistoryTool,
    RewriteTodoListTool,
    ToolContext,
    ToolGateway,
    WriteTaskNoteTool,
)
from patchloop.tools.readonly import ReadFileTool


def test_layered_runtime_publishes_bounded_state_without_legacy_memory(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider([ModelResponse(content="Done.")])
    gateway = ToolGateway(ToolContext(repository), [ReadHistoryTool()])
    task = Task(
        goal="Inspect this repository.",
        repository=str(repository),
        budget=TaskBudget(max_steps=2),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )

    result = AgentRuntime(provider, gateway, state_store=store).run(task)

    assert result.status is TaskStatus.COMPLETED, (result.error, len(provider.requests))
    messages, _ = provider.requests[0]
    assert any(message.content.startswith("PATCHLOOP_CONTEXT_V1") for message in messages)
    assert store.get_checkpoint(task.id).memory_manager is None


def test_layered_plan_and_note_commit_with_tool_results(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="plan-call",
                        name="rewrite_todo_list",
                        arguments={
                            "expected_revision": 0,
                            "items": [{"description": "Inspect files", "status": "in_progress"}],
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="note-call",
                        name="write_task_note",
                        arguments={"kind": "hypothesis", "text": "A file may need attention."},
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    gateway = ToolGateway(
        ToolContext(repository),
        [RewriteTodoListTool(), WriteTaskNoteTool(), ReadHistoryTool()],
    )
    task = Task(
        goal="Inspect this repository.",
        repository=str(repository),
        budget=TaskBudget(max_steps=4),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )

    result = AgentRuntime(provider, gateway, state_store=store).run(task)

    assert result.status is TaskStatus.COMPLETED, result.error
    assert store.get_task(task.id).plan is not None
    assert store.get_tool_result(task.id, "plan-call") is not None
    notes = store.list_task_notes(task.id)
    assert len(notes) == 1
    assert store.read_history(task.id, notes[0].ref).content


def test_layered_compaction_keeps_user_input_and_changes_epoch(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "large.txt").write_text("evidence " * 900, encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    summary = (
        '{"constraints":[],"paths":["large.txt"],"decisions":[],"failures":[],'
        '"tests":[],"unfinished":["review evidence"],"next_step":"respond"}'
    )
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=20,
        input_tokens_reported=True,
        output_tokens_reported=True,
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-large",
                        name="read_file",
                        arguments={"path": "large.txt", "max_chars": 3_800},
                    )
                ],
                usage=usage,
            ),
            ModelResponse(content=summary, usage=usage),
            ModelResponse(content="Done.", usage=usage),
        ]
    )
    gateway = ToolGateway(ToolContext(repository), [ReadFileTool()])
    task = Task(
        goal="Read the evidence and report the result.",
        repository=str(repository),
        budget=TaskBudget(max_steps=3, max_context_tokens=3_000),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )

    result = AgentRuntime(provider, gateway, state_store=store).run(task)

    assert result.status is TaskStatus.COMPLETED, (result.error, len(provider.requests))
    assert len(provider.requests) == 3
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.cache_epoch_state is not None
    assert checkpoint.cache_epoch_state.generation == 1
    assert any("PATCHLOOP_CONTEXT_V1" in item.content for item in provider.requests[2][0])


def test_layered_input_reservation_stops_before_provider_call(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    provider = FakeProvider([ModelResponse(content="Should not run")])
    task = Task(
        goal="Inspect the repository.",
        repository=str(repository),
        budget=TaskBudget(max_steps=1, max_input_tokens=1),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadHistoryTool()]),
        state_store=SQLiteStore(tmp_path / "state.db"),
    ).run(task)
    assert result.status is TaskStatus.FAILED
    assert "input token reservation" in (result.error or "")
    assert provider.requests == []


def test_layered_explicit_unknown_usage_stops_next_request(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "small.txt").write_text("evidence", encoding="utf-8")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-small",
                        name="read_file",
                        arguments={"path": "small.txt"},
                    )
                ],
                usage=ModelUsage(
                    input_tokens=20,
                    output_tokens=10,
                    input_tokens_reported=False,
                    output_tokens_reported=False,
                ),
            ),
            ModelResponse(content="Should not run"),
        ]
    )
    task = Task(
        goal="Read small.txt and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=2, max_context_tokens=8_000),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=SQLiteStore(tmp_path / "state.db"),
    ).run(task)
    assert result.status is TaskStatus.FAILED
    assert "usage is unknown" in (result.error or "")
    assert len(provider.requests) == 1


def test_layered_nonfake_provider_requires_pricing_before_call(tmp_path: Path) -> None:
    class UnpricedProvider(FakeProvider):
        @property
        def name(self) -> str:
            return "unpriced-test"

    repository = tmp_path / "repository"
    repository.mkdir()
    provider = UnpricedProvider([ModelResponse(content="Should not run")])
    task = Task(
        goal="Inspect the repository.",
        repository=str(repository),
        budget=TaskBudget(max_steps=1),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadHistoryTool()]),
        state_store=SQLiteStore(tmp_path / "state.db"),
    ).run(task)
    assert result.status is TaskStatus.FAILED
    assert "pricing is unavailable" in (result.error or "")
    assert provider.requests == []


def test_changed_note_dependency_is_invalidated_before_next_request(tmp_path: Path) -> None:
    class ChangeAfterNoteRuntime(AgentRuntime):
        def _execute_or_replay(self, task, call, **kwargs):
            result = super()._execute_or_replay(task, call, **kwargs)
            if call.name == "write_task_note":
                (Path(task.repository) / "dependent.txt").write_text("after", encoding="utf-8")
            return result

    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "dependent.txt").write_text("before", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="write-note",
                        name="write_task_note",
                        arguments={
                            "kind": "hypothesis",
                            "text": "The file stays unchanged.",
                            "dependency_paths": ["dependent.txt"],
                        },
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    task = Task(
        goal="Record and recheck a file assumption.",
        repository=str(repository),
        budget=TaskBudget(max_steps=2),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    result = ChangeAfterNoteRuntime(
        provider,
        ToolGateway(ToolContext(repository), [WriteTaskNoteTool()]),
        state_store=store,
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    note = store.list_task_notes(task.id)[0]
    assert note.revision == 2 and note.validity == "needs_recheck"
    assert store.get_task_note(task.id, note.note_id, 1).validity == "unverified"
