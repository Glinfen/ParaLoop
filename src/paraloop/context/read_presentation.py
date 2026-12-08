"""Compact file pages; coverage always describes the final model-visible prefix."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any


def visible_rows(envelope: dict[str, Any], output: str) -> list[dict[str, Any]]:
    """Recover only visible rows for re-budgeting, never the archived observation."""
    rows: list[dict[str, Any]] = []
    visible = envelope.get("visible_range") or {}
    for line in output.splitlines():
        match = re.match(r"^(\d+): (.*)$", line)
        if match:
            rows.append({"line": int(match[1]), "text": match[2]})
    if rows:
        rows[0]["start_offset"] = visible.get("start_offset", 0)
        if visible.get("partial_end"):
            rows[-1]["partial_line"] = True
            rows[-1]["end_offset"] = visible["end_offset"]
    return rows


def format_read_page(envelope: dict[str, Any]) -> None:
    """Render in place on a presentation copy; raw receipts remain unchanged."""
    rows = envelope.get("output") or []
    source = envelope["source"]
    omitted = bool(envelope.get("display_omitted") or envelope.get("output_truncated"))
    start_line = source["start_line"]
    start_offset = source.get("start_offset", 0)
    next_line, next_offset = start_line, start_offset
    visible = None
    if rows:
        first, last = rows[0], rows[-1]
        partial = bool(last.get("partial_line"))
        end_offset = last.get("end_offset", len(last["text"]))
        next_line = last["line"] if partial else last["line"] + 1
        next_offset = end_offset if partial else 0
        visible = {
            "start_line": first["line"],
            "end_line": last["line"],
            **({"start_offset": first["start_offset"]} if first.get("start_offset") else {}),
            **({"end_offset": end_offset, "partial_end": True} if partial else {}),
        }
        omitted = omitted or partial
    envelope["output"] = "\n".join(f"{row['line']}: {row['text']}" for row in rows)
    envelope["visible_range"] = visible
    envelope["display_omitted"] = omitted
    envelope["output_truncated"] = omitted
    envelope["next_read"] = (
        {
            "path": source["path"],
            "start_line": next_line,
            "start_offset": next_offset,
            **({"end_line": source["end_line"]} if source.get("end_line") else {}),
        }
        if omitted
        else None
    )
    for key in (
        "next_start_line",
        "next_start_offset",
        "effective_body_chars",
        "schema_version",
        "requested_line_count",
    ):
        envelope.pop(key, None)
    for key in ("kind", "line_grouping", "code_scopes"):
        source.pop(key, None)


def verified_read_rows(displayed: dict[str, Any], body: dict[str, Any]) -> list[dict[str, Any]]:
    """Check a compact visible prefix against its original receipt before evidence reuse."""
    if body.get("read_presentation") != "numbered_v1" or not isinstance(
        displayed.get("output"), str
    ):
        raise ValueError("invalid compact read source")
    count = len(visible_rows(displayed, displayed["output"]))
    rows: list[dict[str, Any]] = body["rows"][:count]
    expected = {**deepcopy(body), "output": rows, "output_truncated": count < len(body["rows"])}
    format_read_page(expected)
    if any(
        displayed.get(key) != expected.get(key) for key in ("output", "source", "visible_range")
    ):
        raise ValueError("visible observation changed")
    return rows
