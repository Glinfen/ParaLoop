"""Merge independent repository Agent gold reviews into a hash-bound gate record."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def merge(root: Path) -> Path:
    private = root / ".patchloop" / "retrieval_experiment"
    public = root / "benchmarks" / "retrieval_experiment"
    task_paths = (public / "offline_tasks.json", public / "agent_tasks.json")
    gold_paths = (private / "gold" / "offline_gold.json", private / "gold" / "agent_gold.json")
    tasks = [task for path in task_paths for task in json.loads(path.read_text(encoding="utf-8"))]
    bindings = {
        "manifest_sha256": _sha(public / "manifest.json"),
        "offline_tasks_sha256": _sha(task_paths[0]),
        "agent_tasks_sha256": _sha(task_paths[1]),
        "offline_gold_sha256": _sha(gold_paths[0]),
        "agent_gold_sha256": _sha(gold_paths[1]),
        "review_packet_sha256": _sha(private / "review-packet.md"),
    }
    by_id = {task["id"]: task for task in tasks}
    if len(tasks) != 78 or len(by_id) != 78:
        raise ValueError("expected 78 unique tasks")
    items = []
    sources = []
    for repository_id in ("patchloop", "requests", "django"):
        path = private / f"gold-review-{repository_id}.json"
        review = json.loads(path.read_text(encoding="utf-8"))
        source_items = review.get("items")
        if (
            review.get("repository_id") != repository_id
            or not str(review.get("reviewer", "")).startswith("agent:")
            or not review.get("reviewer_session")
            or not review.get("reviewed_at")
            or review.get("input_sha256") != bindings
            or review.get("access_audit") != "self_reported"
            or not isinstance(source_items, list)
            or len(source_items) != 26
        ):
            raise ValueError(f"invalid repository gold review: {repository_id}")
        sources.append({"repository_id": repository_id, "sha256": _sha(path)})
        for item in source_items:
            if item.get("id") not in by_id or by_id[item["id"]]["repository_id"] != repository_id:
                raise ValueError(f"review task repository mismatch: {item.get('id')}")
            items.append(
                {
                    **item,
                    "reviewer": review["reviewer"],
                    "reviewer_session": review["reviewer_session"],
                    "reviewed_at": review["reviewed_at"],
                }
            )
    if len(items) != 78 or len({item["id"] for item in items}) != 78:
        raise ValueError("gold reviews are missing or duplicated")
    resolved = all(
        item.get("verdict") in {"accepted", "revised"}
        and item.get("notes")
        and all(
            item.get(key) is True for key in ("evidence_checked", "task_checked", "rubric_checked")
        )
        for item in items
    )
    output = {
        "protocol": "patchloop.retrieval-agent-gold-review.v1",
        "status": "agent_reviewed" if resolved else "pending",
        **bindings,
        "source_reviews": sources,
        "access_audit": "self_reported",
        "items": sorted(items, key=lambda item: item["id"]),
    }
    path = private / "gold-review.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


if __name__ == "__main__":
    print(merge(Path(__file__).resolve().parents[1]))
