"""Wire owned execution services and rebuild the two entry-scoped services.

Named factories return the current ContextService and ModelCallService; binding
connects the existing Bridge, Writer, inputs and memory without advancing tasks.
create_loop runs only after initialize/restore succeeds and supplies explicit
dependencies to each phase. This assembly is never passed as a service locator.
Construction/configuration errors propagate to the caller.
"""

from __future__ import annotations

import os
from time import monotonic
from uuid import uuid4

from patchloop.agent_loop.lifecycle import RuntimeLifecycle
from patchloop.agent_loop.loop import AgentLoop
from patchloop.agent_loop.model_phase import ModelPhase
from patchloop.agent_loop.run_policies import (
    RunPolicyState,
)
from patchloop.agent_loop.tool_phase import ToolPhase
from patchloop.context import (
    ContextEngine,
)
from patchloop.context.bridge import ExecutionContextBridge
from patchloop.context.service import ContextService
from patchloop.domain import (
    Task,
)
from patchloop.events import EventLogger, RuntimeEvents
from patchloop.execution.model_call_contracts import ModelCallPolicy
from patchloop.execution.model_calls import (
    ModelCallService,
    adapt_provider,
    binding_for_provider,
    display_name_for_provider,
)
from patchloop.execution.ownership import (
    ExecutionOwnershipManager,
)
from patchloop.execution.scope import RuntimeExecutionScope
from patchloop.execution.tool_execution import ToolExecutionService
from patchloop.memory.context_adapter import ContextMemoryAdapter
from patchloop.memory.runtime import RuntimeMemoryAdapter
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.providers.base import (
    ModelProvider,
    ProviderEventObserver,
)
from patchloop.providers.base import (
    ProviderGateway as ProviderGatewayPort,
)
from patchloop.session.inputs import SessionInputService
from patchloop.session.writer import ContextCommitAdapter, SessionWriter
from patchloop.tools.gateway import ToolGateway


class RuntimeAssembly:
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
        self.provider_gateway = adapt_provider(provider)
        self.provider_binding = binding_for_provider(provider, self.provider_gateway)
        self.provider_name = display_name_for_provider(provider)
        self.provider_event_observer = provider_event_observer
        self.gateway = gateway
        self.state_store = state_store
        self.gateway.context.state_store = state_store
        if state_store is not None:
            self.gateway.policy.rule_loader = state_store.list_policy_rules
        self.owner_id = owner_id or f"process-{os.getpid()}-{uuid4().hex}"
        self.scope = RuntimeExecutionScope(
            gateway,
            state_store,
            manager=ownership_manager,
            owner_id=self.owner_id,
            clock=lambda: monotonic(),
        )
        self.writer = SessionWriter(state_store, self.scope)
        self.policy = RunPolicyState()
        self.context_service = self.new_context_service()
        self.model_calls = self.new_model_calls()
        self.events = RuntimeEvents(event_logger)
        self.memory = RuntimeMemoryAdapter(
            store=None if state_store is None else state_store.memory,
            lease_guard=self.scope.lease_guard,
            events=self.events,
        )
        self.tools = ToolExecutionService(
            gateway,
            state_store,
            lease=self.scope,
            memory=self.memory,
            events=self.events,
            writer=self.writer,
        )
        if state_store is not None:
            self.gateway.claim_validator = self.tools.validate_claimed_call
        self.bridge = ExecutionContextBridge(
            self.context_service, gateway, state_store, engine=context_engine, events=self.events
        )
        self.writer.accepted = self.bridge
        self.inputs = SessionInputService(
            state_store,
            lease=self.scope,
            events=self.events,
            append_messages=self.bridge.append_messages,
            checkpoints=self.writer,
            account_interrupted=self.account_interrupted,
        )

        self.lifecycle = RuntimeLifecycle(
            gateway=gateway,
            store=state_store,
            binding=self.provider_binding,
            provider_name=self.provider_name,
            scope=self.scope,
            policy=self.policy,
            context=self.context_service,
            calls=self.model_calls,
            events=self.events,
            memory=self.memory,
            tools=self.tools,
            writer=self.writer,
            bridge=self.bridge,
            inputs=self.inputs,
            new_context_service=lambda: self.new_context_service(),
            new_model_calls=lambda acknowledged: self.new_model_calls(acknowledged),
            model_call_policy=self.model_call_policy,
        )

    def account_interrupted(self, state: RuntimeCheckpoint, request_id: str) -> RuntimeCheckpoint:
        self.model_calls.account_interrupted_request(request_id)
        return self.writer.account_response(
            state, self.model_calls.snapshot(), state.elapsed_seconds
        )

    def new_context_service(self) -> ContextService:
        self.context_service = ContextService(
            binding=self.provider_binding,
            provider_name=self.provider_name,
            history=self.state_store,
            notes=self.state_store,
            clock=self.scope.clock,
        )

        return self.context_service

    def bind_context_preparation(
        self, task: Task, state: RuntimeCheckpoint
    ) -> ContextCommitAdapter:
        return self.bridge.bind_preparation(
            task,
            state,
            calls=self.model_calls,
            policy=self.model_call_policy(task),
            inputs=self.inputs,
            writer=self.writer,
            memory=self.new_context_memory(task),
            memory_snapshot=self.memory.snapshot,
            recovery_snapshot=self.tools.snapshot,
            exploration=self.policy.snapshot,
            lease=self.scope,
        )

    def new_context_memory(self, task: Task) -> ContextMemoryAdapter:
        tool_context = self.gateway.context
        return self.memory.context_memory(
            task,
            plan=lambda: tool_context.plan,
            changed_paths=tool_context.changes.changed_paths,
        )

    def new_model_calls(
        self, acknowledged_unknown_attempt_ids: frozenset[str] = frozenset()
    ) -> ModelCallService:
        self.model_calls = ModelCallService(
            self.provider_gateway,
            self.provider_binding,
            store=self.state_store,
            request_writer=self.writer,
            provider_name=self.provider_name,
            lease_guard=self.scope.lease_guard,
            assert_ownership=self.scope.assert_owned,
            control=self.scope.provider_control,
            observer=self.provider_event_observer,
            clock=self.scope.clock,
            acknowledged_unknown_attempt_ids=acknowledged_unknown_attempt_ids,
        )

        return self.model_calls

    def model_call_policy(self, task: Task) -> ModelCallPolicy:
        return ModelCallPolicy(
            task_id=task.id,
            budget=task.budget.model_copy(deep=True),
            task_binding=task.execution.provider,
            prompt_cache_layout=task.execution.prompt_cache_layout.value,
            append_only_optimization=task.execution.append_only_optimization,
            context_budget_policy=task.execution.context_budget_policy,
            compression_policy=task.execution.compression_policy,
            harness_compaction_max_output_tokens=task.execution.harness_compaction_max_output_tokens,
            exploration_policy=task.execution.exploration_policy,
            deadline_monotonic=self.scope.deadline_monotonic,
            finalization_pending=bool(self.policy.finalization_pending),
        )

    def create_loop(self, *, engine: ContextEngine | None) -> AgentLoop:
        model = ModelPhase(
            gateway=self.gateway,
            store=self.state_store,
            context=self.context_service,
            bridge=self.bridge,
            writer=self.writer,
            inputs=self.inputs,
            tools=self.tools,
            memory=self.memory,
            scope=self.scope,
            events=self.events,
            lifecycle=self.lifecycle,
            binding=self.provider_binding,
            calls=self.model_calls,
            policy=self.policy,
            model_call_policy=self.model_call_policy,
            bind_context_preparation=self.bind_context_preparation,
        )
        tool = ToolPhase(
            gateway=self.gateway,
            store=self.state_store,
            context=self.context_service,
            bridge=self.bridge,
            inputs=self.inputs,
            tools=self.tools,
            memory=self.memory,
            scope=self.scope,
            events=self.events,
        )
        return AgentLoop(
            gateway=self.gateway,
            store=self.state_store,
            context=self.context_service,
            bridge=self.bridge,
            writer=self.writer,
            inputs=self.inputs,
            tools=self.tools,
            memory=self.memory,
            scope=self.scope,
            events=self.events,
            lifecycle=self.lifecycle,
            calls=self.model_calls,
            policy=self.policy,
            model=model,
            tool=tool,
            engine=engine,
            bind_context_preparation=self.bind_context_preparation,
        )
