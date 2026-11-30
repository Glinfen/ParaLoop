"""Publish model inputs, tool receipts, checkpoints and final results through one writer."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, TypedDict

from patchloop.context.mutations import PreparedTaskMutation
from patchloop.context.runtime_contracts import ContextRuntimeSnapshot
from patchloop.domain import (
    AgentStep,
    ErrorKind,
    Task,
    ToolCall,
    ToolResult,
    utc_now,
)
from patchloop.execution.model_call_contracts import ModelAccountingState
from patchloop.execution.models import (
    Effect,
    EffectStatus,
    ExecutionFacts,
    ExecutionLease,
    FileEffectPrecondition,
)
from patchloop.execution.policy import PolicyEvaluation, PolicyRule
from patchloop.execution.tool_feedback import ToolRecoveryStateV1
from patchloop.memory.runtime import MemoryRuntimeSnapshot
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
    ProviderRequestRecord,
    RequestHistory,
    RuntimeStore,
)
from patchloop.prompt_cache.coordinator import PromptCacheCheckpointFields
from patchloop.providers.base import ModelMessage, ToolSpec
from patchloop.session.models import Session
from patchloop.workspace.ownership import NativeInputConflict

if TYPE_CHECKING:
    from patchloop.agent_loop.contracts import StepProgress
    from patchloop.workspace.models import ChangeRecord


class _EffectCommitOptions(TypedDict, total=False):
    mutation: PreparedTaskMutation
    history_capture: tuple[str, bool, int]
    workspace_change: ChangeRecord


class CheckpointAcceptedPort(Protocol):
    def accept_committed(self, checkpoint: RuntimeCheckpoint) -> None: ...


class CheckpointStore(RuntimeStore, Protocol):
    def start_task_checkpoint(
        self, task: Task, checkpoint: RuntimeCheckpoint, *, lease_guard: LeaseGuard | None
    ) -> Task: ...

    def save_checkpoint(
        self, checkpoint: RuntimeCheckpoint, *, lease_guard: LeaseGuard | None = None
    ) -> None: ...

    def update_task(
        self,
        task: Task,
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> Task: ...

    def complete_task(
        self, task: Task, step: AgentStep, summary: str, *, lease_guard: LeaseGuard | None
    ) -> Task: ...

    def record_step(self, step: AgentStep, *, lease_guard: LeaseGuard | None = None) -> None: ...

    def get_session(self, session_id: str) -> Session: ...


class SessionWriter:
    def __init__(self, store: CheckpointStore | None, lease: ExecutionLease) -> None:
        self.state_store = store
        self._lease = lease
        self.accepted: CheckpointAcceptedPort | None = None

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

    def commit_claimed_effect(
        self,
        effect: Effect,
        call: ToolCall,
        result: ToolResult,
        *,
        edit_snapshot: FileEffectPrecondition | None = None,
        workspace_change: ChangeRecord | None = None,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
    ) -> ToolResult:
        if self.state_store is None:
            return result
        guard = self._lease.lease_guard()
        if guard is None:
            raise LeaseLost(effect.task_id)
        status = EffectStatus.SUCCEEDED if result.success else EffectStatus.FAILED
        terminal = effect.model_copy(
            update={
                "status": status,
                "edit_snapshot": edit_snapshot if result.success else None,
            }
        )
        reference = f"tool-result:{effect.task_id}:{call.id}"
        options: _EffectCommitOptions = {}
        if mutation is not None:
            options["mutation"] = mutation
        if history_capture is not None:
            options["history_capture"] = history_capture
        if workspace_change is not None:
            options["workspace_change"] = workspace_change
        try:
            self.state_store.commit_effect(
                terminal,
                expected_version=effect.version,
                result_ref=reference,
                observation_ref=reference,
                lease_guard=guard,
                call=call,
                result=result,
                **options,
            )
        except NativeInputConflict as exc:
            # Keep the actual tool observation consistent with the receipt delivered to the model.
            result.success = False
            result.error_kind = ErrorKind.EXECUTION_ERROR
            result.output = f"{exc}. No files installed. Inspect get_diff before editing again."
            result.additional_contexts = []
            self.state_store.commit_effect(
                effect.model_copy(update={"status": EffectStatus.FAILED}),
                expected_version=effect.version,
                result_ref=reference,
                observation_ref=reference,
                lease_guard=guard,
                call=call,
                result=result,
            )
        return result

    def begin_provider_request(
        self,
        record: ProviderRequestRecord,
        *,
        lease_guard: LeaseGuard,
        request_history: RequestHistory | None = None,
        explicit_retry: bool = False,
    ) -> ProviderRequestRecord:
        if self.state_store is None:
            raise RuntimeError("request publication needs a session store")
        return self.state_store.begin_provider_request(
            record,
            lease_guard=lease_guard,
            request_history=request_history,
            explicit_retry=explicit_retry,
        )

    def claim_tool(
        self,
        task: Task,
        effect: Effect,
        *,
        policy_version: str,
        config_version: str,
        decision: str,
        rules: tuple[PolicyRule, ...],
        evaluation: PolicyEvaluation | None,
        input_sequence: int | None,
    ) -> Effect:
        guard = self._lease.lease_guard()
        if self.state_store is None or guard is None:
            raise LeaseLost(task.id)
        return self.state_store.claim_effect(
            effect.id,
            expected_version=effect.version,
            lease_guard=guard,
            effect_fingerprint=effect.content_fingerprint(),
            workspace_ref=task.repository,
            policy_version=policy_version,
            config_version=config_version,
            policy_decision=decision,
            configured_rules=rules,
            current_evaluation=evaluation,
            expected_input_sequence=input_sequence,
        )

    def build_initial(
        self,
        task: Task,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        *,
        consumed_input_sequence: int,
        context_fields: PromptCacheCheckpointFields,
        memory: MemoryRuntimeSnapshot,
        context_config_hash: str | None,
        context_history_cursor: int | None,
    ) -> RuntimeCheckpoint:
        return RuntimeCheckpoint.model_validate(
            {
                "capabilities": task.execution.enabled_capabilities,
                "tool_recovery_policy": task.execution.tool_recovery_policy,
                "tool_contract_version": task.execution.tool_contract_version,
                "task_id": task.id,
                "session_id": task.session_id,
                "consumed_input_sequence": consumed_input_sequence,
                "event_sequence": self.current_event_sequence(task),
                "next_step_index": 0,
                "messages": messages,
                "tool_specifications": specifications,
                "context_config_hash": context_config_hash,
                "context_history_cursor": context_history_cursor,
                **context_fields,
                "plan": task.plan,
                **memory.checkpoint_fields(),
            }
        )

    @staticmethod
    def execution_fields(
        task: Task,
        execution: ExecutionFacts,
        memory: MemoryRuntimeSnapshot,
        recovery: ToolRecoveryStateV1,
        exploration: dict[str, object],
        event_sequence: int,
    ) -> dict[str, object]:
        return {
            "capabilities": task.execution.enabled_capabilities,
            "tool_contract_version": task.execution.tool_contract_version,
            "tool_recovery_policy": task.execution.tool_recovery_policy,
            "exploration_state": dict(exploration),
            "tool_recovery_state": recovery
            if task.execution.tool_contract_version == "recovery_v1"
            or not task.execution.legacy_limits_enforced
            else None,
            "plan": execution.plan,
            "requires_replan": execution.requires_replan
            if task.execution.legacy_limits_enforced
            else False,
            "replan_count": execution.replan_count if task.execution.legacy_limits_enforced else 0,
            "change_snapshot": execution.change_snapshot,
            "tool_history": execution.tool_history,
            "event_sequence": event_sequence,
            **memory.checkpoint_fields(),
        }

    def build_checkpoint(
        self,
        task: Task,
        progress: StepProgress,
        *,
        context: ContextRuntimeSnapshot,
        accounting: ModelAccountingState,
        execution: ExecutionFacts,
        memory: MemoryRuntimeSnapshot,
        recovery: ToolRecoveryStateV1,
        exploration: dict[str, object],
    ) -> RuntimeCheckpoint:
        return RuntimeCheckpoint.model_validate(
            {
                **context.checkpoint_fields(),
                **accounting.checkpoint_fields(),
                "capabilities": task.execution.enabled_capabilities,
                "task_id": task.id,
                "session_id": task.session_id,
                "next_step_index": progress.next_step_index,
                "consumed_input_sequence": progress.consumed_input_sequence,
                "pending_effect_ids": list(progress.pending_effect_ids),
                "pending_model_request_step": progress.pending_model_request_step,
                "pending_provider_request_id": progress.pending_provider_request_id,
                "previous_fingerprint": progress.previous_fingerprint,
                "repeated_actions": progress.repeated_actions,
                "repeated_errors": dict(progress.repeated_errors),
                "tool_failures": progress.tool_failures,
                "elapsed_seconds": progress.elapsed_seconds,
                **self.execution_fields(
                    task,
                    execution,
                    memory,
                    recovery,
                    exploration,
                    self.current_event_sequence(task),
                ),
            }
        )

    def persist_task(self, task: Task) -> None:
        if self.state_store is not None:
            updated = self.state_store.update_task(
                task,
                expected_version=task.version,
                lease_guard=self._lease.lease_guard(),
            )
            object.__setattr__(task, "version", updated.version)

    def save_checkpoint(self, checkpoint: RuntimeCheckpoint) -> None:
        if self.state_store is not None:
            self.state_store.save_checkpoint(checkpoint, lease_guard=self._lease.lease_guard())
        if self.accepted is not None:
            self.accepted.accept_committed(checkpoint)

    def close_step(
        self, step: AgentStep, checkpoint: RuntimeCheckpoint, *, repair_tail: bool = False
    ) -> None:
        self.save_checkpoint(
            checkpoint.model_copy(update={"closing_step": step, "repair_tail": repair_tail})
        )

    def start_task_checkpoint(self, task: Task, checkpoint: RuntimeCheckpoint) -> None:
        if self.state_store is not None:
            stored = self.state_store.start_task_checkpoint(
                task,
                checkpoint,
                lease_guard=self._lease.lease_guard(),
            )
            task.version = stored.version
        if self.accepted is not None:
            self.accepted.accept_committed(checkpoint)

    def complete_task(self, task: Task, step: AgentStep, summary: str) -> Task:
        if self.state_store is None:
            return task
        return self.state_store.complete_task(
            task, step, summary, lease_guard=self._lease.lease_guard()
        )

    def record_step(self, step: AgentStep) -> None:
        if self.state_store is not None:
            self.state_store.record_step(step, lease_guard=self._lease.lease_guard())

    def current_event_sequence(self, task: Task) -> int:
        if self.state_store is None or task.session_id is None:
            return 0
        return self.state_store.get_session(task.session_id).event_sequence

    @staticmethod
    def account_response(
        state: RuntimeCheckpoint,
        accounting: ModelAccountingState,
        elapsed_seconds: float,
    ) -> RuntimeCheckpoint:
        return state.model_copy(
            update={
                "input_tokens": accounting.input_tokens,
                "output_tokens": accounting.output_tokens,
                "cost_usd": accounting.cost_usd,
                "accounted_model_response_steps": list(accounting.accounted_model_response_steps),
                "accounted_provider_request_ids": list(accounting.accounted_provider_request_ids),
                "accounted_provider_attempt_ids": list(accounting.accounted_provider_attempt_ids),
                "provider_requests": accounting.provider_requests,
                "provider_attempts": accounting.provider_attempts,
                "unknown_usage_attempts": accounting.unknown_usage_attempts,
                "unknown_model_usage_steps": list(accounting.unknown_model_usage_steps),
                "cost_status": accounting.cost_status,
                "reserved_cost_usd": accounting.reserved_cost_usd,
                "elapsed_seconds": elapsed_seconds,
                "updated_at": utc_now(),
            }
        )


class ContextCommitAdapter:
    """Merge into the latest advance checkpoint without exposing it to context.

    Runtime supplies its existing checkpoint persistence operation, so lease and
    publication validation remain inside the same store transaction. A failed
    save never becomes the next merge base.
    """

    def __init__(
        self,
        base: RuntimeCheckpoint,
        *,
        save: Callable[[RuntimeCheckpoint], None],
        load: Callable[[], RuntimeCheckpoint],
        accounting: Callable[[], ModelAccountingState],
        has_new_input: Callable[[int], bool],
        refresh_execution: Callable[[RuntimeCheckpoint], RuntimeCheckpoint] | None = None,
    ) -> None:
        self._base = base.model_copy(deep=True)
        self._save = save
        self._load = load
        self._accounting = accounting
        self._has_new_input = has_new_input
        self._refresh_execution = refresh_execution

    def accept_committed(self, checkpoint: RuntimeCheckpoint) -> None:
        """Called by execution only after its checkpoint commit succeeds."""
        if checkpoint.task_id != self._base.task_id:
            raise ValueError("context commit cannot switch tasks")
        self._base = checkpoint.model_copy(deep=True)

    @property
    def checkpoint(self) -> RuntimeCheckpoint:
        """Execution-only view, intentionally absent from ContextCommitPort."""
        return self._base.model_copy(deep=True)

    def save_context(
        self,
        snapshot: ContextRuntimeSnapshot,
        *,
        elapsed_seconds: float,
    ) -> ContextRuntimeSnapshot:
        base = (
            self._base
            if self._refresh_execution is None
            else self._refresh_execution(self._base.model_copy(deep=True))
        )
        updated = RuntimeCheckpoint.model_validate(
            {
                **base.model_dump(),
                **ContextRuntimeSnapshot.from_checkpoint_fields(
                    snapshot.checkpoint_fields()
                ).checkpoint_fields(),
                **self._accounting().checkpoint_fields(),
                "elapsed_seconds": max(base.elapsed_seconds, elapsed_seconds),
                "updated_at": utc_now(),
            }
        )
        self._save(updated)
        self.accept_committed(updated)
        return ContextRuntimeSnapshot.from_checkpoint_fields(updated.model_dump())

    def load_context(self) -> ContextRuntimeSnapshot:
        committed = self._load()
        self.accept_committed(committed)
        return ContextRuntimeSnapshot.from_checkpoint_fields(committed.model_dump())

    def has_new_input(self, after_sequence: int) -> bool:
        return self._has_new_input(after_sequence)
