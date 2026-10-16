"""Index existing offline execution evidence and fingerprint the delivered implementation."""

from __future__ import annotations

import argparse
from pathlib import Path

from benchmarks.framework_execution import FrameworkManifest
from benchmarks.post_stability_common import digest, read, ref
from patchloop.context.reduction import FRAMEWORK_PREFLIGHT_VERSION, REDUCTION_VERSION
from patchloop.evaluation.swebench import write_json

CODE = (
    "src/patchloop/context/reduction.py",
    "src/patchloop/runtime.py",
    "src/patchloop/evaluation/retrieval_agent.py",
    "benchmarks/framework_execution.py",
    "benchmarks/tiered_compaction_experiment.py",
    "benchmarks/window_v2_experiment.py",
    "benchmarks/run_post_stability_diagnostics.py",
    "benchmarks/compaction_statistics.py",
    "tests/integration/test_framework_execution.py",
    "tests/integration/test_fragment_compaction_runtime.py",
    "tests/support/fragment_fixtures.py",
    "tests/unit/test_context_reduction.py",
    "tests/unit/test_compaction_fidelity_experiment.py",
    "tests/unit/test_compaction_statistics.py",
)


def collect(root: Path, output: Path, inputs: list[Path]):
    root, output = root.resolve(), output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    runs = []
    for base in inputs:
        base = base.resolve(strict=True)
        for summary_path in sorted(base.glob("*/results/summary.json")):
            if summary_path.parent.parent.name.endswith("current"):
                continue
            summary = read(summary_path)
            directory = summary_path.parent
            artifacts = [ref(root, directory / "run.json"), ref(root, summary_path)]
            artifacts.extend(
                ref(root, path)
                for path in sorted(directory.rglob("*.json"))
                if path not in {summary_path, directory / "run.json"}
            )
            artifacts.extend(ref(root, path) for path in sorted(directory.rglob("*.jsonl")))
            runs.append(
                {
                    "phase": base.name,
                    "case": summary_path.parent.parent.name,
                    "mode": summary["mode"],
                    "results": summary["results"],
                    "stop_reason": summary.get("stop_reason"),
                    "artifacts": artifacts,
                }
            )
    assert runs and any(run["mode"] == "task_continuation" for run in runs)
    code = [ref(root, root / path) for path in CODE]
    code.extend(
        ref(root, path) for path in sorted((root / "src/patchloop/persistence").glob("*.py"))
    )
    manifest = {
        "schema_version": "framework-execution-proof.v1",
        "provider": "FakeProvider",
        "real_provider_calls": 0,
        "semantic_review": "pending",
        "reduction_version": REDUCTION_VERSION,
        "preflight_version": FRAMEWORK_PREFLIGHT_VERSION,
        "runs": runs,
        "delivery_code": code,
        "delivery_code_sha256": digest(code),
        "scope": (
            "References preserve original test artifacts. Code hashes identify delivery state; "
            "tests ran incrementally with targeted checks after subsequent changes. "
            "Expected rejection cases are retained, not relabeled as successes."
        ),
    }
    write_json(output / "manifest.json", manifest)
    write_json(output / "framework-manifest.schema.json", FrameworkManifest.model_json_schema())
    return {"runs": len(runs), "output": str(output), "delivery_code_sha256": digest(code)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--input", type=Path, action="append", required=True)
    args = parser.parse_args()
    print(collect(args.root, args.output, args.input))
