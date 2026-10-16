from pathlib import Path

import pytest

from patchloop.domain import Task, TaskExecutionConfig
from patchloop.persistence import SQLiteStore


def test_search_json_redaction_preserves_history_reference_validation(tmp_path):
    import json

    from patchloop.context.summary_evidence import freeze_sources
    from patchloop.domain import ToolCall, ToolResult
    from patchloop.providers.base import ModelMessage

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(tmp_path))
    call = ToolCall(id="search", name="search_code", arguments={"query": "secret"})
    output = json.dumps(
        [
            {
                "path": "test_security.py",
                "snippet": 'secret = "sk-abcdefghijklmnopqrstuvwxyz123456"\nprint("done")',
            }
        ],
        indent=2,
    )
    result = store.commit_tool_result(
        task.id,
        call,
        ToolResult(
            call_id=call.id,
            tool_name=call.name,
            success=True,
            output=output,
        ),
    )
    history = store.list_task_history(task.id)
    entry = next(e for e in history if e.source_key == "tool-result:search")
    assert json.loads(entry.content)["output"] == result.output
    assert "abcdefghijklmnopqrstuvwxyz" not in entry.content
    payload = {"tool_name": call.name, "history_ref": entry.ref, "output": result.output}
    message = ModelMessage(role="tool", tool_call_id=call.id, content=json.dumps(payload))
    sources = freeze_sources([message], history, task_id=task.id, next_messages=[])
    assert sources.catalog[0].readable
    assert sources.catalog[0].history_refs == [entry.ref]
    payload["output"] = "a different observation"
    with pytest.raises(ValueError, match="ref points to different output"):
        freeze_sources(
            [message.model_copy(update={"content": json.dumps(payload)})],
            history,
            task_id=task.id,
            next_messages=[],
        )


def test_code_scope_survives_grouping_publication_and_history(tmp_path):
    import json

    from patchloop.context.fragments import (
        FragmentEvidenceState,
        build_catalog,
        freeze_fragment_sources,
        render_fragment_summary,
        visible_catalog_records,
    )
    from patchloop.context.summary_evidence import FragmentCandidate
    from patchloop.context.tool_batch import bound_tool_batch
    from patchloop.domain import ToolCall
    from patchloop.providers.base import ModelMessage
    from patchloop.security import SecretRedactor
    from patchloop.tools import ReadFileTool, ToolContext, ToolGateway

    lines = [
        "class First:",
        "    def normalize(self, value):",
        "        if value < 0:",
        "            raise ValueError('negative')",
        "        return value",
        "",
        "class Second:",
        "    def normalize(self, value):",
        "        return str(value)",
    ]
    path = tmp_path / "sample.py"
    path.write_text("\n".join(lines), encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(tmp_path))
    context = ToolContext(tmp_path)
    context.tool_output_policy = "bounded_evidence_v2"
    context.tool_contract_version = "recovery_v1"
    context.exploration_policy = "bounded_v1"
    context.layered_context = True
    gateway = ToolGateway(context, [ReadFileTool()])
    call = ToolCall(name="read_file", arguments={"path": "sample.py", "start_line": 3})
    result = gateway.execute(task.id, call)
    assert result.success
    store.commit_tool_result(task.id, call, result, history_capture=context.raw_history_capture)
    messages = bound_tool_batch(
        task.id,
        [result],
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        exploration_policy="bounded_v1",
        tool_output_policy="bounded_evidence_v2",
        calls=[call],
    )
    # Freezing is entirely from the saved observation, even after the file changes.
    path.write_text("different", encoding="utf-8")
    sources = freeze_fragment_sources(
        [ModelMessage(role="assistant", content="", tool_calls=[call]), *messages],
        store.list_task_history(task.id),
        task_id=task.id,
    )
    catalog, fragments = build_catalog(task.id, sources)
    first = next(f for f in fragments if f.qualified_symbol == "sample.First.normalize")
    assert first.visible_text == "\n".join(lines[2:5])
    assert (first.line_start, first.line_end) == (3, 5)
    assert any(f.qualified_symbol == "sample.Second.normalize" for f in fragments)
    assert not any("First" in f.visible_text for f in fragments if f.line_start == 3)
    store.store_evidence_catalog(task.id, catalog, fragments, sources)
    entry = next(e for e in catalog.entries if e.identity == first.identity)
    assert store.read_history(task.id, entry.history_ref).content == first.visible_text
    records = visible_catalog_records(catalog, fragments, {entry.alias})
    assert records[0]["qualified_symbol"] == "sample.First.normalize"
    state = FragmentEvidenceState(
        render_version="compact_links_v4",
        catalog=catalog,
        fragments=fragments,
        sources=sources,
        allowed_evidence_ids=[entry.alias],
    )
    candidate = FragmentCandidate.model_validate(
        {
            "status": "summary",
            "items": [
                {"kind": "finding", "text": "reject negative", "evidence_ids": [entry.alias]}
            ],
            "open_questions": [],
        }
    )
    assert "sample.First.normalize" in json.dumps(render_fragment_summary(candidate, state))
    tampered = json.loads(messages[0].content)
    tampered["output"][0]["text"] = "forged"
    with pytest.raises(ValueError, match="visible observation changed"):
        freeze_fragment_sources(
            [messages[0].model_copy(update={"content": json.dumps(tampered)})],
            store.list_task_history(task.id),
            task_id=task.id,
        )


def test_framework_file_capture_survives_file_change_and_bounded_batch(tmp_path):
    import json

    from patchloop.context.engine import ContextEngine
    from patchloop.context.history import history_id
    from patchloop.context.tool_batch import bound_tool_batch
    from patchloop.domain import ToolCall
    from patchloop.security import SecretRedactor
    from patchloop.tools import ReadFileTool, ToolContext, ToolGateway

    repository = tmp_path / "repository"
    repository.mkdir()
    text = "中" * 12000
    source = repository / "long.txt"
    source.write_text(text, encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(repository))
    context = ToolContext(repository)
    context.task_id = task.id
    context.state_store = store
    context.tool_output_policy = "bounded_evidence_v2"
    context.tool_contract_version = "recovery_v1"
    context.exploration_policy = "bounded_v1"
    context.layered_context = True
    gateway = ToolGateway(context, [ReadFileTool()])
    results = []
    calls = []
    for index in range(3):
        call = ToolCall(id=f"read-{index}", name="read_file", arguments={"path": "long.txt"})
        result = gateway.execute(task.id, call)
        assert result.success
        store.commit_tool_result(task.id, call, result, history_capture=context.raw_history_capture)
        results.append(result)
        calls.append(call)
    messages = bound_tool_batch(
        task.id,
        results,
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        exploration_policy="bounded_v1",
        tool_output_policy="bounded_evidence_v2",
        calls=calls,
    )
    assert ContextEngine.estimate_messages(messages) <= 4000
    assert all(ContextEngine.estimate_message(message) <= 2000 for message in messages)
    assert all(json.loads(message.content)["next_start_offset"] > 0 for message in messages)
    from patchloop.context.fragments import build_catalog, freeze_fragment_sources
    from patchloop.providers.base import ModelMessage

    frozen = freeze_fragment_sources(
        [ModelMessage(role="assistant", content="", tool_calls=calls), *messages],
        store.list_task_history(task.id),
        task_id=task.id,
    )
    visible_sources = [item for item in frozen if item.source_kind == "tool_result"]
    assert all(item.visible_text == "中" * 1000 for item in visible_sources)
    assert all(item.readable and item.origin["path"] == "long.txt" for item in visible_sources)
    catalog, fragments = build_catalog(task.id, visible_sources)
    store.store_evidence_catalog(task.id, catalog, fragments, visible_sources)
    assert store.read_history(task.id, catalog.entries[0].history_ref).content == (
        fragments[0].visible_text
    )
    source.write_text("changed", encoding="utf-8")
    ref = f"history:{history_id(task.id, 'tool-result:read-0')}"
    parts = []
    offset = 0
    while True:
        page = store.read_history(task.id, ref, offset=offset)
        parts.append(page.content)
        if page.next_offset is None:
            break
        offset = page.next_offset
    stored = json.loads("".join(parts))
    assert stored["capture"]["text"] == text
    assert not page.capture_incomplete
    from patchloop.tools.history import ReadHistoryTool

    reader = ToolGateway(context, [ReadHistoryTool()])
    replayed = []
    offset = 0
    while True:
        read_call = ToolCall(
            name="read_history", arguments={"ref": ref, "offset": offset, "limit": 8000}
        )
        result = reader.execute(task.id, read_call)
        assert result.success
        bounded = bound_tool_batch(
            task.id,
            [result],
            calls=[read_call],
            per_tool_chars=8000,
            fits=lambda _: True,
            redactor=SecretRedactor(),
            exploration_policy="bounded_v1",
            tool_output_policy="bounded_evidence_v2",
        )
        assert ContextEngine.estimate_messages(bounded) <= 2500
        content = json.loads(bounded[0].content)["output"]
        replayed.append(content["content"])
        if content["next_offset"] is None:
            break
        assert content["next_offset"] > offset
        offset = content["next_offset"]
    assert "".join(replayed) == "".join(parts)


def test_framework_protected_envelope_cannot_be_silently_cut():
    from patchloop.context.engine import ContextBudgetError
    from patchloop.context.tool_batch import bound_tool_batch
    from patchloop.domain import ToolCall, ToolResult
    from patchloop.security import SecretRedactor

    call = ToolCall(id="test", name="run_tests", arguments={"command": ["中" * 10000]})
    result = ToolResult(call_id="test", tool_name="run_tests", success=True, output="{}")
    with pytest.raises(ContextBudgetError, match="tool_envelope_unfit"):
        bound_tool_batch(
            "task",
            [result],
            calls=[call],
            per_tool_chars=8000,
            fits=lambda _: True,
            redactor=SecretRedactor(),
            exploration_policy="bounded_v1",
            tool_output_policy="bounded_evidence_v2",
        )


def test_command_display_tail_has_independent_immutable_reference(tmp_path):
    import json

    from patchloop.context.fragments import is_evidence_record
    from patchloop.domain import ToolCall, ToolResult

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(tmp_path))
    call = ToolCall(
        id="command", name="run_tests", arguments={"command": ["python", "-m", "pytest"]}
    )
    tail = "stderr tail outside capture prefix: FAILED test_example.py::test_case"
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=False,
        output=json.dumps({"exit_code": 1, "output": tail}),
    )
    captured = (
        json.dumps(
            {
                "stdout": "prefix\n" * 300000,
                "stderr": "",
                "display_observation": {
                    "text": tail,
                    "projection": "display_tail",
                    "part_of_capture_prefix": False,
                },
            }
        ),
        True,
        900,
    )
    store.commit_tool_result(task.id, call, result, history_capture=captured)
    entries = store.list_task_history(task.id)
    displayed = next(entry for entry in entries if entry.source_key == "tool-display:command")
    original = next(entry for entry in entries if entry.source_key == "tool-result:command")
    metadata = json.loads(original.content)["capture"]["display_observation"]
    assert metadata == {"ref": displayed.ref, "part_of_capture_prefix": False}
    page = store.read_history(task.id, displayed.ref)
    assert page.complete and not page.capture_incomplete
    assert json.loads(page.content)["observation"]["text"] == tail
    assert original.capture_incomplete and original.missing_bytes == 900
    assert is_evidence_record(displayed.source_key)
    cursor = store.get_history_cursor(task.id)
    store.commit_tool_result(task.id, call, result, history_capture=captured)
    assert store.get_history_cursor(task.id) == cursor


def test_display_tail_quota_exhaustion_keeps_unreadable_receipt(tmp_path, monkeypatch):
    import json

    import patchloop.persistence.history as persistence
    from patchloop.domain import ToolCall, ToolResult

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(tmp_path))
    monkeypatch.setattr(persistence, "HISTORY_BODY_QUOTA_BYTES", 1)
    call = ToolCall(id="timeout", name="run_tests", arguments={})
    result = ToolResult(call_id=call.id, tool_name=call.name, success=False, output="timeout")
    capture = (
        json.dumps(
            {
                "missing_size_known": False,
                "display_observation": {
                    "stderr": "last observed error",
                    "part_of_capture_prefix": False,
                },
            }
        ),
        True,
        0,
    )
    store.commit_tool_result(task.id, call, result, history_capture=capture)
    display = next(
        e for e in store.list_task_history(task.id) if e.source_key == "tool-display:timeout"
    )
    assert not display.readable and display.capture_incomplete and display.missing_bytes > 0
    with pytest.raises(ValueError):
        store.read_history(task.id, display.ref)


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
    import patchloop.persistence.history as persistence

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


def test_harness_model_can_page_through_bounded_history(tmp_path):
    import hashlib
    import json

    from patchloop.domain import TaskBudget, TaskStatus, ToolCall
    from patchloop.events import EventLogger
    from patchloop.providers import FakeProvider, ModelResponse
    from patchloop.runtime import AgentRuntime
    from patchloop.tools import ReadFileTool, ReadHistoryTool, ToolContext, ToolGateway

    (tmp_path / "evidence.txt").write_text(
        "".join(f'{i}: 证据 "quoted" \\path\\ with details\n' for i in range(300)),
        encoding="utf-8",
    )
    store = SQLiteStore(tmp_path / "state.db")
    trace = EventLogger(tmp_path / "trace.jsonl")
    task = Task(
        goal="Read the archived evidence",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=30, max_context_tokens=64000),
        execution=TaskExecutionConfig(
            append_only_optimization="harness_v1", tool_contract_version="recovery_v1"
        ),
    )
    pages = []

    def responses():
        yield ModelResponse(
            tool_calls=[
                ToolCall(id="original", name="read_file", arguments={"path": "evidence.txt"})
            ]
        )
        original = next(m for m in provider.requests[-1][0] if m.tool_call_id == "original")
        ref = json.loads(original.content)["history_ref"]
        offset = 0
        for index in range(25):
            yield ModelResponse(
                tool_calls=[
                    ToolCall(
                        id=f"page-{index}",
                        name="read_history",
                        arguments={"ref": ref, "offset": offset, "limit": 8000},
                    )
                ]
            )
            message = next(m for m in provider.requests[-1][0] if m.tool_call_id == f"page-{index}")
            shown = json.loads(message.content)
            page = shown["output"]
            assert shown["success"] and isinstance(page, dict)
            assert len(message.content) <= 8000
            assert page["ref"] == ref and page["offset"] == offset
            assert page["content"]
            assert page["page_sha256"] == hashlib.sha256(page["content"].encode()).hexdigest()
            pages.append(page["content"])
            if page["next_offset"] is None:
                assert page["complete"]
                break
            assert page["next_offset"] == offset + len(page["content"])
            offset = page["next_offset"]
        else:
            pytest.fail("model-visible paging did not reach EOF")
        yield ModelResponse(content="Read all archived evidence.")

    provider = FakeProvider(responses())
    runtime = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [ReadFileTool(), ReadHistoryTool()], trace),
        trace,
        store,
    )
    finished = runtime.run(task)
    assert finished.status is TaskStatus.COMPLETED, finished.result
    source = next(
        e
        for e in store.list_task_history(task.id)
        if e.call_id == "original" and e.kind == "tool_result"
    )
    assert len(pages) > 1 and "".join(pages) == source.content


@pytest.mark.parametrize("output_policy", ["legacy_v1", "bounded_evidence_v2"])
@pytest.mark.parametrize("source_chars", [2100, 9000])
def test_history_batch_reallocation_preserves_page_cursors(tmp_path, output_policy, source_chars):
    import hashlib
    import json

    from patchloop.context.engine import ContextEngine
    from patchloop.context.tool_batch import bound_tool_batch, rebound_tool_batch
    from patchloop.domain import ToolCall
    from patchloop.security import SecretRedactor
    from patchloop.tools import ReadHistoryTool, ToolContext, ToolGateway

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(_task(tmp_path))
    context = ToolContext(tmp_path)
    context.state_store, context.task_id = store, task.id
    context.tool_output_policy = output_policy
    context.tool_contract_version = "recovery_v1"
    context.exploration_policy = "bounded_v1"
    gateway = ToolGateway(context, [ReadHistoryTool()])
    offset = 17
    entries, results = [], []
    for index in range(3):
        entry = store.append_history(
            task.id,
            source_key=f"source-{index}",
            kind="tool_result",
            content=('证据 "quoted" \\path\\\n' * source_chars)[:source_chars],
            capture_incomplete=index == 2,
        )
        entries.append(entry)
        result = gateway.execute(
            task.id,
            ToolCall(
                id=f"page-{index}",
                name="read_history",
                arguments={"ref": entry.ref, "offset": offset, "limit": 8000},
            ),
        )
        assert result.success
        results.append(result)
    saved = [r.model_dump_json() for r in results]
    messages = bound_tool_batch(
        task.id,
        results,
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_output_policy=output_policy,
    )

    def fits(values):
        return ContextEngine.estimate_messages(values) <= 1800

    reduced = rebound_tool_batch(messages, per_tool_chars=8000, fits=fits)
    assert fits(reduced)
    assert reduced == rebound_tool_batch(reduced, per_tool_chars=8000, fits=fits)
    for group in (messages, reduced):
        assert ContextEngine.estimate_messages(group) <= 4000
        for entry, result, message in zip(entries, results, group, strict=True):
            page = json.loads(message.content)["output"]
            assert page["ref"] == entry.ref and page["hash"] == entry.content_sha256
            assert page["content"] and page["offset"] == offset
            end = offset + len(page["content"])
            assert page["content"] == entry.content[offset:end]
            assert page["next_offset"] == (end if end < len(entry.content) else None)
            assert page["page_sha256"] == hashlib.sha256(page["content"].encode()).hexdigest()
            assert page["capture_incomplete"] == entry.capture_incomplete
            assert page["complete"] == (end == len(entry.content) and not entry.capture_incomplete)
            if len(page["content"]) < len(json.loads(result.output)["content"]):
                assert "visible_source_output" not in page
    minimum = rebound_tool_batch(messages, per_tool_chars=8000, fits=lambda _: False)
    for entry, message in zip(entries, minimum, strict=True):
        page = json.loads(message.content)["output"]
        assert page["ref"] == entry.ref and page["offset"] == page["next_offset"] == offset
        assert page["content"] == "" and page["complete"] is False
    assert [r.model_dump_json() for r in results] == saved
