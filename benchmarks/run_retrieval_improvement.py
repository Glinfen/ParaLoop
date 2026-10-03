"""E0 offline ablations on exposed questions. Never invokes a model or authorizes payment."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
from pathlib import Path
from time import perf_counter
from tokenize import open as open_python

from patchloop.context.tool_batch import bound_tool_batch
from patchloop.domain import ToolResult
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_experiment import EvidenceAlternative, OfflineGold, verify_gold
from patchloop.evaluation.retrieval_lock import source_digest
from patchloop.evaluation.retrieval_scoring import _visible_in_event
from patchloop.intelligence.cache import RepositorySearchSession
from patchloop.security import SecretRedactor
from patchloop.tools.base import ToolContext
from patchloop.tools.readonly import SearchTextInput, SearchTextTool


def visible(output: object, alternative: dict, tool_name: str = "search_code") -> bool:
    return _visible_in_event(
        {
            "type": "tool.completed",
            "data": {
                "call": {"name": tool_name},
                "result": {
                    "success": True,
                    "output": output
                    if isinstance(output, str)
                    else json.dumps(output, ensure_ascii=False),
                },
            },
        },
        EvidenceAlternative.model_validate(alternative),
        strict=True,
    )


def prompt_clues(prompt: str) -> list[str]:
    """A deterministic, gold-free query writer. No task-specific aliases."""
    quoted = re.findall(r"`([^`\n]+)`", prompt)
    identifiers = re.findall(r"\b(?:[A-Za-z]+_[A-Za-z_]+|[A-Z][a-z]+[A-Z][A-Za-z]+)\b", prompt)
    words = re.findall(r"[A-Za-z][A-Za-z_]{3,}", prompt)
    stop = {
        "which",
        "where",
        "what",
        "does",
        "that",
        "with",
        "from",
        "this",
        "when",
        "locate",
        "find",
        "explain",
        "implementation",
        "function",
        "method",
    }
    fallback = sorted(
        (word for word in words if word.casefold() not in stop),
        key=lambda word: (-len(word), words.index(word)),
    )
    return list(dict.fromkeys(quoted + identifiers + fallback))[:3] or [prompt]


def identity_errors(corpus: Path, output: object) -> int:
    if not isinstance(output, dict):
        return 0
    errors = 0
    for hit in output.get("hits", []):
        path = (corpus / hit["path"]).resolve(strict=True)
        path.relative_to(corpus.resolve())
        with open_python(str(path)) as stream:
            lines = stream.read().splitlines()
        if hashlib.sha256(path.read_bytes()).hexdigest() != hit["source_digest"]:
            errors += 1
        for snippet in hit["snippets"]:
            expected = "\n".join(lines[snippet["start_line"] - 1 : snippet["end_line"]])
            if (snippet["last_line_complete"] and snippet["text"] != expected) or hashlib.sha256(
                snippet["text"].encode()
            ).hexdigest() != snippet["content_sha256"]:
                errors += 1
    return errors


def run(root: Path, output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=False)
    frozen_source = source_digest(root)
    (output / "source-sha256.txt").write_text(frozen_source + "\n", encoding="utf-8")
    public = root / "benchmarks/retrieval_experiment"
    private = root / ".patchloop/retrieval_experiment"
    tasks_file = public / "offline_tasks.json"
    tasks = json.loads(tasks_file.read_text(encoding="utf-8"))
    # Freeze the already-written queries before loading any gold. These exposed
    # questions are diagnostics and must never be relabeled as a new blind holdout.
    (output / "queries.json").write_bytes(tasks_file.read_bytes())
    query_protocol = {task["id"]: prompt_clues(task["prompt"]) for task in tasks}
    (output / "prompt-queries.json").write_text(
        json.dumps(
            {
                "protocol": "prompt-only-deterministic-v1",
                "queries": query_protocol,
                "independent_human_review": "not performed; exposed diagnostic questions only",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    gold = {
        row["id"]: row
        for row in json.loads((private / "gold/offline_gold.json").read_text(encoding="utf-8"))
    }
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    rows = []
    for record in manifest["repositories"]:
        repo_id = record["repository_id"]
        corpus = private / "corpora" / repo_id
        if repository_tree_sha256(corpus) != record["corpus_sha256"]:
            raise ValueError(f"corpus drift: {repo_id}")
        session = RepositorySearchSession()
        search = session.acquire(
            corpus, output / "index" / f"{repo_id}.json", record["corpus_sha256"]
        )
        for task in (task for task in tasks if task["repository_id"] == repo_id):
            expected = gold[task["id"]]
            verify_gold(corpus, OfflineGold.model_validate(expected))
            for variant in ("legacy", "eligibility", "snippets", "full", "A_prompt", "B1_prompt"):
                results = []
                candidates = []
                observations = []
                started = perf_counter()
                queries = (
                    query_protocol[task["id"]] if variant.endswith("_prompt") else task["queries"]
                )
                for number, query in enumerate(queries[:3]):
                    if variant == "legacy":
                        result = [hit.model_dump(mode="json") for hit in search.search(query)]
                        candidates.extend(
                            symbol.model_dump() for symbol in search._symbols.values()
                        )
                    elif variant == "A_prompt":
                        context = ToolContext(corpus)
                        context.exploration_policy = "bounded_v1"
                        result = context._run_policy_checked(
                            SearchTextTool(), SearchTextInput(query=query, max_results=50)
                        )
                    else:
                        result = search.evidence_search(
                            query,
                            snippets=variant != "eligibility",
                            two_symbols=variant in {"full", "B1_prompt"},
                            diagnostic=True,
                        )
                        candidates.extend(search.last_observation["candidates"])
                        observations.append(
                            {
                                key: value
                                for key, value in search.last_observation.items()
                                if key != "candidates"
                            }
                        )
                    results.append(
                        ToolResult(
                            call_id=str(number),
                            tool_name="search_text" if variant == "A_prompt" else "search_code",
                            success=True,
                            output=result if isinstance(result, str) else json.dumps(result),
                        )
                    )
                presented = bound_tool_batch(
                    task["id"],
                    results,
                    per_tool_chars=16000,
                    fits=lambda _: True,
                    redactor=SecretRedactor(),
                    exploration_policy="bounded_v1",
                )
                bodies = [json.loads(message.content) for message in presented]
                groups = expected["required_evidence_groups"]
                tool_name = results[0].tool_name
                covered = [
                    any(
                        visible(body.get("output", []), alt, tool_name)
                        for body in bodies
                        for alt in group["alternatives"]
                    )
                    for group in groups
                ]
                raw_covered = [
                    any(
                        visible(
                            result.output if variant == "A_prompt" else json.loads(result.output),
                            alt,
                            tool_name,
                        )
                        for result in results
                        for alt in group["alternatives"]
                    )
                    for group in groups
                ]
                candidate_covered = [
                    any(
                        candidate["path"] == alt["path"]
                        and candidate["start_line"] <= alt["start_line"]
                        and candidate["end_line"] >= alt["end_line"]
                        for candidate in candidates
                        for alt in group["alternatives"]
                    )
                    for group in groups
                ]

                def has_hits(body):
                    output_body = body.get("output", [])
                    return (
                        bool(output_body.get("hits"))
                        if isinstance(output_body, dict)
                        else bool(output_body)
                    )

                row = {
                    "task_id": task["id"],
                    "repository": repo_id,
                    "variant": variant,
                    "logical_calls": len(results),
                    "coverage": statistics.mean(covered) if groups else None,
                    "candidate_recall": statistics.mean(candidate_covered)
                    if groups and variant != "A_prompt"
                    else None,
                    "presented_coverage": statistics.mean(covered) if groups else None,
                    "raw_coverage": statistics.mean(raw_covered) if groups else None,
                    "false_positive": any(has_hits(body) for body in bodies)
                    if expected["expected_behavior"] == "not_found"
                    else None,
                    "truncated": any(body["output_truncated"] for body in bodies),
                    "identity_errors": sum(
                        identity_errors(corpus, body.get("output")) for body in bodies
                    ),
                    "bytes": sum(len(message.content.encode()) for message in presented),
                    "elapsed_ms": (perf_counter() - started) * 1000,
                }
                rows.append(row)
                with (output / "evidence.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(
                        json.dumps(
                            {
                                "task_id": task["id"],
                                "variant": variant,
                                "queries": queries[:3],
                                "corpus_sha256": record["corpus_sha256"],
                                "observations": observations,
                                "raw_results": [
                                    result.model_dump(mode="json") for result in results
                                ],
                                "presentations": [
                                    message.model_dump(mode="json") for message in presented
                                ],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                with (output / "samples.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row) + "\n")
            print(f"{repo_id}/{task['id']} complete", flush=True)
        if repository_tree_sha256(corpus) != record["corpus_sha256"]:
            raise ValueError(f"corpus changed: {repo_id}")
    summary = {}
    for variant in ("legacy", "eligibility", "snippets", "full", "A_prompt", "B1_prompt"):
        subset = [row for row in rows if row["variant"] == variant]
        summary[variant] = {
            "tasks": len(subset),
            "coverage": statistics.mean(
                row["coverage"] for row in subset if row["coverage"] is not None
            ),
            "raw_coverage": statistics.mean(
                row["raw_coverage"] for row in subset if row["raw_coverage"] is not None
            ),
            "candidate_recall": statistics.mean(
                row["candidate_recall"] for row in subset if row["candidate_recall"] is not None
            )
            if variant != "A_prompt"
            else None,
            "false_positives": sum(row["false_positive"] is True for row in subset),
            "truncated_tasks": sum(row["truncated"] for row in subset),
            "identity_errors": sum(row["identity_errors"] for row in subset),
            "bytes": sum(row["bytes"] for row in subset),
        }
    result = {
        "protocol": "retrieval-improvement-v1/e0",
        "exposed_diagnostics_only": True,
        "source_sha256": frozen_source,
        "source_unchanged": source_digest(root) == frozen_source,
        "query_sha256": hashlib.sha256(tasks_file.read_bytes()).hexdigest(),
        "summary": summary,
        "candidate_gate": (
            summary["full"]["coverage"] >= summary["legacy"]["coverage"]
            and summary["full"]["false_positives"] <= summary["legacy"]["false_positives"]
        ),
        "paid_stages": "not executed; no authorization generated",
    }
    if not result["source_unchanged"]:
        result["candidate_gate"] = False
    if summary["full"]["identity_errors"]:
        result["candidate_gate"] = False
    (output / "report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.root, args.output)
