"""A failed publication must restore both checkpoint and publication history."""

import json

import pytest

from patchloop.context.builder import CONTEXT_PREFIX
from patchloop.context.models import ContextPublicationSnapshot
from patchloop.domain import Task, TaskExecutionConfig, ToolResult
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore, history
from patchloop.providers.base import ModelMessage
from patchloop.sqlite_support import connect


def test_checkpoint_append_reuses_committed_prefix_and_detects_mutation(tmp_path, monkeypatch):
    from patchloop.persistence import projection

    store = SQLiteStore(tmp_path / "delta.sqlite")
    task = store.create_task(Task(goal="append observations", repository=str(tmp_path)))
    checkpoint = RuntimeCheckpoint(
        task_id=task.id,
        next_step_index=0,
        messages=[ModelMessage(role="user", content="original message")],
        tool_history=[
            ToolResult(
                call_id="one", tool_name="read_file", success=True, output="original receipt"
            )
        ],
    )
    store.save_checkpoint(checkpoint)
    serialize = projection._json

    def check_delta(value):
        if isinstance(value, dict):
            assert value.get("content") != "original message"
            assert value.get("output") != "original receipt"
        return serialize(value)

    with monkeypatch.context() as patch:
        patch.setattr(projection, "_json", check_delta)
        checkpoint.messages.append(ModelMessage(role="user", content="next message"))
        checkpoint.tool_history.append(
            ToolResult(call_id="two", tool_name="read_file", success=True)
        )
        store.save_checkpoint(checkpoint)
        checkpoint.messages.insert(0, ModelMessage(role="system", content="revised prefix"))
        checkpoint.tool_history.reverse()
        store.save_checkpoint(checkpoint)
    reopened = SQLiteStore(store.path)
    assert reopened.get_checkpoint(task.id) == checkpoint
    checkpoint.messages[1].content = "edited in place"
    checkpoint.tool_history[1].output = "revised imported observation"
    store.save_checkpoint(checkpoint)
    assert reopened.get_checkpoint(task.id) == checkpoint


def test_publication_history_failure_rolls_back_checkpoint_and_history(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "state.sqlite")
    task = store.create_task(
        Task(
            goal="Publish context atomically",
            repository=str(tmp_path),
            execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
        )
    )
    old = RuntimeCheckpoint(
        task_id=task.id,
        next_step_index=0,
        messages=[
            ModelMessage(role="user", content=CONTEXT_PREFIX + json.dumps({"kind": "environment"}))
        ],
        context_publication_state=ContextPublicationSnapshot(epoch_id="old", message_indices=[0]),
    )
    store.save_checkpoint(old)
    candidate = old.model_copy(
        update={
            "next_step_index": 1,
            "context_publication_state": ContextPublicationSnapshot(
                epoch_id="new", message_indices=[0]
            ),
        }
    )
    original = history.append_history_tx
    written = []

    def fail_after_history_write(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs["kind"] == "program_publication":
            written.append(result.history_id)
            raise RuntimeError("injected publication failure")
        return result

    monkeypatch.setattr(history, "append_history_tx", fail_after_history_write)
    with connect(store.path) as connection:
        before = list(connection.iterdump())
    with pytest.raises(RuntimeError, match="injected publication"):
        store.save_checkpoint(candidate)
    assert len(written) == 1
    assert store.get_checkpoint(task.id) == old
    with connect(store.path) as connection:
        assert list(connection.iterdump()) == before
