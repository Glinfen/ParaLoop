"""Single checkpoint mapping and durable-write adapter.

build_checkpoint consumes detached owner snapshots without writing. save_checkpoint
commits through Store before notifying its accepted port; failures never advance
the context merge base. Task/step writes retain their original transactions and
version synchronization. No second authoritative checkpoint is cached here.
"""

from __future__ import annotations

from typing import Protocol

from patchloop.context.runtime_contracts import (
    ContextRuntimeSnapshot,
)
from patchloop.domain import (
    AgentStep,
    Task,
    utc_now,
)
from patchloop.execution.memory_runtime import MemoryRuntimeSnapshot
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.runtime_contracts import ExecutionFacts, ExecutionLease, StepProgress
from patchloop.execution.tool_recovery import ToolRecoveryStateV1
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import (
    LeaseGuard,
)
from patchloop.prompt_cache.coordinator import PromptCacheCheckpointFields
from patchloop.providers.base import ModelMessage, ToolSpec
from patchloop.session.models import Session


class CheckpointAcceptedPort(Protocol):
    def accept_committed(self, checkpoint: RuntimeCheckpoint) -> None: ...


class CheckpointStore(Protocol):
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


class ExecutionStateWriter:
    def __init__(self, store: CheckpointStore | None, lease: ExecutionLease) -> None:
        self.state_store = store
        self._lease = lease
        self.accepted: CheckpointAcceptedPort | None = None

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
                "cost_status": accounting.cost_status,
                "reserved_cost_usd": accounting.reserved_cost_usd,
                "elapsed_seconds": elapsed_seconds,
                "updated_at": utc_now(),
            }
        )
