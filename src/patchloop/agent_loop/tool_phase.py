"""Execute/replay an ordered tool batch and present committed observations.

Receives the complete ModelPhaseResult and shared AdvanceFrame; execution,
parallel-read scheduling, claims and receipts remain owned by existing services.
Only an AgentStep return permits normal step-end commits. A Task or RuntimeAdvance
stops immediately at control/approval/input boundaries. Lease, tool and context
errors propagate into the original AgentLoop exception boundary.
"""

from __future__ import annotations

from dataclasses import replace
from typing import cast

from patchloop.agent_loop.contracts import AdvanceFrame, ModelPhaseResult
from patchloop.agent_loop.lifecycle import RuntimeLifecycle
from patchloop.context import (
    ContextEngine,
)
from patchloop.context.service import ContextService
from patchloop.domain import (
    AgentStep,
    ErrorKind,
    Task,
)
from patchloop.execution.checkpointing import ExecutionStateWriter
from patchloop.execution.context_bridge import ExecutionContextBridge
from patchloop.execution.driver import RuntimeAdvance
from patchloop.execution.memory_runtime import RuntimeMemoryAdapter
from patchloop.execution.run_policies import (
    PolicyFacts,
    observe_result,
)
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.execution.scope import RuntimeExecutionScope
from patchloop.execution.session_inputs import SessionInputService
from patchloop.execution.tool_execution import ToolExecutionService
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import (
    ControlRequested,
    InputRevisionConflict,
)
from patchloop.providers.base import (
    ModelMessage,
)
from patchloop.providers.contracts import (
    ProviderError,
    ProviderErrorKind,
)
from patchloop.tools.gateway import ToolGateway


class ToolPhase:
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

    def execute(
        self, task: Task, frame: AdvanceFrame, model: ModelPhaseResult, *, engine: ContextEngine
    ) -> AgentStep | Task | RuntimeAdvance:
        progress = frame.progress
        step = model.prepared.step
        response = model.prepared.response
        assert response is not None
        assert progress.tool_specifications is not None
        effects = list(model.prepared.effects)
        step_index = step.index
        context_engine = engine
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
                progress.elapsed_seconds + self._scope.clock() - frame.started_monotonic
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
            controlled = self._lifecycle.apply_pending_control(task)
            if controlled is not None:
                return controlled
            pending_inputs = self._inputs.pending(
                task,
                step.consumed_input_sequence,
            )
            if pending_inputs:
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
            effect = effects[position] if position < len(effects) else None
            try:
                tool_receipt = tool_batch.get(position)
                result = tool_receipt.result
            except InputRevisionConflict:
                return self._lifecycle.supersede_response_for_inputs(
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
                        + (self._scope.clock() - frame.started_monotonic),
                    ),
                )
            except ControlRequested:
                controlled = self._lifecycle.apply_pending_control(task)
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
                observation = self._bridge.layered_tool_observation(task, result, observation)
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
                return self._lifecycle.fail(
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
                    return self._lifecycle.fail(task, outcome.error_kind, outcome.error or "")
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
            return self._lifecycle.fail(
                task,
                ErrorKind.BUDGET_EXCEEDED,
                f"replan budget exceeded ({task.budget.max_replans})",
            )

        return step
