"""Attribute development-set B misses without changing frozen scoring outputs."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from pydantic import TypeAdapter

from patchloop.evaluation.retrieval_experiment import (
    OfflineGold,
    OfflineResult,
    OfflineTask,
    _evidence_matches,
    _indexed_hits,
    _interleave,
    load_snapshot,
)
from patchloop.intelligence.search import RepositorySearch


def diagnose(root: Path, run_path: Path) -> Path:
    public = root / "benchmarks" / "retrieval_experiment"
    private = root / ".patchloop" / "retrieval_experiment"
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    repositories = {record["repository_id"]: record for record in manifest["repositories"]}
    tasks = TypeAdapter(list[OfflineTask]).validate_json(
        (public / "offline_tasks.json").read_text(encoding="utf-8")
    )
    gold = TypeAdapter(list[OfflineGold]).validate_json(
        (private / "gold" / "offline_gold_development.json").read_text(encoding="utf-8")
    )
    run = json.loads(run_path.read_text(encoding="utf-8"))
    if run["split"] != "development":
        raise ValueError("diagnosis is restricted to the development split")
    results = TypeAdapter(list[OfflineResult]).validate_python(run["results"])
    by_task = {task.id: task for task in tasks}
    by_gold = {item.id: item for item in gold}
    searchers: dict[str, RepositorySearch] = {}
    rows = []
    for result in results:
        if result.arm != "B" or result.query_mode != "controlled":
            continue
        task = by_task[result.task_id]
        reference = by_gold[result.task_id]
        if reference.expected_behavior == "not_found":
            reason = "false_positive" if result.false_positive else "correct_empty"
            rows.append(
                {
                    "task_id": task.id,
                    "repository_id": task.repository_id,
                    "category": task.category,
                    "reason": reason,
                }
            )
            continue
        if result.complete_evidence:
            rows.append(
                {
                    "task_id": task.id,
                    "repository_id": task.repository_id,
                    "category": task.category,
                    "reason": "complete",
                }
            )
            continue
        record = repositories[task.repository_id]
        corpus = private / "corpora" / task.repository_id
        if task.repository_id not in searchers:
            snapshot = load_snapshot(corpus, record["corpus_sha256"], private / "index")
            searchers[task.repository_id] = RepositorySearch(corpus, snapshot)
        search = searchers[task.repository_id]
        all_hits, _, _ = _interleave([_indexed_hits(search, q) for q in task.queries])
        reasons = []
        for group in reference.required_evidence_groups:
            if any(
                _evidence_matches(hit, alt) for hit in result.hits for alt in group.alternatives
            ):
                continue
            if any(_evidence_matches(hit, alt) for hit in all_hits for alt in group.alternatives):
                reasons.append("rank_or_budget_loss")
            elif any(hit.path == alt.path for hit in all_hits for alt in group.alternatives):
                reasons.append("presentation_loss")
            else:
                reasons.append("candidate_miss")
        rows.append(
            {
                "task_id": task.id,
                "repository_id": task.repository_id,
                "category": task.category,
                "reason": reasons[0] if len(set(reasons)) == 1 else "mixed",
                "missing_group_reasons": reasons,
            }
        )
        print(f"{task.id}: {rows[-1]['reason']}", flush=True)
    output = {
        "source_run": str(run_path),
        "classification": "diagnostic, draft gold pending independent review",
        "counts": dict(Counter(row["reason"] for row in rows)),
        "rows": rows,
    }
    path = run_path.with_name(run_path.stem + "-diagnosis.json")
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    print(diagnose(args.root.resolve(strict=True), args.run.resolve(strict=True)))


if __name__ == "__main__":
    main()
