"""Pure checks of answer references against committed visible observations.

parse_answer/committed_visibility/draft_reference_feedback consume response and
trace values only. No gold/corpus access, repository reads, model calls or task
transitions occur. Matched references do not establish semantic correctness.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from pydantic import BaseModel, Field, model_validator


class EvidenceRef(BaseModel):
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    symbol: str | None = None

    @model_validator(mode="after")
    def valid_range(self) -> EvidenceRef:
        if self.end_line < self.start_line:
            raise ValueError("evidence range is reversed")
        return self


class Finding(BaseModel):
    claim: str = Field(min_length=1)
    evidence_refs: list[EvidenceRef]


class ExplorationAnswer(BaseModel):
    findings: list[Finding]
    uncertainties: list[str]
    answer_status: str = Field(min_length=1)


def parse_answer(raw: str | None) -> ExplorationAnswer | None:
    if raw is None:
        return None
    try:
        return ExplorationAnswer.model_validate_json(raw)
    except ValueError:
        # The frozen task prompt asks the model to *end with* a JSON object.
        # Earlier prose is allowed. A final Markdown JSON fence is also
        # accepted when its contents satisfy the complete answer schema.
        text = raw.rstrip()
        if text.endswith("```"):
            closing = len(text) - 3
            if closing > 0 and text[closing - 1] == "\n":
                openers = list(re.finditer(r"(?im)^```(?:json)?[ \t]*\r?\n", text[:closing]))
                if openers:
                    try:
                        return ExplorationAnswer.model_validate_json(
                            text[openers[-1].end() : closing].strip()
                        )
                    except ValueError:
                        pass
        # A bare final object must consume the response through its end.
        decoder = json.JSONDecoder()
        for start in range(len(text) - 1, -1, -1):
            if text[start] != "{":
                continue
            try:
                value, end = decoder.raw_decode(text, start)
                if end == len(text):
                    return ExplorationAnswer.model_validate(value)
            except (TypeError, ValueError):
                continue
        return None


def committed_visibility(
    events: list[dict[str, Any]], *, include_metadata: bool = False
) -> tuple[list[dict[str, Any]], str]:
    """Only committed requests with matching frozen input fingerprints prove visibility."""
    from copy import deepcopy

    from patchloop.context.history import history_id

    committed = {
        (event["data"].get("request_id"), event["data"].get("input_fingerprint"))
        for event in events
        if event["type"] == "retrieval.response_committed"
    }
    calls = {
        event["data"].get("call", {}).get("id"): event
        for event in events
        if event["type"] == "tool.completed"
    }
    visible = []
    history_pages: dict[tuple[str, str], dict[int, str]] = {}
    history_sources = {
        f"history:{history_id(event.get('task_id', ''), f'tool-result:{call_id}')}": event
        for call_id, event in calls.items()
        if call_id
    }
    for event in events:
        data = event.get("data", {})
        identity = (data.get("request_id"), data.get("input_fingerprint"))
        if (
            event["type"] != "retrieval.request_projection"
            or identity not in committed
            or not all(identity)
        ):
            continue
        for message in data.get("presentations", []):
            source = calls.get(message.get("tool_call_id"))
            if source is None:
                continue
            try:
                envelope = json.loads(message["content"])
                body = envelope.get("output", "")
            except (ValueError, TypeError, AttributeError, KeyError):
                continue
            item = deepcopy(source)
            if (
                include_metadata
                and isinstance(body, list)
                and isinstance(envelope.get("source"), dict)
            ):
                body = {"rows": body, "source": envelope["source"]}
            item["data"]["result"]["output"] = (
                body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            )
            visible.append(item)
            if source["data"].get("call", {}).get("name") == "read_history":
                try:
                    page = json.loads(body) if isinstance(body, str) else body
                    text = page["content"]
                    if (
                        hashlib.sha256(text.encode()).hexdigest() != page["page_sha256"]
                        or page["ref"] not in history_sources
                    ):
                        continue
                    key = (page["ref"], page["hash"])
                    history_pages.setdefault(key, {})[page["offset"]] = text
                    # The history tool's mapping includes only whole source rows
                    # contained in this page. It is part of the committed projection.
                    mapped = page.get("visible_source_output")
                    source_event = history_sources[page["ref"]]
                    if (
                        isinstance(mapped, str)
                        and mapped
                        and page.get("source_call_id") == source_event["data"]["call"]["id"]
                    ):
                        recovered = deepcopy(source_event)
                        recovered["data"]["result"]["output"] = mapped
                        visible.append(recovered)
                except (ValueError, TypeError, KeyError):
                    continue
    for (ref, digest), pages in history_pages.items():
        content = ""
        for offset, text in sorted(pages.items()):
            if offset > len(content):
                break
            overlap = len(content) - offset
            if content[offset:] != text[:overlap]:
                break
            content += text[overlap:]
        if hashlib.sha256(content.encode()).hexdigest() != digest:
            continue
        try:
            payload = json.loads(content)
            result = payload.get("result", payload)
            recovered = deepcopy(history_sources[ref])
            recovered["data"]["result"] = result
            visible.append(recovered)
        except (ValueError, TypeError, AttributeError):
            continue
    # Preserve failures for budget attribution without treating their bodies as evidence.
    visible.extend(
        event
        for event in calls.values()
        if event["data"].get("result", {}).get("success") is not True
    )
    return visible, "response_committed" if committed else "unknown"


def draft_reference_feedback(raw: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare a draft with committed visible metadata, without repo reads or gold answers.

    Unknown means not established by the available observation, not nonexistent.
    Even a matched reference says nothing about whether its claim is true.
    """
    answer = parse_answer(raw)
    visible, status = committed_visibility(events, include_metadata=True)
    observed: dict[str, dict[str, Any]] = {}
    for event in visible:
        data = event.get("data", {})
        if data.get("call", {}).get("name") != "read_file":
            continue
        if data.get("result", {}).get("success") is not True:
            continue
        try:
            body = json.loads(data["result"]["output"])
            source = body["source"]
            path = source["path"].replace("\\", "/")
            rows = body["rows"]
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        record = observed.setdefault(path, {"scopes": [], "lines": set(), "text": []})
        for scope in source.get("code_scopes", []):
            if scope not in record["scopes"]:
                record["scopes"].append(scope)
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("line"), int):
                record["lines"].add(row["line"])
                record["text"].append(str(row.get("text", "")))
    issues: list[dict[str, object]] = []
    checked = 0
    if answer is None:
        issues.append({"code": "answer_format", "detail": "End with the requested findings JSON."})
    else:
        for index, finding in enumerate(answer.findings):
            for ref in finding.evidence_refs:
                checked += 1
                path = ref.path.replace("\\", "/")
                reference_record = observed.get(path)
                issue = {
                    "finding": index + 1,
                    "path": path[:256],
                    "lines": [ref.start_line, ref.end_line],
                }
                if reference_record is None:
                    issues.append({**issue, "code": "path_not_in_observed_reads"})
                    continue
                if not any(
                    ref.start_line <= line <= ref.end_line for line in reference_record["lines"]
                ):
                    issues.append({**issue, "code": "range_not_in_observed_reads"})
                    continue
                if not ref.symbol or not reference_record["scopes"]:
                    continue
                names = [
                    scope["symbol"]
                    for scope in reference_record["scopes"]
                    if scope["start_line"] <= ref.end_line and scope["end_line"] >= ref.start_line
                ]
                symbol = ref.symbol
                matched = any(name == symbol or name.endswith("." + symbol) for name in names)
                # Class attributes have no function scope. Require both the observed
                # owner and the actual member spelling, never guess a class prefix.
                if not matched and "." in symbol:
                    owner, member = symbol.rsplit(".", 1)
                    matched = any(name == owner or name.endswith("." + owner) for name in names)
                    matched = matched and any(
                        re.search(r"(?<!\w)" + re.escape(member) + r"(?!\w)", text)
                        for text in reference_record["text"]
                    )
                if not matched:
                    issues.append(
                        {
                            **issue,
                            "code": "symbol_not_in_observed_scope",
                            "symbol": symbol[:256],
                            "observed_scopes": [name[:256] for name in names[:3]],
                        }
                    )
    return {
        "version": "observed_references_v1",
        "visibility": status,
        "answer_parsed": answer is not None,
        "references_checked": checked,
        "issue_count": len(issues),
        "issues": issues[:8],
        "issues_omitted": max(0, len(issues) - 8),
        "semantic_validation": "not_performed",
    }
