"""Measure static-corpus L0/L1 retrieval lifecycle without a model or credentials."""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import platform
import statistics
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from types import ModuleType

from pydantic import TypeAdapter

from paraloop.evaluation.manifest import repository_tree_sha256
from paraloop.evaluation.retrieval_experiment import INDEX_SCHEMA_VERSION, OfflineTask
from paraloop.evaluation.retrieval_lock import source_digest
from paraloop.tools.base import ToolContext
from paraloop.tools.intelligence import (
    ExperimentSearchCodeTool,
)


def frozen_l0_tool(root: Path, revision: str) -> tuple[object, str]:
    """Load SearchCodeTool and fingerprint the original blob, including pre-rename commits."""
    git = ["git", "-C", str(root)]
    paths = ["src/paraloop/tools/intelligence.py", "src/patchloop/tools/intelligence.py"]
    path = subprocess.check_output(
        [*git, "ls-tree", "-r", "--name-only", revision, "--", *paths], text=True
    ).strip()
    if path not in paths:
        raise ValueError("expected one search tool source in the frozen commit")
    source = subprocess.check_output([*git, "show", f"{revision}:{path}"])
    module = ModuleType("paraloop_retrieval_frozen_l0")
    # Historical tools import their dependencies from the currently installed runtime.
    executable = source.replace(b"from patchloop.", b"from paraloop.")
    exec(compile(executable, f"git:{revision}:{path}", "exec"), module.__dict__)
    return module.SearchCodeTool(), hashlib.sha256(source).hexdigest()


def peak_working_set_bytes() -> int | None:
    if os.name != "nt":
        return None
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"(Get-Process -Id {os.getpid()}).PeakWorkingSet64",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return int(result.stdout.strip()) if result.returncode == 0 else None
    except ValueError:
        return None


def measure(root: Path, *, rounds: int, queries_per_repo: int) -> Path:
    public = root / "benchmarks" / "retrieval_experiment"
    private = root / ".patchloop" / "retrieval_experiment"
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    frozen_source = source_digest(root)
    if manifest.get("source_sha256") != frozen_source:
        raise ValueError("experiment source changed after manifest lock")
    l0_tool, l0_source_sha256 = frozen_l0_tool(root, manifest["code_revision"])
    tasks = TypeAdapter(list[OfflineTask]).validate_json(
        (public / "offline_tasks.json").read_text(encoding="utf-8")
    )
    if rounds < 1 or queries_per_repo < 1:
        raise ValueError("rounds and queries_per_repo must be positive")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run = private / "runs" / f"lifecycle-{stamp}"
    run.mkdir(parents=True, exist_ok=False)
    samples = run / "samples.jsonl"
    process_load_samples = run / "process-load.jsonl"
    configuration = {
        "protocol": "patchloop.retrieval-lifecycle.v1",
        "created_at": datetime.now(UTC).isoformat(),
        "rounds": rounds,
        "queries_per_repo": queries_per_repo,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "l0_source_sha256": l0_source_sha256,
        "source_sha256": frozen_source,
        "note": "application cache cold; OS disk cache not controlled",
        "repositories": [
            {key: record[key] for key in ("repository_id", "revision", "corpus_sha256")}
            for record in manifest["repositories"]
        ],
    }
    (run / "configuration.json").write_text(
        json.dumps(configuration, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for record in manifest["repositories"]:
        repository_id = record["repository_id"]
        corpus = private / "corpora" / repository_id
        if repository_tree_sha256(corpus) != record["corpus_sha256"]:
            raise ValueError(f"corpus drift: {repository_id}")
        queries = [
            task.queries[0]
            for task in tasks
            if task.repository_id == repository_id and task.split == "development"
        ][:queries_per_repo]
        if len(queries) < queries_per_repo:
            raise ValueError(f"not enough development queries: {repository_id}")
        for repetition in range(rounds):
            tools = {
                "L0": l0_tool,
                "L1": ExperimentSearchCodeTool(
                    run / f"index-round-{repetition + 1}", record["corpus_sha256"]
                ),
            }
            order = ("L0", "L1") if repetition % 2 == 0 else ("L1", "L0")
            for query_number, query in enumerate(queries, 1):
                outputs = {}
                for arm in order:
                    context = ToolContext(corpus)
                    started = perf_counter()
                    output = context._run_policy_checked(
                        tools[arm], tools[arm].input_model(query=query, max_results=10)
                    )
                    elapsed = (perf_counter() - started) * 1000
                    outputs[arm] = json.loads(output)
                    row = {
                        "repository_id": repository_id,
                        "round": repetition + 1,
                        "query_number": query_number,
                        "arm": arm,
                        "elapsed_ms": elapsed,
                        "hit_count": len(outputs[arm]),
                        "diagnostics": context.diagnostics.get("repository_search"),
                    }
                    with samples.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                    print(
                        f"{repository_id} round {repetition + 1} query {query_number} "
                        f"{arm}: {elapsed:.1f} ms",
                        flush=True,
                    )
                if outputs["L0"] != outputs["L1"]:
                    raise ValueError(
                        f"ranking drift: {repository_id}/{repetition + 1}/{query_number}"
                    )
            del tools
            gc.collect()
            probe = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import json,sys; from pathlib import Path; "
                    "from time import perf_counter; "
                    "from paraloop.evaluation.retrieval_experiment import load_snapshot; "
                    "m={}; t=perf_counter(); "
                    "load_snapshot(Path(sys.argv[1]),sys.argv[2],Path(sys.argv[3]),m); "
                    "print(json.dumps({'elapsed_ms':(perf_counter()-t)*1000,'diagnostics':m}))",
                    str(corpus),
                    record["corpus_sha256"],
                    str(run / f"index-round-{repetition + 1}"),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            process_row = {
                "repository_id": repository_id,
                "round": repetition + 1,
                **json.loads(probe.stdout),
            }
            with process_load_samples.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(process_row, ensure_ascii=False) + "\n")
            print(
                f"{repository_id} round {repetition + 1} new-process load: "
                f"{process_row['elapsed_ms']:.1f} ms",
                flush=True,
            )
        if repository_tree_sha256(corpus) != record["corpus_sha256"]:
            raise ValueError(f"corpus changed during lifecycle run: {repository_id}")
    if source_digest(root) != frozen_source:
        raise ValueError("experiment source changed during lifecycle run")
    rows = [json.loads(line) for line in samples.read_text(encoding="utf-8").splitlines()]
    process_rows = [
        json.loads(line) for line in process_load_samples.read_text(encoding="utf-8").splitlines()
    ]
    summary = {}
    corpus_hashes = {
        record["repository_id"]: record["corpus_sha256"] for record in manifest["repositories"]
    }
    for repository_id in ("patchloop", "requests", "django"):
        summary[repository_id] = {}
        for arm in ("L0", "L1"):
            selected = [
                row for row in rows if row["repository_id"] == repository_id and row["arm"] == arm
            ]
            cold = [row["elapsed_ms"] for row in selected if row["query_number"] == 1]
            warm = [row["elapsed_ms"] for row in selected if row["query_number"] > 1]
            diagnostics = [row["diagnostics"] or {} for row in selected]
            summary[repository_id][arm] = {
                "sample_count": len(selected),
                "cold_build_samples_ms": cold,
                "warm_sample_count": len(warm),
                "warm_median_ms": statistics.median(warm) if warm else None,
                "warm_p95_ms": (sorted(warm)[int((len(warm) - 1) * 0.95)] if warm else None),
                "build_count": sum(row.get("index_action") == "built" for row in diagnostics),
                "warm_component_medians_ms": {
                    component: statistics.median(
                        [
                            row["diagnostics"][component]
                            for row in selected
                            if row["query_number"] > 1
                            and row["diagnostics"] is not None
                            and component in row["diagnostics"]
                        ]
                    )
                    if any(
                        row["query_number"] > 1
                        and row["diagnostics"] is not None
                        and component in row["diagnostics"]
                        for row in selected
                    )
                    else None
                    for component in ("load_and_validate_ms", "build_ms", "save_ms", "search_ms")
                },
            }
        summary[repository_id]["index_size_bytes_per_round"] = [
            (
                run
                / f"index-round-{number}"
                / f"{corpus_hashes[repository_id]}-v{INDEX_SCHEMA_VERSION}.json"
            )
            .stat()
            .st_size
            for number in range(1, rounds + 1)
        ]
        summary[repository_id]["new_process_load_samples_ms"] = [
            row["elapsed_ms"] for row in process_rows if row["repository_id"] == repository_id
        ]
    summary["batch_peak_working_set_bytes"] = peak_working_set_bytes()
    (run / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return run


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--queries-per-repo", type=int, default=10)
    args = parser.parse_args()
    print(
        measure(
            args.root.resolve(strict=True),
            rounds=args.rounds,
            queries_per_repo=args.queries_per_repo,
        )
    )


if __name__ == "__main__":
    main()
