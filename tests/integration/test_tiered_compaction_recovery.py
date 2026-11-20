import pytest

from patchloop.domain import TaskRuntimeCondition, TaskStatus
from patchloop.runtime import AgentRuntime
from tests.support.runtime_hooks import RuntimeHookRuntime, WriterHookRuntime, install_scope_clock
from tests.support.tiered_fixtures import response, selected, setup_runtime, summary


@pytest.mark.parametrize(
    "candidates,attempts",
    [
        ([summary()], 1),
        ([summary("x" * 6000), summary()], 2),
        ([summary("x" * 6000), response("broken JSON"), summary()], 3),
    ],
)
def test_success_publishes_once_and_continues_agent(tmp_path, candidates, attempts):
    runtime, task, provider, store = setup_runtime(tmp_path, [selected(), *candidates])
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.cache_epoch_state.generation == 1
    intent = checkpoint.last_tiered_compaction
    assert intent.tiered_state.attempts_used == attempts
    assert checkpoint.pending_context_compaction is None
    assert checkpoint.context_publication_state.selected_tier == "small"
    assert "PATCHLOOP_CONTEXT_V1" in provider.requests[-1][0][-1].content
    assert all(not tools for _, tools in provider.requests[1:-1])
    records = [
        e.data["request_id"]
        for e in store.list_events(store.get_task(task.id).session_id)
        if e.type == "provider.request.started"
    ]
    for request_id, (messages, tools) in zip(records, provider.requests, strict=True):
        projected = store.project_provider_request(request_id, for_replay=True)
        assert list(projected.messages) == messages and list(projected.tools) == tools


@pytest.mark.parametrize(
    "candidates,reason",
    [
        ([response("bad selection")], "tiered_selection_invalid"),
        (
            [response({"status": "insufficient_capacity", "reason": "无法保留"})],
            "tiered_information_insufficient",
        ),
        (
            [selected(), summary("x" * 6000), summary("x" * 6000), summary("x" * 6000)],
            "tiered_attempts_exhausted",
        ),
        (
            [selected(), response({"status": "insufficient_capacity", "reason": "无法保留"})],
            "tiered_information_insufficient",
        ),
    ],
)
def test_terminal_recovery_has_zero_additional_calls(tmp_path, candidates, reason):
    runtime, task, provider, store = setup_runtime(tmp_path, candidates)
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.pending_context_compaction.tiered_state.terminal_reason == reason
    assert checkpoint.cache_epoch_state.generation == 0
    count = len(provider.requests)
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store).resume(result, checkpoint)
    assert resumed.runtime_condition is TaskRuntimeCondition.PAUSED
    assert len(provider.requests) == count
    assert store.get_checkpoint(task.id).messages == checkpoint.messages


class Crash(BaseException):
    pass


@pytest.mark.parametrize(
    "point",
    [
        "select_receipt",
        "summary_receipt",
        "measurement",
        "next_prepared",
        "before_publish",
        "after_publish",
    ],
)
def test_crash_recovery_keeps_identities_accounting_and_single_epoch(tmp_path, point):
    class CrashRuntime(WriterHookRuntime):
        fired = False

        def configure_model_calls(self, calls):
            original_commit_response = calls.commit_response

            def commit_response(request_id, response):
                value = original_commit_response(request_id, response)
                match = (point == "select_receipt" and request_id.endswith("tier-select")) or (
                    point == "summary_receipt" and request_id.endswith("summary-1")
                )
                if match and not self.fired:
                    self.fired = True
                    raise Crash()
                return value

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            intent = checkpoint.pending_context_compaction
            value = intent.tiered_state if intent else None
            match = (
                (point == "measurement" and value and value.attempts_used == 1)
                or (point == "next_prepared" and value and len(value.requests) == 3)
                or (point == "before_publish" and value and value.phase == "accepted")
                or (point == "after_publish" and checkpoint.last_tiered_compaction)
            )
            if match and not self.fired:
                self.fired = True
                raise Crash()

    runtime, task, provider, store = setup_runtime(
        tmp_path, [selected(), summary("x" * 6000), summary()], runtime_class=CrashRuntime
    )
    with pytest.raises(Crash):
        runtime.run(task)
    before = store.get_checkpoint(task.id)
    pending = before.pending_context_compaction or before.last_tiered_compaction
    frozen = [record.request for record in pending.tiered_state.requests]
    result = AgentRuntime(provider, runtime.gateway, state_store=store).resume(
        store.get_task(task.id), before
    )
    assert result.status is TaskStatus.COMPLETED, result.report
    after = store.get_checkpoint(task.id)
    assert after.cache_epoch_state.generation == 1
    assert len(provider.requests) == 5  # read, select, two summaries, continued Agent
    assert result.report.output_tokens == 100
    assert after.last_tiered_compaction.tiered_state.attempts_used == 2
    requests = after.last_tiered_compaction.tiered_state.requests
    assert [record.request for record in requests[: len(frozen)]] == frozen
    assert len(after.accounted_provider_request_ids) == len(
        set(after.accounted_provider_request_ids)
    )


def test_publication_crash_preserves_time_spent_in_compaction(tmp_path, monkeypatch):
    from time import monotonic

    elapsed = [0.0]
    install_scope_clock(monkeypatch, lambda: monotonic() + elapsed[0])

    class TimedCrashRuntime(WriterHookRuntime):
        accepted_elapsed = None

        def configure_model_calls(self, calls):
            original_commit_response = calls.commit_response

            def commit_response(request_id, response):
                value = original_commit_response(request_id, response)
                if request_id.endswith("summary-1"):
                    # Simulate ten seconds spent generating, without a blocking sleep.
                    elapsed[0] += 10
                return value

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if pending and pending.tiered_state.phase == "accepted":
                self.accepted_elapsed = checkpoint.elapsed_seconds
            if checkpoint.last_tiered_compaction:
                raise Crash()

    runtime, task, provider, store = setup_runtime(
        tmp_path, [selected(), summary()], runtime_class=TimedCrashRuntime
    )
    with pytest.raises(Crash):
        runtime.run(task)
    published = store.get_checkpoint(task.id)
    assert runtime.accepted_elapsed >= 10
    assert published.elapsed_seconds >= runtime.accepted_elapsed
    result = AgentRuntime(provider, runtime.gateway, state_store=store).resume(
        store.get_task(task.id), published
    )
    assert result.status is TaskStatus.COMPLETED, result.report
    assert store.get_checkpoint(task.id).elapsed_seconds >= published.elapsed_seconds
    assert len(provider.requests) == 4


def test_uncommitted_sent_response_is_not_resent(tmp_path):
    class UncertainRuntime(RuntimeHookRuntime):
        def configure_model_calls(self, calls):
            original_commit_response = calls.commit_response

            def commit_response(request_id, response):
                if request_id.endswith("summary-1"):
                    raise Crash()
                return original_commit_response(request_id, response)

            calls.commit_response = commit_response
            return calls

    runtime, task, provider, store = setup_runtime(
        tmp_path, [selected(), summary()], runtime_class=UncertainRuntime
    )
    with pytest.raises(Crash):
        runtime.run(task)
    count = len(provider.requests)
    result = AgentRuntime(provider, runtime.gateway, state_store=store).resume(
        store.get_task(task.id), store.get_checkpoint(task.id)
    )
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    assert len(provider.requests) == count
    assert store.get_checkpoint(task.id).pending_context_compaction.tiered_state.phase == "terminal"


@pytest.mark.parametrize("injection", ["response", "atomic_publish"])
def test_pending_input_is_not_consumed_or_published(tmp_path, injection):
    from patchloop.session.models import Turn, TurnRole

    class InputRuntime(WriterHookRuntime):
        def inject(self, task_id):
            task = self.state_store.get_task(task_id)
            self.state_store.append_turn(
                Turn(
                    session_id=task.session_id,
                    role=TurnRole.USER,
                    content="New input must remain pending.",
                    client_submission_id="tiered-race",
                )
            )

        def configure_model_calls(self, calls):
            original_commit_response = calls.commit_response

            def commit_response(request_id, response):
                value = original_commit_response(request_id, response)
                if injection == "response" and request_id.endswith("summary-1"):
                    self.inject(self.gateway.context.task_id)
                return value

            calls.commit_response = commit_response
            return calls

        def _persist_checkpoint(self, checkpoint):
            if injection == "atomic_publish" and checkpoint.last_tiered_compaction is not None:
                self.inject(checkpoint.task_id)
            super()._persist_checkpoint(checkpoint)

    runtime, task, provider, store = setup_runtime(
        tmp_path, [selected(), summary()], runtime_class=InputRuntime
    )
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert (
        checkpoint.pending_context_compaction.tiered_state.terminal_reason == "tiered_input_changed"
    )
    assert checkpoint.cache_epoch_state.generation == 0
    assert checkpoint.last_tiered_compaction is None
    assert len(provider.requests) == 3
    pending = store.list_turns(result.session_id)
    assert pending[-1].sequence > checkpoint.consumed_input_sequence


def test_no_tier_available_makes_zero_compression_calls(tmp_path):
    from tests.support.tiered_fixtures import config

    runtime, task, provider, store = setup_runtime(
        tmp_path,
        [],
        tier_config=config(
            tier_limits_local_units={"small": 20000, "medium": 25000, "large": 30000}
        ),
    )
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED
    value = store.get_checkpoint(task.id).pending_context_compaction.tiered_state
    assert value.terminal_reason == "tiered_no_available_tier" and value.requests == []
    assert len(provider.requests) == 1


def test_large_tier_survives_above_legacy_cap(tmp_path):
    from tests.support.tiered_fixtures import config

    runtime, task, provider, store = setup_runtime(
        tmp_path,
        [selected("large"), summary("x" * 6500, tier="large")],
        tier_config=config(summary_output_token_limits=(4096, 8192, 8192)),
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    value = store.get_checkpoint(task.id).last_tiered_compaction.tiered_state
    assert value.selected_tier == "large" and value.attempts_used == 1
    assert value.requests[-1].observation["published_estimated_units"] > 2048
    assert value.requests[-1].request.max_output_tokens == 4096
    assert len(provider.requests) == 4


def test_later_local_rebase_republishes_accepted_summary(tmp_path, monkeypatch):
    from patchloop.context.builder import ContextBuilder, parse_context_block
    from patchloop.domain import ToolCall
    from patchloop.providers.base import ModelResponse
    from tests.support.tiered_fixtures import USAGE

    build = ContextBuilder.build
    rebased = False

    def force_rebase(self, **kwargs):
        nonlocal rebased
        result = build(self, **kwargs)
        old = kwargs.get("publication")
        if old and old.selected_tier is not None and not rebased:
            rebased = True
            return result.model_copy(
                update={
                    "decision": result.decision.model_copy(
                        update={"action": "rebase", "reason": "forced maintenance"}
                    )
                }
            )
        return result

    monkeypatch.setattr(ContextBuilder, "build", force_rebase)
    follow = ModelResponse(
        tool_calls=[
            ToolCall(
                id="read-again",
                name="read_file",
                arguments={"path": "large.txt", "start_line": 1, "end_line": 1, "max_chars": 100},
            )
        ],
        usage=USAGE,
    )
    runtime, task, provider, store = setup_runtime(tmp_path, [selected(), summary(), follow])
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert rebased and checkpoint.cache_epoch_state.generation == 2
    blocks = [parse_context_block(m) for m in provider.requests[-1][0]]
    summaries = [b for b in blocks if b and b["kind"] == "summary"]
    assert len(summaries) == 1
    assert (
        summaries[0]["payload"]["text"]
        == checkpoint.last_tiered_compaction.tiered_state.accepted_summary
    )
    assert checkpoint.context_publication_state.selected_tier == "small"


def test_budget_stops_before_next_attempt_without_reset(tmp_path):
    runtime, task, provider, store = setup_runtime(tmp_path, [selected(), summary("x" * 6000)])
    task.budget = task.budget.model_copy(update={"max_output_tokens": 600})
    result = runtime.run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    value = store.get_checkpoint(task.id).pending_context_compaction.tiered_state
    assert value.terminal_reason == "tiered_budget_unavailable"
    assert value.attempts_used == 1
    assert len(provider.requests) == 3


@pytest.mark.parametrize("injection", ["response", "atomic_publish"])
def test_evidence_profile_keeps_atomic_input_conflict_gate(tmp_path, monkeypatch, injection):
    import tests.integration.test_tiered_compaction_recovery as suite
    from tests.support.compaction_fidelity_fixtures import evidence_response, setup_evidence_runtime

    monkeypatch.setattr(suite, "setup_runtime", setup_evidence_runtime)
    monkeypatch.setattr(suite, "summary", evidence_response)
    test_pending_input_is_not_consumed_or_published(tmp_path, injection)


def add_verification_before_read(runtime, provider):
    from patchloop.domain import ToolCall
    from patchloop.tools import PermissionLevel, RunTestsTool
    from tests.integration.test_verification_runtime import CountingSandbox

    sandbox = CountingSandbox()
    runtime.gateway.context.sandbox = sandbox
    runtime.gateway._tools["run_tests"] = RunTestsTool()
    runtime.gateway.policy.allowed_permissions |= {PermissionLevel.EXECUTE}
    runtime.gateway.policy.require_plan_for_mutations = False
    complete = provider.complete
    inserted = False

    def with_test(messages, tools):
        nonlocal inserted
        result = complete(messages, tools)
        if result.tool_calls and not inserted:
            inserted = True
            result = result.model_copy(
                update={
                    "tool_calls": [
                        ToolCall(id="verify-before-compress", name="run_tests"),
                        *result.tool_calls,
                    ]
                }
            )
        return result

    provider.complete = with_test
    return sandbox


@pytest.mark.parametrize("change_workspace", [False, True])
def test_verified_pending_summary_recovers_without_presentation_hash_conflict(
    tmp_path, change_workspace
):
    class BeforePublish(WriterHookRuntime):
        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if pending and pending.tiered_state.phase == "accepted":
                raise Crash()

    runtime, task, provider, store = setup_runtime(
        tmp_path, [selected(), summary()], runtime_class=BeforePublish
    )
    sandbox = add_verification_before_read(runtime, provider)
    with pytest.raises(Crash):
        runtime.run(task)
    before = store.get_checkpoint(task.id)
    frozen = before.pending_context_compaction.tiered_state
    saved = store.get_tool_result(task.id, "verify-before-compress")
    assert saved.validation.command_outcome == "succeeded"
    assert len(provider.requests) == 3
    if change_workspace:
        other = tmp_path / "other"
        other.mkdir()
        runtime.gateway.context.repository = other
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    result = resumed.resume(store.get_task(task.id), before)
    after = store.get_checkpoint(task.id)
    assert sandbox.calls == 1
    assert store.get_tool_result(task.id, "verify-before-compress") == saved
    if change_workspace:
        assert result.runtime_condition is TaskRuntimeCondition.PAUSED
        assert after.pending_context_compaction.tiered_state.terminal_reason == "state_consistency"
        assert after.cache_epoch_state.generation == 0
        assert len(provider.requests) == 3
    else:
        assert result.status is TaskStatus.COMPLETED, result.report
        assert after.cache_epoch_state.generation == 1
        assert len(provider.requests) == 4
        assert result.report.output_tokens == 80
        published = after.last_tiered_compaction.tiered_state
        assert published.requests == frozen.requests
        assert published.accepted_summary == frozen.accepted_summary
        assert published.layout == frozen.layout
        assert result.report.verification_summary["freshness"] == "unknown"
        assert len(after.accounted_provider_request_ids) == len(
            set(after.accounted_provider_request_ids)
        )


def test_verified_rule_reduction_resumes_once(tmp_path):
    from tests.support.fragment_fixtures import setup_fragment_runtime

    class BeforeReduction(WriterHookRuntime):
        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            pending = checkpoint.pending_context_compaction
            if pending and pending.tiered_state.publication_kind == "history_reduction":
                raise Crash()

    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path,
        after_reduction="below_trigger",
        runtime_class=BeforeReduction,
    )
    sandbox = add_verification_before_read(runtime, provider)
    with pytest.raises(Crash):
        runtime.run(task)
    before = store.get_checkpoint(task.id)
    frozen = before.pending_context_compaction.tiered_state
    resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
    resumed.provider_binding = store.get_task(task.id).execution.provider
    result = resumed.resume(store.get_task(task.id), before)
    after = store.get_checkpoint(task.id)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert after.context_reductions == after.cache_epoch_state.generation == 1
    assert after.last_context_reduction.tiered_state.layout == frozen.layout
    assert sandbox.calls == 1
    assert counts["summaries"] == counts["selects"] == 0
    assert result.report.verification_summary["freshness"] == "unknown"
