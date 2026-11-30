"""Drive one owned task to its next handoff, one committed step at a time.

The loop restores per-step progress, enforces control/deadlines, delegates model
and tool phases, reviews final output and commits the original step-end sequence.
AdvanceFrame holds only local working references; services retain state ownership.
The original catch boundary maps recoverable errors through RuntimeLifecycle;
entry validation, lease loss and cleanup failures still escape. Task stops project
to RuntimeAdvance with the entry checkpoint, without another Store read/save.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from patchloop.agent_loop.contracts import (
    AdvanceFrame,
    PhaseFailure,
    RunReady,
    StepProgress,
    ToolBatchInterrupted,
)
from patchloop.agent_loop.lifecycle import RuntimeLifecycle
from patchloop.agent_loop.model_phase import ModelPhase
from patchloop.agent_loop.run_policies import (
    PolicyFacts,
    RunPolicyState,
    observe_action,
    review_final,
)
from patchloop.agent_loop.tool_phase import ToolPhase
from patchloop.context import (
    ContextBudgetError,
    ContextEngine,
    summary_evidence,
)
from patchloop.context.bridge import ExecutionContextBridge
from patchloop.context.compaction import (
    CompressionFailure,
)
from patchloop.context.runtime_contracts import (
    ContextRuntimeSnapshot,
)
from patchloop.context.service import ContextService
from patchloop.domain import (
    ErrorKind,
    PromptCacheLayout,
    StepStatus,
    Task,
    utc_now,
)
from patchloop.events import RuntimeEvents
from patchloop.execution.approvals import ApprovalConditionsChanged, ApprovalPending
from patchloop.execution.driver import RuntimeAdvance, advance_status_for_task, drive_until_yield
from patchloop.execution.model_calls import ModelCallService
from patchloop.execution.models import EffectStatus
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
    ControlRequested,
    InputRevisionConflict,
    LeaseLost,
    StateConsistencyError,
)
from patchloop.prompt_cache.publication import (
    MemoryDeltaTooLarge,
)
from patchloop.providers.contracts import (
    ProviderError,
    ProviderErrorKind,
)
from patchloop.providers.transport import TransportControlError
from patchloop.sandbox import (
    SandboxCleanupError,
)
from patchloop.session.inputs import SessionInputService
from patchloop.session.writer import ContextCommitAdapter, SessionWriter
from patchloop.tools.gateway import ToolGateway


class AgentLoop:
    def __init__(
        self,
        *,
        gateway: ToolGateway,
        store: SQLiteStore | None,
        context: ContextService,
        bridge: ExecutionContextBridge,
        writer: SessionWriter,
        inputs: SessionInputService,
        tools: ToolExecutionService,
        memory: RuntimeMemoryAdapter,
        scope: RuntimeExecutionScope,
        events: RuntimeEvents,
        lifecycle: RuntimeLifecycle,
        calls: ModelCallService,
        policy: RunPolicyState,
        model: ModelPhase,
        tool: ToolPhase,
        engine: ContextEngine | None,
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
        self._model_calls = calls
        self._policy = policy
        self._model = model
        self._tool = tool
        self.context_engine = engine
        self._bind_context_preparation = bind_context_preparation
        self._restored_batch = False
        self._recover_feedback = False

    def run_until_yield(self, ready: RunReady) -> RuntimeAdvance:
        self._restored_batch = ready.restored_batch
        self._recover_feedback = ready.restored_batch or ready.checkpoint.next_step_index > 0
        return drive_until_yield(
            self.advance(ready.task, ready.checkpoint),
            lambda prior: self.advance(prior.task, prior.checkpoint),
        )

    def advance(self, task: Task, checkpoint: RuntimeCheckpoint) -> RuntimeAdvance:
        outcome = self._advance(task, checkpoint)
        if isinstance(outcome, RuntimeAdvance):
            return outcome
        return RuntimeAdvance(
            status=advance_status_for_task(outcome),
            task=outcome,
            checkpoint=checkpoint,
            detail=outcome.error or outcome.result or "",
        )

    def _advance(self, task: Task, state: RuntimeCheckpoint) -> Task | RuntimeAdvance:
        self._policy.restore(state.exploration_state)
        if (
            task.execution.tool_contract_version == "recovery_v1"
            or not task.execution.legacy_limits_enforced
        ):
            self._tools.restore(state.tool_recovery_state)
            if self._recover_feedback and self._tools.replay_recovery_results(task):
                return self._lifecycle.fail(
                    task, ErrorKind.NO_PROGRESS, "a tool failure group reached the retry limit"
                )
        self._recover_feedback = False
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
        frame = AdvanceFrame(state, progress, self._scope.clock())
        self._scope.deadline_monotonic = frame.started_monotonic + max(
            0.0, task.budget.max_seconds - progress.elapsed_seconds
        )
        self._bind_context_preparation(task, frame.checkpoint)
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
                and self._inputs.pending(task, frame.checkpoint.consumed_input_sequence)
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
                frame.checkpoint = frame.checkpoint.model_copy(
                    update={"pending_context_compaction": None}
                )
                frame.checkpoint, progress.messages = self._inputs.consume(
                    task, frame.checkpoint, progress.messages
                )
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
                frame.checkpoint.next_step_index,
                min(frame.checkpoint.next_step_index + 1, task.budget.max_steps),
            ):
                elapsed = progress.elapsed_seconds + (self._scope.clock() - frame.started_monotonic)
                if elapsed > task.budget.max_seconds:
                    return self._lifecycle.fail(
                        task,
                        ErrorKind.BUDGET_EXCEEDED,
                        f"time budget exceeded after {step_index} steps",
                    )
                controlled = self._lifecycle.apply_pending_control(task)
                if controlled is not None:
                    return controlled

                model = self._model.prepare(
                    task, frame, engine=context_engine, restoring=self._restored_batch
                )
                assert progress.tool_specifications is not None
                step = model.prepared.step
                response = model.prepared.response
                assert response is not None
                effects = list(model.prepared.effects)
                window = model.window
                finalizing = model.finalizing
                pending_inputs = self._inputs.pending(
                    task,
                    step.consumed_input_sequence,
                )
                if pending_inputs:
                    self._restored_batch = False
                    return self._lifecycle.supersede_response_for_inputs(
                        task,
                        step,
                        response.tool_calls,
                        effects,
                        pending_inputs,
                        replace(
                            progress,
                            elapsed_seconds=progress.elapsed_seconds
                            + (self._scope.clock() - frame.started_monotonic),
                        ),
                    )
                if self._restored_batch:
                    self._restored_batch = False
                    guard = self._scope.lease_guard()
                    if effects and guard is not None and self.state_store is not None:
                        allowed = self.state_store.approval_continuations(
                            task.id, lease_guard=guard
                        )
                        unclaimed = any(
                            effect.status
                            in {EffectStatus.PREPARED, EffectStatus.WAITING_FOR_APPROVAL}
                            for effect in effects
                        )
                        missing_claim = any(
                            effect.status in {EffectStatus.EXECUTING, EffectStatus.UNKNOWN}
                            and not effect.result_ref
                            for effect in effects
                        )
                        if missing_claim or (
                            unclaimed and allowed.isdisjoint(effect.id for effect in effects)
                        ):
                            return self._lifecycle.supersede_response_for_inputs(
                                task,
                                step,
                                response.tool_calls,
                                effects,
                                [],
                                replace(
                                    progress,
                                    elapsed_seconds=progress.elapsed_seconds
                                    + self._scope.clock()
                                    - frame.started_monotonic,
                                ),
                                interrupted=True,
                            )
                if not response.tool_calls:
                    if not response.content.strip():
                        return self._lifecycle.fail(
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
                        unknown_usage=bool(self._model_calls.snapshot().unknown_usage_attempts),
                        completion_feedback=self.gateway.context.completion_feedback()
                        if self.gateway.context.completion_feedback
                        else None,
                        events=self._bridge.reference_events(task)
                        if task.execution.exploration_completion_policy == "verify_observations_v3"
                        else [],
                    )
                    if decision.reference_feedback is not None:
                        self._emit(
                            "retrieval.answer_reference_check", task, decision.reference_feedback
                        )
                    if decision.kind == "complete":
                        try:
                            return self._lifecycle.complete(
                                task,
                                step,
                                step_index,
                                response.content,
                                completion_reason="provider_final",
                            )
                        except InputRevisionConflict:
                            return self._lifecycle.supersede_response_for_inputs(
                                task,
                                step,
                                response.tool_calls,
                                effects,
                                self._inputs.pending(task, step.consumed_input_sequence),
                                replace(
                                    progress,
                                    elapsed_seconds=progress.elapsed_seconds
                                    + self._scope.clock()
                                    - frame.started_monotonic,
                                ),
                            )
                    self._policy.restore(decision.state)
                    for message in decision.messages:
                        self._bridge.append_messages(task, progress.messages, [message])
                    self._emit("retrieval.completion_review", task, {"step": step_index})

                if finalizing:
                    self._tools.cancel_pending(task, "finalization does not execute new tools")
                    return self._lifecycle.fail(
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
                    return self._lifecycle.fail(task, ErrorKind.NO_PROGRESS, action.error)

                try:
                    step = self._tool.execute(task, frame, model, engine=context_engine)
                except (ApprovalConditionsChanged, PhaseFailure) as exc:
                    handoff = self._lifecycle.supersede_response_for_inputs(
                        task,
                        step,
                        response.tool_calls,
                        effects,
                        [],
                        replace(
                            progress,
                            elapsed_seconds=progress.elapsed_seconds
                            + self._scope.clock()
                            - frame.started_monotonic,
                        ),
                        cancellation_reason=str(exc),
                    )
                    if isinstance(exc, PhaseFailure):
                        return self._lifecycle.fail(task, exc.kind, str(exc))
                    return handoff
                except InputRevisionConflict:
                    return self._lifecycle.supersede_response_for_inputs(
                        task,
                        step,
                        response.tool_calls,
                        effects,
                        self._inputs.pending(task, step.consumed_input_sequence),
                        replace(
                            progress,
                            elapsed_seconds=progress.elapsed_seconds
                            + self._scope.clock()
                            - frame.started_monotonic,
                        ),
                    )

                step.status = StepStatus.COMPLETED
                step.finished_at = utc_now()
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
                        input_revision=frame.checkpoint.consumed_input_sequence,
                    )
                frame.checkpoint = self._lifecycle.checkpoint(
                    task,
                    replace(
                        progress,
                        next_step_index=step_index + 1,
                        elapsed_seconds=progress.elapsed_seconds
                        + (self._scope.clock() - frame.started_monotonic),
                        consumed_input_sequence=frame.checkpoint.consumed_input_sequence,
                        pending_effect_ids=[],
                        pending_model_request_step=None,
                        pending_provider_request_id=None,
                    ),
                )
                self._writer.close_step(step, frame.checkpoint)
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
                self._writer.persist_task(task)
                return RuntimeAdvance(
                    status=AdvanceStatus.PROGRESSED,
                    task=task,
                    checkpoint=frame.checkpoint,
                    detail=f"completed step {step_index}",
                )
        except PhaseFailure as exc:
            return self._lifecycle.fail(task, exc.kind, str(exc))
        except ToolBatchInterrupted as exc:
            if self.state_store is None:
                return self._lifecycle.fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
            return self._lifecycle.pause_for_tool_batch(task, exc)
        except ApprovalPending:
            return task
        except MemoryStoreError as exc:
            return self._lifecycle.fail(task, ErrorKind.EXECUTION_ERROR, str(exc))
        except MemoryProjectionBudgetError as exc:
            return self._lifecycle.pause_for_context_budget(task, exc)
        except ContextBudgetError as exc:
            if (task.execution.append_only_optimization == "layered_v1") or (
                append_only
                and context.append_only_state is not None
                and (context.append_only_state.last_submitted_message_count > 0)
            ):
                return self._lifecycle.pause_for_context_budget(task, exc)
            return self._lifecycle.fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
        except (WorkingMemoryBudgetError, MemoryDeltaTooLarge) as exc:
            return self._lifecycle.fail(task, ErrorKind.BUDGET_EXCEEDED, str(exc))
        except TransportControlError as exc:
            if exc.action == "lease_lost":
                raise LeaseLost(task.id) from exc
            if self.state_store is not None:
                frame.checkpoint = self.state_store.get_checkpoint(task.id)
            frame.checkpoint = self._writer.account_response(
                frame.checkpoint,
                self._model_calls.snapshot(),
                progress.elapsed_seconds + self._scope.clock() - frame.started_monotonic,
            )
            self._writer.save_checkpoint(frame.checkpoint)
            controlled = self._lifecycle.apply_pending_control(task)
            if controlled is not None:
                return controlled
            return self._lifecycle.pause_for_provider_error(task, exc)
        except ProviderError as exc:
            if (
                task.execution.append_only_optimization == "layered_v1"
                and exc.kind is ProviderErrorKind.BUDGET_EXCEEDED
            ):
                return self._lifecycle.pause_for_provider_error(task, exc)
            if exc.kind in {
                ProviderErrorKind.CONFIGURATION,
                ProviderErrorKind.AUTHENTICATION,
                ProviderErrorKind.RATE_LIMIT,
                ProviderErrorKind.CONNECTION,
                ProviderErrorKind.TIMEOUT,
                ProviderErrorKind.TRUNCATED,
                ProviderErrorKind.CONTEXT_LIMIT,
            }:
                return self._lifecycle.pause_for_provider_error(task, exc)
            return self._lifecycle.fail(task, ErrorKind.PROVIDER_ERROR, exc.safe_message)
        except ControlRequested:
            controlled = self._lifecycle.apply_pending_control(task)
            if controlled is not None:
                return controlled
            raise
        except StateConsistencyError as exc:
            return self._lifecycle.fail_state_consistency(task, exc)
        except (LeaseLost, SandboxCleanupError):
            raise
        except Exception as exc:
            return self._lifecycle.fail(task, ErrorKind.PROVIDER_ERROR, str(exc))
        return self._lifecycle.fail(
            task,
            ErrorKind.BUDGET_EXCEEDED,
            f"step budget exceeded ({task.budget.max_steps})",
        )
