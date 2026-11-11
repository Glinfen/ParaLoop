"""Provider adaptation and task bootstrap checks.

These entries read provider capabilities and task configuration; binding writes
use the existing guarded task update. ProviderError propagates for Runtime to
map to pause. No execution loop, retry, or task outcome is owned here.
"""

from __future__ import annotations

from typing import Protocol, cast

from patchloop.domain import (
    CAPABILITY_DEFAULTS,
    AgentStep,
    Task,
    utc_now,
)
from patchloop.execution.model_calls import ModelCallService
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import (
    LeaseGuard,
    ProviderRequestStatus,
)
from patchloop.providers.base import (
    ModelMessage,
    ModelProvider,
)
from patchloop.providers.base import (
    ProviderGateway as ProviderGatewayPort,
)
from patchloop.providers.context_budget import window_budget
from patchloop.providers.contracts import (
    ChatDialect,
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorKind,
    ProviderGeneration,
    ProviderProtocol,
    ProviderTransportConfig,
    validate_context_window,
)
from patchloop.providers.gateway import LegacyProviderAdapter
from patchloop.tools.gateway import ToolGateway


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


class ProviderBindingStore(Protocol):
    def update_task(
        self, task: Task, *, expected_version: int, lease_guard: LeaseGuard | None = None
    ) -> Task: ...


def adapt_provider(
    provider: ModelProvider | ProviderGatewayPort,
) -> ProviderGatewayPort:
    nested = getattr(provider, "gateway", None)
    if callable(getattr(nested, "complete_request", None)):
        return cast(ProviderGatewayPort, nested)
    if callable(getattr(provider, "complete_request", None)):
        return cast(ProviderGatewayPort, provider)
    return LegacyProviderAdapter(
        cast(ModelProvider, provider),
        validate_tool_names=False,
        check_control_after_complete=False,
    )


def binding_for_provider(
    provider: ModelProvider | ProviderGatewayPort,
    gateway: ProviderGatewayPort,
) -> ProviderBinding:
    for candidate in (gateway, provider):
        binding = getattr(candidate, "binding", None)
        if isinstance(binding, ProviderBinding):
            return binding
    return ProviderBinding(
        profile_id="legacy",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        dialect=ChatDialect.STANDARD,
        model="legacy",
        base_url="https://legacy-provider.invalid",
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(
            tools=True,
            multiple_tool_calls=True,
            streaming=False,
            context_window_tokens=1_000_000,
            max_output_tokens=100_000,
            usage_supported=True,
            cache_usage_supported=True,
        ),
        generation=ProviderGeneration(max_output_tokens=100_000),
        transport=ProviderTransportConfig(streaming=False, max_retries=0),
    )


def display_name_for_provider(provider: object) -> str:
    name = getattr(provider, "name", None)
    return name if isinstance(name, str) and name else "provider-gateway"


def bind_or_validate_provider(
    task: Task,
    binding: ProviderBinding,
    store: ProviderBindingStore | None,
    lease_guard: LeaseGuard | None,
) -> Task:
    current = task.execution.provider
    if current is not None:
        if current.fingerprint != binding.fingerprint:
            raise ProviderError(
                ProviderErrorKind.CONFIGURATION,
                "runtime provider does not match the task provider binding",
            )
        if (
            current.profile_id != "legacy"
            and current.pricing is None
            and task.budget.max_cost_usd is not None
        ):
            raise ProviderError(
                ProviderErrorKind.PRICING_REQUIRED,
                "provider pricing is required when a task has a dollar budget",
            )
        return task
    if (
        binding.profile_id != "legacy"
        and binding.pricing is None
        and task.budget.max_cost_usd is not None
    ):
        raise ProviderError(
            ProviderErrorKind.PRICING_REQUIRED,
            "provider pricing is required when a task has a dollar budget",
        )
    bound = task.model_copy(
        update={"execution": task.execution.model_copy(update={"provider": binding})}
    )
    if store is None:
        return bound
    updated = store.update_task(
        bound,
        expected_version=task.version,
        lease_guard=lease_guard,
    )
    return updated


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
        usage_known = bool(attempts) and all(
            attempt.request_sent is False
            or (
                attempt.usage is not None
                and attempt.usage.input_tokens_reported is True
                and attempt.usage.output_tokens_reported is True
                and attempt.usage.usage_consistent
                and attempt.usage.cost_status != "unknown"
            )
            for attempt in attempts
        )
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
