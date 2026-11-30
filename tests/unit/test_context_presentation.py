import itertools
import json
from datetime import UTC, datetime

import pytest

from patchloop.context.builder import ContextBuilder
from patchloop.context.engine import ContextEngine
from patchloop.context.presentation import project_execution_state, tool_observation_envelope
from patchloop.domain import ContextFeaturesV1, Plan, PlanItem, StepStatus, Task, ToolResult
from patchloop.providers import ModelMessage


@pytest.mark.parametrize("revision,changed", [(8, [{"id": "b", "status": "completed"}]), (7, [])])
def test_compact_todo_receipt_only_shows_changed_item(revision, changed):
    from patchloop.context.tool_batch import bound_tool_batch
    from patchloop.domain import ToolCall
    from patchloop.security import SecretRedactor

    raw = json.dumps(
        {
            "revision": revision,
            "plan_ref": f"plan:{revision}",
            "items": [{"id": "a", "status": "pending"}, {"id": "b", "status": "completed"}],
        }
    )
    result = ToolResult(call_id="todo", tool_name="update_todo_status", success=True, output=raw)
    labels = {"version": 1, "timestamp_label": "12:00", "toolcall_label": "Toolcall #2"}
    messages = bound_tool_batch(
        "task",
        [result],
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_result_presentation="compact_v1",
        calls=[
            ToolCall(
                id="todo",
                name="update_todo_status",
                arguments={"item_id": "b", "expected_revision": 7},
            )
        ],
        presentations=[
            ModelMessage(
                role="tool", content=json.dumps({
                    "metadata": {**labels, "environment": "verbose"}, "source_tool_call": 7
                })
            )
        ],
    )
    payload = json.loads(messages[0].content)
    assert payload["items"] == changed
    assert payload["revision"] == revision
    assert payload["plan_ref"] == f"plan:{revision}"
    assert payload["metadata"] == labels
    assert payload["source_tool_call"] == 7
    assert payload["output"] is None
    assert result.output == raw


def test_compact_command_projection_preserves_archive_and_short_envelope():
    from patchloop.context.tool_batch import bound_tool_batch
    from patchloop.security import SecretRedactor

    raw = json.dumps(
        {
            "command": ["python", "repro.py"],
            "exit_code": 0,
            "termination": "exited",
            "output": "observed\n",
            "metadata": {"environment": "environment " * 1000},
            "validation": {"details": "verbose " * 1000},
        }
    )
    result = ToolResult(call_id="c", tool_name="run_command", success=True, output=raw)
    messages = bound_tool_batch(
        "task",
        [result],
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_output_policy="bounded_evidence_v2",
        tool_result_presentation="compact_v1",
        recoverable_calls={"c"},
    )
    payload = json.loads(messages[0].content)
    assert payload["output"] == "observed\n"
    assert payload["history_ref"].startswith("history:")
    assert "metadata" not in payload and "validation" not in payload
    assert result.output == raw
    assert ContextEngine.estimate_message(messages[0]) < 500


@pytest.mark.parametrize("long_output", [False, True], ids=["short", "long"])
def test_head_tail_batch_preserves_each_stream_under_shared_budget(long_output):
    from patchloop.context.tool_batch import bound_tool_batch, rebound_tool_batch
    from patchloop.security import SecretRedactor

    streams = {
        "stdout": "OUT_START\n" + ("[stderr]\n" * 600 if long_output else "") + "OUT_END",
        "stderr": "ERR_START\n" + ("detail\n" * 800 if long_output else "") + "ERR_END",
    }
    results = [
        ToolResult(
            call_id=str(index),
            tool_name="run_command",
            success=True,
            output=json.dumps(
                {
                    "output": streams,
                    "output_presentation": "head_tail_v1",
                    "exit_code": 0,
                    "display_omitted": False,
                    "history_capture_incomplete": False,
                    "history_missing_bytes": 0,
                }
            ),
        )
        for index in range(3)
    ]
    originals = [result.model_dump_json() for result in results]
    messages = bound_tool_batch(
        "task",
        results,
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_output_policy="bounded_evidence_v2",
        tool_result_presentation="compact_v1",
    )

    def fits(items):
        return sum(len(item.content) for item in items) <= 3600

    reduced = rebound_tool_batch(messages, per_tool_chars=8000, fits=fits)
    assert fits(reduced)
    assert reduced == rebound_tool_batch(reduced, per_tool_chars=8000, fits=fits)
    minimum = rebound_tool_batch(messages, per_tool_chars=8000, fits=lambda _: False)
    assert all(json.loads(message.content)["display_omitted"] for message in minimum)
    for batch in (messages, reduced):
        assert ContextEngine.estimate_messages(batch) <= 4000
        for message in batch:
            shown = json.loads(message.content)
            assert shown["output"]["stdout"].startswith("OUT_START")
            assert shown["output"]["stdout"].endswith("OUT_END")
            assert shown["output"]["stderr"].startswith("ERR_START")
            assert shown["output"]["stderr"].endswith("ERR_END")
            assert shown["display_omitted"] is long_output
            assert shown["history_capture_incomplete"] is False
            assert shown["history_missing_bytes"] == 0
            if not long_output:
                assert shown["output"] == streams and not shown["output_truncated"]
    assert [result.model_dump_json() for result in results] == originals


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
        assert envelope["source_tool_call"] == 3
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
    result.validation = command_fact(
        result,
        {
            "effective_command": ["python", "-m", "pytest"],
            "termination": "exited",
            "exit_code": 0,
        },
    )
    facts = project_execution_facts(task, tool_results=[result])
    assert facts.verification.freshness == "no_observed_changes"
    # Preserve the original snapshot representation for pending checkpoints.
    assert facts.verification.evidence_refs == ["tool-result:check"]
    displayed = project_execution_state(task, tool_results=[result], restored_call_ids={"check"})
    assert displayed.verification.freshness == "unknown"
    assert displayed.verification.evidence_refs == []
    assert "bounded_output" in displayed.verification.limitation
    changed = [
        result,
        ToolResult(
            call_id="write",
            tool_name="write_file",
            success=True,
            output="done",
        ),
    ]
    assert project_execution_facts(task, tool_results=changed) != facts
    assert (
        project_execution_state(
            task,
            tool_results=changed,
            restored_call_ids={"check"},
        ).verification.freshness
        == "needs_recheck"
    )
