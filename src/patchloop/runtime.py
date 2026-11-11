"""Checkpointed provider/tool execution loop."""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from time import monotonic
from typing import cast
from uuid import uuid4

from patchloop.context import (
    ContextBudgetError,
    ContextEngine,
    ContextWindow,
    summary_evidence,
)
from patchloop.context.compaction import (
    CompressionFailure,
)
from patchloop.context.presentation import (
    semantic_hash,
)
from patchloop.context.prompts import SYSTEM_PROMPT as SYSTEM_PROMPT
from patchloop.context.prompts import layered_system_prompt, system_prompt
from patchloop.context.runtime_contracts import (
    ContextRuntimeSnapshot,
)
from patchloop.context.service import ContextService
from patchloop.domain import (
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
from patchloop.events import EventLogger
from patchloop.execution.approvals import ApprovalPending
from patchloop.execution.bootstrap import (
    adapt_provider,
    bind_or_validate_provider,
    binding_for_provider,
    display_name_for_provider,
    reconcile_pending_model_request,
    repository_instruction_message,
    reset_tool_context,
    restore_tool_context,
    validate_task_window,
)
from patchloop.execution.checkpointing import ExecutionStateWriter
from patchloop.execution.context_bridge import ExecutionContextBridge
from patchloop.execution.context_commit import ContextCommitAdapter
from patchloop.execution.context_memory import ContextMemoryAdapter
from patchloop.execution.driver import RuntimeAdvance, RuntimeDriver, advance_status_for_task
from patchloop.execution.memory_runtime import RuntimeMemoryAdapter
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.model_call_contracts import ModelCallPolicy, RequestAdmissionPolicy
from patchloop.execution.model_calls import ModelCallService
from patchloop.execution.models import (
    ControlKind,
    ControlRequest,
    Effect,
    EffectStatus,
)
from patchloop.execution.ownership import (
    ExecutionOwnershipManager,
)
from patchloop.execution.reporting import (
    ReportInputs,
    build_report,
    context_event_counts,
    empty_cache_usage,
)
from patchloop.execution.run_policies import (
    PolicyFacts,
    RunPolicyDecision,
    RunPolicyState,
    after_budget_preview,
    before_request,
    exploration_reminders,
    model_budget_decision,
    observe_action,
    observe_result,
    review_final,
)
from patchloop.execution.runtime_contracts import StepProgress
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.execution.scope import RuntimeExecutionScope
from patchloop.execution.session_inputs import SessionInputService
from patchloop.execution.tool_execution import ToolExecutionService
from patchloop.memory.store import MemoryStoreError
from patchloop.memory.working import (
    MemoryProjectionBudgetError,
    WorkingMemoryBudgetError,
)
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.persistence_contracts import (
    AdvanceStatus,
    CheckpointSchemaError,
    ControlRequested,
    InputRevisionConflict,
    LeaseLost,
    StateConsistencyError,
)
from patchloop.prompt_cache import (
    PromptCacheCoordinator,
)
from patchloop.prompt_cache.coordinator import (
    compute_prefix_budget,
)
from patchloop.prompt_cache.publication import (
    MemoryDeltaTooLarge,
)
from patchloop.providers.base import (
    ModelMessage,
    ModelProvider,
    ModelResponse,
    ProviderEventObserver,
    ProviderRequest,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.base import (
    ProviderGateway as ProviderGatewayPort,
)
from patchloop.providers.context_budget import (
    ContextAdmission,
    WindowBudgetSnapshot,
    admit_context,
    context_safety_units,
)
from patchloop.providers.contracts import (
    ProviderError,
    ProviderErrorKind,
)
from patchloop.providers.transport import TransportControlError
from patchloop.sandbox import (
    SandboxCleanupError,
)
from patchloop.session.models import Turn, TurnRole
from patchloop.storage import TaskNotFoundError
from patchloop.tools.gateway import ToolGateway

_MUTATION_TOOL_NAMES = {"apply_patch", "create_file", "replace_text", "write_file", "restore_file"}


class AgentRuntime:
    def __init__(
        self,
        provider: ModelProvider | ProviderGatewayPort,
        gateway: ToolGateway,
        event_logger: EventLogger | None = None,
        state_store: SQLiteStore | None = None,
        context_engine: ContextEngine | None = None,
        ownership_manager: ExecutionOwnershipManager | None = None,
        owner_id: str | None = None,
        provider_event_observer: ProviderEventObserver | None = None,
    ) -> None:
        self.provider = provider
        self._provider_gateway = adapt_provider(provider)
        self.provider_binding = binding_for_provider(provider, self._provider_gateway)
        self._provider_name = display_name_for_provider(provider)
        self._provider_event_observer = provider_event_observer
        self.gateway = gateway
        self.event_logger = event_logger
        self.state_store = state_store
        self.gateway.context.state_store = state_store
        if state_store is not None:
            self.gateway.policy.rule_loader = state_store.list_policy_rules
        self.context_engine = context_engine
        self.ownership_manager = ownership_manager
        self.owner_id = owner_id or f"process-{os.getpid()}-{uuid4().hex}"
        self._scope = RuntimeExecutionScope(
            gateway,
            state_store,
            manager=ownership_manager,
            owner_id=self.owner_id,
            clock=lambda: monotonic(),
        )
        self._policy = RunPolicyState()
        self._task_scope_id: str | None = None
        self._acknowledged_unknown_attempt_ids: frozenset[str] = frozenset()
        self._context_service = self._new_context_service()
        self._model_calls = self._new_model_calls()
        self._events = RuntimeEvents(event_logger)
        self._memory = RuntimeMemoryAdapter(
            store=None if state_store is None else state_store.memory,
            lease_guard=self._scope.lease_guard,
            events=self._events,
        )
        self._tools = ToolExecutionService(
            gateway,
            state_store,
            lease=self._scope,
            memory=self._memory,
            events=self._events,
        )
        if state_store is not None:
            self.gateway.claim_validator = self._tools.validate_claimed_call
        self._writer = ExecutionStateWriter(state_store, self._scope)
        self._bridge = ExecutionContextBridge(
            self._context_service, gateway, state_store, engine=context_engine, events=self._events
        )
        self._writer.accepted = self._bridge
        self._inputs = SessionInputService(
            state_store,
            lease=self._scope,
            events=self._events,
            append_messages=self._bridge.append_messages,
            checkpoints=self._writer,
        )

    @property
    def model_accounting(self) -> ModelAccountingState:
        """Detached ledger view; mutations belong to the model-call service."""
        return self._model_calls.snapshot()

    def _new_context_service(self) -> ContextService:
        return ContextService(
            binding=self.provider_binding,
            provider_name=self._provider_name,
            history=self.state_store,
            notes=self.state_store,
            clock=self._scope.clock,
        )

    def _bind_context_preparation(
        self, task: Task, state: RuntimeCheckpoint
    ) -> ContextCommitAdapter:
        return self._bridge.bind_preparation(
            task,
            state,
            calls=self._model_calls,
            policy=self._model_call_policy(task),
            inputs=self._inputs,
            writer=self._writer,
            memory=self._new_context_memory(task),
            memory_snapshot=self._memory.snapshot,
            recovery_snapshot=self._tools.snapshot,
            exploration=self._policy.snapshot,
            lease=self._scope,
        )

    def _new_context_memory(self, task: Task) -> ContextMemoryAdapter:
        tool_context = self.gateway.context
        return self._memory.context_memory(
            task,
            plan=lambda: tool_context.plan,
            changed_paths=tool_context.changes.changed_paths,
        )

    def _prepare_append_only_window(
        self,
        task: Task,
        state: RuntimeCheckpoint,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        *,
        replay: bool,
    ) -> tuple[RuntimeCheckpoint, ContextWindow]:
        self._bind_context_preparation(task, state)
        return self._bridge.prepare_window(
            task, state, messages, specifications, engine, replay=replay, inputs=self._inputs
        )

    def _new_model_calls(self) -> ModelCallService:
        return ModelCallService(
            self._provider_gateway,
            self.provider_binding,
            store=self.state_store,
            provider_name=self._provider_name,
            lease_guard=self._scope.lease_guard,
            assert_ownership=self._scope.assert_owned,
            control=self._scope.provider_control,
            observer=self._provider_event_observer,
            clock=self._scope.clock,
            acknowledged_unknown_attempt_ids=self._acknowledged_unknown_attempt_ids,
        )

    def _with_execution_ownership(self, task: Task, action: Callable[[Task], Task]) -> Task:
        if self.state_store is None:
            task = bind_or_validate_provider(task, self.provider_binding, None, None)
        self._scope.manager = self.ownership_manager
        with self._scope.execution(task) as prepared:
            self.ownership_manager = self._scope.manager
            if self.state_store is not None:
                try:
                    prepared = bind_or_validate_provider(
                        prepared, self.provider_binding, self.state_store, self._scope.lease_guard()
                    )
                except ProviderError as exc:
                    return self._pause_for_provider_error(prepared, exc)
            return action(prepared)

    # Temporary test fixture compatibility; production callers use bootstrap.
    _adapt_provider = staticmethod(adapt_provider)
    _binding_for_provider = staticmethod(binding_for_provider)

    def run(self, task: Task) -> Task:
        return self._with_execution_ownership(task, self._run_owned)

    def _run_owned(self, task: Task) -> Task:
        self._acknowledged_unknown_attempt_ids = frozenset()
        self._context_service = self._new_context_service()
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
        self._model_calls = self._new_model_calls()
        self._scope.deadline_monotonic = None
        if task.execution.tiered_compaction is not None:
            # Task binding may have been installed by the ownership wrapper via model_copy.
            task.execution = type(task.execution).model_validate(task.execution.model_dump())
            compute_prefix_budget(
                task.budget,
                self.provider_binding,
                self.gateway.specifications(),
                max_output_tokens=self._ordinary_output_limit(task),
                tiered_compaction=task.execution.tiered_compaction,
            )
        try:
            self._memory.initialize(task)
        except MemoryStoreError as exc:
            return self._fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        except WorkingMemoryBudgetError as exc:
            return self._fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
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
        self._writer.persist_task(task)
        self._emit("task.started", task, {"provider": self._provider_name})
        try:
            self._memory.ingest_initial(task)
        except MemoryStoreError as exc:
            return self._fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        if not self._memory.initialized and task.execution.append_only_optimization != "layered_v1":
            raise RuntimeError("memory manager initialization did not complete")
        state = self._writer.build_initial(
            task,
            messages,
            frozen_tools,
            consumed_input_sequence=consumed_input_sequence,
            context_fields=self._context_service.checkpoint_fields(),
            memory=self._memory.snapshot(),
            context_config_hash=self._context_identity(task, frozen_tools)
            if task.execution.append_only_optimization == "layered_v1"
            else None,
            context_history_cursor=self.state_store.get_history_cursor(task.id)
            if task.execution.append_only_optimization == "layered_v1"
            and self.state_store is not None
            else None,
        )
        self._writer.save_checkpoint(state)
        return self._execute(task, state)

    def resume(
        self,
        task: Task,
        checkpoint: RuntimeCheckpoint,
        *,
        retry_provider_request_id: str | None = None,
    ) -> Task:
        if retry_provider_request_id is not None:
            current = self.state_store.get_task(task.id) if self.state_store else task
            if current.runtime_condition not in {
                TaskRuntimeCondition.PAUSED,
                TaskRuntimeCondition.RUNNING,
                TaskRuntimeCondition.IDLE,
            }:
                raise ValueError("explicit retry requires a paused checkpoint or interrupted owner")
        return self._with_execution_ownership(
            task,
            lambda owned_task: self._resume_owned(
                owned_task, checkpoint, retry_provider_request_id=retry_provider_request_id
            ),
        )

    def _resume_owned(
        self,
        task: Task,
        checkpoint: RuntimeCheckpoint,
        *,
        retry_provider_request_id: str | None = None,
    ) -> Task:
        self._context_service = self._new_context_service()
        self._bridge.reset(self._context_service)
        validate_task_window(task, self.provider_binding)
        if task.status is not TaskStatus.RUNNING:
            raise ValueError(f"only a running task can resume, got {task.status}")
        if checkpoint.task_id != task.id:
            raise ValueError("checkpoint does not belong to task")
        if task.execution.append_only_optimization == "layered_v1":
            committed = task if self.state_store is None else self.state_store.get_task(task.id)
            if task.plan != committed.plan or checkpoint.plan != committed.plan:
                return self._fail_state_consistency(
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
        self._tools.restore(checkpoint.tool_recovery_state)
        restore_tool_context(task, checkpoint, self.gateway)
        task = self._tools.reconcile(task)
        self.gateway.context.restored_validation_call_ids.update(
            result.call_id for result in self.gateway.history
        )
        if task.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED:
            return task
        controlled = self._apply_pending_control(task)
        if controlled is not None:
            return controlled
        self._model_calls = self._new_model_calls()
        if retry_provider_request_id is not None:
            if (
                checkpoint.pending_provider_request_id != retry_provider_request_id
                or checkpoint.pending_effect_ids
            ):
                raise ValueError("explicit retry does not match the paused checkpoint")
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
        self._model_calls.restore(ModelAccountingState.model_validate(checkpoint.model_dump()))
        self._context_service.restore(
            self._bridge.turn_input(task),
            ContextRuntimeSnapshot.from_checkpoint_fields(checkpoint.model_dump()),
            self.gateway.specifications(),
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
            != self._context_identity(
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
            return self._fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        except (ValueError, WorkingMemoryBudgetError) as exc:
            return self._fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
        self._emit(
            "task.resumed",
            task,
            {
                "next_step_index": checkpoint.next_step_index,
                "last_verified_episode_id": (self._memory.last_verified_episode_id()),
            },
        )
        return self._execute(task, checkpoint)

    def _execute(self, task: Task, state: RuntimeCheckpoint) -> Task:
        current_state = state

        def boundary() -> RuntimeAdvance:
            nonlocal current_state
            outcome = self._advance_once(task, current_state)
            if isinstance(outcome, RuntimeAdvance):
                current_state = outcome.checkpoint
                return outcome
            return RuntimeAdvance(
                status=advance_status_for_task(outcome),
                task=outcome,
                checkpoint=current_state,
                detail=outcome.error or outcome.result or "",
            )

        return RuntimeDriver(boundary).run()

    def _advance_once(self, task: Task, state: RuntimeCheckpoint) -> Task | RuntimeAdvance:
        self._policy.restore(state.exploration_state)
        if (
            task.execution.tool_contract_version == "recovery_v1"
            or not task.execution.legacy_limits_enforced
        ):
            self._tools.restore(state.tool_recovery_state)
            if self._tools.replay_recovery_results(task):
                return self._fail(
                    task, ErrorKind.NO_PROGRESS, "a tool failure group reached the retry limit"
                )
        failure_statistics = (
            None
            if task.execution.legacy_limits_enforced
            else self._tools.committed_failure_statistics(task)
        )
        progress = StepProgress(
            next_step_index=state.next_step_index,
            messages=list(state.messages),
            previous_fingerprint=state.previous_fingerprint,
            repeated_actions=state.repeated_actions,
            repeated_errors=dict(state.repeated_errors)
            if failure_statistics is None
            else failure_statistics.repeated_errors,
            tool_failures=state.tool_failures
            if failure_statistics is None
            else failure_statistics.failures,
            elapsed_seconds=state.elapsed_seconds,
        )
        context_engine = self.context_engine or ContextEngine(
            max_tokens=task.budget.max_context_tokens,
            max_tool_output_chars=task.budget.max_tool_output_chars,
            recent_steps=task.budget.context_recent_steps,
        )
        if not self._context_service.initialized:
            self._context_service.restore(
                self._bridge.turn_input(task),
                ContextRuntimeSnapshot.from_checkpoint_fields(state.model_dump()),
                self.gateway.specifications(),
            )
        context = self._context_service
        stable_layout = context.layout is PromptCacheLayout.STABLE
        append_only = context.layout is PromptCacheLayout.APPEND_ONLY
        started = self._scope.clock()
        self._scope.deadline_monotonic = started + max(
            0.0, task.budget.max_seconds - progress.elapsed_seconds
        )
        self._bind_context_preparation(task, state)
        try:
            pending = self._context_service.pending_compaction
            if (
                pending is not None
                and pending.tiered_state is not None
                and pending.tiered_state.config.prompt_version == "fragment_compaction_v1"
                and pending.tiered_state.phase == "terminal"
                and all(
                    record.settled
                    or (
                        self.state_store is not None
                        and not self.state_store.list_provider_attempts(record.request.request_id)
                    )
                    for record in pending.tiered_state.requests
                )
                and self._inputs.pending(task, state.consumed_input_sequence)
            ):
                assert self.state_store is not None
                self.state_store.append_history(
                    task.id,
                    source_key=f"compaction-invalidated:{pending.request_id}",
                    kind="program_publication",
                    content=pending.model_dump_json(),
                    request_id=pending.request_id,
                    lease_guard=self._scope.lease_guard(),
                )
                self._context_service.clear_pending_compaction()
                state = state.model_copy(update={"pending_context_compaction": None})
                state, progress.messages = self._inputs.consume(task, state, progress.messages)
                pending = None
            if (
                pending is not None
                and pending.tiered_state is not None
                and pending.tiered_state.phase == "terminal"
            ):
                raise CompressionFailure(pending.tiered_state.terminal_reason or "tiered_stopped")
            configured = task.execution.tiered_compaction
            if (
                configured is not None
                and configured.prompt_version
                in {
                    summary_evidence.PROMPT_VERSION,
                    "tiered_compaction_evidence_v2",
                    "fragment_compaction_v1",
                }
                and not any(t.name == "read_history" for t in self.gateway.specifications())
            ):
                raise CompressionFailure("tiered_evidence_reader_unavailable")
            for step_index in range(
                state.next_step_index,
                min(state.next_step_index + 1, task.budget.max_steps),
            ):
                elapsed = progress.elapsed_seconds + (self._scope.clock() - started)
                if elapsed > task.budget.max_seconds:
                    return self._fail(
                        task,
                        ErrorKind.BUDGET_EXCEEDED,
                        f"time budget exceeded after {step_index} steps",
                    )
                controlled = self._apply_pending_control(task)
                if controlled is not None:
                    return controlled

                persisted_step = self._tools.persisted_response_step(task.id, step_index)
                if persisted_step is None:
                    persisted_step = self._tools.materialize_recovery_retry_step(
                        task,
                        step_index,
                    )
                prefix_state = context.append_only_state
                replay_prompt = (
                    append_only
                    and prefix_state is not None
                    and (
                        prefix_state.compression_request_id is not None
                        or prefix_state.last_submitted_request_id
                        == self._provider_request_id(
                            task,
                            purpose=ProviderRequestPurpose.AGENT_STEP,
                            step_index=step_index,
                            epoch_generation=context.epoch_generation,
                            input_revision=state.consumed_input_sequence,
                        )
                    )
                )
                if (
                    persisted_step is None
                    and not replay_prompt
                    and self._context_service.pending_compaction is None
                ):
                    state, progress.messages = self._inputs.consume(task, state, progress.messages)
                step = persisted_step or AgentStep(
                    task_id=task.id,
                    index=step_index,
                    status=StepStatus.RUNNING,
                    consumed_input_sequence=state.consumed_input_sequence,
                    started_at=utc_now(),
                )
                if persisted_step is None:
                    self._writer.record_step(step)
                    self._emit("step.started", task, {"step": step_index})
                else:
                    self._emit(
                        "step.response_recovered",
                        task,
                        {"step": step_index, "effect_ids": step.effect_ids},
                    )
                progress.tool_specifications = (
                    state.tool_specifications
                    if state.tool_specifications is not None
                    else self.gateway.specifications()
                )
                finalizing = False
                if task.execution.exploration_policy == "bounded_v1":
                    state, decision = self._prepare_exploration_request(
                        task,
                        state,
                        progress.messages,
                        step_index=step_index,
                        fresh_request=not replay_prompt and persisted_step is None,
                    )
                    finalizing = decision.finalizing
                    if decision.error_kind is not None:
                        return self._fail(task, decision.error_kind, decision.reason or "")
                if not replay_prompt and persisted_step is None:
                    self._bridge.environment.prepare(
                        task, self.gateway, step_index, state.consumed_input_sequence
                    )
                layered_memory = None
                memory_projection = None
                output_before_context = self.model_accounting.output_tokens
                epoch_before_context = context.epoch_generation
                if append_only:
                    state, window = self._prepare_append_only_window(
                        task,
                        state,
                        progress.messages,
                        progress.tool_specifications,
                        context_engine,
                        replay=replay_prompt or persisted_step is not None,
                    )
                    progress.messages = list(window.messages)
                    if persisted_step is None:
                        step.consumed_input_sequence = state.consumed_input_sequence
                else:
                    try:
                        window, layered_memory, memory_projection = (
                            self._context_service.prepare_legacy(
                                self._bridge.turn_input(task),
                                progress.messages,
                                progress.tool_specifications,
                                context_engine,
                                step_index,
                            )
                        )
                    except ContextBudgetError as exc:
                        return self._fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
                if (
                    task.execution.context_budget_policy == "harness_window_v2"
                    and task.execution.exploration_policy == "bounded_v1"
                    and task.budget.max_output_tokens is not None
                    and (
                        self.model_accounting.output_tokens != output_before_context
                        or context.epoch_generation != epoch_before_context
                    )
                    and persisted_step is None
                    and not self._policy.finalization_pending
                ):
                    # Also covers replay of an accounted, not-yet-published compaction.
                    state, decision = self._prepare_exploration_request(
                        task, state, progress.messages, step_index=step_index, fresh_request=True
                    )
                    finalizing = decision.finalizing
                    if decision.error_kind is not None:
                        return self._fail(task, decision.error_kind, decision.reason or "")
                    window = window.model_copy(update={"messages": list(progress.messages)})
                self._context_service.observe_window(window)
                self._bridge.emit_built(
                    task,
                    window,
                    step_index,
                    working_memory=self._memory.working_snapshot_data(),
                    episodic_memory=self._memory.episodic_snapshot_data(),
                    layered_memory=self._memory.layered_memory_data(layered_memory),
                    memory_fallback=layered_memory is None if not append_only else None,
                )
                provider_request_id = self._provider_request_id(
                    task,
                    purpose=ProviderRequestPurpose.AGENT_STEP,
                    step_index=step_index,
                    epoch_generation=context.epoch_generation,
                    input_revision=state.consumed_input_sequence,
                )
                prepared_step = self._tools.restore_response(step)
                response = prepared_step.response
                if response is None:
                    preview = ProviderRequest(
                        request_id=provider_request_id,
                        input_estimator_version="request_projection_v3"
                        if task.execution.context_budget_policy == "separated_v2"
                        else "request_projection_v2",
                        task_id=task.id,
                        purpose=ProviderRequestPurpose.AGENT_STEP,
                        step_index=step_index,
                        messages=tuple(window.messages),
                        tools=tuple(progress.tool_specifications),
                        max_output_tokens=self._ordinary_output_limit(task),
                    )
                    if (
                        task.execution.exploration_policy == "bounded_v1"
                        and not finalizing
                        and task.budget.max_cost_usd is not None
                        and not replay_prompt
                        and persisted_step is None
                        and not self._provider_request_exists(provider_request_id)
                    ):
                        final_reserve = preview.model_copy(
                            update={
                                "max_output_tokens": self._final_output_reserve(task),
                                "messages": (
                                    *preview.messages,
                                    ModelMessage(role="user", content="x" * 17000),
                                ),
                            }
                        )
                        required = self._model_calls.reservation(
                            preview
                        ) + self._model_calls.reservation(final_reserve)
                        available = (
                            task.budget.max_cost_usd
                            - self.model_accounting.cost_usd
                            - self.model_accounting.reserved_cost_usd
                        )
                        decision = after_budget_preview(
                            self._policy.snapshot(),
                            required=required,
                            available=available,
                            unknown_usage=bool(self.model_accounting.unknown_usage_attempts),
                            pending_effects=bool(state.pending_effect_ids),
                        )
                        if decision.error_kind is not None:
                            return self._fail(task, decision.error_kind, decision.reason or "")
                        if decision.finalizing:
                            finalizing = True
                            self._policy.restore(decision.state)
                            for message in decision.messages:
                                self._bridge.append_messages(task, progress.messages, [message])
                            window = window.model_copy(update={"messages": list(progress.messages)})
                            preview = preview.model_copy(
                                update={
                                    "messages": tuple(progress.messages),
                                    "max_output_tokens": self._ordinary_output_limit(task),
                                }
                            )
                    if not self._provider_request_exists(provider_request_id):
                        admission = (
                            self._admit_request(task, preview)
                            if task.execution.context_budget_policy == "separated_v2"
                            else admit_context(
                                preview,
                                self.provider_binding,
                                task_input_limit=task.budget.max_context_tokens
                                if task.execution.append_only_optimization == "layered_v1"
                                else None,
                                safety_units=context_safety_units(self.provider_binding)
                                if task.execution.append_only_optimization == "layered_v1"
                                else 0,
                            )
                        )
                        snapshot = self._window_budget(task)
                        if snapshot is not None and (
                            admission.estimated_input_tokens >= snapshot.C or not admission.fits
                        ):
                            state, window = self._prepare_append_only_window(
                                task,
                                state,
                                progress.messages,
                                progress.tool_specifications,
                                context_engine,
                                replay=False,
                            )
                            progress.messages = list(window.messages)
                            provider_request_id = self._provider_request_id(
                                task,
                                purpose=ProviderRequestPurpose.AGENT_STEP,
                                step_index=step_index,
                                epoch_generation=context.epoch_generation,
                                input_revision=state.consumed_input_sequence,
                            )
                            preview = preview.model_copy(
                                update={
                                    "request_id": provider_request_id,
                                    "messages": tuple(progress.messages),
                                    "max_output_tokens": self._ordinary_output_limit(task),
                                }
                            )
                            admission = self._admit_request(task, preview)
                        if not admission.fits:
                            raise ProviderError(
                                ProviderErrorKind.CONTEXT_LIMIT,
                                "ordinary request cannot fit before freezing",
                                details=admission.model_dump(mode="json"),
                            )
                prepared_request = self._context_service.freeze_request(
                    self._bridge.turn_input(task),
                    step_index,
                    window,
                    progress.tool_specifications,
                    provider_request_id,
                    memory_projection,
                )
                if response is None:
                    state = self._checkpoint(
                        task,
                        replace(
                            progress,
                            next_step_index=step_index,
                            elapsed_seconds=progress.elapsed_seconds
                            + (self._scope.clock() - started),
                            consumed_input_sequence=state.consumed_input_sequence,
                            pending_effect_ids=state.pending_effect_ids,
                            pending_model_request_step=step_index,
                            pending_provider_request_id=provider_request_id,
                        ),
                    )
                    if finalizing:
                        self._policy.mark_finalization_attempt(provider_request_id)
                        state = state.model_copy(
                            update={
                                "exploration_state": self._policy.snapshot(),
                            }
                        )
                    self._writer.save_checkpoint(state)
                    provider_request = ProviderRequest(
                        request_id=provider_request_id,
                        input_estimator_version="request_projection_v3"
                        if task.execution.context_budget_policy == "separated_v2"
                        else "request_projection_v2",
                        task_id=task.id,
                        step_index=step_index,
                        purpose=ProviderRequestPurpose.AGENT_STEP,
                        epoch_generation=context.epoch_generation,
                        input_revision=state.consumed_input_sequence,
                        messages=tuple(prepared_request.messages),
                        tools=tuple(prepared_request.tools),
                        max_output_tokens=self._ordinary_output_limit(task),
                    )
                    response = self._request_model(task, provider_request)
                    step, effects = self._tools.prepare_response(task, step, response)
                    if self.state_store is not None:
                        response = self._model_calls.commit_response(provider_request_id, response)
                        if step.model_response != response.model_dump(mode="json"):
                            step, effects = self._tools.prepare_response(task, step, response)
                        effects = self._tools.commit_batch(
                            task,
                            step,
                            effects,
                            provider_request_id=provider_request_id,
                        )
                    state = state.model_copy(
                        update={
                            "event_sequence": self._writer.current_event_sequence(task),
                            "pending_effect_ids": [effect.id for effect in effects],
                            "pending_model_request_step": None,
                            "pending_provider_request_id": None,
                            "elapsed_seconds": progress.elapsed_seconds
                            + (self._scope.clock() - started),
                            "updated_at": utc_now(),
                        }
                    )
                    self._writer.save_checkpoint(state)
                else:
                    effects = list(prepared_step.effects)
                controlled = self._apply_pending_control(task)
                if controlled is not None:
                    return controlled
                usage_accounted = not self._model_calls.account_response(
                    provider_request_id,
                    response,
                    step_index=step_index,
                    ordinary=True,
                )
                if not usage_accounted:
                    state = self._writer.account_response(
                        state,
                        self.model_accounting,
                        progress.elapsed_seconds + (self._scope.clock() - started),
                    )
                cache_observation = context.observe_response(
                    prepared_request,
                    response.usage,
                    account_usage=not usage_accounted,
                )
                # Cache usage and Provider usage share the same durable deduplication boundary.
                state = state.model_copy(update={**context.checkpoint_fields()})
                self._writer.save_checkpoint(state)
                self._emit(
                    "cache.layout",
                    task,
                    {
                        **cache_observation.cache_layout.model_dump(mode="json"),
                        "request_id": provider_request_id,
                    },
                )
                if task.execution.exploration_policy == "bounded_v1":
                    assert self.state_store is not None
                    receipt = self.state_store.get_provider_request(provider_request_id)
                    self._emit(
                        "retrieval.response_committed",
                        task,
                        {
                            "request_id": provider_request_id,
                            "input_fingerprint": receipt.input_digest,
                        },
                    )
                budget_error = self._model_budget_error(task)
                if budget_error is not None:
                    if task.execution.append_only_optimization == "layered_v1":
                        raise ProviderError(ProviderErrorKind.BUDGET_EXCEEDED, budget_error)
                    return self._fail(task, ErrorKind.BUDGET_EXCEEDED, budget_error)
                self._emit(
                    "model.completed",
                    task,
                    {
                        "step": step_index,
                        "request_id": provider_request_id,
                        "content": response.content,
                        "tool_calls": [
                            call.model_dump(mode="json") for call in response.tool_calls
                        ],
                        "usage": response.usage.model_dump(mode="json"),
                    },
                )
                step.decision = response.content
                self._bridge.append_messages(
                    task,
                    progress.messages,
                    [
                        ModelMessage(
                            role="assistant",
                            content=response.content,
                            tool_calls=response.tool_calls,
                            continuation=response.continuation,
                        )
                    ],
                )
                pending_inputs = self._inputs.pending(
                    task,
                    step.consumed_input_sequence,
                )
                if pending_inputs:
                    return self._supersede_response_for_inputs(
                        task,
                        step,
                        response.tool_calls,
                        effects,
                        pending_inputs,
                        replace(
                            progress,
                            elapsed_seconds=progress.elapsed_seconds
                            + (self._scope.clock() - started),
                        ),
                    )
                if not response.tool_calls:
                    if not response.content.strip():
                        return self._fail(
                            task,
                            ErrorKind.PROVIDER_ERROR,
                            "provider returned neither tool calls nor a final response",
                        )
                    decision = review_final(
                        PolicyFacts.from_task(task),
                        self._policy.snapshot(),
                        content=response.content,
                        step_index=step_index,
                        finalizing=finalizing,
                        unknown_usage=bool(self.model_accounting.unknown_usage_attempts),
                        events=self._bridge.reference_events(task)
                        if task.execution.exploration_completion_policy == "verify_observations_v3"
                        else [],
                    )
                    if decision.reference_feedback is not None:
                        self._emit(
                            "retrieval.answer_reference_check", task, decision.reference_feedback
                        )
                    if decision.kind == "complete":
                        return self._complete(
                            task,
                            step,
                            step_index,
                            response.content,
                            completion_reason="provider_final",
                        )
                    self._policy.restore(decision.state)
                    for message in decision.messages:
                        self._bridge.append_messages(task, progress.messages, [message])
                    self._emit("retrieval.completion_review", task, {"step": step_index})

                if finalizing:
                    self._tools.cancel_pending(task, "finalization does not execute new tools")
                    return self._fail(
                        task,
                        ErrorKind.BUDGET_EXCEEDED,
                        "finalization failed: model requested additional tools",
                    )

                action = observe_action(
                    PolicyFacts.from_task(task),
                    response.tool_calls,
                    progress.previous_fingerprint,
                    progress.repeated_actions,
                )
                progress.previous_fingerprint, progress.repeated_actions = (
                    action.fingerprint,
                    action.repeated,
                )
                if action.error is not None:
                    return self._fail(task, ErrorKind.NO_PROGRESS, action.error)

                tool_group_start = len(progress.messages)
                # A completed step can outlive its final checkpoint after a crash.
                # Reconstruct this group's presentations from committed receipts once.
                step.tool_results = []
                from patchloop.execution.tool_batch import ToolBatchScheduler

                def check_read_batch(step: AgentStep = step) -> None:
                    self._scope.assert_owned()
                    if self.state_store is not None:
                        control = self.state_store.get_pending_control(task.id)
                        if control is not None:
                            raise ControlRequested(task.id, control.id)
                    pending = self._inputs.pending(task, step.consumed_input_sequence)
                    if pending:
                        raise InputRevisionConflict(
                            task.session_id or task.id,
                            step.consumed_input_sequence,
                            pending[-1].sequence,
                        )
                    if (
                        progress.elapsed_seconds + self._scope.clock() - started
                        > task.budget.max_seconds
                    ):
                        raise ProviderError(
                            ProviderErrorKind.BUDGET_EXCEEDED, "tool batch deadline exceeded"
                        )

                tool_batch = ToolBatchScheduler(
                    self._tools,
                    task,
                    response.tool_calls,
                    effects,
                    step.consumed_input_sequence,
                    check_read_batch,
                )
                for position, call in enumerate(response.tool_calls):
                    controlled = self._apply_pending_control(task)
                    if controlled is not None:
                        return controlled
                    pending_inputs = self._inputs.pending(
                        task,
                        step.consumed_input_sequence,
                    )
                    if pending_inputs:
                        return self._supersede_response_for_inputs(
                            task,
                            step,
                            response.tool_calls,
                            effects,
                            pending_inputs,
                            replace(
                                progress,
                                elapsed_seconds=progress.elapsed_seconds
                                + (self._scope.clock() - started),
                            ),
                        )
                    effect = effects[position] if position < len(effects) else None
                    try:
                        tool_receipt = tool_batch.get(position)
                        result = tool_receipt.result
                    except InputRevisionConflict:
                        return self._supersede_response_for_inputs(
                            task,
                            step,
                            response.tool_calls,
                            effects,
                            self._inputs.pending(
                                task,
                                step.consumed_input_sequence,
                            ),
                            replace(
                                progress,
                                elapsed_seconds=progress.elapsed_seconds
                                + (self._scope.clock() - started),
                            ),
                        )
                    except ControlRequested:
                        controlled = self._apply_pending_control(task)
                        if controlled is None:
                            raise
                        return controlled
                    step.tool_results.append(result)
                    if "retrieval.observation" in self.gateway.context.diagnostics:
                        self._emit(
                            "retrieval.observation",
                            task,
                            {
                                **cast(
                                    dict[str, object],
                                    self.gateway.context.diagnostics["retrieval.observation"],
                                ),
                                "call_id": call.id,
                                "raw_chars": len(result.output),
                                "raw_tokens": ContextEngine.estimate_message(
                                    ModelMessage(role="tool", content=result.output)
                                ),
                            },
                        )
                    observation, truncated = context_engine.compact_tool_result(result)
                    if task.execution.tool_contract_version == "recovery_v1" and result.failure:
                        observation = self._bridge.recovery_tool_observation(task, result)
                    elif task.execution.append_only_optimization == "layered_v1":
                        observation = self._bridge.layered_tool_observation(
                            task, result, observation
                        )
                    observation = self._bridge.verification_observation(task, result, observation)
                    if task.execution.append_only_optimization not in {"layered_v1", "harness_v1"}:
                        self._context_service.observe_truncation(truncated)
                    self._bridge.append_messages(
                        task,
                        progress.messages,
                        [
                            ModelMessage(
                                role="tool",
                                content=observation,
                                tool_call_id=call.id,
                            )
                        ],
                    )
                    # Disabled memory must not trigger workspace reads for unused inputs.
                    if self._memory.initialized:
                        self._memory.observe_tool(
                            task,
                            call,
                            result,
                            step_index,
                            plan=self.gateway.context.plan,
                            changed_paths=self.gateway.context.changes.changed_paths(),
                            diff=self.gateway.context.changes.diff(),
                        )
                    if (
                        (
                            task.execution.tool_contract_version == "recovery_v1"
                            or not task.execution.legacy_limits_enforced
                        )
                        and not self._tools.is_recovery_retry_placeholder(effect)
                        and self._tools.observe_recovery_result(task, call, result, effect)
                    ):
                        return self._fail(
                            task,
                            ErrorKind.NO_PROGRESS,
                            "a tool failure group reached the retry limit",
                        )
                    if (
                        not result.success
                        and not self._tools.is_recovery_retry_placeholder(effect)
                        and (task.execution.legacy_limits_enforced or not tool_receipt.replayed)
                    ):
                        outcome = observe_result(
                            PolicyFacts.from_task(task),
                            result,
                            progress.tool_failures,
                            progress.repeated_errors,
                        )
                        progress.tool_failures, progress.repeated_errors = (
                            outcome.failures,
                            outcome.repeated_errors,
                        )
                        if outcome.error_kind is not None:
                            return self._fail(task, outcome.error_kind, outcome.error or "")
                if task.execution.append_only_optimization in {"layered_v1", "harness_v1"}:
                    progress.messages = self._context_service.present_tool_batch(
                        self._bridge.turn_input(task),
                        progress.messages,
                        tool_group_start,
                        step.tool_results,
                        response.tool_calls,
                        progress.tool_specifications,
                        context_engine,
                    )
                if (
                    task.execution.legacy_limits_enforced
                    and self.gateway.context.replan_count > task.budget.max_replans
                ):
                    return self._fail(
                        task,
                        ErrorKind.BUDGET_EXCEEDED,
                        f"replan budget exceeded ({task.budget.max_replans})",
                    )

                step.status = StepStatus.COMPLETED
                step.finished_at = utc_now()
                self._writer.record_step(step)
                self._emit(
                    "step.completed",
                    task,
                    {
                        "step": step_index,
                        "tool_results": [
                            result.model_dump(mode="json") for result in step.tool_results
                        ],
                    },
                )
                if self._memory.initialized:
                    self._memory.observe_checkpoint(
                        task,
                        step_index + 1,
                        plan=self.gateway.context.plan,
                        changed_paths=self.gateway.context.changes.changed_paths(),
                    )
                if stable_layout and window.debug.dropped_steps:
                    progress.messages = self._context_service.compress_epoch(
                        self._bridge.turn_input(task),
                        progress.messages,
                        progress.tool_specifications,
                        step_index,
                        input_revision=state.consumed_input_sequence,
                    )
                state = self._checkpoint(
                    task,
                    replace(
                        progress,
                        next_step_index=step_index + 1,
                        elapsed_seconds=progress.elapsed_seconds + (self._scope.clock() - started),
                        consumed_input_sequence=state.consumed_input_sequence,
                        pending_effect_ids=[],
                        pending_model_request_step=None,
                        pending_provider_request_id=None,
                    ),
                )
                self._writer.save_checkpoint(state)
                self._writer.persist_task(task)
                return RuntimeAdvance(
                    status=AdvanceStatus.PROGRESSED,
                    task=task,
                    checkpoint=state,
                    detail=f"completed step {step_index}",
                )
        except ApprovalPending:
            return task
        except MemoryStoreError as exc:
            return self._fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        except MemoryProjectionBudgetError as exc:
            task.plan = self.gateway.context.plan
            task.report = self._build_report(str(exc))
            task.transition_runtime(TaskRuntimeCondition.PAUSING)
            task.transition_runtime(TaskRuntimeCondition.PAUSED)
            self._writer.persist_task(task)
            self._emit(
                "context.budget_exceeded",
                task,
                {
                    "reason": str(exc),
                    "required_tokens": exc.required_tokens,
                    "available_tokens": exc.available_tokens,
                    "required_keys": exc.required_keys,
                },
            )
            return task
        except ContextBudgetError as exc:
            if (task.execution.append_only_optimization == "layered_v1") or (
                append_only
                and context.append_only_state is not None
                and (context.append_only_state.last_submitted_message_count > 0)
            ):
                task.plan = self.gateway.context.plan
                task.report = self._build_report(str(exc))
                task.transition_runtime(TaskRuntimeCondition.PAUSING)
                task.transition_runtime(TaskRuntimeCondition.PAUSED)
                self._writer.persist_task(task)
                self._emit("context.budget_exceeded", task, {"reason": str(exc)})
                return task
            return self._fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
        except (WorkingMemoryBudgetError, MemoryDeltaTooLarge) as exc:
            return self._fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
        except TransportControlError as exc:
            if exc.action == "lease_lost":
                raise LeaseLost(task.id) from exc
            if append_only and self.state_store is not None:
                state = self.state_store.get_checkpoint(task.id)
            state = state.model_copy(
                update={
                    "elapsed_seconds": progress.elapsed_seconds + (self._scope.clock() - started),
                    "updated_at": utc_now(),
                }
            )
            self._writer.save_checkpoint(state)
            controlled = self._apply_pending_control(task)
            if controlled is not None:
                return controlled
            return self._pause_for_provider_error(task, exc)
        except ProviderError as exc:
            if (
                task.execution.append_only_optimization == "layered_v1"
                and exc.kind is ProviderErrorKind.BUDGET_EXCEEDED
            ):
                return self._pause_for_provider_error(task, exc)
            if exc.kind in {
                ProviderErrorKind.CONFIGURATION,
                ProviderErrorKind.AUTHENTICATION,
                ProviderErrorKind.RATE_LIMIT,
                ProviderErrorKind.CONNECTION,
                ProviderErrorKind.TIMEOUT,
                ProviderErrorKind.TRUNCATED,
                ProviderErrorKind.CONTEXT_LIMIT,
            }:
                return self._pause_for_provider_error(task, exc)
            return self._fail(task, ErrorKind.PROVIDER_ERROR, exc.safe_message)
        except ControlRequested:
            controlled = self._apply_pending_control(task)
            if controlled is not None:
                return controlled
            raise
        except StateConsistencyError as exc:
            return self._fail_state_consistency(task, exc)
        except (LeaseLost, SandboxCleanupError):
            raise
        except Exception as exc:
            return self._fail(task, ErrorKind.PROVIDER_ERROR, str(exc))
        return self._fail(
            task,
            ErrorKind.BUDGET_EXCEEDED,
            f"step budget exceeded ({task.budget.max_steps})",
        )

    def _complete(
        self,
        task: Task,
        step: AgentStep,
        step_index: int,
        summary: str,
        *,
        completion_reason: str,
    ) -> Task:
        task.plan = self.gateway.context.plan
        task.report = self._build_report(summary)
        task.transition(TaskStatus.COMPLETED, message=summary)
        step.status = StepStatus.COMPLETED
        step.finished_at = utc_now()
        self._writer.record_step(step)
        self._inputs.append_completion_turn(task, summary)
        self._writer.persist_task(task)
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

    def _supersede_response_for_inputs(
        self,
        task: Task,
        step: AgentStep,
        calls: list[ToolCall],
        effects: list[Effect],
        turns: list[Turn],
        progress: StepProgress,
    ) -> RuntimeAdvance:
        if not turns:
            raise RuntimeError("input revision changed but no committed Turn was found")
        paired_call_ids = {
            message.tool_call_id
            for message in progress.messages
            if message.role == "tool" and message.tool_call_id is not None
        }
        for receipt in self._tools.settle_for_inputs(task, calls, effects, paired_call_ids):
            result = receipt.result
            if not receipt.replayed or all(r.call_id != result.call_id for r in step.tool_results):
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
        self._writer.record_step(step)
        checkpoint = self._checkpoint(
            task,
            replace(
                progress,
                next_step_index=step.index + 1,
                elapsed_seconds=progress.elapsed_seconds,
                consumed_input_sequence=turns[-1].sequence,
                pending_effect_ids=[],
                pending_model_request_step=None,
                pending_provider_request_id=None,
            ),
        )
        self._writer.save_checkpoint(checkpoint)
        self._writer.persist_task(task)
        self._emit(
            "input.superseded_response",
            task,
            {
                "step": step.index,
                "through_sequence": turns[-1].sequence,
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
            detail="model response superseded by newer Session input",
        )

    def _fail(self, task: Task, kind: ErrorKind, message: str) -> Task:
        task.plan = self.gateway.context.plan
        task.report = self._build_report(message)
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

    def _fail_state_consistency(self, task: Task, error: StateConsistencyError) -> Task:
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

    def _cancel(self, task: Task, control: ControlRequest | None = None) -> Task:
        acknowledged = None
        if control is not None:
            acknowledged = self._scope.acknowledge_control(control)
        self._scope.cleanup(ControlKind.CANCEL.value)
        self._tools.cancel_pending(task, "task cancelled before backend execution")
        task.plan = self.gateway.context.plan
        task.report = self._build_report("task cancelled")
        task.transition(TaskStatus.CANCELLED)
        self._writer.persist_task(task)
        if acknowledged is not None:
            self._scope.settle_control(acknowledged)
        self._emit("task.cancelled", task, {"report": task.report.model_dump(mode="json")})
        return task

    def _pause(self, task: Task, control: ControlRequest) -> Task:
        acknowledged = self._scope.acknowledge_control(control)
        task.plan = self.gateway.context.plan
        task.report = self._build_report("task paused")
        if task.runtime_condition is TaskRuntimeCondition.RUNNING:
            task.transition_runtime(TaskRuntimeCondition.PAUSING)
            self._writer.persist_task(task)
        self._scope.cleanup(ControlKind.PAUSE.value)
        task.transition_runtime(TaskRuntimeCondition.PAUSED)
        self._writer.persist_task(task)
        self._scope.settle_control(acknowledged)
        self._emit("task.paused", task, {"report": task.report.model_dump(mode="json")})
        return task

    def _pause_for_provider_error(self, task: Task, error: ProviderError) -> Task:
        checkpoint = None
        if self.state_store is not None:
            # Preflight failures occur before the first checkpoint exists.
            with suppress(TaskNotFoundError):
                checkpoint = self.state_store.get_checkpoint(task.id)
        if checkpoint is not None:
            self._writer.save_checkpoint(
                checkpoint.model_copy(
                    update={
                        "input_tokens": self.model_accounting.input_tokens,
                        "output_tokens": self.model_accounting.output_tokens,
                        "cost_usd": self.model_accounting.cost_usd,
                        "cost_status": self.model_accounting.cost_status,
                        "provider_requests": self.model_accounting.provider_requests,
                        "provider_attempts": self.model_accounting.provider_attempts,
                        "unknown_usage_attempts": self.model_accounting.unknown_usage_attempts,
                        "reserved_cost_usd": self.model_accounting.reserved_cost_usd,
                        "accounted_provider_attempt_ids": list(
                            self.model_accounting.accounted_provider_attempt_ids
                        ),
                        "unknown_model_usage_steps": list(
                            self.model_accounting.unknown_model_usage_steps
                        ),
                    }
                )
            )
        task.plan = self.gateway.context.plan
        task.report = self._build_report(error.safe_message)
        task.report.termination_kind = (
            ErrorKind.BUDGET_EXCEEDED
            if error.kind is ProviderErrorKind.BUDGET_EXCEEDED
            else ErrorKind.PROVIDER_ERROR
        )
        if task.runtime_condition is TaskRuntimeCondition.RUNNING:
            task.transition_runtime(TaskRuntimeCondition.PAUSING)
        if task.runtime_condition is TaskRuntimeCondition.PAUSING:
            task.transition_runtime(TaskRuntimeCondition.PAUSED)
        self._writer.persist_task(task)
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

    def _apply_pending_control(self, task: Task) -> Task | None:
        if self.state_store is None:
            return None
        control = self._scope.pending_control(task)
        if control is None:
            return None
        if control.kind is ControlKind.CANCEL:
            return self._cancel(task, control)
        return self._pause(task, control)

    def _build_report(self, summary: str) -> TaskReport:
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
                accounting=self.model_accounting,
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

    def _model_budget_error(self, task: Task) -> str | None:
        decision = model_budget_decision(PolicyFacts.from_task(task), self.model_accounting)
        if decision.event is not None:
            self._emit("budget.exceeded", task, decision.event)
        return decision.error

    def _prepare_exploration_request(
        self,
        task: Task,
        state: RuntimeCheckpoint,
        messages: list[ModelMessage],
        *,
        step_index: int,
        fresh_request: bool,
    ) -> tuple[RuntimeCheckpoint, RunPolicyDecision]:
        assert self.state_store is not None
        results = self.state_store.list_tool_results(task.id)
        count = len({result.call_id for result in results})
        decision = before_request(
            PolicyFacts.from_task(task),
            self._policy.snapshot(),
            step_index=step_index,
            accounting=self.model_accounting,
            logical_calls=count,
            final_output_reserve=self._final_output_reserve(task),
            request_output_limit=self.provider_binding.generation.max_output_tokens,
            pending_effects=bool(state.pending_effect_ids),
            fresh_request=fresh_request,
        )
        if decision.error_kind is None and fresh_request:
            decision = exploration_reminders(
                PolicyFacts.from_task(task),
                decision.state,
                logical_calls=count,
                evidence=self._bridge.exploration_evidence(task, results),
                finalizing=decision.finalizing,
            )
            for message in decision.messages:
                self._bridge.append_messages(task, messages, [message])
            self._policy.restore(decision.state)
            state = state.model_copy(
                update={"exploration_state": self._policy.snapshot(), "messages": messages}
            )
            self._writer.save_checkpoint(state)
        return state, decision

    def _final_output_reserve(self, task: Task) -> int:
        return self._model_calls.final_output_reserve(self._model_call_policy(task))

    def _window_budget(self, task: Task) -> WindowBudgetSnapshot | None:
        return self._context_service.window_budget(
            self._bridge.turn_input(task),
            self.provider_binding,
            self._context_service.pending_compaction,
        )

    def _admit_request(self, task: Task, request: ProviderRequest) -> ContextAdmission:
        return self._context_service.admit_request(
            self._bridge.turn_input(task),
            request,
            self.provider_binding,
            self._context_service.pending_compaction,
        )

    def _request_admission_policy(
        self,
        task: Task,
        request: ProviderRequest,
    ) -> RequestAdmissionPolicy:
        return self._context_service.admission_policy(
            self._bridge.turn_input(task),
            request,
            self.provider_binding,
            self._context_service.pending_compaction,
        )

    def _ordinary_output_limit(self, task: Task) -> int | None:
        return self._model_calls.ordinary_output_limit(self._model_call_policy(task))

    def _model_call_policy(self, task: Task) -> ModelCallPolicy:
        return ModelCallPolicy(
            task_id=task.id,
            budget=task.budget.model_copy(deep=True),
            task_binding=task.execution.provider,
            append_only_optimization=task.execution.append_only_optimization,
            context_budget_policy=task.execution.context_budget_policy,
            compression_policy=task.execution.compression_policy,
            harness_compaction_max_output_tokens=task.execution.harness_compaction_max_output_tokens,
            exploration_policy=task.execution.exploration_policy,
            deadline_monotonic=self._scope.deadline_monotonic,
            finalization_pending=bool(self._policy.finalization_pending),
        )

    def _request_model(self, task: Task, request: ProviderRequest) -> ModelResponse:
        # Compatibility hook for existing receipt/fault-injection fixtures.
        policy = self._model_call_policy(task)
        return self._model_calls.execute(
            policy,
            request,
            None
            if self._model_calls.request_exists(request.request_id)
            else self._request_admission_policy(task, request),
            emit=lambda name, data: self._emit(name, task, data),
        )

    def _provider_request_exists(self, request_id: str) -> bool:
        return self._model_calls.request_exists(request_id)

    @staticmethod
    def _provider_request_id(
        task: Task,
        *,
        purpose: ProviderRequestPurpose,
        step_index: int,
        epoch_generation: int,
        input_revision: int,
    ) -> str:
        return ModelCallService.request_id(
            task.id,
            purpose=purpose,
            step_index=step_index,
            epoch_generation=epoch_generation,
            input_revision=input_revision,
        )

    def _checkpoint(self, task: Task, progress: StepProgress) -> RuntimeCheckpoint:
        if not self._context_service.initialized:
            raise RuntimeError("prompt-cache coordinator was not initialized")
        return self._writer.build_checkpoint(
            task,
            progress,
            context=self._bridge.snapshot(task, progress.messages, progress.tool_specifications),
            accounting=self.model_accounting,
            execution=self._bridge.execution_facts(),
            memory=self._memory.snapshot(),
            recovery=self._tools.snapshot(),
            exploration=self._policy.snapshot(),
        )

    @staticmethod
    def _context_identity(task: Task, specifications: list[ToolSpec]) -> str:
        return ContextService.context_identity(
            ExecutionContextBridge.turn_input(task), specifications
        )

    def _emit(self, event_type: str, task: Task, data: dict[str, object]) -> None:
        self._events.logger = self.event_logger
        self._events(event_type, task, data)
