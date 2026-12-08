"""Frozen pre-refactor traces; regenerate only against the documented baseline."""

import json
from collections import Counter
from pathlib import Path
from unittest.mock import Mock

import pytest

from paraloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from paraloop.events import EventLogger
from paraloop.persistence import SQLiteStore
from paraloop.providers import FakeProvider, ModelResponse
from paraloop.runtime import AgentRuntime
from paraloop.tools import ListFilesTool, ReadFileTool, ToolContext, ToolGateway
from tests.integration.test_layered_harness_runtime import setup_runtime
from tests.support.layered_harness_fixtures import bound_fake
from tests.support.runtime_equivalence import FROZEN_SANDBOX_IMAGE, freeze_runtime_sources, trace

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
    task.execution = task.execution.model_copy(update={"sandbox_image": FROZEN_SANDBOX_IMAGE})
    result = runtime.run(task)
    checkpoint = None if store is None else store.get_checkpoint(task.id)
    return trace(result, provider, gateway, events, tmp_path, checkpoint)


@pytest.mark.parametrize("scenario", ["ordinary", "layered_harness"])
def test_frozen_runtime_trace(tmp_path, monkeypatch, scenario):
    observed = capture_runtime_trace(tmp_path, monkeypatch, scenario)
    expected = json.loads((FIXTURES / f"{scenario}.json").read_text(encoding="utf-8"))
    assert_compatible_trace(observed, expected, scenario)


def assert_compatible_trace(observed, expected, scenario):
    """Compare the original oracle at its public boundaries, including the full wire input."""
    assert observed["requests"] == expected["requests"]
    receipts = expected["results"]
    if scenario == "input_supersede":
        receipts = [dict(receipts[0], recovery_source="not_executed")]
    assert observed["results"] == receipts
    task = {**expected["task"], "report": expected["task"]["report"].copy()}
    report = observed["task"]["report"].copy()
    report.pop("context_diagnostics", None)
    if scenario == "input_supersede":
        task["report"].update(failed_tool_calls=0, working_memory_updates=0)
    assert {**observed["task"], "report": report} == task

    events = observed["events"]
    attempts = [e["data"]["attempt_id"] for e in events if e["type"] == "provider.attempt.started"]
    assert len(attempts) == len(set(attempts)) == len(observed["requests"])
    assert [
        e["data"]["attempt_id"] for e in events if e["type"] == "provider.request.completed"
    ] == attempts
    assert sum(e["type"] == "provider.timeout_budget" for e in events) == len(attempts)
    kinds = [e["type"] for e in events if e["type"] != "provider.timeout_budget"]
    baseline = [e["type"] for e in expected["events"]]
    assert Counter(kinds) == Counter(baseline)
    # Memory notifications may be emitted on the other side of a step commit.
    assert [k for k in kinds if not k.startswith(("memory.", "episode."))] == [
        k for k in baseline if not k.startswith(("memory.", "episode."))
    ]
    checkpoint = observed["checkpoint"]
    previous = expected["checkpoint"]
    if previous is None:
        assert checkpoint is None
    else:
        assert checkpoint["event_sequence"] >= previous["event_sequence"]
        assert checkpoint["accounted_provider_attempt_ids"] == attempts
        assert checkpoint == {
            **previous,
            "event_sequence": checkpoint["event_sequence"],
            "accounted_provider_attempt_ids": attempts,
            "tool_history": receipts,
        }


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
    audit = observed["boundary"]["audit"]
    assert audit == expected["boundary"]["audit"]
    assert observed["boundary"]["external_file"] == expected["boundary"]["external_file"]
    assert observed["boundary"]["approvals"] == expected["boundary"]["approvals"]
    assert sum(row["kind"] == "external_action_completed" for row in audit) == (
        0 if scenario in {"input_supersede", "bounded_review"} else 1
    )
    states = observed["boundary"]["states"]
    steps = observed["boundary"]["steps"]
    if scenario == "transaction_before":
        # The baseline stopped for manual recovery. ES-02 pairs the lost receipt
        # and lets the model continue while retaining the original physical uncertainty.
        assert observed["requests"][:1] == expected["requests"]
        assert len(observed["requests"]) == 2 and len(observed["results"]) == 1
        (receipt,) = observed["results"]
        assert receipt["call_id"] == "write" and not receipt["success"]
        assert receipt["recovery_source"] == "interrupted_unknown"
        assert "may already have taken effect" in receipt["output"]
        first, resumed = observed["requests"]
        assert resumed["tools"] == first["tools"] and resumed["messages"][:-2] == first["messages"]
        declaration, reply = resumed["messages"][-2:]
        assert [call["id"] for call in declaration["tool_calls"]] == ["write"]
        assert reply["tool_call_id"] == "write" and reply["content"] == receipt["output"]
        assert [state["effects"][0]["status"] for state in states] == ["executing", "unknown"]
        assert [s["requests"] for s in states] == [1, 2]
        assert [s["status"] for s in steps] == ["completed", "completed"]
        assert (
            observed["task"]["status"] == "completed" and observed["task"]["result"] == "Finished."
        )
    else:
        assert_compatible_trace(observed, expected, scenario)
        for old, new in zip(expected["boundary"]["states"], states, strict=True):
            assert new["requests"] == old["requests"]
            assert new["task"]["runtime_condition"] == old["task"]["runtime_condition"]
            assert [
                (e["provider_call_id"], e["status"], e["batch_position"]) for e in new["effects"]
            ] == [(e["provider_call_id"], e["status"], e["batch_position"]) for e in old["effects"]]
        for old, new in zip(expected["boundary"]["steps"], steps, strict=True):
            effects = [e for e in states[-1]["effects"] if e["step_id"] == new["id"]]
            assert new["effect_ids"] == [e["id"] for e in effects]
            receipts = old["tool_results"]
            if scenario == "input_supersede" and receipts:
                receipts = [dict(receipts[0], recovery_source="not_executed")]
            assert new == {
                **old,
                "id": new["id"],
                "effect_ids": new["effect_ids"],
                "tool_results": receipts,
            }
