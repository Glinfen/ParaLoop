from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from patchloop.context import ContextEngine
from patchloop.domain import (
    ErrorKind,
    Task,
    TaskBudget,
    TaskExecutionConfig,
    TaskRuntimeCondition,
    ToolCall,
)
from patchloop.evaluation.evidence import summarize_failure_evidence, write_failure_evidence
from patchloop.events import Event, EventLogger
from patchloop.prompt_cache.coordinator import (
    AppendOnlyOptimizationPolicy,
    PrefixBudget,
    decide_append_only_compression,
    observe_append_only_rebase,
)
from patchloop.prompt_cache.publication import MemoryDeltaPublisher, MemoryDeltaTooLarge
from patchloop.providers import FakeProvider, ModelMessage
from patchloop.runtime import AgentRuntime
from patchloop.tools import ReadFileTool, SearchCodeTool, SearchTextTool, ToolContext, ToolGateway
from patchloop.tools.readonly import SearchTextInput

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/failure_evidence"


def snapshot_fixture():
    fixture = json.loads((FIXTURES / "smoke_snapshot.json").read_text(encoding="utf-8"))
    state = (
        MemoryDeltaPublisher()
        .preview(
            "fixture",
            fixture["current_payload"],
            invalidated_values=fixture["invalidated_values"],
            max_message_tokens=100_000,
        )
        .next_state
    )
    return fixture, state


def budget(**changes):
    values = dict(
        input_limit=24000,
        ordinary_limit=23362,
        soft_limit=22000,
        memory_message_limit=2048,
        summary_limit=2048,
    )
    values.update(changes)
    return PrefixBudget(**values)


def observe(state=None, **changes):
    return observe_append_only_rebase(
        root_messages=[ModelMessage(role="system", content="fixed")],
        unsent_suffix_messages=[],
        publication_state=state,
        tools=[],
        budget=budget(**changes),
        candidate_input_tokens=24003,
    )


def test_saved_checkpoint_fixture_reproduces_independent_snapshot_limit():
    fixture, state = snapshot_fixture()
    before = state.model_dump_json()
    observation = observe(state)
    assert observation.snapshot_tokens == fixture["expected"]["snapshot_tokens"] == 2081
    assert observation.constraints == ["memory_snapshot_limit_exceeded"]
    assert observation.mandatory_rebase_tokens + 2048 < 23362
    assert observation.mandatory_rebase_tokens == (
        observation.root_tokens
        + observation.unsent_suffix_tokens
        + observation.tool_tokens
        + observation.snapshot_tokens
        + observation.retained_tail_tokens
        + observation.summary_wrapper_tokens
    )
    with pytest.raises(MemoryDeltaTooLarge, match="2081 tokens"):
        MemoryDeltaPublisher(state).rebase_snapshot("r" * 128, max_message_tokens=2048)
    assert state.model_dump_json() == before
    assert fixture["provenance"]["checkpoint_step"] == 24


def test_snapshot_estimate_uses_identical_serialization_when_limit_fits():
    _, state = snapshot_fixture()
    observation = observe(state, memory_message_limit=4096)
    update = MemoryDeltaPublisher(state).rebase_snapshot("r" * 128, max_message_tokens=4096)
    assert observation.snapshot_tokens == ContextEngine.estimate_messages(update.messages)
    assert observation.constraints == []


@pytest.mark.parametrize(
    "ordinary,expected",
    [
        (100, "mandatory_context_limit_exceeded"),
        (1000, "summary_reserve_insufficient"),
        (23362, None),
    ],
)
def test_budget_constraints_are_distinguished(ordinary, expected):
    result = observe(ordinary_limit=ordinary)
    assert result.constraints == ([] if expected is None else [expected])


def test_compatibility_scheduler_sentinel_is_not_a_measurement():
    _, state = snapshot_fixture()
    observation = observe(state)
    decision = decide_append_only_compression(
        policy=AppendOnlyOptimizationPolicy.for_version("balanced_v1"),
        budget=budget(),
        candidate_input_tokens=24003,
        mandatory_rebase_tokens=23362,
        step=24,
        last_compression_attempt_step=None,
        has_submitted_source=True,
    )
    assert decision.action == "pause"
    assert decision.reason == "insufficient_rebase_headroom"
    assert decision.mandatory_rebase_tokens != observation.mandatory_rebase_tokens


def test_cumulative_budget_records_accounted_usage_without_model_calls(tmp_path):
    trace = EventLogger(tmp_path / "trace.jsonl")
    provider = FakeProvider([])
    runtime = AgentRuntime(provider, ToolGateway(ToolContext(tmp_path), []), trace)
    task = Task(
        goal="fixture", repository=str(tmp_path), budget=TaskBudget(max_input_tokens=500000)
    )
    accounting = runtime.model_accounting
    accounting.input_tokens = 509829
    runtime._assembly.model_calls.restore(accounting)
    # Exercise the real phase's budget boundary without dispatching a request.
    phase = runtime._assembly.create_loop(engine=None)._model
    assert phase._model_budget_error(task) == "input token budget exceeded (500000)"
    event = trace.read()[0]
    assert event.type == "budget.exceeded"
    assert event.data["consumed"] == 509829
    assert event.data["overage"] == 9829
    assert event.data["check_phase"] == "after_model_usage_accounting"
    assert not provider.requests


def search_gateway(tmp_path):
    (tmp_path / "sample.py").write_text("def sample():\n    return 1\n", encoding="utf-8")
    trace = EventLogger(tmp_path / ".patchloop/trace.jsonl")
    gateway = ToolGateway(ToolContext(tmp_path), [SearchCodeTool(), ReadFileTool()], trace)
    return gateway, trace


def search(gateway, call_id):
    return gateway.execute(
        "fixture",
        ToolCall(
            id=call_id,
            name="search_code",
            arguments={"query": "sample"},
        ),
    )


def test_search_observes_cold_warm_and_stale_without_changing_output(tmp_path):
    gateway, trace = search_gateway(tmp_path)
    first = search(gateway, "first")
    assert first.success
    assert isinstance(json.loads(first.output), list)
    observation = trace.read()[-1].data["diagnostics"]["repository_search"]
    assert observation["index_action"] == "built"
    assert observation["index_reason"] == "missing"
    assert all(observation[key] >= 0 for key in ("build_ms", "search_ms", "load_and_validate_ms"))
    index_path = tmp_path / ".patchloop/repository-index.json"
    assert index_path.is_file()
    assert search(gateway, "second").success
    assert trace.read()[-1].data["diagnostics"]["repository_search"]["index_action"] == "reused"
    (tmp_path / "sample.py").write_text("def sample():\n    return 2\n", encoding="utf-8")
    assert search(gateway, "third").success
    assert trace.read()[-1].data["diagnostics"]["repository_search"]["index_reason"] == "stale"
    result = gateway.execute("fixture", ToolCall(name="read_file", arguments={"path": "../bad"}))
    assert not result.success
    assert trace.read()[-1].data["diagnostics"] == {}
    assert gateway.context.diagnostics == {}


def test_unchanged_repository_reuses_new_index(tmp_path):
    gateway, trace = search_gateway(tmp_path)
    assert search(gateway, "first").success
    assert search(gateway, "second").success
    assert trace.read()[-1].data["diagnostics"]["repository_search"]["index_action"] == "reused"


def test_interrupted_index_cache_write_keeps_search_usable(tmp_path, monkeypatch):
    gateway, trace = search_gateway(tmp_path)

    def interrupted_replace(_source, _destination):
        raise OSError("simulated cache replace failure")

    monkeypatch.setattr("patchloop.intelligence.models.os.replace", interrupted_replace)
    result = search(gateway, "first")
    assert result.success
    assert "sample.py" in result.output
    cache = tmp_path / ".patchloop/repository-index.json"
    assert not cache.exists()
    assert not list(cache.parent.glob("*.tmp"))
    diagnostics = trace.read()[-1].data["diagnostics"]["repository_search"]
    assert diagnostics["cache_write_error"] == "OSError"


def test_same_size_same_mtime_change_invalidates_search_index(tmp_path):
    gateway, trace = search_gateway(tmp_path)
    assert search(gateway, "first").success
    source = tmp_path / "sample.py"
    stat = source.stat()
    source.write_text("def sample():\n    return 2\n", encoding="utf-8")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert search(gateway, "second").success
    diagnostics = trace.read()[-1].data["diagnostics"]["repository_search"]
    assert diagnostics["index_reason"] == "stale"
    assert diagnostics["index_action"] == "built"


def test_corrupt_search_cache_rebuilds_from_current_source(tmp_path):
    gateway, trace = search_gateway(tmp_path)
    assert search(gateway, "first").success
    cache = tmp_path / ".patchloop/repository-index.json"
    cache.write_text("{corrupt", encoding="utf-8")
    # A new tool instance exercises persisted cache loading; a warm instance
    # safely retains its content-validated in-memory snapshot.
    gateway, trace = search_gateway(tmp_path)
    assert search(gateway, "second").success
    diagnostics = trace.read()[-1].data["diagnostics"]["repository_search"]
    assert diagnostics["index_reason"] == "unreadable"
    assert diagnostics["index_action"] == "built"


def test_search_cache_add_delete_rename_parse_repair_and_restore(tmp_path):
    gateway, trace = search_gateway(tmp_path)
    original = tmp_path / "sample.py"
    assert search(gateway, "base").success

    added = tmp_path / "added.py"
    added.write_text("def added_feature():\n    return 1\n", encoding="utf-8")
    result = gateway.execute(
        "fixture", ToolCall(id="added", name="search_code", arguments={"query": "added_feature"})
    )
    assert result.success and any(hit["path"] == "added.py" for hit in json.loads(result.output))
    assert trace.read()[-1].data["diagnostics"]["repository_search"]["index_reason"] == "stale"

    renamed = tmp_path / "renamed.py"
    added.rename(renamed)
    result = gateway.execute(
        "fixture", ToolCall(id="renamed", name="search_code", arguments={"query": "added_feature"})
    )
    assert result.success
    paths = {hit["path"] for hit in json.loads(result.output)}
    assert "renamed.py" in paths and "added.py" not in paths

    renamed.write_text("def broken(:\n", encoding="utf-8")
    assert search(gateway, "broken").success
    cache = tmp_path / ".patchloop/repository-index.json"
    broken = next(
        item for item in json.loads(cache.read_text())["files"] if item["path"] == "renamed.py"
    )
    assert broken["parse_error"]
    renamed.write_text("def repaired():\n    return 2\n", encoding="utf-8")
    result = gateway.execute(
        "fixture", ToolCall(id="repaired", name="search_code", arguments={"query": "repaired"})
    )
    assert result.success and any(hit["path"] == "renamed.py" for hit in json.loads(result.output))
    repaired = next(
        item for item in json.loads(cache.read_text())["files"] if item["path"] == "renamed.py"
    )
    assert repaired["parse_error"] is None

    renamed.unlink()
    assert search(gateway, "deleted").success
    assert "renamed.py" not in {item["path"] for item in json.loads(cache.read_text())["files"]}
    original.write_text("def sample():\n    return 2\n", encoding="utf-8")
    assert search(gateway, "modified").success
    original.write_text("def sample():\n    return 1\n", encoding="utf-8")
    assert search(gateway, "restored").success
    assert trace.read()[-1].data["diagnostics"]["repository_search"]["index_reason"] == "stale"


def test_search_cache_rejects_other_workspace_with_same_relative_paths(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "sample.py").write_text("def sample():\n    return 1\n", encoding="utf-8")
    (second / "sample.py").write_text("def sample():\n    return 2\n", encoding="utf-8")
    first_gateway, _ = search_gateway(first)
    assert search(first_gateway, "first").success
    first_cache = first / ".patchloop/repository-index.json"
    second_cache = second / ".patchloop/repository-index.json"
    second_cache.parent.mkdir()
    second_cache.write_bytes(first_cache.read_bytes())
    second_gateway, trace = search_gateway(second)
    assert search(second_gateway, "second").success
    diagnostics = trace.read()[-1].data["diagnostics"]["repository_search"]
    assert diagnostics["index_reason"] == "stale"
    assert diagnostics["index_action"] == "built"


def test_empty_path_has_a_consistent_contract(tmp_path):
    request = SearchTextInput(path="", query="sample")
    context = ToolContext(tmp_path)
    context.tool_contract_version = "recovery_v1"
    gateway = ToolGateway(context, [SearchTextTool()])
    result = gateway.execute(
        "fixture",
        ToolCall(
            name="search_text",
            arguments=request.model_dump(mode="json"),
        ),
    )
    assert result.error_kind is ErrorKind.INVALID_ARGUMENTS
    assert result.failure is not None and result.failure.code == "empty_path"


def test_legacy_empty_path_preserves_old_classification(tmp_path):
    gateway = ToolGateway(ToolContext(tmp_path), [SearchTextTool()])
    result = gateway.execute(
        "fixture",
        ToolCall(
            name="search_text",
            arguments={"path": "", "query": "sample"},
        ),
    )
    assert result.error_kind is ErrorKind.PERMISSION_DENIED
    assert result.failure is None


def completed_event(task, call_id, name="search_text", success=False, arguments=None):
    return Event(
        type="tool.completed",
        task_id=task.id,
        data={
            "call": {"id": call_id, "name": name, "arguments": arguments or {"path": ""}},
            "result": {
                "success": success,
                "error_kind": None if success else "permission_denied",
                "duration_ms": 12.5,
            },
        },
    )


def test_report_preserves_unknowns_deduplicates_and_does_not_claim_verification(tmp_path):
    task = Task(goal="fixture", repository=str(tmp_path))
    first = completed_event(task, "one")
    replay = first.model_copy(update={"id": "replayed"})
    legacy = Event(
        type="cache.compression.decision",
        task_id=task.id,
        data={
            "action": "pause",
            "reason": "insufficient_rebase_headroom",
            "mandatory_rebase_tokens": 23362,
        },
    )
    report = summarize_failure_evidence(
        task,
        [
            first,
            replay,
            completed_event(task, "two"),
            completed_event(task, "three", "search_code", True),
            completed_event(task, "four", "run_tests", True),
            legacy,
        ],
    )
    assert report["tool_calls"]["unique_calls"] == 4
    assert report["tool_calls"]["repeated_identical_failed_calls"] == 1
    assert report["context_decisions"][0]["observation"] is None
    assert report["retrieval"]["builds"] is None
    assert report["retrieval"]["unobserved_calls"] == 1
    assert report["verification_calls"][0]["assertion_status"] == "not_classified"
    assert all(value["enabled"] is None for value in report["future_features"].values())
    assert report["status_bar_tokens"] is None


def test_layered_report_records_implemented_features_without_inventing_cost(tmp_path):
    task = Task(
        goal="fixture",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    report = summarize_failure_evidence(
        task,
        [
            Event(
                type="context.layered_built",
                task_id=task.id,
                data={"token_bill": {"execution_state": 210, "environment": 30}},
            ),
            Event(
                type="context.presentation",
                task_id=task.id,
                data={
                    "call_id": "read-1",
                    "feature_extra_tokens": {
                        "message_timestamps": 12,
                        "tool_call_counter": 8,
                        "detailed_errors": 0,
                    },
                },
            ),
            completed_event(task, "read-1", "read_history", True),
        ],
    )
    assert report["status_bar_tokens"] == 210
    assert report["history_readback_calls"] == 1
    assert report["future_features"]["message_timestamps"]["input_tokens"] == 12
    assert report["future_features"]["execution_environment"]["availability"] == "implemented"
    assert report["future_features"]["todo_reminders"]["input_tokens"] is None


def test_report_rejects_mixed_tasks(tmp_path):
    task = Task(goal="fixture", repository=str(tmp_path))
    with pytest.raises(ValueError, match="another task"):
        summarize_failure_evidence(task, [Event(type="context.built", task_id="other")])


def test_preview_overflow_is_reported_without_assuming_terminal_failure(tmp_path):
    task = Task(goal="fixture", repository=str(tmp_path))
    event = Event(
        type="cache.memory_publication.overflow",
        task_id=task.id,
        data={
            "memory_message_limit": 2048,
            "candidate_input": {"projection": "large candidate"},
        },
    )
    report = summarize_failure_evidence(task, [event])
    assert report["publication_overflows"][0]["candidate_capture_available"] is True
    assert report["publication_overflows"][0]["event_id"] == event.id
    assert report["terminal_reason"] == "not_classified"


def test_resumed_task_does_not_reuse_an_old_stop_reason(tmp_path):
    task = Task(
        goal="fixture", repository=str(tmp_path), runtime_condition=TaskRuntimeCondition.PAUSED
    )
    old_budget = Event(type="budget.exceeded", task_id=task.id, data={"resource": "input_tokens"})
    old_pause = Event(type="cache.compression.decision", task_id=task.id, data={"action": "pause"})
    resumed = Event(type="task.resumed", task_id=task.id)
    report = summarize_failure_evidence(task, [old_budget, old_pause, resumed])
    assert report["terminal_reason"] == "not_classified"
    assert len(report["budget_events"]) == 1
    assert len(report["context_decisions"]) == 1


def test_new_pause_has_specific_evidence_and_old_pause_stays_unattributed(tmp_path):
    task = Task(
        goal="fixture", repository=str(tmp_path), runtime_condition=TaskRuntimeCondition.PAUSED
    )
    legacy = Event(
        type="cache.compression.decision",
        task_id=task.id,
        data={
            "action": "pause",
            "reason": "insufficient_rebase_headroom",
            "mandatory_rebase_tokens": 23362,
        },
    )
    assert summarize_failure_evidence(task, [legacy])["terminal_reason"] == (
        "unattributed_context_budget"
    )
    _, state = snapshot_fixture()
    observed = legacy.model_copy(
        update={
            "data": {
                **legacy.data,
                "rebase_observation": observe(state).model_dump(mode="json"),
            }
        }
    )
    assert summarize_failure_evidence(task, [observed])["terminal_reason"] == (
        "memory_snapshot_limit_exceeded"
    )


def test_capture_and_report_are_redacted(tmp_path):
    task = Task(goal="fixture", repository=str(tmp_path))
    secret = "sk-" + "x" * 24
    trace = EventLogger(tmp_path / "trace.jsonl")
    trace.emit(
        Event(
            type="cache.compression.decision",
            task_id=task.id,
            data={
                "candidate_publication": {
                    "current_payload": {"facts": [{"text": secret}]},
                    "invalidated_values": [secret],
                },
            },
        )
    )
    assert secret not in trace.path.read_text(encoding="utf-8")
    event = completed_event(task, "one", "run_command", True, {"command": [secret]})
    assert secret not in json.dumps(summarize_failure_evidence(task, [event]))


def test_offline_writer_cli_source_hashes_and_exclusive_output(tmp_path):
    task = Task(goal="fixture", repository=str(tmp_path))
    task_path = tmp_path / "task.json"
    trace_path = tmp_path / "trace.jsonl"
    output = tmp_path / "evidence.json"
    task_path.write_text(task.model_dump_json(), encoding="utf-8")
    trace_path.write_text(completed_event(task, "one").model_dump_json() + "\n", encoding="utf-8")
    source = (task_path.read_bytes(), trace_path.read_bytes())
    script = Path(__file__).resolve().parents[2] / "benchmarks/report_failure_evidence.py"
    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            "--task",
            str(task_path),
            "--trace",
            str(trace_path),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert len(json.loads(output.read_text())["sources"]["trace_sha256"]) == 64
    with pytest.raises(FileExistsError):
        write_failure_evidence(task_path, trace_path, output)
    assert source == (task_path.read_bytes(), trace_path.read_bytes())
    trace_path.write_text('{"unfinished":', encoding="utf-8")
    with pytest.raises(ValueError):
        write_failure_evidence(task_path, trace_path, tmp_path / "bad.json")
    assert not (tmp_path / "bad.json").exists()
