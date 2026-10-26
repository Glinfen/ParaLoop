"""Frozen pre-refactor traces; regenerate only against the documented baseline."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.tools import ListFilesTool, ReadFileTool, ToolContext, ToolGateway
from tests.integration.test_layered_harness_runtime import setup_runtime
from tests.support.layered_harness_fixtures import bound_fake
from tests.support.runtime_equivalence import freeze_runtime_sources, trace

FIXTURES = Path(__file__).parents[1] / "fixtures" / "runtime_equivalence"


@pytest.mark.parametrize("optimization", ["layered_v1", "harness_v1"])
def test_memory_observation_collects_diff_only_when_enabled(tmp_path, monkeypatch, optimization):
    repository = tmp_path / "repository"
    repository.mkdir()
    context = ToolContext(repository)
    for index in range(3):
        (repository / f"app{index}.py").write_text("VALUE = 1\n", encoding="utf-8")
    changed = repository / "app0.py"
    context.changes.capture(changed)
    changed.write_text("VALUE = 2\n", encoding="utf-8")
    diff = Mock(wraps=context.changes.diff)
    monkeypatch.setattr(context.changes, "diff", diff)
    calls = [
        ToolCall(id=f"read-{index}", name="read_file", arguments={"path": f"app{index}.py"})
        for index in range(3)
    ]
    provider = bound_fake(
        [
            ModelResponse(tool_calls=calls),
            ModelResponse(content="Read all three files."),
        ]
    )
    store = SQLiteStore(tmp_path / "state.db")
    runtime = AgentRuntime(provider, ToolGateway(context, [ReadFileTool()]), state_store=store)
    task = Task(
        goal="Read the files and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=4, max_context_tokens=32000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task()
        if optimization == "layered_v1"
        else TaskExecutionConfig(append_only_optimization=optimization),
    )

    result = runtime.run(task)

    assert result.status is TaskStatus.COMPLETED, result.report or result.error
    assert len(provider.requests) == 2
    assert result.report.tool_calls == 3
    assert result.report.changed_files == ["app0.py"]
    assert "-VALUE = 1" in result.report.diff and "+VALUE = 2" in result.report.diff
    checkpoint = store.get_checkpoint(task.id)
    assert [entry.call_id for entry in checkpoint.tool_history] == [call.id for call in calls]
    if optimization == "layered_v1":
        assert checkpoint.memory_manager is None
        assert result.report.memory_events_ingested == 0
        assert diff.call_count == 1  # The final report still needs the real diff.
    else:
        assert checkpoint.memory_manager is not None
        event_ids = checkpoint.memory_manager.cursor.processed_event_ids
        for call in calls:
            assert event_ids.count(f"tool:{call.id}") == 1
        assert event_ids.count(f"checkpoint:{task.id}:1") == 1
        assert diff.call_count == 4  # Three enabled memory observations plus the report.


def capture_runtime_trace(tmp_path, monkeypatch, scenario):
    """Share the existing scenarios with the offline compatibility audit."""
    freeze_runtime_sources(monkeypatch)
    events = EventLogger(tmp_path / "events.jsonl")
    if scenario == "ordinary":
        repository = tmp_path / "repository"
        repository.mkdir()
        (repository / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        provider = FakeProvider(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(id="list", name="list_files"),
                        ToolCall(id="read", name="read_file", arguments={"path": "app.py"}),
                    ]
                ),
                ModelResponse(content="VALUE is defined in app.py:1."),
            ]
        )
        gateway = ToolGateway(ToolContext(repository), [ListFilesTool(), ReadFileTool()], events)
        runtime = AgentRuntime(provider, gateway, events)
        task = Task(
            id="equivalence",
            goal="Find VALUE",
            repository=str(repository),
            budget=TaskBudget(max_steps=4),
        )
        store = None
    else:
        runtime, task, provider, store = setup_runtime(tmp_path)
        task.repository = "equivalence-repository"
        gateway = runtime.gateway
        runtime.event_logger = events
        gateway.event_logger = events
    result = runtime.run(task)
    checkpoint = None if store is None else store.get_checkpoint(task.id)
    return trace(result, provider, gateway, events, tmp_path, checkpoint)


@pytest.mark.parametrize("scenario", ["ordinary", "layered_harness"])
def test_frozen_runtime_trace(tmp_path, monkeypatch, scenario):
    observed = capture_runtime_trace(tmp_path, monkeypatch, scenario)
    expected = json.loads((FIXTURES / f"{scenario}.json").read_text(encoding="utf-8"))
    assert observed == expected


@pytest.mark.parametrize(
    "scenario",
    [
        "transaction_before",
        "transaction_after",
        "input_supersede",
        "approval_resume",
        "bounded_review",
    ],
)
def test_frozen_boundary_trace(tmp_path, monkeypatch, scenario):
    from tests.support.runtime_boundary_scenarios import boundary_trace, freeze_boundary_environment

    freeze_runtime_sources(monkeypatch)
    freeze_boundary_environment(monkeypatch)
    monkeypatch.chdir(tmp_path)
    observed = boundary_trace(AgentRuntime, tmp_path, scenario)
    expected = json.loads((FIXTURES / f"{scenario}.json").read_text(encoding="utf-8"))
    assert observed == expected
    audit = observed["boundary"]["audit"]
    assert sum(row["kind"] == "external_action_completed" for row in audit) == (
        0 if scenario in {"input_supersede", "bounded_review"} else 1
    )
