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


@pytest.mark.parametrize("mid", [None, 128])
@pytest.mark.parametrize("product_policies", [False, True])
def test_layered_harness_direct_and_soft_checkpoint(tmp_path, mid, product_policies):
    runtime, task, provider, store = setup_runtime(tmp_path, mid=mid)
    if product_policies:
        task.execution = TaskExecutionConfig.for_new_task(harness_summary_mid_units=mid)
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
    assert saved.cache_epoch_state.generation == runtime._context_service.epoch_generation == 0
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
    assert saved.cache_epoch_state.generation == runtime._context_service.epoch_generation == 0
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
