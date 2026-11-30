"""Initialize/restore execution material and coordinate durable stopping boundaries.

Inputs are owned services and narrow assembly factories; successful entry returns
RunReady with the reconciled Task. Task transitions, reports, supersession and
checkpoint projections live here; saves always go through SessionWriter.
Preflight/schema errors, lease loss and cleanup errors retain their original
propagation. Context/model services are rebuilt at the original entry boundaries.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from typing import Protocol

from patchloop.agent_loop.contracts import RunReady, StepProgress
from patchloop.agent_loop.reporting import (
    ReportInputs,
    build_report,
    context_event_counts,
    empty_cache_usage,
)
from patchloop.agent_loop.run_policies import (
    RunPolicyState,
)
from patchloop.context import (
    ContextBudgetError,
)
from patchloop.context.bridge import ExecutionContextBridge
from patchloop.context.presentation import (
    semantic_hash,
)
from patchloop.context.prompts import layered_system_prompt, system_prompt
from patchloop.context.runtime_contracts import (
    ContextRuntimeSnapshot,
)
from patchloop.context.service import ContextService
from patchloop.domain import (
    CAPABILITY_DEFAULTS,
    AgentStep,
    ErrorKind,
    PromptCacheLayout,
    StepStatus,
    Task,
    TaskReport,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
    utc_now,
)
from patchloop.events import RuntimeEvents
from patchloop.execution.driver import RuntimeAdvance
from patchloop.execution.model_call_contracts import ModelAccountingState, ModelCallPolicy
from patchloop.execution.model_calls import ModelCallService
from patchloop.execution.models import (
    ControlKind,
    ControlRequest,
    Effect,
    EffectStatus,
)
from patchloop.execution.scope import RuntimeExecutionScope
from patchloop.execution.tool_execution import ToolExecutionService
from patchloop.memory.runtime import RuntimeMemoryAdapter
from patchloop.memory.store import MemoryStoreError
from patchloop.memory.working import (
    MemoryProjectionBudgetError,
    WorkingMemoryBudgetError,
)
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.persistence_contracts import (
    AdvanceStatus,
    CheckpointSchemaError,
    ProviderRequestStatus,
    StateConsistencyError,
)
from patchloop.prompt_cache import (
    PromptCacheCoordinator,
)
from patchloop.prompt_cache.coordinator import (
    compute_prefix_budget,
)
from patchloop.providers.base import (
    ModelMessage,
    ToolSpec,
)
from patchloop.providers.context_budget import window_budget
from patchloop.providers.contracts import (
    ProviderBinding,
    ProviderError,
    ProviderErrorKind,
    validate_context_window,
)
from patchloop.session.inputs import SessionInputService
from patchloop.session.models import Turn, TurnRole
from patchloop.session.writer import SessionWriter
from patchloop.storage import TaskNotFoundError
from patchloop.tools.gateway import ToolGateway


class RuntimeLifecycle:
    def __init__(
        self,
        *,
        gateway: ToolGateway,
        store: SQLiteStore | None,
        binding: ProviderBinding,
        provider_name: str,
        scope: RuntimeExecutionScope,
        policy: RunPolicyState,
        context: ContextService,
        calls: ModelCallService,
        events: RuntimeEvents,
        memory: RuntimeMemoryAdapter,
        tools: ToolExecutionService,
        writer: SessionWriter,
        bridge: ExecutionContextBridge,
        inputs: SessionInputService,
        new_context_service: Callable[[], ContextService],
        new_model_calls: Callable[[frozenset[str]], ModelCallService],
        model_call_policy: Callable[[Task], ModelCallPolicy],
    ) -> None:
        self.gateway = gateway
        self.state_store = store
        self.provider_binding = binding
        self._provider_name = provider_name
        self._scope = scope
        self._policy = policy
        self._context_service = context
        self._model_calls = calls
        self._emit = events
        self._events = events
        self._memory = memory
        self._tools = tools
        self._writer = writer
        self._bridge = bridge
        self._inputs = inputs
        self._create_context_service = new_context_service
        self._create_model_calls = new_model_calls
        self._model_call_policy = model_call_policy
        self._task_scope_id: str | None = None
        self._acknowledged_unknown_attempt_ids: frozenset[str] = frozenset()

    def initialize(self, task: Task) -> RunReady | Task:
        self._acknowledged_unknown_attempt_ids = frozenset()
        self._context_service = self._create_context_service()
        self._bridge.reset(self._context_service)
        validate_task_window(task, self.provider_binding)
        if task.execution.append_only_optimization == "layered_v1" and self.state_store is None:
            raise ValueError("layered_v1 requires a persistent SQLiteStore")
        if task.execution.tool_contract_version == "recovery_v1" and self.state_store is None:
            raise ValueError("recovery_v1 requires a persistent SQLiteStore")
        self.gateway.context.tool_contract_version = task.execution.tool_contract_version
        self.gateway.context.todo_policy = task.execution.todo_policy
        self.gateway.context.task_notes_policy = task.execution.task_notes_policy
        self._tools.restore()
        task.transition(TaskStatus.RUNNING)
        self._tools.reset_labels()
        reset_tool_context(task, self.gateway, self._task_scope_id)
        self._task_scope_id = task.id
        self._model_calls = self._create_model_calls(self._acknowledged_unknown_attempt_ids)
        self._scope.deadline_monotonic = None
        if task.execution.tiered_compaction is not None:
            # Task binding may have been installed by the ownership wrapper via model_copy.
            task.execution = type(task.execution).model_validate(task.execution.model_dump())
            compute_prefix_budget(
                task.budget,
                self.provider_binding,
                self.gateway.specifications(),
                max_output_tokens=self._model_calls.ordinary_output_limit(
                    self._model_call_policy(task)
                ),
                tiered_compaction=task.execution.tiered_compaction,
            )
        try:
            self._memory.initialize(task)
        except MemoryStoreError as exc:
            return self.fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        except WorkingMemoryBudgetError as exc:
            return self.fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
        messages = PromptCacheCoordinator.initial_messages(
            layered_system_prompt(
                task.execution.todo_policy,
                task.execution.task_notes_policy,
                task.execution.repair_scope_policy,
                task.execution.tool_recovery_policy,
                task.execution.code_understanding_profile,
            )
            if task.execution.append_only_optimization == "layered_v1"
            else system_prompt(
                task.execution.tool_recovery_policy, task.execution.code_understanding_profile
            ),
            self._inputs.present_user_content(task, task.goal, task.created_at),
            layout=task.execution.prompt_cache_layout,
            project_instructions=task.execution.project_instructions,
            layered=task.execution.append_only_optimization == "layered_v1",
        )
        if worker_instructions := self.gateway.context.worker_instructions:
            messages.insert(-1, ModelMessage(role="system", content=worker_instructions))
        project_message = repository_instruction_message(task, self.gateway, messages)
        if project_message is not None:
            messages.insert(len(messages) - 1, project_message)
        prefix_message_count = len(messages)
        session_history, consumed_input_sequence = self._inputs.history(task)
        messages.extend(session_history)
        if task.execution.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY:
            normalized: list[ModelMessage] = []
            self._bridge.append_messages(task, normalized, messages)
            messages = normalized
        self._context_service.bootstrap(
            self._bridge.turn_input(task),
            messages,
            self.gateway.specifications(),
            prefix_message_count=prefix_message_count,
        )
        frozen_tools = self._context_service.frozen_tools
        try:
            self._memory.ingest_initial(task)
        except MemoryStoreError as exc:
            return self.fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        if not self._memory.initialized and task.execution.append_only_optimization != "layered_v1":
            raise RuntimeError("memory manager initialization did not complete")
        state = self._writer.build_initial(
            task,
            messages,
            frozen_tools,
            consumed_input_sequence=consumed_input_sequence,
            context_fields=self._context_service.checkpoint_fields(),
            memory=self._memory.snapshot(),
            context_config_hash=self.context_identity(task, frozen_tools)
            if task.execution.append_only_optimization == "layered_v1"
            else None,
            context_history_cursor=self.state_store.get_history_cursor(task.id)
            if task.execution.append_only_optimization == "layered_v1"
            and self.state_store is not None
            else None,
        )
        self._writer.start_task_checkpoint(task, state)
        self._emit("task.started", task, {"provider": self._provider_name})
        return RunReady(task, state, restored_batch=False)

    def restore(
        self,
        task: Task,
        checkpoint: RuntimeCheckpoint,
        *,
        retry_provider_request_id: str | None = None,
    ) -> RunReady | Task:
        self._acknowledged_unknown_attempt_ids = frozenset()
        self._context_service = self._create_context_service()
        self._bridge.reset(self._context_service)
        validate_task_window(task, self.provider_binding)
        if task.status is not TaskStatus.RUNNING:
            raise ValueError(f"only a running task can resume, got {task.status}")
        if checkpoint.task_id != task.id:
            raise ValueError("checkpoint does not belong to task")
        if task.execution.append_only_optimization == "layered_v1":
            committed = task if self.state_store is None else self.state_store.get_task(task.id)
            if task.plan != committed.plan or checkpoint.plan != committed.plan:
                return self.fail_state_consistency(
                    task,
                    StateConsistencyError(
                        "resume plan state consistency conflict", task_id=task.id
                    ),
                )
        if checkpoint.capabilities != task.execution.enabled_capabilities:
            raise CheckpointSchemaError("checkpoint capability configuration mismatch")
        if checkpoint.tool_recovery_policy != task.execution.tool_recovery_policy:
            raise CheckpointSchemaError("tool recovery policy conflicts with checkpoint")
        if checkpoint.tool_contract_version != task.execution.tool_contract_version:
            raise CheckpointSchemaError("tool contract version conflicts with checkpoint")
        if task.execution.tool_contract_version == "recovery_v1" and self.state_store is None:
            raise ValueError("recovery_v1 requires a persistent SQLiteStore")
        self.gateway.context.tool_contract_version = task.execution.tool_contract_version
        self.gateway.context.todo_policy = task.execution.todo_policy
        self.gateway.context.task_notes_policy = task.execution.task_notes_policy
        self._tools.reset_labels()
        self._tools.restore(checkpoint.tool_recovery_state)
        restore_tool_context(task, checkpoint, self.gateway)
        task = self._tools.reconcile(task, checkpoint.next_step_index)
        self.gateway.context.restored_validation_call_ids.update(
            result.call_id for result in self.gateway.history
        )
        if task.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED:
            return task
        self._model_calls = self._create_model_calls(self._acknowledged_unknown_attempt_ids)
        self._model_calls.restore(
            ModelAccountingState.model_validate(checkpoint.model_dump()), task_id=task.id
        )
        pending_id = checkpoint.pending_provider_request_id
        if pending_id and self._model_calls.request_exists(pending_id):
            attempts = self._model_calls.list_attempts(pending_id)
            if attempts and attempts[-1].user_interrupted and self.state_store is not None:
                guard = self._scope.lease_guard()
                assert guard is not None
                self.state_store.invalidate_provider_request(pending_id, lease_guard=guard)
                self._model_calls.account_interrupted_request(pending_id)
                checkpoint = self._writer.account_response(
                    checkpoint, self._model_calls.snapshot(), checkpoint.elapsed_seconds
                ).model_copy(
                    update={
                        "next_step_index": checkpoint.next_step_index + 1,
                        "pending_provider_request_id": None,
                        "pending_model_request_step": None,
                    }
                )
                self._writer.save_checkpoint(checkpoint)
        controlled = self.apply_pending_control(task)
        if controlled is not None:
            return controlled
        if retry_provider_request_id is not None:
            if (
                checkpoint.pending_provider_request_id != retry_provider_request_id
                or checkpoint.pending_effect_ids
            ):
                raise ValueError("explicit retry does not match the paused checkpoint")
            if self._inputs.pending(task, checkpoint.consumed_input_sequence):
                raise ValueError(
                    "new session input supersedes this request; resume without a retry ID"
                )
            if any(
                limit is not None
                for limit in (
                    task.budget.max_cost_usd,
                    task.budget.max_input_tokens,
                    task.budget.max_output_tokens,
                )
            ):
                raise ValueError(
                    "explicit unknown-usage retry requires uncapped cumulative budgets"
                )
            self._acknowledged_unknown_attempt_ids = self._model_calls.authorize_request_retry(
                retry_provider_request_id,
                task_id=task.id,
            )
        reconciled = reconcile_pending_model_request(
            task,
            checkpoint,
            self._model_calls,
            self._tools,
            has_store=self.state_store is not None,
            events=self._events,
        )
        if reconciled is not checkpoint:
            self._writer.save_checkpoint(reconciled)
        checkpoint = reconciled
        self._model_calls.restore(
            ModelAccountingState.model_validate(checkpoint.model_dump()), task_id=task.id
        )
        declared = self.gateway.specifications()
        frozen = checkpoint.tool_specifications
        prefix = checkpoint.append_only_state
        if (
            self.state_store
            and frozen is not None
            and prefix
            and prefix.last_submitted_tool_fingerprint
        ):
            expected = prefix.last_submitted_tool_fingerprint
            if semantic_hash([tool.model_dump(mode="json") for tool in frozen]) != expected:
                # A stored description may have been redacted. Rehydrate only an
                # exact historical declaration, in its original position.
                registered = {tool.name: tool for tool in declared}
                candidate = []
                for stored in frozen:
                    live = registered.get(stored.name)
                    if (
                        live is not None
                        and self.state_store.continuation_codec.to_storage(live) == stored
                    ):
                        candidate.append(live)
                    else:
                        candidate.append(stored)
                if semantic_hash([tool.model_dump(mode="json") for tool in candidate]) == expected:
                    checkpoint = checkpoint.model_copy(update={"tool_specifications": candidate})
        self._context_service.restore(
            self._bridge.turn_input(task),
            ContextRuntimeSnapshot.from_checkpoint_fields(checkpoint.model_dump()),
            declared,
        )
        pending_compaction = checkpoint.pending_context_compaction
        if (
            pending_compaction is not None
            and pending_compaction.tiered_state is not None
            and pending_compaction.tiered_state.config.prompt_version == "fragment_compaction_v1"
        ):
            self._emit(
                "context.framework.recovered",
                task,
                {
                    "request_id": pending_compaction.request_id,
                    "prompt_version": "fragment_compaction_v1",
                    "recovery_identity": semantic_hash(pending_compaction),
                    "phase": pending_compaction.tiered_state.phase,
                },
            )
        if task.execution.append_only_optimization == "layered_v1" and (
            checkpoint.context_config_hash
            != self.context_identity(
                task, checkpoint.tool_specifications or self.gateway.specifications()
            )
        ):
            raise CheckpointSchemaError("layered context configuration conflicts with checkpoint")
        if task.execution.append_only_optimization == "layered_v1":
            pending_id = (
                None
                if checkpoint.append_only_state is None
                else checkpoint.append_only_state.compression_request_id
            )
            intent = checkpoint.pending_context_compaction
            if intent is not None and intent.mode in {"bounded_history_v1", "tiered_dialogue_v1"}:
                if pending_id is not None:
                    raise CheckpointSchemaError(
                        "bounded compression conflicts with full source request"
                    )
            elif (intent is None) != (pending_id is None) or (
                intent is not None and intent.request_id != pending_id
            ):
                raise CheckpointSchemaError("layered compression journal conflicts with checkpoint")
            if (
                self.state_store is not None
                and checkpoint.context_history_cursor is not None
                and checkpoint.context_history_cursor > self.state_store.get_history_cursor(task.id)
            ):
                raise CheckpointSchemaError("layered history cursor is ahead of stored history")
        try:
            self._memory.restore(task, checkpoint)
        except MemoryStoreError as exc:
            return self.fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        except (ValueError, WorkingMemoryBudgetError) as exc:
            return self.fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
        self._emit(
            "task.resumed",
            task,
            {
                "next_step_index": checkpoint.next_step_index,
                "last_verified_episode_id": (self._memory.last_verified_episode_id()),
            },
        )
        old_step = self._tools.persisted_response_step(task.id, checkpoint.next_step_index)
        old_request = checkpoint.pending_provider_request_id
        stored_response = (
            old_request is not None
            and self._model_calls.request_exists(old_request)
            and self._model_calls.get_request(old_request).response is not None
        )
        return RunReady(task, checkpoint, restored_batch=old_step is not None or stored_response)

    def complete(
        self,
        task: Task,
        step: AgentStep,
        step_index: int,
        summary: str,
        *,
        completion_reason: str,
    ) -> Task:
        # Build a private proposal. Only expose its terminal state once the write commits.
        if self.state_store is not None:
            step = step.model_copy(deep=True)
        proposal = task.model_copy()
        proposal.plan = self.gateway.context.plan
        proposal.report = self.build_report(summary)
        proposal.transition(TaskStatus.COMPLETED, message=summary)
        step.status = StepStatus.COMPLETED
        step.finished_at = utc_now()
        committed = self._writer.complete_task(proposal, step, summary)
        task.plan, task.report = committed.plan, committed.report
        task.transition(TaskStatus.COMPLETED, message=committed.result)
        task.version, task.updated_at = committed.version, committed.updated_at
        assert task.report is not None
        self._emit(
            "step.completed",
            task,
            {
                "step": step_index,
                "final": True,
                "completion_reason": completion_reason,
            },
        )
        self._emit(
            "task.completed",
            task,
            {
                "result": summary,
                "completion_reason": completion_reason,
                "report": task.report.model_dump(mode="json"),
            },
        )
        return task

    def supersede_response_for_inputs(
        self,
        task: Task,
        step: AgentStep,
        calls: list[ToolCall],
        effects: list[Effect],
        turns: list[Turn],
        progress: StepProgress,
        *,
        interrupted: bool = False,
        cancellation_reason: str | None = None,
    ) -> RuntimeAdvance:
        if not turns and not interrupted and cancellation_reason is None:
            raise RuntimeError("input revision changed but no committed Turn was found")
        through_sequence = turns[-1].sequence if turns else step.consumed_input_sequence
        reason = cancellation_reason or (
            "Interrupted before claim. The original tool call was not executed."
            if interrupted
            else "Effect cancelled because newer Session input was committed before claim"
        )
        paired_call_ids = {
            message.tool_call_id
            for message in progress.messages
            if message.role == "tool" and message.tool_call_id is not None
        }
        for receipt in self._tools.settle_for_inputs(task, calls, effects, paired_call_ids, reason):
            result = receipt.result
            if all(r.call_id != result.call_id for r in step.tool_results):
                step.tool_results.append(result)
            self._bridge.append_messages(
                task,
                progress.messages,
                [
                    ModelMessage(
                        role="tool",
                        content=self._bridge.present_tool(task, result),
                        tool_call_id=receipt.call_id,
                    )
                ],
            )
        if turns:
            self.gateway.context.requires_replan = task.execution.legacy_limits_enforced
        self._bridge.append_messages(
            task,
            progress.messages,
            [
                ModelMessage(role="user", content=turn.content)
                for turn in turns
                if turn.role is TurnRole.USER and turn.task_id in {None, task.id}
            ],
        )
        step.status = StepStatus.COMPLETED
        step.finished_at = utc_now()
        checkpoint = self.checkpoint(
            task,
            replace(
                progress,
                next_step_index=step.index + 1,
                elapsed_seconds=progress.elapsed_seconds,
                consumed_input_sequence=through_sequence,
                pending_effect_ids=[],
                pending_model_request_step=None,
                pending_provider_request_id=None,
            ),
        )
        self._writer.close_step(step, checkpoint, repair_tail=True)
        self._writer.persist_task(task)
        self._emit(
            "step.interrupted"
            if interrupted or cancellation_reason is not None
            else "input.superseded_response",
            task,
            {
                "step": step.index,
                "through_sequence": through_sequence,
                "cancelled_effect_ids": [
                    effect.id
                    for effect in effects
                    if self.state_store is not None
                    and self.state_store.get_effect(effect.id).status is EffectStatus.CANCELLED
                ],
            },
        )
        return RuntimeAdvance(
            status=AdvanceStatus.PROGRESSED,
            task=task,
            checkpoint=checkpoint,
            detail=reason,
        )

    def fail(self, task: Task, kind: ErrorKind, message: str) -> Task:
        task.plan = self.gateway.context.plan
        task.report = self.build_report(message)
        task.report.termination_kind = kind
        task.transition(TaskStatus.FAILED, message=message)
        self._writer.persist_task(task)
        self._emit(
            "task.failed",
            task,
            {
                "error_kind": kind,
                "message": message,
                "report": task.report.model_dump(mode="json"),
            },
        )
        return task

    def fail_state_consistency(self, task: Task, error: StateConsistencyError) -> Task:
        if self.state_store is not None:
            task = self.state_store.fail_state_consistency(
                task.id, str(error), lease_guard=self._scope.lease_guard()
            )
        else:
            task.transition(TaskStatus.FAILED, message=str(error))
        self._emit(
            "task.failed",
            task,
            {
                "error_kind": ErrorKind.STATE_CONSISTENCY.value,
                "message": str(error),
                "details": error.details,
            },
        )
        return task

    def cancel(self, task: Task, control: ControlRequest | None = None) -> Task:
        acknowledged = None
        if control is not None:
            acknowledged = self._scope.acknowledge_control(control)
        self._scope.cleanup(ControlKind.CANCEL.value)
        self._tools.cancel_pending(task, "task cancelled before backend execution")
        task.plan = self.gateway.context.plan
        task.report = self.build_report("task cancelled")
        task.transition(TaskStatus.CANCELLED)
        self._writer.persist_task(task)
        if acknowledged is not None:
            self._scope.settle_control(acknowledged)
        self._emit("task.cancelled", task, {"report": task.report.model_dump(mode="json")})
        return task

    def pause(self, task: Task, control: ControlRequest) -> Task:
        acknowledged = self._scope.acknowledge_control(control)
        task.plan = self.gateway.context.plan
        task.report = self.build_report("task paused")
        if task.runtime_condition is TaskRuntimeCondition.RUNNING:
            task.transition_runtime(TaskRuntimeCondition.PAUSING)
            self._writer.persist_task(task)
        self._scope.cleanup(ControlKind.PAUSE.value)
        task.transition_runtime(TaskRuntimeCondition.PAUSED)
        self._writer.persist_task(task)
        self._scope.settle_control(acknowledged)
        self._emit("task.paused", task, {"report": task.report.model_dump(mode="json")})
        return task

    def pause_for_tool_batch(self, task: Task, error: Exception) -> Task:
        self._scope.record_interruption()
        task.plan = self.gateway.context.plan
        task.report = self.build_report(str(error))
        task.report.termination_kind = ErrorKind.EXECUTION_ERROR
        self._persist_paused(task)
        self._emit("tool.batch_interrupted", task, {"message": str(error)})
        return task

    def _persist_paused(self, task: Task) -> None:
        if task.runtime_condition is TaskRuntimeCondition.RUNNING:
            task.transition_runtime(TaskRuntimeCondition.PAUSING)
        if task.runtime_condition is TaskRuntimeCondition.PAUSING:
            task.transition_runtime(TaskRuntimeCondition.PAUSED)
        self._writer.persist_task(task)

    def pause_for_provider_error(self, task: Task, error: ProviderError) -> Task:
        checkpoint = None
        if self.state_store is not None:
            # Preflight failures occur before the first checkpoint exists.
            with suppress(TaskNotFoundError):
                checkpoint = self.state_store.get_checkpoint(task.id)
        if checkpoint is not None:
            self._writer.save_checkpoint(
                checkpoint.model_copy(
                    update={
                        "input_tokens": self._model_calls.snapshot().input_tokens,
                        "output_tokens": self._model_calls.snapshot().output_tokens,
                        "cost_usd": self._model_calls.snapshot().cost_usd,
                        "cost_status": self._model_calls.snapshot().cost_status,
                        "provider_requests": self._model_calls.snapshot().provider_requests,
                        "provider_attempts": self._model_calls.snapshot().provider_attempts,
                        "unknown_usage_attempts": (
                            self._model_calls.snapshot().unknown_usage_attempts
                        ),
                        "reserved_cost_usd": self._model_calls.snapshot().reserved_cost_usd,
                        "accounted_provider_attempt_ids": list(
                            self._model_calls.snapshot().accounted_provider_attempt_ids
                        ),
                        "unknown_model_usage_steps": list(
                            self._model_calls.snapshot().unknown_model_usage_steps
                        ),
                    }
                )
            )
        task.plan = self.gateway.context.plan
        message = error.safe_message
        if error.kind in {ProviderErrorKind.AUTHENTICATION, ProviderErrorKind.CONFIGURATION}:
            message += " Correct the provider configuration before continuing."
        task.report = self.build_report(message)
        task.report.termination_kind = (
            ErrorKind.BUDGET_EXCEEDED
            if error.kind is ProviderErrorKind.BUDGET_EXCEEDED
            else ErrorKind.PROVIDER_ERROR
        )
        self._persist_paused(task)
        self._emit(
            "provider.paused",
            task,
            {
                "error_kind": error.kind.value,
                "message": error.safe_message,
                "report": task.report.model_dump(mode="json"),
            },
        )
        return task

    def apply_pending_control(self, task: Task) -> Task | None:
        if self.state_store is None:
            return None
        control = self._scope.pending_control(task)
        if control is None:
            return None
        if control.kind is ControlKind.CANCEL:
            return self.cancel(task, control)
        return self.pause(task, control)

    def build_report(self, summary: str) -> TaskReport:
        return build_report(
            ReportInputs(
                summary=summary,
                facts=self._bridge.facts().model_copy(
                    update={"tool_results": self._tools.reportable_results()}
                ),
                diff=self.gateway.context.changes.diff(),
                replan_count=self.gateway.context.replan_count,
                verification=self._bridge.verification_facts(),
                memory=self._memory.report_facts(),
                accounting=self._model_calls.snapshot(),
                context_counters=self._context_service.counters,
                context_diagnostics=context_event_counts(
                    self._events.logger.read(), self.gateway.context.task_id
                )
                if self._events.logger is not None
                else {},
                cache_usage=self._context_service.report_fields()
                if self._context_service.initialized
                else empty_cache_usage(),
                recovery=self._tools.snapshot(),
                recovery_enabled=self.gateway.context.tool_contract_version == "recovery_v1"
                or not self.gateway.context.legacy_limits_enforced,
                capabilities=self.gateway.context.capabilities,
                tool_recovery_policy=self.gateway.context.tool_recovery_policy,
            )
        )

    def checkpoint(self, task: Task, progress: StepProgress) -> RuntimeCheckpoint:
        if not self._context_service.initialized:
            raise RuntimeError("prompt-cache coordinator was not initialized")
        return self._writer.build_checkpoint(
            task,
            progress,
            context=self._bridge.snapshot(task, progress.messages, progress.tool_specifications),
            accounting=self._model_calls.snapshot(),
            execution=self._bridge.execution_facts(),
            memory=self._memory.snapshot(),
            recovery=self._tools.snapshot(),
            exploration=self._policy.snapshot(),
        )

    @staticmethod
    def context_identity(task: Task, specifications: list[ToolSpec]) -> str:
        return ContextService.context_identity(
            ExecutionContextBridge.turn_input(task), specifications
        )

    def pause_for_context_budget(
        self, task: Task, error: ContextBudgetError | MemoryProjectionBudgetError
    ) -> Task:
        task.plan = self.gateway.context.plan
        task.report = self.build_report(str(error))
        task.transition_runtime(TaskRuntimeCondition.PAUSING)
        task.transition_runtime(TaskRuntimeCondition.PAUSED)
        self._writer.persist_task(task)
        data: dict[str, object] = {"reason": str(error)}
        if isinstance(error, MemoryProjectionBudgetError):
            data.update(
                required_tokens=error.required_tokens,
                available_tokens=error.available_tokens,
                required_keys=error.required_keys,
            )
        self._emit("context.budget_exceeded", task, data)
        return task


def repository_instruction_message(
    task: Task, gateway: ToolGateway, messages: list[ModelMessage]
) -> ModelMessage | None:
    """Authorize without executing a tool or consuming any one-time approval."""
    if task.execution.code_understanding_profile != "portable_v1":
        return None
    from patchloop.context.engine import ContextEngine
    from patchloop.domain import ToolCall
    from patchloop.intelligence.instructions import load_repository_instructions
    from patchloop.security import SecretRedactor
    from patchloop.tools.readonly import ReadFileTool

    def authorize(path: str) -> str:
        return gateway.policy.evaluate(
            task.id,
            ToolCall(name="read_file", arguments={"path": path}),
            ReadFileTool(),
            gateway.context,
            include_state=False,
        ).decision.value

    context = gateway.context
    available = (
        task.budget.max_context_tokens
        - ContextEngine.estimate_messages(messages)
        - ContextEngine.estimate_tools(gateway.specifications())
        - 1024
    )
    return load_repository_instructions(
        context.repository,
        authorize=authorize,
        redactor=context.state_store.redactor if context.state_store else SecretRedactor(),
        max_units=max(0, min(8192, task.budget.max_context_tokens // 4, available)),
    )


class ResponseStepPort(Protocol):
    def persisted_response_step(self, task_id: str, step_index: int) -> AgentStep | None: ...


def reconcile_pending_model_request(
    task: Task,
    checkpoint: RuntimeCheckpoint,
    calls: ModelCallService,
    steps: ResponseStepPort,
    *,
    has_store: bool,
    events: RuntimeEvents,
) -> RuntimeCheckpoint:
    step_index = checkpoint.pending_model_request_step
    if step_index is None:
        return checkpoint
    unknown_steps = list(checkpoint.unknown_model_usage_steps)
    durable_response = False
    request_created = checkpoint.pending_provider_request_id is None
    usage_known = False
    if (
        has_store
        and checkpoint.pending_provider_request_id is not None
        and calls.request_exists(checkpoint.pending_provider_request_id)
    ):
        request_created = True
        request = calls.get_request(checkpoint.pending_provider_request_id)
        durable_response = request.status in {
            ProviderRequestStatus.RESPONSE_READY,
            ProviderRequestStatus.COMPLETED,
        }
        attempts = calls.list_attempts(request.request_id)
        usage_known = all(attempt.usage_resolved for attempt in attempts)
    if (
        request_created
        and steps.persisted_response_step(task.id, step_index) is None
        and not durable_response
        and not usage_known
    ):
        if step_index not in unknown_steps:
            unknown_steps.append(step_index)
        events(
            "model.usage_unknown",
            task,
            {
                "step": step_index,
                "reason": "request was in flight without a persisted response",
            },
        )
    updated = checkpoint.model_copy(
        update={
            "pending_model_request_step": None,
            "unknown_model_usage_steps": unknown_steps,
            "updated_at": utc_now(),
        }
    )
    return updated


def validate_task_window(task: Task, binding: ProviderBinding) -> None:
    if task.execution.context_budget_policy == "harness_window_v2":
        from patchloop.context.harness_compaction import compute_harness_budget

        for output in (
            binding.generation.max_output_tokens,
            task.execution.harness_compaction_max_output_tokens
            or binding.generation.max_output_tokens,
        ):
            compute_harness_budget(
                task.budget,
                binding,
                output,
                task.execution.harness_summary_mid_units,
                policy=task.execution.context_budget_policy,
                tiers=task.execution.harness_summary_tiers_units,
            )
    elif task.execution.context_budget_policy == "separated_v2":
        window_budget(
            task.budget.max_context_tokens,
            binding,
            task.execution.tiered_compaction,
        )
    else:
        validate_context_window(task.budget.max_context_tokens, binding)


def reset_tool_context(task: Task, gateway: ToolGateway, previous_task_id: str | None) -> None:
    validate_recovery_storage(task, gateway)
    switching_tasks = previous_task_id not in {None, task.id}
    gateway.context.task_id = task.id
    for name in CAPABILITY_DEFAULTS:
        setattr(gateway.context, name, getattr(task.execution, name))
    gateway.context.capabilities = task.execution.enabled_capabilities
    gateway.policy.capabilities = task.execution.enabled_capabilities
    gateway.context.tool_recovery_policy = task.execution.tool_recovery_policy
    gateway.policy.tool_recovery_policy = task.execution.tool_recovery_policy
    gateway.context.exploration_policy = task.execution.exploration_policy
    gateway.context.tool_output_policy = task.execution.tool_output_policy
    gateway.context.code_understanding_profile = task.execution.code_understanding_profile
    gateway.context.python_code_intelligence = task.execution.python_code_intelligence
    gateway.context.command_execution_policy = task.execution.command_execution_policy
    gateway.context.layered_context = task.execution.append_only_optimization == "layered_v1"
    gateway.context.plan = task.plan
    if not task.execution.legacy_limits_enforced:
        gateway.context.requires_replan = False
        gateway.context.replan_count = 0
    if switching_tasks:
        gateway.context.requires_replan = False
        gateway.context.replan_count = 0
        gateway.context.changes.restore({})
        gateway.context.recent_paths = []
        gateway.history = []
        gateway.context.restored_validation_call_ids = set()


def restore_tool_context(task: Task, checkpoint: RuntimeCheckpoint, gateway: ToolGateway) -> None:
    validate_recovery_storage(task, gateway)
    for name in CAPABILITY_DEFAULTS:
        setattr(gateway.context, name, getattr(task.execution, name))
    gateway.context.capabilities = task.execution.enabled_capabilities
    gateway.policy.capabilities = task.execution.enabled_capabilities
    gateway.context.tool_recovery_policy = task.execution.tool_recovery_policy
    gateway.policy.tool_recovery_policy = task.execution.tool_recovery_policy
    gateway.context.exploration_policy = task.execution.exploration_policy
    gateway.context.tool_output_policy = task.execution.tool_output_policy
    gateway.context.code_understanding_profile = task.execution.code_understanding_profile
    gateway.context.python_code_intelligence = task.execution.python_code_intelligence
    gateway.context.command_execution_policy = task.execution.command_execution_policy
    gateway.context.layered_context = task.execution.append_only_optimization == "layered_v1"
    gateway.context.plan = checkpoint.plan
    gateway.context.requires_replan = (
        checkpoint.requires_replan if task.execution.legacy_limits_enforced else False
    )
    gateway.context.replan_count = (
        checkpoint.replan_count if task.execution.legacy_limits_enforced else 0
    )
    gateway.context.changes.restore(checkpoint.change_snapshot)
    gateway.history = list(checkpoint.tool_history)
    gateway.context.restored_validation_call_ids = {result.call_id for result in gateway.history}


def validate_recovery_storage(task: Task, gateway: ToolGateway) -> None:
    if (
        any(
            (
                task.execution.output_recovery_policy != "legacy_v1",
                task.execution.edit_recovery_policy != "off",
                task.execution.repair_feedback_policy != "off",
            )
        )
        and gateway.context.state_store is None
    ):
        raise ValueError("recovery observations require a persistent SQLiteStore")
