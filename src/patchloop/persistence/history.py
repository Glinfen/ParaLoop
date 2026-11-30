"""Raw history, evidence catalogs, tool display records and diagnostic storage."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime

import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.rows as db_rows
from patchloop.context.fragments import EvidenceFragment, FragmentCatalog
from patchloop.context.history import (
    HISTORY_BODY_QUOTA_BYTES,
    HISTORY_CAPTURE_LIMIT_BYTES,
    READ_HISTORY_MAX_CHARS,
    HistoryEntry,
    HistoryKind,
    HistoryPage,
    content_hash,
    history_id,
)
from patchloop.context.presentation import ToolDiagnosticV1
from patchloop.context.summary_evidence import Source
from patchloop.domain import (
    ToolCall,
    ToolResult,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
)
from patchloop.sqlite_support import (
    connect,
    connect_write,
)
from patchloop.tools.diagnostics import suggestions_for


def append_history_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task_id: str,
    *,
    source_key: str,
    kind: HistoryKind,
    content: str | None,
    created_at: datetime | None = None,
    readable: bool = True,
    capture_incomplete: bool = False,
    missing_bytes: int = 0,
    request_id: str | None = None,
    call_id: str | None = None,
    event_id: str | None = None,
) -> HistoryEntry:
    db_rows.require_task(resources, connection, task_id)
    redacted = None if content is None else resources.redactor.redact_text(content)
    source_hash = content_hash(redacted or "")
    key = history_id(task_id, source_key)
    existing = connection.execute(
        "SELECT * FROM task_history WHERE task_id = ? AND source_key = ?",
        (task_id, source_key),
    ).fetchone()
    if existing is not None:
        entry = HistoryEntry.model_validate(dict(existing))
        quota_omitted = (
            kind in {"tool_result", "tool_diagnostic"}
            and redacted is not None
            and entry.content is None
            and not entry.readable
            and entry.capture_incomplete
            and entry.missing_bytes == missing_bytes + len(redacted.encode("utf-8"))
            and entry.content_sha256 == source_hash
        )
        if (
            entry.history_id != key
            or entry.kind != kind
            or (not quota_omitted and entry.content != redacted)
            or (not quota_omitted and entry.readable != readable)
            or (not quota_omitted and entry.capture_incomplete != capture_incomplete)
            or (not quota_omitted and entry.missing_bytes != missing_bytes)
            or entry.request_id != request_id
            or entry.call_id != call_id
            or entry.event_id != event_id
        ):
            raise ValueError(f"history source changed: {source_key}")
        return entry
    if redacted is not None:
        used = int(
            connection.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) "
                "FROM task_history WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
        )
        body_size = len(redacted.encode("utf-8"))
        if used + body_size > HISTORY_BODY_QUOTA_BYTES:
            if kind not in {"tool_result", "tool_diagnostic"}:
                raise ValueError("task history body quota exceeded for core content")
            missing_bytes += body_size
            redacted = None
            capture_incomplete = True
            readable = False
    sequence = int(
        connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM task_history WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    )
    entry = HistoryEntry(
        task_id=task_id,
        history_id=key,
        sequence=sequence,
        source_key=source_key,
        kind=kind,
        created_at=created_at or datetime.now(UTC),
        content_sha256=source_hash,
        content=redacted,
        readable=readable,
        capture_incomplete=capture_incomplete,
        missing_bytes=missing_bytes,
        request_id=request_id,
        call_id=call_id,
        event_id=event_id,
    )
    connection.execute(
        """INSERT INTO task_history (
            task_id, history_id, sequence, source_key, kind, created_at,
            content_sha256, content, readable, capture_incomplete, missing_bytes,
            request_id, call_id, event_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            entry.task_id,
            entry.history_id,
            entry.sequence,
            entry.source_key,
            entry.kind,
            entry.created_at.isoformat(),
            entry.content_sha256,
            entry.content,
            int(entry.readable),
            int(entry.capture_incomplete),
            entry.missing_bytes,
            entry.request_id,
            entry.call_id,
            entry.event_id,
        ),
    )
    return entry


def register_tool_call(
    resources: StoreResources, task_id: str, call: ToolCall, *, lease_guard: LeaseGuard
) -> tuple[int, datetime]:
    safe_call = redacted_tool_call(resources, task_id, call)
    with connect_write(resources.path) as connection:
        guards.assert_guard(resources, connection, lease_guard)
        if lease_guard.task_id != task_id:
            raise LeaseLost(task_id)
        db_rows.require_task(resources, connection, task_id)
        row = connection.execute(
            "SELECT sequence, call_json, registered_at FROM task_tool_sequences "
            "WHERE task_id = ? AND call_id = ?",
            (task_id, safe_call.id),
        ).fetchone()
        if row is not None:
            if ToolCall.model_validate_json(row["call_json"]) != safe_call:
                raise ValueError("logical tool call ID conflicts with stored arguments")
            return int(row["sequence"]), datetime.fromisoformat(row["registered_at"])
        sequence = int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM task_tool_sequences WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
        )
        now = datetime.now(UTC)
        connection.execute(
            """INSERT INTO task_tool_sequences
            (task_id, call_id, sequence, call_json, registered_at)
            VALUES (?, ?, ?, ?, ?)""",
            (
                task_id,
                safe_call.id,
                sequence,
                codec.redacted_json(resources, safe_call),
                now.isoformat(),
            ),
        )
        append_history_tx(
            resources,
            connection,
            task_id,
            source_key=f"tool-request:{safe_call.id}",
            kind="tool_request",
            content=codec.redacted_json(resources, safe_call),
            created_at=now,
            call_id=safe_call.id,
        )
        return sequence, now


def get_tool_call_sequence(
    resources: StoreResources, task_id: str, call_id: str
) -> tuple[int, datetime]:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT sequence, registered_at FROM task_tool_sequences "
            "WHERE task_id = ? AND call_id = ?",
            (task_id, call_id),
        ).fetchone()
    if row is None:
        raise KeyError(call_id)
    return int(row["sequence"]), datetime.fromisoformat(row["registered_at"])


def get_registered_tool_call(resources: StoreResources, task_id: str, call_id: str) -> ToolCall:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT call_json FROM task_tool_sequences WHERE task_id = ? AND call_id = ?",
            (task_id, call_id),
        ).fetchone()
    if row is None:
        raise KeyError(call_id)
    return ToolCall.model_validate_json(row["call_json"])


def tool_call_id_for_history(resources: StoreResources, task_id: str, ref: str) -> str | None:
    """Resolve a task's indexed tool history without reading its output."""
    with connect(resources.path) as connection:
        row = connection.execute(
            """SELECT call_id FROM task_history
               WHERE task_id = ? AND history_id = ?
                 AND kind IN ('tool_request', 'tool_result', 'tool_diagnostic')""",
            (task_id, ref.removeprefix("history:")),
        ).fetchone()
    return row["call_id"] if row else None


def note_tool_sources(
    resources: StoreResources, task_id: str, ordinals: list[int]
) -> dict[int, tuple[str, bool]]:
    """Resolve only committed, readable tool output in this task."""
    if not ordinals:
        return {}
    placeholders = ",".join("?" for _ in ordinals)
    with connect(resources.path) as connection:
        rows = connection.execute(
            f"""SELECT s.sequence, h.history_id, json_extract(c.result_json, '$.success')
                FROM task_tool_sequences s
                JOIN task_history h ON h.task_id=s.task_id AND h.call_id=s.call_id
                JOIN tool_calls c ON c.task_id=s.task_id AND c.call_id=s.call_id
                WHERE s.task_id=? AND h.source_key='tool-result:' || s.call_id
                  AND h.kind='tool_result' AND h.readable=1
                  AND h.content IS NOT NULL AND s.sequence IN ({placeholders})""",
            (task_id, *ordinals),
        ).fetchall()
    return {int(seq): (f"history:{history_id}", bool(ok)) for seq, history_id, ok in rows}


def append_history(
    resources: StoreResources,
    task_id: str,
    *,
    source_key: str,
    kind: HistoryKind,
    content: str | None,
    created_at: datetime | None = None,
    readable: bool = True,
    capture_incomplete: bool = False,
    missing_bytes: int = 0,
    request_id: str | None = None,
    call_id: str | None = None,
    event_id: str | None = None,
    lease_guard: LeaseGuard | None = None,
) -> HistoryEntry:
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
        if task.session_id is not None:
            if lease_guard is None:
                raise LeaseLost(task_id)
            guards.assert_guard(resources, connection, lease_guard, task_id=task_id)
        return append_history_tx(
            resources,
            connection,
            task_id,
            source_key=source_key,
            kind=kind,
            content=content,
            created_at=created_at,
            readable=readable,
            capture_incomplete=capture_incomplete,
            missing_bytes=missing_bytes,
            request_id=request_id,
            call_id=call_id,
            event_id=event_id,
        )


def store_evidence_catalog(
    resources: StoreResources,
    task_id: str,
    catalog: FragmentCatalog,
    fragments: Sequence[EvidenceFragment],
    sources: Sequence[Source],
    *,
    lease_guard: LeaseGuard | None = None,
) -> str:
    """Atomically verify and append a frozen manifest and its readable fragments."""
    from patchloop.context.fragments import (
        segment_source,
        verify_catalog,
        verify_frozen_sources,
    )
    from patchloop.context.summary_evidence import digest
    from patchloop.security import UntrustedContentGuard

    verify_catalog(catalog, fragments)
    verify_frozen_sources(catalog, fragments, sources)
    if catalog.task_id != task_id or catalog.source_fingerprint != digest(
        [source.model_dump(mode="json") for source in sources]
    ):
        raise ValueError("evidence source manifest mismatch")
    source_refs: dict[str, list[tuple[str, str]]] = {}
    for source in sources:
        for item in segment_source(source):
            source_refs.setdefault(item.identity, []).extend(source.ref_hashes.items())
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
        if task.session_id is not None:
            if lease_guard is None:
                raise LeaseLost(task_id)
            guards.assert_guard(resources, connection, lease_guard, task_id=task_id)
        records = []
        for fragment in fragments:
            if fragment.identity not in source_refs or (
                UntrustedContentGuard(resources.redactor).inspect(fragment.visible_text).safe_text
                != fragment.visible_text
            ):
                raise ValueError("evidence fragment source mismatch or unsafe text")
            references = [*fragment.ref_hashes.items(), *source_refs[fragment.identity]]
            for ref, expected in references:
                if not ref.startswith("history:h-"):
                    raise ValueError("evidence requires immutable task history references")
                row = connection.execute(
                    "SELECT content, content_sha256, readable FROM task_history "
                    "WHERE task_id = ? AND history_id = ?",
                    (task_id, ref[8:]),
                ).fetchone()
                if (
                    row is None
                    or not row["readable"]
                    or row["content"] is None
                    or row["content_sha256"] != expected
                    or content_hash(row["content"]) != expected
                ):
                    raise ValueError("evidence_storage_unavailable: source unreadable")
            records.append(("evidence-fragment:" + fragment.identity, fragment.model_dump_json()))
        records.append(("evidence-catalog:" + catalog.catalog_hash, catalog.model_dump_json()))
        used = connection.execute(
            "SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) "
            "FROM task_history WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
        additional = 0
        for key, body in records:
            if resources.redactor.redact_text(body) != body:
                raise ValueError("evidence contains unfiltered metadata")
            previous = connection.execute(
                "SELECT content, content_sha256, readable FROM task_history "
                "WHERE task_id = ? AND source_key = ?",
                (task_id, key),
            ).fetchone()
            if previous is None:
                additional += len(body.encode("utf-8"))
            elif (
                previous["content"] != body
                or not previous["readable"]
                or previous["content_sha256"] != content_hash(body)
            ):
                raise ValueError("evidence immutable record changed")
        if used + additional > HISTORY_BODY_QUOTA_BYTES:
            raise ValueError("evidence_storage_unavailable: task quota")
        for key, body in records:
            append_history_tx(
                resources,
                connection,
                task_id,
                source_key=key,
                kind="program_publication",
                content=body,
            )
    return catalog.history_ref


def list_task_history(
    resources: StoreResources, task_id: str, *, kind: HistoryKind | None = None
) -> list[HistoryEntry]:
    with connect(resources.path) as connection:
        db_rows.require_task(resources, connection, task_id)
        if kind is None:
            rows = connection.execute(
                "SELECT * FROM task_history WHERE task_id = ? ORDER BY sequence",
                (task_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM task_history WHERE task_id = ? AND kind = ? ORDER BY sequence",
                (task_id, kind),
            ).fetchall()
    return [HistoryEntry.model_validate(dict(row)) for row in rows]


def get_history_cursor(resources: StoreResources, task_id: str) -> int:
    with connect(resources.path) as connection:
        db_rows.require_task(resources, connection, task_id)
        return int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM task_history WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
        )


def read_history(
    resources: StoreResources, task_id: str, ref: str, *, offset: int = 0, limit: int = 4_000
) -> HistoryPage:
    if (
        isinstance(offset, bool)
        or offset < 0
        or isinstance(limit, bool)
        or not 1 <= limit <= READ_HISTORY_MAX_CHARS
    ):
        raise ValueError("invalid history page bounds")
    if ref.startswith("note:"):
        parts = ref.split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            raise ValueError("unsupported note reference")
        with connect(resources.path) as connection:
            note = db_rows.require_task_note(connection, task_id, parts[1], int(parts[2]))
        return history_page_for_content(
            ref, "note_revision", note.created_at, note.model_dump_json(), offset, limit
        )
    if ref.startswith("plan:"):
        revision_text = ref[5:]
        if not revision_text.isdigit():
            raise ValueError("unsupported plan reference")
        revision = int(revision_text)
        with connect(resources.path) as connection:
            row = connection.execute(
                "SELECT content, created_at FROM task_history WHERE task_id = ? AND source_key = ?",
                (task_id, f"plan-revision:{revision}"),
            ).fetchone()
        if row is not None and row["content"] is not None:
            return history_page_for_content(
                ref,
                "plan_revision",
                datetime.fromisoformat(row["created_at"]),
                row["content"],
                offset,
                limit,
            )
        with connect(resources.path) as connection:
            task = db_rows.require_task(resources, connection, task_id)
        if task.plan is None or task.plan.revision != revision:
            raise KeyError(ref)
        return history_page_for_content(
            ref,
            "plan_revision",
            task.plan.updated_at,
            task.plan.model_dump_json(),
            offset,
            limit,
        )
    if not ref.startswith("history:h-"):
        raise ValueError("unsupported history reference")
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT * FROM task_history WHERE task_id = ? AND history_id = ?",
            (task_id, ref[8:]),
        ).fetchone()
    if row is None:
        raise KeyError(ref)
    entry = HistoryEntry.model_validate(dict(row))
    if not entry.readable or entry.content is None:
        raise ValueError("historical content is unavailable")
    if content_hash(entry.content) != entry.content_sha256:
        raise ValueError("historical content hash mismatch")
    if entry.source_key.startswith("evidence-fragment:"):
        from patchloop.context.fragments import EvidenceFragment, verify_fragment

        fragment = EvidenceFragment.model_validate_json(entry.content)
        verify_fragment(fragment)
        if entry.source_key != "evidence-fragment:" + fragment.identity:
            raise ValueError("evidence fragment identity mismatch")
        page = history_page_for_content(
            ref, entry.kind, entry.created_at, fragment.visible_text, offset, limit
        )
        return page.model_copy(
            update={
                "capture_incomplete": fragment.capture_incomplete,
                "complete": page.complete and not fragment.capture_incomplete,
                "evidence_metadata": fragment.model_dump(exclude={"visible_text"}),
            }
        )
    if offset > len(entry.content):
        raise ValueError("history offset is beyond content")
    end = min(len(entry.content), offset + limit)
    return HistoryPage(
        ref=ref,
        kind=entry.kind,
        timestamp=entry.created_at,
        hash=entry.content_sha256,
        content=entry.content[offset:end],
        next_offset=None if end == len(entry.content) else end,
        complete=end == len(entry.content) and not entry.capture_incomplete,
        capture_incomplete=entry.capture_incomplete,
    )


def history_page_for_content(
    ref: str,
    kind: HistoryKind,
    timestamp: datetime,
    content: str,
    offset: int,
    limit: int,
) -> HistoryPage:
    if offset > len(content):
        raise ValueError("history offset is beyond content")
    end = min(len(content), offset + limit)
    return HistoryPage(
        ref=ref,
        kind=kind,
        timestamp=timestamp,
        hash=content_hash(content),
        content=content[offset:end],
        next_offset=None if end == len(content) else end,
        complete=end == len(content),
        capture_incomplete=False,
    )


def get_tool_diagnostic(
    resources: StoreResources,
    task_id: str,
    call_id: str,
) -> tuple[ToolDiagnosticV1 | None, str]:
    """Read only the task's recorded diagnostic; never reconstruct old failures."""

    with connect(resources.path) as connection:
        row = connection.execute(
            """SELECT * FROM task_history
               WHERE task_id = ? AND source_key = ? AND kind = 'tool_diagnostic'""",
            (task_id, f"tool-diagnostic:{call_id}"),
        ).fetchone()
    if row is None:
        return None, "not_recorded"
    entry = HistoryEntry.model_validate(dict(row))
    if entry.content is None or not entry.readable:
        return None, "capture_incomplete"
    if content_hash(entry.content) != entry.content_sha256:
        raise ValueError("historical diagnostic hash mismatch")
    diagnostic = ToolDiagnosticV1.model_validate_json(entry.content)
    return diagnostic, "capture_incomplete" if entry.capture_incomplete else "recorded"


def append_tool_display_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task_id: str,
    call: ToolCall,
    result: ToolResult,
    capture: tuple[str, bool, int] | None,
) -> str | None:
    if capture is None:
        return None
    captured = json.loads(capture[0])
    display = captured.get("display_observation")
    if not isinstance(display, dict):
        return None
    from patchloop.security import UntrustedContentGuard

    guard = UntrustedContentGuard(resources.redactor)
    display = {
        key: guard.inspect(value).safe_text if isinstance(value, str) else value
        for key, value in display.items()
    }
    entry = append_history_tx(
        resources,
        connection,
        task_id,
        source_key=f"tool-display:{call.id}",
        kind="tool_result",
        call_id=call.id,
        content=json.dumps(
            {
                "schema_version": "tool_display_observation_v1",
                "source_kind": "tool_result",
                "call_id": call.id,
                "tool_name": call.name,
                "arguments": call.arguments,
                "success": result.success,
                "error_kind": result.error_kind,
                "observation": display,
                "full_capture_incomplete": capture[1],
                "part_of_capture_prefix": False,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    )
    return entry.ref


def tool_history_content(
    resources: StoreResources,
    result: ToolResult,
    capture: tuple[str, bool, int] | None,
    display_ref: str | None = None,
) -> str:
    if capture is None:
        return codec.redacted_json(resources, result)
    captured = json.loads(capture[0])
    if display_ref is not None:
        captured["display_observation"] = {"ref": display_ref, "part_of_capture_prefix": False}
    return json.dumps(
        {"result": json.loads(codec.redacted_json(resources, result)), "capture": captured},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def ensure_diagnostic_ref(task_id: str, result: ToolResult) -> None:
    if result.failure is None:
        return
    reference = f"history:{history_id(task_id, f'tool-diagnostic:{result.call_id}')}"
    if result.failure.diagnostic_ref != reference:
        result.failure = result.failure.model_copy(update={"diagnostic_ref": reference})


def append_tool_diagnostic_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task_id: str,
    call: ToolCall,
    result: ToolResult,
    *,
    stack: str | None,
    available_tools: set[str],
) -> None:
    failure = result.failure
    if failure is None:
        return
    diagnostic = ToolDiagnosticV1(
        type=result.error_kind.value if result.error_kind is not None else "execution_error",
        message=failure.message,
        arguments=call.arguments,
        stack=stack,
        suggestions=suggestions_for(failure, available_tools)[:3],
        history_ref=f"history:{history_id(task_id, f'tool-result:{call.id}')}",
        producer_version="p3-03",
        code=failure.code,
        phase=failure.phase,
        resource_key=failure.resource_key,
        details=failure.details.model_dump(mode="json"),
        diagnostic_ref=failure.diagnostic_ref,
    )
    content = resources.redactor.redact_text(diagnostic.model_dump_json())
    capture_incomplete = False
    missing_bytes = 0
    if len(content.encode("utf-8")) > HISTORY_CAPTURE_LIMIT_BYTES:
        original_size = len(content.encode("utf-8"))
        diagnostic = diagnostic.model_copy(
            update={
                "arguments": {},
                "stack": None,
                "capture_incomplete": True,
                "message": diagnostic.message[:400],
                "resource_key": None
                if diagnostic.resource_key is None
                else diagnostic.resource_key[:256],
                "details": {"kind": failure.details.kind},
            }
        )
        content = resources.redactor.redact_text(diagnostic.model_dump_json())
        missing_bytes = max(0, original_size - len(content.encode("utf-8")))
        capture_incomplete = True
    append_history_tx(
        resources,
        connection,
        task_id,
        source_key=f"tool-diagnostic:{call.id}",
        kind="tool_diagnostic",
        content=content,
        capture_incomplete=capture_incomplete,
        missing_bytes=missing_bytes,
        call_id=call.id,
    )


def redacted_tool_call(resources: StoreResources, task_id: str, call: ToolCall) -> ToolCall:
    safe = codec.redacted_model(resources, call, ToolCall)
    with connect(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
    if task.execution.tool_contract_version == "recovery_v1":
        safe = safe.model_copy(update={"arguments": resources.redactor.redact(safe.arguments)})
    return safe
