"""Execute/replay an ordered tool batch and present committed observations.

Receives one complete model response. The scheduler delivers committed receipts
in call order. Control, approval and execution errors return to the owning loop.
"""

from __future__ import annotations

from typing import cast

from patchloop.agent_loop.contracts import (
    AdvanceFrame,
    ModelPhaseResult,
    PhaseFailure,
    ToolBatchInterrupted,
)
from patchloop.agent_loop.run_policies import (
    PolicyFacts,
    observe_result,
)
from patchloop.context import (
    ContextEngine,
)
from patchloop.context.bridge import ExecutionContextBridge
from patchloop.context.service import ContextService
from patchloop.domain import (
    AgentStep,
    ErrorKind,
    Task,
)
from patchloop.events import RuntimeEvents
from patchloop.execution.approvals import ApprovalConditionsChanged, ApprovalPending
from patchloop.execution.scope import RuntimeExecutionScope
from patchloop.execution.tool_execution import ToolExecutionService
from patchloop.memory.runtime import RuntimeMemoryAdapter
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import (
    ContractError,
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
from patchloop.sandbox import SandboxCleanupError
from patchloop.session.inputs import SessionInputService
from patchloop.tools.gateway import ToolGateway


class ToolPhase:
    def __init__(
        self,
        *,
        gateway: ToolGateway,
        store: SQLiteStore | None,
        context: ContextService,
        bridge: ExecutionContextBridge,
        inputs: SessionInputService,
        tools: ToolExecutionService,
        memory: RuntimeMemoryAdapter,
        scope: RuntimeExecutionScope,
        events: RuntimeEvents,
    ) -> None:
        self.gateway = gateway
        self.state_store = store
        self._context_service = context
        self._bridge = bridge
        self._inputs = inputs
        self._tools = tools
        self._memory = memory
        self._scope = scope
        self._emit = events

    def execute(
        self, task: Task, frame: AdvanceFrame, model: ModelPhaseResult, *, engine: ContextEngine
    ) -> AgentStep:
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
            check_read_batch()
            effect = effects[position] if position < len(effects) else None
            try:
                tool_receipt = tool_batch.get(position)
            except (
                ApprovalConditionsChanged,
                ApprovalPending,
                ContractError,
                ProviderError,
                SandboxCleanupError,
            ):
                raise
            except Exception as exc:
                raise ToolBatchInterrupted(f"Tool batch interrupted at {call.id}: {exc}") from exc
            result = tool_receipt.result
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
                task.execution.tool_contract_version == "recovery_v1"
                or not task.execution.legacy_limits_enforced
            ) and self._tools.observe_recovery_result(task, call, result, effect):
                raise PhaseFailure(
                    ErrorKind.NO_PROGRESS,
                    "a tool failure group reached the retry limit",
                )
            if (
                not result.success
                and result.recovery_source is None
                and not self._tools.is_recovery_observation(effect)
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
                    raise PhaseFailure(outcome.error_kind, outcome.error or "")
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
            raise PhaseFailure(
                ErrorKind.BUDGET_EXCEEDED,
                f"replan budget exceeded ({task.budget.max_replans})",
            )

        return step
