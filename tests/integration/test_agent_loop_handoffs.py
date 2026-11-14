"""Session-visible ordering at the model, tool, and terminal transaction boundaries."""

import json
import threading
from pathlib import Path

import pytest

import patchloop.persistence.journal as session_journal
import patchloop.persistence.sessions as session_rows
from patchloop.domain import (
    PromptCacheLayout,
    StepStatus,
    TaskExecutionConfig,
    TaskRuntimeCondition,
    TaskStatus,
    ToolAdditionalContext,
    ToolCall,
)
from patchloop.execution.models import ControlStatus
from patchloop.execution.ownership import ExecutionOwnershipManager
from patchloop.execution.tool_batch import ToolBatchScheduler
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.session import SessionService
from patchloop.session.models import TurnRole
from patchloop.tools import ListFilesTool, ReadFileTool, ToolContext, ToolGateway


def _service(store, repository, provider, tools=()):
    return SessionService(
        store,
        AgentRuntime(
            provider, ToolGateway(ToolContext(repository), list(tools)), state_store=store
        ),
    )


def _events(store, session_id, kind):
    return [event for event in store.list_events(session_id) if event.type == kind]


def test_frozen_epoch_keeps_declared_tools_when_live_registration_changes(tmp_path):
    store = SQLiteStore(tmp_path / "frozen.db")
    gateway = ToolGateway(ToolContext(tmp_path), [ListFilesTool()])

    class ChangingRegistry(FakeProvider):
        def complete(self, messages, tools):
            response = super().complete(messages, tools)
            if len(self.requests) == 1:
                gateway._tools["read_file"] = ReadFileTool()
            return response

    provider = ChangingRegistry(
        [
            ModelResponse(tool_calls=[ToolCall(id="kept", name="list_files", arguments={})]),
            ModelResponse(content="done"),
        ]
    )
    service = SessionService(store, AgentRuntime(provider, gateway, state_store=store))
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "inspect")
    assert service.resume(session.id).status is TaskStatus.COMPLETED
    assert [[s.name for s in tools] for _, tools in provider.requests] == [
        ["list_files"],
        ["list_files"],
    ]
    assert len(_events(store, session.id, "request/header")) == 1
    assert _events(store, session.id, "developer/message") == []
    assert [s.name for s in store.get_checkpoint(task.id).tool_specifications] == ["list_files"]


@pytest.mark.parametrize("cut", ["before_admission", "before_registration"])
def test_crash_during_pre_step_admission_preserves_turn_watermark(tmp_path, monkeypatch, cut):
    store = SQLiteStore(tmp_path / "inputs.db")
    session = SessionService(store).create(str(tmp_path))
    task = SessionService(store).start_task(session.id, "read the turn")
    turn = SessionService(store).append_message(
        session.id, "first instruction", client_submission_id="first"
    )
    first = FakeProvider([])
    service = _service(store, tmp_path, first)
    record = session_journal.append_once_tx

    def interrupt_on_turn(resources, connection, task, kind, source, data):
        if kind == "input/admitted" and data.get("turn_id") == turn.id:
            raise KeyboardInterrupt("before admission")
        return record(resources, connection, task, kind, source, data)

    def interrupt_before_request(*args, **kwargs):
        raise KeyboardInterrupt("before registration")

    with monkeypatch.context() as patch:
        if cut == "before_admission":
            patch.setattr(session_journal, "append_once_tx", interrupt_on_turn)
        else:
            patch.setattr(store, "begin_provider_request", interrupt_before_request)
        with pytest.raises(KeyboardInterrupt):
            service.resume(session.id)
    assert first.requests == []
    if cut == "before_admission":
        assert not _events(store, session.id, "input/admitted")
    else:
        assert store.get_checkpoint(task.id).consumed_input_sequence == turn.sequence
    later = service.append_message(session.id, "new instruction", client_submission_id="later")
    store = SQLiteStore(store.path)
    last = FakeProvider([ModelResponse(content="done")])
    result = _service(store, tmp_path, last).resume(session.id)
    assert result.status is TaskStatus.COMPLETED, result.report
    ((messages, _),) = last.requests
    for item in (turn, later):
        assert sum(m.content.endswith(item.content) for m in messages) == 1
        assert (
            sum(
                e.data.get("turn_id") == item.id
                for e in _events(store, session.id, "input/admitted")
            )
            == 1
        )


@pytest.mark.parametrize(
    "cut", ["before_commit", "after_commit", "earlier_input", "later_input", "pause"]
)
def test_final_answer_has_one_publication_boundary(tmp_path: Path, monkeypatch, cut):
    store = SQLiteStore(tmp_path / "state.db")
    first = FakeProvider(
        [ModelResponse(content="original answer"), ModelResponse(content="revised answer")]
    )
    service = _service(store, tmp_path, first)
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "answer the question")
    complete = store.complete_task
    fired = False

    def interrupt_inside_commit(*args, **kwargs):
        raise KeyboardInterrupt("after writing Turn, before terminal update")

    def at_publication(*args, **kwargs):
        nonlocal fired
        if fired:
            return complete(*args, **kwargs)
        fired = True
        if cut == "before_commit":
            with monkeypatch.context() as patch:
                patch.setattr(session_rows, "update_task_tx", interrupt_inside_commit)
                return complete(*args, **kwargs)
        if cut == "earlier_input":
            service.append_message(session.id, "please revise", client_submission_id="new")
        if cut == "pause":
            service.request_pause(session.id)
        result = complete(*args, **kwargs)
        if cut == "after_commit":
            raise KeyboardInterrupt("after committed answer")
        if cut == "later_input":
            service.append_message(session.id, "another question", client_submission_id="new")
        return result

    monkeypatch.setattr(store, "complete_task", at_publication)
    if cut in {"before_commit", "after_commit"}:
        with pytest.raises(KeyboardInterrupt):
            service.resume(session.id)
    else:
        service.resume(session.id)
    turns = store.list_turns(session.id)
    if cut in {"before_commit", "pause"}:
        assert turns == []
        assert store.list_steps(task.id)[0].status is not StepStatus.COMPLETED
        assert store.get_session(session.id).active_task_id == task.id
    if cut == "pause":
        assert store.get_task(task.id).runtime_condition is TaskRuntimeCondition.PAUSED
    restarted = SQLiteStore(store.path)
    empty = FakeProvider([])
    reader = _service(restarted, tmp_path, empty)
    published = reader.resume_task(task.id)
    assert published.status is TaskStatus.COMPLETED
    assert empty.requests == []
    turns = restarted.list_turns(session.id)
    assert [t.content for t in turns if t.role is TurnRole.ASSISTANT] == [
        "revised answer" if cut == "earlier_input" else "original answer"
    ]
    if cut == "earlier_input":
        assert any("please revise" in m.content for m in first.requests[-1][0])
    if cut == "later_input":
        assert turns[-1].task_id is None and turns[-1].role is TurnRole.USER
    candidates = _events(restarted, session.id, "assistant/message")
    assert len({e.data["request_id"] for e in candidates}) == len(candidates) == len(first.requests)
    assert restarted.get_session(session.id).active_task_id is None
    assert reader.start_task(session.id, "next").id != task.id


class _ContextTool(ListFilesTool):
    def __init__(self, invocations):
        self.invocations = invocations

    def run(self, arguments, context):
        self.invocations.append(self.name)
        context.add_context("Please check the previous result.", source="review")
        return "tool returned a result"


@pytest.mark.parametrize(
    "cut", ["business_failure", "batch_exception", "after_receipt", "after_admission"]
)
def test_partial_batch_delivers_context_once_on_the_next_step(tmp_path, monkeypatch, cut):
    store = SQLiteStore(tmp_path / "state.db")
    invocations = []
    tools = [_ContextTool(invocations), ReadFileTool()]
    first = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(id="first", name="list_files", arguments={}),
                    ToolCall(id="second", name="read_file", arguments={"path": "missing.txt"}),
                ]
            ),
            ModelResponse(content="done"),
        ]
    )
    service = _service(store, tmp_path, first, tools)
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "inspect files")
    get_receipt = ToolBatchScheduler.get
    save = store.save_checkpoint

    def receive(scheduler, position):
        if position == 1 and cut == "batch_exception":
            raise OSError("batch coordinator interrupted")
        receipt = get_receipt(scheduler, position)
        if position == 0 and cut == "after_receipt":
            raise KeyboardInterrupt("after receipt")
        return receipt

    def save_checkpoint(checkpoint, **kwargs):
        save(checkpoint, **kwargs)
        if checkpoint.admitting_event_ids and cut == "after_admission":
            raise KeyboardInterrupt("after admission")

    with monkeypatch.context() as patch:
        patch.setattr(ToolBatchScheduler, "get", receive)
        patch.setattr(store, "save_checkpoint", save_checkpoint)
        if cut in {"after_receipt", "after_admission"}:
            with pytest.raises(KeyboardInterrupt):
                service.resume(session.id)
        else:
            result = service.resume(session.id)
            if cut == "batch_exception":
                assert result.runtime_condition is TaskRuntimeCondition.PAUSED
            else:
                assert result.status is TaskStatus.COMPLETED
    store = SQLiteStore(store.path)
    second = FakeProvider([ModelResponse(content="done")])
    resumed = _service(store, tmp_path, second, tools)
    assert resumed.resume_task(task.id).status is TaskStatus.COMPLETED
    assert (
        _service(SQLiteStore(store.path), tmp_path, FakeProvider([]), tools)
        .resume_task(task.id)
        .status
        is TaskStatus.COMPLETED
    )
    assert invocations == ["list_files"]
    model_inputs = [messages for messages, _ in [*first.requests, *second.requests]]
    assert len(model_inputs) == 2
    for index, messages in enumerate(model_inputs):
        assert sum("Please check the previous result." in m.content for m in messages) == index
    assert [m.tool_call_id for m in model_inputs[-1] if m.role == "tool"] == ["first", "second"]
    receipt = store.get_tool_result(task.id, "first")
    assert [entry.source for entry in receipt.additional_contexts] == ["review"]
    (queued,) = _events(store, session.id, "inbox/queued")
    (admitted,) = [
        e
        for e in _events(store, session.id, "input/admitted")
        if e.data.get("event_id") == queued.id
    ]
    assert admitted.data["step"] == queued.data["available_step"] == 1
    assert [t.role for t in store.list_turns(session.id)] == [TurnRole.ASSISTANT]


def test_parallel_reads_deliver_context_in_call_order_on_the_next_step(tmp_path, monkeypatch):
    from patchloop.tools import readonly

    store = SQLiteStore(tmp_path / "reads.db")
    calls = [
        ToolCall(id=label, name="read_file", arguments={"path": f"{label}.txt"})
        for label in ("first", "second")
    ]
    for call in calls:
        (tmp_path / f"{call.id}.txt").write_text(call.id)
    provider = FakeProvider([ModelResponse(tool_calls=calls), ModelResponse(content="done")])
    service = _service(store, tmp_path, provider, [ReadFileTool()])
    session = service.create(str(tmp_path))
    task = service.start_task(
        session.id,
        "read both files",
        execution=TaskExecutionConfig.for_new_task(tool_scheduling_policy="read_parallel_v1"),
    )
    second_ready = threading.Event()
    read_bytes = readonly._read_bytes
    visited = []

    def read(path, context):
        result = read_bytes(path, context)
        visited.append(context.call_id)
        if context.call_id == "first":
            assert second_ready.wait(5)
        context.add_context(f"Review the result of {context.call_id}.", source="review")
        if context.call_id == "first":
            context.add_context("Review the result of first again.", source="review")
        else:
            second_ready.set()
        return result

    monkeypatch.setattr(readonly, "_read_bytes", read)
    result = service.resume(session.id)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert sorted(visited) == ["first", "second"]
    (before, _), (after, _) = provider.requests
    assert not any("Review the result of " in m.content for m in before)
    assert [m.content for m in after if "Review the result of " in m.content] == [
        "[review · read_file] Review the result of first.",
        "[review · read_file] Review the result of first again.",
        "[review · read_file] Review the result of second.",
    ]
    queued = _events(store, session.id, "inbox/queued")
    assert [(e.data["call_id"], e.data["ordinal"]) for e in queued] == [
        ("first", 0),
        ("first", 1),
        ("second", 0),
    ]
    assert all(e.task_id == task.id and e.data["available_step"] == 1 for e in queued)


def test_repeated_receipt_cannot_enqueue_context_absent_from_the_committed_result(
    tmp_path, monkeypatch
):
    store = SQLiteStore(tmp_path / "receipt.db")
    call = ToolCall(id="first", name="list_files", arguments={})
    provider = FakeProvider([ModelResponse(tool_calls=[call]), ModelResponse(content="done")])
    service = _service(store, tmp_path, provider, [_ContextTool([])])
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "inspect files")
    commit = store.commit_effect

    def repeat(effect, **kwargs):
        committed = commit(effect, **kwargs)
        receipt = store.get_tool_result(task.id, call.id)
        extra = ToolAdditionalContext(source="later", content="uncommitted hint")
        duplicate = receipt.model_copy(
            update={"additional_contexts": [*receipt.additional_contexts, extra]}
        )
        store.record_tool_call(task.id, call, duplicate, lease_guard=kwargs["lease_guard"])
        return committed

    monkeypatch.setattr(store, "commit_effect", repeat)
    result = service.resume(session.id)
    assert result.status is TaskStatus.COMPLETED, result.report
    (queued,) = _events(store, session.id, "inbox/queued")
    assert queued.data["source"] == "review"
    next_input, _ = provider.requests[1]
    assert not any("uncommitted hint" in m.content for m in next_input)
    assert sum("Please check the previous result." in m.content for m in next_input) == 1


@pytest.mark.parametrize("entry", ["session", "task"])
def test_ownerless_cancel_releases_session_without_dispatch(tmp_path, entry):
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [ModelResponse(tool_calls=[ToolCall(id="old", name="list_files", arguments={})])]
    )
    service = _service(store, tmp_path, provider, [ListFilesTool()])
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "list files")
    prepare = store.prepare_effect_batch

    def pause_after_response(*args, **kwargs):
        effects = prepare(*args, **kwargs)
        service.request_pause(session.id)
        return effects

    store.prepare_effect_batch = pause_after_response
    assert service.resume(session.id).runtime_condition is TaskRuntimeCondition.PAUSED
    reopened = SQLiteStore(store.path)
    empty = FakeProvider([])
    service = _service(reopened, tmp_path, empty, [ListFilesTool()])
    if entry == "session":
        control = service.request_cancel(session.id, request_id="same-cancel")
        assert control.status is ControlStatus.SETTLED
        assert service.request_cancel(session.id, request_id="same-cancel") == control
    else:
        once = service.cancel_task(task.id)
        assert service.cancel_task(task.id) == once
    assert reopened.get_task(task.id).status is TaskStatus.CANCELLED
    assert reopened.list_effects(task.id)[0].status.value == "cancelled"
    assert len(_events(reopened, session.id, "tool/result")) == 1
    assert json.loads(reopened.get_tool_result(task.id, "old").output)["backend_invoked"] is False
    assert empty.requests == []
    assert service.start_task(session.id, "new goal").id != task.id


def test_new_owner_claim_between_cancel_read_and_write_keeps_cancel_pending(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "control.db")
    provider = FakeProvider([ModelResponse(content="candidate")])
    service = _service(store, tmp_path, provider)
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "answer")
    complete = store.complete_task

    def pause_before_publication(*args, **kwargs):
        service.request_pause(session.id)
        return complete(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "complete_task", pause_before_publication)
        assert service.resume(session.id).runtime_condition is TaskRuntimeCondition.PAUSED
    manager = ExecutionOwnershipManager(store)
    holder = None
    request_cancel = store.request_cancel

    def claim_before_cancel(request, *, expected_version):
        nonlocal holder
        holder = manager.acquire(
            session_id=session.id,
            task_id=task.id,
            repository=tmp_path,
            owner_id="new-owner",
            expected_version=expected_version,
            workspace_writer=False,
        )
        return request_cancel(request, expected_version=expected_version)

    with monkeypatch.context() as patch:
        patch.setattr(store, "request_cancel", claim_before_cancel)
        cancel = service.request_cancel(session.id, request_id="racing-cancel")
    assert holder is not None
    try:
        assert cancel.status is ControlStatus.REQUESTED
        assert store.get_pending_control(task.id).id == cancel.id
        assert store.get_session(session.id).active_task_id == task.id
    finally:
        manager.release(holder)

    empty = FakeProvider([])
    resumed = _service(SQLiteStore(store.path), tmp_path, empty)
    assert resumed.resume(session.id).status is TaskStatus.CANCELLED
    assert resumed.request_cancel(session.id, request_id=cancel.id).status is ControlStatus.SETTLED
    assert store.get_session(session.id).active_task_id is None
    assert empty.requests == [] and store.list_turns(session.id) == []
    requests = _events(store, session.id, "control.requested")
    assert sum(e.data.get("control_id") == cancel.id for e in requests) == 1


def test_session_metadata_follows_effective_declarations_and_pins_each_request(tmp_path):
    store = SQLiteStore(tmp_path / "requests.db")
    session = SessionService(store).create(str(tmp_path))
    initial = SessionService(store).append_message(
        session.id, "remember this message", client_submission_id="before-start"
    )

    class RevisedRead(ReadFileTool):
        description = "Read the current contents of a file."

    registries = (
        [ListFilesTool()],
        [ListFilesTool(), ReadFileTool()],
        [ListFilesTool(), RevisedRead()],
        [RevisedRead()],
    )
    for n, registry in enumerate(registries):
        outputs = [ModelResponse(content="done")]
        if n == 0:
            outputs.insert(
                0, ModelResponse(tool_calls=[ToolCall(id="ls", name="list_files", arguments={})])
            )

        class CheckedProvider(FakeProvider):
            def complete(self, messages, tools):
                events = store.list_events(session.id)
                started = [e for e in events if e.type == "provider.request.started"][-1]
                record = store.get_provider_request(started.data["request_id"])
                assert record.session_event_sequence == started.sequence - 1
                assert any(
                    e.type == "input/admitted"
                    and e.data.get("turn_id") == initial.id
                    and e.task_id == record.task_id
                    for e in events[: record.session_event_sequence]
                )
                assert any(
                    e.type == "request/header" for e in events[: record.session_event_sequence]
                )
                return super().complete(messages, tools)

        provider = CheckedProvider(outputs)
        service = _service(store, tmp_path, provider, registry)
        task = service.start_task(
            session.id,
            f"inspect {n}",
            execution=TaskExecutionConfig(prompt_cache_layout=PromptCacheLayout.LEGACY),
        )
        assert service.resume(session.id).status is TaskStatus.COMPLETED
        requests = provider.requests
        assert [tool.name for tool in requests[0][1]] == [tool.name for tool in registry]
        hints = [
            m.content
            for m in requests[0][0]
            if m.role == "developer" and "Available tools changed." in m.content
        ]
        if n == 1:
            assert len(hints) == 1 and "Added: read_file" in hints[0]
        elif n == 3:
            assert len(hints) == 1 and "Removed: list_files" in hints[0]
        else:
            assert hints == []
        task_events = [e for e in store.list_events(session.id) if e.task_id == task.id]
        headers = [e for e in task_events if e.type == "request/header"]
        assert len(headers) == 1
        if n == 2:
            assert headers[0].data["value"]["tools"][-1]["description"] == RevisedRead.description
        if n == 0:
            candidate = next(e for e in task_events if e.type == "assistant/message")
            receipt = next(e for e in task_events if e.type == "tool/result")
            assert candidate.data["call_ids"] == ["ls"] and candidate.sequence < receipt.sequence
    assert len(_events(store, session.id, "request/context")) == 1
    assert len(_events(store, session.id, "developer/message")) == 2


@pytest.mark.parametrize("layout", [PromptCacheLayout.LEGACY, PromptCacheLayout.APPEND_ONLY])
def test_response_ready_before_a_new_turn_is_paired_without_running_its_tool(
    tmp_path, monkeypatch, layout
):
    store = SQLiteStore(tmp_path / "response.db")
    first = FakeProvider(
        [ModelResponse(tool_calls=[ToolCall(id="old-read", name="list_files", arguments={})])]
    )
    calls = []
    service = _service(store, tmp_path, first, [_ContextTool(calls)])
    session = service.create(str(tmp_path))
    task = service.start_task(
        session.id, "list files", execution=TaskExecutionConfig(prompt_cache_layout=layout)
    )

    def crash(*args, **kwargs):
        raise KeyboardInterrupt("response committed before batch")

    with monkeypatch.context() as patch:
        patch.setattr(store, "prepare_effect_batch", crash)
        with pytest.raises(KeyboardInterrupt):
            service.resume(session.id)
    assert store.list_effects(task.id) == [] and not _events(store, session.id, "assistant/message")
    turn = service.append_message(session.id, "stop listing files", client_submission_id="revised")
    store = SQLiteStore(store.path)
    second = FakeProvider([ModelResponse(content="stopped")])
    reader = _service(store, tmp_path, second, [_ContextTool(calls)])
    result = reader.resume(session.id)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert calls == []
    ((request, _),) = second.requests
    previous = next(
        i for i, m in enumerate(request) if m.tool_calls and m.tool_calls[0].id == "old-read"
    )
    assert request[previous + 1].tool_call_id == "old-read"
    assert any(turn.content in m.content for m in request[previous + 2 :])
    assert len(_events(store, session.id, "tool/result")) == 1
