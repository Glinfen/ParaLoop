"""Deterministic verification, durable recovery, and two scopes sharing a fixture."""

import json

import pytest

import patchloop.persistence.history as history
from patchloop.context.history import history_id
from patchloop.domain import (
    ContextFeaturesV1,
    PromptCacheLayout,
    Task,
    TaskExecutionConfig,
    ToolCall,
)
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.sandbox import LocalProcessSandbox, SandboxResult
from patchloop.tools import (
    PermissionLevel,
    ReplaceTextTool,
    RunCommandTool,
    RunTestsTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    WriteFileTool,
)
from tests.support.runtime_hooks import intercept_model_calls


class CountingSandbox:
    name = "fake"

    def __init__(self):
        self.calls = 0

    def execute(self, *args, **kwargs):
        self.calls += 1
        return SandboxResult(exit_code=0, output="", backend="fake")


def setup_runtime(tmp_path, responses, mode="harness_v1", sandbox=None):
    repository = tmp_path / "repo"
    repository.mkdir(exist_ok=True)
    store = SQLiteStore(tmp_path / "state.db")
    trace = EventLogger(tmp_path / "trace.jsonl")
    gateway = ToolGateway(
        ToolContext(repository, sandbox or CountingSandbox()),
        [RunTestsTool(), RunCommandTool(), WriteFileTool(), ReplaceTextTool()],
        trace,
        ToolPolicy(
            frozenset({PermissionLevel.READ, PermissionLevel.WRITE, PermissionLevel.EXECUTE}),
            require_plan_for_mutations=False,
        ),
    )
    provider = FakeProvider(responses)
    runtime = AgentRuntime(provider, gateway, trace, store)
    task = Task(
        goal="Check the explicit scopes",
        repository=str(repository),
        execution=TaskExecutionConfig(
            prompt_cache_layout=PromptCacheLayout.APPEND_ONLY,
            append_only_optimization=mode,
            context_features=ContextFeaturesV1() if mode == "layered_v1" else None,
        ),
    )
    return runtime, task, provider, store


def response(name, arguments=None, call_id=None):
    call = ToolCall(name=name, arguments=arguments or {})
    if call_id:
        call.id = call_id
    return ModelResponse(tool_calls=[call])


@pytest.mark.parametrize("mode", ["harness_v1", "layered_v1"])
def test_runtime_write_after_test_has_recheck_in_report_and_observation(tmp_path, mode):
    runtime, task, provider, _store = setup_runtime(
        tmp_path,
        [
            response("run_tests"),
            response("write_file", {"path": "value.py", "content": "VALUE = 2\n"}),
            ModelResponse(content="Done"),
        ],
        mode,
    )
    (runtime.gateway.context.repository / "value.py").write_text("VALUE = 1\n")
    finished = runtime.run(task)
    assert finished.report.verification_summary["freshness"] == "needs_recheck"
    assert finished.report.validations[0].command_outcome == "succeeded"
    assert finished.report.verification_summary["task_correctness"] == "not_assessed"
    messages = provider.requests[-1][0]
    visible = [m.content for m in messages if mode == "layered_v1" or m.role == "tool"]
    assert any("needs_recheck" in content for content in visible)


def test_runtime_completed_without_test_or_with_probe_is_not_verified(tmp_path):
    runtime, task, _, _ = setup_runtime(
        tmp_path,
        [
            response("run_tests", {"command": ["pytest", "--version"]}),
            response("run_command", {"command": ["git", "status"]}),
            ModelResponse(content="Done"),
        ],
    )
    finished = runtime.run(task)
    assert finished.report.verification_summary["status"] == "not_run"
    assert all(v.command_kind != "test" for v in finished.report.validations)


def test_committed_command_is_replayed_without_execution_and_becomes_unknown(tmp_path):
    sandbox = CountingSandbox()
    runtime, task, _, store = setup_runtime(
        tmp_path,
        [
            response("run_tests", call_id="check-once"),
            ModelResponse(content="Done"),
        ],
        sandbox=sandbox,
    )
    requests = 0

    def interrupt_before_next_request(execute, policy, request, *args, **kwargs):
        nonlocal requests
        requests += 1
        if requests == 2:
            raise KeyboardInterrupt("after committed result")
        return execute(policy, request, *args, **kwargs)

    intercept_model_calls(runtime, interrupt_before_next_request)
    with pytest.raises(KeyboardInterrupt):
        runtime.run(task)
    saved = store.get_tool_result(task.id, "check-once")
    assert saved.validation.command_outcome == "succeeded"
    checkpoint = store.get_checkpoint(task.id)
    resumed, _, _, _ = setup_runtime(tmp_path, [ModelResponse(content="Done")], sandbox=sandbox)
    finished = resumed.resume(store.get_task(task.id), checkpoint)
    assert sandbox.calls == 1
    assert finished.report.verification_summary["freshness"] == "unknown"
    assert store.get_tool_result(task.id, "check-once") == saved


def test_validation_transaction_rolls_back_and_conflicts_are_not_overwritten(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(
        goal="Check",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
        ),
    )
    store.save_task(task)
    sandbox = CountingSandbox()
    gateway = ToolGateway(
        ToolContext(tmp_path, sandbox),
        [RunTestsTool()],
        policy=ToolPolicy(
            frozenset({PermissionLevel.EXECUTE}),
            require_plan_for_mutations=False,
        ),
    )
    call = ToolCall(name="run_tests")
    result = gateway.execute(task.id, call)
    append = history.append_history_tx

    def fail(*args, **kwargs):
        raise RuntimeError("injected failure")

    monkeypatch.setattr(history, "append_history_tx", fail)
    with pytest.raises(RuntimeError, match="injected"):
        store.commit_tool_result(task.id, call, result)
    assert store.get_tool_result(task.id, call.id) is None
    monkeypatch.setattr(history, "append_history_tx", append)
    stored = store.commit_tool_result(task.id, call, result)
    assert stored.validation == result.validation
    assert store.commit_tool_result(task.id, call, result) == stored
    page = store.read_history(task.id, f"history:{history_id(task.id, f'tool-result:{call.id}')}")
    assert call.id in page.content
    conflicting = result.model_copy(deep=True)
    conflicting.validation.termination = "timeout"
    with pytest.raises(ValueError, match="different content"):
        store.commit_tool_result(task.id, call, conflicting)
    assert sandbox.calls == 1


def test_shared_fixture_partial_success_cannot_become_all_green(tmp_path):
    runtime, task, _, _ = setup_runtime(
        tmp_path,
        [
            response("write_file", {"path": "shared.py", "content": "VALUE = 2\n"}),
            response("run_tests", {"command": ["pytest", "-q", "test_new.py"]}),
            response("run_tests", {"command": ["pytest", "-q", "test_existing.py"]}),
            ModelResponse(content="The new case succeeds but the existing case fails."),
        ],
        sandbox=LocalProcessSandbox(),
    )
    repo = runtime.gateway.context.repository
    (repo / "shared.py").write_text("VALUE = 1\n")
    (repo / "test_new.py").write_text(
        "from shared import VALUE\ndef test_new(): assert VALUE == 2\n"
    )
    (repo / "test_existing.py").write_text(
        "from shared import VALUE\ndef test_old(): assert VALUE == 1\n"
    )
    finished = runtime.run(task)
    observations = finished.report.verification_summary["observations"]
    assert [item["command_outcome"] for item in observations] == ["succeeded", "failed"]
    assert "all_passed" not in json.dumps(finished.report.verification_summary)
    assert "shared.py" in finished.report.changed_files


@pytest.mark.parametrize("quota_exhausted", [False, True])
def test_report_uses_only_readable_archive_references(tmp_path, monkeypatch, quota_exhausted):
    runtime, task, provider, _ = setup_runtime(
        tmp_path,
        [
            response("run_tests"),
            ModelResponse(content="Done"),
        ],
        mode="layered_v1",
    )
    if quota_exhausted:
        append = history.append_history_tx

        def omit_tool_capture(*args, **kwargs):
            if kwargs.get("kind") == "tool_result":
                kwargs.update(content=None, readable=False, capture_incomplete=True)
            return append(*args, **kwargs)

        monkeypatch.setattr(history, "append_history_tx", omit_tool_capture)
    finished = runtime.run(task)
    entry = finished.report.verification_summary["observations"][0]
    assert entry["output_ref"].startswith("tool-result:" if quota_exhausted else "history:")
    assert entry["output_scope"] == (
        "bounded_output" if quota_exhausted else "archived_result_or_capture"
    )

    from patchloop.context.builder import parse_context_block
    from patchloop.tools.history import ReadHistoryInput, ReadHistoryTool

    states = [parse_context_block(m) for m in provider.requests[-1][0]]
    states = [b for b in states if b and b["kind"] == "execution_state"]
    assert states
    verification = states[-1]["payload"]["verification"]
    assert verification["status"] == "observed"
    refs = verification["evidence_refs"]
    if quota_exhausted:
        assert refs == []
        assert "bounded_output" in verification["limitation"]
    else:
        assert refs == [entry["output_ref"]]
        request = ReadHistoryInput(ref=refs[0])
        runtime.gateway._tools["read_history"] = ReadHistoryTool()
        call = ToolCall(name="read_history", arguments=request.model_dump())
        result = runtime.gateway.execute(task.id, call)
        assert result.success, result.output
        page = json.loads(result.output)
        assert entry["call_id"] in page["content"]
        runtime.gateway.context.task_id = "another-task"
        foreign = runtime.gateway.execute("another-task", call.model_copy(update={"id": "foreign"}))
        assert not foreign.success
        assert "does not exist in this task" in foreign.output


@pytest.mark.parametrize("max_steps", [3, 5])
def test_completed_plan_does_not_finish_or_extend_budget(tmp_path, max_steps):
    from patchloop.domain import TaskStatus
    from patchloop.tools import UpdatePlanTool

    runtime, task, provider, _store = setup_runtime(
        tmp_path,
        [
            response("write_file", {"path": "value.py", "content": "VALUE = 2\n"}),
            response("run_tests"),
            ModelResponse(
                content="Premature answer with tools",
                tool_calls=[
                    ToolCall(
                        name="update_plan",
                        arguments={
                            "items": [
                                {
                                    "description": "Fix and test",
                                    "status": "completed",
                                    "evidence": ["pytest"],
                                }
                            ]
                        },
                    )
                ],
            ),
            response("write_file", {"path": "value.py", "content": "VALUE = 3\n"}),
            ModelResponse(content="Changed value.py again; it still needs verification."),
        ],
    )
    runtime.gateway._tools["update_plan"] = UpdatePlanTool()
    (runtime.gateway.context.repository / "value.py").write_text("VALUE = 1\n")
    task.budget = task.budget.model_copy(update={"max_steps": max_steps})
    finished = runtime.run(task)
    completions = [e for e in runtime.event_logger.read() if e.type == "task.completed"]
    if max_steps == 3:
        assert finished.status is not TaskStatus.COMPLETED
        assert not completions
        assert len(provider.requests) == 3
    else:
        assert finished.status is TaskStatus.COMPLETED
        assert finished.result == "Changed value.py again; it still needs verification."
        assert len(completions) == 1
        assert completions[0].data["completion_reason"] == "provider_final"
        assert finished.report.verification_summary["freshness"] == "needs_recheck"
        assert finished.report.verification_summary["coverage"] == "not_assessed"
        assert any("completed" in m.content for m in provider.requests[3][0] if m.role == "tool")


@pytest.mark.parametrize(
    "mode,soft_mid", [("harness_v1", None), ("harness_v1", 128), ("layered_v1", None)]
)
def test_large_batch_then_change_test_plan_and_model_final(tmp_path, mode, soft_mid):
    from patchloop.context.engine import ContextEngine
    from patchloop.domain import TaskStatus
    from patchloop.tools import ReadFileTool, UpdatePlanTool
    from patchloop.tools.history import ReadHistoryTool

    calls = [
        ToolCall(id=f"large-{i}", name="read_file", arguments={"path": f"{i}.txt"})
        for i in range(8)
    ]
    runtime, task, provider, store = setup_runtime(
        tmp_path,
        [
            ModelResponse(tool_calls=calls),
            response("write_file", {"path": "value.py", "content": "VALUE = 2\n"}),
            response("run_tests", call_id="test-archive"),
            response("update_plan", {"items": [{"description": "Done", "status": "completed"}]}),
            ModelResponse(content="Updated value.py; the executed test succeeded."),
        ],
        mode,
    )
    task.execution.tool_contract_version = "recovery_v1"
    task.execution = task.execution.model_copy(update={"harness_summary_mid_units": soft_mid})
    for tool in [ReadFileTool(), ReadHistoryTool(), UpdatePlanTool()]:
        runtime.gateway._tools[tool.name] = tool
    (runtime.gateway.context.repository / "value.py").write_text("VALUE = 1\n")
    for i in range(8):
        (runtime.gateway.context.repository / f"{i}.txt").write_text(
            "complete line " * 20
            + "\n"
            + "".join(f"line {j}: " + "content " * 15 + "\n" for j in range(300))
        )
    finished = runtime.run(task)
    assert finished.status is TaskStatus.COMPLETED, finished.result
    assert len(provider.requests) == 5
    tool_messages = [m for m in provider.requests[1][0] if m.role == "tool"]
    assert [m.tool_call_id for m in tool_messages] == [call.id for call in calls]
    assert ContextEngine.estimate_messages(tool_messages) <= 4000
    for message in tool_messages:
        envelope = json.loads(message.content)
        assert envelope["output_truncated"]
        assert store.read_history(task.id, envelope["history_ref"]).content
    test_entry = next(
        e
        for e in store.list_task_history(task.id)
        if e.call_id == "test-archive" and e.kind == "tool_result"
    )
    archived = json.loads(store.read_history(task.id, test_entry.ref).content)
    assert "capture" in archived
    completions = [e for e in runtime.event_logger.read() if e.type == "task.completed"]
    assert len(completions) == 1
    assert completions[0].data["completion_reason"] == "provider_final"
    assert finished.report.verification_summary["task_correctness"] == "not_assessed"
