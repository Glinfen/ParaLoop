"""Audit the published revisions, the private draft, and the broker's actual billable calls."""

from __future__ import annotations

import ast
import gzip
import hashlib
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from lab import events, read, save


def definitions(source):
    try:
        tree = ast.parse(source)
    except (ValueError, SyntaxError):
        return set()
    return {
        ast.dump(n)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def cell(root, case, mode):
    label = f"{case}-{mode}"
    folder = root / "results" / label
    result = read(folder / "result.json")
    timeline = events(folder / "events.jsonl")
    start = read(folder / "arrivals.json")["A"]
    repo = root / "arms" / label / "work/repo"
    fields = (
        "first_A",
        "jointly_delivered",
        "checks",
        "joint_delivery_seconds",
        "submission_seconds",
        "repairs",
    )
    record = {k: result[k] for k in fields}
    record.update(case=case, mode=mode)
    if case == "click":
        joint = root / "results/scores" / label / "joint.log"
        if joint.exists():
            for line in joint.read_text(errors="replace").splitlines():
                with suppress(ValueError):
                    observation = json.loads(line)
                    if isinstance(observation, dict) and "editor_nice" in observation:
                        record["observed_priority"] = observation
    record["events"] = [
        {**{k: v for k, v in e.items() if k != "at"}, "seconds": round(e["at"] - start, 3)}
        for e in timeline
        if e["event"].startswith("slice_") or e["event"] == "submit"
    ]
    drafts, status, kinds, tokens = [], Counter(), Counter(), Counter()
    for meta in sorted((root / "results/wire" / label).glob("*/meta.json")):
        request = json.loads(gzip.decompress((meta.parent / "request.json.gz").read_bytes()))
        first = request["messages"][0].get("content") or ""
        kind = (
            "draft"
            if first.startswith("PATCHLOOP_SLICE_DRAFT_V1")
            else "route"
            if first.startswith(("PATCHLOOP_SLICE_ROUTER_V1", "PATCHLOOP_SCOPED_REFERENCES_V1"))
            else "agent"
        )
        status[str(read(meta).get("status"))] += 1
        kinds[kind] += 1
        if not (meta.parent / "response.gz").exists():
            continue
        try:
            answer = json.loads(gzip.decompress((meta.parent / "response.gz").read_bytes()))
        except (ValueError, OSError):
            continue
        tokens[kind] += (answer.get("usage") or {}).get("total_tokens", 0)
        if kind == "draft" and "choices" in answer:
            raw = (answer["choices"][0]["message"].get("content") or "").strip()
            if raw.startswith("```") and raw.endswith("```"):
                raw = raw.split("\n", 1)[1].rsplit("```", 1)[0]
            with suppress(ValueError, TypeError, KeyError):
                drafts.extend(json.loads(raw)["files"])
    record.update(http=dict(status), calls=dict(kinds), tokens=dict(tokens))
    with sqlite3.connect(folder / "coordination.sqlite") as db:
        jobs = {
            j["request_id"]: j
            for (raw,) in db.execute("select payload_json from project_tasks")
            if (j := json.loads(raw))
        }
        record["jobs"] = {
            key: {
                "status": j["status"],
                "start": j.get("start_sha"),
                "published": j.get("delivery_sha"),
                "reason": j.get("reason"),
                "repair_for": j.get("repair_for"),
                "finished_s": round(datetime.fromisoformat(j["finished_at"]).timestamp() - start, 3)
                if j.get("finished_at")
                else None,
            }
            for key, j in jobs.items()
        }
        record["B_started_on_A"] = bool(
            jobs["A"].get("delivery_sha") and jobs["B"]["start_sha"] == jobs["A"]["delivery_sha"]
        )
        plan = jobs["B"]["spec"].get("plan_text") or ""
        record["B_received_draft"] = "Your own private preparation" in plan
        transfers = []
        for stmt, reply in db.execute(
            "select call_json,result_json from tool_calls "
            "where task_id=? order by completed_at,call_id",
            ("project-dev-" + jobs["B"]["id"],),
        ):
            action = json.loads(stmt)
            if action["name"] == "apply_shared_work" and reply:
                transfers.append(
                    {
                        "path": action["arguments"].get("path"),
                        "success": json.loads(reply).get("success"),
                    }
                )
        record["B_transfers"] = transfers
    kept = []
    for draft in drafts:
        path, content = draft["path"], draft["content"]
        cmd = subprocess.run(
            ["git", "-C", repo, "show", result["accepted_sha"] + ":" + path], capture_output=True
        )
        released = cmd.stdout.decode() if cmd.returncode == 0 else ""
        nodes = definitions(content)
        kept.append(
            {
                "path": path,
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
                "in_published_tree": cmd.returncode == 0,
                "exact_bytes": cmd.returncode == 0 and cmd.stdout == content.encode(),
                "functions": len(nodes),
                "identical_functions": len(nodes & definitions(released)),
            }
        )
    record["published_draft_files"] = kept
    return record


def main(root):
    protocol = read(root / "results/protocol.json")
    rows = [cell(root, case, mode) for case in protocol["cases"] for mode in protocol["arms"]]
    save(root / "results/slice-audit.json", rows)
    for row in rows:
        print(
            row["case"],
            row["mode"],
            row["joint_delivery_seconds"],
            row["calls"],
            row["repairs"],
            row["http"],
            row["B_started_on_A"],
            row["published_draft_files"],
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
