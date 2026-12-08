"""Compare seven existing FakeProvider traces against a verified source archive.

This is an offline compatibility audit, not a golden-fixture regeneration command.
Each source tree is imported in a separate process; archived sources are read only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = (
    "ordinary",
    "layered_harness",
    "transaction_before",
    "transaction_after",
    "input_supersede",
    "approval_resume",
    "bounded_review",
)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", "utf-8")


def normalize_timeout(value):
    """Only remove the live countdown in provider.timeout_budget events."""
    if isinstance(value, list):
        return [normalize_timeout(item) for item in value]
    if isinstance(value, dict):
        result = {key: normalize_timeout(item) for key, item in value.items()}
        if result.get("type") == "provider.timeout_budget":
            data = result.get("data", {})
            if "task_remaining_seconds" in data:
                data["task_remaining_seconds"] = 0
        return result
    return value


def different_paths(left, right, path=""):
    if type(left) is not type(right):
        return [path]
    if isinstance(left, dict):
        paths = []
        for key in sorted(left.keys() | right.keys()):
            child = f"{path}/{key}"
            paths.extend(
                [child]
                if key not in left or key not in right
                else different_paths(left[key], right[key], child)
            )
        return paths
    if isinstance(left, list):
        if len(left) != len(right):
            return [path + "/length"]
        return [
            child
            for index, (a, b) in enumerate(zip(left, right, strict=True))
            for child in different_paths(a, b, f"{path}/{index}")
        ]
    return [] if left == right else [path]


def capture(source_root, output):
    sys.path[:0] = [str(source_root / "src"), str(ROOT)]
    import pytest

    import paraloop
    from paraloop.runtime import AgentRuntime
    from tests.integration.test_runtime_equivalence import capture_runtime_trace
    from tests.support.runtime_boundary_scenarios import (
        boundary_trace,
        freeze_boundary_environment,
    )
    from tests.support.runtime_equivalence import freeze_runtime_sources

    assert Path(paraloop.__file__).resolve().is_relative_to(source_root)
    for scenario in SCENARIOS:
        with (
            tempfile.TemporaryDirectory(dir=output) as directory,
            pytest.MonkeyPatch.context() as mp,
        ):
            root = Path(directory)
            if scenario in {"ordinary", "layered_harness"}:
                observed = capture_runtime_trace(root, mp, scenario)
            else:
                freeze_runtime_sources(mp)
                freeze_boundary_environment(mp)
                mp.chdir(root)
                observed = boundary_trace(AgentRuntime, root, scenario)
                expected_writes = 0 if scenario in {"input_supersede", "bounded_review"} else 1
                assert (
                    sum(
                        row["kind"] == "external_action_completed"
                        for row in observed["boundary"]["audit"]
                    )
                    == expected_writes
                )
            fixture = ROOT / f"tests/fixtures/runtime_equivalence/{scenario}.json"
            expected = json.loads(fixture.read_text("utf-8"))
            # As in test_frozen_boundary_trace, an interrupted write now gets an
            # uncertain receipt and the model finishes without repeating the write.
            if scenario == "transaction_before":
                assert observed["task"]["status"] == "completed"
                assert observed["task"]["result"] == "Finished."
                (receipt,) = observed["results"]
                assert not receipt["success"]
                assert receipt["recovery_source"] == "interrupted_unknown"
            else:
                assert observed["task"]["status"] == expected["task"]["status"]
            write_json(output / f"{scenario}.raw.json", observed)
            write_json(output / f"{scenario}.json", normalize_timeout(observed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline", type=Path, help="Archive containing source/ and source-manifest.json"
    )
    parser.add_argument("--output", type=Path, required=True, help="New audit directory")
    parser.add_argument("--capture-source", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    output = args.output.resolve()
    if args.capture_source is not None:
        capture(args.capture_source.resolve(), output)
        return 0
    if args.baseline is None:
        parser.error("--baseline is required")
    baseline = args.baseline.resolve()
    manifest_path = baseline / "source-manifest.json"
    manifest = json.loads(manifest_path.read_text("utf-8"))
    package = "paraloop" if (baseline / "source/src/paraloop").is_dir() else "patchloop"
    baseline_files = {
        name: digest
        for name, digest in manifest["files"].items()
        if name.startswith(f"src/{package}/")
    }
    actual_names = {
        path.relative_to(baseline / "source").as_posix()
        for path in (baseline / "source/src" / package).rglob("*.py")
    }
    if not baseline_files or actual_names != set(baseline_files):
        raise ValueError("baseline source inventory does not match its manifest")
    for name, expected in baseline_files.items():
        if sha256(baseline / "source" / name) != expected:
            raise ValueError(f"archived source hash mismatch: {name}")
    current_files = {
        path.relative_to(ROOT).as_posix(): sha256(path)
        for path in sorted((ROOT / "src/paraloop").rglob("*.py"))
    }
    harness_paths = [
        Path(__file__).resolve(),
        ROOT / "tests/integration/test_runtime_equivalence.py",
        ROOT / "tests/integration/test_layered_harness_runtime.py",
        *sorted((ROOT / "tests").glob("__init__.py")),
        *sorted((ROOT / "tests/integration").glob("__init__.py")),
        *sorted((ROOT / "tests/support").glob("*.py")),
        *sorted((ROOT / "tests/fixtures/runtime_equivalence").glob("*.json")),
        ROOT / "pyproject.toml",
        ROOT / "uv.lock",
    ]
    output.mkdir(parents=True, exist_ok=False)
    source_manifest = {
        "baseline_archive": os.path.relpath(baseline, ROOT).replace("\\", "/"),
        "baseline_manifest_sha256": sha256(manifest_path),
        "baseline_files": baseline_files,
        "current_files": current_files,
        "harness_files": {
            path.relative_to(ROOT).as_posix(): sha256(path) for path in harness_paths
        },
        "python": sys.version,
        "normalization": [
            "tests.support.runtime_equivalence.trace: elapsed measurements and temporary root",
            "provider.timeout_budget.data.task_remaining_seconds only",
        ],
    }
    write_json(output / "source-manifest.json", source_manifest)
    snapshot = output / "current-source"
    for name in current_files.keys() | source_manifest["harness_files"].keys():
        destination = snapshot / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / name).read_bytes())
    for label, source in (("baseline", baseline / "source"), ("current", snapshot)):
        destination = output / label
        destination.mkdir()
        driver = Path(__file__).resolve()
        if label == "baseline" and package == "patchloop":
            # Adapt only the test harness imports. Never rewrite the verified source archive.
            legacy = output / "legacy-harness"
            for path in harness_paths:
                target = legacy / path.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                data = path.read_bytes()
                if path.suffix == ".py":
                    data = data.replace(b"paraloop.", b"patchloop.")
                    data = data.replace(b"import paraloop", b"import patchloop")
                target.write_bytes(data)
            driver = legacy / driver.relative_to(ROOT)
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(driver),
                "--capture-source",
                str(source),
                "--output",
                str(destination),
            ],
            check=True,
            cwd=ROOT,
        )
    if any(sha256(ROOT / name) != digest for name, digest in current_files.items()):
        raise ValueError("current production source changed during capture")
    summary = {}
    for scenario in SCENARIOS:
        traces = {
            label: json.loads((output / label / f"{scenario}.json").read_text("utf-8"))
            for label in ("baseline", "current")
        }
        golden = ROOT / f"tests/fixtures/runtime_equivalence/{scenario}.json"
        old = normalize_timeout(json.loads(golden.read_text("utf-8")))
        summary[scenario] = {
            "equal": traces["baseline"] == traces["current"],
            "differences": different_paths(traces["baseline"], traces["current"]),
            "golden_sha256": sha256(golden),
            "baseline_golden_differences": different_paths(old, traces["baseline"]),
            "current_golden_differences": different_paths(old, traces["current"]),
            "trace_sha256": {
                label: sha256(output / label / f"{scenario}.json") for label in traces
            },
        }
    passed = all(row["equal"] for row in summary.values())
    write_json(output / "summary.json", {"passed": passed, "scenarios": summary})
    print(
        json.dumps(
            {
                "passed": passed,
                "equal_scenarios": sum(r["equal"] for r in summary.values()),
                "output": str(output),
            }
        )
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
