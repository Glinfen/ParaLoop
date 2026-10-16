"""Memory and reporting boundaries can be used without constructing Runtime."""

from patchloop.context.runtime_contracts import ContextExecutionFacts
from patchloop.domain import Task, TaskExecutionConfig, ToolCall, ToolResult
from patchloop.execution.memory_runtime import RuntimeMemoryAdapter
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.reporting import ReportInputs, build_report, empty_cache_usage
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.execution.tool_recovery import ToolRecoveryStateV1


def test_memory_snapshot_is_detached_and_second_task_resets():
    memory = RuntimeMemoryAdapter(store=None, lease_guard=lambda: None, events=RuntimeEvents(None))
    task = Task(id="first", goal="inspect", repository=".")
    memory.initialize(task)
    memory.ingest_initial(task)
    first = memory.snapshot()
    assert first.manager is not None
    first.manager.cursor.processed_event_ids.clear()
    assert memory.snapshot().manager.cursor.processed_event_ids

    layered = Task(
        id="second",
        goal="inspect",
        repository=".",
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    memory.initialize(layered)
    assert memory.snapshot().manager is None
    assert not memory.has_read_call(ToolCall(name="read_file", arguments={"path": "a.py"}))
    assert memory.snapshot().memory_retrievals == 0


def test_report_projects_unknown_verification_without_mutating_facts():
    memory = RuntimeMemoryAdapter(store=None, lease_guard=lambda: None, events=RuntimeEvents(None))
    facts = ContextExecutionFacts(
        plan=None,
        restored_call_ids=set(),
        workspace=None,
        requires_replan=False,
        changed_paths=[],
        tool_results=[
            ToolResult(call_id="probe", tool_name="run_tests", success=True, output="no exit code")
        ],
    )
    counters = dict.fromkeys(
        [
            "context_windows",
            "context_compactions",
            "context_reductions",
            "max_context_tokens_used",
            "truncated_tool_outputs",
            "diagnostic_presentation_tokens",
        ],
        0,
    )
    inputs = ReportInputs(
        summary="done",
        facts=facts,
        diff="",
        replan_count=0,
        verification={"status": "unknown"},
        memory=memory.snapshot(),
        accounting=ModelAccountingState(),
        context_counters=counters,
        cache_usage=empty_cache_usage(),
        recovery=ToolRecoveryStateV1(),
        recovery_enabled=False,
    )
    before = facts.model_dump()
    first = build_report(inputs)
    second = build_report(inputs)
    assert not first.validations[0].passed
    assert first.verification_summary == {"status": "unknown"}
    assert first.model_dump(exclude={"generated_at"}) == second.model_dump(exclude={"generated_at"})
    assert facts.model_dump() == before
    assert not any(counters.values())
