"""Bound one unsent tool group while retaining valid JSON and readable evidence refs."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from copy import deepcopy
from typing import Any, cast

from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.history import history_id
from patchloop.domain import ToolCall, ToolResult
from patchloop.providers.base import ModelMessage
from patchloop.security import SecretRedactor, UntrustedContentGuard

TOOL_BATCH_MAX_TOKENS = 4000
TOOL_BATCH_MAX_CHARS = 16000


TOOL_LIMITS = {
    "read_file": (8000, 2000),
    "search_text": (4000, 1500),
    "search_code": (4000, 1500),
    "list_files": (4000, 1500),
    "run_tests": (8000, 2500),
    "run_command": (8000, 2500),
    "read_history": (8000, 2500),
}


def _history_page_prefix(page: dict[str, Any], length: int) -> dict[str, Any]:
    """Resize an already visible page, preserving its immutable source identity."""
    if length >= len(page["content"]):
        return dict(page)
    content = page["content"][:length]
    resized = {
        **page,
        "content": content,
        "next_offset": page["offset"] + len(content),
        "complete": False,
        "page_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "effective_limit": length,
    }
    # This derived mapping was verified against the original, larger page.
    resized.pop("visible_source_output", None)
    return resized


def _verified_evidence(body: dict[str, Any]) -> dict[str, Any]:
    """Never present safety-filtered text as a verbatim, source-hashed snippet."""
    retained = []
    omitted = 0
    omitted_hits = 0
    for hit in body["hits"]:
        snippets = [
            snippet
            for snippet in hit["snippets"]
            if hashlib.sha256(snippet["text"].encode()).hexdigest() == snippet["content_sha256"]
        ]
        omitted += len(hit["snippets"]) - len(snippets)
        if snippets:
            retained.append({**hit, "snippets": snippets})
        else:
            omitted_hits += 1
    if not omitted:
        return body
    return {
        **body,
        "hits": retained,
        "omitted_hits": body.get("omitted_hits", 0) + omitted_hits,
        "omitted_snippets": omitted,
        "evidence_omission_reason": "snippet_digest_mismatch_after_safety_filter",
        "status": body["status"] if retained else "evidence_omitted",
    }


def bound_tool_batch(
    task_id: str,
    results: Sequence[ToolResult],
    *,
    per_tool_chars: int,
    fits: Callable[[list[ModelMessage]], bool],
    redactor: SecretRedactor,
    presentations: Sequence[ModelMessage] = (),
    capture_missing: dict[str, int] | None = None,
    exploration_policy: str = "legacy_v1",
    tool_output_policy: str = "legacy_v1",
    tool_result_presentation: str = "legacy_v1",
    calls: Sequence[ToolCall] = (),
    recoverable_calls: set[str] | None = None,
    output_recovery_policy: str = "legacy_v1",
    repair_feedback: dict[str, dict[str, Any]] | None = None,
    edit_restore_access: dict[str, dict[str, Any]] | None = None,
) -> list[ModelMessage]:
    framework = tool_output_policy == "bounded_evidence_v2"
    bodies: list[object] = []
    original_omissions: list[bool] = []
    envelopes = []
    for index, result in enumerate(results):
        raw = UntrustedContentGuard(redactor).inspect(result.output).safe_text
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = raw
        if (
            exploration_policy == "bounded_v1"
            and isinstance(body, dict)
            and body.get("schema_version") == "patchloop.search-evidence.v1"
        ):
            body = _verified_evidence(body)
        previous: dict[str, Any] = {}
        critical: dict[str, object] = {}
        if result.edit_observation is not None:
            from patchloop.tools.edit_observation import edit_display

            critical["edit_observation"] = redactor.redact(edit_display(result.edit_observation))
            restore_hint = (edit_restore_access or {}).get(result.call_id)
            if restore_hint is not None:
                safe_hint = redactor.redact(restore_hint)
                safe_hint = (
                    safe_hint if safe_hint == restore_hint else {"unavailable": "redacted_identity"}
                )
                if (
                    ContextEngine.estimate_message(
                        ModelMessage(role="tool", content=json.dumps(safe_hint, ensure_ascii=False))
                    )
                    <= 128
                ):
                    critical["restore_access"] = safe_hint
        if result.call_id in (repair_feedback or {}):
            hint = redactor.redact((repair_feedback or {})[result.call_id])
            hint = {key: value for key, value in hint.items() if key != "check_id"}
            # Keep complete refs/identities; omit the entire optional hint when too large.
            if (
                ContextEngine.estimate_message(ModelMessage(role="tool", content=json.dumps(hint)))
                <= 192
            ):
                critical["repair_feedback"] = hint
        if (
            output_recovery_policy == "history_hint_v1"
            and result.tool_name in {"run_tests", "run_command"}
            and isinstance(body, dict)
            and isinstance(body.get("output_access"), dict)
        ):
            critical["output_access"] = dict(body["output_access"])
        if isinstance(body, dict):
            critical.update(
                {
                    key: body[key]
                    for key in ("history_capture_incomplete", "history_missing_bytes")
                    if key in body
                }
            )
        if result.post_edit_diagnostics is not None:
            from patchloop.tools.syntax import diagnostic_display

            critical["post_edit_diagnostics"] = redactor.redact(
                diagnostic_display(result.post_edit_diagnostics)
            )
        call = next((call for call in calls if call.id == result.call_id), None)
        if exploration_policy == "bounded_v1" and call is not None:
            critical["source"] = redactor.redact(
                {
                    key: value
                    for key, value in call.arguments.items()
                    if key in {"path", "ref", "offset", "start_line", "end_line"}
                    or (framework and key in {"command", "start_offset", "query", "pattern"})
                }
            )
        if index < len(presentations):
            try:
                previous = json.loads(presentations[index].content)
            except json.JSONDecodeError:
                # Legacy per-result normalization can cut a JSON escape. Rebuild the
                # final presentation from the durable raw result instead.
                previous = {}
            if not isinstance(previous, dict):
                previous = {}
            critical.update(
                {
                    key: previous[key]
                    for key in (
                        "metadata",
                        "source_tool_call",
                        "verification",
                        "verification_state",
                        "_tool_contract",
                        "post_edit_diagnostics",
                    )
                    if key in previous
                }
            )
        if capture_missing is not None and result.call_id in capture_missing:
            critical["capture_incomplete"] = True
            critical["missing_bytes"] = capture_missing[result.call_id]
        if (
            result.tool_name in {"rewrite_todo_list", "update_todo_status", "update_plan"}
            and result.success
            and isinstance(body, dict)
        ):
            critical.update({key: body[key] for key in ("revision", "plan_ref") if key in body})
            critical["items"] = [
                {key: item[key] for key in ("id", "status") if key in item}
                for item in body.get("items", [])
                if isinstance(item, dict)
            ]
        if result.failure is not None:
            prior_result = previous.get("result") if index < len(presentations) else None
            displayed = prior_result.get("diagnostic") if isinstance(prior_result, dict) else None
            diagnostic = redactor.redact(
                displayed if isinstance(displayed, dict) else result.failure.model_dump(mode="json")
            )
            message = diagnostic["message"]
            if isinstance(displayed, dict) and len(message) < len(
                redactor.redact_text(result.failure.message)
            ):
                diagnostic["message_truncated"] = True
            if len(message) > 1000:
                diagnostic["message"] = message[:1000]
                diagnostic["message_truncated"] = True
            if "field_paths" in diagnostic:
                diagnostic["field_paths"] = diagnostic["field_paths"][:8]
            if isinstance(displayed, dict):
                critical["result"] = {"diagnostic": diagnostic}
            else:
                critical["diagnostic"] = diagnostic
        if result.tool_name == "write_task_note" and isinstance(body, dict):
            critical.update(
                {key: body[key] for key in ("note_id", "revision", "ref") if key in body}
            )
        envelopes.append(
            {
                "call_id": result.call_id,
                "tool_name": result.tool_name,
                "success": result.success,
                "error_kind": result.error_kind,
                "history_ref": f"history:{history_id(task_id, f'tool-result:{result.call_id}')}",
                "output_truncated": False,
                **critical,
            }
        )
        if recoverable_calls is not None and result.call_id not in recoverable_calls:
            envelopes[-1].pop("history_ref", None)
            envelopes[-1].pop("source_tool_call", None)
            envelopes[-1].update(source_recoverable=False, capture_incomplete=True)
        access = envelopes[-1].get("output_access")
        if isinstance(access, dict):
            access["history_readable"] = (
                recoverable_calls is not None and result.call_id in recoverable_calls
            )
            if not access["history_readable"]:
                access["capture_status"] = "unavailable"
            elif capture_missing is not None and result.call_id in capture_missing:
                access["capture_status"] = "partial"
        bodies.append(body)
        original_omissions.append(
            bool(body.get("display_omitted")) if isinstance(body, dict) else False
        )
        if tool_result_presentation == "compact_v1":
            envelope = envelopes[-1]
            envelope["presentation_version"] = "compact_v1"
            envelope.pop("verification_state", None)
            envelope.pop("verification", None)
            metadata = envelope.get("metadata")
            if isinstance(metadata, dict):
                envelope["metadata"] = {
                    key: value
                    for key, value in metadata.items()
                    if key in {"version", "timestamp_label", "toolcall_label"}
                }
            if result.tool_name == "update_todo_status" and result.success and call is not None:
                items = critical.get("items")
                envelope["items"] = [
                    item
                    for item in (items if isinstance(items, list) else [])
                    if isinstance(item, dict)
                    and item.get("id") == call.arguments.get("item_id")
                    and critical.get("revision") != call.arguments.get("expected_revision")
                ]
            if result.validation is not None:
                record = result.validation
                envelope["verification"] = {
                    "command_kind": record.command_kind,
                    "outcome": record.command_outcome,
                }
            if (
                isinstance(body, dict)
                and result.success
                and result.tool_name
                in {"rewrite_todo_list", "update_todo_status", "update_plan", "write_task_note"}
            ):
                bodies[-1] = None
            if isinstance(body, dict) and result.tool_name in {"run_tests", "run_command"}:
                body = {
                    key: value
                    for key, value in body.items()
                    if key
                    in {
                        "command",
                        "termination",
                        "exit_code",
                        "output",
                        "output_presentation",
                        "stdout",
                        "stderr",
                        "output_truncated",
                        "stdout_bytes",
                        "stderr_bytes",
                        "capture_incomplete",
                    }
                }
        if isinstance(body, dict) and result.tool_name in {"run_tests", "run_command"}:
            envelopes[-1].update(
                {
                    key: value
                    for key, value in body.items()
                    if key not in {"output", "output_access"}
                }
            )
            bodies[-1] = body.get("output", "")
        if framework:
            chars, units_limit = TOOL_LIMITS.get(result.tool_name, (8000, 2000))
            if (
                result.tool_name == "read_file"
                and isinstance(body, dict)
                and body.get("read_presentation") == "numbered_v1"
            ):
                units_limit = 3000
            envelopes[-1]["presentation_limits"] = {
                "body_chars": min(chars, per_tool_chars),
                "message_units": units_limit,
            }
            if isinstance(body, dict) and body.get("schema_version") == (
                "patchloop.bounded-observation.v2"
            ):
                envelopes[-1].update({key: value for key, value in body.items() if key != "rows"})
                envelopes[-1]["display_omitted"] = True
                bodies[-1] = body["rows"]

    return allocate_tool_bodies(
        results,
        envelopes,
        bodies,
        original_omissions,
        per_tool_chars=per_tool_chars,
        fits=fits,
        framework=framework,
    )


def rebound_tool_batch(
    messages: Sequence[ModelMessage],
    *,
    per_tool_chars: int,
    fits: Callable[[list[ModelMessage]], bool],
) -> list[ModelMessage]:
    """Reallocate only the currently visible body; never reload omitted raw evidence."""
    envelopes = [json.loads(message.content) for message in messages]
    bodies = [envelope.pop("output", None) for envelope in envelopes]
    for index, envelope in enumerate(envelopes):
        if envelope.get("read_presentation") == "numbered_v1":
            from patchloop.context.read_presentation import visible_rows

            bodies[index] = visible_rows(envelope, cast(str, bodies[index]))
        # Cursors describe the visible page, not the durable capture. Reset them
        # before allocating a smaller contiguous prefix.
        if "visible_range" in envelope:
            visible_range = envelope.pop("visible_range")
            envelope["next_start_line"] = visible_range["start_line"] if visible_range else None
    results = [
        ToolResult(
            call_id=envelope["call_id"],
            tool_name=envelope["tool_name"],
            success=envelope["success"],
            output="",
        )
        for envelope in envelopes
    ]
    bounded = allocate_tool_bodies(
        results,
        envelopes,
        bodies,
        [bool(envelope.get("display_omitted")) for envelope in envelopes],
        per_tool_chars=per_tool_chars,
        fits=fits,
        framework=any("presentation_limits" in envelope for envelope in envelopes),
    )
    # Re-budgeting cannot enlarge a receipt, including omission/range metadata.
    return [
        new if len(new.content) <= len(old.content) else old
        for old, new in zip(messages, bounded, strict=True)
    ]


def allocate_tool_bodies(
    results: Sequence[ToolResult],
    envelopes: list[dict[str, Any]],
    bodies: list[object],
    original_omissions: list[bool],
    *,
    per_tool_chars: int,
    fits: Callable[[list[ModelMessage]], bool],
    framework: bool,
) -> list[ModelMessage]:
    """Pure round-robin allocation of complete lines, list items and evidence snippets."""
    envelopes = deepcopy(envelopes)
    prior_truncation = [bool(envelope.get("output_truncated")) for envelope in envelopes]
    history_pages = [
        result.tool_name == "read_history"
        and isinstance(body, dict)
        and isinstance(body.get("content"), str)
        and isinstance(body.get("offset"), int)
        and "ref" in body
        and "hash" in body
        and "next_offset" in body
        for result, body in zip(results, bodies, strict=True)
    ]
    command_streams = [
        result.tool_name in {"run_command", "run_tests"}
        and envelope.get("output_presentation") == "head_tail_v1"
        and isinstance(body, dict)
        and body.keys() <= {"stdout", "stderr"}
        and all(isinstance(text, str) for text in body.values())
        for result, envelope, body in zip(results, envelopes, bodies, strict=True)
    ]

    def message_units_limit(result: ToolResult, envelope: dict[str, Any]) -> int:
        # Keep the batch's 4000-unit cap. Compact reads can use their 8000-character
        # allowance despite JSON escaping; historical row-based reads retain 2000.
        if result.tool_name == "read_file" and envelope.get("read_presentation") == "numbered_v1":
            return 3000
        return TOOL_LIMITS.get(result.tool_name, (8000, 2000))[1]

    def render(values: Sequence[dict[str, object]]) -> list[ModelMessage]:
        rendered = deepcopy(values)
        for value in rendered:
            if value.get("read_presentation") == "numbered_v1":
                from patchloop.context.read_presentation import format_read_page

                format_read_page(value)
            value.pop("output_recovery_hint", None)
            access = value.get("output_access")
            if not isinstance(access, dict):
                continue
            output = value.get("output", "")
            access["visible_body_chars"] = (
                len(output)
                if isinstance(output, str)
                else sum(
                    len(output.get(key, ""))
                    for key in ("stdout", "stderr")
                    if isinstance(output.get(key), str)
                )
                if isinstance(output, dict)
                else 0
            )
            access["display_omitted"] = bool(
                access.get("display_omitted")
                or value.get("output_truncated")
                or value.get("display_omitted")
            )
            if (
                (access["display_omitted"] or access.get("capture_status") == "partial")
                and access.get("history_readable")
                and value.get("history_ref")
            ):
                access["next_read"] = {"ref": value["history_ref"], "offset": 0, "limit": 4000}
            else:
                access.pop("next_read", None)
            if access["display_omitted"] or access.get("capture_status") == "partial":
                value["output_recovery_hint"] = (
                    "Use next_read, then next_offset, for saved output; increasing the command's "
                    "display limit will not recover omitted text."
                    if access.get("next_read")
                    else "Saved output is unavailable; narrow the next query."
                )
            else:
                value.pop("output_recovery_hint", None)
        return [
            ModelMessage(
                role="tool",
                tool_call_id=result.call_id,
                content=json.dumps(value, ensure_ascii=False, separators=(",", ":")),
            )
            for result, value in zip(results, rendered, strict=True)
        ]

    def within(values: Sequence[dict[str, object]]) -> bool:
        messages = render(values)
        return (
            sum(len(message.content) for message in messages) <= TOOL_BATCH_MAX_CHARS
            and ContextEngine.estimate_messages(messages) <= TOOL_BATCH_MAX_TOKENS
            and (
                not framework
                or all(
                    ContextEngine.estimate_message(message)
                    <= message_units_limit(result, value)
                    and len(
                        json.dumps(
                            json.loads(message.content).get("output", ""), ensure_ascii=False
                        )
                    )
                    - 2
                    <= min(per_tool_chars, TOOL_LIMITS.get(result.tool_name, (8000, 2000))[0])
                    for result, message, value in zip(results, messages, values, strict=True)
                )
            )
            and fits(messages)
        )

    for index, envelope in enumerate(envelopes):
        envelope["output_truncated"] = True
        if command_streams[index]:
            envelope["display_omitted"] = original_omissions[index] or bool(bodies[index])
        if history_pages[index]:
            # Even a fully omitted body must retain the original ref and retry cursor.
            envelope["output"] = _history_page_prefix(cast(dict, bodies[index]), 0)

    # Advisory additions can never turn an otherwise valid minimum into a rejection.
    # Try bounded detail, then status only, then omit; durable receipts retain the facts.
    def minimum_fits() -> bool:
        return within(envelopes) and all(
            len(message.content) <= per_tool_chars for message in render(envelopes)
        )

    for key in ("repair_feedback", "restore_access", "edit_observation", "output_access"):
        if minimum_fits():
            break
        for envelope in reversed(envelopes):
            if key == "edit_observation" and isinstance(envelope.get(key), dict):
                observation = envelope[key]
                envelope[key] = {"analysis_status": observation["analysis_status"]}
                if minimum_fits():
                    break
            envelope.pop(key, None)
            if minimum_fits():
                break
    minimum = render(envelopes)
    if (
        sum(len(message.content) for message in minimum) > TOOL_BATCH_MAX_CHARS
        or ContextEngine.estimate_messages(minimum) > TOOL_BATCH_MAX_TOKENS
        or any(len(message.content) > per_tool_chars for message in minimum)
        or (
            framework
            and any(
                ContextEngine.estimate_message(message) > message_units_limit(result, envelope)
                for result, message, envelope in zip(results, minimum, envelopes, strict=True)
            )
        )
    ):
        raise ContextBudgetError(
            "tool_batch_minimum_envelope_overflow: " + ",".join(r.call_id for r in results)
            if any(e.get("presentation_version") == "compact_v1" for e in envelopes)
            else "tool_envelope_unfit"
            if framework
            else "minimum tool group envelopes exceed presentation allowance"
        )
    if not within(envelopes):
        # Capacity of mandatory context is handled at the subsequent safe compression boundary.
        # An oversized receipt/diagnostic itself cannot be silently cut.
        return minimum
    # Allocate one indivisible evidence unit per tool per round. No recursive
    # truncation of identity fields or numbered source lines is permitted.
    units: list[list[Any]] = []
    bases: list[object] = []
    for index, body in enumerate(bodies):
        if command_streams[index]:
            bases.append({})
            # Grow each command's two streams together, preserving their ends even
            # when a single long line or another tool consumes most of the budget.
            size = sum(
                len(text) + len(name) + 4 for name, text in cast(dict[str, str], body).items()
            )
            units.append([*range(256, size, 256), size])
        elif history_pages[index]:
            bases.append(_history_page_prefix(cast(dict, body), 0))
            units.append([body])
        elif isinstance(body, dict) and isinstance(body.get("hits"), list):
            bases.append(
                {
                    **body,
                    "hits": [],
                    "omitted_hits": body.get("omitted_hits", 0) + len(body["hits"]),
                }
            )
            fragments = []
            for hit in body["hits"]:
                if isinstance(hit, dict) and hit.get("snippets"):
                    for snippet in hit["snippets"]:
                        fragments.append({**hit, "snippets": [snippet]})
                else:
                    fragments.append(hit)
            units.append(fragments)
        elif isinstance(body, list):
            bases.append([])
            units.append(body)
        elif isinstance(body, str):
            bases.append("")
            units.append(body.splitlines(keepends=True))
        else:
            bases.append(None)
            units.append([body])
    for index, base in enumerate(bases):
        candidate = deepcopy(envelopes)
        candidate[index]["output"] = base
        candidate[index]["output_truncated"] = prior_truncation[index] or base != bodies[index]
        if command_streams[index]:
            candidate[index]["display_omitted"] = original_omissions[index] or base != bodies[index]
        if len(render(candidate)[index].content) <= per_tool_chars and within(candidate):
            envelopes = candidate
    stopped = set()
    for round_index in range(max((len(items) for items in units), default=0)):
        for index, items in enumerate(units):
            if round_index >= len(items) or index in stopped:
                continue
            value = deepcopy(envelopes[index].get("output"))
            unit = items[round_index]
            if command_streams[index]:
                from patchloop.sandbox_output import resize_head_tail_streams

                value = resize_head_tail_streams(cast(dict[str, str], bodies[index]), unit)
            elif isinstance(value, dict) and "hits" in value:
                existing = next(
                    (
                        hit
                        for hit in value["hits"]
                        if isinstance(hit, dict)
                        and isinstance(unit, dict)
                        and hit.get("symbol_id") is not None
                        and hit.get("symbol_id") == unit.get("symbol_id")
                    ),
                    None,
                )
                if existing is None:
                    value["hits"].append(deepcopy(unit))
                    value["omitted_hits"] -= 1
                else:
                    existing["snippets"].extend(unit["snippets"])
            elif isinstance(value, list):
                value.append(unit)
            elif isinstance(value, str):
                value += cast(str, unit)
            else:
                value = unit
            candidate = deepcopy(envelopes)
            candidate[index]["output"] = value
            candidate[index]["output_truncated"] = prior_truncation[index] or value != bodies[index]
            if command_streams[index]:
                candidate[index]["display_omitted"] = (
                    original_omissions[index] or value != bodies[index]
                )
            if history_pages[index]:
                # Apply the existing adaptive paging rule to the final batch budget too.
                # Read only the visible prefix, so reallocation never reloads omitted text.
                while len(value["content"]) > 1 and (
                    len(render(candidate)[index].content) > per_tool_chars or not within(candidate)
                ):
                    value = _history_page_prefix(value, max(1, len(value["content"]) // 2))
                    candidate[index]["output"] = value
                    candidate[index]["output_truncated"] = True
            if framework and isinstance(value, list) and value:
                row = value[-1]
                if isinstance(row, dict):
                    candidate[index].update(
                        {
                            key: row[key]
                            for key in ("next_offset", "next_start_line", "next_start_offset")
                            if key in row
                        }
                    )
                candidate[index]["display_omitted"] = (
                    value != bodies[index] or original_omissions[index]
                )
            if results[index].tool_name == "read_file" and isinstance(value, str):
                numbers = [
                    int(match[1])
                    for line in value.splitlines()
                    if (match := re.match(r"^(\d+): ", line))
                ]
                candidate[index]["visible_range"] = (
                    {"start_line": numbers[0], "end_line": numbers[-1]} if numbers else None
                )
                candidate[index]["next_start_line"] = (
                    numbers[-1] + 1
                    if numbers and (value != bodies[index] or prior_truncation[index])
                    else None
                )
            if len(render(candidate)[index].content) <= per_tool_chars and within(candidate):
                envelopes = candidate
            else:
                reduced = deepcopy(candidate)
                output = reduced[index].get("output")
                hits = output.get("hits", []) if isinstance(output, dict) else output
                if isinstance(hits, list):
                    for hit in hits:
                        if isinstance(hit, dict):
                            for key in ("reasons", "features"):
                                hit.pop(key, None)
                    reduced[index]["output_truncated"] = True
                    if len(render(reduced)[index].content) <= per_tool_chars and within(reduced):
                        envelopes = reduced
                    elif results[index].tool_name == "read_file":
                        # File pages must stay contiguous. A later short line
                        # must not leap over an omitted condition or branch.
                        stopped.add(index)
                else:
                    # Numbered output remains a contiguous prefix.
                    stopped.add(index)
    return render(envelopes)
