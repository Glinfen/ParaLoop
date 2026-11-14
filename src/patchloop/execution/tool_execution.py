"""Ordered tool execution, durable receipts and effect recovery.

prepare/commit_batch preserve the response/effect commit gap; execute_or_replay
claims, revalidates and executes one tool before committing its result. Store
methods own transactions; external actions never run inside them. Approval,
input/control races, lease loss and commit failures propagate unchanged. Recovery
state and labels are task-local, reset/restored at run/resume boundaries.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Protocol

from patchloop.context.history import (
    history_id,
)
from patchloop.context.mutations import PreparedTaskMutation
from patchloop.domain import (
    AgentStep,
    ErrorKind,
    StepStatus,
    Task,
    ToolCall,
    ToolResult,
    utc_now,
)
from patchloop.execution.approval_flow import ApprovalFlowStore, EffectApprovalFlow
from patchloop.execution.effects import (
    ReconcileOutcome,
    arguments_fingerprint,
    assert_file_preconditions,
    persist_model_response_batch,
    reconcile_effect,
    response_from_step,
    restore_file_preconditions,
    revalidate_effect_call,
)
from patchloop.execution.models import (
    Approval,
    ApprovalStatus,
    Effect,
    EffectStatus,
    RecoveryDisposition,
    RecoveryDispositionKind,
)
from patchloop.execution.policy import (
    PolicyEvaluation,
    PolicyRule,
)
from patchloop.execution.run_policies import PolicyFacts, ResultDecision, observe_result
from patchloop.execution.runtime_contracts import ExecutionLease, PreparedStep, ToolExecutionReceipt
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.execution.tool_recovery import (
    RecoveryEvidenceV1,
    ToolRecoveryStateV1,
    observe_committed_result,
)
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
    StateConsistencyError,
)
from patchloop.providers.base import (
    ModelResponse,
)
from patchloop.security import PolicyDecision
from patchloop.tools.base import PermissionLevel
from patchloop.tools.contracts import ToolContractError, policy_failure
from patchloop.tools.gateway import ToolGateway
from patchloop.tools.invocation import Continuation, FinishReady, run_serial


class ToolExecutionStore(ApprovalFlowStore, Protocol):
    def claim_effect(
        self,
        effect_id: str,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
        effect_fingerprint: str | None = None,
        workspace_ref: str | None = None,
        policy_version: str | None = None,
        config_version: str | None = None,
        policy_decision: str | None = None,
        configured_rules: tuple[PolicyRule, ...] = (),
        current_evaluation: PolicyEvaluation | None = None,
        expected_input_sequence: int | None = None,
    ) -> Effect: ...

    def commit_effect(
        self,
        effect: Effect,
        *,
        expected_version: int,
        result_ref: str | None,
        observation_ref: str | None,
        lease_guard: LeaseGuard,
        call: ToolCall | None = None,
        result: ToolResult | None = None,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
    ) -> Effect: ...

    def commit_tool_result(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        expected_version: int | None = None,
        lease_guard: LeaseGuard | None = None,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
    ) -> ToolResult: ...

    def get_approval(self, approval_id: str) -> Approval: ...

    def get_checkpoint(self, task_id: str) -> RuntimeCheckpoint: ...

    def get_effect(self, effect_id: str) -> Effect: ...

    def get_recovery_disposition_for_effect(self, effect_id: str) -> RecoveryDisposition | None: ...

    def get_task(self, task_id: str) -> Task: ...

    def get_tool_result(self, task_id: str, call_id: str) -> ToolResult | None: ...

    def list_committed_tool_calls(self, task_id: str) -> list[tuple[ToolCall, ToolResult]]: ...

    def list_effects(self, task_id: str) -> list[Effect]: ...

    def list_steps(self, task_id: str) -> list[AgentStep]: ...

    def list_tool_results(self, task_id: str) -> list[ToolResult]: ...

    def mark_effect_unknown(
        self,
        effect_id: str,
        *,
        expected_version: int,
        evidence: dict[str, object],
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Task]: ...

    def prepare_effect_batch(
        self,
        step: AgentStep,
        effects: Sequence[Effect],
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
        provider_request_id: str | None = None,
    ) -> list[Effect]: ...

    def record_tool_call(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        lease_guard: LeaseGuard | None = None,
    ) -> None: ...

    def register_tool_call(
        self, task_id: str, call: ToolCall, *, lease_guard: LeaseGuard
    ) -> tuple[int, datetime]: ...

    def settle_unexecuted_effect(
        self,
        effect_id: str,
        *,
        status: EffectStatus,
        expected_version: int,
        call: ToolCall,
        result: ToolResult,
        lease_guard: LeaseGuard,
    ) -> Effect: ...


class MemoryDeduplication(Protocol):
    @property
    def initialized(self) -> bool: ...
    def is_known_failed_action(self, call: ToolCall) -> bool: ...
    def has_read_call(self, call: ToolCall) -> bool: ...
    def action_fingerprint(self, call: ToolCall) -> str: ...


class ToolExecutionService:
    def restore_response(self, step: AgentStep) -> PreparedStep:
        response = response_from_step(step)
        effects = self.effects_for_step(step) if response is not None else []
        if response is not None:
            restore_file_preconditions(self.gateway, effects)
        return PreparedStep(step, response, tuple(effects))

    def settle_for_inputs(
        self,
        task: Task,
        calls: list[ToolCall],
        effects: list[Effect],
        paired_call_ids: set[str],
        reason: str,
    ) -> Iterator[ToolExecutionReceipt]:
        """Pair each committed/cancelled call before the caller appends new input.

        Yield after each settlement so presentation failures retain the original
        boundary and never settle later effects prematurely.
        """
        for position, call in enumerate(calls):
            effect = effects[position] if position < len(effects) else None
            if effect is None or self.state_store is None or call.id in paired_call_ids:
                continue
            if not task.execution.legacy_limits_enforced:
                # Cancellation can settle a later call before execute_or_replay sees it.
                # Register before either commit or replay so recovery can count its receipt.
                self._register_call(task, call)
            persisted = self.state_store.get_tool_result(task.id, call.id)
            if persisted is not None:
                if not task.execution.legacy_limits_enforced and all(
                    result.call_id != call.id for result in self.gateway.history
                ):
                    self.gateway.history.append(persisted)
                yield ToolExecutionReceipt(persisted, call.id, effect.id, replayed=True)
                paired_call_ids.add(call.id)
                continue
            current = self.state_store.get_effect(effect.id)
            if current.status not in {
                EffectStatus.PREPARED,
                EffectStatus.WAITING_FOR_APPROVAL,
                EffectStatus.DENIED,
                EffectStatus.CANCELLED,
            }:
                raise StateConsistencyError("missing settled tool result", task_id=task.id)
            status = (
                EffectStatus.DENIED
                if current.status is EffectStatus.DENIED
                else EffectStatus.CANCELLED
            )
            result = self.gateway.observe_unexecuted(
                task.id,
                call,
                "Effect was denied before backend execution"
                if status is EffectStatus.DENIED
                else reason,
                effect_status=status.value,
                next_action="replan_with_latest_requirements",
            )
            self.settle_unexecuted_effect(current, call, result, status=status)
            yield ToolExecutionReceipt(result, call.id, effect.id)
            paired_call_ids.add(call.id)

    def __init__(
        self,
        gateway: ToolGateway,
        store: ToolExecutionStore | None,
        *,
        lease: ExecutionLease,
        memory: MemoryDeduplication,
        events: RuntimeEvents,
    ) -> None:
        self.gateway = gateway
        self.state_store = store
        self._lease = lease
        self._memory = memory
        self._emit = events
        self.approvals = EffectApprovalFlow(gateway, store, lease=lease, events=events)
        self._recovery = ToolRecoveryStateV1()
        self._labels: dict[str, tuple[int, object]] = {}

    def restore(self, state: ToolRecoveryStateV1 | None = None) -> None:
        self._recovery = ToolRecoveryStateV1() if state is None else state.model_copy(deep=True)

    def snapshot(self) -> ToolRecoveryStateV1:
        return self._recovery.model_copy(deep=True)

    def label(self, call_id: str) -> tuple[int, object] | None:
        return self._labels.get(call_id)

    def reset_labels(self) -> None:
        self._labels = {}

    def _register_call(self, task: Task, call: ToolCall) -> None:
        if (
            task.execution.append_only_optimization == "layered_v1"
            or task.execution.tool_contract_version == "recovery_v1"
            or (not task.execution.legacy_limits_enforced and self.state_store is not None)
        ):
            guard = self._lease.lease_guard()
            if self.state_store is None or guard is None:
                raise LeaseLost(task.id)
            self._labels[call.id] = self.state_store.register_tool_call(
                task.id, call, lease_guard=guard
            )

    def commit_batch(
        self,
        task: Task,
        step: AgentStep,
        effects: list[Effect],
        *,
        provider_request_id: str | None = None,
    ) -> list[Effect]:
        if self.state_store is not None:
            return self.state_store.prepare_effect_batch(
                step,
                effects,
                expected_version=task.version,
                lease_guard=self._lease.lease_guard(),
                provider_request_id=provider_request_id,
            )
        return effects

    def execute_or_replay(
        self,
        task: Task,
        call: ToolCall,
        *,
        effect: Effect | None = None,
        expected_input_sequence: int | None = None,
    ) -> ToolExecutionReceipt:
        return run_serial(
            self.execution_stages(
                task, call, effect=effect, expected_input_sequence=expected_input_sequence
            )
        )

    def execution_stages(
        self,
        task: Task,
        call: ToolCall,
        *,
        effect: Effect | None = None,
        expected_input_sequence: int | None = None,
        staged: bool = False,
    ) -> Continuation[ToolExecutionReceipt]:
        self._lease.assert_owned()
        self._register_call(task, call)
        claimed_effect: Effect | None = None
        approval_consumed = False
        executable_call = call
        if effect is not None and self.state_store is not None:
            effect = self.state_store.get_effect(effect.id)
            self.approvals.wait(task, effect)
        persisted = (
            None if self.state_store is None else self.state_store.get_tool_result(task.id, call.id)
        )
        if persisted is not None:
            yield from self._ordered_settlement(staged)
            if self.gateway.context.layered_context and self.state_store is not None:
                committed = self.state_store.get_task(task.id).plan
                if task.plan != committed or self.gateway.context.plan != committed:
                    raise StateConsistencyError("replay plan state consistency conflict")
                task.plan = committed
                self.gateway.context.plan = committed
            recovery_disposition = (
                None
                if effect is None or self.state_store is None
                else self.state_store.get_recovery_disposition_for_effect(effect.id)
            )
            if (
                effect is not None
                and not persisted.success
                and self.gateway.policy.failure_requires_replan(persisted, self.gateway.context)
                and recovery_disposition is None
                and effect.action_kind
                in {PermissionLevel.WRITE.value, PermissionLevel.EXECUTE.value}
            ):
                self.gateway.context.requires_replan = True
            if all(result.call_id != persisted.call_id for result in self.gateway.history):
                self.gateway.history.append(persisted)
            self._emit(
                "tool.replayed",
                task,
                {"call_id": call.id, "tool_name": call.name},
            )
            return ToolExecutionReceipt(
                result=persisted,
                call_id=call.id,
                effect_id=None if effect is None else effect.id,
                replayed=True,
            )
        logical_limit = task.budget.max_logical_tool_calls
        if logical_limit is None and task.execution.exploration_policy == "bounded_v1":
            logical_limit = 40
        if logical_limit is not None:
            results = (
                self.state_store.list_tool_results(task.id)
                if self.state_store is not None
                else self.gateway.history
            )
            if len({result.call_id for result in results}) >= logical_limit:
                yield from self._ordered_settlement(staged)
                result = self.gateway.reject_prepared(
                    task.id,
                    call,
                    "logical tool call budget exhausted",
                    error_kind=ErrorKind.BUDGET_EXCEEDED,
                )
                if effect is not None:
                    self.settle_unexecuted_effect(effect, call, result)
                elif self.state_store is not None:
                    self.state_store.commit_tool_result(
                        task.id, call, result, lease_guard=self._lease.lease_guard()
                    )
                return ToolExecutionReceipt(
                    result=result,
                    call_id=call.id,
                    effect_id=None if effect is None else effect.id,
                    replayed=False,
                )
        if (
            task.execution.legacy_limits_enforced
            and (effect is None or effect.retry_of_effect_id is None)
        ) and self._memory.is_known_failed_action(call):
            yield from self._ordered_settlement(staged)
            return ToolExecutionReceipt(
                result=self.block_repeated_effect(task, call),
                call_id=call.id,
                effect_id=None if effect is None else effect.id,
                replayed=False,
            )
        if effect is not None and self.state_store is not None:
            if effect.status is EffectStatus.PREPARED and effect.preparation_failure is not None:
                yield from self._ordered_settlement(staged)
                result = self.gateway.reject_prepared(
                    task.id,
                    call,
                    effect.preparation_failure.message,
                    failure=effect.preparation_failure,
                )
                self.settle_unexecuted_effect(effect, call, result)
                return ToolExecutionReceipt(
                    result=result,
                    call_id=call.id,
                    effect_id=None if effect is None else effect.id,
                    replayed=False,
                )
            if effect.status in {EffectStatus.DENIED, EffectStatus.CANCELLED}:
                yield from self._ordered_settlement(staged)
                approval_failure = None
                if effect.approval_id is not None and effect.status is EffectStatus.DENIED:
                    approval = self.state_store.get_approval(effect.approval_id)
                    if approval.status is ApprovalStatus.DENIED:
                        approval_failure = policy_failure(
                            "approval_denied", "approval denied for this exact request"
                        )
                reason = (
                    "Effect was denied before backend execution"
                    if effect.status is EffectStatus.DENIED
                    else "Effect was cancelled before backend execution"
                )
                result = self.gateway.observe_unexecuted(
                    task.id,
                    call,
                    reason,
                    effect_status=effect.status.value,
                    next_action=(
                        "choose_alternative"
                        if effect.status is EffectStatus.DENIED
                        else "await_updated_requirements"
                    ),
                    failure=approval_failure,
                )
                self.settle_unexecuted_effect(effect, call, result)
                return ToolExecutionReceipt(
                    result=result,
                    call_id=call.id,
                    effect_id=None if effect is None else effect.id,
                    replayed=False,
                )
            if effect.status is not EffectStatus.PREPARED:
                yield from self._ordered_settlement(staged)
                result = ToolResult(
                    call_id=call.id,
                    tool_name=call.name,
                    success=False,
                    error_kind=ErrorKind.PERMISSION_DENIED,
                    output=f"Effect is not executable from state {effect.status.value}",
                )
                self.gateway.history.append(result)
                self.state_store.commit_tool_result(
                    task.id,
                    call,
                    result,
                    lease_guard=self._lease.lease_guard(),
                )
                return ToolExecutionReceipt(
                    result=result,
                    call_id=call.id,
                    effect_id=None if effect is None else effect.id,
                    replayed=False,
                )
            try:
                assert_file_preconditions(effect, self.gateway)
            except ValueError as exc:
                yield from self._ordered_settlement(staged)
                result = self.gateway.observe_unexecuted(
                    task.id,
                    executable_call,
                    str(exc),
                    effect_status=EffectStatus.CANCELLED.value,
                    next_action="await_updated_requirements",
                    error_kind=ErrorKind.EXECUTION_ERROR,
                    failure=exc.failure if isinstance(exc, ToolContractError) else None,
                )
                self.settle_unexecuted_effect(
                    effect,
                    executable_call,
                    result,
                    status=EffectStatus.CANCELLED,
                )
                return ToolExecutionReceipt(
                    result=result,
                    call_id=call.id,
                    effect_id=None if effect is None else effect.id,
                    replayed=False,
                )
            try:
                executable_call = revalidate_effect_call(effect, call, self.gateway)
            except ValueError as exc:
                yield from self._ordered_settlement(staged)
                result = self.gateway.reject_prepared(
                    task.id,
                    call,
                    str(exc),
                    failure=exc.failure if isinstance(exc, ToolContractError) else None,
                )
                self.settle_unexecuted_effect(effect, call, result)
                return ToolExecutionReceipt(
                    result=result,
                    call_id=call.id,
                    effect_id=None if effect is None else effect.id,
                    replayed=False,
                )
            guard = self._lease.lease_guard()
            if guard is None:
                raise LeaseLost(task.id)
            config_version = self.approvals.config_version(task)
            current_preparation = self.gateway.prepare_call(task.id, executable_call)
            current_assessment = current_preparation.policy_result
            current_decision = current_assessment.decision or PolicyDecision.DENY
            if (
                effect.supersedes_effect_id is not None
                and effect.policy_result.get("decision") == "require_approval"
                and current_decision is PolicyDecision.ALLOW
            ):
                current_decision = PolicyDecision.REQUIRE_APPROVAL
            claimed_effect = self.state_store.claim_effect(
                effect.id,
                expected_version=effect.version,
                lease_guard=guard,
                effect_fingerprint=effect.content_fingerprint(),
                workspace_ref=task.repository,
                policy_version=self.gateway.policy.version,
                config_version=config_version,
                policy_decision=current_decision.value,
                configured_rules=self.gateway.policy.rules,
                current_evaluation=current_preparation.policy_evaluation,
                expected_input_sequence=expected_input_sequence,
            )
            approval_consumed = claimed_effect.approval_consumed
            self._lease.assert_owned()
            try:
                assert_file_preconditions(effect, self.gateway)
            except ValueError as exc:
                yield from self._ordered_settlement(staged)
                result = ToolResult(
                    call_id=call.id,
                    tool_name=call.name,
                    success=False,
                    error_kind=ErrorKind.EXECUTION_ERROR,
                    output=str(exc),
                    failure=exc.failure if isinstance(exc, ToolContractError) else None,
                )
                self.gateway.history.append(result)
                return ToolExecutionReceipt(
                    result=self.commit_claimed_effect(claimed_effect, executable_call, result),
                    call_id=call.id,
                    effect_id=None if effect is None else effect.id,
                    replayed=False,
                )
        if task.execution.legacy_limits_enforced and self._memory.has_read_call(call):
            yield from self._ordered_settlement(staged)
            raw_path = call.arguments.get("path")
            path = raw_path if isinstance(raw_path, str) else "the requested path"
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=True,
                output=(
                    f"Skipped duplicate read of unchanged file {path}. "
                    "Use the earlier observation in memory and continue the active plan."
                ),
            )
            self.gateway.history.append(result)
            if self.state_store is not None:
                if claimed_effect is not None:
                    self.commit_claimed_effect(claimed_effect, executable_call, result)
                else:
                    self.state_store.record_tool_call(
                        task.id, call, result, lease_guard=self._lease.lease_guard()
                    )
            payload = {
                "call": call.model_dump(mode="json"),
                "result": result.model_dump(mode="json"),
                "skipped_duplicate_read": True,
            }
            self._emit("tool.completed", task, payload)
            self._emit(
                "tool.duplicate_read_skipped",
                task,
                {"call_id": call.id, "path": path},
            )
            return ToolExecutionReceipt(
                result=result,
                call_id=call.id,
                effect_id=None if effect is None else effect.id,
                replayed=False,
            )
        self.gateway.context.prepared_mutation = None
        self.gateway.context.raw_history_capture = None
        self.gateway.context.effect_id = None if claimed_effect is None else claimed_effect.id
        try:
            if staged:
                result = yield from (
                    self.gateway.execute_claimed_staged(
                        task.id,
                        executable_call,
                        approval_consumed=approval_consumed,
                        staged=True,
                    )
                    if claimed_effect is not None
                    else self.gateway.execute_staged(task.id, call)
                )
            else:
                result = (
                    self.gateway.execute_claimed(
                        task.id,
                        executable_call,
                        approval_consumed=approval_consumed,
                    )
                    if claimed_effect is not None
                    else self.gateway.execute(task.id, call)
                )
        finally:
            self.gateway.context.effect_id = None
        self._lease.assert_owned()
        mutation = self.gateway.context.prepared_mutation if result.success else None
        history_capture = self.gateway.context.raw_history_capture
        try:
            if self.state_store is not None:
                if claimed_effect is not None:
                    self.commit_claimed_effect(
                        claimed_effect,
                        executable_call,
                        result,
                        mutation=mutation,
                        history_capture=history_capture,
                    )
                elif (
                    task.execution.append_only_optimization == "layered_v1"
                    or task.execution.tool_contract_version == "recovery_v1"
                ):
                    self.state_store.commit_tool_result(
                        task.id,
                        call,
                        result,
                        lease_guard=self._lease.lease_guard(),
                        mutation=mutation,
                        history_capture=history_capture,
                    )
                else:
                    self.state_store.record_tool_call(
                        task.id, call, result, lease_guard=self._lease.lease_guard()
                    )
        except Exception:
            if self.gateway.history and self.gateway.history[-1] == result:
                self.gateway.history.pop()
            self.gateway.context.prepared_mutation = None
            self.gateway.context.raw_history_capture = None
            raise
        if mutation is not None and mutation.next_plan is not None:
            if (
                task.execution.legacy_limits_enforced
                and mutation.changed
                and self.gateway.context.requires_replan
            ):
                self.gateway.context.replan_count += 1
            committed = (
                mutation.next_plan
                if self.state_store is None
                else self.state_store.get_task(task.id).plan
            )
            task.plan = committed
            self.gateway.context.plan = committed
            self.gateway.context.requires_replan = False
        elif result.success and call.name == "update_plan":
            # The legacy in-memory tool has no prepared mutation transaction.
            task.plan = self.gateway.context.plan
        if mutation is not None:
            self._emit(
                "tool.completed",
                task,
                {
                    "call": call.model_dump(mode="json"),
                    "result": result.model_dump(mode="json"),
                    "committed": True,
                },
            )
        self.gateway.context.prepared_mutation = None
        self.gateway.context.raw_history_capture = None
        return ToolExecutionReceipt(
            result=result,
            call_id=call.id,
            effect_id=None if effect is None else effect.id,
            replayed=False,
        )

    def _ordered_settlement(self, staged: bool) -> Continuation[None]:
        # Admission can become stale before revalidation. Early receipts must
        # wait just like gateway results, before any history or store mutation.
        if staged:
            yield FinishReady()
            self._lease.assert_owned()

    def can_dispatch_read(
        self,
        task: Task,
        call: ToolCall,
        effect: Effect | None,
        reserved: int,
    ) -> bool:
        if not self.gateway.parallel_safe(call):
            return False
        if task.execution.legacy_limits_enforced and (
            self._memory.has_read_call(call) or self._memory.is_known_failed_action(call)
        ):
            return False
        if self.state_store is not None:
            if self.state_store.get_tool_result(task.id, call.id) is not None:
                return False
            if effect is not None and (
                effect.status is not EffectStatus.PREPARED
                or effect.preparation_failure is not None
                or effect.approval_id is not None
                or effect.retry_of_effect_id is not None
            ):
                return False
        limit = task.budget.max_logical_tool_calls
        if limit is None and task.execution.exploration_policy == "bounded_v1":
            limit = 40
        if limit is not None:
            results = (
                self.state_store.list_tool_results(task.id)
                if self.state_store is not None
                else self.gateway.history
            )
            if len({r.call_id for r in results}) + reserved >= limit:
                return False
        prepared = self.gateway.prepare_call(task.id, call)
        return prepared.error is None and prepared.policy_result.decision is PolicyDecision.ALLOW

    def committed_failure_statistics(self, task: Task) -> ResultDecision:
        """Reconcile logical failure totals from receipts, excluding recovery placeholders."""
        if self.state_store is None:
            results = {result.call_id: result for result in self.gateway.history}
        else:
            effects = {e.provider_call_id: e for e in self.state_store.list_effects(task.id)}
            results = {
                call.id: result
                for call, result in self.state_store.list_committed_tool_calls(task.id)
                if not self.is_recovery_observation(effects.get(call.id))
            }
        decision = ResultDecision(0, {})
        facts = PolicyFacts.from_task(task)
        for result in results.values():
            if not result.success:
                decision = observe_result(
                    facts, result, decision.failures, decision.repeated_errors
                )
        return decision

    def reportable_results(self) -> list[ToolResult]:
        if self.gateway.context.legacy_limits_enforced:
            return self.gateway.history
        excluded = set()
        if self.state_store is not None:
            excluded = {
                effect.provider_call_id
                for effect in self.state_store.list_effects(self.gateway.context.task_id)
                if self.is_recovery_retry_placeholder(effect)
            }
        return list(
            {
                result.call_id: result
                for result in self.gateway.history
                if result.call_id not in excluded
            }.values()
        )

    def replay_recovery_results(self, task: Task) -> bool:
        """Advance the independent cursor from durable results after a crash."""

        if self.state_store is None:
            return False
        effects = {item.provider_call_id: item for item in self.state_store.list_effects(task.id)}
        limit_reached = False
        for call, result in self.state_store.list_committed_tool_calls(task.id):
            if call.id in self._recovery.counted_call_ids or (
                not task.execution.legacy_limits_enforced
                and self.is_recovery_retry_placeholder(effects.get(call.id))
            ):
                continue
            if self.observe_recovery_result(task, call, result, effects.get(call.id)):
                limit_reached = True
        return limit_reached

    def observe_recovery_result(
        self,
        task: Task,
        call: ToolCall,
        result: ToolResult,
        effect: Effect | None,
    ) -> bool:
        if call.id in self._recovery.counted_call_ids or self.is_recovery_observation(effect):
            return False
        resource_version = result.resource_version
        if result.failure is not None and result.failure.details.kind in {"file", "edit_match"}:
            resource_version = result.failure.details.file_sha256
        file_changed = False
        if result.success and effect is not None and effect.file_preconditions:
            file_changed = any(
                item.original_sha256 != item.target_sha256 for item in effect.file_preconditions
            )
            resource_version = effect.file_preconditions[-1].target_sha256
        evidence = RecoveryEvidenceV1(
            result_ref=f"history:{history_id(task.id, f'tool-result:{call.id}')}",
            resource_version=resource_version,
            file_changed=file_changed,
        )
        self._recovery, events = observe_committed_result(
            self._recovery,
            call,
            result,
            evidence,
            max_repeated_errors=task.budget.max_repeated_errors
            if task.execution.legacy_limits_enforced
            else None,
        )
        for event in events:
            self._emit("tool_recovery." + event.kind, task, event.model_dump(mode="json"))
        return any(event.kind == "retry_limit_reached" for event in events)

    def block_repeated_effect(self, task: Task, call: ToolCall) -> ToolResult:
        if not self._memory.initialized:
            raise RuntimeError("episodic memory is unavailable")
        result = ToolResult(
            call_id=call.id,
            tool_name=call.name,
            success=False,
            error_kind=ErrorKind.NO_PROGRESS,
            output="blocked exact repetition of an unresolved failed action",
        )
        self.gateway.history.append(result)
        self.gateway.context.requires_replan = True
        if self.state_store is not None:
            self.state_store.record_tool_call(
                task.id, call, result, lease_guard=self._lease.lease_guard()
            )
        self._emit(
            "tool.completed",
            task,
            {
                "call": call.model_dump(mode="json"),
                "result": result.model_dump(mode="json"),
                "blocked_by_episodic_memory": True,
            },
        )
        self._emit(
            "episode.repeat_blocked",
            task,
            {
                "call_id": call.id,
                "tool_name": call.name,
                "action_fingerprint": self._memory.action_fingerprint(call),
            },
        )
        return result

    def validate_claimed_call(self, task_id: str, call: ToolCall) -> bool:
        self._lease.assert_owned()
        if self.state_store is None:
            return False
        return any(
            effect.provider_call_id == call.id
            and effect.tool_name == call.name
            and effect.status is EffectStatus.EXECUTING
            and effect.approval_consumed
            and effect.arguments_fingerprint == arguments_fingerprint(call.arguments)
            for effect in self.state_store.list_effects(task_id)
        )

    def settle_unexecuted_effect(
        self,
        effect: Effect,
        call: ToolCall,
        result: ToolResult,
        *,
        status: EffectStatus = EffectStatus.DENIED,
    ) -> Effect:
        if self.state_store is None:
            return effect.model_copy(update={"status": status})
        guard = self._lease.lease_guard()
        if guard is None:
            raise LeaseLost(effect.task_id)
        return self.state_store.settle_unexecuted_effect(
            effect.id,
            status=status,
            expected_version=effect.version,
            call=call,
            result=result,
            lease_guard=guard,
        )

    def close_interrupted_calls(self, task: Task, effects: list[Effect], allowed: set[str]) -> None:
        """Close only unapproved siblings while the bound approval is handled normally."""
        for effect in effects:
            if effect.id in allowed or effect.status not in {
                EffectStatus.PREPARED,
                EffectStatus.WAITING_FOR_APPROVAL,
            }:
                continue
            call = ToolCall(
                id=effect.provider_call_id,
                name=effect.tool_name,
                arguments=effect.arguments_summary,
            )
            result = self.gateway.observe_unexecuted(
                task.id,
                call,
                "Interrupted before claim. The original tool call was not executed.",
                effect_status=EffectStatus.CANCELLED.value,
                next_action="replan_with_latest_requirements",
            )
            self.settle_unexecuted_effect(effect, call, result, status=EffectStatus.CANCELLED)

    def cancel_pending(self, task: Task, reason: str) -> None:
        """Close every unclaimed Provider call before ending or revising work."""

        if self.state_store is None:
            return
        for effect in self.state_store.list_effects(task.id):
            if effect.status not in {
                EffectStatus.PREPARED,
                EffectStatus.WAITING_FOR_APPROVAL,
                EffectStatus.DENIED,
            }:
                continue
            if effect.result_ref is not None:
                continue
            call = ToolCall(
                id=effect.provider_call_id,
                name=effect.tool_name,
                arguments=effect.arguments_summary,
            )
            status = (
                EffectStatus.DENIED
                if effect.status is EffectStatus.DENIED
                else EffectStatus.CANCELLED
            )
            result = self.gateway.observe_unexecuted(
                task.id,
                call,
                reason,
                effect_status=status.value,
                next_action="await_updated_requirements",
            )
            self.settle_unexecuted_effect(
                effect,
                call,
                result,
                status=status,
            )

    def reconcile(self, task: Task) -> Task:
        """Resolve interrupted Effects without invoking a tool backend."""

        if self.state_store is None:
            return task
        guard = self._lease.lease_guard()
        if guard is None:
            raise LeaseLost(task.id)
        current_task = task
        for effect in self.state_store.list_effects(task.id):
            if effect.status is EffectStatus.UNKNOWN and not (
                effect.builtin_file_read and self.gateway.is_builtin_file_read(effect.tool_name)
            ):
                if self.state_store.get_recovery_disposition_for_effect(effect.id) is not None:
                    continue
                _, current_task = self.state_store.mark_effect_unknown(
                    effect.id,
                    expected_version=effect.version,
                    evidence=effect.reconciliation_evidence,
                    lease_guard=guard,
                )
                return current_task
            if effect.status not in {EffectStatus.EXECUTING, EffectStatus.UNKNOWN}:
                continue
            persisted_result = self.state_store.get_tool_result(task.id, effect.provider_call_id)
            reconciliation = reconcile_effect(
                effect,
                self.gateway,
                persisted_result=persisted_result,
            )
            if reconciliation.outcome is ReconcileOutcome.CONFIRMED_RESULT:
                result = reconciliation.result
                if result is None:
                    raise RuntimeError("confirmed Effect reconciliation has no result")
                call = ToolCall(
                    id=effect.provider_call_id,
                    name=effect.tool_name,
                    arguments=effect.arguments_summary,
                )
                status = EffectStatus.SUCCEEDED if result.success else EffectStatus.FAILED
                terminal = effect.model_copy(
                    update={
                        "status": status,
                        "reconciliation_evidence": reconciliation.evidence,
                    }
                )
                reference = f"tool-result:{effect.task_id}:{effect.provider_call_id}"
                self.state_store.commit_effect(
                    terminal,
                    expected_version=effect.version,
                    result_ref=reference,
                    observation_ref=reference,
                    lease_guard=guard,
                    call=None if persisted_result is not None else call,
                    result=None if persisted_result is not None else result,
                )
                if all(item.call_id != result.call_id for item in self.gateway.history):
                    self.gateway.history.append(result)
                self._emit(
                    "effect.reconciled",
                    current_task,
                    {
                        "effect_id": effect.id,
                        "outcome": reconciliation.outcome.value,
                        "evidence": reconciliation.evidence,
                    },
                )
                continue
            if reconciliation.outcome is ReconcileOutcome.RECOVERY_REQUIRED:
                _, current_task = self.state_store.mark_effect_unknown(
                    effect.id,
                    expected_version=effect.version,
                    evidence=reconciliation.evidence,
                    lease_guard=guard,
                )
                self._emit(
                    "effect.recovery_required",
                    current_task,
                    {
                        "effect_id": effect.id,
                        "outcome": reconciliation.outcome.value,
                        "evidence": reconciliation.evidence,
                    },
                )
                return current_task
        return current_task

    def commit_claimed_effect(
        self,
        effect: Effect,
        call: ToolCall,
        result: ToolResult,
        *,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
    ) -> ToolResult:
        if self.state_store is None:
            return result
        guard = self._lease.lease_guard()
        if guard is None:
            raise LeaseLost(effect.task_id)
        status = EffectStatus.SUCCEEDED if result.success else EffectStatus.FAILED
        terminal = effect.model_copy(update={"status": status})
        reference = f"tool-result:{effect.task_id}:{call.id}"
        if (
            self.gateway.context.layered_context
            or self.gateway.context.tool_contract_version == "recovery_v1"
        ):
            self.state_store.commit_effect(
                terminal,
                expected_version=effect.version,
                result_ref=reference,
                observation_ref=reference,
                lease_guard=guard,
                call=call,
                result=result,
                mutation=mutation,
                history_capture=history_capture,
            )
        else:
            self.state_store.commit_effect(
                terminal,
                expected_version=effect.version,
                result_ref=reference,
                observation_ref=reference,
                lease_guard=guard,
                call=call,
                result=result,
            )
        return result

    def persisted_response_step(self, task_id: str, step_index: int) -> AgentStep | None:
        if self.state_store is None:
            return None
        return next(
            (
                step
                for step in self.state_store.list_steps(task_id)
                if step.index == step_index and step.model_response is not None
            ),
            None,
        )

    def prepare_response(
        self,
        task: Task,
        step: AgentStep,
        response: ModelResponse,
    ) -> tuple[AgentStep, list[Effect]]:
        return persist_model_response_batch(task, step, response, self.gateway)

    def materialize_recovery_retry_step(
        self,
        task: Task,
        step_index: int,
    ) -> AgentStep | None:
        if self.state_store is None:
            return None
        retry = next(
            (
                effect
                for effect in self.state_store.list_effects(task.id)
                if effect.retry_of_effect_id is not None
                and effect.status is EffectStatus.PREPARED
                and (
                    (
                        disposition := self.state_store.get_recovery_disposition_for_effect(
                            effect.retry_of_effect_id
                        )
                    )
                    is not None
                    and disposition.kind is RecoveryDispositionKind.CREATE_RETRY
                    and disposition.retry_effect_id == effect.id
                )
            ),
            None,
        )
        if retry is None:
            return None
        call = ToolCall(
            id=retry.provider_call_id,
            name=retry.tool_name,
            arguments=retry.arguments_summary,
        )
        response = ModelResponse(
            content="Execute the explicitly requested recovery retry.",
            tool_calls=[call],
        )
        step = AgentStep(
            id=retry.step_id,
            task_id=task.id,
            index=step_index,
            status=StepStatus.RUNNING,
            consumed_input_sequence=(
                self.state_store.get_checkpoint(task.id).consumed_input_sequence
            ),
            model_response=response.model_dump(mode="json"),
            effect_ids=[retry.id],
            started_at=utc_now(),
        )
        self.state_store.prepare_effect_batch(
            step,
            [retry],
            expected_version=task.version,
            lease_guard=self._lease.lease_guard(),
        )
        self._emit(
            "effect.retry_materialized",
            task,
            {"effect_id": retry.id, "retry_of_effect_id": retry.retry_of_effect_id},
        )
        return step

    def is_recovery_observation(self, effect: Effect | None) -> bool:
        """These receipts close the protocol pair without reporting a backend failure."""
        return (
            effect is not None
            and effect.reconciliation_evidence.get("source") == "read_output_unavailable"
        ) or self.is_recovery_retry_placeholder(effect)

    def is_recovery_retry_placeholder(self, effect: Effect | None) -> bool:
        if effect is None or effect.status is not EffectStatus.UNKNOWN or self.state_store is None:
            return False
        disposition = self.state_store.get_recovery_disposition_for_effect(effect.id)
        return disposition is not None and disposition.kind is RecoveryDispositionKind.CREATE_RETRY

    def effects_for_step(self, step: AgentStep) -> list[Effect]:
        if self.state_store is None:
            return []
        effects = {effect.id: effect for effect in self.state_store.list_effects(step.task_id)}
        replacements = {
            effect.supersedes_effect_id: effect
            for effect in effects.values()
            if effect.supersedes_effect_id is not None
        }
        result = []
        for effect_id in step.effect_ids:
            current = effects[effect_id]
            visited: set[str] = set()
            while current.id in replacements:
                if current.id in visited:
                    raise ValueError("cyclic approval replacement chain")
                visited.add(current.id)
                current = replacements[current.id]
            result.append(current)
        return result
