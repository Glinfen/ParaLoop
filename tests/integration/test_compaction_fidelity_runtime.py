"""Zero-fee mechanism tests. FakeProvider does not prove semantic understanding."""

import json

import pytest

import patchloop.persistence.task_mutations as task_mutations
from patchloop.context import tiered
from patchloop.domain import TaskRuntimeCondition, TaskStatus
from patchloop.runtime import AgentRuntime
from tests.integration.test_tiered_compaction_recovery import Crash
from tests.support.compaction_fidelity_fixtures import (
    candidate,
    evidence_response,
    setup_evidence_runtime,
)
from tests.support.runtime_hooks import WriterHookRuntime
from tests.support.tiered_fixtures import response, selected


@pytest.mark.parametrize("repairs", [0, 1, 2])
def test_evidence_runtime_repair_publish_and_continue(tmp_path, repairs):
    runtime, task, provider, store = setup_evidence_runtime(
        tmp_path,
        [
            selected(),
            *[evidence_response(candidate(source_id="s9999")) for _ in range(repairs)],
            evidence_response(),
        ],
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    state = checkpoint.last_tiered_compaction.tiered_state
    assert checkpoint.context_compactions == 1 and checkpoint.cache_epoch_state.generation == 1
    assert state.attempts_used == repairs + 1
    assert state.requests[-1].observation["semantic_validation"] == "not_performed"
    assert not store.list_task_notes(task.id)
    assert len(provider.requests) == repairs + 4
    assert {t.name for t in provider.requests[0][1]} == {t.name for t in provider.requests[-1][1]}
    tiered.verify_prefix(state, runtime.provider_binding)


@pytest.mark.parametrize(
    "kind", ["three_failures", "insufficient", "missing_reader", "unknown_usage"]
)
def test_evidence_stop_and_resume_never_reset_attempts(tmp_path, kind):
    candidates = [selected()]
    reason = "tiered_attempts_exhausted"
    if kind == "three_failures":
        candidates += [evidence_response(candidate(source_id="s9999"))] * 3
    elif kind == "insufficient":
        candidates += [response({"status": "insufficient_capacity", "reason": "cannot fit"})]
        reason = "tiered_information_insufficient"
    elif kind == "missing_reader":
        candidates = []
        reason = "tiered_evidence_reader_unavailable"
    else:
        candidates += [
            evidence_response().model_copy(
                update={
                    "usage": evidence_response().usage.model_copy(
                        update={"input_tokens_reported": False}
                    )
                }
            )
        ]
        reason = "compression_usage_unknown"
    runtime, task, provider, store = setup_evidence_runtime(
        tmp_path, candidates, reader=kind != "missing_reader"
    )
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    checkpoint = store.get_checkpoint(task.id)
    if kind == "missing_reader":
        assert checkpoint.pending_context_compaction is None
        assert reason in result.report.summary and not provider.requests
    else:
        assert checkpoint.pending_context_compaction.tiered_state.terminal_reason == reason
    assert checkpoint.cache_epoch_state.generation == 0
    count = len(provider.requests)
    AgentRuntime(provider, runtime.gateway, state_store=store).resume(result, checkpoint)
    assert len(provider.requests) == count


@pytest.mark.parametrize("point", ["receipt", "accepted", "after_publish"])
def test_evidence_crash_recovery_reuses_candidate_and_receipt(tmp_path, point):
    class CrashRuntime(WriterHookRuntime):
        def _new_model_calls(self):
            calls = super()._new_model_calls()
            original_commit_response = calls.commit_response

            def commit_response(request_id, response):
                result = original_commit_response(request_id, response)
                if point == "receipt" and request_id.endswith("summary-1"):
                    raise Crash()
                return result

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if (point == "accepted" and pending and pending.tiered_state.phase == "accepted") or (
                point == "after_publish" and checkpoint.last_tiered_compaction
            ):
                raise Crash()

    runtime, task, provider, store = setup_evidence_runtime(
        tmp_path, [selected(), evidence_response()], runtime_class=CrashRuntime
    )
    with pytest.raises(Crash):
        runtime.run(task)
    checkpoint = store.get_checkpoint(task.id)
    result = AgentRuntime(provider, runtime.gateway, state_store=store).resume(
        store.get_task(task.id), checkpoint
    )
    assert result.status is TaskStatus.COMPLETED, result.report
    after = store.get_checkpoint(task.id)
    assert after.cache_epoch_state.generation == after.context_compactions == 1
    assert len(provider.requests) == 4
    assert len(after.accounted_provider_request_ids) == len(
        set(after.accounted_provider_request_ids)
    )


@pytest.mark.parametrize("damage", ["catalog", "candidate", "rendered"])
def test_corrupt_accepted_state_stops_without_new_call(tmp_path, damage):
    class CrashRuntime(WriterHookRuntime):
        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if pending and pending.tiered_state.phase == "accepted":
                raise Crash()

    runtime, task, provider, store = setup_evidence_runtime(
        tmp_path, [selected(), evidence_response()], runtime_class=CrashRuntime
    )
    with pytest.raises(Crash):
        runtime.run(task)
    checkpoint = store.get_checkpoint(task.id)
    pending = checkpoint.pending_context_compaction
    state = pending.tiered_state
    field = {"catalog": "catalog_hash", "candidate": "candidate_hash", "rendered": "rendered_hash"}[
        damage
    ]
    state = state.model_copy(
        update={"evidence_state": state.evidence_state.model_copy(update={field: "0" * 64})}
    )
    checkpoint = checkpoint.model_copy(
        update={"pending_context_compaction": pending.model_copy(update={"tiered_state": state})}
    )
    result = AgentRuntime(provider, runtime.gateway, state_store=store).resume(
        store.get_task(task.id), checkpoint
    )
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    assert len(provider.requests) == 3
    assert store.get_checkpoint(task.id).cache_epoch_state.generation == 0


def test_selected_finding_ref_can_be_read_after_epoch(tmp_path):
    from patchloop.domain import ToolCall
    from patchloop.providers import FakeProvider

    runtime, task, original, store = setup_evidence_runtime(
        tmp_path, [selected(), evidence_response(candidate())]
    )

    class EvidenceProvider(FakeProvider):
        def complete(self, messages, tools):
            result = super().complete(messages, tools)
            if result.content.startswith('{"status": "summary"'):
                records = (
                    messages[1]
                    .content.split(tiered.SOURCE_PREFIX)[1]
                    .split(tiered.SOURCE_SUFFIX)[0]
                )
                sources = [json.loads(line) for line in records.splitlines()]
                source = next(
                    s for s in sources if s["source_kind"] == "tool_result" and s["readable"]
                )
                result = evidence_response(
                    candidate(source_id=source["source_id"], quote=source["visible_text"][:70])
                )
            return result

    provider = EvidenceProvider(original._responses)
    runtime = AgentRuntime(provider, runtime.gateway, state_store=store)
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    state = store.get_checkpoint(task.id).last_tiered_compaction.tiered_state
    e = state.evidence_state.accepted_candidate.items[0].evidence[0]
    source = next(s for s in state.evidence_state.catalog if s.source_id == e.source_id)
    result = runtime.gateway.execute(
        task.id,
        ToolCall(id="reread-proof", name="read_history", arguments={"ref": source.history_refs[0]}),
    )
    assert result.success
    page = json.loads(result.output)
    assert "source evidence" in page["content"]
    assert source.history_refs[0] in provider.requests[-1][0][-1].content


@pytest.mark.parametrize("change", ["policy", "note_atomic", "history_atomic"])
def test_authority_and_note_conflicts_do_not_advance_epoch(tmp_path, change):
    from patchloop.context.mutations import PreparedTaskMutation
    from patchloop.domain import ToolCall
    from patchloop.memory.notes import TaskNoteContentV1
    from patchloop.persistence import connect_write

    class ConflictRuntime(WriterHookRuntime):
        def _new_model_calls(self):
            calls = super()._new_model_calls()
            original_commit_response = calls.commit_response

            def commit_response(request_id, response):
                result = original_commit_response(request_id, response)
                if change == "policy" and request_id.endswith("summary-1"):
                    self.gateway.policy.allowed_permissions = frozenset()
                return result

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            if change == "history_atomic" and checkpoint.last_tiered_compaction is not None:
                with connect_write(self.state_store.path) as connection:
                    connection.execute(
                        "UPDATE task_history SET content='corrupted' "
                        "WHERE task_id=? AND kind='tool_result'",
                        (checkpoint.task_id,),
                    )
            if change == "note_atomic" and checkpoint.last_tiered_compaction is not None:
                task = self.state_store.get_task(checkpoint.task_id)
                note = TaskNoteContentV1(
                    kind="hypothesis", text="Concurrent note", validity="needs_recheck"
                )
                with connect_write(self.state_store.path) as connection:
                    task_mutations.apply_note_mutation_tx(
                        self.state_store._resources,
                        connection,
                        task,
                        ToolCall(id="note-race", name="write_task_note", arguments={}),
                        PreparedTaskMutation(
                            kind="note",
                            expected_revision=0,
                            next_note=note,
                            history_content=note.model_dump_json(),
                        ),
                    )
            super()._persist_checkpoint(checkpoint)

    runtime, task, provider, store = setup_evidence_runtime(
        tmp_path,
        [selected(), evidence_response()],
        runtime_class=ConflictRuntime,
    )
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.cache_epoch_state.generation == checkpoint.context_compactions == 0
    assert checkpoint.pending_context_compaction.tiered_state.terminal_reason == "state_consistency"
    assert len(provider.requests) == 3


def setup_window_runtime(tmp_path, candidates, runtime_class=AgentRuntime):
    from patchloop.compaction_config import tiered_experiment_profile
    from patchloop.domain import TaskBudget, TaskExecutionConfig, ToolCall
    from patchloop.providers import FakeProvider
    from patchloop.providers.base import ModelResponse
    from tests.support.tiered_fixtures import USAGE
    from tests.unit.test_context_window_policy import wide_binding

    runtime, task, _, store = setup_evidence_runtime(tmp_path, [])

    def read(call):
        from pathlib import Path

        repo = Path(task.repository)
        (repo / f"{call}.txt").write_text((repo / "large.txt").read_text())
        return ModelResponse(
            tool_calls=[
                ToolCall(
                    id=call, name="read_file", arguments={"path": f"{call}.txt", "max_chars": 9000}
                )
            ],
            usage=USAGE,
        )

    provider = FakeProvider(
        [read("old"), read("middle"), read("recent"), *candidates, response("Done.")]
    )
    original_complete = provider.complete

    def complete_with_frozen_fixture_refs(messages, tools):
        value = original_complete(messages, tools)
        if '"fixture-tool-evidence"' not in value.content:
            return value
        checkpoint = store.get_checkpoint(task.id)
        catalog = checkpoint.pending_context_compaction.tiered_state.evidence_state.catalog
        source = next(
            s
            for s in catalog
            if s.source_kind == "tool_result" and "source evidence" in s.visible_text
        )
        return value.model_copy(
            update={
                "content": value.content.replace(
                    '"fixture-tool-evidence"', json.dumps(source.source_id)
                )
            }
        )

    provider.complete = complete_with_frozen_fixture_refs
    task.execution = TaskExecutionConfig(
        append_only_optimization="layered_v1",
        context_budget_policy="separated_v2",
        compression_policy="tiered_summary_v1",
        tiered_compaction=tiered_experiment_profile("tiers-1024-2048-4096-evidence-window-v2"),
    )
    task.budget = TaskBudget(
        max_steps=6, max_context_tokens=9000, max_tool_output_chars=20000, max_output_tokens=600000
    )
    runtime = runtime_class(provider, runtime.gateway, state_store=store)
    from patchloop.providers.contracts import ProviderBinding

    data = wide_binding().model_dump(mode="json")
    data["dialect"] = "deepseek"
    data["generation"]["reasoning_enabled"] = False
    data["fingerprint"] = ""
    runtime.provider_binding = ProviderBinding.model_validate(data)
    from patchloop.events import EventLogger

    runtime.event_logger = EventLogger(tmp_path / "trace.jsonl")
    return runtime, task, provider, store


def test_window_v2_publish_preserves_tail_and_continues(tmp_path):
    runtime, task, provider, store = setup_window_runtime(
        tmp_path, [selected(), evidence_response()]
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    state = checkpoint.last_tiered_compaction.tiered_state
    assert state.window_budget.G == 65536
    assert {r.request.max_output_tokens for r in state.requests} == {65536}
    assert state.partition["replaced_input_units"] > 1000
    final = provider.requests[-1][0]
    from patchloop.context.builder import parse_context_block

    summary_index = next(
        i for i, m in enumerate(final) if (parse_context_block(m) or {}).get("kind") == "summary"
    )
    recent_index = next(
        i for i, m in enumerate(final) if any(c.id == "recent" for c in m.tool_calls)
    )
    assert summary_index < recent_index
    assert not any(c.id == "old" for m in final for c in m.tool_calls)
    assert any(m.tool_call_id == "recent" for m in final)
    assert state.config.tier_limits_local_units == {"small": 1024, "medium": 2048, "large": 4096}


def test_window_v2_three_failures_terminal_survives_restart(tmp_path):
    runtime, task, provider, store = setup_window_runtime(
        tmp_path, [selected(), *[evidence_response(candidate(source_id="s9999"))] * 3]
    )
    result = runtime.run(task)
    checkpoint = store.get_checkpoint(task.id)
    assert (
        checkpoint.pending_context_compaction.tiered_state.terminal_reason
        == "tiered_attempts_exhausted"
    )
    assert checkpoint.cache_epoch_state.generation == 0
    count = len(provider.requests)
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = store.get_task(task.id).execution.provider
    resumed.resume(result, checkpoint)
    assert (
        store.get_checkpoint(task.id).pending_context_compaction.tiered_state.terminal_reason
        == "tiered_attempts_exhausted"
    )
    assert len(provider.requests) == count

    from benchmarks.compaction_statistics import from_traces

    report = from_traces([tmp_path / "trace.jsonl"])
    report["restart_audit"] = {
        "calls_before": count,
        "calls_after": len(provider.requests),
        "epoch_generation": checkpoint.cache_epoch_state.generation,
        "terminal_reason": checkpoint.pending_context_compaction.tiered_state.terminal_reason,
    }
    (tmp_path / "audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def thought(value, length):
    from patchloop.providers.contracts import ProviderContinuation

    return value.model_copy(
        update={"continuation": ProviderContinuation(deepseek_reasoning_content="reason " * length)}
    )


def oversized_window_candidate():
    item = candidate(
        source_id="fixture-tool-evidence", quote="source evidence", text="observed " * 85
    )["items"][0]
    return evidence_response({"items": [item] * 6, "open_questions": []})


def test_window_v2_long_thought_overflow_repair_publish_trace(tmp_path):
    runtime, task, _provider, store = setup_window_runtime(
        tmp_path,
        [
            thought(selected(), 2000),
            oversized_window_candidate(),
            oversized_window_candidate(),
            evidence_response(),
        ],
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    state = store.get_checkpoint(task.id).last_tiered_compaction.tiered_state
    assert state.attempts_used == 3 and len(state.requests) == 4
    assert {r.request.max_output_tokens for r in state.requests} == {65536}
    assert state.requests[1].observation["published_estimated_units"] > 1024
    assert state.requests[2].observation["published_estimated_units"] > 1024
    assert state.requests[-1].observation["published_estimated_units"] <= 1024
    assert state.requests[1].observation["admission"]["continuation_estimated_units"] > 4000
    tiered.verify_prefix(state, runtime.provider_binding)
    from benchmarks.compaction_statistics import from_traces

    report = from_traces([tmp_path / "trace.jsonl"])
    assert (
        report["window_diagnostics"]["publications"][0]["first_ordinary_request_succeeded"] is True
    )
    (tmp_path / "audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def test_window_v2_reasoning_exceeds_W_before_repair_trace(tmp_path):
    runtime, task, provider, store = setup_window_runtime(
        tmp_path, [selected(), thought(oversized_window_candidate(), 14000)]
    )
    result = runtime.run(task)
    checkpoint = store.get_checkpoint(task.id)
    state = checkpoint.pending_context_compaction.tiered_state
    assert state.terminal_reason == "tiered_dialogue_overflow", result.report
    assert state.attempts_used == 1
    assert state.requests[-1].response_ref is None
    assert state.requests[-2].response_ref is not None
    assert "request_input_limit" in state.last_failure["admission"]["failed_constraints"]
    assert checkpoint.cache_epoch_state.generation == 0
    count = len(provider.requests)
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = store.get_task(task.id).execution.provider
    resumed.resume(result, checkpoint)
    assert len(provider.requests) == count
    from benchmarks.compaction_statistics import from_traces

    report = from_traces([tmp_path / "trace.jsonl"])
    assert report["window_diagnostics"]["requests_rejected_by_W_or_M"] == 1
    (tmp_path / "audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


@pytest.mark.parametrize("point", ["selection", "receipt", "accepted", "published"])
def test_window_v2_recovery_freezes_budget_and_publishes_once(tmp_path, point, monkeypatch):
    class CrashWindow(WriterHookRuntime):
        def _new_model_calls(self):
            calls = super()._new_model_calls()
            original_commit_response = calls.commit_response

            def commit_response(request_id, value):
                result = original_commit_response(request_id, value)
                if (point == "receipt" and request_id.endswith("summary-1")) or (
                    point == "selection" and request_id.endswith("tier-select")
                ):
                    raise Crash()
                return result

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if (point == "accepted" and pending and pending.tiered_state.phase == "accepted") or (
                point == "published" and checkpoint.last_tiered_compaction
            ):
                raise Crash()

    runtime, task, provider, store = setup_window_runtime(
        tmp_path, [selected(), evidence_response()], runtime_class=CrashWindow
    )
    with pytest.raises(Crash):
        runtime.run(task)
    checkpoint = store.get_checkpoint(task.id)
    # The adapter must be constructed with the saved binding, without resolving the profile again.
    from patchloop.providers.config import ProfileResolver

    def changed_profile(*args, **kwargs):
        raise AssertionError("must not reload providers.toml during recovery")

    monkeypatch.setattr(ProfileResolver, "resolve", changed_profile)
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = store.get_task(task.id).execution.provider
    result = resumed.resume(store.get_task(task.id), checkpoint)
    assert result.status is TaskStatus.COMPLETED, result.report
    after = store.get_checkpoint(task.id)
    assert after.context_compactions == after.cache_epoch_state.generation == 1
    assert after.last_tiered_compaction.tiered_state.window_budget.G == 65536
    assert len(provider.requests) == 6


def test_window_v2_new_user_message_after_initial_check_cannot_bypass_trigger(tmp_path):
    from patchloop.providers.base import ModelMessage

    class IncomingUser(AgentRuntime):
        injected = False

        def _new_context_service(self):
            service = super()._new_context_service()
            original = service._prepare_layered_window

            def _prepare_layered_window(task, state, messages, specifications, engine, *, replay):
                updated, window = yield from original(
                    task, state, messages, specifications, engine, replay=replay
                )
                if not self.injected:
                    self.injected = True
                    incoming = list(window.messages)
                    self._bridge.append_messages(
                        task,
                        incoming,
                        [ModelMessage(role="user", content="new constraint " * 4000)],
                    )
                    return updated, window.model_copy(update={"messages": incoming})
                return updated, window

            service._prepare_layered_window = _prepare_layered_window
            return service

    runtime, task, provider, store = setup_window_runtime(tmp_path, [], runtime_class=IncomingUser)
    result = runtime.run(task)
    assert not provider.requests
    assert "compaction_retained_tail_unfit" in result.report.summary
    assert any("new constraint" in m.content for m in store.get_checkpoint(task.id).messages)


def test_window_v2_atomic_publication_rejects_changed_layout(tmp_path):
    from patchloop.providers.base import ModelMessage

    class ChangedPublication(WriterHookRuntime):
        def _persist_checkpoint(self, checkpoint):
            if checkpoint.last_tiered_compaction is not None:
                checkpoint = checkpoint.model_copy(
                    update={
                        "messages": [
                            *checkpoint.messages,
                            ModelMessage(role="user", content="unexpected publication mutation"),
                        ]
                    }
                )
            super()._persist_checkpoint(checkpoint)

    runtime, task, _provider, store = setup_window_runtime(
        tmp_path, [selected(), evidence_response()], runtime_class=ChangedPublication
    )
    result = runtime.run(task)
    assert "state_consistency" in result.report.summary
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.cache_epoch_state.generation == 0
    assert checkpoint.last_tiered_compaction is None
    assert checkpoint.pending_context_compaction.tiered_state.phase == "terminal"
