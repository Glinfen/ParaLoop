"""Approval waits and condition changes at the effect execution boundary.

wait/renew read effects, grants and current gateway policy; the Store atomically
commits approval changes. Only committed Task version/runtime_condition are
synchronized before ApprovalPending escapes. No grant is consumed here.
"""

from __future__ import annotations

from typing import Protocol
from uuid import uuid4

from patchloop.domain import (
    AgentStep,
    Task,
    ToolCall,
)
from patchloop.execution.approvals import (
    ApprovalPending,
    build_approval,
)
from patchloop.execution.effects import (
    persist_model_response_batch,
)
from patchloop.execution.models import (
    Approval,
    ApprovalStatus,
    Effect,
    EffectStatus,
)
from patchloop.execution.policy import (
    ApprovalGrant,
)
from patchloop.execution.runtime_contracts import ExecutionLease
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
)
from patchloop.providers.base import (
    ModelResponse,
)
from patchloop.security import PolicyDecision
from patchloop.session.models import Session
from patchloop.tools.gateway import ToolGateway


class ApprovalFlowStore(Protocol):
    def get_approval(self, approval_id: str) -> Approval: ...

    def get_effect(self, effect_id: str) -> Effect: ...

    def get_grant(self, grant_id: str) -> ApprovalGrant: ...

    def get_session(self, session_id: str) -> Session: ...

    def list_approvals(self, task_id: str) -> list[Approval]: ...

    def list_grants(self, scope_id: str) -> list[ApprovalGrant]: ...

    def replace_effect_approval(
        self,
        effect_id: str,
        replacement: Effect,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]: ...

    def request_effect_approval(
        self,
        effect_id: str,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]: ...


class EffectApprovalFlow:
    def __init__(
        self,
        gateway: ToolGateway,
        store: ApprovalFlowStore | None,
        *,
        lease: ExecutionLease,
        events: RuntimeEvents,
    ) -> None:
        self.gateway = gateway
        self.state_store = store
        self._lease = lease
        self._emit = events

    def config_version(self, task: Task) -> str:
        if self.state_store is None or task.session_id is None:
            return "1"
        return self.state_store.get_session(task.session_id).config_version

    def wait(self, task: Task, effect: Effect) -> None:
        if effect.status in {
            EffectStatus.DENIED,
            EffectStatus.CANCELLED,
            EffectStatus.SUCCEEDED,
            EffectStatus.FAILED,
            EffectStatus.UNKNOWN,
        }:
            return
        if effect.approval_id is not None and self.state_store is not None:
            approval = self.state_store.get_approval(effect.approval_id)
            call = ToolCall(
                id=effect.provider_call_id,
                name=effect.tool_name,
                arguments=effect.arguments_summary,
            )
            self.gateway.context.config_version = self.config_version(task)
            current = self.gateway.prepare_call(task.id, call)
            unchanged = (
                approval.status in {ApprovalStatus.PENDING, ApprovalStatus.APPROVED}
                and approval.matches_execution_conditions(
                    effect,
                    workspace_ref=task.repository,
                    policy_version=self.gateway.policy.version,
                    config_version=self.config_version(task),
                )
                and (
                    effect.action_descriptor is None
                    or effect.action_descriptor == current.action_descriptor
                )
                and (
                    effect.policy_evaluation is None
                    or (
                        current.policy_evaluation is not None
                        and effect.policy_evaluation.rules_fingerprint
                        == current.policy_evaluation.rules_fingerprint
                    )
                )
            )
            if unchanged and approval.grant_id is not None:
                grant = self.state_store.get_grant(approval.grant_id)
                unchanged = current.action_descriptor is not None and grant.matches(
                    current.action_descriptor,
                    self.gateway.policy.version,
                    self.config_version(task),
                )
            if (
                not unchanged
                and current.error is None
                and current.policy_result.decision is not PolicyDecision.DENY
            ):
                self.renew(task, effect, call)
            if effect.status is EffectStatus.PREPARED:
                return
        raw_decision = effect.policy_result.get("decision", PolicyDecision.ALLOW.value)
        decision = PolicyDecision(raw_decision)
        if effect.status is not EffectStatus.WAITING_FOR_APPROVAL and (
            decision is not PolicyDecision.REQUIRE_APPROVAL or effect.preparation_error is not None
        ):
            return
        if self.state_store is None:
            return
        guard = self._lease.lease_guard()
        if guard is None:
            raise LeaseLost(task.id)
        config_version = self.config_version(task)
        if effect.action_descriptor is not None and effect.retry_of_effect_id is None:
            current = self.gateway.prepare_call(
                task.id,
                ToolCall(
                    id=effect.provider_call_id,
                    name=effect.tool_name,
                    arguments=effect.arguments_summary,
                ),
            )
            if current.policy_result.decision is not PolicyDecision.DENY and any(
                grant.matches(effect.action_descriptor, self.gateway.policy.version, config_version)
                and current.policy_evaluation is not None
                and grant.rules_fingerprint == current.policy_evaluation.rules_fingerprint
                for grant in self.state_store.list_grants(task.repository)
            ):
                return
        previous_approval_id = None
        for previous in reversed(self.state_store.list_approvals(task.id)):
            previous_effect = self.state_store.get_effect(previous.effect_id)
            if previous_effect.id == effect.id:
                continue
            if previous_effect.status in {EffectStatus.EXECUTING, EffectStatus.UNKNOWN}:
                continue
            if (
                previous_effect.tool_name == effect.tool_name
                or previous_effect.status is EffectStatus.CANCELLED
            ) and (
                previous_effect.arguments_fingerprint != effect.arguments_fingerprint
                or previous_effect.action_descriptor != effect.action_descriptor
                or previous.policy_version != self.gateway.policy.version
                or previous.config_version != config_version
            ):
                previous_approval_id = previous.id
                break
        approval = build_approval(
            task,
            effect,
            policy_version=self.gateway.policy.version,
            config_version=config_version,
            supersedes_approval_id=previous_approval_id,
        )
        _, persisted_approval, waiting_task = self.state_store.request_effect_approval(
            effect.id,
            approval,
            expected_version=effect.version,
            lease_guard=guard,
        )
        object.__setattr__(task, "runtime_condition", waiting_task.runtime_condition)
        object.__setattr__(task, "version", waiting_task.version)
        self._emit(
            "approval.waiting",
            task,
            {
                "approval_id": persisted_approval.id,
                "effect_id": effect.id,
                "tool_name": effect.tool_name,
            },
        )
        raise ApprovalPending(persisted_approval)

    def renew(self, task: Task, original: Effect, call: ToolCall) -> None:
        assert self.state_store is not None
        guard = self._lease.lease_guard()
        if guard is None:
            raise LeaseLost(task.id)
        step = AgentStep(task_id=task.id, index=0, id=f"approval-renewal-{uuid4().hex}")
        _, replacements = persist_model_response_batch(
            task, step, ModelResponse(tool_calls=[call]), self.gateway
        )
        replacement = replacements[0].model_copy(
            update={
                "supersedes_effect_id": original.id,
                "policy_result": {
                    **replacements[0].policy_result,
                    "decision": "require_approval",
                    "allowed": False,
                    "approval_required": True,
                },
            }
        )
        approval = build_approval(
            task,
            replacement,
            policy_version=self.gateway.policy.version,
            config_version=self.config_version(task),
            supersedes_approval_id=original.approval_id,
        )
        _, persisted, waiting = self.state_store.replace_effect_approval(
            original.id, replacement, approval, expected_version=original.version, lease_guard=guard
        )
        object.__setattr__(task, "version", waiting.version)
        object.__setattr__(task, "runtime_condition", waiting.runtime_condition)
        self._emit(
            "approval.waiting",
            task,
            {
                "approval_id": persisted.id,
                "effect_id": replacement.id,
                "supersedes_approval_id": original.approval_id,
            },
        )
        raise ApprovalPending(persisted)
