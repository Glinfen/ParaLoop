"""Conservative automatic evidence checks for P3-04 Agent blind review."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, Field, model_validator

from patchloop.domain import ErrorKind, Task
from patchloop.evaluation.retrieval_experiment import AgentGold, AgentTask, EvidenceAlternative
from patchloop.events import EventLogger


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


def runtime_failure_attribution(result: Task, trace_path: Path) -> str:
    """Versioned analysis view; never change the original task or old result files."""
    report = result.report
    events = list(EventLogger(trace_path).read()) if trace_path.is_file() else []
    if report is not None and report.termination_kind is ErrorKind.STATE_CONSISTENCY:
        return "state_consistency"
    if report is None or report.cost_status == "unknown" or report.unknown_usage_attempts:
        return "unknown_usage"
    for event in events:
        if event.type == "context.compression.failed" and (
            event.data.get("compression_policy") == "tiered_summary_v1"
        ):
            return str(event.data.get("reason_code", "tiered_stopped"))
    for event in events:
        if event.type != "provider.paused":
            continue
        kind = event.data.get("error_kind")
        if kind == "context_limit":
            return "local_admission_mismatch"
        if kind == "budget_exceeded":
            return "cumulative_budget_exhausted"
        return "infrastructure_failure"
    if report.termination_kind is ErrorKind.BUDGET_EXCEEDED:
        return "cumulative_budget_exhausted"
    if result.runtime_condition.value == "paused":
        return "capacity_pause"
    if result.status.value == "completed":
        return "none" if parse_answer(report.summary) is not None else "model_answer_failure"
    failures = [
        event.data.get("result", {}).get("failure", {})
        for event in events
        if event.type == "tool.completed"
    ]
    if any(failure and failure.get("kind") == "argument" for failure in failures):
        return "parameter_retry_exhausted"
    return "model_answer_failure"


class TrialAssessment(BaseModel):
    version: str = "compression-reliability.v2.1"
    failure_category: str
    runtime_reliability_ok: bool | None
    scorable: bool
    stop_batch: bool
    reason_code: str


def assess_trial(
    result: Task,
    trace_path: Path,
    *,
    receipts_complete: bool = True,
    evidence_identity_errors: int = 0,
    corpus_drift: bool = False,
) -> TrialAssessment:
    report = result.report
    scorable = bool(report and result.status.value == "completed" and parse_answer(report.summary))

    def assessment(
        category: str, reliable: bool | None, reason: str, stop: bool = False
    ) -> TrialAssessment:
        return TrialAssessment(
            failure_category=category,
            runtime_reliability_ok=reliable,
            scorable=scorable,
            stop_batch=stop,
            reason_code=reason,
        )

    if evidence_identity_errors or corpus_drift:
        return assessment(
            "internal",
            False,
            "identity_corruption" if evidence_identity_errors else "corpus_drift",
            True,
        )
    # Runtime returns paused Tasks for provider failures; it need not raise.
    # Missing settlement receipts must not hide known unknown-usage evidence.
    if report is not None and report.termination_kind is ErrorKind.STATE_CONSISTENCY:
        return assessment("internal", False, "state_consistency", True)
    if report is not None and (report.cost_status == "unknown" or report.unknown_usage_attempts):
        if trace_path.is_file() and any(
            e.type == "context.compression.failed"
            and e.data.get("compression_policy") == "tiered_summary_v1"
            for e in EventLogger(trace_path).read()
        ):
            return assessment("unknown_usage", False, "compression_usage_unknown", True)
        return assessment("unknown_usage", None, "unknown_usage")
    if trace_path.is_file():
        pauses = [
            event for event in EventLogger(trace_path).read() if event.type == "provider.paused"
        ]
        if any(
            event.data.get("error_kind")
            not in {"context_limit", "budget_exceeded", "configuration"}
            for event in pauses
        ):
            return assessment("infrastructure", None, "infrastructure_failure")
    if not trace_path.is_file() or not receipts_complete:
        return assessment("unknown", None, "missing_receipts")
    events = EventLogger(trace_path).read()
    published = {
        e.data.get("source_fingerprint")
        for e in events
        if e.type == "context.layered_compression.completed"
    }
    for event in events:
        data = event.data
        if event.type == "context.compression.failed":
            reason = data.get("reason_code", "unknown")
            if data.get("source_fingerprint") in published:
                continue
            if data.get("compression_policy") == "tiered_summary_v1":
                return assessment("tiered_compaction", False, reason, True)
            if reason == "repair_budget_unavailable":
                return assessment("resource", True, reason)
            if reason == "compression_usage_unknown":
                return assessment("unknown_usage", None, reason)
            if reason == "mandatory_context_overflow":
                measured = any(
                    e.type == "context.compression.validation"
                    and e.data.get("reason_code") == reason
                    and e.data.get("source_fingerprint") == data.get("source_fingerprint")
                    for e in events
                )
                return assessment(
                    "resource" if measured else "unknown", True if measured else None, reason
                )
            return assessment("internal", False, reason, True)
        if event.type == "context.budget_exceeded" and "compression summary requires" in str(data):
            return assessment("internal", False, "summary_capacity_exceeded", True)
    unresolved = [
        e
        for e in events
        if e.type == "context.compression.validation"
        and e.data.get("reason_code") != "within_budget"
        and e.data.get("source_fingerprint") not in published
    ]
    if unresolved:
        return assessment("unknown", None, "unresolved_compression")
    legacy = runtime_failure_attribution(result, trace_path)
    if legacy in {"state_consistency", "local_admission_mismatch", "uncontrolled_compression"}:
        return assessment("internal", False, legacy, True)
    if legacy in {"infrastructure_failure", "unknown_usage"}:
        return assessment(
            "infrastructure" if legacy == "infrastructure_failure" else legacy, None, legacy
        )
    if legacy == "capacity_pause":
        return assessment("unknown", None, "unclassified_pause")
    if legacy == "cumulative_budget_exhausted":
        return assessment("resource", True, legacy)
    return assessment("none" if scorable else "quality", True, legacy)


def stage_assessment(
    rows: list[dict[str, Any]],
    expected: list[str],
    *,
    threshold: int = 2,
    quality_gate: bool | None = True,
) -> dict[str, Any]:
    ids = [r["identity"] for r in rows]
    complete = (
        len(ids) == len(set(ids))
        and len(expected) == len(set(expected))
        and set(ids) == set(expected)
    )
    reliable = complete and all(
        r.get("assessment", {}).get("runtime_reliability_ok") is True for r in rows
    )
    counts = {
        arm: sum(r["arm"] == arm and r.get("assessment", {}).get("scorable", False) for r in rows)
        for arm in ("A", "B0", "B1")
    }
    scorable = complete and all(n >= threshold for n in counts.values())
    unresolved = any(
        r.get("assessment", {}).get("reason_code")
        in {"repair_budget_unavailable", "mandatory_context_overflow", "unresolved_compression"}
        for r in rows
    )
    return {
        "schedule_complete": complete,
        "runtime_reliability_gate": reliable,
        "scorable_gate": scorable,
        "quality_gate": quality_gate,
        "scorable_by_arm": counts,
        "stage_gate": reliable and scorable and not unresolved and quality_gate is True,
    }


def _safe_path(corpus: Path, relative: str) -> Path | None:
    normalized = relative.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if not parts or normalized.startswith("/") or ":" in normalized or ".." in parts:
        return None
    try:
        candidate = corpus / normalized
        if candidate.is_symlink():
            return None
        path = candidate.resolve(strict=True)
        path.relative_to(corpus.resolve(strict=True))
    except (OSError, ValueError):
        return None
    return path if path.is_file() and not path.is_symlink() else None


def _visible_in_event(
    event: dict[str, Any],
    alternative: EvidenceAlternative,
    *,
    strict: bool = False,
) -> bool:
    if event.get("type") != "tool.completed":
        return False
    data = event.get("data", {})
    call = data.get("call", {})
    result = data.get("result", {})
    if result.get("success") is not True:
        return False
    output = result.get("output", "")
    name = call.get("name")
    if name == "read_file":
        if call.get("arguments", {}).get("path", "").replace("\\", "/") != alternative.path:
            return False
        lines = {
            int(match.group(1)): match.group(2)
            for row in output.splitlines()
            if (match := re.fullmatch(r"(\d+): (.*)", row))
        }
        return all(
            number in lines for number in range(alternative.start_line, alternative.end_line + 1)
        ) and alternative.text in "\n".join(
            lines[number] for number in range(alternative.start_line, alternative.end_line + 1)
        )
    if name == "search_text":
        rows: dict[int, str] = {}
        for row in output.splitlines():
            path, separator, remainder = row.partition(":")
            if path != alternative.path or not separator:
                continue
            number, separator, content = remainder.partition(":")
            if separator and number.isdecimal():
                rows[int(number)] = content
        return all(
            number in rows for number in range(alternative.start_line, alternative.end_line + 1)
        ) and alternative.text in "\n".join(
            rows[number] for number in range(alternative.start_line, alternative.end_line + 1)
        )
    if name == "search_code":

        def contains(start: int, text: str, complete: bool = True) -> bool:
            lines = text.splitlines()
            if not complete and lines:
                lines = lines[:-1]
            offset = alternative.start_line - start
            count = alternative.end_line - alternative.start_line + 1
            return (
                offset >= 0
                and offset + count <= len(lines)
                and alternative.text in "\n".join(lines[offset : offset + count])
            )

        try:
            hits = json.loads(output)
        except ValueError:
            return False
        if isinstance(hits, dict):
            return any(
                hit.get("path") == alternative.path
                and snippet.get("start_line", 10**9) <= alternative.start_line
                and snippet.get("end_line", 0) >= alternative.end_line
                and (
                    snippet.get("last_line_complete") is True
                    or snippet.get("end_line", 0) > alternative.end_line
                )
                and contains(
                    snippet.get("start_line", 0),
                    snippet.get("text", ""),
                    snippet.get("last_line_complete") is True,
                )
                for hit in hits.get("hits", [])
                if isinstance(hit, dict)
                for snippet in hit.get("snippets", [])
                if isinstance(snippet, dict)
            )
        if not isinstance(hits, list):
            return False
        return any(
            hit.get("path") == alternative.path
            and hit.get("start_line", 10**9) <= alternative.start_line
            and hit.get("end_line", 0) >= alternative.end_line
            and (
                contains(
                    hit.get("start_line", 0),
                    hit.get("snippet", ""),
                    len(hit.get("snippet", "")) < 2000,
                )
                if strict
                else alternative.text in hit.get("snippet", "")
            )
            for hit in hits
            if isinstance(hit, dict)
        )
    return False


def automatically_check(
    task: AgentTask,
    gold: AgentGold,
    corpus: Path,
    answer: ExplorationAnswer | None,
    trace_path: Path,
    *,
    scoring_version: str = "legacy_v1",
) -> dict[str, object]:
    """Check source visibility; leave claim correctness for a blinded Agent reviewer."""
    if task.id != gold.id:
        raise ValueError("task and gold identity mismatch")
    events = [event.model_dump(mode="json") for event in EventLogger(trace_path).read()]
    presentations = {}
    malformed = []
    for event in events:
        if event["type"] != "context.tool_batch":
            continue
        for message in event["data"].get("presentations", []):
            try:
                presentations[message["tool_call_id"]] = json.loads(message["content"])
            except (ValueError, KeyError, TypeError):
                malformed.append(message.get("tool_call_id"))
                presentations[message.get("tool_call_id")] = {}
    visibility = "legacy_prepared_only"
    if scoring_version == "evidence_v1":
        events, visibility = committed_visibility(events)
        presentations = {}
    elif scoring_version != "legacy_v1":
        raise ValueError("unsupported scoring version")
    if presentations:
        # Successful execution alone does not prove the model saw an omitted body.
        for event in events:
            if event["type"] != "tool.completed":
                continue
            data = event["data"]
            result = data.get("result", {})
            call_id = data.get("call", {}).get("id")
            body = presentations.get(call_id, {}).get("output", "")
            result["output"] = (
                body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            )
    tool_budget_exceeded = any(
        event.get("type") == "tool.completed"
        and event.get("data", {}).get("result", {}).get("error_kind")
        == ErrorKind.BUDGET_EXCEEDED.value
        for event in events
    )
    refs = [ref for finding in answer.findings for ref in finding.evidence_refs] if answer else []
    valid_refs = []
    invalid_refs = []
    for ref in refs:
        path = _safe_path(corpus, ref.path)
        try:
            line_count = len(path.read_bytes().splitlines()) if path is not None else 0
        except OSError:
            line_count = 0
        if path is None or ref.end_line > line_count:
            invalid_refs.append(ref.model_dump(mode="json"))
        else:
            valid_refs.append(ref)
    groups = []
    for group in gold.required_evidence_groups:
        supported = any(
            ref.path.replace("\\", "/") == alt.path
            and ref.start_line <= alt.start_line
            and ref.end_line >= alt.end_line
            and any(
                _visible_in_event(event, alt, strict=scoring_version == "evidence_v1")
                for event in events
            )
            and (
                scoring_version == "legacy_v1"
                or (
                    (source := _safe_path(corpus, alt.path)) is not None
                    and hashlib.sha256(source.read_bytes()).hexdigest() == alt.content_sha256
                )
            )
            for alt in group.alternatives
            for ref in valid_refs
        )
        groups.append(supported)
    return {
        "answer_parsed": answer is not None,
        "valid_ref_count": len(valid_refs),
        "invalid_refs": invalid_refs,
        "group_visible_and_cited": groups,
        "all_groups_visible_and_cited": bool(groups) and all(groups),
        "tool_budget_exceeded": tool_budget_exceeded,
        "claim_review_status": "pending blinded Agent review",
        "scoring_version": scoring_version,
        "visibility_status": visibility,
        "malformed_presentations": malformed,
    }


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
            if (include_metadata and isinstance(body, list)
                    and isinstance(envelope.get("source"), dict)):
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
    issues = []
    checked = 0
    if answer is None:
        issues.append({"code": "answer_format", "detail": "End with the requested findings JSON."})
    else:
        for index, finding in enumerate(answer.findings):
            for ref in finding.evidence_refs:
                checked += 1
                path = ref.path.replace("\\", "/")
                record = observed.get(path)
                issue = {"finding": index + 1, "path": path[:256],
                         "lines": [ref.start_line, ref.end_line]}
                if record is None:
                    issues.append({**issue, "code": "path_not_in_observed_reads"})
                    continue
                if not any(ref.start_line <= line <= ref.end_line for line in record["lines"]):
                    issues.append({**issue, "code": "range_not_in_observed_reads"})
                    continue
                if not ref.symbol or not record["scopes"]:
                    continue
                names = [scope["symbol"] for scope in record["scopes"]
                         if scope["start_line"] <= ref.end_line
                         and scope["end_line"] >= ref.start_line]
                symbol = ref.symbol
                matched = any(name == symbol or name.endswith("." + symbol) for name in names)
                # Class attributes have no function scope. Require both the observed
                # owner and the actual member spelling, never guess a class prefix.
                if not matched and "." in symbol:
                    owner, member = symbol.rsplit(".", 1)
                    matched = any(name == owner or name.endswith("." + owner) for name in names)
                    matched = matched and any(
                        re.search(r"(?<!\w)" + re.escape(member) + r"(?!\w)", text)
                        for text in record["text"]
                    )
                if not matched:
                    issues.append({**issue, "code": "symbol_not_in_observed_scope",
                                   "symbol": symbol[:256],
                                   "observed_scopes": [name[:256] for name in names[:3]]})
    return {"version": "observed_references_v1", "visibility": status,
            "answer_parsed": answer is not None, "references_checked": checked,
            "issue_count": len(issues), "issues": issues[:8],
            "issues_omitted": max(0, len(issues) - 8),
            "semantic_validation": "not_performed"}
