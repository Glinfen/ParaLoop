import itertools
import json
from datetime import UTC, datetime

from patchloop.context.builder import ContextBuilder
from patchloop.context.engine import ContextEngine
from patchloop.context.presentation import project_execution_state, tool_observation_envelope
from patchloop.domain import ContextFeaturesV1, Plan, PlanItem, StepStatus, Task, ToolResult
from patchloop.providers import ModelMessage


def test_all_feature_combinations_are_serializable_and_bounded() -> None:
    task = Task(goal="Inspect", repository="repo")
    result = ToolResult(
        call_id="call", tool_name="read_file", success=False, output="failure " * 2_000
    )
    fields = list(ContextFeaturesV1.model_fields)
    for values in itertools.product([False, True], repeat=5):
        features = ContextFeaturesV1.model_validate(dict(zip(fields, values, strict=True)))
        restored = ContextFeaturesV1.model_validate_json(features.model_dump_json())
        assert restored == features
        rendered = tool_observation_envelope(
            task,
            result,
            compacted_output=result.output,
            features=features,
            ordinal=3,
            event_time=datetime(2026, 9, 27, tzinfo=UTC),
        )
        envelope = json.loads(rendered)
        assert "history_ref" in envelope
        assert ("timestamp_label" in envelope["metadata"]) is features.message_timestamps
        assert ("toolcall_label" in envelope["metadata"]) is features.tool_call_counter
        assert ContextEngine.estimate_message(ModelMessage(role="tool", content=rendered)) < 700
        context = ContextBuilder(ordinary_limit=2_400).build(
            epoch_id="feature-matrix",
            messages=[
                ModelMessage(role="system", content="Protocol."),
                ModelMessage(role="user", content=task.goal),
            ],
            tools=[],
            state=project_execution_state(task, include_todos=features.todo_reminders),
            environment=(
                {"backend": "local", "availability": "partial"}
                if features.execution_environment
                else None
            ),
        )
        assert context.decision.action == "continue"
        assert context.decision.candidate_input_tokens <= 2_400


def test_completed_todo_does_not_claim_verified_assertions() -> None:
    task = Task(
        goal="Fix a bug",
        repository="repo",
        plan=Plan(items=[PlanItem(description="Run tests", status=StepStatus.COMPLETED)]),
    )
    state = project_execution_state(task)
    assert state.verification.status == "not_run"
    assert state.verification.assertion_status == "not_classified"


def test_workspace_write_after_test_marks_verification_for_recheck() -> None:
    task = Task(goal="Fix a bug", repository="repo")
    observations = [
        ToolResult(call_id="test", tool_name="run_tests", success=True, output="{}"),
        ToolResult(call_id="write", tool_name="apply_patch", success=True, output="done"),
    ]
    state = project_execution_state(task, tool_results=observations)
    assert state.verification.status == "not_run"
    assert state.verification.freshness == "unknown"
    assert state.verification.assertion_status == "not_classified"


def test_detailed_error_keeps_cause_and_bounds_large_arguments() -> None:
    task = Task(goal="Inspect", repository="repo")
    result = ToolResult(
        call_id="bad-call", tool_name="read_file", success=False, output="File not found"
    )
    rendered = tool_observation_envelope(
        task,
        result,
        compacted_output=result.output,
        features=ContextFeaturesV1(detailed_errors=True),
        ordinal=1,
        event_time=datetime(2026, 9, 27, tzinfo=UTC),
        diagnostic_arguments={"path": "x" * 10_000},
    )
    diagnostic = json.loads(rendered)["result"]["diagnostic"]
    assert diagnostic["message"] == "File not found"
    assert diagnostic["arguments"] == {}


def test_verification_identity_is_stable_across_recovery_and_archive_availability():
    from patchloop.context.presentation import project_execution_facts
    from patchloop.verification import command_fact

    task = Task(goal="Check", repository="repo")
    result = ToolResult(call_id="check", tool_name="run_tests", success=True, output="ok")
    result.validation = command_fact(result, {
        "effective_command": ["python", "-m", "pytest"],
        "termination": "exited", "exit_code": 0,
    })
    facts = project_execution_facts(task, tool_results=[result])
    assert facts.verification.freshness == "no_observed_changes"
    # Preserve the original snapshot representation for pending checkpoints.
    assert facts.verification.evidence_refs == ["tool-result:check"]
    displayed = project_execution_state(task, tool_results=[result], restored_call_ids={"check"})
    assert displayed.verification.freshness == "unknown"
    assert displayed.verification.evidence_refs == []
    assert "bounded_output" in displayed.verification.limitation
    changed = [result, ToolResult(
        call_id="write", tool_name="write_file", success=True, output="done",
    )]
    assert project_execution_facts(task, tool_results=changed) != facts
    assert project_execution_state(
        task, tool_results=changed, restored_call_ids={"check"},
    ).verification.freshness == "needs_recheck"
