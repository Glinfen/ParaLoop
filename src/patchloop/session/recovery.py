"""Explicit disposition service for Effects whose external result is unknown."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal, Protocol

from patchloop.domain import (
    ErrorKind,
    Task,
    TaskOutcome,
    TaskRuntimeCondition,
    ToolCall,
    ToolResult,
)
from patchloop.execution.models import (
    Approval,
    Effect,
    EffectStatus,
    RecoveryDisposition,
    RecoveryDispositionKind,
)

MissingOutputSource = Literal["read_output_unavailable", "interrupted_unknown"]


def missing_tool_result(effect: Effect) -> tuple[MissingOutputSource, ToolResult]:
    source: MissingOutputSource
    if effect.is_builtin_file_read:
        source = "read_output_unavailable"
        message = (
            "The original read output is unavailable after interruption. "
            "Request a new read if needed."
        )
    else:
        source = "interrupted_unknown"
        message = (
            "The previous operation may already have taken effect. No result was recorded. "
            "Check the current state before deciding what to do next."
        )
    return source, ToolResult(
        call_id=effect.provider_call_id,
        tool_name=effect.tool_name,
        success=False,
        error_kind=ErrorKind.EXECUTION_ERROR,
        output=message,
        recovery_source=source,
    )


@dataclass(frozen=True)
class RecoveryResolution:
    task: Task
    disposition: RecoveryDisposition
    retry_effect: Effect | None = None
    retry_approval: Approval | None = None


class RecoveryStore(Protocol):
    def get_task(self, task_id: str) -> Task: ...

    def get_effect(self, effect_id: str) -> Effect: ...

    def list_effects(self, task_id: str) -> list[Effect]: ...

    def get_recovery_disposition_for_effect(self, effect_id: str) -> RecoveryDisposition | None: ...

    def resolve_recovery(
        self,
        disposition: RecoveryDisposition,
        *,
        task_id: str,
        expected_version: int,
        confirmed_call: ToolCall | None = None,
        confirmed_result: ToolResult | None = None,
        retry_effect: Effect | None = None,
        retry_approval: Approval | None = None,
    ) -> Task: ...


class RecoveryService:
    """Record optional operator evidence and queue explicit requests for a new model decision."""

    def __init__(self, store: RecoveryStore) -> None:
        self.store = store

    def pending(self, task_id: str) -> list[Effect]:
        """Return unknown Effects that still lack a conversation receipt or explicit disposition."""

        return [
            effect
            for effect in self.store.list_effects(task_id)
            if effect.status is EffectStatus.UNKNOWN
            and effect.result_ref is None
            and self.store.get_recovery_disposition_for_effect(effect.id) is None
        ]

    def confirm_persisted_result(
        self,
        *,
        task_id: str,
        unknown_effect_id: str,
        success: bool,
        output: str,
        evidence: dict[str, object],
        decision_source: str,
    ) -> RecoveryResolution:
        """Confirm an operator-observed result using the persisted call identity."""

        task = self.store.get_task(task_id)
        effect = self.store.get_effect(unknown_effect_id)
        call = ToolCall(
            id=effect.provider_call_id,
            name=effect.tool_name,
            arguments=effect.arguments_summary,
        )
        return self.confirm_result(
            task_id=task.id,
            unknown_effect_id=effect.id,
            call=call,
            result=ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=success,
                output=output,
            ),
            evidence=evidence,
            decision_source=decision_source,
            expected_version=task.version,
        )

    def abandon_pending(
        self,
        *,
        task_id: str,
        unknown_effect_id: str,
        evidence: dict[str, object],
        decision_source: str,
    ) -> RecoveryResolution:
        task = self.store.get_task(task_id)
        return self.abandon(
            task_id=task.id,
            unknown_effect_id=unknown_effect_id,
            evidence=evidence,
            decision_source=decision_source,
            expected_version=task.version,
        )

    def retry_pending(
        self,
        *,
        task_id: str,
        unknown_effect_id: str,
        duplicate_risk_acknowledged: bool,
        evidence: dict[str, object],
        decision_source: str,
        policy_version: str,
        config_version: str,
    ) -> RecoveryResolution:
        """Ask the model to reassess the operation against the current workspace."""
        task = self.store.get_task(task_id)
        return self.create_retry(
            task_id=task.id,
            unknown_effect_id=unknown_effect_id,
            duplicate_risk_acknowledged=duplicate_risk_acknowledged,
            evidence=evidence,
            decision_source=decision_source,
            expected_version=task.version,
        )

    def confirm_result(
        self,
        *,
        task_id: str,
        unknown_effect_id: str,
        call: ToolCall,
        result: ToolResult,
        evidence: dict[str, object],
        decision_source: str,
        expected_version: int,
    ) -> RecoveryResolution:
        disposition = RecoveryDisposition(
            unknown_effect_id=unknown_effect_id,
            kind=RecoveryDispositionKind.CONFIRM_RESULT,
            evidence=evidence,
            decision_source=decision_source,
        )
        task = self.store.resolve_recovery(
            disposition,
            task_id=task_id,
            expected_version=expected_version,
            confirmed_call=call,
            confirmed_result=result,
        )
        saved = self.store.get_recovery_disposition_for_effect(unknown_effect_id)
        return RecoveryResolution(task, saved or disposition)

    def abandon(
        self,
        *,
        task_id: str,
        unknown_effect_id: str,
        evidence: dict[str, object],
        decision_source: str,
        expected_version: int,
    ) -> RecoveryResolution:
        disposition = RecoveryDisposition(
            unknown_effect_id=unknown_effect_id,
            kind=RecoveryDispositionKind.ABANDON,
            evidence=evidence,
            decision_source=decision_source,
        )
        task = self.store.resolve_recovery(
            disposition,
            task_id=task_id,
            expected_version=expected_version,
        )
        saved = self.store.get_recovery_disposition_for_effect(unknown_effect_id)
        return RecoveryResolution(task, saved or disposition)

    def create_retry(
        self,
        *,
        task_id: str,
        unknown_effect_id: str,
        retry_effect: Effect | None = None,
        approval: Approval | None = None,
        duplicate_risk_acknowledged: bool,
        evidence: dict[str, object],
        decision_source: str,
        expected_version: int,
    ) -> RecoveryResolution:
        self._require_duplicate_risk_acknowledgement(duplicate_risk_acknowledged)
        disposition = RecoveryDisposition(
            unknown_effect_id=unknown_effect_id,
            kind=RecoveryDispositionKind.CREATE_RETRY,
            evidence={**evidence, "duplicate_risk_acknowledged": True},
            decision_source=decision_source,
        )
        task = self.store.resolve_recovery(
            disposition,
            task_id=task_id,
            expected_version=expected_version,
        )
        saved = self.store.get_recovery_disposition_for_effect(unknown_effect_id)
        return RecoveryResolution(task, saved or disposition)

    @staticmethod
    def _require_duplicate_risk_acknowledgement(acknowledged: bool) -> None:
        if not acknowledged:
            raise ValueError(
                "retry may duplicate an external side effect; explicit duplicate-risk "
                "acknowledgement is required"
            )


def validate_recovery_resolution(
    task: Task,
    unknown: Effect,
    disposition: RecoveryDisposition,
    *,
    confirmed_call: ToolCall | None,
    confirmed_result: ToolResult | None,
    retry_effect: Effect | None,
    retry_approval: Approval | None,
) -> TaskRuntimeCondition:
    """Validate a disposition and return its resulting runtime condition."""

    if unknown.task_id != task.id or unknown.status is not EffectStatus.UNKNOWN:
        raise ValueError("recovery target is not an unknown Effect for this task")
    if not disposition.evidence:
        raise ValueError("recovery disposition requires operator evidence")
    supplied_confirmation = confirmed_call is not None or confirmed_result is not None
    supplied_retry = retry_effect is not None or retry_approval is not None
    if disposition.kind is RecoveryDispositionKind.CONFIRM_RESULT:
        if confirmed_call is None or confirmed_result is None or supplied_retry:
            raise ValueError("confirm_result requires exactly one call/result pair")
        if (
            confirmed_call.id != unknown.provider_call_id
            or confirmed_call.name != unknown.tool_name
            or _arguments_fingerprint(confirmed_call.arguments)
            != (unknown.arguments_fingerprint or _arguments_fingerprint(unknown.arguments_summary))
            or confirmed_result.call_id != confirmed_call.id
            or confirmed_result.tool_name != confirmed_call.name
        ):
            raise ValueError("confirmed result does not belong to the unknown Effect")
        target = (
            TaskRuntimeCondition.IDLE
            if task.outcome is TaskOutcome.ACTIVE
            else TaskRuntimeCondition.ENDED
        )
    elif disposition.kind is RecoveryDispositionKind.CREATE_RETRY:
        if disposition.evidence.get("duplicate_risk_acknowledged") is not True:
            raise ValueError("create_retry requires explicit duplicate-risk acknowledgement")
        if task.outcome is not TaskOutcome.ACTIVE:
            raise ValueError("cannot retry an Effect for a terminal task")
        if supplied_confirmation or supplied_retry or disposition.retry_effect_id is not None:
            raise ValueError("retry submits a new decision to the model")
        target = TaskRuntimeCondition.IDLE
    else:
        if task.outcome is not TaskOutcome.ACTIVE:
            raise ValueError("cannot abandon a terminal task")
        if supplied_confirmation or supplied_retry or disposition.retry_effect_id is not None:
            raise ValueError("abandon does not accept a result or retry")
        target = TaskRuntimeCondition.ENDED
    disposition.validate_target(target)
    return target


def _arguments_fingerprint(arguments: dict[str, object]) -> str:
    payload = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


__all__ = [
    "RecoveryResolution",
    "RecoveryService",
    "RecoveryStore",
    "validate_recovery_resolution",
]
