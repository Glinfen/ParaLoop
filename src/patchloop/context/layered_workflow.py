"""Existing layered workflow; uses the context owner and narrow ports."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Generator
from typing import Any

from patchloop.context import (
    ContextBudgetError,
    ContextEngine,
    ContextWindow,
    tiered,
)
from patchloop.context import harness_compaction as harness
from patchloop.context.builder import ContextBuilder
from patchloop.context.compaction import (
    BOUNDED_HISTORY_INSTRUCTION,
    REPAIR_INSTRUCTION,
    SUMMARY_REPAIR_INSTRUCTION,
    CompressionFailure,
    SummaryMeasurement,
    check_publication,
    history_records,
    measure_summary,
    slice_history,
)
from patchloop.context.models import (
    ContextCompactionIntent,
    ExecutionStateV1,
    HarnessCompactionState,
)
from patchloop.context.presentation import (
    ExecutionEnvironmentV1,
    project_execution_state,
    semantic_hash,
)
from patchloop.context.runtime_contracts import (
    ContextInputBoundary,
    ContextPreparationState,
    ContextTurnInput,
)
from patchloop.context.workflow_contracts import ContextWorkflowHost
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence_contracts import (
    CheckpointSchemaError,
    LeaseLost,
    StateConsistencyError,
)
from patchloop.prompt_cache.coordinator import (
    PrefixBudget,
    compute_prefix_budget,
)
from patchloop.prompt_cache.epoch import validate_compression_summary
from patchloop.providers.base import (
    ModelMessage,
    ModelResponse,
    ProviderRequest,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.context_budget import (
    admit_context,
    context_safety_units,
    input_fingerprint,
)
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import (
    ProviderError,
    ProviderErrorKind,
)
from patchloop.verification import WRITE_TOOLS


class LayeredWorkflow(ContextWorkflowHost):
    def _prepare_layered_window(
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
        cache = self._prompt_cache
        if cache is None or self._history is None:
            raise CheckpointSchemaError("layered context requires coordinator and SQLiteStore")
        policy = cache.optimization_policy
        if policy is None:
            raise CheckpointSchemaError("layered optimization policy is unavailable")
        pending_compression = self._pending_context_compaction is not None or (
            cache.append_only_state is not None
            and cache.append_only_state.compression_request_id is not None
        )
        if (
            replay
            and not pending_compression
            and task.execution.context_budget_policy == "harness_window_v2"
        ):
            # Replay the frozen input without reserving generation for a new request.
            return state, engine.build_append_only(
                messages, specifications, max_input_tokens=task.budget.max_context_tokens
            )
        budget = (
            compute_prefix_budget(
                task.budget,
                self.provider_binding,
                specifications,
                policy=policy,
                max_output_tokens=self._ordinary_output_limit(task),
                tiered_compaction=task.execution.tiered_compaction,
            )
            if task.execution.compression_policy != "harness_v1"
            else harness.prefix_budget(
                self._pending_context_compaction.harness_state.budget
                if self._pending_context_compaction is not None
                and self._pending_context_compaction.harness_state is not None
                else harness.compute_harness_budget(
                    task.budget,
                    self.provider_binding,
                    self._ordinary_output_limit(task)
                    or self.provider_binding.generation.max_output_tokens,
                    task.execution.harness_summary_mid_units,
                    policy=task.execution.context_budget_policy,
                    tiers=task.execution.harness_summary_tiers_units,
                )
            )
        )
        uncompressed = task.execution.context_retention_policy == "uncompressed_v1"
        if uncompressed:
            snapshot = budget.window_budget
            if snapshot is None:
                raise CheckpointSchemaError("uncompressed_v1 requires a separated window")
            budget = budget.model_copy(
                update={
                    "ordinary_limit": snapshot.M - snapshot.G - snapshot.S,
                }
            )
        if uncompressed and pending_compression:
            raise CheckpointSchemaError("uncompressed_v1 cannot resume a compaction intent")
        if replay and not pending_compression:
            return state, engine.build_append_only(
                messages, specifications, max_input_tokens=budget.ordinary_limit
            )
        features = task.execution.context_features
        if features is None:
            raise CheckpointSchemaError("layered feature configuration is unavailable")
        facts = self._facts.execution()
        projected_task = task.model_copy(update={"plan": facts.plan})
        execution_state = project_execution_state(
            projected_task,
            tool_results=facts.tool_results,
            restored_call_ids=facts.restored_call_ids,
            current_workspace=facts.workspace,
            requires_replan=facts.requires_replan,
            include_todos=features.todo_reminders,
            readable_verification_refs={
                entry["call_id"]: entry["output_ref"]
                for entry in self._facts.verification()
                if entry["output_scope"] == "archived_result_or_capture"
            },
        )
        if self._notes is None:
            raise CheckpointSchemaError("layered context requires a notes port")
        notes = self._notes.list_task_notes(task.id, include_archived=True)
        exposed_ids = (
            set()
            if self._context_publication is None
            else set(self._context_publication.exposed_note_revisions)
        )
        changed_paths = set(facts.changed_paths)
        on_demand = task.execution.task_notes_policy == "on_demand_v1"
        new_results = facts.tool_results[self._notes_checked_result_count :]
        wrote = any(result.tool_name in WRITE_TOOLS for result in new_results)
        read_note_ids = set()
        for tool_result in new_results:
            if tool_result.success and tool_result.tool_name == "read_history":
                try:
                    ref = json.loads(tool_result.output).get("ref", "")
                    if ref.startswith("note:"):
                        read_note_ids.add(ref.split(":")[1])
                except (ValueError, AttributeError):
                    pass
        checked_notes = []
        for note in notes:
            relevant_boundary = (
                (
                    self._notes_need_recheck
                    or (wrote and bool(changed_paths & set(note.dependency_hashes)))
                    or note.note_id in read_note_ids
                    or (
                        (
                            self._context_publication is None
                            or self._context_publication.exposed_note_revisions.get(note.note_id)
                            != note.revision
                        )
                        and ContextBuilder._note_revision_visible(messages, note)
                    )
                )
                if on_demand
                else (
                    self._context_publication is None
                    or note.note_id in exposed_ids
                    or bool(changed_paths & set(note.dependency_hashes))
                    or ContextBuilder._note_revision_visible(messages, note)
                )
            )
            should_check = (
                bool(note.dependency_hashes)
                and relevant_boundary
                and (not on_demand or not note.archived)
                and note.validity != "needs_recheck"
            )
            if should_check:
                stale = False
                for path_text, recorded_hash in note.dependency_hashes.items():
                    if not self._facts.dependency_matches(path_text, recorded_hash):
                        stale = True
                        break
                if stale:
                    guard = self._lease_guard()
                    if guard is None:
                        raise LeaseLost(task.id)
                    note = self._notes.invalidate_task_note(
                        task.id,
                        note.note_id,
                        expected_revision=note.revision,
                        lease_guard=guard,
                    )
            checked_notes.append(note)
        self._notes_need_recheck = False
        self._notes_checked_result_count = len(facts.tool_results)
        notes = checked_notes
        environment = None
        if (
            features.execution_environment
            and task.execution.environment_observation == "workspace_v1"
        ):
            environment = None if facts.environment is None else dict(facts.environment)
            if environment is not None:
                # The optional 256-unit block prioritizes workspace and Git facts.
                # Unknown target-language details remain in the detached observation.
                for key in ("shell", "interpreter_version", "container_workspace"):
                    if environment.get(key) == "unknown":
                        environment.pop(key)
                if environment.get("workspace_ref") == environment.get("cwd"):
                    environment.pop("workspace_ref")
        elif features.execution_environment:
            environment = ExecutionEnvironmentV1(
                backend=task.execution.sandbox_backend,
                workspace_ref=task.repository,
                cwd=task.repository,
                captured_at=task.created_at,
            ).model_dump(mode="json")
        pending_harness = (
            self._pending_context_compaction.harness_state
            if self._pending_context_compaction is not None
            else None
        )
        candidate_output_limit: int | None
        if budget.window_budget is not None:
            candidate_output_limit = budget.window_budget.G
        elif pending_harness is not None:
            candidate_output_limit = (
                pending_harness.budget.ordinary_output_limit or pending_harness.budget.output_limit
            )
        else:
            candidate_output_limit = self._ordinary_output_limit(task)
        builder = ContextBuilder(
            soft_trigger=task.execution.context_budget_policy != "harness_window_v2",
            todo_policy=task.execution.todo_policy,
            task_notes_policy=task.execution.task_notes_policy,
            window_budget=budget.window_budget,
            ordinary_limit=budget.ordinary_limit,
            summary_cap=budget.summary_limit,
            provider_binding=self.provider_binding,
            max_output_tokens=candidate_output_limit,
            reserved_guard_units=(
                0
                if task.execution.tiered_compaction is not None
                or task.execution.compression_policy == "harness_v1"
                else len(budget.compression_instruction.encode())
                + budget.summary_limit
                + 512
                + 4000
            ),
        )
        if pending_compression:
            return (
                yield from self._compact_layered_window(
                    task,
                    state,
                    messages,
                    specifications,
                    engine,
                    budget,
                    builder,
                    execution_state,
                    notes,
                    environment,
                    hard=not builder._fits(messages, specifications),
                )
            )
        result = builder.build(
            epoch_id=cache.epoch_id,
            messages=messages,
            tools=specifications,
            state=execution_state,
            notes=notes,
            publication=self._context_publication,
            environment=environment,
        )
        if (
            result.decision.action == "pause"
            and budget.window_budget is None
            and task.execution.context_budget_policy != "harness_window_v2"
        ):
            raise ContextBudgetError(result.decision.reason)
        need_compaction = result.decision.action in {"compact", "pause"}
        if (
            task.execution.tiered_compaction is not None
            or task.execution.compression_policy == "harness_v1"
        ):
            need_compaction = need_compaction or (
                result.decision.candidate_input_tokens >= budget.soft_limit
            )
        if result.decision.action == "rebase" and not uncompressed:
            if state.pending_effect_ids or state.pending_provider_request_id is not None:
                raise ContextBudgetError("layered rebase requires a complete tool boundary")
            old_indices = set(
                []
                if self._context_publication is None
                else self._context_publication.message_indices
            )
            retained = [
                message for index, message in enumerate(messages) if index not in old_indices
            ]
            new_epoch = cache.next_layered_local_epoch_id()
            retained_summary = None
            if self._last_harness_compaction is not None:
                previous_harness = self._last_harness_compaction.harness_state
                if previous_harness is not None:
                    retained_summary = previous_harness.normalized_summary
            if (
                task.execution.tiered_compaction is not None
                and self._last_tiered_compaction is not None
            ):
                previous_tiered = self._last_tiered_compaction.tiered_state
                if previous_tiered is not None:
                    retained_summary = previous_tiered.accepted_summary
            result = builder.build(
                epoch_id=new_epoch,
                messages=retained,
                tools=specifications,
                state=execution_state,
                notes=notes,
                environment=environment,
                summary=retained_summary,
            )
            if task.execution.compression_policy == "harness_v1" and retained_summary is not None:
                assert cache.append_only_state is not None
                root_count = cache.append_only_state.root_prefix_message_count
                users = harness.user_message_refs(
                    retained,
                    self._history.list_task_history(task.id, kind="user_input"),
                    root_count=root_count,
                    source_count=len(retained),
                    publication_indices=set(),
                    timestamps=features.message_timestamps,
                )
                result = builder.build_checkpoint(
                    epoch_id=new_epoch,
                    root=retained[:root_count],
                    user_messages=[retained[i] for i in users],
                    recent=[
                        m for i, m in enumerate(retained) if i >= root_count and i not in users
                    ],
                    suffix=[],
                    tools=specifications,
                    state=execution_state,
                    notes=notes,
                    environment=environment,
                    summary=retained_summary,
                )
            if result.decision.action in {"pause", "rebase", "compact"}:
                need_compaction = True
                result = builder.build(
                    epoch_id=cache.epoch_id,
                    messages=messages,
                    tools=specifications,
                    state=execution_state,
                    notes=notes,
                    publication=self._context_publication,
                    environment=environment,
                )
            else:
                if retained_summary is not None and self._context_publication is not None:
                    previous_publication = self._context_publication
                    result = result.model_copy(
                        update={
                            "publication": result.publication.model_copy(
                                update={
                                    "compaction_cursor": previous_publication.compaction_cursor,
                                    "selected_tier": previous_publication.selected_tier,
                                    "summary_limit_local_units": (
                                        previous_publication.summary_limit_local_units
                                    ),
                                    "accepted_response_ref": (
                                        previous_publication.accepted_response_ref
                                    ),
                                }
                            )
                        }
                    )
                if budget.window_budget is not None and retained_summary is not None:
                    assert cache.append_only_state is not None
                    result = tiered.place_summary(
                        result, cache.append_only_state.root_prefix_message_count
                    )
                cache.commit_layered_local_rebase()
                if not (
                    task.execution.tiered_compaction is not None
                    and task.execution.tiered_compaction.prompt_version == "fragment_compaction_v1"
                ):
                    self._context_compactions += 1
                need_compaction = result.decision.action == "compact" or (
                    task.execution.compression_policy == "harness_v1"
                    and result.decision.candidate_input_tokens >= budget.soft_limit
                )
                self._emit(
                    "context.local_rebase",
                    task,
                    {
                        "epoch_id": new_epoch,
                        "before_tokens": budget.ordinary_limit,
                        "after_tokens": result.decision.candidate_input_tokens,
                        "removed_publications": len(old_indices),
                    },
                )
        if task.execution.context_budget_policy == "harness_window_v2":
            assert cache.append_only_state is not None
            pressure = self._soft_pressure(task, result.messages, specifications)
            hard_pressure = result.decision.action == "pause" or not builder._fits(
                result.messages, specifications
            )
            need_compaction = hard_pressure or pressure["soft_pressure_units"] >= budget.soft_limit
            capacity = harness.compute_harness_budget(
                task.budget,
                self.provider_binding,
                self._ordinary_output_limit(task)
                or self.provider_binding.generation.max_output_tokens,
                task.execution.harness_summary_mid_units,
                policy=task.execution.context_budget_policy,
                tiers=task.execution.harness_summary_tiers_units,
            )
            self._emit(
                "context.trigger",
                task,
                {
                    **pressure,
                    "C": budget.ordinary_limit,
                    "P": capacity.instruction_reserve,
                    "G": capacity.output_limit,
                    "S": capacity.safety_units,
                    "M": self.provider_binding.capabilities.context_window_tokens,
                    "W": capacity.single_window_limit,
                    "trigger_reason": "hard_admission" if hard_pressure else "soft_pressure",
                    "soft_limit": budget.soft_limit,
                    "hard": hard_pressure,
                    "triggered": need_compaction,
                    "epoch": cache.epoch_id,
                    "source_request_id": cache.append_only_state.last_submitted_request_id,
                },
            )
        if budget.window_budget is not None:
            preview = ProviderRequest(
                request_id="trigger",
                task_id=task.id,
                step_index=state.next_step_index,
                purpose=ProviderRequestPurpose.AGENT_STEP,
                messages=tuple(result.messages),
                tools=tuple(specifications),
                max_output_tokens=budget.window_budget.G,
            )
            checked = self._admit_request(task, preview)
            need_compaction = (
                checked.estimated_input_tokens >= budget.window_budget.C or not checked.fits
            )
            if (
                task.execution.tiered_compaction is not None
                and task.execution.tiered_compaction.prompt_version == "fragment_compaction_v1"
            ):
                from patchloop.context.reduction import needs_framework_compaction

                need_compaction = needs_framework_compaction(
                    input_units=checked.estimated_input_tokens,
                    trigger_units=budget.window_budget.C,
                    admission_fits=checked.fits,
                )
            would_compact = need_compaction
            if uncompressed:
                need_compaction = False
            self._emit(
                "context.trigger",
                task,
                {
                    **checked.model_dump(mode="json"),
                    "input_fingerprint": input_fingerprint(preview),
                    "triggered": need_compaction,
                    **(
                        {
                            "context_retention_policy": "uncompressed_v1",
                            "would_trigger": would_compact,
                            "effective_input_limit": budget.ordinary_limit,
                        }
                        if uncompressed
                        else {}
                    ),
                    "trigger_reason": "hard_admission" if not checked.fits else "C_threshold",
                    "step_index": state.next_step_index,
                    "request_id": self._provider_request_id(
                        task,
                        purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                        step_index=state.next_step_index,
                        epoch_generation=self._provider_epoch_generation(cache),
                        input_revision=state.consumed_input_sequence,
                    ),
                    "window_budget": budget.window_budget.model_dump(mode="json"),
                },
            )
        self._context_publication = result.publication
        candidate = result.messages
        updated = self._candidate(
            task,
            state,
            candidate,
            elapsed_seconds=state.elapsed_seconds,
            tool_specifications=specifications,
        )
        self._persist_checkpoint(updated)
        if uncompressed:
            if result.decision.action == "pause":
                raise ContextBudgetError(result.decision.reason)
            if not checked.fits:
                self._emit(
                    "context.capacity_limited",
                    task,
                    {
                        **checked.model_dump(mode="json"),
                        "context_retention_policy": "uncompressed_v1",
                        "step_index": state.next_step_index,
                    },
                )
                raise ContextBudgetError("capacity_limited: uncompressed history cannot fit")
        if need_compaction:
            return (
                yield from self._compact_layered_window(
                    task,
                    updated,
                    candidate,
                    specifications,
                    engine,
                    budget,
                    builder,
                    execution_state,
                    notes,
                    environment,
                    hard=result.decision.action == "pause"
                    or not builder._fits(candidate, specifications),
                )
            )
        self._emit(
            "context.layered_built",
            task,
            {
                "decision": result.decision.model_dump(mode="json"),
                "token_bill": result.token_bill.model_dump(mode="json"),
                "selected_refs": result.selected_refs,
                "omitted_refs": result.omitted_refs,
            },
        )
        return updated, engine.build_append_only(
            candidate, specifications, max_input_tokens=budget.ordinary_limit
        )

    def _compact_layered_window(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        budget: PrefixBudget,
        builder: ContextBuilder,
        execution_state: ExecutionStateV1,
        notes: list[TaskNoteContentV1],
        environment: dict[str, object] | None,
        *,
        hard: bool,
    ) -> Generator[
        ContextInputBoundary, ContextPreparationState, tuple[ContextPreparationState, ContextWindow]
    ]:
        if task.execution.context_retention_policy == "uncompressed_v1":
            raise ContextBudgetError("uncompressed_v1 forbids history compaction")
        if task.execution.compression_policy == "harness_v1":
            return (
                yield from self._compact_harness_window(
                    task,
                    state,
                    messages,
                    specifications,
                    engine,
                    builder,
                    execution_state,
                    notes,
                    environment,
                    hard=hard,
                )
            )
        if task.execution.compression_policy == "tiered_summary_v1":
            return self._compact_tiered_window(
                task,
                state,
                messages,
                specifications,
                engine,
                budget,
                builder,
                execution_state,
                notes,
                environment,
                hard=hard,
            )
        cache = self._prompt_cache
        if cache is None or cache.append_only_state is None or self._history is None:
            raise CheckpointSchemaError("layered compression needs durable prompt state")
        prefix = cache.append_only_state
        source_count = len(messages)
        source_id = prefix.last_submitted_request_id
        source = list(messages)
        source_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "epoch": cache.epoch_id,
                    "messages": [item.model_dump(mode="json") for item in source],
                    "tools": [item.model_dump(mode="json") for item in specifications],
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

        def continue_or_pause(reason: str) -> tuple[ContextPreparationState, ContextWindow]:
            if hard or not builder._fits(messages, specifications):
                raise ContextBudgetError(reason)
            return state, engine.build_append_only(
                messages, specifications, max_input_tokens=budget.ordinary_limit
            )

        if prefix.compression_request_id is None and self._pending_context_compaction is None:
            if prefix.deferred_compression_fingerprint == source_fingerprint:
                return continue_or_pause("layered compaction failed for this source")
            policy = cache.optimization_policy
            if policy is None:
                raise CheckpointSchemaError("layered optimization policy is unavailable")
            backoff = policy.soft_compression_backoff_steps
            if (
                not hard
                and task.execution.context_budget_policy != "harness_window_v2"
                and prefix.last_compression_attempt_step is not None
                and state.next_step_index - prefix.last_compression_attempt_step < backoff
            ):
                return continue_or_pause("layered compaction soft backoff")

        instruction = prefix.compression_instruction or budget.compression_instruction
        repair_policy = task.execution.compression_policy == "summary_repair_v1"
        if (
            self._pending_context_compaction is not None
            and self._pending_context_compaction.compression_policy
            != task.execution.compression_policy
        ):
            raise CheckpointSchemaError("pending compaction policy changed")
        if repair_policy and SUMMARY_REPAIR_INSTRUCTION not in instruction:
            instruction = instruction.replace("estimated tokens", "local estimated units")
            instruction += SUMMARY_REPAIR_INSTRUCTION
        output_limit = prefix.compression_max_output_tokens or min(
            budget.summary_limit, self.provider_binding.generation.max_output_tokens
        )
        summary_target = prefix.compression_summary_target_tokens or min(
            1_024, budget.summary_target_tokens or budget.summary_limit, output_limit
        )
        request_id = (
            self._pending_context_compaction.request_id
            if self._pending_context_compaction is not None
            else prefix.compression_request_id
            or self._provider_request_id(
                task,
                purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                step_index=state.next_step_index,
                epoch_generation=self._provider_epoch_generation(cache),
                input_revision=state.consumed_input_sequence,
            )
        )
        full_request = ProviderRequest(
            request_id=request_id,
            task_id=task.id,
            purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
            step_index=state.next_step_index,
            epoch_generation=self._provider_epoch_generation(cache),
            input_revision=state.consumed_input_sequence,
            messages=tuple([*source, ModelMessage(role="user", content=instruction)]),
            tools=tuple(specifications),
            max_output_tokens=output_limit,
        )
        bounded = (
            (
                self._pending_context_compaction is not None
                and self._pending_context_compaction.mode == "bounded_history_v1"
            )
            or source_id is None
            or not admit_context(
                full_request,
                self.provider_binding,
                task_input_limit=budget.input_limit,
                safety_units=context_safety_units(self.provider_binding),
            ).fits
        )
        if not bounded:
            request = cache.begin_layered_compression(
                step=state.next_step_index,
                request_id=request_id,
                source_messages=source,
                instruction=instruction,
                summary_target_tokens=summary_target,
                max_output_tokens=output_limit,
            )
            full_request = full_request.model_copy(update={"messages": tuple(request.messages)})
        if self._pending_context_compaction is None:
            root_epoch_id = (
                state.cache_epoch_state.root_epoch_id
                if state.cache_epoch_state is not None
                else None
            ) or cache.epoch_id
            exposed = (
                {}
                if self._context_publication is None
                else self._context_publication.exposed_note_revisions
            )
            self._pending_context_compaction = ContextCompactionIntent(
                request_id=request_id,
                source_epoch_id=cache.epoch_id,
                source_fingerprint=source_fingerprint,
                source_message_count=source_count,
                history_cursor=self._history.get_history_cursor(task.id),
                selected_refs=[
                    f"note:{note_id}:{revision}" for note_id, revision in sorted(exposed.items())
                ],
                target_epoch_id=f"{root_epoch_id[:80]}-layered-{prefix.epoch_generation + 1}",
                hard=hard,
                mode="bounded_history_v1" if bounded else "full_source_v1",
                compression_policy=task.execution.compression_policy,
            )
        elif (
            self._pending_context_compaction.request_id != request_id
            or self._pending_context_compaction.source_fingerprint != source_fingerprint
            or self._pending_context_compaction.source_message_count != source_count
            or self._pending_context_compaction.source_epoch_id != cache.epoch_id
        ):
            raise CheckpointSchemaError("pending layered compression source changed")
        checkpoint = self._candidate(
            task,
            state,
            messages,
            elapsed_seconds=state.elapsed_seconds,
            tool_specifications=specifications,
        )
        self._persist_checkpoint(checkpoint)
        state = checkpoint
        self._emit(
            "context.layered_compression.requested",
            task,
            {
                "request_id": request_id,
                "source_request_id": source_id,
                "source_fingerprint": source_fingerprint,
                "source_message_count": source_count,
                "mode": self._pending_context_compaction.mode,
                "candidate_input_tokens": ContextEngine.estimate_messages(messages)
                + ContextEngine.estimate_tools(specifications),
            },
        )
        old_indices = (
            set()
            if self._context_publication is None
            else set(self._context_publication.message_indices)
        )
        root_count = prefix.root_prefix_message_count
        user_inputs = {
            self._present_user_content(task, entry.content, entry.created_at)
            for entry in self._history.list_task_history(task.id, kind="user_input")
            if entry.source_key != "root-goal" and entry.content is not None
        }
        retained_source = [
            message
            for index, message in enumerate(messages[root_count:], root_count)
            if index not in old_indices
            and message.role == "user"
            and message.content in user_inputs
        ]
        publication_kwargs: dict[str, Any] = dict(
            epoch_id=self._pending_context_compaction.target_epoch_id,
            messages=[*messages[:root_count], *retained_source],
            tools=specifications,
            state=execution_state,
            notes=notes,
            environment=environment,
        )

        def persist_intent() -> None:
            self._persist_checkpoint(
                self._candidate(
                    task,
                    state,
                    messages,
                    elapsed_seconds=state.elapsed_seconds,
                    tool_specifications=specifications,
                )
            )

        def validate_response(
            response: ModelResponse, original_request: ProviderRequest, stage: str
        ) -> ModelResponse:
            return self._validate_or_repair_summary(
                task,
                response,
                original_request,
                stage,
                builder,
                publication_kwargs,
                output_limit,
                persist_intent,
            )

        try:
            if bounded:
                response = self._summarize_bounded_history(
                    task,
                    state,
                    messages,
                    specifications,
                    output_limit,
                    summary_target,
                    instruction,
                    validator=validate_response if repair_policy else None,
                )
            else:
                response = self._request_model(task, full_request)
                response = self._commit_provider_response(request_id, response)
                if self._model_calls.account_response(request_id, response):
                    self._emit_compaction_usage(task, full_request, response, "full_source_v1")
            budget_error = self._model_budget_error(task)
            if budget_error is not None:
                raise ProviderError(ProviderErrorKind.BUDGET_EXCEEDED, budget_error)
            if (
                response.usage.input_tokens_reported is False
                or response.usage.output_tokens_reported is False
            ):
                raise CompressionFailure(
                    "compression_usage_unknown", "usage is unknown; continuation paused"
                )
            if response.tool_calls:
                raise CompressionFailure(
                    "summary_schema_invalid", "compression response contains tool calls"
                )
            # The target guides the model. A longer response may use reserved
            # summary headroom up to both the output and publication caps;
            # ContextBuilder still checks the next epoch's admission budget.
            if repair_policy:
                # Bounded final responses are checked inside send, before returning here.
                if not bounded:
                    response = validate_response(response, full_request, "publication_capacity")
                summary = validate_compression_summary(response.content)
            else:
                summary = validate_compression_summary(
                    response.content, max_summary_tokens=min(output_limit, budget.summary_limit)
                )
            next_epoch = publication_kwargs["epoch_id"]
            if (
                self._pending_context_compaction is None
                or next_epoch != self._pending_context_compaction.target_epoch_id
            ):
                raise CheckpointSchemaError("layered compaction target epoch changed")
            compacted = builder.build(
                epoch_id=next_epoch,
                messages=[*messages[:root_count], *retained_source],
                tools=specifications,
                state=execution_state,
                notes=notes,
                environment=environment,
                summary=summary,
            )
            if compacted.decision.action in {"pause", "rebase"}:
                if repair_policy:
                    raise CompressionFailure(
                        "publication_admission_mismatch", compacted.decision.reason
                    )
                raise ValueError(f"compacted context cannot fit: {compacted.decision.reason}")
            if not builder._fits(compacted.messages, specifications):
                raise ContextBudgetError("compacted request exceeds shared admission")
        except (ValueError, ContextBudgetError) as exc:
            if isinstance(exc, CheckpointSchemaError):
                raise
            if repair_policy:
                reason = (
                    exc.reason_code
                    if isinstance(exc, CompressionFailure)
                    else "summary_schema_invalid"
                )
                self._emit(
                    "context.compression.failed",
                    task,
                    {
                        "request_id": request_id,
                        "source_fingerprint": source_fingerprint,
                        "reason_code": reason,
                        "hard": hard,
                        "compression_policy": task.execution.compression_policy,
                    },
                )
            if isinstance(exc, ContextBudgetError) and "usage is unknown" in str(exc):
                raise
            cache.fail_layered_compression(source_fingerprint)
            self._pending_context_compaction = None
            state = self._candidate(
                task,
                state,
                messages,
                elapsed_seconds=state.elapsed_seconds,
                tool_specifications=specifications,
            )
            self._persist_checkpoint(state)
            return continue_or_pause(f"layered compression failed: {exc}")
        cache.fail_layered_compression(source_fingerprint)
        if cache.next_layered_local_epoch_id() != next_epoch:
            raise CheckpointSchemaError("layered compaction target epoch changed")
        cache.commit_layered_local_rebase()
        self._context_publication = compacted.publication
        accepted_response_ref = (
            self._pending_context_compaction.accepted_response_ref
            if self._pending_context_compaction is not None
            else None
        )
        self._pending_context_compaction = None
        self._context_compactions += 1
        updated = self._candidate(
            task,
            state,
            compacted.messages,
            elapsed_seconds=state.elapsed_seconds,
            tool_specifications=specifications,
        )
        self._persist_checkpoint(updated)
        updated = yield ContextInputBoundary(updated)
        final_messages = list(updated.messages)
        self._emit(
            "context.layered_compression.completed",
            task,
            {
                "request_id": request_id,
                "accepted_response_ref": accepted_response_ref,
                "source_fingerprint": source_fingerprint,
                "epoch_id": cache.epoch_id,
                "selected_refs": compacted.selected_refs,
                "omitted_refs": compacted.omitted_refs,
                "token_bill": compacted.token_bill.model_dump(mode="json"),
            },
        )
        return updated, engine.build_append_only(
            final_messages, specifications, max_input_tokens=budget.ordinary_limit
        )

    def _compact_harness_window(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        builder: ContextBuilder,
        execution_state: ExecutionStateV1,
        notes: list[TaskNoteContentV1],
        environment: dict[str, object] | None,
        *,
        hard: bool,
    ) -> Generator[
        ContextInputBoundary, ContextPreparationState, tuple[ContextPreparationState, ContextWindow]
    ]:
        cache = self._prompt_cache
        assert cache is not None and cache.append_only_state is not None
        assert self._history is not None and self._notes is not None
        prefix = cache.append_only_state
        if state.pending_effect_ids or state.pending_provider_request_id is not None:
            raise CheckpointSchemaError("harness compaction requires a complete tool boundary")

        def persist() -> ContextPreparationState:
            candidate = self._candidate(
                task,
                state,
                messages,
                elapsed_seconds=state.elapsed_seconds,
                tool_specifications=specifications,
            )
            self._persist_checkpoint(candidate)
            return candidate

        def continue_or_stop(reason: str) -> tuple[ContextPreparationState, ContextWindow]:
            if hard or not builder._fits(messages, specifications):
                raise ContextBudgetError(reason)
            return state, engine.build_append_only(
                messages,
                specifications,
                max_input_tokens=builder.ordinary_limit,
            )

        intent = self._pending_context_compaction
        if intent is None:
            if (
                prefix.last_submitted_request_id is None
                or prefix.last_submitted_epoch_generation != prefix.epoch_generation
            ):
                return continue_or_stop("harness_no_submitted_source")
            if (
                not hard
                and task.execution.context_budget_policy != "harness_window_v2"
                and prefix.last_compression_attempt_step is not None
                and state.next_step_index - prefix.last_compression_attempt_step < 3
            ):
                return continue_or_stop("harness_soft_backoff")
            if (
                not hard
                and task.execution.context_budget_policy == "harness_window_v2"
                and self._last_harness_compaction is not None
            ):
                previous = self._last_harness_compaction.harness_state
                if previous is not None:
                    baseline = previous.observation.get("after_input_units", 0)
                    current = self._soft_pressure(task, messages, specifications)["raw_input_units"]
                    if current - baseline < min(8192, task.budget.max_context_tokens // 10):
                        return continue_or_stop("harness_checkpoint_growth_backoff")
            output_limit: int | None
            if task.execution.context_budget_policy == "harness_window_v2":
                try:
                    output_limit = self._model_calls.generation_limit(
                        self._policy,
                        task.execution.harness_compaction_max_output_tokens,
                        reserved_output=(
                            self._final_output_reserve(task)
                            if task.execution.exploration_policy == "bounded_v1"
                            and task.budget.max_output_tokens is not None
                            else 0
                        ),
                    )
                except ProviderError as exc:
                    if exc.kind is not ProviderErrorKind.BUDGET_EXCEEDED:
                        raise
                    return continue_or_stop("harness_compaction_output_budget_exhausted")
            else:
                output_limit = self._ordinary_output_limit(task)
            budget = harness.compute_harness_budget(
                task.budget,
                self.provider_binding,
                output_limit or self.provider_binding.generation.max_output_tokens,
                task.execution.harness_summary_mid_units,
                policy=task.execution.context_budget_policy,
                tiers=task.execution.harness_summary_tiers_units,
                ordinary_output_limit=self._ordinary_output_limit(task),
            )
            count = prefix.last_submitted_message_count
            request = ProviderRequest(
                request_id=self._provider_request_id(
                    task,
                    purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                    step_index=state.next_step_index,
                    epoch_generation=self._provider_epoch_generation(cache),
                    input_revision=state.consumed_input_sequence,
                ),
                task_id=task.id,
                purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                step_index=state.next_step_index,
                epoch_generation=prefix.epoch_generation,
                input_revision=state.consumed_input_sequence,
                tools=tuple(specifications),
                messages=(*messages[:count], ModelMessage(role="user", content=budget.instruction)),
                max_output_tokens=budget.output_limit,
            )
            fingerprint = harness.source_hash(
                cache.epoch_id,
                messages,
                request,
                frozen_identity=(
                    {
                        "source_request_id": prefix.last_submitted_request_id,
                        "budget": semantic_hash(task.budget),
                        "config": semantic_hash(task.execution),
                        "G": request.max_output_tokens,
                        "binding": self.provider_binding.fingerprint,
                    }
                    if task.execution.context_budget_policy == "harness_window_v2"
                    else None
                ),
            )
            if prefix.deferred_compression_fingerprint == fingerprint:
                self._emit(
                    "context.compression.suppressed",
                    task,
                    {
                        "source_fingerprint": fingerprint,
                        "source_request_id": prefix.last_submitted_request_id,
                        "reason_code": "harness_failed_source",
                        "hard": hard,
                    },
                )
                return continue_or_stop("harness_failed_source")
            publication_indices = set(
                self._context_publication.message_indices if self._context_publication else ()
            )
            user_refs = harness.user_message_refs(
                messages,
                self._history.list_task_history(task.id, kind="user_input"),
                root_count=prefix.root_prefix_message_count,
                source_count=count,
                publication_indices=publication_indices,
                timestamps=bool(
                    task.execution.context_features
                    and task.execution.context_features.message_timestamps
                ),
            )
            facts = self._facts.execution()
            frozen: HarnessCompactionState | None = HarnessCompactionState(
                todo_policy=task.execution.todo_policy,
                task_notes_policy=task.execution.task_notes_policy,
                request=request,
                request_hash=semantic_hash(request),
                source_request_id=prefix.last_submitted_request_id,
                source_message_count=count,
                messages=tuple(messages),
                root_count=prefix.root_prefix_message_count,
                publication=self._context_publication,
                user_refs=user_refs,
                recent_indices=[],
                execution_state=execution_state,
                notes=[n.model_dump(mode="json") for n in notes],
                environment=environment,
                plan_hash=semantic_hash(
                    {"plan": None if facts.plan is None else facts.plan.model_dump(mode="json")}
                ),
                facts_hash=harness.tool_facts_hash(
                    state.tool_history, live_codec=self._history.continuation_codec
                ),
                config_hash=semantic_hash(task.execution),
                task_budget_hash=semantic_hash(task.budget),
                template_hash=harness.template_hash(
                    task.execution.harness_summary_mid_units,
                    task.execution.harness_summary_tiers_units,
                ),
                authority_hash=self._harness_authority_hash(),
                binding=self.provider_binding,
                budget=budget,
            )
            intent = ContextCompactionIntent(
                request_id=request.request_id,
                source_epoch_id=cache.epoch_id,
                source_fingerprint=fingerprint,
                source_message_count=count,
                history_cursor=self._history.get_history_cursor(task.id),
                target_epoch_id=cache.next_layered_local_epoch_id(),
                hard=hard,
                mode="harness_checkpoint_v1",
                compression_policy="harness_v1",
                harness_state=frozen,
            )
            try:
                intent = harness.prepare_candidate(intent)
                frozen = intent.harness_state
                assert frozen is not None
                request = frozen.request
                budget = frozen.budget
                if not harness.admission(request, frozen, ordinary=False).fits:
                    raise ContextBudgetError("harness_source_admission_failed")
            except ContextBudgetError as exc:
                self._emit(
                    "context.compression.rejected",
                    task,
                    {
                        "request_id": intent.request_id,
                        "source_fingerprint": fingerprint,
                        "reason_code": str(exc).split(":", 1)[0],
                        "diagnostics": getattr(exc, "details", {}),
                        "request_sent": False,
                    },
                )
                if task.execution.context_budget_policy == "harness_window_v2":
                    cache.fail_layered_compression(fingerprint)
                    state = persist()
                return continue_or_stop(str(exc))
            cache.begin_layered_compression(
                step=state.next_step_index,
                request_id=request.request_id,
                source_messages=messages[:count],
                instruction=budget.instruction,
                summary_target_tokens=budget.summary_limit,
                max_output_tokens=budget.output_limit,
            )
            self._pending_context_compaction = intent
            state = persist()
        frozen = intent.harness_state
        if frozen is None:
            raise CheckpointSchemaError("harness compaction state missing")
        current_plan = self._facts.execution().plan
        if (
            frozen.messages != tuple(messages)
            or frozen.request_hash != semantic_hash(frozen.request)
            or frozen.config_hash != semantic_hash(task.execution)
            or frozen.task_budget_hash != semantic_hash(task.budget)
            or frozen.binding != self.provider_binding
            or frozen.authority_hash != self._harness_authority_hash()
            or frozen.template_hash
            != harness.template_hash(
                task.execution.harness_summary_mid_units, task.execution.harness_summary_tiers_units
            )
            or frozen.notes
            != [
                n.model_dump(mode="json")
                for n in self._notes.list_task_notes(task.id, include_archived=True)
            ]
            or frozen.plan_hash
            != semantic_hash(
                {"plan": None if current_plan is None else current_plan.model_dump(mode="json")}
            )
        ):
            raise StateConsistencyError("harness frozen authority changed", task_id=task.id)
        self._emit(
            "context.layered_harness.requested",
            task,
            {
                "request_id": intent.request_id,
                "source_request_id": frozen.source_request_id,
                "source_message_count": frozen.source_message_count,
                "frozen_capacity": {
                    "C": frozen.budget.ordinary_limit,
                    "P": frozen.budget.instruction_reserve,
                    "G": frozen.budget.output_limit,
                    "S": frozen.budget.safety_units,
                    "M": frozen.binding.capabilities.context_window_tokens,
                    "W": frozen.budget.single_window_limit,
                },
                "effective_tiers": frozen.budget.tiers,
                "unsent_message_count": len(messages) - frozen.source_message_count,
                "information_mode": "layered_v1",
                "compression_policy": "harness_v1",
            },
        )

        def failed(reason: str) -> tuple[ContextPreparationState, ContextWindow]:
            nonlocal state
            cache.fail_layered_compression(intent.source_fingerprint)
            self._pending_context_compaction = None
            state = persist()
            self._emit(
                "context.compression.failed",
                task,
                {
                    "request_id": intent.request_id,
                    "reason_code": reason,
                    "hard": hard,
                    "information_mode": "layered_v1",
                    "compression_policy": "harness_v1",
                },
            )
            return continue_or_stop(f"harness compression failed: {reason}")

        try:
            response = self._request_model(task, frozen.request)
            response = self._commit_provider_response(intent.request_id, response)
            if self._model_calls.account_response(intent.request_id, response):
                self._emit_compaction_usage(task, frozen.request, response, "harness_checkpoint_v1")
            if (
                response.usage.input_tokens_reported is not True
                or response.usage.output_tokens_reported is not True
            ):
                raise ProviderError(
                    ProviderErrorKind.BUDGET_EXCEEDED,
                    "compression usage unknown",
                    usage_unknown=True,
                )
            error = self._model_budget_error(task)
            if error is not None:
                raise ProviderError(ProviderErrorKind.BUDGET_EXCEEDED, error)
            accepted, result = harness.accept_response(intent, response)
        except ProviderError as exc:
            if exc.usage_unknown or exc.kind not in {
                ProviderErrorKind.RATE_LIMIT,
                ProviderErrorKind.CONNECTION,
                ProviderErrorKind.TIMEOUT,
                ProviderErrorKind.TRUNCATED,
                ProviderErrorKind.STRUCTURED_OUTPUT_INVALID,
                ProviderErrorKind.REFUSAL,
            }:
                raise
            self._model_calls.account_attempts(intent.request_id)
            return failed(exc.kind.value)
        except ValueError as exc:
            return failed(str(exc))
        if frozen.authority_hash != self._harness_authority_hash():
            raise StateConsistencyError("harness publication authority changed", task_id=task.id)
        # Persist acceptance before the publication transaction, using the same receipt ledger.
        self._pending_context_compaction = accepted
        state = persist()
        cache.fail_layered_compression(intent.source_fingerprint)
        if cache.next_layered_local_epoch_id() != intent.target_epoch_id:
            raise CheckpointSchemaError("harness target epoch changed")
        cache.commit_layered_local_rebase()
        self._context_publication = result.publication
        self._pending_context_compaction = None
        self._last_harness_compaction = accepted
        self._context_compactions += 1
        updated = self._candidate(
            task,
            state,
            result.messages,
            elapsed_seconds=state.elapsed_seconds,
            tool_specifications=specifications,
        )
        self._persist_checkpoint(updated)
        updated = yield ContextInputBoundary(updated)
        assert accepted.harness_state is not None
        self._emit(
            "context.layered_harness.completed",
            task,
            {
                **accepted.harness_state.observation,
                "request_id": intent.request_id,
                "epoch_id": intent.target_epoch_id,
                "token_bill": result.token_bill.model_dump(mode="json"),
                "accepted_response_ref": accepted.accepted_response_ref,
            },
        )
        return updated, engine.build_append_only(
            list(updated.messages),
            specifications,
            max_input_tokens=frozen.budget.ordinary_limit,
        )

    def _harness_authority_hash(self) -> str:
        authority = self._facts.authority()
        return semantic_hash(
            {
                "policy": authority["policy"],
                "rules": authority["rules"],
                "tools": [t.model_dump(mode="json") for t in authority["tools"]],
            }
        )

    def _validate_or_repair_summary(
        self,
        task: ContextTurnInput,
        response: ModelResponse,
        original_request: ProviderRequest,
        stage: str,
        builder: ContextBuilder,
        publication_kwargs: dict[str, Any],
        output_limit: int,
        persist: Callable[[], None],
    ) -> ModelResponse:
        """One durable repair identity shared by all stages of this compaction."""
        intent = self._pending_context_compaction
        if intent is None:
            raise CheckpointSchemaError("summary validation requires intent")

        def measure(value: ModelResponse) -> SummaryMeasurement:
            assert intent is not None
            if (
                value.usage.input_tokens_reported is not True
                or value.usage.output_tokens_reported is not True
            ):
                raise CompressionFailure("compression_usage_unknown")
            if value.tool_calls or value.finish_reason in {"length", "max_tokens"}:
                raise CompressionFailure("summary_schema_invalid", "tools or truncated response")
            try:
                if stage == "segment_capacity":
                    measured = measure_summary(
                        value.content,
                        epoch_id=intent.target_epoch_id,
                        limit=builder.summary_cap,
                        segment=True,
                    )
                else:
                    measured, _ = check_publication(builder, value.content, **publication_kwargs)
            except ValueError as exc:
                raise CompressionFailure("summary_schema_invalid", str(exc)) from exc
            self._emit(
                "context.compression.validation",
                task,
                {
                    **measured.model_dump(exclude={"normalized_summary"}),
                    "stage": stage,
                    "request_id": value.request_id or original_request.request_id,
                    "source_fingerprint": intent.source_fingerprint,
                    "compression_policy": intent.compression_policy,
                    "provider_output_tokens": value.usage.output_tokens,
                },
            )
            return measured

        measured = measure(response)
        if measured.reason_code == "within_budget":
            return response.model_copy(update={"content": measured.normalized_summary})
        if measured.reason_code == "mandatory_context_overflow":
            raise CompressionFailure(measured.reason_code)
        original_ref = f"provider-response:{original_request.request_id}"
        if intent.repair_state != "unused" and intent.repair_original_ref != original_ref:
            raise CompressionFailure("summary_repair_exhausted", stage)
        if intent.repair_state == "failed":
            raise CompressionFailure("summary_repair_exhausted", stage)
        if intent.repair_request is None:
            empty = json.dumps(
                {
                    **{
                        key: []
                        for key in (
                            "constraints",
                            "paths",
                            "decisions",
                            "failures",
                            "tests",
                            "unfinished",
                        )
                    },
                    "next_step": "",
                }
            )
            minimum = measure_summary(
                empty,
                epoch_id=intent.target_epoch_id,
                limit=measured.allowed_estimated_units,
                segment=stage == "segment_capacity",
            )
            target = min(512, measured.allowed_estimated_units)
            empty_fits = (
                stage == "segment_capacity"
                or check_publication(builder, empty, **publication_kwargs)[0].reason_code
                == "within_budget"
            )
            if minimum.reason_code != "within_budget" or not empty_fits:
                raise CompressionFailure("repair_budget_unavailable", "no summary capacity")
            payload = {
                "quoted_summary": measured.normalized_summary,
                "source_fingerprint": intent.source_fingerprint,
                "source_refs": [original_ref, *intent.selected_refs],
                "history_cursor": intent.history_cursor,
                "measurement": measured.model_dump(exclude={"normalized_summary"}),
                "target_local_units": target,
            }
            repair = original_request.model_copy(
                update={
                    "request_id": "compression-repair-"
                    + hashlib.sha256(intent.request_id.encode()).hexdigest(),
                    "compression_part": "repair",
                    "tools": (),
                    "max_output_tokens": output_limit,
                    "messages": (
                        ModelMessage(role="system", content=REPAIR_INSTRUCTION),
                        ModelMessage(
                            role="user",
                            content=json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        ),
                    ),
                }
            )
            admission = admit_context(
                repair,
                self.provider_binding,
                task_input_limit=task.budget.max_context_tokens,
                safety_units=context_safety_units(self.provider_binding),
            )
            final_reserve = (
                self._final_output_reserve(task)
                if task.execution.exploration_policy == "bounded_v1"
                else 0
            )
            if (
                not admission.fits
                or (
                    task.budget.max_output_tokens is not None
                    and self.model_accounting.output_tokens + output_limit + final_reserve
                    > task.budget.max_output_tokens
                )
                or self._model_budget_error(task) is not None
            ):
                raise CompressionFailure("repair_budget_unavailable", "request reservation")
            intent = intent.model_copy(
                update={
                    "repair_state": "prepared",
                    "repair_request": repair,
                    "repair_original_ref": original_ref,
                    "repair_stage": stage,
                    "repair_input_fingerprint": ContinuationCodec.input_digest(
                        repair.model_dump(mode="json")
                    ),
                    "repair_measurement": measured.model_dump(exclude={"normalized_summary"}),
                }
            )
            self._pending_context_compaction = intent
            persist()
            self._emit(
                "context.compression.repair_prepared",
                task,
                {
                    "request_id": repair.request_id,
                    "source_fingerprint": intent.source_fingerprint,
                    "compression_part": "repair",
                    "repair_state": "prepared",
                },
            )
        assert intent.repair_request is not None
        repair = intent.repair_request
        if (
            ContinuationCodec.input_digest(repair.model_dump(mode="json"))
            != intent.repair_input_fingerprint
        ):
            raise CheckpointSchemaError("frozen repair request changed")
        try:
            repaired = self._request_model(task, repair)
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.BUDGET_EXCEEDED and not exc.usage_unknown:
                raise CompressionFailure("repair_budget_unavailable", str(exc)) from exc
            raise
        repaired = self._commit_provider_response(repair.request_id, repaired)
        if self._model_calls.account_response(repair.request_id, repaired):
            self._emit_compaction_usage(task, repair, repaired, "summary_repair_v1")
        intent = intent.model_copy(update={"repair_state": "committed"})
        self._pending_context_compaction = intent
        persist()
        if self._model_budget_error(task) is not None:
            raise CompressionFailure(
                "repair_budget_unavailable", "reported usage exceeds trial budget"
            )
        checked = measure(repaired)
        if checked.reason_code != "within_budget":
            self._pending_context_compaction = intent.model_copy(update={"repair_state": "failed"})
            persist()
            raise CompressionFailure("summary_repair_exhausted", checked.reason_code)
        self._pending_context_compaction = intent.model_copy(
            update={"accepted_response_ref": f"provider-response:{repair.request_id}"}
        )
        persist()
        return repaired.model_copy(update={"content": checked.normalized_summary})

    def _summarize_bounded_history(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        output_limit: int,
        summary_target: int,
        instruction: str,
        validator: Callable[[ModelResponse, ProviderRequest, str], ModelResponse] | None = None,
    ) -> ModelResponse:
        """Persist each independently admitted slice; replay receipts using the same ledger."""
        intent = self._pending_context_compaction
        if intent is None or self._history is None:
            raise CheckpointSchemaError("bounded compaction needs its durable intent")

        def make_request(suffix: str, text: str) -> ProviderRequest:
            assert intent is not None
            return ProviderRequest(
                request_id=f"{intent.request_id}-{suffix}",
                task_id=task.id,
                compression_part=suffix if suffix != "slice" else "segment-0",
                purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                step_index=state.next_step_index,
                epoch_generation=state.cache_epoch_state.generation
                if state.cache_epoch_state
                else 0,
                input_revision=state.consumed_input_sequence,
                tools=(),
                max_output_tokens=min(2048, output_limit),
                messages=(
                    ModelMessage(role="system", content=BOUNDED_HISTORY_INSTRUCTION + instruction),
                    ModelMessage(role="user", content=text),
                ),
            )

        def persist() -> None:
            self._persist_checkpoint(
                self._candidate(
                    task,
                    state,
                    messages,
                    elapsed_seconds=state.elapsed_seconds,
                    tool_specifications=specifications,
                )
            )

        def fits(text: str) -> bool:
            return admit_context(
                make_request("slice", text),
                self.provider_binding,
                task_input_limit=task.budget.max_context_tokens,
                safety_units=context_safety_units(self.provider_binding),
            ).fits

        if not intent.segment_requests:
            entries = [
                entry
                for entry in self._history.list_task_history(task.id)
                if entry.sequence <= intent.history_cursor
            ]
            records = history_records(messages, entries)
            pieces = slice_history(
                records,
                lambda text: fits(
                    "Fragment 0/4; source character range " + "0" * 80 + "; quoted data:\n" + text
                ),
            )
            source_ranges = []
            cursor = 0
            for piece in pieces:
                source_ranges.append((cursor, cursor + len(piece)))
                cursor += len(piece)
            requests = [
                make_request(
                    f"segment-{index}",
                    f"Fragment {index + 1}/{len(pieces)}; "
                    f"source character range {source_ranges[index]}; quoted data:\n{piece}",
                )
                for index, piece in enumerate(pieces)
            ]
            for request in requests:
                admission = admit_context(
                    request,
                    self.provider_binding,
                    task_input_limit=task.budget.max_context_tokens,
                    safety_units=context_safety_units(self.provider_binding),
                )
                if not admission.fits:
                    raise ContextBudgetError("bounded segment cannot fit before freezing")
            intent = intent.model_copy(
                update={
                    "segment_requests": requests,
                    "segment_source_ranges": source_ranges,
                    "segment_fingerprints": [
                        ContinuationCodec.input_digest(request.model_dump(mode="json"))
                        for request in requests
                    ],
                }
            )
            self._pending_context_compaction = intent
            persist()
            self._emit(
                "context.bounded_history.frozen",
                task,
                {
                    "source_fingerprint": intent.source_fingerprint,
                    "history_cursor": intent.history_cursor,
                    "source_message_count": intent.source_message_count,
                    "source_ranges": intent.segment_source_ranges,
                    "segment_fingerprints": intent.segment_fingerprints,
                    "request_ids": [request.request_id for request in intent.segment_requests],
                },
            )

        def send(request: ProviderRequest) -> ModelResponse:
            assert intent is not None
            response = self._request_model(task, request)
            response = self._commit_provider_response(request.request_id, response)
            if self._model_calls.account_response(request.request_id, response):
                self._emit_compaction_usage(task, request, response, "bounded_history_v1")
            if (
                response.usage.input_tokens_reported is False
                or response.usage.output_tokens_reported is False
            ):
                raise CompressionFailure(
                    "compression_usage_unknown", "usage is unknown; continuation paused"
                )
            if response.tool_calls:
                raise CompressionFailure(
                    "summary_schema_invalid", "bounded compression response contains tool calls"
                )
            if validator is not None:
                stage = (
                    "publication_capacity"
                    if request.compression_part == "merge" or len(intent.segment_requests) == 1
                    else "segment_capacity"
                )
                response = validator(response, request, stage)
            else:
                validate_compression_summary(response.content, max_summary_tokens=output_limit)
            error = self._model_budget_error(task)
            if error is not None:
                raise ProviderError(ProviderErrorKind.BUDGET_EXCEEDED, error)
            return response

        summaries = []
        for index, request in enumerate(intent.segment_requests):
            if (
                ContinuationCodec.input_digest(request.model_dump(mode="json"))
                != intent.segment_fingerprints[index]
            ):
                raise CheckpointSchemaError("bounded segment fingerprint changed")
            response = send(request)
            intent = self._pending_context_compaction
            assert intent is not None
            summaries.append(response)
            ref = f"provider-response:{request.request_id}"
            if ref not in intent.response_refs:
                intent = intent.model_copy(update={"response_refs": [*intent.response_refs, ref]})
                self._pending_context_compaction = intent
                persist()
            self._emit(
                "context.bounded_segment.committed",
                task,
                {
                    "request_id": request.request_id,
                    "segment": index,
                    "mode": intent.mode,
                    "source_fingerprint": intent.source_fingerprint,
                },
            )
        if len(summaries) == 1:
            return summaries[0]
        if intent.merge_request is None:
            merge = make_request(
                "merge",
                "Merge all quoted segment summaries in order:\n"
                + json.dumps([response.content for response in summaries], ensure_ascii=False),
            )
            admission = admit_context(
                merge,
                self.provider_binding,
                task_input_limit=task.budget.max_context_tokens,
                safety_units=context_safety_units(self.provider_binding),
            )
            if not admission.fits:
                if validator is not None:
                    raise CompressionFailure("merge_input_overflow")
                raise ContextBudgetError("bounded history merge request cannot fit")
            intent = intent.model_copy(update={"merge_request": merge})
            self._pending_context_compaction = intent
            persist()
        assert intent.merge_request is not None
        response = send(intent.merge_request)
        intent = self._pending_context_compaction
        assert intent is not None and intent.merge_request is not None
        ref = f"provider-response:{intent.merge_request.request_id}"
        if ref not in intent.response_refs:
            intent = intent.model_copy(update={"response_refs": [*intent.response_refs, ref]})
            self._pending_context_compaction = intent
            persist()
        return response

    def _emit_compaction_usage(
        self, task: ContextTurnInput, request: ProviderRequest, response: ModelResponse, mode: str
    ) -> None:
        self._emit(
            "context.compression.usage",
            task,
            {
                "request_id": request.request_id,
                "mode": mode,
                "compression_part": request.compression_part,
                "independent_request": mode == "bounded_history_v1",
                "usage": response.usage.model_dump(mode="json"),
            },
        )
