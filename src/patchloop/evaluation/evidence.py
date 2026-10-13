"""Offline failure evidence; missing observations are never inferred as zero cost."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from patchloop.domain import Task
from patchloop.events import Event
from patchloop.security import SecretRedactor


def summarize_failure_evidence(task: Task, events: Sequence[Event]) -> dict[str, Any]:
    """Summarize one task without changing artifacts or interpreting test assertions."""
    if any(event.task_id != task.id for event in events):
        raise ValueError("trace contains an event from another task")
    unique_events = {event.id: event for event in events}
    calls: dict[str, Event] = {}
    decisions: list[dict[str, Any]] = []
    budgets: list[dict[str, Any]] = []
    publication_overflows: list[dict[str, Any]] = []
    current_decisions: list[dict[str, Any]] = []
    current_budgets: list[dict[str, Any]] = []
    layered_builds: list[dict[str, Any]] = []
    presentations: dict[str, dict[str, Any]] = {}
    recovery_events: dict[str, list[dict[str, Any]]] = {}
    for event in unique_events.values():
        if event.type in {"task.started", "task.resumed"}:
            current_decisions = []
            current_budgets = []
        elif event.type == "tool.completed":
            call_id = event.data.get("call", {}).get("id")
            if not isinstance(call_id, str) or not call_id:
                raise ValueError("tool.completed has no logical call ID")
            calls.setdefault(call_id, event)
        elif event.type == "cache.compression.decision":
            observation = event.data.get("rebase_observation")
            decisions.append(
                {
                    "event_id": event.id,
                    "step": event.data.get("step"),
                    "action": event.data.get("action"),
                    "scheduler_reason": event.data.get("reason"),
                    "observation": observation,
                    "availability": "recorded" if observation is not None else "not_recorded",
                    "candidate_capture_available": isinstance(
                        event.data.get("candidate_publication"), dict
                    ),
                }
            )
            current_decisions.append(decisions[-1])
        elif event.type == "cache.memory_publication.overflow":
            publication_overflows.append(
                {
                    "event_id": event.id,
                    "step": event.data.get("step"),
                    "memory_message_limit": event.data.get("memory_message_limit"),
                    "error": event.data.get("error"),
                    "candidate_capture_available": isinstance(
                        event.data.get("candidate_input"), dict
                    ),
                    "semantics": "preview overflow; fallback may still succeed",
                }
            )
        elif event.type == "budget.exceeded":
            budgets.append({"event_id": event.id, **event.data})
            current_budgets.append(budgets[-1])
        elif event.type == "context.layered_built":
            layered_builds.append(dict(event.data))
        elif event.type == "context.presentation":
            call_id = event.data.get("call_id")
            if isinstance(call_id, str):
                presentations[call_id] = dict(event.data)
        elif event.type.startswith("tool_recovery."):
            recovery_events.setdefault(event.type.removeprefix("tool_recovery."), []).append(
                dict(event.data)
            )

    by_tool: Counter[str] = Counter()
    error_kinds: Counter[str] = Counter()
    failure_codes: Counter[str] = Counter()
    failure_categories: Counter[str] = Counter()
    diagnostic_refs: set[str] = set()
    failed_actions: Counter[str] = Counter()
    searches = []
    verification_calls = []
    failures = 0
    for event in calls.values():
        call = event.data["call"]
        result = event.data["result"]
        name = call["name"]
        by_tool[name] += 1
        if not result["success"]:
            failures += 1
            error_kinds[result.get("error_kind") or "unknown"] += 1
            failure = result.get("failure")
            if isinstance(failure, dict):
                failure_codes[str(failure.get("code", "unknown"))] += 1
                failure_categories[str(failure.get("category", "unknown"))] += 1
                if isinstance(failure.get("diagnostic_ref"), str):
                    diagnostic_refs.add(failure["diagnostic_ref"])
            fingerprint = hashlib.sha256(
                json.dumps(
                    {"name": name, "arguments": call["arguments"]},
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode()
            ).hexdigest()
            failed_actions[fingerprint] += 1
        if name == "search_code":
            searches.append(
                {
                    "call_id": call["id"],
                    "duration_ms": result.get("duration_ms"),
                    "observation": event.data.get("diagnostics", {}).get("repository_search"),
                }
            )
        if name in {"run_tests", "run_command"}:
            verification_calls.append(
                {
                    "call_id": call["id"],
                    "tool_name": name,
                    "arguments": call["arguments"],
                    "execution_success": result["success"],
                    "error_kind": result.get("error_kind"),
                    "assertion_status": "not_classified",
                    "validation": result.get("validation"),
                    "evidence_event_id": event.id,
                }
            )

    observed_searches = [item["observation"] for item in searches if item["observation"]]
    last_decision = current_decisions[-1] if current_decisions else None
    terminal_reason = "not_classified"
    if current_budgets and task.status.value != "completed":
        terminal_reason = "cumulative_" + current_budgets[-1]["resource"] + "_budget_exceeded"
    elif (
        last_decision is not None
        and last_decision["action"] == "pause"
        and task.runtime_condition.value == "paused"
    ):
        observation = last_decision["observation"]
        terminal_reason = (
            observation["constraints"][0]
            if observation and observation.get("constraints")
            else "unattributed_context_budget"
        )
    elif task.error and "token budget exceeded" in task.error:
        terminal_reason = "cumulative_token_budget_exceeded_values_not_recorded"
    elif task.error and "insufficient_rebase_headroom" in task.error:
        terminal_reason = "unattributed_context_budget"
    elif task.error and "failure group reached the retry limit" in task.error:
        terminal_reason = "recovery_retry_limit"

    layered = task.execution.append_only_optimization == "layered_v1"
    features = task.execution.context_features
    feature_names = (
        "message_timestamps",
        "tool_call_counter",
        "todo_reminders",
        "detailed_errors",
        "execution_environment",
    )
    if layered and features is not None:
        feature_report = {
            name: {
                "availability": "implemented",
                "enabled": getattr(features, name),
                "observed": bool(layered_builds or presentations),
                "input_tokens": (
                    sum(
                        int(item.get("feature_extra_tokens", {}).get(name, 0))
                        for item in presentations.values()
                    )
                    if name in {"message_timestamps", "tool_call_counter", "detailed_errors"}
                    and presentations
                    else sum(
                        int(item.get("token_bill", {}).get("environment", 0))
                        for item in layered_builds
                    )
                    if name == "execution_environment" and layered_builds
                    else None
                ),
            }
            for name in feature_names
        }
    else:
        feature_report = {
            name: {"availability": "not_implemented", "enabled": None, "input_tokens": None}
            for name in feature_names
        }
    report: dict[str, Any] = {
        "schema_version": "patchloop.failure-evidence.v1",
        "task_id": task.id,
        "task_status": task.status.value,
        "runtime_condition": task.runtime_condition.value,
        "terminal_reason": terminal_reason,
        "budget_configuration": task.budget.model_dump(mode="json"),
        "budget_events": budgets,
        "context_decisions": decisions,
        "publication_overflows": publication_overflows,
        "tool_calls": {
            "unique_calls": len(calls),
            "failures": failures,
            "by_tool": dict(by_tool),
            "error_kinds": dict(error_kinds),
            "repeated_identical_failed_calls": sum(n - 1 for n in failed_actions.values()),
            "repeated_failure_semantics": "same tool and arguments; not proof of no progress",
        },
        "retrieval": {
            "calls": searches,
            "observed_calls": len(observed_searches),
            "unobserved_calls": len(searches) - len(observed_searches),
            "builds": (
                sum(x["index_action"] == "built" for x in observed_searches)
                if observed_searches
                else None
            ),
            "reuses": (
                sum(x["index_action"] == "reused" for x in observed_searches)
                if observed_searches
                else None
            ),
            "total_tool_duration_ms": (
                sum(item["duration_ms"] for item in searches)
                if searches and all(item["duration_ms"] is not None for item in searches)
                else None
            ),
        },
        "verification_calls": verification_calls,
        "verification_summary": task.report.verification_summary if task.report else None,
        "verification_semantics": (
            "Command return status only; assertion coverage/environment diagnosis requires "
            "original output. Runtime completion is independent of official grading."
        ),
        "future_features": feature_report,
        "status_bar_tokens": (
            sum(
                int(item.get("token_bill", {}).get("execution_state", 0)) for item in layered_builds
            )
            if layered_builds
            else None
        ),
        "history_readback_calls": by_tool["read_history"]
        if (layered or task.execution.tool_contract_version == "recovery_v1")
        else None,
        "missing_evidence": (
            [
                "Legacy diagnostic recommendations and verification "
                "classification may be unavailable.",
                "Real cache hit and provider cost require a measured run.",
            ]
            if layered and task.execution.tool_contract_version != "recovery_v1"
            else ["Legacy verification facts and measured provider cost may be unavailable."]
            if task.execution.tool_contract_version == "recovery_v1"
            else [
                "Legacy traces lack failed candidate observations; checkpoints "
                "are not substitutes.",
                "Mixed memory publication tokens are not model-facing status-bar tokens.",
                "Display feature switches and history readback are pending P3-02.",
            ]
        ),
    }
    if layered:
        report["layered_context_builds"] = layered_builds
    if task.execution.tool_contract_version == "recovery_v1":
        report["tool_contract_version"] = "recovery_v1"
        report["tool_calls"]["failure_codes"] = dict(failure_codes)
        report["tool_calls"]["failure_categories"] = dict(failure_categories)
        report["tool_recovery"] = {
            "events": recovery_events,
            "diagnostics_provided": len(diagnostic_refs),
            "evidence_acquired": len(recovery_events.get("evidence_acquired", [])),
            "issues_resolved": len(recovery_events.get("issue_resolved", [])),
            "retry_limits_reached": len(recovery_events.get("retry_limit_reached", [])),
        }
    return dict(SecretRedactor().redact(report))


def write_failure_evidence(task_path: Path, trace_path: Path, output_path: Path) -> dict[str, Any]:
    """Create an exclusive report. Strict reads protect the original evidence denominator."""
    task_bytes = task_path.read_bytes()
    trace_bytes = trace_path.read_bytes()
    task = Task.model_validate_json(task_bytes)
    events = [
        Event.model_validate_json(line)
        for line in trace_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]
    report = summarize_failure_evidence(task, events)
    report["sources"] = {
        "task_sha256": hashlib.sha256(task_bytes).hexdigest(),
        "trace_sha256": hashlib.sha256(trace_bytes).hexdigest(),
    }
    with output_path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return report
