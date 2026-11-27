"""Model-view preparation facade; execution facts arrive as detached inputs."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Generator
from dataclasses import asdict
from time import monotonic
from typing import Any

from patchloop.context import tiered
from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.harness_workflow import HarnessWorkflow
from patchloop.context.history import history_id
from patchloop.context.layered_workflow import LayeredWorkflow
from patchloop.context.models import (
    ContextCompactionIntent,
    ContextPublicationSnapshot,
    ContextWindow,
)
from patchloop.context.observation import layered_observation, recovery_observation
from patchloop.context.presentation import timestamp_label
from patchloop.context.prompts import layered_system_prompt, system_prompt
from patchloop.context.runtime_contracts import (
    ContextCommitPort,
    ContextFactsPort,
    ContextHistoryPort,
    ContextInputBoundary,
    ContextMemoryPort,
    ContextNotesPort,
    ContextPreparationState,
    ContextRuntimeSnapshot,
    ContextTurnInput,
    PreparedContext,
    ToolPresentationInput,
    ToolPresentationResult,
)
from patchloop.context.tiered_workflow import TieredWorkflow
from patchloop.context.tool_batch import bound_tool_batch
from patchloop.domain import PromptCacheLayout, ToolCall, ToolResult
from patchloop.execution.model_call_contracts import (
    ModelAccountingState,
    ModelCallEvents,
    ModelCallPolicy,
    ModelCallPort,
    RequestAdmissionPolicy,
)
from patchloop.memory.retrieval import LayeredMemoryContext
from patchloop.persistence_contracts import CheckpointSchemaError, LeaseGuard
from patchloop.prompt_cache.coordinator import (
    AppendOnlyOptimizationPolicy,
    AppendOnlyPromptState,
    PromptCacheCheckpointFields,
    PromptCacheCoordinator,
    PromptCachePreparedRequest,
    PromptCacheResponseObservation,
)
from patchloop.prompt_cache.publication import MemoryPublicationSnapshot
from patchloop.prompt_cache.usage import CacheUsageReportFields
from patchloop.providers.base import (
    ModelMessage,
    ModelResponse,
    ModelUsage,
    ProviderRequest,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.context_budget import (
    ContextAdmission,
    WindowBudgetSnapshot,
    admit_context,
    context_safety_units,
    window_budget,
)
from patchloop.providers.contracts import ProviderBinding


class ContextService(HarnessWorkflow, LayeredWorkflow, TieredWorkflow):
    _diagnostic_presented_call_ids: set[str]
    _max_context_tokens_used: int

    def _require_cache(self) -> PromptCacheCoordinator:
        if self._prompt_cache is None:
            raise RuntimeError("prompt-cache coordinator was not initialized")
        return self._prompt_cache

    @property
    def initialized(self) -> bool:
        return self._prompt_cache is not None

    @property
    def layout(self) -> PromptCacheLayout:
        return self._require_cache().layout

    @property
    def epoch_generation(self) -> int:
        return self._provider_epoch_generation(self._require_cache())

    @property
    def frozen_tools(self) -> list[ToolSpec]:
        return [tool.model_copy(deep=True) for tool in self._require_cache().frozen_tools]

    @property
    def prefix_message_count(self) -> int:
        return self._require_cache().prefix_message_count

    @property
    def optimization_policy(self) -> AppendOnlyOptimizationPolicy | None:
        # Frozen strategy data, used by deterministic preparation diagnostics.
        return self._require_cache().optimization_policy

    @property
    def append_only_state(self) -> AppendOnlyPromptState | None:
        state = self._require_cache().append_only_state
        return None if state is None else state.model_copy(deep=True)

    @property
    def publication_snapshot(self) -> MemoryPublicationSnapshot | None:
        state = self._require_cache().publication_snapshot
        return None if state is None else state.model_copy(deep=True)

    @property
    def publication_messages(self) -> list[ModelMessage]:
        return [m.model_copy(deep=True) for m in self._require_cache().publication_messages]

    @property
    def pending_compaction(self) -> ContextCompactionIntent | None:
        value = self._pending_context_compaction
        return None if value is None else value.model_copy(deep=True)

    @property
    def counters(self) -> dict[str, int]:
        return {
            "diagnostic_presentation_tokens": self._diagnostic_presentation_tokens,
            "context_windows": self._context_windows,
            "context_compactions": self._context_compactions,
            "context_reductions": self._context_reductions,
            "max_context_tokens_used": self._max_context_tokens_used,
            "truncated_tool_outputs": self._truncated_tool_outputs,
        }

    def clear_pending_compaction(self) -> None:
        self._pending_context_compaction = None

    def restore(
        self,
        task: ContextTurnInput,
        snapshot: ContextRuntimeSnapshot,
        fallback_tools: list[ToolSpec],
    ) -> None:
        snapshot = snapshot.model_copy(deep=True)
        self._prompt_cache = self.restore_coordinator(task, snapshot, fallback_tools)
        self.accept_messages(snapshot.messages)
        self._context_publication = snapshot.context_publication_state
        self._pending_context_compaction = snapshot.pending_context_compaction
        self._last_tiered_compaction = snapshot.last_tiered_compaction
        self._last_harness_compaction = snapshot.last_harness_compaction
        self._notes_need_recheck = True
        self._notes_checked_result_count = 0
        self._last_context_reduction = snapshot.last_context_reduction
        self._diagnostic_presented_call_ids = set(snapshot.diagnostic_presented_call_ids)
        for name in self.counters:
            setattr(self, "_" + name, getattr(snapshot, name))

    def observe_window(self, window: ContextWindow) -> None:
        self._context_windows += 1
        self._context_compactions += int(bool(window.debug.dropped_steps))
        self._max_context_tokens_used = max(
            self._max_context_tokens_used,
            window.debug.estimated_tokens,
        )

    def observe_truncation(self, truncated: bool) -> None:
        self._truncated_tool_outputs += int(truncated)

    def observe_diagnostic(self, call_id: str, tokens: int) -> None:
        if call_id not in self._diagnostic_presented_call_ids:
            self._diagnostic_presentation_tokens += tokens
            self._diagnostic_presented_call_ids.add(call_id)

    def checkpoint_fields(self) -> PromptCacheCheckpointFields:
        return self._require_cache().checkpoint_fields()

    def report_fields(self) -> CacheUsageReportFields:
        return self._require_cache().report_fields()

    def observe_response(
        self,
        prepared: PromptCachePreparedRequest,
        usage: ModelUsage,
        *,
        account_usage: bool,
    ) -> PromptCacheResponseObservation:
        return self._require_cache().observe_response(prepared, usage, account_usage=account_usage)

    def compress_epoch(
        self,
        task: ContextTurnInput,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        step_index: int,
        *,
        input_revision: int,
    ) -> list[ModelMessage]:
        return self._compress_epoch(
            task,
            self._require_cache(),
            messages,
            specifications,
            step_index,
            input_revision=input_revision,
        )

    def __init__(
        self,
        *,
        binding: ProviderBinding,
        provider_name: str,
        history: ContextHistoryPort | None,
        notes: ContextNotesPort | None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.provider_binding = binding
        self._provider_name = provider_name
        self._history = history
        self._notes = notes
        self._notes_need_recheck = True
        self._notes_checked_result_count = 0
        self._clock = clock
        self._prompt_cache: PromptCacheCoordinator | None = None
        self._messages: list[ModelMessage] = []
        self._diagnostic_presentation_tokens = 0
        self._diagnostic_presented_call_ids = set()
        self._context_publication: ContextPublicationSnapshot | None = None
        self._pending_context_compaction: ContextCompactionIntent | None = None
        self._last_tiered_compaction: ContextCompactionIntent | None = None
        self._last_harness_compaction: ContextCompactionIntent | None = None
        self._last_context_reduction: ContextCompactionIntent | None = None
        self._context_windows = 0
        self._context_compactions = 0
        self._context_reductions = 0
        self._max_context_tokens_used = 0
        self._truncated_tool_outputs = 0
        self._elapsed_seconds = 0.0

    def bind_preparation(
        self,
        *,
        calls: ModelCallPort,
        policy: ModelCallPolicy,
        commits: ContextCommitPort,
        facts: ContextFactsPort,
        memory: ContextMemoryPort,
        events: ModelCallEvents,
        check_budget: Callable[[], str | None],
        lease_guard: Callable[[], LeaseGuard | None],
    ) -> None:
        self._model_calls = calls
        self._policy = policy
        self._commits = commits
        self._facts = facts
        self._memory = memory
        self._events = events
        self._check_budget = check_budget
        self._lease_guard = lease_guard

    def prepare(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        *,
        replay: bool,
    ) -> Generator[ContextInputBoundary, ContextPreparationState, PreparedContext]:
        messages = [message.model_copy(deep=True) for message in messages]
        specifications = [tool.model_copy(deep=True) for tool in specifications]
        self._elapsed_seconds = state.elapsed_seconds
        self._preparation_task = task
        updated, window = yield from self._prepare_append_only_window(
            task,
            state,
            messages,
            specifications,
            engine,
            replay=replay,
        )
        return PreparedContext(updated, window)

    def _candidate(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        *,
        elapsed_seconds: float,
        tool_specifications: list[ToolSpec],
    ) -> ContextPreparationState:
        return ContextPreparationState.from_checkpoint_fields(
            {
                **state.model_dump(),
                **self.snapshot(task, messages, tool_specifications).checkpoint_fields(),
                "elapsed_seconds": elapsed_seconds,
            }
        )

    def _persist_checkpoint(self, candidate: ContextRuntimeSnapshot) -> None:
        elapsed = (
            candidate.elapsed_seconds
            if isinstance(candidate, ContextPreparationState)
            else self._elapsed_seconds
        )
        snapshot = ContextRuntimeSnapshot.from_checkpoint_fields(candidate.model_dump())
        try:
            committed = self._commits.save_context(snapshot, elapsed_seconds=elapsed)
        except BaseException:
            if self._preparation_task.execution.compression_policy == "harness_v1":
                # The save may have failed before OR after SQLite committed.
                saved = self._commits.load_context()
                self.restore(self._preparation_task, saved, saved.tool_specifications or [])
            raise
        self._elapsed_seconds = elapsed
        self.accept_messages(committed.messages)

    def accept_messages(self, messages: list[ModelMessage]) -> None:
        self._messages = [message.model_copy(deep=True) for message in messages]

    @property
    def model_accounting(self) -> ModelAccountingState:
        return self._model_calls.snapshot()

    def _request_model(self, task: ContextTurnInput, request: ProviderRequest) -> ModelResponse:
        admission = (
            None
            if self._model_calls.request_exists(request.request_id)
            else (
                self.admission_policy(
                    task, request, self.provider_binding, self._pending_context_compaction
                )
            )
        )
        return self._model_calls.execute(self._policy, request, admission, emit=self._events)

    def _commit_provider_response(self, request_id: str, response: ModelResponse) -> ModelResponse:
        return self._model_calls.commit_response(request_id, response)

    def _provider_request_exists(self, request_id: str) -> bool:
        return self._model_calls.request_exists(request_id)

    def _provider_request_id(
        self,
        task: ContextTurnInput,
        *,
        purpose: ProviderRequestPurpose,
        step_index: int,
        epoch_generation: int,
        input_revision: int,
    ) -> str:
        return self._model_calls.request_id(
            task.id,
            purpose=purpose,
            step_index=step_index,
            epoch_generation=epoch_generation,
            input_revision=input_revision,
        )

    @staticmethod
    def _provider_epoch_generation(cache: PromptCacheCoordinator) -> int:
        epoch = cache.checkpoint_fields()["cache_epoch_state"]
        return 0 if epoch is None else epoch.generation

    def _admit_request(self, task: ContextTurnInput, request: ProviderRequest) -> ContextAdmission:
        return self.admit_request(
            task, request, self.provider_binding, self._pending_context_compaction
        )

    def _ordinary_output_limit(self, task: ContextTurnInput) -> int | None:
        return self._model_calls.ordinary_output_limit(self._policy)

    def _soft_pressure(
        self, task: ContextTurnInput, messages: list[ModelMessage], specifications: list[ToolSpec]
    ) -> dict[str, Any]:
        from patchloop.providers.context_budget import (
            input_schema_fingerprint,
            soft_context_pressure,
        )

        cache = self._require_cache()
        prefix = cache.append_only_state
        request = ProviderRequest(
            request_id="pressure",
            task_id=task.id,
            step_index=task.step_index,
            purpose=ProviderRequestPurpose.AGENT_STEP,
            epoch_generation=self.epoch_generation,
            messages=tuple(messages),
            tools=tuple(specifications),
            max_output_tokens=self._ordinary_output_limit(task),
        )
        anchor = None
        if (
            prefix is not None
            and prefix.last_submitted_request_id is not None
            and prefix.last_submitted_epoch_generation == prefix.epoch_generation
            and specifications == self.frozen_tools
            and self._model_calls.request_exists(prefix.last_submitted_request_id)
        ):
            receipt = self._model_calls.get_request(prefix.last_submitted_request_id)
            usage = receipt.response.usage if receipt.response is not None else None
            if (
                receipt.task_id == task.id
                and receipt.purpose is ProviderRequestPurpose.AGENT_STEP
                and receipt.binding_fingerprint == self.provider_binding.fingerprint
                and usage is not None
                and usage.input_tokens_reported is True
                and usage.input_tokens > 0
                and usage.usage_consistent
            ):
                anchor = {
                    "request_id": receipt.request_id,
                    "task_id": task.id,
                    "epoch": receipt.epoch_generation,
                    "binding_fingerprint": receipt.binding_fingerprint,
                    "schema_fingerprint": input_schema_fingerprint(request),
                    "prefix_fingerprints": prefix.last_submitted_message_fingerprints,
                    "message_count": prefix.last_submitted_message_count,
                    "reported_input": usage.input_tokens,
                }
        return soft_context_pressure(request, anchor=anchor)

    def _final_output_reserve(self, task: ContextTurnInput) -> int:
        return self._model_calls.final_output_reserve(self._policy)

    def _model_budget_error(self, task: ContextTurnInput) -> str | None:
        return self._check_budget()

    def _emit(self, name: str, task: ContextTurnInput, data: dict[str, object]) -> None:
        self._events(name, data)

    def admit_request(
        self,
        task: ContextTurnInput,
        request: ProviderRequest,
        binding: ProviderBinding,
        pending: ContextCompactionIntent | None,
    ) -> ContextAdmission:
        policy = self.admission_policy(task, request, binding, pending)
        return admit_context(request, binding, **asdict(policy))

    def present_recovery(self, source: ToolPresentationInput) -> ToolPresentationResult:
        return recovery_observation(source)

    def present_layered(
        self,
        source: ToolPresentationInput,
        compacted: str,
    ) -> ToolPresentationResult:
        return layered_observation(source, compacted)

    def window_budget(
        self,
        task: ContextTurnInput,
        binding: ProviderBinding,
        pending: ContextCompactionIntent | None,
    ) -> WindowBudgetSnapshot | None:
        if task.execution.context_budget_policy != "separated_v2":
            return None
        if pending is not None and pending.tiered_state is not None:
            frozen = pending.tiered_state.window_budget
            if frozen is None:
                raise ValueError(
                    "context_budget_configuration_invalid: legacy intent cannot switch policy"
                )
            return frozen
        return window_budget(
            task.budget.max_context_tokens, binding, task.execution.tiered_compaction
        )

    def admission_policy(
        self,
        task: ContextTurnInput,
        request: ProviderRequest,
        binding: ProviderBinding,
        pending: ContextCompactionIntent | None,
    ) -> RequestAdmissionPolicy:
        if task.execution.compression_policy == "harness_v1":
            from patchloop.context.harness_compaction import compute_harness_budget

            harness_budget = (
                pending.harness_state.budget
                if pending is not None and pending.harness_state is not None
                else compute_harness_budget(
                    task.budget,
                    binding,
                    request.max_output_tokens or binding.generation.max_output_tokens,
                    task.execution.harness_summary_mid_units,
                    policy=task.execution.context_budget_policy,
                    tiers=task.execution.harness_summary_tiers_units,
                )
            )
            return RequestAdmissionPolicy(
                task_input_limit=harness_budget.input_limit
                if request.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION
                else harness_budget.ordinary_limit,
                single_window_limit=(
                    None
                    if harness_budget.policy == "harness_window_v2"
                    else harness_budget.single_window_limit
                ),
                safety_units=harness_budget.safety_units,
            )
        budget = self.window_budget(task, binding, pending)
        if budget is not None:
            if task.execution.context_retention_policy == "uncompressed_v1":
                if request.purpose is not ProviderRequestPurpose.AGENT_STEP:
                    raise ContextBudgetError("uncompressed_v1 forbids compression requests")
                return RequestAdmissionPolicy(
                    request_input_limit=budget.M - budget.G - budget.S,
                    safety_units=budget.S,
                )
            return RequestAdmissionPolicy(
                request_input_limit=budget.W
                if request.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION
                else budget.B,
                safety_units=budget.S,
            )
        return RequestAdmissionPolicy(
            task_input_limit=task.budget.single_window_tokens
            if request.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION
            else task.budget.max_context_tokens
            if task.execution.append_only_optimization == "layered_v1"
            else None,
            single_window_limit=task.budget.single_window_tokens,
            safety_units=context_safety_units(binding)
            if task.execution.append_only_optimization == "layered_v1"
            else 0,
        )

    @staticmethod
    def context_identity(task: ContextTurnInput, specifications: list[ToolSpec]) -> str:
        payload = {
            "protocol": "PATCHLOOP_CONTEXT_V1",
            "optimization": task.execution.append_only_optimization,
            "features": None
            if task.execution.context_features is None
            else (task.execution.context_features.model_dump(mode="json")),
            "tools": [item.model_dump(mode="json") for item in specifications],
            "state_cap": 512,
            "stale_ratio": 0.20,
        }
        payload.update(task.execution.enabled_capabilities)
        if not task.execution.legacy_limits_enforced:
            payload["tool_recovery_policy"] = task.execution.tool_recovery_policy
        if task.execution.tool_contract_version != "legacy_v1":
            payload["tool_contract_version"] = task.execution.tool_contract_version
        if task.execution.task_notes_policy != "legacy_v1":
            payload["task_notes_policy"] = task.execution.task_notes_policy
        if task.execution.todo_policy != "legacy_v1":
            payload["todo_policy"] = task.execution.todo_policy
        if task.execution.repair_scope_policy != "off":
            payload["repair_scope_policy"] = task.execution.repair_scope_policy
        if (
            not task.execution.legacy_limits_enforced
            or task.execution.todo_policy != "legacy_v1"
            or task.execution.task_notes_policy != "legacy_v1"
            or task.execution.repair_scope_policy != "off"
            or task.execution.code_understanding_profile != "legacy_v1"
        ):
            payload["layered_prompt_hash"] = hashlib.sha256(
                layered_system_prompt(
                    task.execution.todo_policy,
                    task.execution.task_notes_policy,
                    task.execution.repair_scope_policy,
                    task.execution.tool_recovery_policy,
                    task.execution.code_understanding_profile,
                ).encode()
            ).hexdigest()
        if task.execution.context_retention_policy != "managed_v1":
            payload["context_retention_policy"] = task.execution.context_retention_policy
        if task.execution.python_navigation != "disabled":
            payload["python_navigation"] = task.execution.python_navigation
        if task.execution.code_understanding_profile != "legacy_v1":
            payload["code_understanding_profile"] = task.execution.code_understanding_profile
        if not task.execution.python_code_intelligence:
            payload["python_code_intelligence"] = False
        if task.execution.multilingual_code_index:
            payload["multilingual_code_index"] = True
        if task.execution.retrieval_profile != "legacy_v1":
            payload["retrieval_profile"] = task.execution.retrieval_profile
        if task.execution.exploration_policy != "legacy_v1":
            payload["exploration_policy"] = task.execution.exploration_policy
            payload["max_logical_tool_calls"] = task.budget.max_logical_tool_calls
        if task.execution.context_budget_policy == "separated_v2":
            payload["context_budget_policy"] = "separated_v2"
            assert task.execution.provider is not None
            payload["window_budget"] = window_budget(
                task.budget.max_context_tokens,
                task.execution.provider,
                task.execution.tiered_compaction,
            ).model_dump(mode="json")
        if task.execution.tiered_compaction is not None:
            payload["compression_policy"] = task.execution.compression_policy
            payload["tiered_compaction"] = task.execution.tiered_compaction.model_dump(mode="json")
            payload["tiered_template_hash"] = tiered.template_hash(task.execution.tiered_compaction)
        if task.execution.compression_policy == "harness_v1":
            from patchloop.context.harness_compaction import template_hash

            payload["compression_policy"] = "harness_v1"
            payload["harness_mid"] = task.execution.harness_summary_mid_units
            payload["harness_template_hash"] = template_hash(
                task.execution.harness_summary_mid_units
            )
            payload["budget"] = task.budget.model_dump(mode="json")
            payload["provider"] = (
                None
                if task.execution.provider is None
                else task.execution.provider.model_dump(mode="json")
            )
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()

    def normalize_incoming(
        self,
        task: ContextTurnInput,
        incoming: list[ModelMessage],
        engine: ContextEngine | None = None,
    ) -> list[ModelMessage]:
        if task.execution.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY:
            engine = engine or ContextEngine(
                max_tokens=task.budget.max_context_tokens,
                max_tool_output_chars=task.budget.max_tool_output_chars,
                recent_steps=task.budget.context_recent_steps,
            )
            incoming = engine.normalize_new_messages(incoming)
        return incoming

    def restore_coordinator(
        self,
        task: ContextTurnInput,
        checkpoint: ContextRuntimeSnapshot,
        fallback_tools: list[ToolSpec],
    ) -> PromptCacheCoordinator:
        """Rebuild the coordinator from checkpoint fields without guessing layouts."""

        if (
            task.execution.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY
            and checkpoint.append_only_state is not None
            and checkpoint.append_only_state.optimization_version
            != task.execution.append_only_optimization
        ):
            raise CheckpointSchemaError(
                "append_only optimization version conflicts with the task configuration"
            )
        try:
            return PromptCacheCoordinator.from_legacy_state(
                layout=task.execution.prompt_cache_layout,
                cache_epoch_id=(
                    checkpoint.cache_epoch_state.epoch_id
                    if checkpoint.cache_epoch_state is not None
                    else task.execution.cache_epoch
                ),
                prefix_message_count=checkpoint.prompt_prefix_message_count,
                frozen_tools=(
                    checkpoint.tool_specifications
                    if checkpoint.tool_specifications is not None
                    else fallback_tools
                ),
                messages=checkpoint.messages,
                cache_epoch_state=checkpoint.cache_epoch_state,
                memory_publication_state=checkpoint.memory_publication_state,
                append_only_state=checkpoint.append_only_state,
                cache_diagnostics=checkpoint.cache_diagnostics,
                cache_hit_tokens=checkpoint.cache_hit_tokens,
                cache_miss_tokens=checkpoint.cache_miss_tokens,
                cache_write_tokens=checkpoint.cache_write_tokens,
                cache_usage_reported_calls=checkpoint.cache_usage_reported_calls,
                cache_usage_unreported_calls=checkpoint.cache_usage_unreported_calls,
                cache_usage_inconsistent_calls=checkpoint.cache_usage_inconsistent_calls,
                cache_write_reported_calls=checkpoint.cache_write_reported_calls,
            )
        except ValueError as exc:
            if task.execution.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY:
                raise CheckpointSchemaError(
                    "append_only prompt-cache checkpoint state cannot be safely restored"
                ) from exc
            raise

    def bootstrap(
        self,
        task: ContextTurnInput,
        messages: list[ModelMessage],
        tools: list[ToolSpec],
        *,
        prefix_message_count: int,
    ) -> None:
        self.accept_messages(messages)
        self._prompt_cache = PromptCacheCoordinator.bootstrap(
            messages,
            tools,
            layout=task.execution.prompt_cache_layout,
            epoch_id=task.execution.cache_epoch,
            prefix_message_count=prefix_message_count,
            optimization_version=task.execution.append_only_optimization,
        )

    def snapshot(
        self,
        task: ContextTurnInput,
        messages: list[ModelMessage],
        tool_specifications: list[ToolSpec] | None,
    ) -> ContextRuntimeSnapshot:
        if self._prompt_cache is None:
            raise RuntimeError("prompt-cache coordinator was not initialized")
        return ContextRuntimeSnapshot(
            messages=messages,
            tool_specifications=tool_specifications,
            context_publication_state=self._context_publication,
            pending_context_compaction=self._pending_context_compaction,
            last_tiered_compaction=self._last_tiered_compaction,
            last_harness_compaction=self._last_harness_compaction,
            last_context_reduction=self._last_context_reduction,
            context_reductions=self._context_reductions,
            context_history_cursor=(
                self._history.get_history_cursor(task.id)
                if task.execution.append_only_optimization == "layered_v1"
                and self._history is not None
                else None
            ),
            context_config_hash=(
                self.context_identity(task, self._prompt_cache.frozen_tools)
                if task.execution.append_only_optimization == "layered_v1"
                else None
            ),
            **self._prompt_cache.checkpoint_fields(),
            diagnostic_presentation_tokens=self._diagnostic_presentation_tokens,
            diagnostic_presented_call_ids=sorted(self._diagnostic_presented_call_ids),
            context_windows=self._context_windows,
            context_compactions=self._context_compactions,
            max_context_tokens_used=self._max_context_tokens_used,
            truncated_tool_outputs=self._truncated_tool_outputs,
        )

    @staticmethod
    def _present_user_content(task: ContextTurnInput, content: str, created_at: object) -> str:
        features = task.execution.context_features
        if task.execution.append_only_optimization != "layered_v1" or (
            features is None or not features.message_timestamps
        ):
            return content
        from datetime import datetime

        if not isinstance(created_at, datetime):
            raise TypeError("user message timestamp must be a datetime")
        return f"{timestamp_label(created_at)}\n{content}"

    def _provider_model(self) -> str:
        return self.provider_binding.model

    def _provider_thinking(self) -> dict[str, object] | None:
        thinking: dict[str, object] = {}
        generation = self.provider_binding.generation
        if generation.reasoning_enabled:
            thinking["reasoning_enabled"] = True
        if generation.reasoning_effort is not None:
            thinking["reasoning_effort"] = generation.reasoning_effort
        return thinking or None

    def prepare_legacy(
        self,
        task: ContextTurnInput,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        context_engine: ContextEngine,
        step_index: int,
        required_inputs: list[ModelMessage] | None = None,
    ) -> tuple[ContextWindow, LayeredMemoryContext | None, str | None]:
        prompt_cache = self._require_cache()
        stable_layout = prompt_cache.layout is PromptCacheLayout.STABLE
        request_messages = prompt_cache.materialize_messages(messages)
        prefix_message_count = prompt_cache.prefix_message_count
        mandatory_tokens = context_engine.estimate_messages(request_messages[:prefix_message_count])
        mandatory_tokens += context_engine.estimate_tools(specifications)
        retrieval_cap = max(
            0,
            context_engine.max_tokens - mandatory_tokens - 16,
        )
        managed_retrieval = self._memory.retrieve(
            context_engine.max_tokens,
            retrieval_cap,
        )
        layered_memory = managed_retrieval.context
        if managed_retrieval.fallback_reason is not None:
            self._memory.fallback(
                managed_retrieval.fallback_reason,
                phase="retrieval",
            )
        memory_projection = None
        if stable_layout and layered_memory is not None:
            memory_projection = layered_memory.provider_projection
            request_messages = prompt_cache.materialize_messages(
                messages,
                memory_projection=memory_projection,
            )
        if layered_memory is None:
            window = context_engine.build(
                request_messages,
                specifications,
                self._facts.execution().plan,
                stable_prefix_message_count=prefix_message_count,
                pinned_tail_message_count=(
                    len(prompt_cache.publication_messages) if stable_layout else 0
                ),
                task_memory_in_system=not stable_layout,
                required_inputs=required_inputs or (),
            )
        elif stable_layout:
            window = context_engine.build(
                request_messages,
                specifications,
                self._facts.execution().plan,
                stable_prefix_message_count=prefix_message_count,
                pinned_tail_message_count=(
                    len(prompt_cache.publication_messages) if stable_layout else 0
                ),
                history_token_budget=(layered_memory.allocation.recent_history_tokens),
                enable_task_memory=False,
                excluded_history_values=(self._memory.inactive_values()),
                required_inputs=required_inputs or (),
            )
        else:
            request_messages = self._with_runtime_memory(messages, layered_memory)
            window = context_engine.build(
                request_messages,
                specifications,
                self._facts.execution().plan,
                stable_prefix_message_count=prefix_message_count,
                history_token_budget=(layered_memory.allocation.recent_history_tokens),
                enable_task_memory=False,
                excluded_history_values=(self._memory.inactive_values()),
                required_inputs=required_inputs or (),
            )
            self._memory.observe(
                step_index,
                layered_memory,
                read_duration_ms=managed_retrieval.read_duration_ms,
            )
        if not stable_layout and layered_memory is not None:
            memory_projection = layered_memory.rendered
        return window, layered_memory, memory_projection

    def present_tool_batch(
        self,
        task: ContextTurnInput,
        messages: list[ModelMessage],
        tool_group_start: int,
        results: list[ToolResult],
        calls: list[ToolCall],
        specifications: list[ToolSpec],
        context_engine: ContextEngine,
    ) -> list[ModelMessage]:
        results = [result.model_copy(deep=True) for result in results]
        calls = [call.model_copy(deep=True) for call in calls]
        root = messages[:tool_group_start]
        history = (
            self._history.list_task_history(task.id, kind="tool_result")
            if self._history is not None
            else []
        )
        verify_recovery_refs = (
            task.execution.output_recovery_policy == "history_hint_v1"
            or task.execution.repair_feedback_policy == "repeat_check_v1"
        )
        if verify_recovery_refs:
            # A display record shares its call ID with the primary capture, but it
            # cannot establish that the primary history_ref is readable.
            history = [
                entry
                for entry in history
                if entry.call_id is not None
                and entry.task_id == task.id
                and entry.source_key == f"tool-result:{entry.call_id}"
                and entry.history_id == history_id(task.id, entry.source_key)
            ]
        has_history_tool = any(spec.name == "read_history" for spec in specifications)
        readable_refs = {
            entry.call_id: entry.ref
            for entry in history
            if entry.readable
            and entry.call_id is not None
            and has_history_tool
            and (
                not verify_recovery_refs
                or (
                    entry.content is not None
                    and hashlib.sha256(entry.content.encode("utf-8")).hexdigest()
                    == entry.content_sha256
                )
            )
        }
        recoverable = set(readable_refs)
        feedback = {}
        restore_access = {}
        if (
            task.execution.repair_feedback_policy == "repeat_check_v1"
            or task.execution.edit_recovery_policy == "last_edit_v1"
        ):
            facts = self._facts.execution()
            restore_access = facts.edit_restore_access
            if task.execution.repair_feedback_policy == "repeat_check_v1":
                from patchloop.verification import repeat_check_feedback

                feedback = repeat_check_feedback(
                    task.id, facts.committed_results, readable_refs=readable_refs
                )
        try:
            bounded_messages = bound_tool_batch(
                task.id,
                results,
                per_tool_chars=min(16000, task.budget.max_tool_output_chars),
                redactor=context_engine.redactor,
                exploration_policy=task.execution.exploration_policy,
                tool_output_policy=task.execution.tool_output_policy,
                tool_result_presentation=task.execution.tool_result_presentation,
                calls=calls,
                presentations=messages[tool_group_start:],
                capture_missing={
                    entry.call_id: entry.missing_bytes
                    for entry in history
                    if entry.capture_incomplete and entry.call_id is not None
                },
                fits=lambda incoming: True,
                recoverable_calls=recoverable,
                output_recovery_policy=task.execution.output_recovery_policy,
                repair_feedback=feedback,
                edit_restore_access=restore_access,
            )
        except ContextBudgetError as exc:
            self._emit(
                "context.tool_batch.rejected",
                task,
                {
                    "reason_code": str(exc).split(":", 1)[0],
                    "call_ids": [r.call_id for r in results],
                    "request_sent": False,
                },
            )
            raise
        for result, message in zip(results, bounded_messages, strict=True):
            if result.call_id in feedback:
                self._emit(
                    "context.repeat_check",
                    task,
                    {
                        **feedback[result.call_id],
                        "call_id": result.call_id,
                        "stage": "tool_batch",
                        "presented": "repair_feedback" in json.loads(message.content),
                        "omission_reason": None
                        if "repair_feedback" in json.loads(message.content)
                        else "presentation_budget",
                    },
                )
        # These complete JSON objects have already been guarded and redacted.
        self._truncated_tool_outputs += sum(
            json.loads(message.content)["output_truncated"] for message in bounded_messages
        )
        messages = [*root, *bounded_messages]
        context_engine._validate_tool_groups(messages)
        self._emit(
            "context.tool_batch",
            task,
            {
                "call_ids": [result.call_id for result in results],
                "presented_chars": sum(len(message.content) for message in bounded_messages),
                "presented_tokens": ContextEngine.estimate_messages(bounded_messages),
                # Existing evidence consumers read the bounded model view here.
                "presentations": [m.model_dump(mode="json") for m in bounded_messages],
                "strategy": task.execution.append_only_optimization,
                "budget_units": 4000,
                "budget_chars": 16000,
                "original_chars": sum(len(r.output) for r in results),
                "body_chars": sum(
                    len(json.dumps(json.loads(m.content).get("output"), ensure_ascii=False))
                    for m in bounded_messages
                ),
                "recoverable_calls": sorted(recoverable),
                "presentation_version": task.execution.tool_result_presentation,
                "omitted_calls": sum(
                    json.loads(m.content)["output_truncated"] for m in bounded_messages
                ),
            },
        )
        return messages

    def _with_runtime_memory(
        self,
        messages: list[ModelMessage],
        memory: LayeredMemoryContext,
    ) -> list[ModelMessage]:
        request_messages = list(messages)
        if not memory.rendered:
            return request_messages
        request_messages[0] = request_messages[0].model_copy(
            update={"content": f"{request_messages[0].content}\n\n{memory.rendered}"}
        )
        return request_messages

    def freeze_request(
        self,
        task: ContextTurnInput,
        step_index: int,
        window: ContextWindow,
        specifications: list[ToolSpec],
        provider_request_id: str,
        memory_projection: str | None,
    ) -> PromptCachePreparedRequest:
        return self._require_cache().prepare_request(
            step_index,
            window.messages,
            tools=specifications,
            provider=self._provider_name,
            model=self._provider_model(),
            thinking=self._provider_thinking(),
            provider_binding=self.provider_binding,
            request_id=provider_request_id,
            memory_projection=memory_projection,
            system_instructions=(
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
                )
            ),
            task_project_snapshot={
                "goal": task.goal,
                "project_instructions": task.execution.project_instructions,
                **(
                    {"context_config_hash": self.context_identity(task, specifications)}
                    if task.execution.append_only_optimization == "layered_v1"
                    else {}
                ),
            },
        )
