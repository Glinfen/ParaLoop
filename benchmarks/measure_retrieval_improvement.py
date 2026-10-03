"""Isolated-process E0 lifecycle matrix; no Provider or credentials required."""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import statistics
import subprocess
import sys
from pathlib import Path
from time import perf_counter

from benchmarks.measure_retrieval_lifecycle import frozen_l0_tool, peak_working_set_bytes
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.intelligence import RepositoryIndexer, RepositorySearch, RepositorySnapshot
from patchloop.intelligence.cache import RepositorySearchSession
from patchloop.tools.base import ToolContext


def worker(
    root: Path, corpus: Path, queries: list[str], cache: Path, arm: str, revision: str
) -> dict:
    session = RepositorySearchSession()
    frozen = frozen_l0_tool(root, revision)[0] if arm == "L0" else None
    samples = []
    for number, query in enumerate(queries):
        started = perf_counter()
        if frozen is not None:
            context = ToolContext(corpus)
            output = context._run_policy_checked(frozen, frozen.input_model(query=query))
            metrics = context.diagnostics.get("repository_search", {})
        elif arm == "previous-production":
            # Reconstruct the pre-session lifecycle with the common v2 index:
            # JSON load + full validation + fresh searcher for every request.
            indexer = RepositoryIndexer(corpus)
            load_started = perf_counter()
            snapshot = RepositorySnapshot.load(cache) if cache.exists() else None
            load_ms = (perf_counter() - load_started) * 1000
            validate_started = perf_counter()
            if snapshot is not None and not indexer.is_current(snapshot):
                snapshot = None
            validate_ms = (perf_counter() - validate_started) * 1000
            built = snapshot is None
            build_started = perf_counter()
            if snapshot is None:
                snapshot = indexer.build()
            build_ms = (perf_counter() - build_started) * 1000 if built else 0
            save_started = perf_counter()
            if built:
                snapshot.save(cache)
            save_ms = (perf_counter() - save_started) * 1000 if built else 0
            init_started = perf_counter()
            searcher = RepositorySearch(corpus, snapshot)
            init_ms = (perf_counter() - init_started) * 1000
            query_started = perf_counter()
            hits = searcher.search(query)
            search_ms = (perf_counter() - query_started) * 1000
            output = json.dumps([hit.model_dump(mode="json") for hit in hits])
            metrics = {
                "json_load_ms": load_ms,
                "scan_validate_ms": validate_ms,
                "build_ms": build_ms,
                "save_ms": save_ms,
                "searcher_init_ms": init_ms,
                "search_ms": search_ms,
                "index_action": "built" if built else "reused",
            }
            # Match function-local lifetimes in the pre-session production tool.
            # Otherwise the preceding searcher survives while the next JSON loads,
            # artificially doubling the peak working set of this comparison arm.
            del hits, searcher, snapshot
        else:
            hits = session.search(corpus, cache, query)
            output = json.dumps([hit.model_dump(mode="json") for hit in hits])
            metrics = session.metrics
        samples.append(
            {
                "query_number": number + 1,
                "elapsed_ms": (perf_counter() - started) * 1000,
                "diagnostics": metrics,
                "output_bytes": len(output.encode()),
            }
        )
    return {
        "measurement_revision": "v2-object-lifetime",
        "samples": samples,
        "peak_working_set_bytes": peak_working_set_bytes(),
        "index_bytes": cache.stat().st_size if cache.exists() else None,
    }


def measure(root: Path, output: Path, rounds: int) -> None:
    output.mkdir(parents=True, exist_ok=False)
    manifest_path = root / "benchmarks/retrieval_experiment/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tasks = json.loads(
        (root / "benchmarks/retrieval_experiment/offline_tasks.json").read_text(encoding="utf-8")
    )
    rows = []
    config = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "rounds": rounds,
        "queries": 10,
        "cold": "application cold; OS cache not cleared",
        "previous_production": "reconstructed pre-session lifecycle, common v2 parser",
        "l0_tool_revision": manifest["code_revision"],
    }
    (output / "configuration.json").write_text(json.dumps(config, indent=2))
    for record in manifest["repositories"]:
        repo = record["repository_id"]
        corpus = root / ".patchloop/retrieval_experiment/corpora" / repo
        if repository_tree_sha256(corpus) != record["corpus_sha256"]:
            raise ValueError(f"corpus drift: {repo}")
        queries = [
            t["queries"][0]
            for t in tasks
            if t["repository_id"] == repo and t["split"] == "development"
        ][:10]
        for repetition in range(rounds):
            order = ["L0", "previous-production", "shared"]
            if repetition % 2:
                order.reverse()
            for arm in order:
                cache = output / "index" / f"{repo}-{repetition}-{arm}.json"
                args = [
                    sys.executable,
                    "-m",
                    "benchmarks.measure_retrieval_improvement",
                    "--worker",
                    "--root",
                    str(root),
                    "--corpus",
                    str(corpus),
                    "--cache",
                    str(cache),
                    "--arm",
                    arm,
                    "--queries",
                    json.dumps(queries),
                    "--revision",
                    manifest["code_revision"],
                ]
                completed = subprocess.run(
                    args, capture_output=True, text=True, check=True, encoding="utf-8"
                )
                row = {
                    "repository": repo,
                    "round": repetition + 1,
                    "arm": arm,
                    **json.loads(completed.stdout),
                }
                rows.append(row)
                with (output / "samples.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row) + "\n")
                print(f"{repo} round {repetition + 1} {arm} complete", flush=True)
                if arm == "shared":
                    # A second process loads the same persisted snapshot for its first query.
                    loaded = subprocess.run(
                        args, capture_output=True, text=True, check=True, encoding="utf-8"
                    )
                    row["new_process"] = json.loads(loaded.stdout)["samples"][0]
        if repository_tree_sha256(corpus) != record["corpus_sha256"]:
            raise ValueError(f"corpus changed: {repo}")
    summary = {}
    for repo in ("patchloop", "requests", "django"):
        summary[repo] = {}
        for arm in ("L0", "previous-production", "shared"):
            selected = [r for r in rows if r["repository"] == repo and r["arm"] == arm]
            summary[repo][arm] = {
                "cold_ms": [r["samples"][0]["elapsed_ms"] for r in selected],
                "warm_median_ms": statistics.median(
                    s["elapsed_ms"] for r in selected for s in r["samples"][1:]
                ),
                "peak_working_set_bytes": [r["peak_working_set_bytes"] for r in selected],
                "index_bytes": [r["index_bytes"] for r in selected],
                "new_process": [r["new_process"] for r in selected if "new_process" in r],
            }
    (output / "report.json").write_text(json.dumps(summary, indent=2))


def mutations(root: Path, output: Path, rounds: int) -> None:
    """Measure changed-worktree rebuilds on private copies, leaving frozen corpora untouched."""
    output.mkdir(parents=True, exist_ok=False)
    public = root / "benchmarks/retrieval_experiment"
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    tasks = json.loads((public / "offline_tasks.json").read_text(encoding="utf-8"))
    for record in manifest["repositories"]:
        repo = record["repository_id"]
        source = root / ".patchloop/retrieval_experiment/corpora" / repo
        copy = output / "mutable" / repo
        if repository_tree_sha256(source) != record["corpus_sha256"]:
            raise ValueError(f"source corpus drift: {repo}")
        shutil.copytree(source, copy, ignore=shutil.ignore_patterns(".patchloop", "__pycache__"))
        session = RepositorySearchSession()
        cache = output / "index" / f"{repo}.json"
        search = session.acquire(copy, cache)
        changed = copy / search.snapshot.files[0].path
        query = next(t["queries"][0] for t in tasks if t["repository_id"] == repo)
        # The session owns the sole snapshot/searcher reference during the measurement.
        del search
        for repetition in range(rounds):
            with changed.open("ab") as stream:
                stream.write(f"\n# lifecycle mutation {repetition}\n".encode())
            started = perf_counter()
            session.search(copy, cache, query)
            row = {
                "repository": repo,
                "round": repetition + 1,
                "elapsed_ms": (perf_counter() - started) * 1000,
                "diagnostics": session.metrics,
            }
            if row["diagnostics"]["index_action"] != "built":
                raise AssertionError("changed source must rebuild")
            with (output / "samples.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n")
            print(f"{repo} mutation {repetition + 1} complete", flush=True)
        session.invalidate()
        if repository_tree_sha256(source) != record["corpus_sha256"]:
            raise ValueError(f"original corpus changed: {repo}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--mutations", action="store_true")
    parser.add_argument("--corpus", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--arm")
    parser.add_argument("--queries")
    parser.add_argument("--revision")
    args = parser.parse_args()
    if args.worker:
        # The process inherits only its normal environment; no .env is opened.
        print(
            json.dumps(
                worker(
                    args.root,
                    args.corpus,
                    json.loads(args.queries),
                    args.cache,
                    args.arm,
                    args.revision,
                )
            )
        )
    elif args.mutations:
        mutations(args.root.resolve(), args.output.resolve(), args.rounds)
    else:
        measure(args.root.resolve(), args.output.resolve(), args.rounds)
