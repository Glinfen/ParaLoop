import pytest

from patchloop.context import tiered
from patchloop.domain import TaskStatus
from tests.support.fragment_fixtures import setup_fragment_runtime
from tests.support.runtime_hooks import WriterHookRuntime


class Crash(BaseException):
    pass


def test_no_tool_compression_repairs_preserve_answers_and_receipts_without_thought(tmp_path):
    runtime, task, _provider, store, counts = setup_fragment_runtime(
        tmp_path,
        deepseek=True,
        repair=True,
        publication_policy="task_digest_v2",
        continuation_policy="deepseek_answer_only_v1",
        evidence_count=4,
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert counts["summaries"] == 2
    frozen = store.get_checkpoint(task.id).last_tiered_compaction.tiered_state
    first, repair = [record.request for record in frozen.requests]
    assert repair.messages[: len(first.messages)] == first.messages
    assistant = next(message for message in repair.messages if message.role == "assistant")
    assert assistant.continuation is None and "E999999" in assistant.content
    original = store.get_provider_request(first.request_id).response
    assert original.continuation.deepseek_reasoning_content
    assert original.content == assistant.content


@pytest.mark.parametrize(
    "policy,index_policy",
    [
        ("task_digest_v2", "metadata_v1"),
        ("task_digest_v3", "metadata_v1"),
        ("task_digest_v3", "lookup_v1"),
        ("task_digest_v3", "lookup_paths_v2"),
    ],
)
def test_practical_digest_completes_three_cycles_and_keeps_history_readable(
    tmp_path, policy, index_policy
):
    runtime, task, _provider, store, counts = setup_fragment_runtime(
        tmp_path,
        cycles=3,
        publication_policy=policy,
        evidence_count=4,
        reference_index_policy=index_policy,
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_compactions == 3
    assert counts["summaries"] == 3 and counts["history_reads"] == 1
    frozen = checkpoint.last_tiered_compaction.tiered_state
    assert frozen.fragment_state.render_version == (
        "lookup_paths_v6"
        if index_policy == "lookup_paths_v2"
        else "lookup_links_v5"
        if index_policy == "lookup_v1"
        else "compact_links_v4"
    )
    assert "TASK_DIGEST_TARGET_V2" in frozen.requests[0].request.messages[-1].content
    assert task.goal in frozen.requests[0].request.messages[1].content
    if index_policy == "lookup_paths_v2":
        from patchloop.context.fragments import render_fragment_summary

        summary = render_fragment_summary(
            frozen.fragment_state.accepted_candidate, frozen.fragment_state
        )
        assert summary["paths"]
        assert all(path.endswith(".txt") for path in summary["paths"])
        assert any(source.origin.get("summary_paths") for source in frozen.fragment_state.sources)
    assert frozen.config.publication_policy == policy
    assert len(frozen.fragment_state.accepted_candidate.items[0].evidence_ids) == 4
    if policy == "task_digest_v3":
        assert frozen.partition["tail_groups"]
        assert any(
            source.origin.get("summary_projection") == "facts_v1"
            for source in frozen.fragment_state.sources
        )


@pytest.mark.parametrize(
    "instruction,key",
    [
        (
            "Finalization required now. Answer using existing evidence, cite actual sources and "
            "state gaps. Do not call tools.",
            "finalization_pending",
        ),
        (
            "Completion review (one review, within the existing budget): check missing links.",
            "completion_review_done",
        ),
        (
            "Completion review (observed evidence, within the existing budget): check references.",
            "completion_review_done",
        ),
    ],
)
def test_active_exploration_control_survives_epoch_compaction(tmp_path, instruction, key):
    from patchloop.providers.base import ModelMessage
    from patchloop.runtime import AgentRuntime

    class AtControlBoundary(AgentRuntime):
        def _new_context_service(self):
            service = super()._new_context_service()
            original = service._compact_tiered_window

            def _compact_tiered_window(task, state, messages, *args, **kwargs):
                state = state.model_copy(
                    update={"exploration_state": {**state.exploration_state, key: True}}
                )
                messages = [*messages, ModelMessage(role="user", content=instruction)]
                result, window = original(task, state, messages, *args, **kwargs)
                assert any(m.content == instruction for m in window.messages)
                self.observed = True
                return result, window

            service._compact_tiered_window = _compact_tiered_window
            return service

    runtime, task, provider, _store, _counts = setup_fragment_runtime(
        tmp_path, runtime_class=AtControlBoundary, publication_policy="task_digest_v2"
    )
    # v2 attempts to remove every tail group while seeking the large tier.
    # The program instruction must still be retained independently of that tail.
    runtime.run(task)
    assert runtime.observed
    assert any(
        any(m.content == instruction for m in messages)
        for messages, tools in provider.requests
        if tools
    )


@pytest.mark.parametrize("gate", ["below_trigger", "always_summarize"])
def test_deepseek_runtime_reduces_tool_bodies_and_continues(tmp_path, gate):
    runtime, task, _provider, store, counts = setup_fragment_runtime(
        tmp_path, deepseek=True, after_reduction=gate
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    intent = checkpoint.last_context_reduction or checkpoint.last_tiered_compaction
    plan = intent.tiered_state.reduction_plan
    assert plan.original_body_units > 0 and plan.omitted_ids
    assert plan.candidate_units < plan.original_units
    assert counts["summaries"] == (gate == "always_summarize")
    assert counts["history_reads"] == 1
    assistants = [message for message in plan.messages if message.role == "assistant"]
    assert assistants
    assert all(message.continuation.deepseek_reasoning_content for message in assistants)


def test_reduction_only_commits_without_provider_receipt(tmp_path):
    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path, after_reduction="below_trigger"
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_reductions == 1
    assert checkpoint.context_compactions == 0
    assert checkpoint.last_tiered_compaction is None
    frozen = checkpoint.last_context_reduction.tiered_state
    assert frozen.publication_kind == "history_reduction"
    assert frozen.reduction_state.phase == "committed"
    assert frozen.requests == [] and frozen.accepted_response_ref is None
    assert counts["summaries"] == counts["selects"] == 0
    assert counts["history_reads"] == 1
    assert len(provider.requests) == counts["reads"] + 2
    from benchmarks.tiered_compaction_experiment import export_framework_review

    review = export_framework_review(
        store, task.id, tmp_path / "review.json", trace_path=tmp_path / "trace.jsonl"
    )
    assert review["semantic_review"] == "pending"
    assert review["semantic_validation"] == "not_performed"
    assert review["immutable_history"] and review["continuation_trajectory"]
    assert review["cycles"][0]["original_frozen_observations"]
    assert review["cycles"][0]["reduction"]["omitted_ids"]
    assert review["cycles"][0]["published_summary"] is None
    from benchmarks.compaction_statistics import from_traces

    metrics = from_traces([tmp_path / "trace.jsonl"])["framework_diagnostics"]
    assert metrics["reduction_commits"] == 1
    assert metrics["triggers"] == metrics["reduction_attempts"] == 1
    assert metrics["read_history_calls"] == 1
    assert metrics["read_history_characters"] > 0


@pytest.mark.parametrize("point", ["prepared", "committed"])
def test_reduction_resume_does_not_recommit(tmp_path, point):
    from patchloop.runtime import AgentRuntime

    class CrashReduction(WriterHookRuntime):
        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if (
                point == "prepared"
                and pending
                and pending.tiered_state.publication_kind == "history_reduction"
            ) or (point == "committed" and checkpoint.last_context_reduction):
                raise Crash()

    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path, after_reduction="below_trigger", runtime_class=CrashReduction
    )
    with pytest.raises(Crash):
        runtime.run(task)
    saved = store.get_checkpoint(task.id)
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = store.get_task(task.id).execution.provider
    result = resumed.resume(store.get_task(task.id), saved)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_reductions == checkpoint.cache_epoch_state.generation == 1
    assert counts["summaries"] == counts["selects"] == 0


def test_three_fragment_compactions_with_middle_receipt_crash(tmp_path):
    from patchloop.runtime import AgentRuntime

    class CrashSecond(AgentRuntime):
        def _new_model_calls(self):
            calls = super()._new_model_calls()
            original_commit_response = calls.commit_response

            def commit_response(request_id, value):
                result = original_commit_response(request_id, value)
                if (
                    request_id.endswith("summary-1")
                    and self._context_service.counters["context_compactions"] == 1
                ):
                    raise Crash()
                return result

            calls.commit_response = commit_response
            return calls

    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path, cycles=3, runtime_class=CrashSecond
    )
    with pytest.raises(Crash):
        runtime.run(task)
    saved = store.get_checkpoint(task.id)
    first = saved.last_tiered_compaction.tiered_state.fragment_state
    first_refs = [
        entry.history_ref
        for entry in first.catalog.entries
        if entry.alias in first.allowed_evidence_ids
    ]
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = store.get_task(task.id).execution.provider
    result = resumed.resume(store.get_task(task.id), saved)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_compactions == 3
    assert checkpoint.cache_epoch_state.generation == 3
    assert counts["summaries"] == 3 and counts["selects"] == 0
    assert counts["history_reads"] == 1
    assert all(store.read_history(task.id, ref).content for ref in first_refs)
    assert len(checkpoint.accounted_provider_request_ids) == len(
        set(checkpoint.accounted_provider_request_ids)
    )


@pytest.mark.parametrize("gate", ["below_trigger", "always_summarize"])
def test_same_epoch_without_ordinary_progress_pauses_before_second_publication(tmp_path, gate):
    from patchloop.domain import TaskRuntimeCondition
    from patchloop.runtime import AgentRuntime

    class RepeatPublication(AgentRuntime):
        def _new_context_service(self):
            service = super()._new_context_service()
            original = service._compact_tiered_window

            def _compact_tiered_window(task, state, messages, *args, **kwargs):
                updated, _ = original(task, state, messages, *args, **kwargs)
                return original(task, updated, updated.messages, *args, **kwargs)

            service._compact_tiered_window = _compact_tiered_window
            return service

    runtime, task, _provider, store, counts = setup_fragment_runtime(
        tmp_path, runtime_class=RepeatPublication, after_reduction=gate
    )
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    assert "context_no_progress" in result.report.summary
    saved = store.get_checkpoint(task.id)
    assert saved.context_reductions + saved.context_compactions == 1
    assert counts["summaries"] == (0 if gate == "below_trigger" else 1)
    from benchmarks.compaction_statistics import from_traces

    assert (
        from_traces([tmp_path / "trace.jsonl"])["framework_diagnostics"]["no_progress_pauses"] == 1
    )


def test_preparation_storage_failure_is_terminal_and_never_retried(tmp_path, monkeypatch):
    from patchloop.domain import TaskRuntimeCondition
    from patchloop.runtime import AgentRuntime

    runtime, task, provider, store, counts = setup_fragment_runtime(tmp_path)
    attempts = []
    original_store_catalog = store.store_evidence_catalog

    def fail(*args, **kwargs):
        attempts.append(1)
        raise ValueError("evidence_storage_unavailable: synthetic quota exhaustion")

    monkeypatch.setattr(store, "store_evidence_catalog", fail)
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED
    saved = store.get_checkpoint(task.id)
    frozen = saved.pending_context_compaction.tiered_state
    assert frozen.phase == "terminal" and frozen.last_failure["stage"] == "preparation"
    assert frozen.terminal_reason == "evidence_storage_unavailable"
    assert frozen.requests == [] and frozen.accepted_response_ref is None
    sent = len(provider.requests)
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = result.execution.provider
    outcome = resumed.resume(result, saved)
    assert outcome.runtime_condition is TaskRuntimeCondition.PAUSED
    assert attempts == [1] and len(provider.requests) == sent
    assert counts["summaries"] == 0
    assert store.get_checkpoint(task.id).context_compactions == 0
    from patchloop.session.models import Turn, TurnRole

    monkeypatch.setattr(store, "store_evidence_catalog", original_store_catalog)
    new_input = "New requirement: preserve this instruction before making another summary."
    turn = store.append_turn(
        Turn(
            session_id=result.session_id,
            role=TurnRole.USER,
            content=new_input,
            client_submission_id="framework-new-input",
        )
    )
    continued = AgentRuntime(provider, runtime.gateway, state_store=store)
    continued.provider_binding = result.execution.provider
    final = continued.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert final.status is TaskStatus.COMPLETED, final.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.consumed_input_sequence >= turn.sequence
    assert any(new_input in message.content for message in checkpoint.messages)
    assert counts["summaries"] == 1
    archived = [
        entry
        for entry in store.list_task_history(task.id)
        if entry.source_key.startswith("compaction-invalidated:")
    ]
    assert len(archived) == 1 and frozen.terminal_reason in archived[0].content


@pytest.mark.parametrize("point", ["prepared", "response", "summary_publish", "reduction_publish"])
def test_new_input_race_never_publishes_stale_framework_view(tmp_path, point):
    from patchloop.domain import TaskRuntimeCondition
    from patchloop.runtime import AgentRuntime
    from patchloop.session.models import Turn, TurnRole

    text = "New authoritative requirement arriving during compaction."

    class InputRace(WriterHookRuntime):
        injected = False

        def inject(self, task_id):
            if self.injected:
                return
            self.injected = True
            task = self.state_store.get_task(task_id)
            self.state_store.append_turn(
                Turn(
                    session_id=task.session_id,
                    role=TurnRole.USER,
                    content=text,
                    client_submission_id="framework-race",
                )
            )

        def _new_model_calls(self):
            calls = super()._new_model_calls()
            original_commit_response = calls.commit_response

            def commit_response(request_id, response):
                result = original_commit_response(request_id, response)
                if point == "response" and request_id.endswith("summary-1"):
                    self.inject(self._task_scope_id)
                return result

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            if (point == "summary_publish" and checkpoint.last_tiered_compaction is not None) or (
                point == "reduction_publish" and checkpoint.last_context_reduction is not None
            ):
                self.inject(checkpoint.task_id)
            pending = checkpoint.pending_context_compaction
            if (
                point == "prepared"
                and pending is not None
                and pending.tiered_state is not None
                and pending.tiered_state.requests
            ):
                self.inject(checkpoint.task_id)
            super()._persist_checkpoint(checkpoint)

    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path,
        runtime_class=InputRace,
        after_reduction="below_trigger" if point == "reduction_publish" else "always_summarize",
    )
    paused = runtime.run(task)
    assert paused.runtime_condition is TaskRuntimeCondition.PAUSED, paused.report
    saved = store.get_checkpoint(task.id)
    assert saved.context_compactions == saved.context_reductions == 0
    assert saved.cache_epoch_state.generation == 0
    assert saved.pending_context_compaction.tiered_state.phase == "terminal"
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    if point == "prepared":
        assert counts["summaries"] == 0
    resumed.provider_binding = paused.execution.provider
    final = resumed.resume(paused, saved)
    assert final.status is TaskStatus.COMPLETED, final.report
    committed = store.get_checkpoint(task.id)
    assert any(text in message.content for message in committed.messages)
    assert committed.context_compactions + committed.context_reductions == 1
    assert counts["summaries"] == (
        0 if point == "reduction_publish" else 1 if point == "prepared" else 2
    )
    assert len(committed.accounted_provider_request_ids) == len(
        set(committed.accounted_provider_request_ids)
    )


def test_reduction_publication_conflict_restores_saved_epoch(tmp_path, monkeypatch):
    from patchloop.domain import TaskRuntimeCondition

    runtime, task, _provider, store, counts = setup_fragment_runtime(
        tmp_path, after_reduction="below_trigger"
    )
    original = store.save_checkpoint

    def tamper_candidate(checkpoint, **kwargs):
        if checkpoint.last_context_reduction is not None:
            messages = list(checkpoint.messages)
            messages[0] = messages[0].model_copy(update={"content": "changed authority"})
            checkpoint = checkpoint.model_copy(update={"messages": messages})
        return original(checkpoint, **kwargs)

    monkeypatch.setattr(store, "save_checkpoint", tamper_candidate)
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    saved = store.get_checkpoint(task.id)
    assert saved.context_reductions == saved.cache_epoch_state.generation == 0
    assert saved.last_context_reduction is None
    assert saved.pending_context_compaction.tiered_state.phase == "terminal"
    assert saved.messages[0].content != "changed authority"
    assert counts["summaries"] == counts["selects"] == 0


@pytest.mark.parametrize("mode,repair", [("direct", False), ("select_then_generate", True)])
def test_fragment_production_dialogue_publish_read_and_continue(tmp_path, mode, repair):
    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path, mode=mode, repair=repair
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    frozen = checkpoint.last_tiered_compaction.tiered_state
    assert counts["selects"] == (mode == "select_then_generate")
    assert counts["summaries"] == 1 + repair
    assert counts["history_reads"] == 1
    assert frozen.selected_tier is None if mode == "direct" else frozen.selected_tier is not None
    assert checkpoint.context_compactions == 1
    assert frozen.publication_limit_units == (
        max(frozen.config.tier_limits_local_units[tier] for tier in frozen.available_tiers)
        if mode == "direct"
        else frozen.config.tier_limits_local_units[frozen.selected_tier]
    )
    assert frozen.fragment_state.validation["semantic_validation"] == "not_performed"
    assert len(frozen.requests) == counts["selects"] + counts["summaries"]
    assert len(provider.requests) == counts["reads"] + len(frozen.requests) + 2
    tiered.verify_evidence_publication(frozen)
    tiered.verify_prefix(frozen, runtime.provider_binding)


@pytest.mark.parametrize("point", ["catalog", "receipt", "accepted", "published"])
@pytest.mark.parametrize(
    "render_version",
    ["full_metadata_v1", "sparse_metadata_v2", "shared_provenance_v3", "compact_links_v4"],
)
def test_fragment_resume_reuses_frozen_catalog_and_paid_response(
    tmp_path, point, monkeypatch, render_version
):
    from patchloop.context import fragments
    from patchloop.runtime import AgentRuntime

    monkeypatch.setattr(fragments, "SUMMARY_RENDER_VERSION", render_version)

    class CrashRuntime(WriterHookRuntime):
        def _new_model_calls(self):
            calls = super()._new_model_calls()
            original_commit_response = calls.commit_response

            def commit_response(request_id, value):
                committed = original_commit_response(request_id, value)
                if point == "receipt" and request_id.endswith("summary-1"):
                    raise Crash()
                return committed

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if point == "accepted" and pending and pending.tiered_state.phase == "accepted":
                raise Crash()
            if point == "published" and checkpoint.last_tiered_compaction:
                raise Crash()

    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path, runtime_class=CrashRuntime
    )
    if point == "catalog":
        original = store.store_evidence_catalog

        def crash_catalog(*args, **kwargs):
            original(*args, **kwargs)
            raise Crash()

        monkeypatch.setattr(store, "store_evidence_catalog", crash_catalog)
    with pytest.raises(Crash):
        runtime.run(task)
    if point == "catalog":
        monkeypatch.setattr(store, "store_evidence_catalog", original)
    # Upgrade the active renderer before restoring a checkpoint created by either version.
    monkeypatch.setattr(fragments, "SUMMARY_RENDER_VERSION", "shared_provenance_v3")
    before = store.get_checkpoint(task.id)
    entries = {
        e.ref: e.content_sha256
        for e in store.list_task_history(task.id)
        if e.source_key.startswith("evidence-")
    }
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = store.get_task(task.id).execution.provider
    result = resumed.resume(store.get_task(task.id), before)
    assert result.status is TaskStatus.COMPLETED, result.report
    after = store.get_checkpoint(task.id)
    assert after.context_compactions == after.cache_epoch_state.generation == 1
    assert counts["summaries"] == 1 and counts["selects"] == 0
    assert all(
        e.content_sha256 == entries[e.ref]
        for e in store.list_task_history(task.id)
        if e.ref in entries
    )
    assert len(after.accounted_provider_request_ids) == len(
        set(after.accounted_provider_request_ids)
    )
