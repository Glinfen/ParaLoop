"""A diagnostic reference commits atomically with its tool observation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import patchloop.persistence.history as history
from patchloop.domain import ErrorKind, Task, TaskExecutionConfig, ToolCall, ToolResult
from patchloop.persistence import SQLiteStore
from patchloop.tools.contracts import argument_failure, backend_failure


def task_for(repository: Path) -> Task:
    return Task(
        goal="Inspect failure",
        repository=str(repository),
        execution=TaskExecutionConfig(tool_contract_version="recovery_v1"),
    )


def test_diagnostic_and_result_share_commit_and_task_scope(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path)
    other = task_for(tmp_path)
    store.save_task(task)
    store.save_task(other)
    call = ToolCall(id="bad", name="search_text", arguments={"query": "x", "path": ""})
    failure = argument_failure(
        "empty_path", "Use '.'", field_paths=["path"], issue="empty", resource_key="empty-path"
    )
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=False,
        output=failure.message,
        error_kind=ErrorKind.INVALID_ARGUMENTS,
        failure=failure,
    )
    store.commit_tool_result(task.id, call, result)
    saved = store.get_tool_result(task.id, call.id)
    assert saved is not None and saved.failure is not None
    assert saved.failure.diagnostic_ref == result.failure.diagnostic_ref  # type: ignore[union-attr]
    diagnostic, status = store.get_tool_diagnostic(task.id, call.id)
    assert status == "recorded"
    assert diagnostic is not None
    assert diagnostic.code == "empty_path"
    assert diagnostic.suggestions
    page = store.read_history(task.id, saved.failure.diagnostic_ref)  # type: ignore[arg-type]
    assert json.loads(page.content)["code"] == "empty_path"
    with pytest.raises(KeyError):
        store.read_history(other.id, saved.failure.diagnostic_ref)  # type: ignore[arg-type]


def test_diagnostic_failure_rolls_back_tool_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path)
    store.save_task(task)
    call = ToolCall(id="bad", name="search_text")
    failure = argument_failure("invalid_arguments", "bad")
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=False,
        output="bad",
        error_kind=ErrorKind.INVALID_ARGUMENTS,
        failure=failure,
    )

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected diagnostic failure")

    monkeypatch.setattr(history, "append_tool_diagnostic_tx", fail)
    with pytest.raises(RuntimeError, match="injected diagnostic failure"):
        store.commit_tool_result(task.id, call, result)
    assert store.get_tool_result(task.id, call.id) is None
    assert store.get_tool_diagnostic(task.id, call.id) == (None, "not_recorded")


def test_oversize_stack_has_explicit_incomplete_marker(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path)
    store.save_task(task)
    call = ToolCall(id="large", name="read_file", arguments={"path": "a.txt"})
    failure = backend_failure(
        "execution_error", "read failed", invoked=True, exception_type="OSError"
    )
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=False,
        output="read failed",
        error_kind=ErrorKind.EXECUTION_ERROR,
        failure=failure,
    )
    result._captured_stack = "trace " * 400_000
    store.commit_tool_result(task.id, call, result)
    diagnostic, status = store.get_tool_diagnostic(task.id, call.id)
    assert status == "capture_incomplete"
    assert diagnostic is not None and diagnostic.capture_incomplete
    assert diagnostic.stack is None


def test_diagnostic_redacts_arguments_and_captured_stack(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path)
    store.save_task(task)
    call = ToolCall(
        id="secret", name="read_file", arguments={"path": "a.txt", "password": "sensitive-value"}
    )
    failure = backend_failure("execution_error", "secret=sensitive-value", invoked=True)
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=False,
        output="secret=sensitive-value",
        error_kind=ErrorKind.EXECUTION_ERROR,
        failure=failure,
    )
    result._captured_stack = "Traceback: secret=sensitive-value"
    store.commit_tool_result(task.id, call, result)
    diagnostic, status = store.get_tool_diagnostic(task.id, call.id)
    assert status == "recorded" and diagnostic is not None
    assert "sensitive-value" not in diagnostic.model_dump_json()
    assert "[REDACTED]" in diagnostic.model_dump_json()
