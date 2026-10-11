"""Rebuild tier-selection and publication-overflow counters from durable traces.

Counts logical request identities, not transport attempts or log lines. Replayed
events and carried-forward cases therefore do not increment the counters twice.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from patchloop.evaluation.swebench import write_json

_PART = re.compile(r"^(.*)-(tier-select|summary-[1-3])$")


def summarize(events):
    events = list(events)
    protocols = {}
    for event in events:
        data = event.get("data", {})
        if data.get("prompt_version"):
            request_id = data.get("request_id", "")
            match = _PART.fullmatch(request_id)
            intent_id = match[1] if match else request_id
            protocols[(event.get("task_id"), intent_id)] = data["prompt_version"]
    if "fragment_compaction_v1" not in protocols.values():
        return _summarize_protocol(events)
    groups = {}
    for event in events:
        data = event.get("data", {})
        request_id = data.get("request_id", "")
        match = _PART.fullmatch(request_id)
        intent_id = match[1] if match else request_id
        protocol = protocols.get((event.get("task_id"), intent_id), "legacy_or_unattributed")
        groups.setdefault(protocol, []).append(event)
    return {
        "schema_version": "tiered-compaction-statistics.v2",
        "by_protocol": {key: _summarize_protocol(value) for key, value in sorted(groups.items())},
        "framework_diagnostics": framework_diagnostics(groups.get("fragment_compaction_v1", [])),
        "scope": "Protocol totals are separate; unattributed ordinary events are not assigned "
        "to a compression protocol. No cross-protocol score or semantic verdict is computed.",
    }


def framework_continuation(events):
    publications, active, completed = {}, {}, set()
    seen = set()
    for event in events:
        identity = json.dumps(event, ensure_ascii=False, sort_keys=True)
        if identity in seen:
            continue
        seen.add(identity)
        data = event.get("data", {})
        task, request_id = event.get("task_id"), data.get("request_id", "")
        key = (task, request_id)
        kind = event.get("type")
        if kind in {"context.layered_compression.completed", "context.history_reduction.completed"}:
            if key in publications:
                continue
            publications[key] = {
                "task_id": task,
                "intent_id": request_id,
                "publication_kind": data.get("publication_kind", "model_summary"),
                "published_at": event.get("timestamp"),
                "published_step": data.get("step_index"),
                "potential_prefix": data.get("potential_prefix"),
                "published_input_units": data.get(
                    "published_input_units", data.get("candidate_units")
                ),
                "ordinary_steps_completed": 0,
                "ordinary_requests": [],
                "next_trigger": None,
            }
            active[task] = key
        elif kind == "model.completed" and task in active and key not in completed:
            completed.add(key)
            row = publications[active[task]]
            usage = data.get("usage") or {}
            row["ordinary_steps_completed"] += 1
            row["ordinary_requests"].append(
                {
                    "request_id": request_id,
                    "step": data.get("step"),
                    "input_tokens": usage.get("input_tokens")
                    if usage.get("input_tokens_reported") is True
                    else None,
                    "output_tokens": usage.get("output_tokens")
                    if usage.get("output_tokens_reported") is True
                    else None,
                    "reasoning_tokens": usage.get("reasoning_output_tokens"),
                    "cache_hit_tokens": usage.get("cache_hit_tokens")
                    if usage.get("cache_hit_tokens_source") == "reported"
                    else None,
                    "cache_miss_tokens": usage.get("cache_miss_tokens")
                    if usage.get("cache_miss_tokens_source") == "reported"
                    else None,
                    "cost_usd": usage.get("cost_usd")
                    if usage.get("cost_status") == "estimated"
                    else None,
                    "cost_status": usage.get("cost_status", "unknown"),
                }
            )
        elif kind == "context.trigger" and data.get("triggered") and task in active:
            row = publications[active.pop(task)]
            interval = None
            if row["published_at"] and event.get("timestamp"):
                interval = (
                    datetime.fromisoformat(event["timestamp"])
                    - datetime.fromisoformat(row["published_at"])
                ).total_seconds()
            row["next_trigger"] = {
                "intent_id": request_id,
                "reason": data.get("trigger_reason"),
                "elapsed_seconds": interval,
                "step_index": data.get("step_index"),
            }
    return [publications[key] for key in sorted(publications)]


def framework_diagnostics(events):
    prepared, committed, recoveries, reads, failures, repairs = {}, {}, {}, {}, {}, {}
    triggers = set()
    for event in events:
        kind, data = event.get("type"), event.get("data", {})
        key = (event.get("task_id"), data.get("request_id", ""))
        if kind == "context.framework.prepared":
            prepared[key] = data
            triggers.add(key)
        elif kind == "context.trigger" and data.get("triggered"):
            triggers.add(key)
        elif kind == "context.history_reduction.completed":
            committed[key] = data
        elif kind == "context.framework.recovered":
            recoveries[(*key, data["recovery_identity"])] = data
        elif kind == "context.compression.failed":
            failures[key] = data
        elif kind == "context.compression.tiered_attempt" and data.get("failure"):
            repairs[key] = data["failure"]
        elif kind == "context.tool_batch":
            for message in data.get("presentations", []):
                try:
                    envelope = json.loads(message["content"])
                except (ValueError, KeyError, TypeError):
                    continue
                if not isinstance(envelope, dict) or envelope.get("tool_name") != "read_history":
                    continue
                page = envelope.get("output")
                if (
                    envelope.get("success")
                    and isinstance(page, dict)
                    and isinstance(page.get("content"), str)
                ):
                    call_id = envelope["call_id"]
                    reads[(key[0], call_id)] = {
                        "task_id": key[0],
                        "call_id": call_id,
                        "ref": page.get("ref"),
                        "offset": page.get("offset"),
                        "characters": len(page["content"]),
                        "utf8_bytes": len(page["content"].encode("utf-8")),
                    }
        elif kind == "tool.completed":
            call, result = data.get("call", {}), data.get("result", {})
            if call.get("name") == "read_history" and result.get("success"):
                try:
                    page = json.loads(result["output"])
                except (ValueError, KeyError, TypeError):
                    continue
                if isinstance(page, dict) and isinstance(page.get("content"), str):
                    reads[(key[0], call["id"])] = {
                        "task_id": key[0],
                        "call_id": call["id"],
                        "ref": page.get("ref"),
                        "offset": page.get("offset"),
                        "characters": len(page["content"]),
                        "utf8_bytes": len(page["content"].encode("utf-8")),
                    }
    return {
        "triggers": len(triggers),
        "reduction_attempts": sum(row["policy"] != "none" for row in prepared.values()),
        "reduction_commits": len(committed),
        "omitted_fragments": sum(len(row["omitted_ids"]) for row in prepared.values()),
        "omitted_body_units": sum(
            row["original_body_units"] - row["retained_body_units"] for row in prepared.values()
        ),
        "recoveries": len(recoveries),
        "read_history_calls": len(reads),
        "read_history_characters": sum(row["characters"] for row in reads.values()),
        "no_progress_pauses": sum(
            "no_progress" in str(row.get("reason_code", "")) for row in failures.values()
        ),
        "reduction_lengths": [prepared[key] for key in sorted(prepared)],
        "read_history": [reads[key] for key in sorted(reads)],
        "post_publication": framework_continuation(events),
        "repair_reasons": [
            {"task_id": key[0], "request_id": key[1], "failure": repairs[key]}
            for key in sorted(repairs)
        ],
        "measurement_scope": "Local projection/body units and decoded read_history page lengths. "
        "Provider usage and cost are independent observations; "
        "no savings or semantic score inferred.",
    }


def _summarize_protocol(events):
    cycles = {}
    published = set()
    for event in events:
        data = event.get("data", {})
        request_id = data.get("request_id", "")
        key = (event.get("task_id"), request_id)
        if (
            event.get("type") == "context.layered_compression.completed"
            and data.get("compression_policy") == "tiered_summary_v1"
        ):
            published.add(key)
            continue
        if event.get("type") not in {
            "provider.attempt.started",
            "context.compression.tiered_attempt",
        }:
            continue
        match = _PART.fullmatch(request_id)
        if match is None:
            continue
        intent_id, part = match.groups()
        key = (event.get("task_id"), intent_id)
        cycle = cycles.setdefault(
            key,
            {"task_id": key[0], "intent_id": intent_id, "selected_tier": None, "requests": {}},
        )
        request = cycle["requests"].setdefault(
            request_id, {"part": part, "started": False, "observation": {}}
        )
        if event["type"] == "provider.attempt.started":
            request["started"] = True
        else:
            request["observation"].update(data)
            if data.get("generation_mode") == "direct":
                cycle["generation_mode"] = "direct"
            if data.get("selected_tier") in {"small", "medium", "large"}:
                cycle["selected_tier"] = data["selected_tier"]
    rows = []
    for key, cycle in sorted(cycles.items()):
        requests = list(cycle.pop("requests").values())
        measured = [
            r
            for r in requests
            if r["part"].startswith("summary-")
            and isinstance(r["observation"].get("published_estimated_units"), int)
            and isinstance(r["observation"].get("allowed_estimated_units"), int)
        ]
        overflow = [
            r
            for r in measured
            if r["observation"]["published_estimated_units"]
            > r["observation"]["allowed_estimated_units"]
        ]
        cycle.update(
            selection_requests_started=sum(
                r["started"] and r["part"] == "tier-select" for r in requests
            ),
            summary_requests_started=sum(
                r["started"] and r["part"].startswith("summary-") for r in requests
            ),
            summary_attempts_measured=len(measured),
            summary_attempts_over_limit=len(overflow),
            generation_truncations=sum(
                r["observation"].get("finish_reason") in {"length", "max_tokens"}
                and r["part"].startswith("summary-")
                for r in requests
            ),
            published=key in published,
            overflow_request_ids=[r["observation"]["request_id"] for r in overflow],
        )
        if cycle["selected_tier"] is None and cycle.get("generation_mode") != "direct":
            cycle["capacity_result"] = "selection_not_completed"
        elif overflow:
            cycle["capacity_result"] = "observed_overflow"
        elif not measured:
            cycle["capacity_result"] = "not_measured"
        else:
            cycle["capacity_result"] = "no_overflow_observed"
        rows.append(cycle)
    totals = {
        "compaction_cycles_started": sum(
            r["selection_requests_started"] + r["summary_requests_started"] > 0 for r in rows
        ),
        "selection_requests_started": sum(r["selection_requests_started"] for r in rows),
        "selections_completed": sum(r["selected_tier"] is not None for r in rows),
        "cycles_with_publication_overflow": sum(
            r["capacity_result"] == "observed_overflow" for r in rows
        ),
        "selected_cycles_without_measurement": sum(
            r["capacity_result"] == "not_measured" for r in rows
        ),
        "summary_requests_started": sum(r["summary_requests_started"] for r in rows),
        "summary_attempts_measured": sum(r["summary_attempts_measured"] for r in rows),
        "summary_attempts_over_limit": sum(r["summary_attempts_over_limit"] for r in rows),
        "generation_truncations": sum(r["generation_truncations"] for r in rows),
        "compactions_published": sum(r["published"] for r in rows),
    }
    return {
        "schema_version": "tiered-compaction-statistics.v1",
        "totals": totals,
        "cycles": rows,
        "window_diagnostics": window_diagnostics(events),
        "scope": "Observed trace events; one cycle is one intent/selection, not each repair.",
        "capacity_note": "Only actual publication measurements count as overflow. Truncation, "
        "schema failure and unmeasured candidates are not within-limit successes. No hypothetical "
        "candidate edits are counted. Started logical requests deduplicate transport retries "
        "and replay; starts do not prove server receipt and are not billing counts.",
    }


def window_diagnostics(events):
    requests, publications, rejected, pending = {}, {}, {}, {}
    ordinary = {}
    seen = set()
    for event in events:
        # Exact event replay does not move the post-publication observation boundary.
        identity = json.dumps(event, sort_keys=True, ensure_ascii=False)
        if identity in seen:
            continue
        seen.add(identity)
        data = event.get("data", {})
        task = event.get("task_id")
        request_id = data.get("request_id", "")
        key = (task, request_id)
        kind = event.get("type")
        if kind == "context.compression.tiered_attempt":
            admission, usage = data.get("admission") or {}, data.get("usage") or {}
            requests[key] = {
                "task_id": task,
                "request_id": request_id,
                "requested_G": data.get("max_output_tokens"),
                "input_units": admission.get("estimated_input_tokens"),
                "local_length_breakdown": data.get("local_length_breakdown"),
                "publication_limit_units": data.get("publication_limit_units"),
                "continuation_units": admission.get("continuation_estimated_units"),
                "continuation_increment_units": admission.get("continuation_increment_units"),
                "output_tokens": usage.get("output_tokens")
                if usage.get("output_tokens_reported") is True
                else None,
                "reasoning_tokens": usage.get("reasoning_output_tokens"),
                "cache_hit_tokens": usage.get("cache_hit_tokens")
                if usage.get("cache_hit_tokens_source") == "reported"
                else None,
                "cache_miss_tokens": usage.get("cache_miss_tokens")
                if usage.get("cache_miss_tokens_source") == "reported"
                else None,
                "cost_usd": usage.get("cost_usd")
                if usage.get("cost_status") != "unknown"
                else None,
                "elapsed_seconds": data.get("elapsed_seconds"),
                "published_summary_units": data.get("published_estimated_units"),
                "generation_truncated": data.get("finish_reason") in {"length", "max_tokens"},
            }
        elif (
            kind == "context.compression.failed"
            and data.get("reason_code") == "tiered_dialogue_overflow"
        ):
            failure = data.get("last_failure", {})
            admission = failure.get("admission", {})
            rejected[(task, failure.get("rejected_request_id", request_id))] = {
                "task_id": task,
                "request_id": failure.get("rejected_request_id", request_id),
                "input_units": admission.get("estimated_input_tokens"),
                "failed_constraints": admission.get("failed_constraints", []),
                "request_sent": False,
            }
        elif kind == "context.layered_compression.completed" and data.get("window_budget"):
            partition, budget = data.get("partition") or {}, data["window_budget"]
            publications[key] = {
                "task_id": task,
                "intent_id": request_id,
                "tail_input_units": partition.get("tail_input_units"),
                "replaced_input_units": partition.get("replaced_input_units"),
                "input_before": partition.get("input_before"),
                "input_after": data.get("published_input_units"),
                "headroom_to_C": data.get("headroom_to_trigger"),
                "B": budget["B"],
                "W": budget["W"],
                "G": budget["G"],
                "first_ordinary_request_succeeded": None,
            }
            pending[task] = key
        elif (
            kind == "context.admission" and data.get("purpose") == "agent_step" and task in pending
        ):
            if pending[task] not in ordinary.values():
                ordinary[key] = pending[task]
                if data.get("fits") is False:
                    publications[pending.pop(task)]["first_ordinary_request_succeeded"] = False
        elif kind == "provider.attempt.failed" and key in ordinary and task in pending:
            publications[pending.pop(task)]["first_ordinary_request_succeeded"] = False
        elif kind == "model.completed" and task in pending:
            publications[pending.pop(task)]["first_ordinary_request_succeeded"] = True
    return {
        "requests": [requests[k] for k in sorted(requests)],
        "publications": [publications[k] for k in sorted(publications)],
        "rejected_before_send": [rejected[k] for k in sorted(rejected)],
        "requests_rejected_by_W_or_M": len(rejected),
    }


def from_traces(paths):
    paths = sorted({Path(path).resolve() for path in paths})
    report = summarize(
        json.loads(line)
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    report["traces"] = [str(path) for path in paths]
    return report


def write_experiment_statistics(root, out, results):
    paths = [(root / row["task_ref"]["path"]).with_name("trace.jsonl") for row in results]
    runtime_trace = out / "runtime-single/state/trace.jsonl"
    if runtime_trace.exists():
        paths.append(runtime_trace)
    report = from_traces(paths)
    write_json(out / "compaction-statistics.json", report)
    return protocol_totals(report)


def protocol_totals(report):
    if "by_protocol" in report:
        return {key: value["totals"] for key, value in report["by_protocol"].items()}
    return report["totals"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", type=Path, nargs="+", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = from_traces(args.trace)
    if args.output:
        write_json(args.output, report)
    print(json.dumps(protocol_totals(report), ensure_ascii=False))
