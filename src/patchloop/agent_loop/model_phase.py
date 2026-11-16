"""Prepare one complete model response and its ordered effects.

AdvanceFrame carries the same working checkpoint and StepProgress across context
preparation, frozen replay, pending-request save, provider execution, response and
batch commits, accounting and assistant presentation. Existing services own all
state and algorithms. A ModelPhaseResult has a full response and the window
needed at step end. Errors propagate to AgentLoop.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from patchloop.agent_loop.contracts import AdvanceFrame, ModelPhaseResult
from patchloop.agent_loop.lifecycle import RuntimeLifecycle
from patchloop.context import (
    ContextBudgetError,
    ContextEngine,
    ContextWindow,
)
from patchloop.context.presentation import semantic_hash
from patchloop.context.service import ContextService
from patchloop.domain import (
    AgentStep,
    ErrorKind,
    PromptCacheLayout,
    StepStatus,
    Task,
    utc_now,
)
from patchloop.execution.checkpointing import ExecutionStateWriter
from patchloop.execution.context_bridge import ExecutionContextBridge
from patchloop.execution.context_commit import ContextCommitAdapter
from patchloop.execution.memory_runtime import RuntimeMemoryAdapter
from patchloop.execution.model_call_contracts import ModelCallPolicy, RequestAdmissionPolicy
from patchloop.execution.model_calls import ModelCallService
from patchloop.execution.run_policies import (
    PolicyFacts,
    RunPolicyDecision,
    RunPolicyState,
    after_budget_preview,
    before_request,
    exploration_reminders,
    model_budget_decision,
)
from patchloop.execution.runtime_contracts import PhaseFailure, PreparedStep
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.execution.scope import RuntimeExecutionScope
from patchloop.execution.session_inputs import SessionInputService
from patchloop.execution.tool_execution import ToolExecutionService
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.persistence_contracts import ControlRequested
from patchloop.providers.base import (
    ModelMessage,
    ModelResponse,
    ProviderRequest,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.context_budget import (
    ContextAdmission,
    WindowBudgetSnapshot,
    admit_context,
    context_safety_units,
)
from patchloop.providers.contracts import (
    ProviderBinding,
    ProviderError,
    ProviderErrorKind,
)
from patchloop.tools.gateway import ToolGateway


class ModelPhase:
    def __init__(
        self,
        *,
        gateway: ToolGateway,
        store: SQLiteStore | None,
        context: ContextService,
        bridge: ExecutionContextBridge,
        writer: ExecutionStateWriter,
        inputs: SessionInputService,
        tools: ToolExecutionService,
        memory: RuntimeMemoryAdapter,
        scope: RuntimeExecutionScope,
        events: RuntimeEvents,
        lifecycle: RuntimeLifecycle,
        binding: ProviderBinding,
        calls: ModelCallService,
        policy: RunPolicyState,
        model_call_policy: Callable[[Task], ModelCallPolicy],
        bind_context_preparation: Callable[[Task, RuntimeCheckpoint], ContextCommitAdapter],
    ) -> None:
        self.gateway = gateway
        self.state_store = store
        self._context_service = context
        self._bridge = bridge
        self._writer = writer
        self._inputs = inputs
        self._tools = tools
        self._memory = memory
        self._scope = scope
        self._emit = events
        self._lifecycle = lifecycle
        self.provider_binding = binding
        self._model_calls = calls
        self._policy = policy
        self._model_call_policy = model_call_policy
        self._bind_context_preparation = bind_context_preparation

    def prepare(
        self, task: Task, frame: AdvanceFrame, *, engine: ContextEngine
    ) -> ModelPhaseResult:
        progress = frame.progress
        step_index = progress.next_step_index
        context = self._context_service
        append_only = context.layout is PromptCacheLayout.APPEND_ONLY
        context_engine = engine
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
                    input_revision=frame.checkpoint.consumed_input_sequence,
                )
            )
        )
        pending_id = frame.checkpoint.pending_provider_request_id
        saved_request = (
            self._model_calls.get_request(pending_id)
            if pending_id is not None and self._model_calls.request_exists(pending_id)
            else None
        )
        # A completed response must be paired with its original input revision, even
        # when the user submitted a new turn before its batch was committed.
        newer_input = (
            pending_id is not None
            and (saved_request is None or saved_request.response is None)
            and bool(self._inputs.pending(task, frame.checkpoint.consumed_input_sequence))
        )
        if newer_input and context.pending_compaction is None:
            replay_prompt = False
        frozen_request = saved_request is not None and not newer_input
        fresh = (
            persisted_step is None
            and not frozen_request
            and not replay_prompt
            and context.pending_compaction is None
        )
        header_output_limit = self._ordinary_output_limit(task) if fresh else None
        if fresh:
            # Names advertised to the model come from this epoch's effective tool list.
            specs = context.frozen_tools if append_only else self.gateway.specifications()
            self._record_request_history(task, frame, specs)
            frame.checkpoint, progress.messages = self._inputs.consume(
                task,
                frame.checkpoint,
                progress.messages,
                observations=self.gateway.step_observations()
                if pending_id is None and self.gateway.step_observations is not None
                else (),
            )
        step = persisted_step or AgentStep(
            task_id=task.id,
            index=step_index,
            status=StepStatus.RUNNING,
            consumed_input_sequence=frame.checkpoint.consumed_input_sequence,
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
            specs
            if fresh
            else (
                frame.checkpoint.tool_specifications
                if frame.checkpoint.tool_specifications is not None
                else context.frozen_tools
            )
        )
        finalizing = False
        if task.execution.exploration_policy == "bounded_v1":
            frame.checkpoint, decision = self._prepare_exploration_request(
                task,
                frame.checkpoint,
                progress.messages,
                step_index=step_index,
                fresh_request=fresh,
            )
            finalizing = decision.finalizing
            if decision.error_kind is not None:
                raise PhaseFailure(decision.error_kind, decision.reason or "")
        if fresh:
            self._bridge.environment.prepare(
                task, self.gateway, step_index, frame.checkpoint.consumed_input_sequence
            )
        layered_memory = None
        memory_projection = None
        output_before_context = self._model_calls.snapshot().output_tokens
        epoch_before_context = context.epoch_generation
        if append_only:
            frame.checkpoint, window = self._prepare_append_only_window(
                task,
                frame.checkpoint,
                progress.messages,
                progress.tool_specifications,
                context_engine,
                replay=replay_prompt or frozen_request or persisted_step is not None,
            )
            progress.messages = list(window.messages)
            if persisted_step is None:
                step.consumed_input_sequence = frame.checkpoint.consumed_input_sequence
        else:
            try:
                window, layered_memory, memory_projection = self._context_service.prepare_legacy(
                    self._bridge.turn_input(task),
                    progress.messages,
                    progress.tool_specifications,
                    context_engine,
                    step_index,
                )
            except ContextBudgetError as exc:
                raise PhaseFailure(ErrorKind.BUDGET_EXCEEDED, str(exc)) from exc
        if (
            task.execution.context_budget_policy == "harness_window_v2"
            and task.execution.exploration_policy == "bounded_v1"
            and task.budget.max_output_tokens is not None
            and (
                self._model_calls.snapshot().output_tokens != output_before_context
                or context.epoch_generation != epoch_before_context
            )
            and persisted_step is None
            and not self._policy.finalization_pending
        ):
            # Also covers replay of an accounted, not-yet-published compaction.
            frame.checkpoint, decision = self._prepare_exploration_request(
                task, frame.checkpoint, progress.messages, step_index=step_index, fresh_request=True
            )
            finalizing = decision.finalizing
            if decision.error_kind is not None:
                raise PhaseFailure(decision.error_kind, decision.reason or "")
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
            input_revision=frame.checkpoint.consumed_input_sequence,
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
                and not self._model_calls.request_exists(provider_request_id)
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
                required = self._model_calls.reservation(preview) + self._model_calls.reservation(
                    final_reserve
                )
                available = (
                    task.budget.max_cost_usd
                    - self._model_calls.snapshot().cost_usd
                    - self._model_calls.snapshot().reserved_cost_usd
                )
                decision = after_budget_preview(
                    self._policy.snapshot(),
                    required=required,
                    available=available,
                    unknown_usage=bool(self._model_calls.snapshot().unknown_usage_attempts),
                    pending_effects=bool(frame.checkpoint.pending_effect_ids),
                )
                if decision.error_kind is not None:
                    raise PhaseFailure(decision.error_kind, decision.reason or "")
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
            if not self._model_calls.request_exists(provider_request_id):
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
                    frame.checkpoint, window = self._prepare_append_only_window(
                        task,
                        frame.checkpoint,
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
                        input_revision=frame.checkpoint.consumed_input_sequence,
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
        if (
            response is None
            and not self._model_calls.request_exists(provider_request_id)
            and (
                not fresh
                or context.epoch_generation != epoch_before_context
                or self._ordinary_output_limit(task) != header_output_limit
            )
        ):
            self._record_request_history(task, frame, progress.tool_specifications)
        prepared_request = self._context_service.freeze_request(
            self._bridge.turn_input(task),
            step_index,
            window,
            progress.tool_specifications,
            provider_request_id,
            memory_projection,
        )
        if response is None:
            frame.checkpoint = self._lifecycle.checkpoint(
                task,
                replace(
                    progress,
                    next_step_index=step_index,
                    elapsed_seconds=progress.elapsed_seconds
                    + (self._scope.clock() - frame.started_monotonic),
                    consumed_input_sequence=frame.checkpoint.consumed_input_sequence,
                    pending_effect_ids=frame.checkpoint.pending_effect_ids,
                    pending_model_request_step=step_index,
                    pending_provider_request_id=provider_request_id,
                ),
            )
            if finalizing:
                self._policy.mark_finalization_attempt(provider_request_id)
                frame.checkpoint = frame.checkpoint.model_copy(
                    update={
                        "exploration_state": self._policy.snapshot(),
                    }
                )
            self._writer.save_checkpoint(frame.checkpoint)
            provider_request = ProviderRequest(
                request_id=provider_request_id,
                input_estimator_version="request_projection_v3"
                if task.execution.context_budget_policy == "separated_v2"
                else "request_projection_v2",
                task_id=task.id,
                step_index=step_index,
                purpose=ProviderRequestPurpose.AGENT_STEP,
                epoch_generation=context.epoch_generation,
                input_revision=frame.checkpoint.consumed_input_sequence,
                messages=tuple(prepared_request.messages),
                tools=tuple(prepared_request.tools),
                max_output_tokens=self._ordinary_output_limit(task),
            )
            response = self._execute_request(task, provider_request)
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
            frame.checkpoint = frame.checkpoint.model_copy(
                update={
                    "event_sequence": self._writer.current_event_sequence(task),
                    "pending_effect_ids": [effect.id for effect in effects],
                    "pending_model_request_step": None,
                    "pending_provider_request_id": None,
                    "elapsed_seconds": progress.elapsed_seconds
                    + (self._scope.clock() - frame.started_monotonic),
                    "updated_at": utc_now(),
                }
            )
            self._writer.save_checkpoint(frame.checkpoint)
        else:
            effects = list(prepared_step.effects)
        controlled = self._scope.pending_control(task)
        if controlled is not None:
            raise ControlRequested(task.id, controlled.id)
        usage_accounted = not self._model_calls.account_response(
            provider_request_id,
            response,
            step_index=step_index,
            ordinary=True,
        )
        if not usage_accounted:
            frame.checkpoint = self._writer.account_response(
                frame.checkpoint,
                self._model_calls.snapshot(),
                progress.elapsed_seconds + (self._scope.clock() - frame.started_monotonic),
            )
        cache_observation = context.observe_response(
            prepared_request,
            response.usage,
            account_usage=not usage_accounted,
        )
        # Cache usage and Provider usage share the same durable deduplication boundary.
        frame.checkpoint = frame.checkpoint.model_copy(update={**context.checkpoint_fields()})
        self._writer.save_checkpoint(frame.checkpoint)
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
            raise PhaseFailure(ErrorKind.BUDGET_EXCEEDED, budget_error)
        self._emit(
            "model.completed",
            task,
            {
                "step": step_index,
                "request_id": provider_request_id,
                "content": response.content,
                "tool_calls": [call.model_dump(mode="json") for call in response.tool_calls],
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
        assert response is not None
        return ModelPhaseResult(PreparedStep(step, response, tuple(effects)), window, finalizing)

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

    def _model_budget_error(self, task: Task) -> str | None:
        decision = model_budget_decision(PolicyFacts.from_task(task), self._model_calls.snapshot())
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
            accounting=self._model_calls.snapshot(),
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

    def _record_request_history(
        self, task: Task, frame: AdvanceFrame, tools: list[ToolSpec]
    ) -> None:
        guard = self._scope.lease_guard()
        if self.state_store is None or task.session_id is None or guard is None:
            return
        binding = self.provider_binding
        header = {
            "protocol": binding.protocol.value,
            "dialect": binding.dialect.value,
            "generation": binding.generation.model_dump(mode="json"),
            "max_output_tokens": self._ordinary_output_limit(task),
            "streaming": binding.transport.streaming,
            "tools": [t.model_dump(mode="json") for t in tools],
        }
        context = {
            "profile": binding.profile_id,
            "route": semantic_hash({"base_url": binding.base_url}),
            "model": binding.model,
            "protocol": binding.protocol.value,
            "window": binding.capabilities.context_window_tokens,
            "input_window": task.budget.max_context_tokens,
            "prompt_layout": task.execution.prompt_cache_layout.value,
            "prompt_optimization": task.execution.append_only_optimization,
        }
        self.state_store.prepare_request_history(
            task.id,
            frame.progress.next_step_index,
            self._context_service.epoch_generation,
            frame.checkpoint.consumed_input_sequence,
            header,
            context,
            lease_guard=guard,
        )

    def _ordinary_output_limit(self, task: Task) -> int | None:
        return self._model_calls.ordinary_output_limit(self._model_call_policy(task))

    def _execute_request(self, task: Task, request: ProviderRequest) -> ModelResponse:
        policy = self._model_call_policy(task)
        return self._model_calls.execute(
            policy,
            request,
            None
            if self._model_calls.request_exists(request.request_id)
            else self._request_admission_policy(task, request),
            emit=lambda name, data: self._emit(name, task, data),
        )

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
