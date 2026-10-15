"""Pure tool-observation composition from already captured execution facts."""

import hashlib
import json
from typing import Any

from patchloop.context.engine import ContextEngine
from patchloop.context.history import history_id
from patchloop.context.presentation import (
    VerificationEvidenceV1,
    recovery_tool_observation,
    tool_observation_envelope,
)
from patchloop.context.runtime_contracts import ToolPresentationInput, ToolPresentationResult
from patchloop.domain import ContextFeaturesV1, ToolResult
from patchloop.providers.base import ModelMessage
from patchloop.verification import brief


def recovery_observation(source: ToolPresentationInput) -> ToolPresentationResult:
    result = source.result
    task = source
    if source.ordinal is None or source.event_time is None:
        raise ValueError("recovery observation requires captured ordering")
    ordinal, event_time = source.ordinal, source.event_time
    diagnostic, status = source.diagnostic, source.capture_status
    features = task.execution.context_features or ContextFeaturesV1(
        message_timestamps=False,
        tool_call_counter=False,
        todo_reminders=False,
        detailed_errors=True,
        execution_environment=False,
    )
    rendered = recovery_tool_observation(
        task,
        result,
        diagnostic=diagnostic,
        capture_status=status,
        features=features,
        ordinal=ordinal,
        event_time=event_time,
        max_chars=task.budget.max_tool_output_chars,
    )
    return ToolPresentationResult(
        content=rendered,
        diagnostic_tokens=ContextEngine.estimate_message(
            ModelMessage(role="tool", content=rendered, tool_call_id=result.call_id)
        ),
    )


def layered_observation(
    source: ToolPresentationInput,
    compacted: str,
) -> ToolPresentationResult:
    task, result = source, source.result
    if source.ordinal is None or source.event_time is None:
        raise ValueError("layered observation requires captured ordering")
    ordinal, event_time = source.ordinal, source.event_time
    verification = None
    record = result.validation
    if record is not None and record.schema_version == 1:
        observation = next(
            (
                entry
                for entry in source.verification_observations
                if entry["call_id"] == result.call_id
            ),
            {},
        )
        verification = VerificationEvidenceV1(
            call_id=result.call_id,
            command=record.effective_command,
            exit_code=record.exit_code,
            workspace_ref=record.workspace_ref or task.repository,
            environment_ref=json.dumps(record.environment_ref, sort_keys=True),
            scope="command_argv",
            classification=record.command_outcome,
            command_kind=record.command_kind,
            termination=record.termination,
            command_outcome=record.command_outcome,
            history_ref=observation.get("output_ref") or f"tool-result:{result.call_id}",
        )
    elif record is None and result.tool_name in {"run_tests", "run_command"}:
        try:
            output = json.loads(result.output)
        except json.JSONDecodeError:
            output = None
        command = source.arguments.get("command")
        changed_diff = source.changed_diff
        verification = VerificationEvidenceV1(
            call_id=result.call_id,
            command=(
                list(command)
                if isinstance(command, list) and all(isinstance(item, str) for item in command)
                else None
            ),
            exit_code=(
                output.get("exit_code")
                if isinstance(output, dict) and isinstance(output.get("exit_code"), int)
                else None
            ),
            workspace_ref=task.repository,
            observed_code_revision=(
                hashlib.sha256(changed_diff.encode()).hexdigest() if changed_diff else None
            ),
            scope="tracked_workspace_changes" if changed_diff else "unknown",
            classification="not_classified",
            history_ref=f"history:{history_id(task.id, f'tool-result:{result.call_id}')}",
        )
    features = task.execution.context_features
    assert features is not None
    rendered = tool_observation_envelope(
        task,
        result,
        compacted_output=compacted,
        features=features,
        ordinal=ordinal,
        event_time=event_time,
        verification=verification,
        diagnostic_arguments=source.arguments if not result.success else None,
    )
    rendered_tokens = ContextEngine.estimate_message(
        ModelMessage(role="tool", content=rendered, tool_call_id=result.call_id)
    )
    feature_tokens = {}
    for feature in ("message_timestamps", "tool_call_counter", "detailed_errors"):
        without = features.model_copy(update={feature: False})
        alternative = tool_observation_envelope(
            task,
            result,
            compacted_output=compacted,
            features=without,
            ordinal=ordinal,
            event_time=event_time,
            verification=verification,
            diagnostic_arguments=source.arguments if not result.success else None,
        )
        feature_tokens[feature] = max(
            0,
            rendered_tokens
            - ContextEngine.estimate_message(
                ModelMessage(role="tool", content=alternative, tool_call_id=result.call_id)
            ),
        )
    return ToolPresentationResult(
        content=rendered,
        presentation_event={
            "call_id": result.call_id,
            "tool": result.tool_name,
            "envelope_tokens": rendered_tokens,
            "feature_extra_tokens": feature_tokens,
            "history_ref": f"history:{history_id(task.id, f'tool-result:{result.call_id}')}",
        },
    )


def verification_observation(
    result: ToolResult,
    rendered: str,
    summary: dict[str, Any] | None,
    *,
    optimization: str,
    max_chars: int,
) -> str:
    if summary is not None:
        hint = {
            key: summary[key]
            for key in ("status", "freshness", "coverage", "task_correctness", "limitation")
        }
        if result.validation is not None and result.validation.schema_version == 1:
            hint["command"] = brief(result.validation)
        try:
            payload = json.loads(rendered)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            payload["verification_state"] = hint
            candidate = json.dumps(payload, ensure_ascii=False)
        elif optimization in {"harness_v1", "layered_v1"}:
            candidate = json.dumps(
                {"output": rendered, "verification_state": hint}, ensure_ascii=False
            )
        else:
            candidate = rendered + "\nVerification: " + json.dumps(hint, ensure_ascii=False)
        if len(candidate) <= max_chars:
            return candidate
    return rendered
