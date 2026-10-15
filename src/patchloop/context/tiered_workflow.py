"""Existing tiered workflow; uses the context owner and narrow ports."""

from __future__ import annotations

import json
from typing import Any, Never

from patchloop.context import (
    ContextBudgetError,
    ContextEngine,
    ContextWindow,
    summary_evidence,
    tiered,
)
from patchloop.context.builder import ContextBuilder
from patchloop.context.compaction import (
    CompressionFailure,
    history_records,
)
from patchloop.context.history import HistoryEntry
from patchloop.context.models import (
    ContextCompactionIntent,
    ExecutionStateV1,
    TieredCompactionState,
)
from patchloop.context.presentation import (
    project_execution_facts,
    semantic_hash,
)
from patchloop.context.runtime_contracts import (
    ContextPreparationState,
    ContextTurnInput,
)
from patchloop.context.workflow_contracts import ContextWorkflowHost
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence_contracts import (
    CheckpointSchemaError,
    ProviderAttemptStatus,
    ProviderUsageStatus,
    TieredPublicationConflict,
)
from patchloop.prompt_cache.coordinator import (
    PrefixBudget,
)
from patchloop.providers.base import (
    ModelMessage,
    ProviderRequest,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.context_budget import (
    admit_context,
    context_safety_units,
    projection_units,
    window_budget,
)
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import (
    ProviderError,
    ProviderErrorKind,
)


class TieredWorkflow(ContextWorkflowHost):
    def _compact_tiered_window(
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
    ) -> tuple[ContextPreparationState, ContextWindow]:
        """Durable, bounded independent dialogue; every call uses the existing receipt ledger."""
        if task.execution.context_retention_policy == "uncompressed_v1":
            raise ContextBudgetError("uncompressed_v1 forbids history compaction")
        cache, store = self._prompt_cache, self._history
        config = task.execution.tiered_compaction
        if cache is None or cache.append_only_state is None or store is None or config is None:
            raise CheckpointSchemaError("tiered compaction requires durable layered state")
        if state.pending_effect_ids or state.pending_provider_request_id is not None:
            raise CheckpointSchemaError("tiered compaction requires a complete tool boundary")
        if self._notes is None:
            raise CheckpointSchemaError("tiered compaction requires a notes port")
        framework = config.prompt_version == "fragment_compaction_v1"
        source_hash = semantic_hash(
            {
                "epoch": cache.epoch_id,
                "messages": [m.model_dump(mode="json") for m in messages],
                "tools": [t.model_dump(mode="json") for t in specifications],
            }
        )
        snapshot_hash = self._tiered_current_snapshot(task, environment)
        intent = self._pending_context_compaction
        if framework and intent is None:
            for previous in (self._last_tiered_compaction, self._last_context_reduction):
                if previous is None or previous.target_epoch_id != cache.epoch_id:
                    continue
                prior = previous.tiered_state
                if prior is None or prior.config != config:
                    continue
                request = prior.requests[0].request if prior.requests else None
                step_index = (
                    request.step_index if request else (prior.partition or {}).get("step_index")
                )
                revision = (
                    request.input_revision
                    if request
                    else (prior.partition or {}).get("input_revision")
                )
                if (
                    step_index == state.next_step_index
                    and revision == state.consumed_input_sequence
                ):
                    self._emit(
                        "context.compression.failed",
                        task,
                        {
                            "request_id": previous.request_id,
                            "reason_code": "context_no_progress",
                            "compression_policy": "tiered_summary_v1",
                            "source_fingerprint": source_hash,
                            "request_sent": False,
                        },
                    )
                    raise CompressionFailure("context_no_progress")
        if (
            framework
            and intent is not None
            and intent.tiered_state is not None
            and intent.tiered_state.publication_kind == "history_reduction"
        ):
            return self._commit_history_reduction(
                task, state, specifications, engine, budget, intent
            )
        if intent is None:
            target = cache.next_layered_local_epoch_id()
            prefix = cache.append_only_state
            old_indices = set(
                []
                if self._context_publication is None
                else self._context_publication.message_indices
            )
            source_history = self._tiered_source_history(task)
            user_inputs = {
                self._present_user_content(task, e.content, e.created_at)
                for e in source_history
                if e.kind == "user_input" and e.source_key != "root-goal" and e.content is not None
            }
            # These are runtime control messages, not historical task facts. Keep
            # the active instruction through an epoch change and budget it as input.
            exploration = state.exploration_state
            for message in messages:
                if message.role != "user":
                    continue
                if (
                    exploration.get("finalization_pending")
                    and message.content.startswith("Finalization required")
                ) or (
                    exploration.get("completion_review_done")
                    and message.content.startswith("Completion review (")
                ):
                    user_inputs.add(message.content)
            root_count = prefix.root_prefix_message_count
            retained = [
                m
                for i, m in enumerate(messages[root_count:], root_count)
                if i not in old_indices and m.role == "user" and m.content in user_inputs
            ]
            partition = None
            if budget.window_budget is not None:
                from patchloop.context.compaction import partition_history

                required = {
                    i
                    for i, m in enumerate(messages)
                    if i >= root_count
                    and i not in old_indices
                    and m.role == "user"
                    and m.content in user_inputs
                }
                partition = partition_history(
                    messages,
                    root_count=root_count,
                    required_indices=required,
                    target=budget.window_budget.L,
                )
                retained = [messages[i] for i in partition["retained_verbatim"]]
            layout = builder.build(
                epoch_id=target,
                messages=[*messages[:root_count], *retained],
                tools=specifications,
                state=execution_state,
                notes=notes,
                environment=environment,
            )
            capacity = tiered.publication_capacity(
                builder, layout, specifications, config, self.provider_binding
            )
            if partition is not None:
                assert budget.window_budget is not None
                layout_operations = []
                while (
                    "large" not in capacity["available_tiers"]
                    if framework and config.publication_policy != "task_digest_v3"
                    else not capacity["available_tiers"]
                ) and len(partition["tail_groups"]) > (0 if framework else 1):
                    layout_operations.append("move_oldest_tail_group_to_summary")
                    partition = partition_history(
                        messages,
                        root_count=root_count,
                        required_indices=required,
                        target=budget.window_budget.L,
                        tail_group_limit=len(partition["tail_groups"]) - 1,
                    )
                    retained = [messages[i] for i in partition["retained_verbatim"]]
                    layout = builder.build(
                        epoch_id=target,
                        messages=[*messages[:root_count], *retained],
                        tools=specifications,
                        state=execution_state,
                        notes=notes,
                        environment=environment,
                    )
                    capacity = tiered.publication_capacity(
                        builder, layout, specifications, config, self.provider_binding
                    )
            cursor = max((e.sequence for e in source_history), default=0)
            if framework and partition is not None:
                for omit_environment in (False, True):
                    if (
                        capacity["available_tiers"]
                        if config.publication_policy == "task_digest_v3"
                        else "large" in capacity["available_tiers"]
                    ):
                        break
                    layout_operations.append(
                        "omit_environment" if omit_environment else "omit_note_bodies"
                    )
                    layout = builder.build(
                        epoch_id=target,
                        messages=[*messages[:root_count], *retained],
                        tools=specifications,
                        state=execution_state,
                        notes=notes,
                        environment=None if omit_environment else environment,
                        omit_note_bodies=True,
                    )
                    capacity = tiered.publication_capacity(
                        builder, layout, specifications, config, self.provider_binding
                    )
                partition["layout_operations"] = layout_operations

            def fail_preparation(reason: str, detail: str) -> Never:
                frozen = TieredCompactionState(
                    config=config,
                    config_hash=semantic_hash(config.model_dump(mode="json")),
                    template_hash=tiered.template_hash(config),
                    snapshot_hash=snapshot_hash,
                    layout_hash=semantic_hash(layout.model_dump(mode="json")),
                    capacity_hash=semantic_hash(capacity),
                    binding_fingerprint=self.provider_binding.fingerprint,
                    layout=layout,
                    capacity=capacity,
                    available_tiers=capacity["available_tiers"],
                    window_budget=budget.window_budget,
                    partition=partition,
                    partition_hash=semantic_hash(partition) if partition is not None else None,
                    phase="terminal",
                    terminal_reason=reason,
                    last_failure={"stage": "preparation", "detail": detail, "request_sent": False},
                )
                failed = ContextCompactionIntent(
                    request_id=self._provider_request_id(
                        task,
                        purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                        step_index=state.next_step_index,
                        epoch_generation=self._provider_epoch_generation(cache),
                        input_revision=state.consumed_input_sequence,
                    ),
                    source_epoch_id=cache.epoch_id,
                    source_fingerprint=source_hash,
                    source_message_count=len(messages),
                    history_cursor=cursor,
                    target_epoch_id=target,
                    hard=hard,
                    compression_policy="tiered_summary_v1",
                    mode="tiered_dialogue_v1",
                    tiered_state=frozen,
                )
                self._pending_context_compaction = failed
                self._persist_checkpoint(
                    state.model_copy(update={"pending_context_compaction": failed})
                )
                self._emit(
                    "context.compression.failed",
                    task,
                    {
                        "request_id": failed.request_id,
                        "reason_code": reason,
                        "compression_policy": "tiered_summary_v1",
                        "last_failure": frozen.last_failure,
                    },
                )
                raise CompressionFailure(reason, detail)

            if framework and config.history_reduction == "none" and not capacity["available_tiers"]:
                fail_preparation("compaction_layout_unfit", json.dumps(capacity))
            old_cursor = (
                0
                if self._context_publication is None
                else self._context_publication.compaction_cursor
            )
            entries = [e for e in source_history if old_cursor < e.sequence <= cursor]
            evidence_state = None
            fragment_state = None
            reduction_plan = None
            if framework:
                from patchloop.context import fragments as fragment_evidence
                from patchloop.context.reduction import (
                    ContextReductionState,
                    can_commit_reduction,
                    plan_reduction,
                    reduction_probe_report,
                )

                try:
                    sources = fragment_evidence.freeze_fragment_sources(
                        messages,
                        source_history,
                        task_id=task.id,
                        next_messages=layout.messages,
                        partition=partition,
                        project_prior_facts=config.publication_policy == "task_digest_v3",
                        preserve_path_index=config.reference_index_policy == "lookup_paths_v2",
                    )
                except ValueError as exc:
                    fail_preparation("state_consistency", str(exc))
                sources = [
                    source
                    for source in sources
                    if source.origin.get("disposition") != "independent_layer"
                ]
                try:
                    catalog, fragments = fragment_evidence.build_catalog(task.id, sources)
                except ValueError as exc:
                    fail_preparation("evidence_storage_unavailable", str(exc))
                assert budget.window_budget is not None
                reduction_request = ProviderRequest(
                    request_id="reduction",
                    task_id=task.id,
                    step_index=state.next_step_index,
                    purpose=ProviderRequestPurpose.AGENT_STEP,
                    messages=tuple(messages),
                    tools=tuple(specifications),
                    max_output_tokens=budget.window_budget.G,
                )
                reduction_plan = plan_reduction(
                    reduction_request, config, catalog, fragments, sources
                )
                readable_ids = {
                    entry.alias
                    for entry in catalog.entries
                    if next(s for s in sources if s.source_id == entry.source_id).readable
                }
                summarized_ids = {
                    entry.alias
                    for entry in catalog.entries
                    if partition is None or entry.source_index in partition["summarized"]
                }
                allowed = set(reduction_plan.kept_ids) & readable_ids & summarized_ids
                fragment_state = fragment_evidence.FragmentEvidenceState(
                    render_version=(
                        "lookup_paths_v6"
                        if config.reference_index_policy == "lookup_paths_v2"
                        else "lookup_links_v5"
                        if config.reference_index_policy == "lookup_v1"
                        else "compact_links_v4"
                        if config.publication_policy in {"task_digest_v2", "task_digest_v3"}
                        else fragment_evidence.SUMMARY_RENDER_VERSION
                    ),
                    catalog=catalog,
                    fragments=fragments,
                    sources=sources,
                    allowed_evidence_ids=[
                        entry.alias for entry in catalog.entries if entry.alias in allowed
                    ],
                )
                try:
                    store.store_evidence_catalog(
                        task.id, catalog, fragments, sources, lease_guard=self._lease_guard()
                    )
                except ValueError as exc:
                    fail_preparation("evidence_storage_unavailable", str(exc))
                self._emit(
                    "context.framework.prepared",
                    task,
                    {
                        "request_id": self._provider_request_id(
                            task,
                            purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                            step_index=state.next_step_index,
                            epoch_generation=self._provider_epoch_generation(cache),
                            input_revision=state.consumed_input_sequence,
                        ),
                        "prompt_version": config.prompt_version,
                        "source_fingerprint": source_hash,
                        "policy": config.history_reduction,
                        "generation_mode": config.generation_mode,
                        "original_units": reduction_plan.original_units,
                        "reduced_units": reduction_plan.candidate_units,
                        "reduction_version": reduction_plan.schema_version,
                        **reduction_probe_report(reduction_plan),
                        "original_body_units": reduction_plan.original_body_units,
                        "retained_body_units": reduction_plan.retained_body_units,
                        "omitted_ids": reduction_plan.omitted_ids,
                        "first_changed_message": reduction_plan.first_changed_message,
                    },
                )
                reduced_request = reduction_request.model_copy(
                    update={"messages": tuple(reduction_plan.messages)}
                )
                reduced_admission = self._admit_request(task, reduced_request)
                if can_commit_reduction(
                    config,
                    original_units=reduction_plan.original_units,
                    candidate_units=reduced_admission.estimated_input_tokens,
                    trigger_units=budget.window_budget.C,
                    admission_fits=reduced_admission.fits,
                    integrity_valid=True,
                ):
                    assert self._context_publication is not None
                    from patchloop.context.models import LayeredBudgetDecision

                    publication = self._context_publication.model_copy(
                        update={
                            "epoch_id": target,
                            "publication_kind": "history_reduction",
                            "compaction_cursor": cursor,
                            "selected_tier": None,
                            "summary_limit_local_units": None,
                            "accepted_response_ref": None,
                        }
                    )
                    reduced_layout = layout.model_copy(
                        update={
                            "messages": reduction_plan.messages,
                            "publication": publication,
                            "decision": LayeredBudgetDecision(
                                action="continue",
                                reason="history_reduction",
                                candidate_input_tokens=reduced_admission.estimated_input_tokens,
                                ordinary_limit=budget.ordinary_limit,
                            ),
                        }
                    )
                    reduction_state = ContextReductionState(
                        source_hash=source_hash,
                        candidate_hash=semantic_hash(
                            [m.model_dump(mode="json") for m in reduction_plan.messages]
                        ),
                        policy=config.history_reduction,
                        source_epoch_id=cache.epoch_id,
                        target_epoch_id=target,
                        original_units=reduction_plan.original_units,
                        candidate_units=reduced_admission.estimated_input_tokens,
                        first_changed_message=reduction_plan.first_changed_message,
                    )
                    reduced_tier = TieredCompactionState(
                        publication_kind="history_reduction",
                        phase="accepted",
                        reduction_state=reduction_state,
                        reduction_plan=reduction_plan,
                        reduction_plan_hash=reduction_plan.plan_hash,
                        fragment_state=fragment_state,
                        evidence_catalog_ref=catalog.history_ref,
                        config=config,
                        config_hash=semantic_hash(config.model_dump(mode="json")),
                        template_hash=tiered.template_hash(config),
                        snapshot_hash=snapshot_hash,
                        notes_snapshot_hash=semantic_hash(
                            {
                                "notes": [
                                    n.model_dump(mode="json")
                                    for n in self._notes.list_task_notes(
                                        task.id, include_archived=True
                                    )
                                ]
                            }
                        ),
                        layout=reduced_layout,
                        layout_hash=semantic_hash(reduced_layout.model_dump(mode="json")),
                        capacity=capacity,
                        capacity_hash=semantic_hash(capacity),
                        available_tiers=[],
                        binding_fingerprint=self.provider_binding.fingerprint,
                        window_budget=budget.window_budget,
                        partition={
                            "execution_hash": semantic_hash(task.execution),
                            "environment": environment,
                            "step_index": state.next_step_index,
                            "input_revision": state.consumed_input_sequence,
                        },
                    )
                    reduction_intent = ContextCompactionIntent(
                        request_id=self._provider_request_id(
                            task,
                            purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                            step_index=state.next_step_index,
                            epoch_generation=self._provider_epoch_generation(cache),
                            input_revision=state.consumed_input_sequence,
                        ),
                        source_epoch_id=cache.epoch_id,
                        source_fingerprint=source_hash,
                        source_message_count=len(messages),
                        history_cursor=cursor,
                        target_epoch_id=target,
                        hard=hard,
                        compression_policy="tiered_summary_v1",
                        mode="tiered_dialogue_v1",
                        tiered_state=reduced_tier,
                    )
                    self._pending_context_compaction = reduction_intent
                    prepared_checkpoint = state.model_copy(
                        update={
                            "pending_context_compaction": reduction_intent,
                        }
                    )
                    self._persist_checkpoint(prepared_checkpoint)
                    return self._commit_history_reduction(
                        task, prepared_checkpoint, specifications, engine, budget, reduction_intent
                    )
                if not capacity["available_tiers"]:
                    fail_preparation("compaction_layout_unfit", json.dumps(capacity))
                records = [
                    json.dumps(
                        {
                            **record,
                            **(
                                {
                                    "visible_text": reduction_plan.rendered_bodies[record["id"]],
                                    "log_folds": reduction_plan.log_folds[record["id"]],
                                    "presentation": "deterministic_log_fold_v1",
                                }
                                if record["id"] in reduction_plan.rendered_bodies
                                else {}
                            ),
                        },
                        ensure_ascii=False,
                    )
                    for record in fragment_evidence.visible_catalog_records(
                        catalog, fragments, allowed
                    )
                ]
            if config.prompt_version in {
                summary_evidence.PROMPT_VERSION,
                "tiered_compaction_evidence_v2",
            }:
                try:
                    evidence_state = summary_evidence.freeze_sources(
                        messages,
                        source_history,
                        task_id=self._tiered_history_task_id(task),
                        next_messages=layout.messages,
                        notes=notes,
                        partition=partition,
                    )
                    evidence_state = evidence_state.model_copy(
                        update={
                            "authority_hash": self._tiered_authority_hash(task),
                        }
                    )
                except ValueError as exc:
                    raise CompressionFailure("state_consistency", str(exc)) from exc
                records = summary_evidence.source_records(evidence_state)
            elif not framework:
                records = history_records(messages, entries, include_publications=True)
            dialogue = (
                ModelMessage(role="system", content=tiered.system_instruction(config)),
                ModelMessage(
                    role="user",
                    content=tiered.SOURCE_PREFIX
                    + "\n".join(records)
                    + tiered.SOURCE_SUFFIX
                    + json.dumps(
                        {
                            "history_cursor": cursor,
                            "source_fingerprint": source_hash,
                            "independent_state": execution_state.model_dump(mode="json"),
                            **(
                                {"task_goal": task.goal}
                                if config.publication_policy in {"task_digest_v2", "task_digest_v3"}
                                else {}
                            ),
                            "independent_notes": (
                                [{"ref": n.ref} for n in notes]
                                if evidence_state is not None or fragment_state is not None
                                else [n.model_dump(mode="json") for n in notes]
                            ),
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                ),
            )
            if partition is not None:
                assert budget.window_budget is not None
                probe = ProviderRequest(
                    request_id="before",
                    task_id=task.id,
                    step_index=state.next_step_index,
                    purpose=ProviderRequestPurpose.AGENT_STEP,
                    messages=tuple(messages),
                    tools=tuple(specifications),
                    max_output_tokens=budget.window_budget.G,
                )
                partition["execution_hash"] = semantic_hash(task.execution)
                partition["input_before"] = projection_units(
                    probe, version=budget.window_budget.estimator_version
                )[0]
            tier_state = TieredCompactionState(
                window_budget=budget.window_budget,
                partition=partition,
                partition_hash=semantic_hash(partition) if partition is not None else None,
                evidence_state=evidence_state,
                fragment_state=fragment_state,
                reduction_plan=reduction_plan,
                reduction_plan_hash=reduction_plan.plan_hash if reduction_plan else None,
                evidence_catalog_ref=fragment_state.catalog.history_ref if fragment_state else None,
                publication_limit_units=(
                    capacity["direct_publication_limit_units"]
                    if framework and config.generation_mode == "direct"
                    else None
                ),
                phase="summary" if framework and config.generation_mode == "direct" else "select",
                config=config,
                config_hash=semantic_hash(config.model_dump(mode="json")),
                template_hash=tiered.template_hash(config),
                snapshot_hash=snapshot_hash,
                notes_snapshot_hash=semantic_hash(
                    {
                        "notes": [
                            n.model_dump(mode="json")
                            for n in self._notes.list_task_notes(task.id, include_archived=True)
                        ]
                    }
                ),
                layout_hash=semantic_hash(layout.model_dump(mode="json")),
                capacity_hash=semantic_hash(capacity),
                binding_fingerprint=self.provider_binding.fingerprint,
                layout=layout,
                capacity=capacity,
                available_tiers=capacity["available_tiers"],
                dialogue=dialogue,
            )
            intent = ContextCompactionIntent(
                request_id=self._provider_request_id(
                    task,
                    purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
                    step_index=state.next_step_index,
                    epoch_generation=self._provider_epoch_generation(cache),
                    input_revision=state.consumed_input_sequence,
                ),
                source_epoch_id=cache.epoch_id,
                source_fingerprint=source_hash,
                source_message_count=len(messages),
                history_cursor=cursor,
                selected_refs=[e.ref for e in entries],
                target_epoch_id=target,
                hard=hard,
                compression_policy="tiered_summary_v1",
                mode="tiered_dialogue_v1",
                tiered_state=tier_state,
            )
            self._pending_context_compaction = intent
        if intent.compression_policy != "tiered_summary_v1" or intent.tiered_state is None:
            raise CheckpointSchemaError("pending compaction policy changed")
        tier_state = intent.tiered_state

        def elapsed_now() -> float:
            elapsed = state.elapsed_seconds
            if self._policy.deadline_monotonic is not None:
                elapsed = max(
                    elapsed,
                    task.budget.max_seconds - (self._policy.deadline_monotonic - self._clock()),
                )
            return elapsed

        def persist(value: TieredCompactionState) -> None:
            nonlocal intent, tier_state
            assert intent is not None
            tier_state = value
            intent = intent.model_copy(
                update={"tiered_state": value, "accepted_response_ref": value.accepted_response_ref}
            )
            self._pending_context_compaction = intent
            self._persist_checkpoint(
                self._candidate(
                    task,
                    state,
                    messages,
                    elapsed_seconds=elapsed_now(),
                    tool_specifications=specifications,
                )
            )

        def stop(reason: str, **detail: Any) -> None:
            if tier_state.window_budget is not None:
                hints = {
                    "tiered_dialogue_overflow": (
                        "Compression input exceeds W or M; inspect continuation growth and D. "
                        "G is unchanged."
                    ),
                    "compaction_retained_tail_unfit": (
                        "The minimum complete recent interaction cannot fit L "
                        "with a full small tier."
                    ),
                    "compaction_no_reducible_history": (
                        "No old history remains to summarize; "
                        "retained messages cannot be shortened."
                    ),
                    "tiered_publication_mismatch": (
                        "The accepted summary fails full publication admission; "
                        "inspect the frozen layout and estimator."
                    ),
                    "tiered_attempts_exhausted": (
                        "All three summary attempts were used; "
                        "this intent cannot restart its attempt count."
                    ),
                }
                detail = {
                    "stage": tier_state.phase,
                    "budget_hint": hints.get(reason, reason),
                    **detail,
                }
            persist(tiered.terminal(tier_state, reason, **detail))
            self._emit(
                "context.compression.failed",
                task,
                {
                    "request_id": intent.request_id,
                    "source_fingerprint": source_hash,
                    "reason_code": reason,
                    "compression_policy": "tiered_summary_v1",
                    "prompt_version": config.prompt_version,
                    "attempts_used": tier_state.attempts_used,
                    "last_failure": tier_state.last_failure,
                    **(
                        {
                            "window_budget": tier_state.window_budget.model_dump(mode="json"),
                            "selected_Q": (
                                config.tier_limits_local_units[tier_state.selected_tier]
                                if tier_state.selected_tier is not None
                                else None
                            ),
                            "attempts_remaining": 3 - tier_state.attempts_used,
                            "receipt_refs": [
                                r.response_ref for r in tier_state.requests if r.response_ref
                            ],
                        }
                        if tier_state.window_budget is not None
                        else {}
                    ),
                },
            )
            raise CompressionFailure(reason, str(tier_state.last_failure))

        if tier_state.phase == "terminal":
            raise CompressionFailure(tier_state.terminal_reason or "tiered_stopped")
        if framework:
            if not any(tool.name == "read_history" for tool in specifications):
                stop("tiered_evidence_reader_unavailable")
            try:
                tiered.verify_evidence_publication(tier_state)
                frozen_fragments = tier_state.fragment_state
                assert frozen_fragments is not None
                store.store_evidence_catalog(
                    task.id,
                    frozen_fragments.catalog,
                    frozen_fragments.fragments,
                    frozen_fragments.sources,
                    lease_guard=self._lease_guard(),
                )
            except ValueError as exc:
                stop("state_consistency", detail=str(exc))
        if config.prompt_version in {
            summary_evidence.PROMPT_VERSION,
            "tiered_compaction_evidence_v2",
        }:
            if not any(t.name == "read_history" for t in specifications) or not any(
                t.name == "read_history" for t in self._facts.authority()["tools"]
            ):
                stop("tiered_evidence_reader_unavailable")
            try:
                tiered.verify_evidence_publication(tier_state)
                assert tier_state.evidence_state is not None
                if tier_state.evidence_state.authority_hash != self._tiered_authority_hash(task):
                    raise ValueError("state_consistency: authority configuration changed")
                summary_evidence.verify_state(
                    tier_state.evidence_state,
                    entries=self._tiered_source_history(task),
                    notes=notes,
                )
            except ValueError as exc:
                stop("state_consistency", detail=str(exc))
        if (
            intent.source_fingerprint != source_hash
            or intent.source_epoch_id != cache.epoch_id
            or intent.source_message_count != len(messages)
            or tier_state.config_hash != semantic_hash(config.model_dump(mode="json"))
            or tier_state.template_hash != tiered.template_hash(config)
            or tier_state.snapshot_hash != snapshot_hash
            or tier_state.layout_hash != semantic_hash(tier_state.layout.model_dump(mode="json"))
            or tier_state.capacity_hash != semantic_hash(tier_state.capacity)
            or tier_state.binding_fingerprint != self.provider_binding.fingerprint
        ):
            stop(
                "state_consistency", detail="frozen compaction source/configuration/layout changed"
            )
        if tier_state.window_budget is not None and (
            tier_state.window_budget
            != window_budget(task.budget.max_context_tokens, self.provider_binding, config)
            or tier_state.partition_hash != semantic_hash(tier_state.partition or {})
        ):
            stop("state_consistency", detail="frozen window budget/partition changed")
        # Recovery uses the frozen output reserve and layout.
        builder = ContextBuilder(
            window_budget=tier_state.window_budget,
            ordinary_limit=tier_state.capacity["ordinary_limit"],
            summary_cap=config.tier_limits_local_units["large"],
            provider_binding=self.provider_binding,
            max_output_tokens=tier_state.capacity["ordinary_output_tokens"],
            reserved_guard_units=tier_state.capacity["safety_units"]
            - context_safety_units(self.provider_binding),
        )
        persist(tier_state)
        if not tier_state.available_tiers:
            stop(
                "compaction_retained_tail_unfit"
                if tier_state.partition is not None and tier_state.partition["tail_groups"]
                else "tiered_no_available_tier"
            )
        if tier_state.partition is not None and not tier_state.partition["summarized"]:
            stop("compaction_no_reducible_history")
        base = ProviderRequest(
            request_id=intent.request_id,
            task_id=task.id,
            step_index=state.next_step_index,
            purpose=ProviderRequestPurpose.EPOCH_COMPRESSION,
            epoch_generation=self._provider_epoch_generation(cache),
            input_revision=state.consumed_input_sequence,
            messages=(),
        )
        while tier_state.phase in {"select", "summary"}:
            persist(tiered.prepare_request(tier_state, base))
            record = tier_state.requests[-1]
            request = record.request
            if (
                framework
                and self._commits.has_new_input(state.consumed_input_sequence)
                and not self._model_calls.list_attempts(request.request_id)
            ):
                stop(
                    "tiered_input_changed",
                    rejected_request_id=request.request_id,
                    request_sent=False,
                )
            if record.input_fingerprint != tiered.request_fingerprint(request):
                stop("state_consistency", detail="frozen tiered request changed")
            try:
                tiered.verify_prefix(tier_state, self.provider_binding)
            except (ValueError, ProviderError) as exc:
                stop("continuation_unavailable", detail=str(exc))
            admission = (
                self._admit_request(task, request)
                if tier_state.window_budget is not None
                else admit_context(
                    request,
                    self.provider_binding,
                    single_window_limit=task.budget.single_window_tokens,
                    safety_units=context_safety_units(self.provider_binding),
                )
            )
            if not admission.fits:
                stop(
                    "tiered_dialogue_overflow",
                    rejected_request_id=request.request_id,
                    admission=admission.model_dump(mode="json"),
                )
            # Saved failures can be advanced after a crash without resending the request.
            prior_attempts = (
                self._model_calls.list_attempts(request.request_id)
                if self._provider_request_exists(request.request_id)
                else []
            )
            failures = [a for a in prior_attempts if a.status is ProviderAttemptStatus.FAILED]
            failure = failures[-1] if failures else None
            start = self._clock()
            try:
                if failure is not None:
                    raise ProviderError(
                        failure.error_kind or "protocol",
                        failure.safe_message or "saved failure",
                        request_sent=failure.request_sent is True,
                        usage_unknown=failure.usage_status is not ProviderUsageStatus.REPORTED,
                        details={"finish_reason": failure.finish_reason},
                    )
                response = self._request_model(task, request)
                response = self._commit_provider_response(request.request_id, response)
                if self._model_calls.account_response(request.request_id, response):
                    self._emit_compaction_usage(task, request, response, "tiered_summary_v1")
                if not response.tool_calls and response.finish_reason not in {
                    "length",
                    "max_tokens",
                }:
                    try:
                        replay = tiered.compression_response_projection(tier_state, response)
                        ContinuationCodec().validate_for_replay(
                            replay,
                            binding=self.provider_binding,
                            binding_fingerprint=self.provider_binding.fingerprint,
                        )
                        tiered.encoded_prefix(
                            request.model_copy(
                                update={
                                    "messages": (
                                        *request.messages,
                                        ModelMessage(
                                            role="assistant",
                                            content=response.content,
                                            continuation=replay.continuation,
                                        ),
                                    )
                                }
                            ),
                            self.provider_binding,
                        )
                    except (ValueError, ProviderError) as exc:
                        if tier_state.phase == "summary":
                            tier_state = tier_state.model_copy(
                                update={"attempts_used": tier_state.attempts_used + 1}
                            )
                        stop("continuation_unavailable", detail=str(exc))
                value = tiered.accept_response(
                    tier_state, response, epoch_id=intent.target_epoch_id
                )
                updated_record = value.requests[-1]
                value = value.model_copy(
                    update={
                        "requests": [
                            *value.requests[:-1],
                            updated_record.model_copy(
                                update={
                                    "observation": {
                                        **updated_record.observation,
                                        "elapsed_seconds": self._clock() - start,
                                        "admission": admission.model_dump(mode="json"),
                                    }
                                }
                            ),
                        ]
                    }
                )
                persist(value)
            except ProviderError as exc:
                self._model_calls.account_attempts(request.request_id)
                attempts = (
                    self._model_calls.list_attempts(request.request_id)
                    if self._provider_request_exists(request.request_id)
                    else []
                )
                trusted = [
                    a
                    for a in attempts
                    if a.status is ProviderAttemptStatus.FAILED
                    and a.request_sent is True
                    and a.finish_reason in {"length", "max_tokens"}
                    and a.usage_status is ProviderUsageStatus.REPORTED
                    and a.usage is not None
                    and a.usage.input_tokens_reported is True
                    and a.usage.output_tokens_reported is True
                    and a.usage.usage_consistent
                    and a.usage.cost_status != "unknown"
                ]
                if (
                    exc.kind is ProviderErrorKind.TRUNCATED
                    and exc.request_sent
                    and not exc.usage_unknown
                    and exc.details.get("finish_reason") in {"length", "max_tokens"}
                    and len(trusted) == 1
                ):
                    attempt = trusted[0]
                    record = record.model_copy(
                        update={
                            "settled": True,
                            "usage_trusted": True,
                            "finish_reason": attempt.finish_reason,
                            "failure_receipt_refs": [f"provider-attempt:{attempt.attempt_id}"],
                            "observation": {
                                "usage": attempt.usage.model_dump(mode="json")
                                if attempt.usage
                                else {},
                                "admission": admission.model_dump(mode="json"),
                            },
                        }
                    )
                    value = tier_state.model_copy(
                        update={"requests": [*tier_state.requests[:-1], record]}
                    )
                    persist(
                        tiered.accept_truncation(
                            value, finish_reason=attempt.finish_reason or "length"
                        )
                    )
                else:
                    actual = attempts[-1] if attempts else None
                    observed_sent = exc.request_sent or bool(
                        actual and actual.request_sent is not False
                    )
                    record = record.model_copy(
                        update={
                            "failure_receipt_refs": [
                                f"provider-attempt:{a.attempt_id}" for a in attempts
                            ],
                            "finish_reason": actual.finish_reason
                            if actual
                            else exc.details.get("finish_reason"),
                            "usage_trusted": bool(
                                actual and actual.usage_status is ProviderUsageStatus.REPORTED
                            ),
                            "settled": bool(
                                actual and actual.usage_status is ProviderUsageStatus.REPORTED
                            ),
                            "observation": {
                                "admission": admission.model_dump(mode="json"),
                                "elapsed_seconds": self._clock() - start,
                                "usage": actual.usage.model_dump(mode="json")
                                if actual and actual.usage
                                else None,
                                "provider_error_kind": exc.kind.value,
                            },
                        }
                    )
                    tier_state = tier_state.model_copy(
                        update={"requests": [*tier_state.requests[:-1], record]}
                    )
                    if observed_sent and tier_state.phase == "summary":
                        tier_state = tier_state.model_copy(
                            update={"attempts_used": tier_state.attempts_used + 1}
                        )
                    self._emit(
                        "context.compression.tiered_attempt",
                        task,
                        {
                            "request_id": request.request_id,
                            "compression_part": request.compression_part,
                            "response_ref": None,
                            "prompt_version": tier_state.config.prompt_version,
                            "local_length_breakdown": tiered.request_length_breakdown(request)
                            if tier_state.config.prompt_version == "fragment_compaction_v1"
                            else None,
                            "failure_receipt_refs": record.failure_receipt_refs,
                            "finish_reason": record.finish_reason,
                            "usage_trusted": record.usage_trusted,
                            "max_output_tokens": request.max_output_tokens,
                            **record.observation,
                        },
                    )
                    reason = (
                        "tiered_budget_unavailable"
                        if exc.kind is ProviderErrorKind.BUDGET_EXCEEDED
                        else exc.kind.value
                    )
                    stop(reason, provider_error=exc.to_dict())
            self._emit(
                "context.compression.tiered_attempt",
                task,
                {
                    "request_id": request.request_id,
                    "compression_part": request.compression_part,
                    "response_ref": tier_state.requests[-1].response_ref,
                    "prompt_version": tier_state.config.prompt_version,
                    "generation_mode": tier_state.config.generation_mode,
                    "local_length_breakdown": tiered.request_length_breakdown(request)
                    if tier_state.config.prompt_version == "fragment_compaction_v1"
                    else None,
                    "publication_limit_units": tier_state.publication_limit_units,
                    "failure_receipt_refs": tier_state.requests[-1].failure_receipt_refs,
                    "selected_tier": tier_state.selected_tier,
                    "available_tiers": tier_state.available_tiers,
                    "attempts_used": tier_state.attempts_used,
                    "phase": tier_state.phase,
                    "finish_reason": tier_state.requests[-1].finish_reason,
                    "usage_trusted": tier_state.requests[-1].usage_trusted,
                    "max_output_tokens": request.max_output_tokens,
                    **tier_state.requests[-1].observation,
                },
            )
            if self._pending_context_compaction is not None and (
                self._pending_context_compaction.tiered_state is not None
                and self._pending_context_compaction.tiered_state.phase == "terminal"
            ):
                stop(tier_state.terminal_reason or "tiered_stopped")
            if self._model_budget_error(task) is not None:
                stop("tiered_budget_unavailable", detail=self._model_budget_error(task))
        if self._commits.has_new_input(state.consumed_input_sequence):
            stop("tiered_input_changed")
        # Check the current authoritative projections again immediately before committing.
        current_snapshot = self._tiered_current_snapshot(task, environment)
        if current_snapshot != tier_state.snapshot_hash:
            stop("state_consistency", detail="state/notes changed before publication")
        if tier_state.evidence_state is not None:
            try:
                if tier_state.evidence_state.authority_hash != self._tiered_authority_hash(task):
                    raise ValueError("state_consistency: authority configuration changed")
                tiered.verify_evidence_publication(tier_state)
                summary_evidence.verify_state(
                    tier_state.evidence_state,
                    entries=self._tiered_source_history(task),
                    notes=notes,
                )
            except ValueError as exc:
                stop("state_consistency", detail=str(exc))
        try:
            compacted = tiered.publish_candidate(
                tier_state, builder, specifications, self.provider_binding
            )
        except ValueError as exc:
            stop("tiered_publication_mismatch", detail=str(exc))
            raise AssertionError("unreachable") from exc
        if cache.next_layered_local_epoch_id() != intent.target_epoch_id:
            stop("state_consistency", detail="target epoch changed")
        compacted = compacted.model_copy(
            update={
                "publication": compacted.publication.model_copy(
                    update={"compaction_cursor": intent.history_cursor}
                )
            }
        )
        cache.commit_layered_local_rebase()
        self._context_publication = compacted.publication
        self._last_tiered_compaction = intent
        self._pending_context_compaction = None
        self._context_compactions += 1
        updated = self._candidate(
            task,
            state,
            compacted.messages,
            elapsed_seconds=elapsed_now(),
            tool_specifications=specifications,
        )
        try:
            self._persist_checkpoint(updated)
        except TieredPublicationConflict as exc:
            saved = self._commits.load_context()
            self._prompt_cache = self.restore_coordinator(task, saved, specifications)
            self._context_publication = saved.context_publication_state
            self._last_tiered_compaction = saved.last_tiered_compaction
            self._context_compactions = saved.context_compactions
            stop(exc.reason_code)
        self._emit(
            "context.layered_compression.completed",
            task,
            {
                "request_id": intent.request_id,
                "accepted_response_ref": tier_state.accepted_response_ref,
                "source_fingerprint": source_hash,
                "step_index": state.next_step_index,
                "potential_prefix": tiered.unchanged_prefix_lengths(messages, compacted.messages),
                "prompt_version": tier_state.config.prompt_version,
                "epoch_id": cache.epoch_id,
                "compression_policy": "tiered_summary_v1",
                "selected_tier": tier_state.selected_tier,
                "attempts_used": tier_state.attempts_used,
                "capacity": tier_state.capacity,
                **(
                    {
                        "window_budget": tier_state.window_budget.model_dump(mode="json"),
                        "partition": tier_state.partition,
                        "published_input_units": compacted.decision.candidate_input_tokens,
                        "headroom_to_trigger": tier_state.window_budget.C
                        - compacted.decision.candidate_input_tokens,
                    }
                    if tier_state.window_budget is not None
                    else {}
                ),
            },
        )
        return updated, engine.build_append_only(
            compacted.messages, specifications, max_input_tokens=budget.ordinary_limit
        )

    def _commit_history_reduction(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        specifications: list[ToolSpec],
        engine: ContextEngine,
        budget: PrefixBudget,
        intent: ContextCompactionIntent,
    ) -> tuple[ContextPreparationState, ContextWindow]:
        """One local view transition; no Provider request or model-summary accounting."""
        from patchloop.context.fragments import verify_fragment_state
        from patchloop.context.reduction import can_commit_reduction

        frozen = intent.tiered_state
        cache, store = self._prompt_cache, self._history
        assert frozen and frozen.reduction_state and frozen.reduction_plan and frozen.fragment_state
        assert cache is not None and store is not None and frozen.window_budget is not None
        reduction = frozen.reduction_state
        if frozen.phase == "terminal":
            raise CompressionFailure(frozen.terminal_reason or "context_reduction_stopped")
        verify_fragment_state(frozen.fragment_state)
        config = task.execution.tiered_compaction
        request = ProviderRequest(
            request_id="reduction-admission",
            task_id=task.id,
            step_index=state.next_step_index,
            purpose=ProviderRequestPurpose.AGENT_STEP,
            messages=tuple(frozen.layout.messages),
            tools=tuple(specifications),
            max_output_tokens=frozen.window_budget.G,
        )
        admission = self._admit_request(task, request)
        if (
            config != frozen.config
            or cache.epoch_id != intent.source_epoch_id
            or cache.next_layered_local_epoch_id() != intent.target_epoch_id
            or self._tiered_current_snapshot(task, (frozen.partition or {}).get("environment"))
            != frozen.snapshot_hash
            or not can_commit_reduction(
                frozen.config,
                original_units=reduction.original_units,
                candidate_units=admission.estimated_input_tokens,
                trigger_units=frozen.window_budget.C,
                admission_fits=admission.fits,
                integrity_valid=True,
            )
        ):
            raise CompressionFailure("state_consistency", "frozen reduction changed")
        completed = intent.model_copy(
            update={
                "tiered_state": frozen.model_copy(
                    update={
                        "reduction_state": reduction.model_copy(update={"phase": "committed"}),
                    }
                )
            }
        )
        cache.commit_layered_local_rebase()
        self._context_publication = frozen.layout.publication
        self._last_context_reduction = completed
        self._pending_context_compaction = None
        self._context_reductions += 1
        updated = self._candidate(
            task,
            state,
            frozen.layout.messages,
            elapsed_seconds=state.elapsed_seconds,
            tool_specifications=specifications,
        )
        try:
            self._persist_checkpoint(updated)
        except TieredPublicationConflict as exc:
            saved = self._commits.load_context()
            self._prompt_cache = self.restore_coordinator(task, saved, specifications)
            self._context_publication = saved.context_publication_state
            self._last_context_reduction = saved.last_context_reduction
            self._context_reductions = saved.context_reductions
            terminal_intent = intent.model_copy(
                update={"tiered_state": tiered.terminal(frozen, exc.reason_code)}
            )
            self._pending_context_compaction = terminal_intent
            self._persist_checkpoint(
                saved.model_copy(update={"pending_context_compaction": terminal_intent})
            )
            raise CompressionFailure(exc.reason_code) from exc
        self._emit(
            "context.history_reduction.completed",
            task,
            {
                "request_id": intent.request_id,
                "epoch_id": cache.epoch_id,
                "publication_kind": "history_reduction",
                "prompt_version": frozen.config.prompt_version,
                "step_index": state.next_step_index,
                "potential_prefix": tiered.unchanged_prefix_lengths(
                    state.messages, frozen.layout.messages
                ),
                "policy": reduction.policy,
                "original_units": reduction.original_units,
                "candidate_units": reduction.candidate_units,
                "first_changed_message": reduction.first_changed_message,
                "omitted_ids": frozen.reduction_plan.omitted_ids,
            },
        )
        return updated, engine.build_append_only(
            frozen.layout.messages, specifications, max_input_tokens=budget.ordinary_limit
        )

    def _tiered_current_snapshot(
        self, task: ContextTurnInput, environment: dict[str, object] | None
    ) -> str:
        assert self._history is not None
        if self._notes is None:
            raise CheckpointSchemaError("tiered snapshot requires a notes port")
        facts = self._facts.execution()
        current_state = project_execution_facts(
            task.model_copy(update={"plan": facts.plan}),
            tool_results=facts.tool_results,
            current_workspace=facts.workspace,
            requires_replan=facts.requires_replan,
            include_todos=bool(
                task.execution.context_features and task.execution.context_features.todo_reminders
            ),
        )
        return semantic_hash(
            {
                "state": current_state.model_dump(mode="json"),
                "notes": [
                    n.model_dump(mode="json")
                    for n in self._notes.list_task_notes(task.id, include_archived=True)
                ],
                "environment": environment,
            }
        )

    def _tiered_source_history(self, task: ContextTurnInput) -> list[HistoryEntry]:
        assert self._history is not None
        return self._history.list_task_history(task.id)

    def _tiered_history_task_id(self, task: ContextTurnInput) -> str:
        return task.id

    def _tiered_authority_hash(self, task: ContextTurnInput) -> str:
        authority = self._facts.authority()
        return semantic_hash(
            {
                "execution": task.execution.model_dump(mode="json"),
                "budget": task.budget.model_dump(mode="json"),
                "policy": authority["policy"],
                "rules": authority["rules"],
                "tools": [t.model_dump(mode="json") for t in authority["tools"]],
            }
        )
