from pathlib import Path

import pytest

from patchloop.domain import (
    Task,
    TaskBudget,
    TaskExecutionConfig,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
)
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
from tests.support.runtime_hooks import RuntimeHookRuntime, WriterHookRuntime


def test_evidence_two_compactions_keep_user_revision_and_refs(tmp_path):
    from patchloop.session.models import Turn, TurnRole
    from tests.support.compaction_fidelity_fixtures import evidence_response, setup_evidence_runtime
    from tests.support.tiered_fixtures import USAGE, selected

    class InputRuntime(WriterHookRuntime):
        injected = False

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            if (
                not self.injected
                and checkpoint.next_step_index >= 1
                and not checkpoint.pending_effect_ids
            ):
                self.injected = True
                task = self.state_store.get_task(checkpoint.task_id)
                self.state_store.append_turn(
                    Turn(
                        session_id=task.session_id,
                        role=TurnRole.USER,
                        content=(
                            "Correction: inspect only; stop tools only after I explicitly finalize."
                        ),
                        client_submission_id="fidelity-user-revision",
                    )
                )

    follow = ModelResponse(
        tool_calls=[
            ToolCall(
                id="read-again",
                name="read_file",
                arguments={"path": "large.txt", "max_chars": 16000},
            )
        ],
        usage=USAGE,
    )
    runtime, task, provider, store = setup_evidence_runtime(
        tmp_path,
        [selected(), evidence_response(), follow, selected(), evidence_response()],
        runtime_class=InputRuntime,
    )
    task.budget = task.budget.model_copy(update={"max_steps": 5})
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_compactions == 2
    final = provider.requests[-1][0]
    assert sum("Correction: inspect only" in m.content for m in final) == 1
    frozen = checkpoint.last_tiered_compaction.tiered_state.evidence_state
    assert any(s.source_kind == "prior_summary" for s in frozen.catalog)
    results = [s for s in frozen.catalog if s.source_kind == "tool_result" and s.readable]
    assert results
    assert store.read_history(task.id, results[0].history_refs[0]).content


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
            ModelResponse(content=summary, usage=usage),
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
    assert 3 <= len(provider.requests) <= 7
    assert len({repr(messages) for messages, _ in provider.requests}) == len(provider.requests)
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.cache_epoch_state is not None
    assert checkpoint.cache_epoch_state.generation == 1
    assert any("PATCHLOOP_CONTEXT_V1" in item.content for item in provider.requests[-1][0])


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
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED
    assert "input token reservation" in result.report.summary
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
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED
    assert "usage is unknown" in result.report.summary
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
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED
    assert "pricing is unavailable" in result.report.summary
    assert provider.requests == []


@pytest.mark.parametrize("notes_policy", ["legacy_v1", "on_demand_v1"])
def test_changed_note_dependency_is_invalidated_before_next_request(
    tmp_path: Path, notes_policy: str
) -> None:
    class ChangeAfterNoteRuntime(AgentRuntime):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            execute = self._assembly.tools.execute_or_replay

            def observe(task, call, **kwargs):
                receipt = execute(task, call, **kwargs)
                if call.name == "write_task_note":
                    (Path(task.repository) / "dependent.txt").write_text("after", encoding="utf-8")
                return receipt

            self._assembly.tools.execute_or_replay = observe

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
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1", task_notes_policy=notes_policy
        ),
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


def test_on_demand_notes_check_dependencies_at_changes_and_read_boundaries(tmp_path):
    import json

    from patchloop.tools import PermissionLevel, ToolPolicy, WriteFileTool
    from tests.support.layered_harness_fixtures import bound_fake

    class CountRuntime(AgentRuntime):
        checks = 0

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            matches = self._assembly.bridge.dependency_matches

            def dependency_matches(path, digest):
                self.checks += 1
                return matches(path, digest)

            self._assembly.bridge.dependency_matches = dependency_matches

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "file.txt").write_text("before")
    store = SQLiteStore(tmp_path / "state.db")
    provider = bound_fake([])
    task = Task(
        goal="Keep the interface",
        repository=str(repo),
        budget=TaskBudget(max_steps=7, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(),
    )
    tools = [WriteTaskNoteTool(), ReadHistoryTool(), ReadFileTool(), WriteFileTool()]
    runtime = CountRuntime(
        provider,
        ToolGateway(
            ToolContext(repo),
            tools,
            policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
        ),
        state_store=store,
    )
    step, observations = 0, []

    def complete(messages, specifications):
        nonlocal step
        provider.requests.append((list(messages), list(specifications)))
        step += 1
        observations.append(runtime.checks)
        if step == 1:
            name, args = (
                "write_task_note",
                {"text": "Preserve API", "dependency_paths": ["file.txt"]},
            )
        elif step in {2, 3}:
            name, args = "read_file", {"path": "file.txt"}
        elif step == 4:
            name, args = "write_file", {"path": "file.txt", "content": "after"}
        elif step == 5:
            name, args = "read_history", {"ref": store.list_task_notes(task.id)[0].ref}
        else:
            return ModelResponse(content="Done")
        return ModelResponse(
            tool_calls=[ToolCall(id=f"note-flow-{step}", name=name, arguments=args)]
        )

    provider.complete = complete
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert observations == [0, 1, 1, 1, 2, 2]
    note = store.list_task_notes(task.id)[0]
    assert note.revision == 2 and note.validity == "needs_recheck"
    assert (
        len(
            [
                m
                for m in provider.requests[-1][0]
                if '"body_omitted":true' in m.content and note.ref in m.content
            ]
        )
        == 1
    )
    read = store.get_tool_result(task.id, "note-flow-5")
    assert json.loads(read.output)["evidence_metadata"]["current_validity"] == "needs_recheck"


@pytest.mark.parametrize("arm", ["A", "B0"])
@pytest.mark.parametrize("exhausted", [False, True])
@pytest.mark.parametrize("hard", [False, True])
def test_real_overflow_repairs_once_or_pauses(tmp_path, arm, exhausted, hard):
    import json

    from patchloop.events import EventLogger

    fixture = Path(__file__).parents[1] / "fixtures/context_builder/compression_overflow"
    overflow = ModelResponse.model_validate_json((fixture / f"{arm}.json").read_bytes())
    # Remove provider-specific continuation (fixture already excludes it).
    short = json.dumps(
        {
            "constraints": ["read only"],
            "paths": ["large.txt"],
            "decisions": [],
            "failures": [],
            "tests": ["not run"],
            "unfinished": ["verify evidence"],
            "next_step": "respond with uncertainty",
        }
    )
    usage = ModelUsage(
        input_tokens=100, output_tokens=20, input_tokens_reported=True, output_tokens_reported=True
    )
    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / "large.txt").write_text("evidence\n" * 3000)
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="large",
                        name="read_file",
                        arguments={"path": "large.txt", "max_chars": 4700},
                    )
                ],
                usage=usage,
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="large2",
                        name="read_file",
                        arguments={"path": "large.txt", "max_chars": 4700},
                    )
                ],
                usage=usage,
            ),
            overflow,
            overflow if exhausted else ModelResponse(content=short, usage=usage),
            *[ModelResponse(content=short, usage=usage) for _ in range(5)],
        ]
    )
    trace = EventLogger(tmp_path / "trace.jsonl")
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(
        goal="Read and report, do not modify.",
        repository=str(repository),
        budget=TaskBudget(max_steps=4, max_context_tokens=6000, max_tool_output_chars=16000),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1", compression_policy="summary_repair_v1"
        ),
    )

    class ForceHardRuntime(RuntimeHookRuntime):
        def configure_context_service(self, service):
            original = service._compact_layered_window

            def _compact_layered_window(*args, **kwargs):
                return original(*args, **{**kwargs, "hard": hard})

            service._compact_layered_window = _compact_layered_window
            return service

    result = ForceHardRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=store,
        event_logger=trace,
    ).run(task)
    repairs = [
        r
        for r in provider.requests
        if any("PATCHLOOP_SUMMARY_REPAIR_V1" in m.content for m in r[0])
    ]
    assert len(repairs) == 1, (result.error, [e.type for e in trace.read()])
    assert repairs[0][1] == []
    if exhausted:
        if hard:
            assert result.runtime_condition is TaskRuntimeCondition.PAUSED
        else:
            assert result.status is TaskStatus.COMPLETED
        assert any(e.data.get("reason_code") == "summary_repair_exhausted" for e in trace.read())
        assert store.get_checkpoint(task.id).cache_epoch_state.generation == 0
    else:
        assert result.status is TaskStatus.COMPLETED, result.error
        assert store.get_checkpoint(task.id).cache_epoch_state.generation >= 1
    assert store.list_task_history(task.id, kind="tool_result")
