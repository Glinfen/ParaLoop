"""Import independently written P3-04 offline queries without exposing private gold."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from patchloop.evaluation.retrieval_experiment import OfflineTask


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def import_review(
    project_root: Path,
    reviewed_path: Path,
    *,
    replace_prior_review: bool = False,
) -> Path:
    private = project_root / ".patchloop" / "retrieval_experiment"
    reviewed_path = reviewed_path.resolve(strict=True)
    if not reviewed_path.is_relative_to(private.resolve(strict=True)):
        raise ValueError("blind query review must remain outside the model-readable corpus")
    if list((private / "runs").glob("offline-holdout-*.json")) or any(
        path.is_dir() for path in (private / "runs").glob("development-*")
    ):
        raise ValueError("cannot change offline queries after holdout or real Agent execution")
    task_path = project_root / "benchmarks" / "retrieval_experiment" / "offline_tasks.json"
    original_bytes = task_path.read_bytes()
    tasks = json.loads(original_bytes)
    reviewed_bytes = reviewed_path.read_bytes()
    reviewed = json.loads(reviewed_bytes)
    if not isinstance(tasks, list) or not isinstance(reviewed, list):
        raise ValueError("task and review inputs must be lists")
    if len(tasks) != 60 or len(reviewed) != 60:
        raise ValueError("blind query review must contain exactly 60 tasks")
    by_id = {item.get("id"): item for item in reviewed if isinstance(item, dict)}
    if len(by_id) != 60 or set(by_id) != {task["id"] for task in tasks}:
        raise ValueError("blind query review IDs are incomplete or duplicated")
    updated = []
    reviewers = set()
    changed = 0
    for task in tasks:
        item = by_id[task["id"]]
        if item.get("prompt_sha256") != _sha(task["prompt"].encode("utf-8")):
            raise ValueError(f"blind query prompt changed: {task['id']}")
        reviewer, reviewed_at = item.get("reviewer"), item.get("reviewed_at")
        if not isinstance(reviewer, str) or not reviewer.strip() or not reviewed_at:
            raise ValueError(f"blind query review attribution missing: {task['id']}")
        queries = item.get("queries")
        if (
            not isinstance(queries, list)
            or not 1 <= len(queries) <= 3
            or any(
                not isinstance(query, str) or not query.strip() or len(query) > 200
                for query in queries
            )
            or len({query.casefold().strip() for query in queries}) != len(queries)
        ):
            raise ValueError(f"invalid independent queries: {task['id']}")
        queries = [query.strip() for query in queries]
        candidate = OfflineTask.model_validate({**task, "queries": queries})
        changed += candidate.queries != task["queries"]
        updated.append(candidate.model_dump(mode="json"))
        reviewers.add(reviewer.strip())
    evidence_path = private / "query-import.json"
    previous = None
    if evidence_path.exists() and not replace_prior_review:
        raise FileExistsError("blind query import has already been recorded")
    if evidence_path.exists():
        previous_bytes = evidence_path.read_bytes()
        previous_sha = _sha(previous_bytes)
        history = private / "query-import-history"
        history.mkdir(exist_ok=True)
        prior_path = history / f"{previous_sha}.json"
        if prior_path.exists() and prior_path.read_bytes() != previous_bytes:
            raise ValueError("prior blind query import archive was modified")
        prior_path.write_bytes(previous_bytes)
        previous = {"path": str(prior_path), "sha256": previous_sha}
    encoded = (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temporary = task_path.with_name(task_path.name + ".query-import.tmp")
    try:
        temporary.write_bytes(encoded)
        os.replace(temporary, task_path)
    finally:
        temporary.unlink(missing_ok=True)
    evidence = {
        "protocol": "patchloop.retrieval-blind-query-import.v1",
        "imported_at": datetime.now(UTC).isoformat(),
        "source_tasks_sha256": _sha(original_bytes),
        "offline_tasks_sha256": _sha(encoded),
        "reviewed_packet_sha256": _sha(reviewed_bytes),
        "reviewers": sorted(reviewers),
        "changed_query_lists": changed,
        "task_count": len(updated),
        "next_step": "refresh manifest lock, rerun offline development, then sign provenance",
    }
    if previous is not None:
        evidence["previous_import"] = previous
    with evidence_path.open("w" if previous is not None else "x", encoding="utf-8") as stream:
        json.dump(evidence, stream, ensure_ascii=False, indent=2)
    return evidence_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reviewed_packet", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument(
        "--replace-prior-review",
        action="store_true",
        help="archive and replace an import before holdout or real Agent execution",
    )
    args = parser.parse_args()
    print(
        import_review(
            args.root.resolve(strict=True),
            args.reviewed_packet,
            replace_prior_review=args.replace_prior_review,
        )
    )


if __name__ == "__main__":
    main()
