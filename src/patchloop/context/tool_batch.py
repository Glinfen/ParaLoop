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


def _shrink(value: object) -> object:
    if isinstance(value, str):
        return value[: len(value) // 2]
    if isinstance(value, list):
        return value[: len(value) // 2]
    if isinstance(value, dict):
        return {key: _shrink(item) for key, item in value.items()}
    return value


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
    calls: Sequence[ToolCall] = (),
) -> list[ModelMessage]:
    framework = tool_output_policy == "bounded_evidence_v2"
    limits = {
        "read_file": (8000, 2000),
        "search_text": (4000, 1500),
        "search_code": (4000, 1500),
        "list_files": (4000, 1500),
        "run_tests": (8000, 2500),
        "run_command": (8000, 2500),
        "read_history": (8000, 2500),
    }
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
        critical: dict[str, object] = {}
        if exploration_policy == "bounded_v1":
            call = next((call for call in calls if call.id == result.call_id), None)
            if call is not None:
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
            critical.update(
                {
                    key: previous[key]
                    for key in ("metadata", "verification", "_tool_contract")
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
                "output_truncated": True,
                **critical,
            }
        )
        bodies.append(body)
        original_omissions.append(
            bool(body.get("display_omitted")) if isinstance(body, dict) else False
        )
        if framework:
            chars, units_limit = limits.get(result.tool_name, (8000, 2000))
            envelopes[-1]["presentation_limits"] = {
                "body_chars": min(chars, per_tool_chars),
                "message_units": units_limit,
            }
            if isinstance(body, dict) and result.tool_name in {"run_tests", "run_command"}:
                envelopes[-1].update({key: value for key, value in body.items() if key != "output"})
                bodies[-1] = body.get("output", "")
            if isinstance(body, dict) and body.get("schema_version") == (
                "patchloop.bounded-observation.v2"
            ):
                envelopes[-1].update({key: value for key, value in body.items() if key != "rows"})
                envelopes[-1]["display_omitted"] = True
                bodies[-1] = body["rows"]

    def render(values: Sequence[dict[str, object]]) -> list[ModelMessage]:
        return [
            ModelMessage(
                role="tool",
                tool_call_id=result.call_id,
                content=json.dumps(value, ensure_ascii=False, separators=(",", ":")),
            )
            for result, value in zip(results, values, strict=True)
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
                    <= limits.get(result.tool_name, (8000, 2000))[1]
                    and len(json.dumps(value.get("output", ""), ensure_ascii=False)) - 2
                    <= min(per_tool_chars, limits.get(result.tool_name, (8000, 2000))[0])
                    for result, message, value in zip(results, messages, values, strict=True)
                )
            )
            and fits(messages)
        )

    minimum = render(envelopes)
    if (
        sum(len(message.content) for message in minimum) > TOOL_BATCH_MAX_CHARS
        or ContextEngine.estimate_messages(minimum) > TOOL_BATCH_MAX_TOKENS
        or any(len(message.content) > per_tool_chars for message in minimum)
        or (
            framework
            and any(
                ContextEngine.estimate_message(message)
                > limits.get(result.tool_name, (8000, 2000))[1]
                for result, message in zip(results, minimum, strict=True)
            )
        )
    ):
        raise ContextBudgetError(
            "tool_envelope_unfit"
            if framework
            else "minimum tool group envelopes exceed presentation allowance"
        )
    if not within(envelopes):
        # Capacity of mandatory context is handled at the subsequent safe compression boundary.
        # An oversized receipt/diagnostic itself cannot be silently cut.
        return minimum
    if exploration_policy == "bounded_v1":
        # Allocate one indivisible evidence unit per tool per round. No recursive
        # truncation of identity fields or numbered source lines is permitted.
        units: list[list[Any]] = []
        bases: list[object] = []
        for body in bodies:
            if isinstance(body, dict) and isinstance(body.get("hits"), list):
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
            if len(render(candidate)[index].content) <= per_tool_chars and within(candidate):
                envelopes = candidate
        stopped = set()
        for round_index in range(max((len(items) for items in units), default=0)):
            for index, items in enumerate(units):
                if round_index >= len(items) or index in stopped:
                    continue
                value = deepcopy(envelopes[index].get("output"))
                unit = items[round_index]
                if isinstance(value, dict) and "hits" in value:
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
                candidate[index]["output_truncated"] = value != bodies[index]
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
                        numbers[-1] + 1 if numbers and value != bodies[index] else None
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
                        if len(render(reduced)[index].content) <= per_tool_chars and within(
                            reduced
                        ):
                            envelopes = reduced
                        elif results[index].tool_name == "read_file":
                            # File pages must stay contiguous. A later short line
                            # must not leap over an omitted condition or branch.
                            stopped.add(index)
                    else:
                        # Numbered output remains a contiguous prefix.
                        stopped.add(index)
        return render(envelopes)
    for index, body in enumerate(bodies):
        value = body
        while True:
            candidate = deepcopy(envelopes)
            candidate[index]["output"] = value
            candidate[index]["output_truncated"] = value != body
            if len(render(candidate)[index].content) <= per_tool_chars and within(candidate):
                envelopes = candidate
                break
            smaller = _shrink(value)
            if smaller == value:
                break
            value = smaller
    return render(envelopes)
