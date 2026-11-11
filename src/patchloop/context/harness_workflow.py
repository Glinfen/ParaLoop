"""Existing harness workflow; uses the context owner and narrow ports."""

from __future__ import annotations

import json
from collections.abc import Generator
from typing import Literal, cast

from patchloop.context import (
    ContextBudgetError,
    ContextEngine,
    ContextWindow,
)
from patchloop.context.prompts import system_prompt
from patchloop.context.runtime_contracts import (
    ContextInputBoundary,
    ContextPreparationState,
    ContextTurnInput,
)
from patchloop.context.tool_batch import bound_tool_batch, rebound_tool_batch
from patchloop.context.workflow_contracts import ContextWorkflowHost
from patchloop.persistence_contracts import (
    CheckpointSchemaError,
    LeaseLost,
)
from patchloop.prompt_cache import (
    CacheEpochBoundary,
    PromptCacheCoordinator,
    PromptCacheCoordinatorError,
)
from patchloop.prompt_cache.coordinator import (
    CompressionFailureAction,
    PromptCompressionRejected,
    compute_prefix_budget,
    decide_append_only_compression,
    observe_append_only_rebase,
    retained_compression_tail,
)
from patchloop.prompt_cache.publication import (
    MemoryDeltaPublisher,
    MemoryDeltaTooLarge,
    MemoryPublicationSnapshot,
)
from patchloop.providers.base import (
    ModelMessage,
    ProviderRequest,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.contracts import (
    ProviderError,
    ProviderErrorKind,
)
from patchloop.providers.transport import TransportControlError


class HarnessWorkflow(ContextWorkflowHost):
    def _prepare_append_only_window(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        *,
        replay: bool,
    ) -> Generator[
        ContextInputBoundary, ContextPreparationState, tuple[ContextPreparationState, ContextWindow]
    ]:
        """Prepare one durable candidate, or replay its exact saved Provider input."""
        if task.execution.append_only_optimization == "layered_v1":
            return (
                yield from self._prepare_layered_window(
                    task, state, messages, specifications, engine, replay=replay
                )
            )
        cache = self._prompt_cache
        if cache is None or cache.append_only_state is None:
            raise CheckpointSchemaError("append-only prompt state is unavailable")
        policy = cache.optimization_policy
        if policy is None:
            raise CheckpointSchemaError("append-only optimization policy is unavailable")
        budget = compute_prefix_budget(
            task.budget,
            self.provider_binding,
            specifications,
            policy=policy,
            harness_summary_mid_units=task.execution.harness_summary_mid_units,
        )
        prefix = cache.append_only_state
        recovering_compression = prefix.compression_request_id is not None
        if replay and not recovering_compression:
            return state, engine.build_append_only(
                messages,
                specifications,
                max_input_tokens=budget.ordinary_limit,
            )

        def checkpoint(candidate: list[ModelMessage]) -> ContextPreparationState:
            updated = self._candidate(
                task,
                state,
                candidate,
                elapsed_seconds=state.elapsed_seconds,
                tool_specifications=specifications,
            )
            self._persist_checkpoint(updated)
            return updated

        publication = cache.publication_snapshot
        memory_messages: list[ModelMessage] = []
        projection_format: str | None = None
        projection_fallback_reason: str | None = None
        if recovering_compression:
            # The checkpoint holds the complete candidate. Separate only its newly
            # published tail; old publications remain part of the exact source.
            if publication is not None:
                projection_format = "legacy_v1"
                for item in reversed(publication.messages):
                    position = len(messages) - len(memory_messages) - 1
                    if position < prefix.last_submitted_message_count or messages[position] != item:
                        break
                    memory_messages.insert(0, item)
            base_messages = messages[: len(messages) - len(memory_messages)]
        else:
            base_messages = messages
            remaining = budget.ordinary_limit - (
                engine.estimate_messages(messages) + engine.estimate_tools(specifications)
            )
            projection_mode = cast(Literal["legacy", "structured_v1"], policy.projection_mode)
            retrieval_cap = (
                max(0, budget.memory_message_limit - 128)
                if policy.fixed_projection_budget
                else max(0, min(budget.memory_message_limit - 128, remaining - 128))
            )
            retrieval = self._memory.retrieve(
                budget.ordinary_limit,
                retrieval_cap,
                projection_mode=projection_mode,
            )
            if retrieval.fallback_reason is not None:
                self._memory.fallback(retrieval.fallback_reason, phase="retrieval")
            projection_fallback_reason = retrieval.fallback_reason
            projection = (
                None
                if retrieval.context is None
                else retrieval.context.provider_payload
                if projection_mode == "structured_v1"
                else retrieval.context.provider_projection
            )
            if projection is not None:
                projection_format = (
                    "structured_v1" if projection_mode == "structured_v1" else "legacy_v1"
                )
            if isinstance(projection, str):
                projection = engine.redactor.redact_text(projection)
            invalidations = self._memory.inactive_values()
            invalidations = [engine.redactor.redact_text(value) for value in invalidations]
            publisher = MemoryDeltaPublisher(publication)
            try:
                update = publisher.preview(
                    cache.epoch_id,
                    projection,
                    invalidated_values=list(invalidations),
                    max_message_tokens=budget.memory_message_limit,
                )
            except MemoryDeltaTooLarge as exc:
                # Capture before the fallback: it can also fail, or the first
                # request can be rejected before compression is considered.
                self._emit(
                    "cache.memory_publication.overflow",
                    task,
                    {
                        "step": state.next_step_index,
                        "memory_message_limit": budget.memory_message_limit,
                        "error": str(exc),
                        "candidate_input": {
                            "projection": projection,
                            "invalidated_values": list(invalidations),
                            "source_fingerprint": (
                                publication.current_fingerprint if publication is not None else None
                            ),
                            "source_epoch_id": cache.epoch_id,
                            "capture": "pre_preview_input_redacted_by_event_logger",
                        },
                    },
                )
                # A new epoch can represent a large transition by its bounded
                # current snapshot, without cutting JSON or dropping constraints.
                update = publisher.preview(
                    cache.epoch_id,
                    projection,
                    invalidated_values=list(invalidations),
                    max_message_tokens=budget.input_limit,
                )
                if prefix.last_submitted_message_count <= prefix.root_prefix_message_count:
                    raise
            publication = update.next_state
            memory_messages = update.messages
            messages = [*base_messages, *memory_messages]
            if retrieval.context is not None:
                self._memory.observe(
                    state.next_step_index,
                    retrieval.context,
                    read_duration_ms=retrieval.read_duration_ms,
                )

        oversized_delta = any(
            engine.estimate_message(item) > budget.memory_message_limit for item in memory_messages
        )
        estimated = engine.estimate_messages(messages) + engine.estimate_tools(specifications)
        unsent_suffix = base_messages[prefix.last_submitted_message_count :]
        retained = (
            retained_compression_tail(
                base_messages[cache.prefix_message_count : prefix.last_submitted_message_count],
                budget.ordinary_limit,
            )
            if prefix.optimization_version == "harness_v1"
            else []
        )
        rebase_observation = observe_append_only_rebase(
            root_messages=cache.frozen_prefix[: prefix.root_prefix_message_count],
            unsent_suffix_messages=unsent_suffix,
            publication_state=publication,
            tools=specifications,
            budget=budget,
            candidate_input_tokens=estimated,
            retained_messages=retained,
        )
        # Preserve the existing scheduler behavior; expose this sentinel only as such.
        mandatory_rebase_tokens = (
            budget.ordinary_limit
            if "memory_snapshot_limit_exceeded" in rebase_observation.constraints
            else rebase_observation.mandatory_rebase_tokens
        )
        decision = decide_append_only_compression(
            policy=policy,
            budget=budget,
            candidate_input_tokens=estimated,
            mandatory_rebase_tokens=mandatory_rebase_tokens,
            step=state.next_step_index,
            last_compression_attempt_step=prefix.last_compression_attempt_step,
            has_submitted_source=(
                prefix.last_submitted_message_count > 0
                and prefix.last_submitted_request_id is not None
            ),
            recovering_compression=recovering_compression,
            oversized_delta=oversized_delta,
        )
        if (
            not recovering_compression
            and task.execution.append_only_optimization == "harness_v1"
            and task.execution.context_retention_policy != "uncompressed_v1"
            and decision.reason == "insufficient_rebase_headroom"
            and "memory_snapshot_limit_exceeded" not in rebase_observation.constraints
        ):
            # Map every unsent result by its position, retaining intervening calls/users.
            positions = [
                i
                for i in range(prefix.last_submitted_message_count, len(base_messages))
                if base_messages[i].role == "tool"
            ]
            visible = [base_messages[i] for i in positions]
            # Older checkpoints may contain pre-envelope presentations. Normalize those
            # from their saved view, never by re-executing a tool or reloading full bodies.
            normalized = []
            for message in visible:
                try:
                    envelope = json.loads(message.content)
                except ValueError:
                    envelope = None
                if isinstance(envelope, dict) and envelope.get("call_id") == message.tool_call_id:
                    normalized.append(message)
                else:
                    result = next(
                        (r for r in state.tool_history if r.call_id == message.tool_call_id), None
                    )
                    if result is None:
                        raise ContextBudgetError("unsent_tool_receipt_missing_identity")
                    normalized.extend(
                        bound_tool_batch(
                            task.id,
                            [result.model_copy(update={"output": message.content})],
                            per_tool_chars=min(16000, task.budget.max_tool_output_chars),
                            fits=lambda incoming: True,
                            redactor=engine.redactor,
                            presentations=[message],
                            recoverable_calls=set(),
                        )
                    )

            def replace_visible(incoming: list[ModelMessage]) -> list[ModelMessage]:
                replacement = dict(zip(positions, incoming, strict=True))
                return [replacement.get(i, message) for i, message in enumerate(base_messages)]

            def fits_rebase(incoming: list[ModelMessage]) -> bool:
                candidate = replace_visible(incoming)
                preview = observe_append_only_rebase(
                    root_messages=cache.frozen_prefix[: prefix.root_prefix_message_count],
                    unsent_suffix_messages=candidate[prefix.last_submitted_message_count :],
                    publication_state=publication,
                    tools=specifications,
                    budget=budget,
                    candidate_input_tokens=0,
                    retained_messages=retained,
                )
                return not preview.constraints

            reduced = (
                rebound_tool_batch(
                    normalized,
                    per_tool_chars=min(16000, task.budget.max_tool_output_chars),
                    fits=fits_rebase,
                )
                if normalized
                else []
            )
            if not fits_rebase(reduced):
                fixed = (
                    rebase_observation.root_tokens
                    + rebase_observation.tool_tokens
                    + (
                        rebase_observation.snapshot_tokens
                        + rebase_observation.retained_tail_tokens
                        + rebase_observation.summary_wrapper_tokens
                        + budget.summary_limit
                    )
                )
                non_tools = engine.estimate_messages([m for m in unsent_suffix if m.role != "tool"])
                reason = (
                    "fixed_root_schema_publication"
                    if fixed >= budget.ordinary_limit
                    else "tool_arguments_or_non_tool_tail"
                    if fixed + non_tools >= budget.ordinary_limit
                    else "minimum_tool_receipts"
                )
                raise ContextBudgetError("insufficient_rebase_headroom:" + reason)
            before = sum(len(m.content) for m in visible)
            after = sum(len(m.content) for m in reduced)
            if after >= before:
                raise ContextBudgetError("insufficient_rebase_headroom:no_body_reduction")
            self._truncated_tool_outputs += sum(
                bool(json.loads(new.content)["output_truncated"])
                and not bool(json.loads(old.content).get("output_truncated"))
                for old, new in zip(normalized, reduced, strict=True)
            )
            base_messages = replace_visible(reduced)
            messages = [*base_messages, *memory_messages]
            estimated = engine.estimate_messages(messages) + engine.estimate_tools(specifications)
            rebase_observation = observe_append_only_rebase(
                root_messages=cache.frozen_prefix[: prefix.root_prefix_message_count],
                unsent_suffix_messages=base_messages[prefix.last_submitted_message_count :],
                publication_state=publication,
                tools=specifications,
                budget=budget,
                candidate_input_tokens=estimated,
                retained_messages=retained,
            )
            mandatory_rebase_tokens = rebase_observation.mandatory_rebase_tokens
            decision = decide_append_only_compression(
                policy=policy,
                budget=budget,
                candidate_input_tokens=estimated,
                mandatory_rebase_tokens=mandatory_rebase_tokens,
                step=state.next_step_index,
                last_compression_attempt_step=prefix.last_compression_attempt_step,
                has_submitted_source=bool(prefix.last_submitted_request_id),
                oversized_delta=oversized_delta,
            )
            self._emit(
                "context.tool_batch",
                task,
                {
                    "strategy": "unsent_reallocation",
                    "original_chars": before,
                    "presented_chars": after,
                    "budget_units": budget.ordinary_limit,
                    "omitted_calls": sum(
                        json.loads(m.content)["output_truncated"] for m in reduced
                    ),
                    **(
                        {
                            "repair_feedback_presentation": [
                                {
                                    "id": json.loads(old.content)["repair_feedback"]["id"],
                                    "call_id": old.tool_call_id,
                                    "presented": "repair_feedback" in json.loads(new.content),
                                    "omission_reason": None
                                    if "repair_feedback" in json.loads(new.content)
                                    else "presentation_budget",
                                }
                                for old, new in zip(normalized, reduced, strict=True)
                                if "repair_feedback" in json.loads(old.content)
                            ]
                        }
                        if task.execution.repair_feedback_policy == "repeat_check_v1"
                        else {}
                    ),
                },
            )
            # Publication is still a preview. Persist the reduced transcript; the
            # existing freeze checkpoint commits its publication and request atomically.
            state = checkpoint(base_messages)
        memory_diagnostics = _append_only_memory_diagnostics(publication)
        cache_diagnostics: dict[str, object] = {
            "optimization_version": prefix.optimization_version,
            "projection_format": projection_format,
            "projection_fallback_reason": projection_fallback_reason,
            "new_memory_tokens": sum(engine.estimate_message(item) for item in memory_messages),
            "working_item_count": memory_diagnostics["working_item_count"],
            "opaque_working_blob_count": memory_diagnostics["opaque_working_blob_count"],
            "decision_reason": decision.reason,
            "mandatory_rebase_tokens": rebase_observation.mandatory_rebase_tokens,
            "summary_target_tokens": decision.summary_target_tokens,
        }
        self._emit(
            "cache.compression.decision",
            task,
            {
                "step": state.next_step_index,
                **decision.model_dump(mode="json"),
                **cache_diagnostics,
                "recovering_compression": recovering_compression,
                "oversized_delta": oversized_delta,
                "scheduler_mandatory_rebase_tokens": decision.mandatory_rebase_tokens,
                "rebase_observation": rebase_observation.model_dump(mode="json"),
                "candidate_publication": (
                    {
                        "current_payload": publication.current_payload,
                        "invalidated_values": publication.invalidated_values,
                        "source_fingerprint": publication.current_fingerprint,
                        "source_epoch_id": publication.epoch_id,
                        "capture": "pre_commit_candidate_redacted_by_event_logger",
                    }
                    if publication is not None
                    and (rebase_observation.constraints or decision.action == "pause")
                    else None
                ),
            },
        )
        if decision.action == "pause":
            raise ContextBudgetError(
                f"append-only compression paused: {decision.reason}; "
                f"candidate={decision.candidate_input_tokens}, "
                f"mandatory_rebase={rebase_observation.mandatory_rebase_tokens}, "
                f"snapshot={rebase_observation.snapshot_tokens}, "
                f"constraints={','.join(rebase_observation.constraints) or 'none'}, "
                f"ordinary_limit={decision.ordinary_limit}"
            )
        if decision.action == "compress":
            try:
                prepared = cache.prepare_compression(
                    state.next_step_index,
                    messages,
                    boundary=(
                        CacheEpochBoundary.EXPLICIT_COMPRESSION
                        if oversized_delta
                        else CacheEpochBoundary.CONTEXT_THRESHOLD
                    ),
                    provider=self._provider_name,
                    model=self._provider_model(),
                    thinking=self._provider_thinking(),
                    provider_binding=self.provider_binding,
                    source_messages=base_messages[: prefix.last_submitted_message_count],
                    unsent_suffix_messages=base_messages[prefix.last_submitted_message_count :],
                    candidate_memory_messages=memory_messages,
                    source_request_id=prefix.last_submitted_request_id,
                    source_message_count=prefix.last_submitted_message_count,
                    budget=budget,
                    decision=decision,
                    candidate_publication_state=publication,
                )
            except PromptCompressionRejected as exc:
                if oversized_delta or exc.action is CompressionFailureAction.PAUSE_CONTEXT_BUDGET:
                    raise ContextBudgetError(str(exc)) from exc
            else:
                request_id = prefix.compression_request_id or self._provider_request_id(
                    task,
                    purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                    step_index=state.next_step_index,
                    epoch_generation=self._provider_epoch_generation(cache),
                    input_revision=state.consumed_input_sequence,
                )
                if publication is not None:
                    cache.commit_publication(publication)
                compression_output_limit = (
                    prefix.compression_max_output_tokens
                    if recovering_compression
                    else self._ordinary_output_limit(task)
                    if prefix.optimization_version == "harness_v1"
                    else None
                    if self.provider_binding.generation.reasoning_enabled
                    else prepared.summary_limit
                )
                cache.set_compression_request_id(
                    request_id,
                    max_output_tokens=compression_output_limit,
                    instruction=prepared.compression_instruction,
                    summary_target_tokens=prepared.summary_target_tokens,
                )
                state = checkpoint(messages)
                self._emit(
                    "cache.compression.requested",
                    task,
                    {
                        "step": state.next_step_index,
                        "request_id": request_id,
                        "source_request_id": prepared.source_request_id,
                        "source_message_count": prepared.source_message_count,
                        "epoch_id": cache.epoch_id,
                        "boundary": prepared.request.boundary.value,
                        "candidate_input_tokens": prepared.candidate_input_tokens,
                        "ordinary_limit": budget.ordinary_limit,
                        "soft_limit": budget.soft_limit,
                        "summary_target_tokens": prepared.summary_target_tokens,
                        "memory_message_tokens": [
                            engine.estimate_message(item) for item in memory_messages
                        ],
                        **cache_diagnostics,
                    },
                )
                try:
                    response = self._request_model(
                        task,
                        ProviderRequest(
                            request_id=request_id,
                            task_id=task.id,
                            purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                            step_index=state.next_step_index,
                            epoch_generation=prepared.request.generation,
                            input_revision=state.consumed_input_sequence,
                            messages=tuple(prepared.request.messages),
                            tools=tuple(specifications),
                            max_output_tokens=compression_output_limit,
                        ),
                    )
                    if self._history is not None:
                        response = self._commit_provider_response(request_id, response)
                    accounted = not self._model_calls.account_response(
                        request_id,
                        response,
                        step_index=state.next_step_index,
                    )
                    observation = cache.observe_compression_response(
                        prepared,
                        response.usage,
                        account_usage=not accounted,
                    )
                    self._emit(
                        "cache.layout",
                        task,
                        {
                            **observation.cache_layout.model_dump(mode="json"),
                            "request_id": request_id,
                        },
                    )
                    if prefix.optimization_version == "harness_v1" and (
                        response.finish_reason in {"length", "max_tokens", "content_filter"}
                        or response.response_status in {"incomplete", "failed", "cancelled"}
                        or response.incomplete_reason is not None
                    ):
                        action = cache.record_compression_failure(prepared, "incomplete_summary")
                        raise PromptCompressionRejected(
                            "incomplete_summary",
                            action,
                            detail="compression response did not finish normally",
                        )
                    if response.tool_calls:
                        action = cache.record_compression_failure(prepared, "invalid_summary")
                        raise PromptCompressionRejected(
                            "invalid_summary",
                            action,
                            detail="compression response must not contain tool calls",
                        )
                    completion = cache.complete_append_only_compression(prepared, response.content)
                    messages = completion.messages
                    self._context_compactions += 1
                    self._emit(
                        "cache.epoch.rolled_over",
                        task,
                        {
                            "request_id": request_id,
                            "source_request_id": prepared.source_request_id,
                            "old_epoch_id": prepared.epoch_id,
                            "new_epoch_id": cache.epoch_id,
                            "generation": completion.epoch.generation,
                            "candidate_input_tokens": completion.candidate_input_tokens,
                            "rebased_input_tokens": completion.rebased_input_tokens,
                            "summary_estimated_tokens": completion.summary_estimated_tokens,
                            **(
                                {"soft_tier": completion.soft_tier_observation}
                                if completion.soft_tier_observation is not None
                                else {}
                            ),
                            "summary_target_tokens": completion.summary_target_tokens,
                            "summary_target_met": (
                                completion.summary_target_tokens is None
                                or completion.summary_estimated_tokens
                                <= completion.summary_target_tokens
                            ),
                            "freed_input_tokens": (
                                completion.candidate_input_tokens - completion.rebased_input_tokens
                            ),
                            "headroom_after_rebase": (
                                budget.ordinary_limit - completion.rebased_input_tokens
                            ),
                            **cache_diagnostics,
                        },
                    )
                except (LeaseLost, TransportControlError):
                    cache.abort_pending()
                    raise
                except ProviderError as exc:
                    cache.abort_pending()
                    self._emit(
                        "cache.compression.failed",
                        task,
                        {
                            "request_id": request_id,
                            "source_request_id": prepared.source_request_id,
                            "reason": "provider_error",
                            "usage_unknown": exc.usage_unknown,
                            **cache_diagnostics,
                        },
                    )
                    # An ambiguous sent attempt belongs to PGW recovery. Never
                    # proceed to a new ordinary request with unknown input usage.
                    if exc.kind in {ProviderErrorKind.CONNECTION, ProviderErrorKind.TIMEOUT} or (
                        exc.request_sent and (exc.usage_unknown or exc.partial_output)
                    ):
                        raise
                    action = cache.record_compression_failure(prepared, "provider_error")
                    cache.set_compression_request_id(None)
                    state = checkpoint(messages)
                    if oversized_delta or action is CompressionFailureAction.PAUSE_CONTEXT_BUDGET:
                        raise ContextBudgetError("compression failed above context budget") from exc
                except PromptCompressionRejected as exc:
                    self._emit(
                        "cache.compression.failed",
                        task,
                        {
                            "request_id": request_id,
                            "source_request_id": prepared.source_request_id,
                            "reason": str(exc),
                            "reason_code": exc.reason,
                            "validation_error": exc.detail,
                            "action": exc.action.value,
                            **cache_diagnostics,
                        },
                    )
                    cache.set_compression_request_id(None)
                    state = checkpoint(messages)
                    if (
                        oversized_delta
                        or exc.action is CompressionFailureAction.PAUSE_CONTEXT_BUDGET
                    ):
                        raise ContextBudgetError(str(exc)) from exc
                cache.set_compression_request_id(None)
                state = checkpoint(messages)
                state = yield ContextInputBoundary(state)
                messages = list(state.messages)
                return state, engine.build_append_only(
                    messages,
                    specifications,
                    max_input_tokens=budget.ordinary_limit,
                )

        if oversized_delta:
            raise ContextBudgetError("memory delta requires a new bounded epoch")
        window = engine.build_append_only(
            messages,
            specifications,
            max_input_tokens=budget.ordinary_limit,
        )
        if publication is not None:
            cache.commit_publication(publication)
        return state, window

    def _compress_epoch(
        self,
        task: ContextTurnInput,
        prompt_cache: PromptCacheCoordinator,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        step_index: int,
        *,
        input_revision: int,
    ) -> list[ModelMessage]:
        """Run phase one with the old prefix, then commit phase two on success."""

        prepared = prompt_cache.prepare_compression(
            step_index,
            messages,
            boundary=CacheEpochBoundary.CONTEXT_THRESHOLD,
            provider=self._provider_name,
            model=self._provider_model(),
            thinking=self._provider_thinking(),
            provider_binding=self.provider_binding,
            system_instructions=system_prompt(
                task.execution.tool_recovery_policy, task.execution.code_understanding_profile
            ),
        )
        request = prepared.request
        provider_request_id = self._provider_request_id(
            task,
            purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
            step_index=step_index,
            epoch_generation=request.generation,
            input_revision=input_revision,
        )
        self._emit(
            "cache.compression.requested",
            task,
            {
                "step": step_index,
                "epoch_id": request.epoch_id,
                "generation": request.generation,
                "boundary": request.boundary.value,
                "prefix_fingerprint": request.source_prefix_fingerprint,
            },
        )
        try:
            response = self._request_model(
                task,
                ProviderRequest(
                    request_id=provider_request_id,
                    task_id=task.id,
                    step_index=step_index,
                    purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                    epoch_generation=request.generation,
                    input_revision=input_revision,
                    messages=tuple(request.messages),
                    tools=tuple(request.tools),
                    max_output_tokens=self._ordinary_output_limit(task),
                ),
            )
            if self._history is not None:
                response = self._commit_provider_response(provider_request_id, response)
            self._model_calls.account_response(provider_request_id, response, step_index=step_index)
            observation = prompt_cache.observe_compression_response(prepared, response.usage)
            self._emit(
                "cache.layout",
                task,
                {
                    **observation.cache_layout.model_dump(mode="json"),
                    "request_id": provider_request_id,
                },
            )
        except (PromptCacheCoordinatorError, LeaseLost, TransportControlError):
            prompt_cache.abort_pending()
            raise
        except Exception as exc:
            prompt_cache.abort_pending()
            self._emit(
                "cache.compression.failed",
                task,
                {
                    "step": step_index,
                    "epoch_id": prompt_cache.epoch_id,
                    "reason": "provider_error",
                    "error_kind": (
                        exc.kind.value if isinstance(exc, ProviderError) else "provider_error"
                    ),
                },
            )
            return messages
        if response.tool_calls or not response.content.strip():
            self._emit(
                "cache.compression.failed",
                task,
                {
                    "step": step_index,
                    "epoch_id": prompt_cache.epoch_id,
                    "reason": "invalid_summary_response",
                },
            )
            return messages
        snapshot = prompt_cache.complete_compression(prepared, response.content)
        self._emit(
            "cache.epoch.rolled_over",
            task,
            {
                "step": step_index,
                "old_epoch_id": prepared.epoch_id,
                "new_epoch_id": snapshot.epoch_id,
                "generation": snapshot.generation,
                "prefix_message_count": snapshot.prefix_message_count,
                "prefix_fingerprint": snapshot.prefix_fingerprint,
            },
        )
        return prompt_cache.frozen_prefix


def _append_only_memory_diagnostics(
    publication: MemoryPublicationSnapshot | None,
) -> dict[str, int]:
    if publication is None:
        return {"working_item_count": 0, "opaque_working_blob_count": 0}
    working_items = publication.current_payload.get("working_state", [])
    opaque = sum(
        item.get("type") != "working_memory" or not isinstance(item.get("field"), str)
        for item in working_items
    )
    return {
        "working_item_count": len(working_items),
        "opaque_working_blob_count": opaque,
    }
