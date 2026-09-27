from pathlib import Path

import pytest

from patchloop.domain import Task, TaskExecutionConfig
from patchloop.persistence import SQLiteStore


def _task(repository: Path) -> Task:
    return Task(
        goal="Inspect historical evidence",
        repository=str(repository),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )


def test_history_pages_preserve_old_redacted_content_and_task_scope(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    source = repository / "example.txt"
    source.write_text("before", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    first = store.create_task(_task(repository))
    entry = store.append_history(
        first.id,
        source_key="read:example.txt",
        kind="tool_result",
        content=source.read_text(encoding="utf-8") + ":evidence",
    )
    source.write_text("after", encoding="utf-8")

    pages = []
    offset = 0
    while True:
        page = store.read_history(first.id, entry.ref, offset=offset, limit=4)
        pages.append(page.content)
        if page.next_offset is None:
            break
        offset = page.next_offset
    assert "".join(pages) == "before:evidence"
    assert (
        store.append_history(
            first.id,
            source_key="read:example.txt",
            kind="tool_result",
            content="before:evidence",
        ).ref
        == entry.ref
    )
    with pytest.raises(ValueError, match="history source changed"):
        store.append_history(
            first.id,
            source_key="read:example.txt",
            kind="tool_result",
            content="after:evidence",
        )
    second = store.create_task(_task(repository))
    with pytest.raises(KeyError):
        store.read_history(second.id, entry.ref)
    with pytest.raises(ValueError, match="offset"):
        store.read_history(first.id, entry.ref, offset=100)


def test_history_detects_corrupt_body(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(repository))
    entry = store.append_history(
        task.id, source_key="evidence", kind="tool_result", content="original"
    )
    import sqlite3

    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE task_history SET content = 'corrupt' WHERE task_id = ? AND history_id = ?",
            (task.id, entry.history_id),
        )
    with pytest.raises(ValueError, match="hash mismatch"):
        store.read_history(task.id, entry.ref)


def test_history_quota_omission_is_explicit_and_replay_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(repository))
    import patchloop.persistence as persistence

    used = sum(len((entry.content or "").encode()) for entry in store.list_task_history(task.id))
    monkeypatch.setattr(persistence, "HISTORY_BODY_QUOTA_BYTES", used + 5)
    entry = store.append_history(
        task.id, source_key="large-tool-result", kind="tool_result", content="0123456789"
    )
    assert entry.content is None
    assert entry.capture_incomplete and entry.missing_bytes == 10
    assert not entry.readable
    assert (
        store.append_history(
            task.id, source_key="large-tool-result", kind="tool_result", content="0123456789"
        ).history_id
        == entry.history_id
    )
    with pytest.raises(ValueError, match="history source changed"):
        store.append_history(
            task.id, source_key="large-tool-result", kind="tool_result", content="abcdefghij"
        )
    with pytest.raises(ValueError, match="unavailable"):
        store.read_history(task.id, entry.ref)
    with pytest.raises(ValueError, match="quota"):
        store.append_history(
            task.id, source_key="new-user", kind="user_input", content="more than five"
        )
