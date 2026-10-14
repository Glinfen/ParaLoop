"""Paired P3-06 diagnostics, delegating execution and grading to run_swebench."""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path

import run_swebench as runner

from patchloop.evaluation.swebench import SuiteLock, sha256_file, write_json


def schedule(
    instance_ids: list[str], repeats: int = 2, retain_ab_pairs: list[tuple[str, int]] | None = None
) -> list[dict]:
    retained = retain_ab_pairs or []
    if repeats < 1 or any(i not in instance_ids or r < 1 for i, r in retained):
        raise ValueError("repeats must be positive and retained pairs must belong to the suite")
    cells = []
    # Finish one module comparison before moving to the next. Reuse exactly the same A.
    for repeat in range(1, repeats + 1):
        for index, instance in enumerate(instance_ids):
            for arm in "AB" if (index + repeat) % 2 else "BA":
                cells.append({"instance_id": instance, "repeat": repeat, "arm": arm})
    for instance, repeat in sorted(set(retained), key=lambda p: (p[1], instance_ids.index(p[0]))):
        if repeat <= repeats:
            continue
        index = instance_ids.index(instance)
        for arm in "AB" if (index + repeat) % 2 else "BA":
            cells.append({"instance_id": instance, "repeat": repeat, "arm": arm})
    for repeat in range(1, repeats + 1):
        for instance in instance_ids:
            cells.append({"instance_id": instance, "repeat": repeat, "arm": "C"})
    return cells


def arm_options(arm: str, mid: int) -> list[str]:
    common = ["--append-only-optimization", "harness_v1", "--tool-contract-version", "recovery_v1"]
    if arm == "B":
        return [*common, "--harness-summary-mid-units", str(mid)]
    if arm == "C":
        return [*common, "--python-navigation", "jedi_v1"]
    if arm != "A":
        raise ValueError("unknown arm")
    return common


def summarize(root: Path, cells: list[dict]) -> dict:
    rows = []
    for cell in cells:
        label = f"{cell['instance_id']}-r{cell['repeat']}-{cell['arm']}"
        path = root / "runs" / label / "results.json"
        if not path.exists():
            rows.append({**cell, "outcome": "not_run", "complete": False})
            continue
        result = json.loads(path.read_text())
        item = result["results"][0]
        rows.append(
            {
                **cell,
                "outcome": item["outcome"],
                "complete": result.get("complete", False),
                "seconds": item.get("seconds"),
                "metrics": item.get("metrics"),
                "components": item.get("components"),
                "path": str(path),
            }
        )
    arms = {}
    for arm in "ABC":
        selected = [r for r in rows if r["arm"] == arm]
        inputs = [r["metrics"]["input_tokens"] for r in selected if r.get("metrics")]
        arms[arm] = {
            "expected": len(selected),
            "complete": sum(r["complete"] for r in selected),
            "resolved": sum(r["outcome"] == "resolved" for r in selected),
            "total_input_tokens_observed": sum(inputs),
            "median_input_tokens_observed": statistics.median(inputs) if inputs else None,
        }
    return {
        "expected": len(cells),
        "complete": all(r["complete"] for r in rows),
        "arms": arms,
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--provider", default="local-openai")
    parser.add_argument("--model", required=True)
    parser.add_argument("--provider-config", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--harness-python", type=Path, required=True)
    parser.add_argument("--grading-proxy")
    parser.add_argument("--image-registry")
    parser.add_argument("--public-checks", type=Path)
    parser.add_argument("--mid-units", type=int, default=1024)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--retain-ab-pair", nargs=2, action="append", default=[],
                        metavar=("INSTANCE_ID", "REPEAT"))
    parser.add_argument("--execute-real", action="store_true")
    parser.add_argument("--no-cost-limit", action="store_true", required=True)
    args = parser.parse_args()
    runner.TaskExecutionConfig(
        append_only_optimization="harness_v1", harness_summary_mid_units=args.mid_units
    )
    lock = SuiteLock.model_validate_json(runner.LOCK_PATH.read_text())
    cells = schedule(
        [i.instance_id for i in lock.selected("diagnostic")],
        args.repeats,
        [(instance, int(repeat)) for instance, repeat in args.retain_ab_pair],
    )
    common = [
        "--work-root",
        str(args.work_root),
        "--stage",
        "diagnostic",
        "--provider",
        args.provider,
        "--model",
        args.model,
        "--provider-config",
        str(args.provider_config),
        "--env-file",
        str(args.env_file),
        "--harness-python",
        str(args.harness_python),
        "--no-cost-limit",
        "--keep-images",
        "--max-steps",
        "60",
        "--max-seconds",
        "1200",
        "--input-tokens",
        "1500000",
        "--output-tokens",
        "100000",
        "--context-tokens",
        "24000",
    ]
    if args.grading_proxy:
        common += ["--grading-proxy", args.grading_proxy]
    if args.image_registry:
        common += ["--image-registry", args.image_registry]
    if args.public_checks:
        common += ["--public-checks", str(args.public_checks)]
    protocol = {
        "version": "p306-components-v1",
        "source_sha256": runner.source_digest(),
        "driver_sha256": sha256_file(Path(__file__)),
        "provider_config_sha256": sha256_file(args.provider_config),
        "public_checks_sha256": sha256_file(args.public_checks) if args.public_checks else None,
        "common_argv": common,
        "mid_units": args.mid_units,
        "cells": cells,
        "arms": {a: arm_options(a, args.mid_units) for a in "ABC"},
        "primary": "official resolved; all attempts retained, no best-of",
    }
    if not args.execute_real:
        print(json.dumps(protocol, indent=2))
        return 0
    protocol["provider_binding"] = (
        runner.ProfileResolver()
        .resolve(args.provider, args.model, args.provider_config, args.env_file)
        .model_dump(mode="json")
    )
    path = args.work_root / "component-protocol.json"
    if path.exists():
        if json.loads(path.read_text()) != protocol:
            raise ValueError("frozen protocol changed; use a new experiment root")
    else:
        write_json(path, protocol)
    for cell in cells:
        if (
            runner.source_digest() != protocol["source_sha256"]
            or sha256_file(Path(__file__)) != protocol["driver_sha256"]
            or sha256_file(args.provider_config) != protocol["provider_config_sha256"]
            or runner.ProfileResolver()
            .resolve(args.provider, args.model, args.provider_config, args.env_file)
            .model_dump(mode="json")
            != protocol["provider_binding"]
        ):
            raise ValueError("frozen source or provider changed during experiment")
        label = f"{cell['instance_id']}-r{cell['repeat']}-{cell['arm']}"
        run_dir = args.work_root / "runs" / label
        if run_dir.exists():
            results = run_dir / "results.json"
            if not results.exists() or not json.loads(results.read_text()).get("complete"):
                raise ValueError(
                    f"incomplete cell requires investigation, not silent retry: {label}"
                )
            continue
        write_json(args.work_root / "component-progress.json", {"status": "running", **cell})
        log = args.work_root / "logs" / f"{label}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        argv = [
            sys.executable,
            str(Path(runner.__file__)),
            "run",
            "--execute-real",
            *common,
            "--instance-id",
            cell["instance_id"],
            "--run-label",
            label,
            *arm_options(cell["arm"], args.mid_units),
        ]
        with log.open("w", encoding="utf-8") as stream:
            result = subprocess.run(argv, stdout=stream, stderr=subprocess.STDOUT, check=False)
        write_json(args.work_root / "component-summary.json", summarize(args.work_root, cells))
        if result.returncode:
            write_json(
                args.work_root / "component-progress.json",
                {"status": "blocked", **cell, "returncode": result.returncode},
            )
            return result.returncode
    write_json(
        args.work_root / "component-progress.json", {"status": "complete", "cells": len(cells)}
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
