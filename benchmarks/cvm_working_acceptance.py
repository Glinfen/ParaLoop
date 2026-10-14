"""Versioned complete-task acceptance using the existing production framework runner."""
from __future__ import annotations

import argparse
from decimal import Decimal
from pathlib import Path

from benchmarks import cvm_framework_experiment as controller
from benchmarks.framework_execution import verify
from benchmarks.post_stability_common import digest, read, ref
from benchmarks.tiered_compaction_experiment import prepare_framework
from patchloop.evaluation.swebench import write_json
from patchloop.providers.contracts import ProviderBinding

DIRECTORY = Path(".patchloop/cvm-working-20261011")
BASELINE = Path(".patchloop/cvm-framework-20261011")
CONFIGURATION = "structured_v1-below_recovery-practical_observations"


def prepare(root: Path, phase: str, acceptance: bool, *, calibration: bool = False):
    if acceptance and calibration:
        raise ValueError("calibration and acceptance are separate stages")
    if not phase or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in phase):
        raise ValueError("phase must be a lowercase alphanumeric identifier")
    out = root / DIRECTORY
    out.mkdir(parents=True, exist_ok=True)
    plan_path = out / f"{phase}-plan.json"
    if plan_path.exists():
        raise ValueError("phase is already frozen; use its existing plan to resume")
    settled = []
    cost = Decimal(0)
    for directory in (root / BASELINE / "results", out / "results"):
        for cell in sorted(directory.glob("*")):
            if not cell.is_dir():
                continue
            summary = read(cell / "summary.json")  # Missing terminal is a blocker.
            if summary["stop_reason"] or len(summary["results"]) != 1:
                raise ValueError("prior phase not settled")
            result = summary["results"][0]
            if not result["usage_known"] or result["cost_cny"] is None:
                raise ValueError("prior fee is unknown; do not start new identities")
            cost += Decimal(result["cost_cny"])
            settled.append(ref(root, cell / "summary.json"))
    if len(settled) < 46:
        raise ValueError("previous 46-cell evidence is required")
    baselines = (
        ("r03-agent-p01", "r04-agent-p02", "r09-agent-p01", "r10-agent-p02")
        if acceptance else ("r03-agent-p01", "r04-agent-p02")
    )
    repeats = 2 if acceptance or calibration else 1
    schedule = [(baseline, repeat, CONFIGURATION, "managed")
                for baseline in baselines for repeat in range(repeats)]
    if calibration:
        schedule = []
        for repeat in range(2):
            for index, baseline in enumerate(baselines):
                arms = ["managed", "raw"] if (repeat + index) % 2 == 0 else ["raw", "managed"]
                for arm in arms:
                    configuration = (CONFIGURATION if arm == "managed" else
                                     "structured_v1-below_recovery-practical_uncompressed")
                    schedule.append((baseline, repeat, configuration, arm))
    cap = Decimal(2 if calibration else 5)
    allocation = cap * len(schedule)
    reserve = Decimal(40 if calibration else 0)
    if cost + allocation + reserve > 100:
        raise ValueError("settled fees plus stage and reserved acceptance exceed authorization")
    cells = []
    for baseline, repeat, configuration, arm in schedule:
        manifest = read(root / BASELINE / "protocol" / baseline / "manifest.json")
        trial = manifest["trials"][0]
        name = f"{phase}-{baseline}-{repeat}" + (f"-{arm}" if calibration else "")
        directory = out / "protocol" / name
        directory.mkdir(parents=True)
        binding = ProviderBinding.model_validate(manifest["binding"])
        source = read(root / trial["source"]["path"])
        lock = prepare_framework(source, binding, root, configuration=configuration)
        write_json(directory / "preflight.json", lock)
        trial.update(
            name=name, repeat=repeat, configuration=configuration, cap_cny=str(cap),
            preflight_lock=ref(root, directory / "preflight.json"),
            preflight_lock_sha256=lock["lock_sha256"],
        )
        if calibration:
            trial["capture_context"] = True
            trial["purpose"] = "uncompressed_control" if arm == "raw" else "reduction_comparison"
        manifest.update(
            run_id=f"cvm-working-20261011-{name}", run_order=[name], total_cap_cny=str(cap),
            results_directory=(DIRECTORY / "results" / name).as_posix(),
            authorization_basis="User authorized fixes and experiments until complete-task "
            "acceptance. Preserve all prior settled costs; cumulative ceiling 100 CNY.",
        )
        authorization = {
            "authorization": "approved", "revision": manifest["revision"],
            "run_id": manifest["run_id"], "manifest_sha256": digest(manifest),
            "authorization_basis": manifest["authorization_basis"],
            "total_cap_cny": str(cap), "max_output_tokens": manifest["max_output_tokens"],
            "binding_fingerprint": binding.fingerprint,
        }
        verify(root, manifest, authorization)
        write_json(directory / "manifest.json", manifest)
        write_json(directory / "authorization.json", authorization)
        cells.append({"name": name, "baseline": baseline,
                      "manifest": ref(root, directory / "manifest.json"),
                      "authorization": ref(root, directory / "authorization.json")})
        print(f"prepared {name}", flush=True)
    write_json(plan_path, {
        "allocation_cny": str(allocation), "settled_cost_cny": str(cost),
        "settled_results": settled, "cells": cells,
        "acceptance": acceptance, "configuration": CONFIGURATION,
        **({"calibration": True, "reserved_acceptance_cny": str(reserve),
            "calibration_scope": "end_to_end; capacity_limited is not model failure"}
           if calibration else {}),
    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "report"))
    parser.add_argument("--phase", default="w1")
    parser.add_argument("--acceptance", action="store_true")
    parser.add_argument("--calibration", action="store_true")
    args = parser.parse_args()
    root = Path.cwd()
    if args.action == "prepare":
        prepare(root, args.phase, args.acceptance, calibration=args.calibration)
    elif args.action == "run":
        controller.execute(root, root / DIRECTORY / f"{args.phase}-plan.json", limit=None)
    else:
        controller.DIRECTORY = DIRECTORY
        controller.summarize(root)
