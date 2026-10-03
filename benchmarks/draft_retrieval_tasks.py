"""Expand private P3-04 task proposals into public prompts and private draft gold."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from patchloop.intelligence.models import RepositorySnapshot


def _evidence(root: Path, snapshot: RepositorySnapshot, anchor: dict) -> dict:
    if "symbol" in anchor:
        matched = [
            symbol
            for item in snapshot.files
            for symbol in item.symbols
            if symbol.qualified_name == anchor["symbol"]
        ]
        if len(matched) != 1:
            raise ValueError(f"symbol anchor is not unique: {anchor['symbol']}")
        symbol = matched[0]
        relative, number = symbol.path, symbol.start_line
    else:
        relative = anchor["path"]
        content = (root / relative).read_text(encoding="utf-8")
        matches = [
            number
            for number, line in enumerate(content.splitlines(), 1)
            if anchor["needle"] in line
        ]
        if len(matches) != 1:
            raise ValueError(f"line anchor is not unique: {relative}/{anchor['needle']}")
        number = matches[0]
    path = root / relative
    line = path.read_text(encoding="utf-8").splitlines()[number - 1].strip()
    return {
        "path": relative,
        "start_line": number,
        "end_line": number,
        "text": line,
        "content_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def draft(root: Path, spec_path: Path) -> None:
    public = root / "benchmarks" / "retrieval_experiment"
    private = root / ".patchloop" / "retrieval_experiment"
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    records = {item["repository_id"]: item for item in manifest["repositories"]}
    specs = json.loads(spec_path.read_text(encoding="utf-8"))
    agent_details = json.loads(
        spec_path.with_name("agent_evidence.json").read_text(encoding="utf-8")
    )
    snapshots: dict[str, RepositorySnapshot] = {}
    offline, gold, agent, agent_gold = [], [], [], []
    for spec in specs:
        repository_id = spec["repository_id"]
        record = records[repository_id]
        corpus = private / "corpora" / repository_id
        if spec["kind"] == "agent":
            detail = agent_details[spec["id"]]
            agent.append(
                {
                    key: spec[key]
                    for key in (
                        "id",
                        "repository_id",
                        "family_id",
                        "split",
                        "category",
                        "language",
                        "prompt",
                    )
                }
                | {"revision": record["revision"]}
            )
            if len(detail.get("evidence_groups", [])) < 2:
                raise ValueError(f"agent task requires two evidence groups: {spec['id']}")
            if repository_id not in snapshots:
                snapshots[repository_id] = RepositorySnapshot.load(
                    private / "index" / f"{record['corpus_sha256']}-v1.json"
                )
            agent_gold.append(
                {
                    "id": spec["id"],
                    "required_evidence_groups": [
                        {
                            "alternatives": [
                                _evidence(corpus, snapshots[repository_id], anchor)
                                for anchor in alternatives
                            ]
                        }
                        for alternatives in detail["evidence_groups"]
                    ],
                    "claim_rubric": detail["claim_rubric"],
                    "review_record": "pending independent Agent review",
                }
            )
            continue
        offline.append(
            {
                key: spec[key]
                for key in (
                    "id",
                    "repository_id",
                    "family_id",
                    "split",
                    "category",
                    "language",
                    "prompt",
                    "queries",
                )
            }
            | {"revision": record["revision"]}
        )
        if spec["evidence_groups"] and repository_id not in snapshots:
            snapshots[repository_id] = RepositorySnapshot.load(
                private / "index" / f"{record['corpus_sha256']}-v1.json"
            )
        groups = [
            {
                "alternatives": [
                    _evidence(corpus, snapshots[repository_id], anchor) for anchor in alternatives
                ]
            }
            for alternatives in spec["evidence_groups"]
        ]
        gold.append(
            {
                "id": spec["id"],
                "expected_behavior": spec["expected_behavior"],
                "required_evidence_groups": groups,
                "review_record": "pending independent Agent review",
            }
        )
    public.mkdir(parents=True, exist_ok=True)
    (private / "gold").mkdir(parents=True, exist_ok=True)
    (public / "offline_tasks.json").write_text(
        json.dumps(offline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (public / "agent_tasks.json").write_text(
        json.dumps(agent, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (private / "gold" / "offline_gold.json").write_text(
        json.dumps(gold, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (private / "gold" / "agent_gold.json").write_text(
        json.dumps(agent_gold, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"drafted {len(offline)} offline tasks and {len(agent)} agent tasks")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--spec", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    spec = args.spec or root / ".patchloop" / "retrieval_experiment" / "draft_specs.json"
    draft(root, spec)


if __name__ == "__main__":
    main()
