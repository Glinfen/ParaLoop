"""Measure the bounded map on development Agent prompts without model calls."""

from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter

from pydantic import TypeAdapter

from patchloop.context.engine import ContextEngine
from patchloop.evaluation.retrieval_experiment import AgentGold, AgentTask, load_snapshot
from patchloop.intelligence.repo_map import build_repo_map
from patchloop.intelligence.search import RepositorySearch
from patchloop.providers.base import ModelMessage


def diagnose(root: Path) -> Path:
    public = root / "benchmarks" / "retrieval_experiment"
    private = root / ".patchloop" / "retrieval_experiment"
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    repositories = {r["repository_id"]: r for r in manifest["repositories"]}
    tasks = TypeAdapter(list[AgentTask]).validate_json(
        (public / "agent_tasks.json").read_text(encoding="utf-8")
    )
    gold = TypeAdapter(list[AgentGold]).validate_json(
        (private / "gold" / "agent_gold_development.json").read_text(encoding="utf-8")
    )
    by_gold = {item.id: item for item in gold}
    rows = []
    for task in tasks:
        if task.split != "development":
            continue
        record = repositories[task.repository_id]
        corpus = private / "corpora" / task.repository_id
        snapshot = load_snapshot(corpus, record["corpus_sha256"], private / "index")
        search = RepositorySearch(corpus, snapshot)
        started = perf_counter()
        result = build_repo_map(snapshot, search, task.prompt, record["corpus_sha256"])
        elapsed_ms = (perf_counter() - started) * 1000
        content = result.model_dump_json(exclude_none=True)
        tokens = ContextEngine.estimate_message(ModelMessage(role="tool", content=content))
        reference = by_gold[task.id]
        groups = [
            any(
                entry.path == alternative.path
                and alternative.start_line <= entry.line <= alternative.end_line
                for entry in result.entries
                for alternative in group.alternatives
            )
            for group in reference.required_evidence_groups
        ]
        row = {
            "task_id": task.id,
            "repository_id": task.repository_id,
            "orientation_only": result.orientation_only,
            "truncated": result.truncated,
            "entry_count": len(result.entries),
            "estimated_tokens": tokens,
            "elapsed_ms": elapsed_ms,
            "definition_count": sum(entry.signature is not None for entry in result.entries),
            "heuristic_relation_count": sum(entry.heuristic for entry in result.entries),
            "anchor_groups_exposed": sum(groups),
            "anchor_group_count": len(groups),
        }
        rows.append(row)
        print(row, flush=True)
    path = private / "runs" / "map-development-diagnostic.json"
    path.write_text(
        json.dumps(
            {
                "status": "diagnostic; draft gold pending independent Agent review",
                "rows": rows,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


if __name__ == "__main__":
    print(diagnose(Path(__file__).resolve().parents[1]))
