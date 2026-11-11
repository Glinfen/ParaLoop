"""Entry-scoped rebuilding must retain reconciliation, logging and accounting."""

import pytest

from patchloop.agent_loop import AgentRuntime
from patchloop.agent_loop.loop import AgentLoop
from patchloop.domain import Task, TaskStatus
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse, ModelUsage
from patchloop.tools import ToolContext, ToolGateway
from tests.support.runtime_hooks import intercept_model_calls


def test_resume_drives_the_task_returned_by_reconciliation(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "runtime.db")
    provider = FakeProvider([ModelResponse(content="resumed", usage=ModelUsage(input_tokens=7))])
    runtime = AgentRuntime(provider, ToolGateway(ToolContext(tmp_path), []), state_store=store)
    task = Task(goal="resume after an unsent request", repository=str(tmp_path))

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt("before dispatch")

    restore_requests = intercept_model_calls(runtime, interrupt)
    with pytest.raises(KeyboardInterrupt, match="before dispatch"):
        runtime.run(task)
    restore_requests()

    reconciled = []
    advanced = []
    reconcile = runtime._assembly.tools.reconcile
    advance = AgentLoop.advance

    def replace_task(task):
        # Store reconciliation can return a new Task rather than mutating its input.
        current = reconcile(task).model_copy(deep=True)
        reconciled.append(current)
        return current

    def observe(loop, task, checkpoint):
        advanced.append(task)
        return advance(loop, task, checkpoint)

    monkeypatch.setattr(runtime._assembly.tools, "reconcile", replace_task)
    monkeypatch.setattr(AgentLoop, "advance", observe)
    result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))

    assert result.status is TaskStatus.COMPLETED
    assert result is reconciled[0] is advanced[0]
    assert len(provider.requests) == 1
    assert runtime.model_accounting.input_tokens == result.report.input_tokens == 7


def test_sequential_tasks_use_current_ledger_and_replaced_logger(tmp_path):
    first_log = EventLogger(tmp_path / "first.jsonl")
    second_log = EventLogger(tmp_path / "second.jsonl")
    runtime = AgentRuntime(
        FakeProvider(
            [
                ModelResponse(content="first", usage=ModelUsage(input_tokens=11)),
                ModelResponse(content="second", usage=ModelUsage(input_tokens=3)),
            ]
        ),
        ToolGateway(ToolContext(tmp_path), []),
        first_log,
    )
    first = runtime.run(Task(goal="first task", repository=str(tmp_path)))
    first_events = first_log.read()
    runtime.event_logger = second_log
    second = runtime.run(Task(goal="second task", repository=str(tmp_path)))

    assert first.status is second.status is TaskStatus.COMPLETED
    assert first.report.input_tokens == 11
    assert second.report.input_tokens == runtime.model_accounting.input_tokens == 3
    assert first_log.read() == first_events
    assert {event.task_id for event in second_log.read()} == {second.id}
    assert {event.type for event in second_log.read()} >= {
        "task.started",
        "model.completed",
        "task.completed",
    }
