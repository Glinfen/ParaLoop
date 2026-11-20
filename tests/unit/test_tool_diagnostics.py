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
from patchloop.execution.effects import persist_model_response_batch, revalidate_effect_call
from patchloop.providers import ModelResponse
from patchloop.providers.base import ModelMessage
from patchloop.tools import PermissionLevel, ReplaceTextTool, ToolContext, ToolGateway, ToolPolicy
from patchloop.tools.write import ApplyPatchTool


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


def run_failing_edit(root: Path, call: ToolCall, *, allow_read: bool = True) -> ToolFailureV1:
    context = ToolContext(root)
    context.tool_contract_version = "recovery_v1"
    permissions = {PermissionLevel.WRITE}
    if allow_read:
        permissions.add(PermissionLevel.READ)
    gateway = ToolGateway(
        context,
        [ApplyPatchTool(), ReplaceTextTool()],
        policy=ToolPolicy(frozenset(permissions), require_plan_for_mutations=False),
    )
    result = gateway.execute("editing", call)
    assert not result.success and result.failure is not None
    return result.failure


def test_ambiguous_edit_records_bounded_original_positions_without_write(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    original = "\u03b1\r\nneedle\r\n\u03b2\r\nneedle\r\n"
    target.write_text(original, encoding="utf-8", newline="")
    failure = run_failing_edit(
        tmp_path,
        ToolCall(
            name="replace_text",
            arguments={"path": "a.txt", "old_text": "needle", "new_text": "done"},
        ),
    )
    assert failure.code == "edit_match_ambiguous"
    assert failure.details.kind == "edit_match"
    assert failure.details.positions == [2, 4]
    assert failure.details.coordinate_space == "original"
    assert target.read_bytes() == original.encode("utf-8")


def test_projected_edit_has_disk_baseline_and_virtual_coordinates(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("one\n", encoding="utf-8")
    failure = run_failing_edit(
        tmp_path,
        ToolCall(
            name="apply_patch",
            arguments={
                "path": "a.txt",
                "edits": [
                    {"old_text": "one", "new_text": "one\ntwo"},
                    {"old_text": "two", "new_text": "three", "expected_occurrences": 2},
                ],
            },
        ),
    )
    details = failure.details
    assert details.kind == "edit_match"
    assert details.edit_index == 1
    assert details.coordinate_space == "projected_after_edits"
    assert details.positions == [2]
    assert details.file_sha256 != details.projected_sha256
    assert target.read_text(encoding="utf-8") == "one\n"


def test_write_only_diagnostic_omits_match_positions(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("secret\nsecret\n", encoding="utf-8")
    failure = run_failing_edit(
        tmp_path,
        ToolCall(
            name="replace_text",
            arguments={"path": "a.txt", "old_text": "secret", "new_text": "new"},
        ),
        allow_read=False,
    )
    assert failure.details.kind == "edit_match"
    assert failure.details.positions == []
    assert failure.details.excerpt == ""


def test_direct_edit_checks_current_text_at_execution(tmp_path: Path) -> None:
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
    assert prepared.file_preconditions == []
    assert prepared.action_descriptor is not None
    assert prepared.action_descriptor.resource_state_fingerprint == ""
    normalized = revalidate_effect_call(prepared, call, gateway)
    result = gateway.execute(task.id, normalized)
    assert not result.success and result.failure is not None
    assert result.failure.code == "edit_match_missing"
    assert target.read_text(encoding="utf-8") == "external\n"
