"""Transaction-scoped storage for immutable Session content and ordered windows."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic_core import to_jsonable_python

from patchloop.domain import ToolResult
from patchloop.persistence_contracts import CheckpointSchemaError
from patchloop.providers.base import ModelMessage, ToolSpec
from patchloop.providers.continuation import ContinuationCodec
from patchloop.session.projection import CURSOR_FIELDS, pack_field

if TYPE_CHECKING:
    from patchloop.persistence.checkpoint_models import RuntimeCheckpoint


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SessionArchive:
    """Each transaction shares content between model boundaries and working windows."""

    def __init__(self, connection: sqlite3.Connection, task_id: str):
        self.connection = connection
        self.task_id = task_id

    def store(self, value: Any) -> str:
        body = _json(value)
        key = _digest(body)
        self.connection.execute(
            "INSERT OR IGNORE INTO session_content VALUES (?, ?, ?)", (self.task_id, key, body)
        )
        return key

    def load(self, key: str) -> Any:
        row = self.connection.execute(
            "SELECT body FROM session_content WHERE task_id=? AND id=?", (self.task_id, key)
        ).fetchone()
        if row is None or _digest(row[0]) != key:
            raise CheckpointSchemaError("missing or corrupt Session content")
        return json.loads(row[0])

    def window(self, values: list[Any], *, on_append: Callable[[Any], None] | None = None) -> str:
        # Prefixes have stable identities. Only the suffix beyond an existing prefix is written.
        parent = ""
        nodes = []
        for value in values:
            body = _json(value)
            item = _digest(body)
            key = _digest(parent + ":" + item)
            nodes.append((key, parent, item, body))
            parent = key

        def known(length: int) -> bool:
            return (
                self.connection.execute(
                    "SELECT 1 FROM session_window_nodes WHERE task_id=? AND id=?",
                    (self.task_id, nodes[length - 1][0]),
                ).fetchone()
                is not None
            )

        first = len(nodes)
        if first and not known(first):
            # Most hot windows append a single item.
            lower = first - 1 if first > 1 and known(first - 1) else 0
            upper = first - 1
            while lower < upper:
                middle = (lower + upper + 1) // 2
                if known(middle):
                    lower = middle
                else:
                    upper = middle - 1
            first = lower
        if first < len(nodes):
            suffix = nodes[first:]
            if on_append is not None:
                for value in values[first:]:
                    on_append(value)
            self.connection.executemany(
                "INSERT OR IGNORE INTO session_content VALUES (?, ?, ?)",
                ((self.task_id, item, body) for _, _, item, body in suffix),
            )
            self.connection.executemany(
                "INSERT INTO session_window_nodes VALUES (?, ?, ?, ?)",
                ((self.task_id, key, base, item) for key, base, item, _ in suffix),
            )
        return parent

    def messages(self, head: str) -> list[Any]:
        if not head:
            return []
        rows = self.connection.execute(
            """WITH RECURSIVE chain(id,parent,item,depth) AS (
                 SELECT id,parent,item,0 FROM session_window_nodes WHERE task_id=? AND id=?
                 UNION ALL
                 SELECT n.id,n.parent,n.item,c.depth+1 FROM chain c JOIN session_window_nodes n
                   ON n.task_id=? AND n.id=c.parent AND c.parent<>''
               ) SELECT c.id,c.parent,c.item,b.body FROM chain c
                 JOIN session_content b ON b.task_id=? AND b.id=c.item ORDER BY c.depth DESC""",
            (self.task_id, head, self.task_id, self.task_id),
        )
        parent = ""
        result = []
        for key, previous, item, body in rows:
            if previous != parent or _digest(body) != item or _digest(parent + ":" + item) != key:
                raise CheckpointSchemaError("corrupt Session window")
            result.append(json.loads(body))
            parent = key
        if parent != head:
            raise CheckpointSchemaError("incomplete Session window")
        return result


def _cursor_origin(
    connection: sqlite3.Connection, archive: SessionArchive
) -> tuple[str | None, str | None]:
    task_id = archive.task_id
    prior = connection.execute(
        "SELECT payload_json FROM checkpoints WHERE task_id=?", (task_id,)
    ).fetchone()
    old = json.loads(prior[0]) if prior else {}
    legacy_base: str | None
    if old and old.get("schema_version", "1.0") == "1.0":
        legacy_base = archive.store(old)
    else:
        legacy_base = old.get("legacy_base")
    return _last_submitted_agent_request(connection, task_id), legacy_base


def _last_submitted_agent_request(connection: sqlite3.Connection, task_id: str) -> str | None:
    last = connection.execute(
        "SELECT r.id FROM provider_requests r JOIN session_request_inputs i ON i.request_id=r.id "
        "WHERE r.task_id=? AND r.purpose='agent_step' AND r.status<>'invalidated' AND "
        "(r.status IN ('response_ready','completed') OR EXISTS "
        "(SELECT 1 FROM provider_attempts a WHERE a.provider_request_id=r.id AND "
        "json_extract(a.payload_json,'$.request_sent') IS NOT 0)) "
        "ORDER BY r.step_index DESC,r.input_revision DESC,r.created_at DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return last[0] if last else None


def cursor_anchor(cursor: dict[str, Any]) -> str:
    return ":".join(
        cursor.get(key) or "" for key in ("state", "window", "receipt_window", "tool_catalog")
    )


@dataclass(frozen=True, slots=True)
class WindowEntry:
    value: Any
    item: str
    head: str
    redacted: bool


def _window_key(value: Any) -> tuple[str, str] | None:
    if isinstance(value, ModelMessage):
        return value.role, value.tool_call_id or (
            value.tool_calls[0].id if value.tool_calls else value.content
        )
    if isinstance(value, ToolResult):
        return "receipt", value.call_id
    if isinstance(value, ToolSpec):
        return "tool", value.name
    return None


@dataclass
class ProjectionCache:
    """Detached values from the last committed write on this store and task."""

    task_id: str
    codec: ContinuationCodec
    windows: dict[str | tuple[str, ...], list[WindowEntry]] = field(default_factory=dict)
    fields: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    first_redaction: dict[str | tuple[str, ...], int] = field(default_factory=dict)
    anchor: str = ""

    def head(self, name: str) -> str:
        window = self.windows[name]
        return window[-1].head if window else ""


class SessionDelta:
    """Prepare new content without holding SQLite's single writer lock."""

    def __init__(self, task_id: str, codec: ContinuationCodec, previous: ProjectionCache | None):
        self.cache = ProjectionCache(task_id, codec)
        self.previous = (
            previous
            if previous and previous.task_id == task_id and previous.codec is codec
            else None
        )
        self.content: dict[str, str] = {}
        self.nodes: dict[str, tuple[str, str]] = {}
        self.receipts: list[tuple[str, str, str]] = []

    def store(self, value: Any) -> str:
        body = _json(value)
        key = _digest(body)
        self.content[key] = body
        return key

    def window(self, values: list[Any]) -> str:
        parent = ""
        for value in values:
            parent = self._link(parent, self.store(value))
        return parent

    def _link(self, parent: str, item: str) -> str:
        key = _digest(parent + ":" + item)
        self.nodes[key] = parent, item
        return key

    def sequence(self, name: str | tuple[str, ...], values: list[Any] | tuple[Any, ...]) -> str:
        prior = self.previous.windows.get(name, []) if self.previous else []
        length = 0
        for old, new in zip(prior, values, strict=False):
            if old.value != new:
                break
            length += 1
        if self.previous and self.previous.first_redaction.get(name, length) < length:
            self.cache.first_redaction[name] = self.previous.first_redaction[name]
        if length == len(values) == len(prior):
            self.cache.windows[name] = prior
            return prior[-1].head if prior else ""
        saved = prior[:length]
        parent = saved[-1].head if saved else ""
        # A sliding or reordered window needs new links, but its retained bodies
        # already exist. Identity here only finds a candidate; equality authenticates reuse.
        candidates = {
            key: entry for entry in prior[length:] if (key := _window_key(entry.value)) is not None
        }
        for index, value in enumerate(values[length:], length):
            old_entry = prior[index] if index < len(prior) else None
            if candidates and (key := _window_key(value)) is not None:
                old_entry = candidates.get(key, old_entry)
            if old_entry is not None and old_entry.value == value:
                item, snapshot, redacted = old_entry.item, old_entry.value, old_entry.redacted
            else:
                raw = to_jsonable_python(value)
                safe = self.cache.codec.to_storage(raw)
                redacted = raw != safe
                snapshot = deepcopy(value)
                if name == "tool_history":
                    body = _json(safe)
                    digest = _digest(body)
                    self.receipts.append((safe["call_id"], digest, body))
                    safe = [safe["call_id"], digest]
                item = self.store(safe)
            if redacted:
                self.cache.first_redaction.setdefault(name, index)
            parent = self._link(parent, item)
            saved.append(WindowEntry(snapshot, item, parent, redacted))
        self.cache.windows[name] = saved
        return parent

    def packed(self, name: str, value: Any) -> Any:
        if isinstance(value, list):
            return ["sequence", self.sequence(name, value)]
        prior = self.previous.fields.get(name) if self.previous else None
        if prior is not None and prior[0] == value:
            self.cache.fields[name] = prior
            if self.previous and prior[1][0] == "object_ref":
                self.cache.windows.update(
                    (path, window)
                    for path, window in self.previous.windows.items()
                    if isinstance(path, tuple) and path[0] == name
                )
            return prior[1]
        ref = self._pack_value((name,), to_jsonable_python(value))
        self.cache.fields[name] = deepcopy(value), ref
        return ref

    def _pack_value(self, path: tuple[str, ...], value: Any) -> Any:
        if isinstance(value, list):
            return ["sequence", self.sequence(path, value)]
        if isinstance(value, dict):
            members = {}
            for key, item in value.items():
                if key == "continuation" and item is not None:
                    safe = self.cache.codec.to_storage({key: item})[key]
                    members[key] = pack_field(self, safe)
                else:
                    members[key] = self._pack_value((*path, key), item)
            return ["object_ref", self.store(members)]
        return pack_field(self, self.cache.codec.to_storage(value))

    def flush(self, connection: sqlite3.Connection) -> None:
        task_id = self.cache.task_id
        for call_id, key, body in self.receipts:
            row = connection.execute(
                "SELECT result_json FROM tool_calls WHERE task_id=? AND call_id=?",
                (task_id, call_id),
            ).fetchone()
            if row is None or _json(json.loads(row[0])) != body:
                self.content[key] = body
        connection.executemany(
            "INSERT OR IGNORE INTO session_content VALUES (?,?,?)",
            ((task_id, k, v) for k, v in self.content.items()),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO session_window_nodes VALUES (?,?,?,?)",
            ((task_id, k, p, i) for k, (p, i) in self.nodes.items()),
        )


def prepare_checkpoint(checkpoint: RuntimeCheckpoint, delta: SessionDelta) -> dict[str, Any]:
    cursor = delta.cache.codec.to_storage(
        checkpoint.model_dump(mode="json", include=set(CURSOR_FIELDS))
    )
    fields = {}
    special = CURSOR_FIELDS | {"schema_version", "messages", "tool_history", "tool_specifications"}
    for name, info in type(checkpoint).model_fields.items():
        if name in special or info.exclude:
            continue
        value = getattr(checkpoint, name)
        if info.exclude_if and info.exclude_if(value):
            continue
        fields[name] = delta.packed(name, value)
    return {
        **cursor,
        "schema_version": "2.0",
        "state": delta.store(fields),
        "window": delta.sequence("messages", checkpoint.messages),
        "tool_catalog": None
        if checkpoint.tool_specifications is None
        else delta.sequence("tools", checkpoint.tool_specifications),
        "receipt_window": delta.sequence("tool_history", checkpoint.tool_history),
        "has_harness_publication": checkpoint.last_harness_compaction is not None,
    }


def write_cursor(
    connection: sqlite3.Connection, delta: SessionDelta, cursor: dict[str, Any]
) -> str:
    archive = SessionArchive(connection, delta.cache.task_id)
    last_request, legacy_base = _cursor_origin(connection, archive)
    delta.flush(connection)
    cursor.update(last_agent_request_id=last_request, legacy_base=legacy_base)
    return _json(cursor)


def compact_checkpoint(connection: sqlite3.Connection, payload: dict[str, Any]) -> str:
    from patchloop.session.projection import checkpoint_cursor

    task_id = payload["task_id"]
    archive = SessionArchive(connection, task_id)
    last_request, legacy_base = _cursor_origin(connection, archive)
    # Only newly appended receipts need a database lookup. An imported checkpoint
    # may carry an observation without a canonical tool_calls row.
    observations = {(r["call_id"], _digest(_json(r))): r for r in payload.get("tool_history", [])}
    refs = [list(key) for key in observations]

    def preserve_imported(ref: list[str]) -> None:
        call_id, digest = ref
        row = connection.execute(
            "SELECT result_json FROM tool_calls WHERE task_id=? AND call_id=?", (task_id, call_id)
        ).fetchone()
        if row is None or _digest(_json(json.loads(row[0]))) != digest:
            archive.store(observations[call_id, digest])

    receipt_window = archive.window(refs, on_append=preserve_imported)
    return _json(
        checkpoint_cursor(
            archive,
            payload,
            last_request_id=last_request,
            receipt_window=receipt_window,
            legacy_base=legacy_base,
        )
    )


def expand_checkpoint(
    connection: sqlite3.Connection, body: str, *, for_resume: bool = False
) -> str:
    from patchloop.session.projection import expand_cursor

    try:
        cursor = json.loads(body)
        if not isinstance(cursor, dict) or cursor.get("schema_version") != "2.0":
            return body
        from patchloop.session.models import SessionCursor

        SessionCursor.model_validate(cursor)
        archive = SessionArchive(connection, cursor["task_id"])
        receipts = []
        for ref in archive.messages(cursor["receipt_window"]):
            if isinstance(ref, list):
                call_id, digest = ref
                row = connection.execute(
                    "SELECT result_json FROM tool_calls WHERE task_id=? AND call_id=?",
                    (archive.task_id, call_id),
                ).fetchone()
                value = json.loads(row[0]) if row is not None else None
                receipts.append(value if _digest(_json(value)) == digest else archive.load(digest))
            elif ref.startswith("content:"):
                receipts.append(archive.load(ref[8:]))
            elif ref.startswith("call:"):
                row = connection.execute(
                    "SELECT result_json FROM tool_calls WHERE task_id=? AND call_id=?",
                    (archive.task_id, ref[5:]),
                ).fetchone()
                if row is None:
                    raise CheckpointSchemaError("missing committed Session tool result")
                receipts.append(json.loads(row[0]))
            else:
                raise CheckpointSchemaError("invalid Session tool receipt reference")
        fields = expand_cursor(archive, cursor, receipts)
        if for_resume and not fields.get("pending_context_compaction"):
            from patchloop.session.projection import resume_messages

            # The request may have completed after the step's last cursor write.
            request_id = _last_submitted_agent_request(connection, archive.task_id)
            if request_id is not None:
                (boundary,) = connection.execute(
                    "SELECT boundary FROM session_request_inputs WHERE task_id=? AND request_id=?",
                    (archive.task_id, request_id),
                ).fetchone()
                fields["messages"] = resume_messages(archive, fields, json.loads(boundary))
        return _json(fields)
    except (TypeError, KeyError, ValueError) as exc:
        raise CheckpointSchemaError("invalid Session checkpoint cursor") from exc
