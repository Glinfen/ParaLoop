"""Synchronous public entry point for run/resume and detached accounting.

Owns the resource scope covering initialization/restoration and every driver
boundary, then returns the stopped Task. Assembly creates collaborators only;
lifecycle and loop own orchestration. Provider binding retains its distinct
preflight pause path; validation, lease and cleanup errors can propagate.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress

from patchloop.agent_loop.assembly import RuntimeAssembly
from patchloop.agent_loop.contracts import RunReady
from patchloop.context import (
    ContextEngine,
)
from patchloop.domain import (
    Task,
    TaskOutcome,
    TaskRuntimeCondition,
)
from patchloop.events import EventLogger
from patchloop.execution.model_call_contracts import ModelAccountingState
from patchloop.execution.model_calls import bind_or_validate_provider
from patchloop.execution.ownership import (
    ExecutionOwnershipManager,
)
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.providers.base import (
    ModelProvider,
    ProviderEventObserver,
)
from patchloop.providers.base import (
    ProviderGateway as ProviderGatewayPort,
)
from patchloop.providers.contracts import (
    ProviderBinding,
    ProviderError,
)
from patchloop.storage import TaskNotFoundError
from patchloop.tools.gateway import ToolGateway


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
        self._assembly = RuntimeAssembly(
            provider,
            gateway,
            event_logger,
            state_store,
            context_engine,
            ownership_manager,
            owner_id,
            provider_event_observer,
        )
        self.provider = provider
        self.gateway = gateway
        self.state_store = state_store
        self.context_engine = context_engine
        self.ownership_manager = ownership_manager
        self.owner_id = self._assembly.owner_id

    @property
    def provider_binding(self) -> ProviderBinding:
        return self._assembly.provider_binding

    @provider_binding.setter
    def provider_binding(self, binding: ProviderBinding) -> None:
        # Rebuilt services and entry validation must see the same binding.
        self._assembly.provider_binding = binding
        self._assembly.lifecycle.provider_binding = binding

    @property
    def event_logger(self) -> EventLogger | None:
        return self._assembly.events.logger

    @event_logger.setter
    def event_logger(self, logger: EventLogger | None) -> None:
        self._assembly.events.logger = logger

    @property
    def model_accounting(self) -> ModelAccountingState:
        """Detached ledger of the current model-call service."""
        return self._assembly.model_calls.snapshot()

    def _with_execution_ownership(self, task: Task, action: Callable[[Task], Task]) -> Task:
        if self.state_store is None:
            task = bind_or_validate_provider(task, self.provider_binding, None, None)
        self._assembly.scope.manager = self.ownership_manager
        with self._assembly.scope.execution(task) as prepared:
            self.ownership_manager = self._assembly.scope.manager
            try:
                if self.state_store is not None:
                    prepared = bind_or_validate_provider(
                        prepared,
                        self.provider_binding,
                        self.state_store,
                        self._assembly.scope.lease_guard(),
                    )
            except ProviderError as exc:
                result = self._assembly.lifecycle.pause_for_provider_error(prepared, exc)
            else:
                result = action(prepared)
        if self.state_store is not None and result.outcome is TaskOutcome.ACTIVE:
            released = self.state_store.get_task(result.id)
            if released.version != result.version:
                return released
        return result

    def run(self, task: Task) -> Task:
        def initialize(owned_task: Task) -> Task:
            return self._drive(self._assembly.lifecycle.initialize(owned_task))

        return self._with_execution_ownership(task, initialize)

    def resume(
        self,
        task: Task,
        checkpoint: RuntimeCheckpoint,
        *,
        retry_provider_request_id: str | None = None,
    ) -> Task:
        if checkpoint.task_id != task.id:
            raise ValueError("checkpoint does not belong to task")

        if retry_provider_request_id is not None:
            current = self.state_store.get_task(task.id) if self.state_store else task
            if current.runtime_condition not in {
                TaskRuntimeCondition.PAUSED,
                TaskRuntimeCondition.RUNNING,
                TaskRuntimeCondition.IDLE,
            }:
                raise ValueError("explicit retry requires a paused checkpoint or interrupted owner")

        def restore(owned_task: Task) -> Task:
            state = checkpoint
            if self.state_store is not None:
                # Direct callers can import a checkpoint before the first local save.
                with suppress(TaskNotFoundError):
                    loader = getattr(self.state_store, "resume_checkpoint", None)
                    durable = (
                        self.state_store.get_checkpoint(owned_task.id)
                        if loader is None
                        else loader(owned_task.id, lease_guard=self._assembly.scope.lease_guard())
                    )
                    if (
                        self._assembly.scope.claimed_task_version != task.version
                        or durable.updated_at != checkpoint.updated_at
                        # Older writers could admit an inbox item without changing the timestamp.
                        or durable.messages != checkpoint.messages
                        or durable.consumed_input_sequence > checkpoint.consumed_input_sequence
                        or durable.next_step_index > checkpoint.next_step_index
                    ):
                        state = durable
            return self._drive(
                self._assembly.lifecycle.restore(
                    owned_task,
                    state,
                    retry_provider_request_id=retry_provider_request_id,
                )
            )

        return self._with_execution_ownership(task, restore)

    def _drive(self, ready: RunReady | Task) -> Task:
        if isinstance(ready, Task):
            return ready
        loop = self._assembly.create_loop(engine=self.context_engine)
        return loop.run_until_yield(ready).task
