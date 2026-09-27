"""Diagnostic rendering preserves structured identity under a tight budget."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.presentation import ToolDiagnosticV1, recovery_tool_observation
from patchloop.domain import (
    AgentStep,
    ArgumentFailureDetails,
    ContextFeaturesV1,
    ErrorKind,
    Plan,
    PlanItem,
    StepStatus,
    Task,
    TaskExecutionConfig,
    ToolCall,
    ToolFailureV1,
    ToolResult,
)
from patchloop.execution.effects import assert_file_preconditions, persist_model_response_batch
from patchloop.providers import ModelResponse
from patchloop.providers.base import ModelMessage
from patchloop.tools import PermissionLevel, ReplaceTextTool, ToolContext, ToolGateway, ToolPolicy
from patchloop.tools.contracts import ToolContractError
from patchloop.tools.write import preview_file_mutation


def failure_result() -> ToolResult:
    failure = ToolFailureV1(
        code="empty_path",
        phase="arguments",
        category="input",
        message="Use '.'",
        field_paths=["path"],
        resource_key="empty-path",
        backend_invoked=False,
        details=ArgumentFailureDetails(issue="empty"),
        diagnostic_ref="history:h-" + "b" * 64,
    )
    return ToolResult(
        call_id="call",
        tool_name="search_text",
        success=False,
        error_kind=ErrorKind.INVALID_ARGUMENTS,
        output=failure.message,
        failure=failure,
    )


def test_rendered_failure_is_valid_json_and_keeps_codes_and_refs(tmp_path: Path) -> None:
    task = Task(id="task", goal="search", repository=str(tmp_path))
    result = failure_result()
    diagnostic = ToolDiagnosticV1(
        type="invalid_arguments",
        message="Use '.'",
        arguments={"query": "a" * 10000},
        stack="trace" * 10000,
        suggestions=["Use '.' for root."],
        history_ref="history:h-" + "a" * 64,
        producer_version="p3-03",
        code="empty_path",
    )
    rendered = recovery_tool_observation(
        task,
        result,
        diagnostic=diagnostic,
        capture_status="recorded",
        features=ContextFeaturesV1(),
        ordinal=1,
        event_time=datetime.now(UTC),
        max_chars=600,
    )
    payload = json.loads(rendered)
    body = payload["result"]["diagnostic"]
    assert body["code"] == "empty_path"
    assert body["diagnostic_ref"] == result.failure.diagnostic_ref  # type: ignore[union-attr]
    assert len(rendered) <= 600
    normalized = ContextEngine(
        max_tokens=1024, max_tool_output_chars=600, recent_steps=2
    ).normalize_new_messages([ModelMessage(role="tool", content=rendered, tool_call_id="call")])[0]
    assert json.loads(normalized.content)["result"]["diagnostic"]["code"] == "empty_path"


def test_minimum_envelope_too_large_raises_instead_of_breaking_json(tmp_path: Path) -> None:
    task = Task(id="task", goal="search", repository=str(tmp_path))
    with pytest.raises(ContextBudgetError):
        recovery_tool_observation(
            task,
            failure_result(),
            diagnostic=None,
            capture_status="not_recorded",
            features=ContextFeaturesV1(),
            ordinal=1,
            event_time=datetime.now(UTC),
            max_chars=128,
        )


def test_ambiguous_edit_records_bounded_original_positions_without_write(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    original = "\u03b1\r\nneedle\r\n\u03b2\r\nneedle\r\n"
    target.write_text(original, encoding="utf-8", newline="")
    context = ToolContext(tmp_path)
    context.tool_contract_version = "recovery_v1"
    context.diagnostic_read_allowed = True
    with pytest.raises(ToolContractError) as caught:
        preview_file_mutation(
            "replace_text",
            {
                "path": "a.txt",
                "old_text": "needle",
                "new_text": "done",
            },
            context,
        )
    failure = caught.value.failure
    assert failure.code == "edit_match_ambiguous"
    assert failure.details.kind == "edit_match"
    assert failure.details.positions == [2, 4]
    assert failure.details.coordinate_space == "original"
    assert target.read_bytes() == original.encode("utf-8")


def test_projected_edit_has_disk_baseline_and_virtual_coordinates(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("one\n", encoding="utf-8")
    context = ToolContext(tmp_path)
    context.tool_contract_version = "recovery_v1"
    context.diagnostic_read_allowed = True
    with pytest.raises(ToolContractError) as caught:
        preview_file_mutation(
            "apply_patch",
            {
                "path": "a.txt",
                "edits": [
                    {"old_text": "one", "new_text": "one\ntwo"},
                    {"old_text": "two", "new_text": "three", "expected_occurrences": 2},
                ],
            },
            context,
        )
    details = caught.value.failure.details
    assert details.kind == "edit_match"
    assert details.edit_index == 1
    assert details.coordinate_space == "projected_after_edits"
    assert details.positions == [2]
    assert target.read_text(encoding="utf-8") == "one\n"

    with pytest.raises(ToolContractError) as projected:
        preview_file_mutation(
            "replace_text",
            {
                "path": "a.txt",
                "old_text": "missing",
                "new_text": "three",
            },
            context,
            current_content="one\ntwo\n",
            baseline_content="one\n",
        )
    projected_details = projected.value.failure.details
    assert projected_details.kind == "edit_match"
    assert projected_details.coordinate_space == "projected_after_edits"
    assert projected_details.file_sha256 != projected_details.projected_sha256


def test_write_only_diagnostic_omits_match_positions(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("secret\nsecret\n", encoding="utf-8")
    context = ToolContext(tmp_path)
    context.tool_contract_version = "recovery_v1"
    with pytest.raises(ToolContractError) as caught:
        preview_file_mutation(
            "replace_text",
            {
                "path": "a.txt",
                "old_text": "secret",
                "new_text": "new",
            },
            context,
        )
    assert caught.value.failure.details.kind == "edit_match"
    assert caught.value.failure.details.positions == []
    assert caught.value.failure.details.excerpt == ""


def test_file_change_cancels_prepared_candidate_and_changes_descriptor(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("before\n", encoding="utf-8")
    context = ToolContext(tmp_path)
    context.tool_contract_version = "recovery_v1"
    context.plan = Plan(items=[PlanItem(description="Edit", status=StepStatus.RUNNING)])
    gateway = ToolGateway(
        context,
        [ReplaceTextTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    call = ToolCall(
        id="edit",
        name="replace_text",
        arguments={
            "path": "a.txt",
            "old_text": "before",
            "new_text": "after",
        },
    )
    task = Task(
        goal="Edit",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(tool_contract_version="recovery_v1"),
    )
    _, effects = persist_model_response_batch(
        task,
        AgentStep(task_id=task.id, index=0),
        ModelResponse(tool_calls=[call]),
        gateway,
    )
    prepared = effects[0]
    assert prepared.preparation_failure is None
    target.write_text("external\n", encoding="utf-8")
    with pytest.raises(ToolContractError) as caught:
        assert_file_preconditions(prepared, gateway)
    assert caught.value.failure.code == "file_precondition_changed"
    assert caught.value.failure.backend_invoked is False
    replacement = gateway.prepare_call(
        task.id,
        ToolCall(
            id="new",
            name="replace_text",
            arguments={
                "path": "a.txt",
                "old_text": "external",
                "new_text": "after",
            },
        ),
    )
    assert replacement.action_descriptor is not None
    assert replacement.action_descriptor != prepared.action_descriptor
    assert target.read_text(encoding="utf-8") == "external\n"
