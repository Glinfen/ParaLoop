"""Read-only, layered reporting. Never invokes providers or changes old verdicts."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from patchloop.domain import Task
from patchloop.evaluation.retrieval_scoring import (
    assess_trial,
    draft_reference_feedback,
    parse_answer,
)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identity: str = Field(min_length=1)
    summary_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["not_reviewed", "complete", "partial", "incorrect", "not_applicable"]
    reviewer: str = Field(min_length=1)
    method: str = Field(min_length=1)
    reason: str = Field(min_length=1)


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def artifact(path: Path) -> dict:
    return {"path": str(path.absolute()), "sha256": sha(path)}


def money(value) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and result >= 0 else None


def report(summaries: list[Path], *, reviews: Path | None = None) -> dict:
    review_map = {}
    for data in read(reviews) if reviews else []:
        item = Review.model_validate(data)
        if item.identity in review_map:
            raise ValueError("duplicate review identity")
        review_map[item.identity] = item
    rows = []
    seen = set()
    used = set()
    for path in summaries:
        source = artifact(path)
        document = read(path)
        for result in document["results"]:
            identity = result["identity"]
            if not identity or any(c in identity for c in "/\\:") or identity in {".", ".."}:
                raise ValueError("unsafe trial identity")
            if identity in seen:
                raise ValueError("duplicate result identity")
            seen.add(identity)
            # Both supported layouts are produced by the existing framework runners.
            probe = result.get("mode") == "frozen_context_probe"
            directory = path.parent if probe else path.parent / identity
            sources = [source]
            receipt_path = directory / "receipt.json"
            cost = money(result.get("cost_cny"))
            usage_known = result.get("usage_known") is True
            report_data = result.get("report") or {}
            usage_known &= report_data.get("cost_status") != "unknown"
            usage_known &= not report_data.get("unknown_usage_attempts", 0)
            receipt_ok = False
            if receipt_path.is_file():
                receipt = read(receipt_path)
                sources.append(artifact(receipt_path))
                receipt_cost = money(receipt.get("cost_cny"))
                requests = receipt.get("requests", [])
                receipt_ok = (
                    receipt.get("usage_unknown") is False
                    and all(r.get("state") == "settled" for r in requests)
                    and len(requests) == result.get("api_requests")
                    and cost is not None
                    and receipt_cost == cost
                    and (
                        not result.get("receipt_sha256")
                        or result["receipt_sha256"] == sources[-1]["sha256"]
                    )
                )
                usage_known &= receipt_ok
            else:
                usage_known = False
            engineering = {
                "status": "unknown",
                "reason": "missing_task_or_trace",
                "scope": "recorded_runtime_checks",
            }
            references = {"status": "unknown", "reason": "no_committed_observation_check"}
            task_path = directory / "task-result.json"
            trace_path = directory / "state" / "trace.jsonl"
            stop = result.get("control_outcome") or result.get("blocked_reason")
            stop = stop or document.get("stop_reason")
            if task_path.is_file() and trace_path.is_file():
                sources.extend([artifact(task_path), artifact(trace_path)])
                task = Task.model_validate(read(task_path))
                if task.id != identity or task.status.value != result.get("task_status"):
                    raise ValueError("task identity/status differs from summary")
                if task.report and task.report.summary != report_data.get("summary"):
                    raise ValueError("task answer differs from summary")
                assessment = assess_trial(task, trace_path, receipts_complete=receipt_ok)
                reliable = assessment.runtime_reliability_ok
                engineering = {
                    "status": "passed"
                    if reliable is True
                    else "failed"
                    if reliable is False
                    else "unknown",
                    "reason": assessment.reason_code,
                    "scope": "recorded_runtime_checks",
                    "assessment": assessment.model_dump(mode="json"),
                }
                stop = stop or assessment.reason_code
                events = [
                    json.loads(line)
                    for line in trace_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                check = draft_reference_feedback(report_data.get("summary") or "", events)
                references = {
                    "status": "unknown"
                    if check["visibility"] != "response_committed"
                    or not check["answer_parsed"]
                    or not check["references_checked"]
                    else "issues_found"
                    if check["issue_count"]
                    else "no_structural_issues_found",
                    "check": check,
                }
            if (not usage_known or cost is None) and engineering["status"] != "failed":
                engineering = {**engineering, "status": "unknown", "reason": "unsettled_usage"}
            review = review_map.get(identity)
            semantic = {
                "status": "not_reviewed",
                "reviewer": None,
                "method": None,
                "reason": "No source-bound semantic review supplied.",
            }
            if review:
                if review.summary_sha256 != source["sha256"]:
                    raise ValueError("semantic review is bound to a different summary")
                used.add(identity)
                semantic = review.model_dump(mode="json", exclude={"identity", "summary_sha256"})
            rows.append(
                {
                    "identity": identity,
                    "cell": path.parent.name,
                    "mode": result.get("mode"),
                    "task_status": result.get("task_status"),
                    "stop_reason": stop,
                    "control_outcome": result.get("control_outcome"),
                    "legacy_passed": result.get("passed"),
                    "verification_summary": report_data.get("verification_summary"),
                    "official_outcome": result.get("outcome"),
                    "patch_evidence": result.get("patch_evidence"),
                    "answer_parsed": parse_answer(report_data.get("summary")) is not None,
                    "engineering": engineering,
                    "references": references,
                    "semantic": semantic,
                    "usage_known": bool(usage_known and cost is not None),
                    "cost_cny": str(cost) if usage_known and cost is not None else None,
                    "reported_cost_cny": result.get("cost_cny"),
                    "sources": sources,
                }
            )
    if set(review_map) != used:
        raise ValueError("review contains identities absent from selected summaries")
    if not rows:
        raise ValueError("no result rows")
    return {
        "schema_version": "working_readiness_v2",
        "rows": rows,
        "reviews_source": artifact(reviews) if reviews else None,
        "counts": {
            field: dict(Counter(row[field]["status"] for row in rows))
            for field in ("engineering", "references", "semantic")
        },
        "known_cost_cny": str(
            sum((Decimal(row["cost_cny"]) for row in rows if row["usage_known"]), Decimal(0))
        ),
        "unknown_cost_rows": sum(not row["usage_known"] for row in rows),
        "conclusions": {
            "engineering_delivery": {
                "status": "not_determined",
                "reason": "Runtime observations do not certify a code change.",
            },
            "basic_capability": {
                "status": "review_required",
                "supporting_review_ids": [
                    row["identity"]
                    for row in rows
                    if row["semantic"]["status"] in {"complete", "partial"}
                    and row["task_status"] == "completed"
                    and row["mode"] == "task_continuation"
                ],
                "reason": "Review useful claims and evidence; no automatic acceptance.",
            },
            "experimental_benefit": {
                "status": "not_determined",
                "reason": "Requires a frozen, comparable experiment.",
            },
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summaries", nargs="+", type=Path)
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    # Build first, then create a NEW view. Never overwrite any archive or source.
    data = report(args.summaries, reviews=args.reviews)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
