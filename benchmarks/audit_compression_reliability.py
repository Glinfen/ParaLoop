"""Read-only v2 diagnostic view of the historical E1a; no provider or credential access."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from patchloop.domain import Task
from patchloop.evaluation.retrieval_experiment import AgentGold
from patchloop.evaluation.retrieval_scoring import (
    _visible_in_event,
    assess_trial,
    committed_visibility,
    parse_answer,
    stage_assessment,
)
from patchloop.evaluation.swebench import write_json


def audit(root: Path, output: Path) -> dict:
    base = root / ".patchloop/retrieval-improvement-deepseek-cny-v1/E1a"
    rows = json.loads((base / "results.json").read_text("utf-8"))
    original_hashes = {
        p.relative_to(base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in base.rglob("*")
        if p.is_file()
    }
    for row in rows:
        state = base / row["identity"]
        result = Task.model_validate_json((state / "result.json").read_bytes())
        receipt = base / "receipts" / f"{row['identity']}.json"
        row["assessment"] = assess_trial(
            result,
            state / "trace.jsonl",
            receipts_complete=receipt.is_file(),
            evidence_identity_errors=row.get("evidence_identity_errors", 0),
        ).model_dump()
    stage = stage_assessment(rows, [row["identity"] for row in rows])
    state = base / "ds-cny-agent-p01-B1"
    events = [json.loads(line) for line in (state / "trace.jsonl").read_text("utf-8").splitlines()]
    visible, visibility = committed_visibility(events)
    gold = next(
        AgentGold.model_validate(row)
        for row in json.loads(
            (root / ".patchloop/retrieval_experiment/gold/agent_gold.json").read_text("utf-8")
        )
        if row["id"] == "agent-p01"
    )
    result = Task.model_validate_json((state / "result.json").read_bytes())
    answer = parse_answer(result.report.summary)
    refs = [r for finding in answer.findings for r in finding.evidence_refs]
    groups = []
    # Read-only SQLite URI avoids migrations and never writes to the historical database.
    with sqlite3.connect(f"file:{(state / 'state.sqlite').as_posix()}?mode=ro", uri=True) as db:
        for index, group in enumerate(gold.required_evidence_groups):
            produced = [
                e
                for e in events
                if e["type"] == "tool.completed"
                and any(_visible_in_event(e, alt, strict=True) for alt in group.alternatives)
            ]
            sent = [
                e
                for e in visible
                if any(_visible_in_event(e, alt, strict=True) for alt in group.alternatives)
            ]
            history = []
            for event in produced:
                call_id = event["data"]["call"]["id"]
                stored = db.execute(
                    "SELECT history_id,readable,capture_incomplete,content_sha256,content "
                    "FROM task_history WHERE kind='tool_result' AND call_id=?",
                    (call_id,),
                ).fetchall()
                history.extend(
                    {
                        "ref": f"history:{r[0]}",
                        "readable": bool(r[1]),
                        "complete": not bool(r[2]),
                        "hash_verified": r[4] is not None
                        and hashlib.sha256(r[4].encode()).hexdigest() == r[3],
                    }
                    for r in stored
                )
            cited = any(
                r.path == alt.path and r.start_line <= alt.start_line and r.end_line >= alt.end_line
                for alt in group.alternatives
                for r in refs
            )
            groups.append(
                {
                    "group_index": index,
                    "paths": sorted({a.path for a in group.alternatives}),
                    "candidate_recall": "unknown; omitted candidate bodies not retained",
                    "tool_presented_full_evidence": bool(produced),
                    "committed_request_visible": bool(sent),
                    "visibility_protocol": visibility,
                    "history_after_compaction": history,
                    "finally_cited": cited,
                    "attribution": "unknown; visibility and citation alone do not prove causality",
                }
            )
    assert all(
        hashlib.sha256((base / p).read_bytes()).hexdigest() == digest
        for p, digest in original_hashes.items()
    )
    report = {
        "version": "compression-reliability.v2",
        "paid_calls": 0,
        "historical_files_unchanged": True,
        "source_hashes": original_hashes,
        "historical_stage": stage,
        "rows": rows,
        "p01_B1_evidence_chain": groups,
    }
    write_json(output, report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = audit(args.root, args.output)
    print(
        json.dumps(
            {
                "historical_stage": report["historical_stage"],
                "p01_B1_evidence_chain": report["p01_B1_evidence_chain"],
            },
            ensure_ascii=True,
        )
    )
