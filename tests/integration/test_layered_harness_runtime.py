"""Layered information and one-shot harness checkpoints share one durable ledger."""

import json
from pathlib import Path

import pytest

from patchloop.context.builder import parse_context_block
from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.providers.base import ModelUsage
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext, ToolGateway
from patchloop.tools.readonly import ReadFileTool
from tests.support.layered_harness_fixtures import fixture_binding

USAGE = ModelUsage(
    input_tokens=100, output_tokens=20, input_tokens_reported=True, output_tokens_reported=True
)
SUMMARY = {
    "constraints": [],
    "paths": ["large.txt"],
    "decisions": [],
    "failures": [],
    "tests": [],
    "unfinished": ["report evidence"],
    "next_step": "respond",
}


@pytest.mark.parametrize("soft", [False, True])
def test_wide_harness_durable_checkpoint(tmp_path, soft):
    from patchloop.prompt_cache.epoch import WIDE_HARNESS_TIERS

    runtime, task, _provider, store = setup_runtime(tmp_path, mid=128 if soft else None)
    task.execution = TaskExecutionConfig.for_new_task(
        harness_summary_tiers_units=WIDE_HARNESS_TIERS if soft else None,
    )
    task.budget = TaskBudget.for_new_task(max_context_tokens=5000, max_steps=4, max_cost_usd=None)
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.last_harness_compaction is not None
    frozen = checkpoint.last_harness_compaction.harness_state
    assert frozen.budget.policy == "harness_window_v2"
    assert frozen.budget.summary_limit > 128
    assert frozen.observation["after_input_units"] <= 5000


class CheckpointProvider(FakeProvider):
    def __init__(self, *, mid=None):
        super().__init__([])
        self.steps = 0
        self.mid = mid
        self.binding = fixture_binding()

    def complete(self, messages, tools):
        self.requests.append((list(messages), list(tools)))
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
            summary = SUMMARY if self.mid is None else {"tier": "low", "summary": SUMMARY}
            if "PATCHLOOP_SOFT_TIERS_V2\n" in messages[-1].content:
                tiers = json.loads(messages[-1].content.partition("PATCHLOOP_SOFT_TIERS_V2\n")[2])
                summary = {"tier": next(iter(tiers)), "summary": SUMMARY}
            return ModelResponse(content=json.dumps(summary), usage=USAGE)
        self.steps += 1
        if self.steps <= 2:
            return ModelResponse(
                tool_calls=[
                    ToolCall(
                        id=f"read-{self.steps}",
                        name="read_file",
                        arguments={"path": "large.txt", "max_chars": 8000},
                    )
                ],
                usage=USAGE,
            )
        return ModelResponse(content="Done.", usage=USAGE)


def setup_runtime(tmp_path, *, store_class=SQLiteStore, mid=None):
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "large.txt").write_text("evidence\n" * 1000, encoding="utf-8")
    store = store_class(tmp_path / "state.db")
    provider = CheckpointProvider(mid=mid)
    task = Task(
        goal="Read evidence twice and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=4, max_context_tokens=8000, max_cost_usd=None),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            compression_policy="harness_v1",
            harness_summary_mid_units=mid,
        ),
    )
    gateway = ToolGateway(ToolContext(repository), [ReadFileTool()])
    return AgentRuntime(provider, gateway, state_store=store), task, provider, store


def test_harness_freezes_redacted_diff_and_resumes_after_publication(tmp_path):
    from patchloop.context.presentation import semantic_hash
    from patchloop.providers.base import ProviderRequestPurpose
    from patchloop.security import SecretRedactor
    from patchloop.tools.write import GetDiffTool

    class FixtureRedactor(SecretRedactor):
        def redact_text(self, text):
            return super().redact_text(text).replace("private-fixture-label", self.replacement)

    class StopAfterPublication(SQLiteStore):
        def save_checkpoint(self, checkpoint, **kwargs):
            super().save_checkpoint(checkpoint, **kwargs)
            if checkpoint.last_harness_compaction is not None:
                raise KeyboardInterrupt("after durable publication")

    class DiffProvider(CheckpointProvider):
        def complete(self, messages, tools):
            response = super().complete(messages, tools)
            if response.tool_calls and response.tool_calls[0].id == "read-1":
                return response.model_copy(
                    update={"tool_calls": [ToolCall(id="diff", name="get_diff")]}
                )
            return response

    _, task, _, store = setup_runtime(
        tmp_path, store_class=lambda path: StopAfterPublication(path, redactor=FixtureRedactor())
    )
    repo = Path(task.repository)
    context = ToolContext(repo)
    path = repo / "translations.txt"
    context.changes.capture(path)
    path.write_text(
        "password: fixture-value\n"
        + "context line\n" * 350
        + "private-fixture-label\n"
        + "context line\n" * 350,
        encoding="utf-8",
    )
    task.execution = TaskExecutionConfig.for_new_task()
    task.budget = TaskBudget.for_new_task(max_context_tokens=5000, max_steps=4, max_cost_usd=None)
    provider = DiffProvider()
    gateway = ToolGateway(context, [GetDiffTool(), ReadFileTool()])
    with pytest.raises(KeyboardInterrupt, match="after durable publication"):
        AgentRuntime(provider, gateway, state_store=store).run(task)

    store = SQLiteStore(store.path, redactor=FixtureRedactor())
    checkpoint = store.get_checkpoint(task.id)
    live = next(r for r in gateway.history if r.call_id == "diff")
    stored = next(r for r in checkpoint.tool_history if r.call_id == "diff")
    assert "fixture-value" in live.output and "private-fixture-label" in live.output
    assert "fixture-value" not in stored.output and "private-fixture-label" not in stored.output
    frozen = checkpoint.last_harness_compaction.harness_state
    assert frozen.facts_hash == semantic_hash(
        {"results": [r.model_dump(mode="json") for r in checkpoint.tool_history]}
    )
    resumed = AgentRuntime(
        provider, ToolGateway(ToolContext(repo), [GetDiffTool(), ReadFileTool()]), state_store=store
    ).resume(store.get_task(task.id), checkpoint)
    assert resumed.status is TaskStatus.COMPLETED, resumed.error
    receipt = store.get_provider_request(frozen.request.request_id)
    assert (
        receipt.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION and receipt.response is not None
    )
    assert (
        sum("PATCHLOOP_CHECKPOINT_HARNESS_V1" in m[-1].content for m, _ in provider.requests) == 1
    )
    assert any(
        (parse_context_block(m) or {}).get("kind") == "summary" for m in provider.requests[-1][0]
    )


def test_harness_freeze_rejects_changed_committed_tool_output(tmp_path):
    from patchloop.events import EventLogger

    class DivergentStore(SQLiteStore):
        def save_checkpoint(self, checkpoint, **kwargs):
            if checkpoint.tool_history and checkpoint.pending_context_compaction is None:
                first, *rest = checkpoint.tool_history
                first = first.model_copy(
                    update={"output": "Different public result for the same call."}
                )
                checkpoint = checkpoint.model_copy(update={"tool_history": [first, *rest]})
            return super().save_checkpoint(checkpoint, **kwargs)

    _, task, provider, store = setup_runtime(tmp_path, store_class=DivergentStore)
    trace = EventLogger(tmp_path / "trace.jsonl")
    runtime = AgentRuntime(
        provider,
        ToolGateway(ToolContext(Path(task.repository)), [ReadFileTool()]),
        state_store=store,
        event_logger=trace,
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.FAILED
    failed = next(event.data for event in trace.read() if event.type == "task.failed")
    assert failed["details"]["field"] == "facts_hash"
    assert failed["details"]["phase"] == "freeze"
    saved = store.get_checkpoint(task.id)
    assert saved.pending_context_compaction is None and saved.last_harness_compaction is None
    assert saved.cache_epoch_state.generation == 0
    assert all("PATCHLOOP_CHECKPOINT_HARNESS_V1" not in m[-1].content for m, _ in provider.requests)


def test_harness_rejects_another_tasks_paid_summary_reference(tmp_path):
    from patchloop.events import EventLogger

    class SwappedReceiptStore(SQLiteStore):
        other_ref = None

        def save_checkpoint(self, checkpoint, **kwargs):
            pending = checkpoint.pending_context_compaction
            if self.other_ref and pending and pending.accepted_response_ref is not None:
                swapped = pending.model_copy(update={"accepted_response_ref": self.other_ref})
                checkpoint = checkpoint.model_copy(update={"pending_context_compaction": swapped})
            return super().save_checkpoint(checkpoint, **kwargs)

    runtime, donor, _, store = setup_runtime(tmp_path, store_class=SwappedReceiptStore)
    assert runtime.run(donor).status is TaskStatus.COMPLETED
    published = store.get_checkpoint(donor.id).last_harness_compaction
    store.other_ref = published.accepted_response_ref
    recipient = Task(
        goal=donor.goal, repository=donor.repository, budget=donor.budget, execution=donor.execution
    )
    trace = EventLogger(tmp_path / "recipient.jsonl")
    gateway = ToolGateway(ToolContext(Path(recipient.repository)), [ReadFileTool()])
    result = AgentRuntime(CheckpointProvider(), gateway, state_store=store, event_logger=trace).run(
        recipient
    )
    assert result.status is TaskStatus.FAILED
    failure = next(event.data for event in trace.read() if event.type == "task.failed")
    assert failure["details"]["phase"] == "accept"
    assert failure["details"]["field"] == "accepted_response_ref"
    saved = store.get_checkpoint(recipient.id)
    assert saved.pending_context_compaction.accepted_response_ref is None
    assert saved.last_harness_compaction is None and saved.cache_epoch_state.generation == 0
    assert store.get_checkpoint(donor.id).last_harness_compaction == published


@pytest.mark.parametrize("tool_response", [False, True])
def test_wide_accounted_response_recovers_without_new_output_allowance(tmp_path, tool_response):
    class CrashStore(SQLiteStore):
        armed = True

        def save_checkpoint(self, checkpoint, **kwargs):
            saved = super().save_checkpoint(checkpoint, **kwargs)
            if self.armed and checkpoint.output_tokens == 100:
                self.armed = False
                raise KeyboardInterrupt("after accounted response")
            return saved

    _, task, _, store = setup_runtime(tmp_path, store_class=CrashStore)
    provider = FakeProvider(
        [
            ModelResponse(
                content="Saved answer." if not tool_response else "",
                tool_calls=[
                    ToolCall(id="read-paid", name="read_file", arguments={"path": "large.txt"})
                ]
                if tool_response
                else [],
                usage=USAGE.model_copy(update={"output_tokens": 100}),
            )
        ]
    )
    provider.binding = fixture_binding()
    task.execution = TaskExecutionConfig.for_new_task(tool_contract_version="recovery_v1")
    task.budget = TaskBudget.for_new_task(
        max_context_tokens=5000, max_output_tokens=100, max_cost_usd=None
    )

    def runtime():
        gateway = ToolGateway(ToolContext(Path(task.repository)), [ReadFileTool()])
        return AgentRuntime(provider, gateway, state_store=store)

    with pytest.raises(KeyboardInterrupt, match="after accounted response"):
        runtime().run(task)
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.output_tokens == 100
    recovered = runtime()
    result = recovered.resume(store.get_task(task.id), checkpoint)
    assert len(provider.requests) == 1
    assert recovered.model_accounting.output_tokens == 100
    if tool_response:
        assert result.runtime_condition.value == "paused"
        assert "output token budget exhausted" in result.report.summary
        assert [r.call_id for r in store.list_tool_results(task.id)] == ["read-paid"]
    else:
        assert result.status is TaskStatus.COMPLETED, result.report
        assert result.report.summary == "Saved answer."


@pytest.mark.parametrize(
    ("compression_usage", "crash_after_compaction", "final_allowance"),
    [(200, False, 1568), (1768, False, 8192), (2000, False, 7960), (1768, True, 8192)],
)
def test_wide_compaction_preserves_final_allowance_and_rechecks_finalization(
    tmp_path, monkeypatch, compression_usage, crash_after_compaction, final_allowance
):
    class CrashStore(SQLiteStore):
        armed = crash_after_compaction

        def save_checkpoint(self, checkpoint, **kwargs):
            saved = super().save_checkpoint(checkpoint, **kwargs)
            pending = checkpoint.pending_context_compaction
            if self.armed and pending is not None and pending.accepted_response_ref is not None:
                self.armed = False
                raise KeyboardInterrupt("after accounted compaction")
            return saved

    runtime, task, provider, store = setup_runtime(tmp_path, store_class=CrashStore)
    complete = provider.complete

    def with_compression_usage(messages, tools):
        response = complete(messages, tools)
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
            return response.model_copy(
                update={"usage": USAGE.model_copy(update={"output_tokens": compression_usage})}
            )
        return response

    monkeypatch.setattr(provider, "complete", with_compression_usage)
    task.execution = TaskExecutionConfig.for_new_task(
        exploration_policy="bounded_v1", tool_contract_version="recovery_v1"
    )
    task.budget = TaskBudget.for_new_task(
        max_context_tokens=5000, max_output_tokens=10000, max_steps=10, max_cost_usd=None
    )
    if crash_after_compaction:
        with pytest.raises(KeyboardInterrupt, match="after accounted compaction"):
            runtime.run(task)
        runtime = AgentRuntime(provider, runtime.gateway, state_store=store)
        result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    else:
        result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    frozen = store.get_checkpoint(task.id).last_harness_compaction.harness_state
    assert frozen.budget.output_limit == 10000 - 40 - 8192
    assert runtime.model_accounting.output_tokens == 60 + compression_usage
    assert len(provider.requests) == 4  # Two reads, one compression, one final answer.
    assert (
        store.list_task_provider_attempts(task.id)[-1].output_reservation_tokens == final_allowance
    )
    reminders = [
        m for m in provider.requests[-1][0] if m.content.startswith("Finalization required now.")
    ]
    assert len(reminders) == (1 if compression_usage >= 1768 else 0)


@pytest.mark.parametrize("context_limit", [2500, 5000])
def test_wide_compaction_cannot_spend_final_reserve(tmp_path, context_limit):
    _, task, _, store = setup_runtime(tmp_path)
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-final",
                        name="read_file",
                        arguments={"path": "large.txt", "max_chars": 8000},
                    )
                ],
                usage=USAGE.model_copy(update={"input_tokens": 5000, "output_tokens": 1808}),
            ),
            ModelResponse(content="Done.", usage=USAGE),
        ]
    )
    provider.binding = fixture_binding()
    task.execution = TaskExecutionConfig.for_new_task(
        exploration_policy="bounded_v1", tool_contract_version="recovery_v1"
    )
    task.budget = TaskBudget.for_new_task(
        max_context_tokens=context_limit, max_output_tokens=10000, max_steps=10, max_cost_usd=None
    )
    runtime = AgentRuntime(
        provider,
        ToolGateway(ToolContext(Path(task.repository)), [ReadFileTool()]),
        state_store=store,
    )
    result = runtime.run(task)
    assert all("PATCHLOOP_CHECKPOINT_HARNESS_V1" not in m[-1].content for m, _ in provider.requests)
    if context_limit == 5000:
        assert result.status is TaskStatus.COMPLETED, result.report
        assert len(provider.requests) == 2
    else:
        assert result.runtime_condition.value == "paused"
        assert result.report.summary == "harness_compaction_output_budget_exhausted"
        assert len(provider.requests) == 1


@pytest.mark.parametrize("mid", [None, 128])
@pytest.mark.parametrize("product_policies", [False, True])
def test_layered_harness_direct_and_soft_checkpoint(tmp_path, mid, product_policies):
    runtime, task, provider, store = setup_runtime(tmp_path, mid=mid)
    if product_policies:
        task.execution = TaskExecutionConfig.for_new_task(
            harness_summary_mid_units=mid, context_budget_policy="legacy_v1"
        )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report or result.error
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.last_harness_compaction is not None
    frozen = checkpoint.last_harness_compaction.harness_state
    assert frozen is not None
    assert frozen.todo_policy == task.execution.todo_policy
    assert frozen.task_notes_policy == task.execution.task_notes_policy
    compressions = [
        m for m, _ in provider.requests if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in m[-1].content
    ]
    assert len(compressions) == 1
    ordinary = [m for m, _ in provider.requests if m not in compressions]
    assert ordinary[1][: len(ordinary[0])] == ordinary[0]
    assert compressions[0][:-1] == ordinary[1]
    final = ordinary[-1]
    assert any((parse_context_block(m) or {}).get("kind") == "execution_state" for m in final)
    assert any((parse_context_block(m) or {}).get("kind") == "summary" for m in final)
    assert any(m.role == "tool" and m.tool_call_id == "read-2" for m in final)
    assert checkpoint.memory_manager is None
    assert checkpoint.memory_publication_state is None
    assert checkpoint.memory_retrievals == 0
    assert all("PATCHLOOP_MEMORY_" not in m.content for ms, _ in provider.requests for m in ms)
    assert frozen.observation["generation_mode"] == ("direct" if mid is None else "soft_tier_once")
    if mid is not None:
        assert frozen.observation["selected_target_exceeded"]


@pytest.mark.parametrize(
    "field", ["source", "receipt", "plan", "notes", "tools", "candidate", "budget"]
)
def test_layered_harness_publication_tampering_is_atomic(tmp_path, field):
    class CorruptStore(SQLiteStore):
        def save_checkpoint(self, checkpoint, **kwargs):
            completed = checkpoint.last_harness_compaction
            if completed is not None:
                frozen = completed.harness_state
                if field == "source":
                    frozen = frozen.model_copy(
                        update={
                            "messages": (
                                frozen.messages[0].model_copy(update={"content": "tampered"}),
                                *frozen.messages[1:],
                            )
                        }
                    )
                elif field == "receipt":
                    completed = completed.model_copy(
                        update={"accepted_response_ref": "provider-response:other"}
                    )
                elif field == "plan":
                    frozen = frozen.model_copy(update={"plan_hash": "tampered"})
                elif field == "notes":
                    frozen = frozen.model_copy(update={"notes": [{"revision": 99}]})
                elif field == "tools":
                    checkpoint = checkpoint.model_copy(update={"tool_specifications": []})
                elif field == "candidate":
                    checkpoint = checkpoint.model_copy(
                        update={"messages": checkpoint.messages[:-1]}
                    )
                else:
                    frozen = frozen.model_copy(
                        update={
                            "budget": frozen.budget.model_copy(update={"ordinary_limit": 999999})
                        }
                    )
                checkpoint = checkpoint.model_copy(
                    update={
                        "last_harness_compaction": completed.model_copy(
                            update={"harness_state": frozen}
                        )
                    }
                )
            return super().save_checkpoint(checkpoint, **kwargs)

    runtime, task, provider, store = setup_runtime(tmp_path, store_class=CorruptStore)
    result = runtime.run(task)
    assert result.status is TaskStatus.FAILED
    saved = store.get_checkpoint(task.id)
    assert saved.last_harness_compaction is None
    assert saved.pending_context_compaction.accepted_response_ref is not None
    assert (
        saved.cache_epoch_state.generation
        == runtime._assembly.context_service.epoch_generation
        == 0
    )
    assert len(provider.requests) == 3
    assert saved.output_tokens == 60


@pytest.mark.parametrize("failure", ["truncated", "unknown_usage", "connection"])
def test_layered_harness_failure_budget_and_backoff(tmp_path, failure):
    from patchloop.providers.contracts import ProviderError, ProviderErrorKind

    runtime, task, provider, store = setup_runtime(tmp_path)
    complete = provider.complete

    def fail(messages, tools):
        result = complete(messages, tools)
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
            if failure == "truncated":
                return result.model_copy(update={"finish_reason": "length"})
            if failure == "unknown_usage":
                return result.model_copy(update={"usage": ModelUsage()})
            raise ProviderError(ProviderErrorKind.CONNECTION, "offline", request_sent=False)
        return result

    provider.complete = fail
    result = runtime.run(task)
    saved = store.get_checkpoint(task.id)
    assert saved.last_harness_compaction is None
    assert saved.cache_epoch_state.generation == 0
    assert (
        len([m for m, _ in provider.requests if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in m[-1].content])
        == 1
    )
    if failure in {"unknown_usage", "truncated"}:
        assert result.runtime_condition.value == "paused"
    else:
        assert result.status is TaskStatus.COMPLETED, result.report


def test_layered_harness_cancel_during_summary_does_not_publish(tmp_path):
    runtime, task, provider, store = setup_runtime(tmp_path)
    complete = provider.complete

    def cancel(messages, tools):
        result = complete(messages, tools)
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
            store.cancel_task(task.id)
        return result

    provider.complete = cancel
    result = runtime.run(task)
    assert result.status is TaskStatus.CANCELLED, result.report
    saved = store.get_checkpoint(task.id)
    assert saved.cache_epoch_state.generation == 0
    assert saved.last_harness_compaction is None


def test_layered_harness_new_input_during_summary_is_consumed_once(tmp_path):
    from patchloop.session.models import Session, Turn, TurnRole

    runtime, task, provider, store = setup_runtime(tmp_path)
    session = store.create_session(Session(workspace_ref=task.repository))
    task = store.start_task(session.id, task, expected_version=session.version)
    complete = provider.complete

    def append_input(messages, tools):
        result = complete(messages, tools)
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
            store.append_turn(
                Turn(
                    session_id=session.id,
                    task_id=task.id,
                    role=TurnRole.USER,
                    content="Correction: keep this new instruction verbatim.",
                    client_submission_id="during-summary",
                )
            )
        return result

    provider.complete = append_input
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    final = provider.requests[-1][0]
    assert sum("keep this new instruction" in m.content for m in final) == 1
    assert store.get_checkpoint(task.id).consumed_input_sequence > 0
    assert len(provider.requests) == 4


def test_layered_harness_lease_loss_cannot_publish(tmp_path):
    from patchloop.persistence_contracts import LeaseLost

    class LostStore(SQLiteStore):
        def save_checkpoint(self, checkpoint, **kwargs):
            if checkpoint.last_harness_compaction is not None:
                raise LeaseLost(checkpoint.task_id)
            return super().save_checkpoint(checkpoint, **kwargs)

    runtime, task, provider, store = setup_runtime(tmp_path, store_class=LostStore)
    with pytest.raises(LeaseLost):
        runtime.run(task)
    saved = store.get_checkpoint(task.id)
    assert saved.last_harness_compaction is None
    assert (
        saved.cache_epoch_state.generation
        == runtime._assembly.context_service.epoch_generation
        == 0
    )
    assert saved.pending_context_compaction.accepted_response_ref is not None
    assert len(provider.requests) == 3


def test_layered_harness_repeated_compaction_and_local_rebase_keep_summary_and_notes(tmp_path):
    from patchloop.events import EventLogger
    from patchloop.tools import RewriteTodoListTool, UpdateTodoStatusTool, WriteTaskNoteTool

    _, task, provider, store = setup_runtime(tmp_path)
    task.budget = task.budget.model_copy(update={"max_steps": 18, "max_context_tokens": 10000})
    logger = EventLogger(tmp_path / "events.jsonl")
    tools = [ReadFileTool(), RewriteTodoListTool(), UpdateTodoStatusTool(), WriteTaskNoteTool()]
    runtime = AgentRuntime(
        provider,
        ToolGateway(ToolContext(Path(task.repository)), tools),
        state_store=store,
        event_logger=logger,
    )
    step = 0
    summary_sources = []

    def complete(messages, specifications):
        nonlocal step
        provider.requests.append((list(messages), list(specifications)))
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
            summary_sources.append(list(messages))
            content = {**SUMMARY, "decisions": ["carry prior checkpoint decision"]}
            return ModelResponse(content=json.dumps(content), usage=USAGE)
        step += 1
        if step == 1:
            name, args = (
                "rewrite_todo_list",
                {
                    "expected_revision": 0,
                    "items": [{"description": "Inspect evidence", "status": "in_progress"}],
                },
            )
        elif step == 2:
            name, args = (
                "write_task_note",
                {"kind": "decision", "text": "Keep the exact chosen interface."},
            )
        elif step in {3, 4, 13, 14}:
            name, args = "read_file", {"path": "large.txt", "max_chars": 8000}
        elif step < 15:
            plan = store.get_task(task.id).plan
            name, args = (
                "update_todo_status",
                {
                    "expected_revision": plan.revision,
                    "item_id": plan.items[0].id,
                    "status": "pending" if step % 2 else "in_progress",
                },
            )
        else:
            return ModelResponse(content="Done.", usage=USAGE)
        return ModelResponse(
            tool_calls=[ToolCall(id=f"call-{step}", name=name, arguments=args)], usage=USAGE
        )

    provider.complete = complete
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    events = logger.read()
    assert len(summary_sources) >= 2
    assert any(e.type == "context.local_rebase" for e in events)
    assert any("carry prior checkpoint decision" in m.content for m in summary_sources[-1])
    final = provider.requests[-1][0]
    assert any("Keep the exact chosen interface." in m.content for m in final)
    state = [
        parse_context_block(m)["payload"]
        for m in final
        if (parse_context_block(m) or {}).get("kind") == "execution_state"
    ][-1]
    assert state["plan_revision"] == store.get_task(task.id).plan.revision
    assert all(specs == provider.requests[0][1] for _, specs in provider.requests)
    assert store.get_checkpoint(task.id).memory_manager is None


def test_wide_required_suffix_stops_without_summary_and_recovery_does_not_retry(tmp_path):
    from patchloop.events import EventLogger

    runtime, task, provider, store = setup_runtime(tmp_path)
    task.execution = TaskExecutionConfig.for_new_task()
    task.budget = TaskBudget.for_new_task(max_context_tokens=5000, max_steps=4, max_cost_usd=None)
    complete = provider.complete

    def append_large_suffix(messages, tools):
        response = complete(messages, tools)
        if provider.steps == 2:
            response = response.model_copy(
                update={"content": "Unsent assistant and tool group. " * 1500}
            )
        return response

    provider.complete = append_large_suffix
    logger = EventLogger(tmp_path / "events.jsonl")
    runtime = AgentRuntime(provider, runtime.gateway, state_store=store, event_logger=logger)
    result = runtime.run(task)
    assert result.runtime_condition.value == "paused", result.report
    assert not any("PATCHLOOP_CHECKPOINT_HARNESS_V1" in m[-1].content for m, _ in provider.requests)
    saved = store.get_checkpoint(task.id)
    assert saved.append_only_state.deferred_compression_fingerprint
    calls = len(provider.requests)
    result = AgentRuntime(provider, runtime.gateway, state_store=store, event_logger=logger).resume(
        store.get_task(task.id), saved
    )
    assert result.runtime_condition.value == "paused", result.report
    assert len(provider.requests) == calls
    assert result.report.context_diagnostics["mandatory_suffix_overflows"] == 1
    assert result.report.context_diagnostics["suppressed_duplicate_requests"] == 1


def test_same_deterministic_tool_sequence_needs_fewer_wide_compactions(tmp_path):
    counts = {}
    for wide in (False, True):
        root = tmp_path / str(wide)
        root.mkdir()
        runtime, task, provider, store = setup_runtime(root)
        from patchloop.providers.contracts import ProviderBinding

        binding_values = provider.binding.model_dump(exclude={"fingerprint"})
        binding_values["capabilities"]["context_window_tokens"] = 1050000
        provider.binding = ProviderBinding.model_validate(binding_values)
        runtime = AgentRuntime(provider, runtime.gateway, state_store=store)
        if wide:
            task.execution = TaskExecutionConfig.for_new_task()
        task.budget = (
            TaskBudget.for_new_task(max_steps=12, max_repeated_actions=20, max_cost_usd=None)
            if wide
            else TaskBudget(
                max_context_tokens=8000, max_steps=12, max_repeated_actions=20, max_cost_usd=None
            )
        )
        step = 0

        def complete(messages, tools, provider=provider):
            nonlocal step
            provider.requests.append((list(messages), list(tools)))
            if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
                return ModelResponse(content=json.dumps(SUMMARY), usage=USAGE)
            step += 1
            if step <= 6:
                return ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id=f"read-{step}",
                            name="read_file",
                            arguments={"path": "large.txt", "max_chars": 8000},
                        )
                    ],
                    usage=USAGE,
                )
            return ModelResponse(content="Done.", usage=USAGE)

        provider.complete = complete
        result = runtime.run(task)
        assert result.status is TaskStatus.COMPLETED, result.report
        counts[wide] = sum(
            "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content
            for messages, _ in provider.requests
        )
        assert len(store.list_task_history(task.id, kind="tool_result")) == 6
    assert counts[False] >= 2
    assert counts[True] == 0


def test_wide_tools_todo_reproduction_and_paid_checkpoint_recovery(tmp_path, monkeypatch):
    """Mock Docker verifies runtime wiring only; real isolation has its own acceptance gate."""
    import subprocess

    from patchloop.events import EventLogger
    from patchloop.providers.base import ProviderRequestPurpose
    from patchloop.sandbox import DockerSandbox, DockerSandboxConfig, SandboxResult
    from patchloop.tools import (
        CreateFileTool,
        PermissionLevel,
        RewriteTodoListTool,
        RunCommandTool,
        ToolPolicy,
        UpdateTodoStatusTool,
    )

    class CrashStore(SQLiteStore):
        armed = True

        def commit_provider_response(self, request_id, response, **kwargs):
            saved = super().commit_provider_response(request_id, response, **kwargs)
            if self.armed and saved.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION:
                self.armed = False
                raise KeyboardInterrupt("paid checkpoint receipt")
            return saved

    _, task, provider, store = setup_runtime(tmp_path, store_class=CrashStore)
    repo = Path(task.repository)
    for command in (
        ["git", "init"],
        ["git", "add", "large.txt"],
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "fixture",
        ],
    ):
        subprocess.run(command, cwd=repo, capture_output=True, check=True)
    sandbox = DockerSandbox(DockerSandboxConfig(user="1000:1000"))
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: "sha256:fixture")
    executions = []

    def execute(command, repository, **kwargs):
        assert (repository / "repro_case.py").read_text() == "assert 2 + 2 == 4\n"
        executions.append(command)
        return SandboxResult(exit_code=0, output="reproduction succeeded", backend="docker")

    monkeypatch.setattr(sandbox, "execute", execute)
    task.execution = TaskExecutionConfig.for_new_task(
        command_execution_policy="sandboxed_argv_v1",
        repair_scope_policy="scope_check_v1",
        harness_summary_tiers_units={
            "low": 128,
            "mid_low": 256,
            "mid": 512,
            "mid_high": 1024,
            "high": 2048,
        },
    )
    task.budget = TaskBudget.for_new_task(
        max_context_tokens=10000, max_steps=12, max_cost_usd=None, max_repeated_actions=20
    )
    trace = EventLogger(tmp_path / "trace.jsonl")
    gateway = ToolGateway(
        ToolContext(repo, sandbox),
        [
            ReadFileTool(),
            CreateFileTool(),
            RewriteTodoListTool(),
            UpdateTodoStatusTool(),
            RunCommandTool(),
        ],
        policy=ToolPolicy(
            frozenset({PermissionLevel.READ, PermissionLevel.WRITE, PermissionLevel.EXECUTE}),
            require_plan_for_mutations=False,
        ),
    )
    step = 0

    def complete(messages, tools):
        nonlocal step
        provider.requests.append((list(messages), list(tools)))
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
            return ModelResponse(
                content=json.dumps(
                    {
                        "tier": "low",
                        "summary": {**SUMMARY, "decisions": ["preserved evidence " * 40]},
                    }
                ),
                usage=USAGE,
            )
        step += 1
        if step == 1:
            name, args = (
                "rewrite_todo_list",
                {
                    "expected_revision": 0,
                    "items": [{"description": "Investigate", "status": "in_progress"}],
                },
            )
        elif step == 2:
            plan = store.get_task(task.id).plan
            name, args = (
                "update_todo_status",
                {
                    "expected_revision": plan.revision,
                    "item_id": plan.items[0].id,
                    "status": "completed",
                },
            )
        elif step <= 5:
            name, args = "read_file", {"path": "large.txt", "max_chars": 8000}
        elif step == 6:
            # Three large reads force the paid checkpoint. Keep the follow-up small so the
            # subsequent reproduction cannot legitimately trigger a second checkpoint.
            name, args = "read_file", {"path": "large.txt", "max_chars": 1024}
        elif step == 7:
            name, args = "create_file", {"path": "repro_case.py", "content": "assert 2 + 2 == 4\n"}
        elif step == 8:
            name, args = "run_command", {"command": ["python", "repro_case.py"]}
        else:
            return ModelResponse(content="Done.", usage=USAGE)
        return ModelResponse(
            tool_calls=[ToolCall(id=f"step-{step}", name=name, arguments=args)], usage=USAGE
        )

    provider.complete = complete

    def runtime():
        return AgentRuntime(provider, gateway, state_store=store, event_logger=trace)

    with pytest.raises(KeyboardInterrupt, match="paid checkpoint"):
        runtime().run(task)
    result = runtime().resume(store.get_task(task.id), store.get_checkpoint(task.id))
    for _ in range(4):
        if result.runtime_condition.value != "waiting_for_approval":
            break
        for approval in store.list_approvals(task.id):
            if approval.status.value == "pending":
                from patchloop.execution.approvals import ApprovalService

                ApprovalService(store).decide_current(approval.id, approved=True, source="test")
        result = runtime().resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.report
    assert executions == [["python", "repro_case.py"]]
    compactions = [
        messages
        for messages, _ in provider.requests
        if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content
    ]
    assert len(compactions) == 1
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.last_harness_compaction.harness_state.observation["selected_target_exceeded"]
    results = [
        entry
        for entry in store.list_task_history(task.id, kind="tool_result")
        if entry.source_key.startswith("tool-result:")
    ]
    assert {entry.call_id for entry in results} == {f"step-{i}" for i in range(1, 9)}
    assert any(
        event.type == "context.trigger"
        and event.data["raw_input_units"] != event.data["soft_pressure_units"]
        for event in trace.read()
    )
    from patchloop.context.engine import ContextEngine

    ContextEngine._validate_tool_groups(checkpoint.messages)
    assert result.report.context_diagnostics["successful_compactions"] == 1
    from patchloop.context.prompts import REPAIR_SCOPE_CHECK_V1

    assert all(
        messages[0].content.count(REPAIR_SCOPE_CHECK_V1) == 1 for messages, _ in provider.requests
    )


@pytest.mark.parametrize("scope", ["off", "scope_check_v1"])
@pytest.mark.parametrize("mode", ["direct", "read", "failed_tool", "budget"])
def test_scope_prompt_does_not_add_model_rounds(tmp_path, scope, mode):
    from patchloop.context.prompts import REPAIR_SCOPE_CHECK_V1

    runtime, task, _, store = setup_runtime(tmp_path)
    task.execution = task.execution.model_copy(update={"repair_scope_policy": scope})
    task.budget = task.budget.model_copy(update={"max_context_tokens": 24000})
    responses = [ModelResponse(content="Done.", usage=USAGE)]
    if mode in {"read", "failed_tool"}:
        responses.insert(
            0,
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read",
                        name="read_file",
                        arguments={"path": "large.txt" if mode == "read" else "missing.txt"},
                    )
                ],
                usage=USAGE,
            ),
        )
    if mode == "budget":
        task.budget = task.budget.model_copy(update={"max_input_tokens": 1})
    provider = FakeProvider(responses)
    provider.binding = fixture_binding()
    result = AgentRuntime(provider, runtime.gateway, state_store=store).run(task)
    assert len(provider.requests) == (0 if mode == "budget" else len(responses))
    if mode != "budget":
        assert result.status is TaskStatus.COMPLETED, result.report
        prefixes = [messages[0].content for messages, _ in provider.requests]
        assert all(prefix == prefixes[0] for prefix in prefixes)
        assert prefixes[0].count(REPAIR_SCOPE_CHECK_V1) == (scope != "off")


@pytest.mark.parametrize("change", ["policy", "template"])
def test_scope_checkpoint_rejects_policy_or_template_change(tmp_path, monkeypatch, change):
    import patchloop.context.prompts as prompts
    from patchloop.persistence import CheckpointSchemaError
    from tests.integration.test_context_recovery import _CrashAfterFirstStep

    runtime, task, _, store = setup_runtime(tmp_path, store_class=_CrashAfterFirstStep)
    task.execution = task.execution.model_copy(update={"repair_scope_policy": "scope_check_v1"})
    with pytest.raises(KeyboardInterrupt):
        runtime.run(task)
    saved_task, checkpoint = store.get_task(task.id), store.get_checkpoint(task.id)
    if change == "policy":
        saved_task.execution = saved_task.execution.model_copy(
            update={"repair_scope_policy": "off"}
        )
        checkpoint = checkpoint.model_copy(
            update={
                "context_config_hash": runtime._assembly.lifecycle.context_identity(
                    saved_task, checkpoint.tool_specifications
                )
            }
        )
        saved_task = store.get_task(task.id)
    else:
        monkeypatch.setattr(
            prompts, "REPAIR_SCOPE_CHECK_V1", prompts.REPAIR_SCOPE_CHECK_V1 + " changed"
        )
    with pytest.raises(CheckpointSchemaError, match="configuration conflicts"):
        runtime.resume(saved_task, checkpoint)
