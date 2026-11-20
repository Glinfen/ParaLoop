"""Stable Effect identities and persisted provider-response batches."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid5

from patchloop.domain import (
    AgentStep,
    FileFailureDetails,
    Task,
    ToolCall,
    ToolFailureV1,
)
from patchloop.execution.models import Effect, EffectStatus
from patchloop.providers.base import ModelResponse
from patchloop.security import PolicyDecision
from patchloop.tools.contracts import ToolContractError
from patchloop.tools.gateway import ToolGateway

_EFFECT_NAMESPACE = UUID("d672ff31-1843-5dd3-b35d-3c82920aa12c")


def stable_effect_id(task_id: str, step_id: str, batch_position: int) -> str:
    """Return the execution identity for one fixed position in a model batch."""

    identity = f"{task_id}\0{step_id}\0{batch_position}"
    return f"effect-{uuid5(_EFFECT_NAMESPACE, identity).hex}"


def persist_model_response_batch(
    task: Task,
    step: AgentStep,
    response: ModelResponse,
    gateway: ToolGateway,
) -> tuple[AgentStep, list[Effect]]:
    """Attach a complete response and its ordered, stable Effects to a Step."""

    effects: list[Effect] = []
    for position, call in enumerate(response.tool_calls):
        preparation = gateway.prepare_call(task.id, call)
        preparation_error = preparation.error
        preparation_failure = preparation.failure
        descriptor = preparation.action_descriptor
        evaluation = preparation.policy_evaluation
        effects.append(
            Effect(
                id=stable_effect_id(task.id, step.id, position),
                tool_contract_version=task.execution.tool_contract_version,
                task_id=task.id,
                step_id=step.id,
                batch_position=position,
                provider_call_id=call.id,
                tool_name=call.name,
                builtin_file_read=gateway.is_builtin_file_read(call.name),
                action_kind=preparation.action_kind,
                arguments_summary=preparation.normalized_arguments,
                arguments_fingerprint=arguments_fingerprint(preparation.normalized_arguments),
                policy_result=preparation.policy_result.model_dump(mode="json"),
                action_descriptor=descriptor,
                policy_evaluation=evaluation,
                preparation_error=preparation_error,
                preparation_failure=preparation_failure,
            )
        )
    persisted_step = step.model_copy(
        update={
            "decision": response.content,
            "model_response": response.model_dump(mode="json"),
            "effect_ids": [effect.id for effect in effects],
        }
    )
    return persisted_step, effects


def response_from_step(step: AgentStep) -> ModelResponse | None:
    """Load the original provider response without asking the provider again."""

    if step.model_response is None:
        return None
    return ModelResponse.model_validate(step.model_response)


def restore_file_preconditions(gateway: ToolGateway, effects: list[Effect]) -> None:
    """Rehydrate diff baselines from protected Effect data after a restart."""

    for effect in effects:
        if effect.status is not EffectStatus.SUCCEEDED:
            continue
        snapshots = (
            [effect.edit_snapshot]
            if effect.edit_snapshot is not None
            else effect.file_preconditions
        )
        for baseline in snapshots:
            path = gateway.context.resolve_path(baseline.path, must_exist=False)
            gateway.context.changes.capture_original(path, baseline.original_content)


def revalidate_effect_call(effect: Effect, call: ToolCall, gateway: ToolGateway) -> ToolCall:
    """Revalidate persisted input and policy immediately before claiming an Effect."""

    if call.id != effect.provider_call_id or call.name != effect.tool_name:
        raise ValueError(f"provider call no longer matches prepared Effect: {effect.id}")
    if effect.builtin_file_read and not gateway.is_builtin_file_read(call.name):
        raise ValueError(f"built-in file reader changed before execution: {call.name}")
    if effect.tool_contract_version != gateway.context.tool_contract_version:
        raise ValueError("tool contract version changed for prepared Effect")
    if effect.preparation_error is not None:
        if effect.preparation_failure is not None:
            raise ToolContractError(effect.preparation_failure)
        raise ValueError(effect.preparation_error)
    preparation = gateway.prepare_call(effect.task_id, call)
    if preparation.error is not None:
        if preparation.failure is not None:
            raise ToolContractError(preparation.failure)
        raise ValueError(preparation.error)
    if preparation.action_kind != effect.action_kind:
        raise ValueError(f"action kind changed for prepared Effect: {effect.id}")
    if arguments_fingerprint(preparation.normalized_arguments) != effect.arguments_fingerprint:
        raise ValueError(f"arguments changed for prepared Effect: {effect.id}")
    if (
        effect.action_descriptor is not None
        and effect.action_descriptor != preparation.action_descriptor
    ):
        raise ValueError(f"action descriptor changed for prepared Effect: {effect.id}")
    if effect.policy_evaluation is not None and preparation.policy_evaluation is not None:
        previous = effect.policy_evaluation
        current = preparation.policy_evaluation
        if (
            previous.policy_version != current.policy_version
            or previous.config_version != current.config_version
        ):
            raise ValueError(f"policy or config version changed for prepared Effect: {effect.id}")
    persisted_decision = effect.policy_result.get("decision")
    current_decision = preparation.policy_result.decision or PolicyDecision.DENY
    if current_decision is PolicyDecision.DENY:
        raise ValueError(preparation.policy_result.reason)
    if current_decision.value != persisted_decision and not (
        effect.supersedes_effect_id is not None
        and persisted_decision == "require_approval"
        and current_decision is PolicyDecision.ALLOW
    ):
        raise ValueError(f"policy decision changed for prepared Effect: {effect.id}")
    return call.model_copy(update={"arguments": preparation.normalized_arguments})


def assert_file_preconditions(effect: Effect, gateway: ToolGateway) -> None:
    """Require every protected file to still match its prepared baseline."""

    for precondition in effect.file_preconditions:
        path = gateway.context.resolve_path(precondition.path, must_exist=False)
        if path.exists() != precondition.existed:
            if gateway.context.structured_failures:
                raise _changed_file(precondition.path, precondition.original_sha256)
            raise ValueError(f"file precondition changed: {precondition.path}")
        if not precondition.existed:
            continue
        try:
            current = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot verify file precondition: {precondition.path}") from exc
        if _content_fingerprint(current) != precondition.original_sha256:
            if gateway.context.structured_failures:
                raise _changed_file(precondition.path, precondition.original_sha256)
            raise ValueError(f"file precondition changed: {precondition.path}")


def _changed_file(path: str, original_sha256: str | None) -> ToolContractError:
    return ToolContractError(
        ToolFailureV1(
            code="file_precondition_changed",
            phase="precondition",
            category="precondition",
            message=f"file precondition changed: {path}",
            resource_key=path,
            backend_invoked=False,
            details=FileFailureDetails(path=path, file_sha256=original_sha256),
        )
    )


def arguments_fingerprint(arguments: dict[str, object]) -> str:
    payload = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def _content_fingerprint(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


__all__ = [
    "arguments_fingerprint",
    "assert_file_preconditions",
    "persist_model_response_batch",
    "response_from_step",
    "restore_file_preconditions",
    "revalidate_effect_call",
    "stable_effect_id",
]
