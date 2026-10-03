"""Read-only v5/v6 diagnostic inventory; missing source links remain unknown."""

from __future__ import annotations

import argparse
import hashlib
import json
from copy import deepcopy
from pathlib import Path

from patchloop.evaluation.retrieval_experiment import EvidenceAlternative
from patchloop.evaluation.retrieval_scoring import (
    _safe_path,
    _visible_in_event,
    committed_visibility,
)
from patchloop.events import EventLogger


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def diagnose(root: Path, output: Path, trace_root: Path | None = None) -> dict:
    inputs = root / ".patchloop/runtime-repair/repair-artifacts"
    aggregate = inputs / "v6/aggregate-retrieval-diagnostic.json"
    cases = json.loads(aggregate.read_text(encoding="utf-8"))["cases"]
    sources = {str(aggregate.relative_to(root)): digest(aggregate)}
    gold_path = root / ".patchloop/retrieval_experiment/gold/agent_gold.json"
    gold = {row["id"]: row for row in json.loads(gold_path.read_text(encoding="utf-8"))}
    trials = {}
    for version in ("v5", "v6"):
        path = inputs / version / f"e3-{version}-results.json"
        sources[str(path.relative_to(root))] = digest(path)
        for row in json.loads(path.read_text(encoding="utf-8")):
            trials[(row["task_id"], row["repeat"], row["arm"])] = row
    rows = []
    paired = {(case["task_id"], case["repeat"], case["arm"]): case for case in cases}
    stopped_result = json.loads(
        (inputs / "v5/e3-v5-stopped-task-result.json").read_text(encoding="utf-8")
    )
    for case in cases:
        trial = trials[(case["task_id"], case["repeat"], case["arm"])]
        trace = (
            None
            if trace_root is None
            else trace_root / Path(trial["state_directory"]).name / "trace.jsonl"
        )
        if trace is None and Path(trial["state_directory"]).name == stopped_result["id"]:
            trace = inputs / "v5/e3-v5-stopped-trace.jsonl"
        events = (
            [e.model_dump(mode="json") for e in EventLogger(trace).read()]
            if (trace is not None and trace.is_file())
            else []
        )
        if events:
            sources[str(trace)] = digest(trace)
        visible, visibility = committed_visibility(events)
        completed = {
            event["data"].get("call", {}).get("id"): event
            for event in events
            if event["type"] == "tool.completed"
        }
        prepared = []
        presentation_errors = []
        for event in events:
            if event["type"] != "context.tool_batch":
                continue
            for message in event["data"].get("presentations", []):
                call_id = message.get("tool_call_id")
                if call_id not in completed:
                    continue
                try:
                    body = json.loads(message["content"]).get("output", "")
                except (ValueError, TypeError, KeyError, AttributeError):
                    presentation_errors.append(call_id)
                    continue
                projected = deepcopy(completed[call_id])
                projected["data"]["result"]["output"] = (
                    body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                )
                prepared.append(projected)
        groups = [
            {
                "group": number + 1,
                "allowed_corpus": "unknown",
                "candidate": "unknown",
                "rank": "unknown",
                "raw_output": "unknown",
                "prepared": "unknown",
                "sent": "unknown",
                "response_committed": "unknown",
                "history_read": "unknown",
                "cited": "unknown",
                "claim_supported": "unknown",
            }
            for number in range(case.get("groups_required", 0))
        ]
        corpus = root / ".patchloop/retrieval_experiment/corpora" / case["repository_id"]
        required = gold[case["task_id"]]["required_evidence_groups"]
        for row, group in zip(groups, required, strict=True):
            alternatives = [
                EvidenceAlternative.model_validate(alt) for alt in group["alternatives"]
            ]
            row["allowed_corpus"] = any(
                (path := _safe_path(corpus, alt.path)) is not None
                and digest(path) == alt.content_sha256
                for alt in alternatives
            )
            row["source_refs"] = group["alternatives"]
            if events:
                row["raw_output"] = any(
                    _visible_in_event(e, alt, strict=True) for e in events for alt in alternatives
                )
                row["prepared"] = any(
                    _visible_in_event(e, alt, strict=True) for e in prepared for alt in alternatives
                )
                if not row["prepared"] and presentation_errors:
                    row["prepared"] = "unknown"
                row["raw_call_ids"] = [
                    event["data"]["call"].get("id")
                    for event in events
                    if any(_visible_in_event(event, alt, strict=True) for alt in alternatives)
                ]
            if visibility == "response_committed":
                row["response_committed"] = any(
                    _visible_in_event(e, alt, strict=True) for e in visible for alt in alternatives
                )
        rows.append(
            {
                "task_id": case["task_id"],
                "repeat": case["repeat"],
                "arm": case["arm"],
                "historical_summary": case,
                "observation_status": "unknown_pending_original_trace_and_frozen_receipt",
                "evidence_groups": groups,
                "presentation_errors": presentation_errors,
                "required_trace": trial["state_directory"] + "/trace.jsonl",
                "priority": (
                    (case["arm"] == "B" and case.get("answer_parsed") is False)
                    or case.get("mechanical_check_error") is not None
                    or (
                        paired[(case["task_id"], case["repeat"], "A")].get(
                            "all_groups_visible_and_cited"
                        )
                        is True
                        and paired[(case["task_id"], case["repeat"], "B")].get(
                            "all_groups_visible_and_cited"
                        )
                        is False
                    )
                ),
                "limitations": [
                    "Historical prepared-output scoring does not prove committed visibility"
                ],
            }
        )
    report = {
        "schema_version": "patchloop.retrieval-diagnosis.v2",
        "cases": rows,
        "source_sha256": sources,
        "original_scores_modified": False,
        "required_server_material": [
            "48 per-trial trace.jsonl and result.json records for v5/v6",
            "Frozen request receipts/checkpoints from per-trial state.sqlite",
            "Only required evidence, exclude credentials and authentication headers",
        ],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trace-root", type=Path)
    args = parser.parse_args()
    diagnose(args.root, args.output, args.trace_root)
