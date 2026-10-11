"""Prepare and execute the 2026-10-11 CVM comparison using existing locked trials.

No alternate Agent loop: every cell goes through framework_execution.run. Each
cell has a disjoint hard budget; their sum is checked before any paid execution.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from benchmarks.framework_execution import REVISION, run, verify
from benchmarks.post_stability_common import digest, read, ref
from benchmarks.tiered_compaction_experiment import framework_configurations, prepare_framework
from patchloop.evaluation.swebench import write_json
from patchloop.providers.contracts import ProviderBinding

DIRECTORY = Path(".patchloop/cvm-framework-20261011")
AUTHORIZATION = (
    "User authorized experiments on ubuntu@175.178.167.134, fixes and initial engineering "
    "decisions; conservative initial diagnostic allocation 56 CNY, entire experiment "
    "allocation at most 100 CNY, including separately recorded follow-up runs."
)


def prepare(root: Path):
    from patchloop.evaluation.retrieval_cny import CNY_RATES

    out = root / DIRECTORY
    out.mkdir(parents=True, exist_ok=True)
    plan_path = out / "diagnostic-plan.json"
    if plan_path.exists():
        raise ValueError("plan already exists; do not overwrite frozen evidence")
    previous = root / ".patchloop/context-budget-window-v2"
    binding_data = read(previous / "protocol-lock.json")["binding"]
    binding_data["transport"].update(idle_timeout_seconds=300, total_timeout_seconds=600)
    binding_data["fingerprint"] = ""
    binding = ProviderBinding.model_validate(binding_data)
    write_json(out / "binding.json", binding.model_dump(mode="json"))
    sources = {}
    for number in (1, 2):
        original = previous / f"E2/source-{number:02}/source-projection.json"
        source = read(original)
        source["task"]["budget"]["max_seconds"] = 3000
        path = out / f"source-{number:02}.json"
        write_json(path, source)
        sources[number] = (source, path)
    # First establish all six pruning/generation combinations, then continuation gates.
    configurations = sorted(
        framework_configurations(),
        key=lambda key: ("always_summarize" not in key, key),
    )
    cells = []
    for index, configuration in enumerate(configurations):
        for number in (1, 2) if index % 2 == 0 else (2, 1):
            source, path = sources[number]
            name = f"d{len(cells) + 1:02}-s{number}"
            directory = out / "protocol" / name
            directory.mkdir(parents=True)
            lock = prepare_framework(source, binding, root, configuration=configuration)
            lock_path = directory / "preflight.json"
            write_json(lock_path, lock)
            manifest = {
                "revision": REVISION,
                "run_id": f"cvm-framework-20261011-{name}",
                "mode": "frozen_source_diagnostic",
                "binding": binding.model_dump(mode="json"),
                "trials": [
                    {
                        "name": name,
                        "repeat": 0,
                        "configuration": configuration,
                        "purpose": "none_baseline"
                        if configuration.startswith("none-")
                        else "reduction_comparison",
                        "source": ref(root, path),
                        "preflight_lock": ref(root, lock_path),
                        "preflight_lock_sha256": lock["lock_sha256"],
                        "budget": source["task"]["budget"],
                        "cap_cny": "2",
                    }
                ],
                "run_order": [name],
                "total_cap_cny": "2",
                "max_output_tokens": 262144,
                "rates_per_million": CNY_RATES,
                "peak_upper_bound": True,
                "input_ceiling": 128000,
                "authorization_basis": AUTHORIZATION,
                "results_directory": (DIRECTORY / "results" / name).as_posix(),
            }
            authorization = {
                "authorization": "approved",
                "revision": REVISION,
                "run_id": manifest["run_id"],
                "manifest_sha256": digest(manifest),
                "authorization_basis": AUTHORIZATION,
                "total_cap_cny": "2",
                "max_output_tokens": 262144,
                "binding_fingerprint": binding.fingerprint,
            }
            verify(root, manifest, authorization)
            write_json(directory / "manifest.json", manifest)
            write_json(directory / "authorization.json", authorization)
            cells.append(
                {
                    "name": name,
                    "manifest": ref(root, directory / "manifest.json"),
                    "authorization": ref(root, directory / "authorization.json"),
                }
            )
            print(f"prepared {name} {configuration}", flush=True)
    write_json(plan_path, {"allocation_cny": "56", "cells": cells})


def execute(root: Path, plan: Path, *, limit: int | None):
    from decimal import Decimal

    from benchmarks.post_stability_common import verified_ref
    from patchloop.evaluation.locking import exclusive_process_lock

    protocol = read(plan)
    cells = []
    total = Decimal(0)
    for cell in protocol["cells"]:
        manifest = read(verified_ref(root, cell["manifest"]))
        authorization = read(verified_ref(root, cell["authorization"]))
        total += Decimal(manifest["total_cap_cny"])
        cells.append((cell, manifest, authorization))
    settled = Decimal(0)
    for reference in protocol.get("settled_results", []):
        previous = read(verified_ref(root, reference))
        if previous["stop_reason"] or not previous["results"]:
            raise ValueError("previous phase has unsettled results")
        for result in previous["results"]:
            if not result["usage_known"] or result["cost_cny"] is None:
                raise ValueError("previous phase has unknown usage")
            settled += Decimal(result["cost_cny"])
    if settled != Decimal(protocol.get("settled_cost_cny", "0")) or settled + total > 100:
        raise ValueError("settled fees plus new allocation exceed total authorization")
    if total > Decimal(protocol["allocation_cny"]) or total > 100:
        raise ValueError("cell caps exceed frozen allocation")
    with exclusive_process_lock(plan.with_suffix(".guard"), legacy_path=plan.with_suffix(".lock")):
        for cell, manifest, authorization in cells[:limit]:
            result_dir = root / manifest["results_directory"]
            print(f"starting {cell['name']}", flush=True)
            result = run(root, manifest, authorization, resume=result_dir.exists())
            print(
                {
                    "cell": cell["name"],
                    "results": result["results"],
                    "stop_reason": result["stop_reason"],
                },
                flush=True,
            )
            # Known model/validation failures are observations. Unknown charges and
            # resumable leases stop the controller; never retry a sent unknown request.
            if (
                result["stop_reason"]
                or not result["results"]
                or any(not row["usage_known"] for row in result["results"])
            ):
                raise RuntimeError("controller stopped for budget/lease/unknown-usage audit")


def prepare_runtime(root: Path):
    from benchmarks.framework_execution import runtime_tool_schemas
    from patchloop.evaluation.manifest import repository_tree_sha256
    from patchloop.evaluation.retrieval_cny import CNY_RATES

    out = root / DIRECTORY
    plan_path = out / "runtime-plan.json"
    if plan_path.exists():
        raise ValueError("runtime plan already exists")
    binding = ProviderBinding.model_validate(read(out / "binding.json"))
    corpus = root / ".patchloop/retrieval_experiment/corpora/patchloop"
    corpus_hash = repository_tree_sha256(corpus)
    schemas = runtime_tool_schemas(corpus, "B", corpus_hash)
    tasks = read(root / "benchmarks/retrieval_experiment/agent_tasks.json")[:2]
    cells = []
    for context in (32000, 16000):
        source = read(out / "source-01.json")
        source["task"]["budget"].update(max_context_tokens=context)
        source_path = out / f"runtime-preflight-source-{context}.json"
        write_json(source_path, source)
        for gate in ("below_trigger", "below_recovery", "always_summarize"):
            configuration = f"structured_v1-{gate}-direct"
            lock = prepare_framework(source, binding, root, configuration=configuration)
            lock_path = out / f"runtime-preflight-{context}-{gate}.json"
            write_json(lock_path, lock)
            for task in tasks:
                name = f"r{len(cells) + 1:02}-{task['id']}"
                directory = out / "protocol" / name
                directory.mkdir(parents=True)
                budget = {
                    **source["task"]["budget"],
                    "max_steps": 32,
                    "max_logical_tool_calls": 80,
                    "max_seconds": 3600,
                    "max_input_tokens": 2000000,
                    "max_output_tokens": 524288,
                }
                manifest = {
                    "revision": REVISION,
                    "run_id": f"cvm-framework-20261011-{name}",
                    "mode": "task_continuation",
                    "binding": binding.model_dump(mode="json"),
                    "trials": [
                        {
                            "name": name,
                            "repeat": 0,
                            "configuration": configuration,
                            "purpose": "reduction_comparison",
                            "source": ref(root, source_path),
                            "preflight_lock": ref(root, lock_path),
                            "preflight_lock_sha256": lock["lock_sha256"],
                            "budget": budget,
                            "cap_cny": "3",
                            "task": {
                                "corpus_path": corpus.relative_to(root).as_posix(),
                                "corpus_sha256": corpus_hash,
                                "prompt": task["prompt"],
                                "arm": "B",
                                "tool_schemas": [
                                    schema.model_dump(mode="json") for schema in schemas
                                ],
                            },
                        }
                    ],
                    "run_order": [name],
                    "total_cap_cny": "3",
                    "max_output_tokens": 524288,
                    "rates_per_million": CNY_RATES,
                    "peak_upper_bound": True,
                    "input_ceiling": 128000,
                    "authorization_basis": AUTHORIZATION,
                    "results_directory": (DIRECTORY / "results" / name).as_posix(),
                }
                authorization = {
                    "authorization": "approved",
                    "revision": REVISION,
                    "run_id": manifest["run_id"],
                    "manifest_sha256": digest(manifest),
                    "authorization_basis": AUTHORIZATION,
                    "total_cap_cny": "3",
                    "max_output_tokens": 524288,
                    "binding_fingerprint": binding.fingerprint,
                }
                verify(root, manifest, authorization)
                write_json(directory / "manifest.json", manifest)
                write_json(directory / "authorization.json", authorization)
                cells.append(
                    {
                        "name": name,
                        "manifest": ref(root, directory / "manifest.json"),
                        "authorization": ref(root, directory / "authorization.json"),
                    }
                )
                print(f"prepared {name} C={context} {configuration}", flush=True)
    write_json(plan_path, {"allocation_cny": "36", "cells": cells})


def prepare_repair(root: Path, *, provenance: bool = False):
    from decimal import Decimal

    from patchloop.context.fragments import SUMMARY_RENDER_VERSION

    expected = "shared_provenance_v3" if provenance else "sparse_metadata_v2"
    if expected != SUMMARY_RENDER_VERSION:
        raise ValueError("repair renderer is not deployed")
    out = root / DIRECTORY
    plan_path = out / ("provenance-plan.json" if provenance else "repair-plan.json")
    if plan_path.exists():
        raise ValueError("repair plan already exists")
    cells = []
    baselines = (
        ("x03-r03-agent-p01", "x04-r04-agent-p02") if provenance
        else ("d09-s1", "d12-s1", "r03-agent-p01", "r04-agent-p02")
    )
    settled_results = []
    settled_cost = Decimal(0)
    if provenance:
        summaries = sorted((out / "results").glob("*/summary.json"))
        if len(summaries) != 44:
            raise ValueError("all 44 prior cells must be terminal before releasing unused caps")
        for path in summaries:
            previous = read(path)
            if previous["stop_reason"] or len(previous["results"]) != 1:
                raise ValueError("previous phase is not settled")
            result = previous["results"][0]
            if not result["usage_known"] or result["cost_cny"] is None:
                raise ValueError("cannot release allocation with unknown fees")
            settled_cost += Decimal(result["cost_cny"])
            settled_results.append(ref(root, path))
        if settled_cost + 4 > 100:
            raise ValueError("supplemental phase exceeds remaining authorization")
    for index, baseline in enumerate(baselines, 1):
        manifest = read(out / "protocol" / baseline / "manifest.json")
        binding = ProviderBinding.model_validate(manifest["binding"])
        trial = manifest["trials"][0]
        source = read(root / trial["source"]["path"])
        lock = prepare_framework(source, binding, root, configuration=trial["configuration"])
        name = f"y{index:02}-{baseline}" if provenance else f"x{index:02}-{baseline}"
        directory = out / "protocol" / name
        directory.mkdir(parents=True)
        write_json(directory / "preflight.json", lock)
        trial.update(
            name=name,
            preflight_lock=ref(root, directory / "preflight.json"),
            preflight_lock_sha256=lock["lock_sha256"],
            cap_cny="2",
        )
        manifest.update(
            run_id=f"cvm-framework-20261011-{name}",
            run_order=[name],
            results_directory=(DIRECTORY / "results" / name).as_posix(),
            total_cap_cny="2",
        )
        authorization = {
            "authorization": "approved",
            "revision": REVISION,
            "run_id": manifest["run_id"],
            "manifest_sha256": digest(manifest),
            "authorization_basis": AUTHORIZATION,
            "total_cap_cny": "2",
            "max_output_tokens": manifest["max_output_tokens"],
            "binding_fingerprint": binding.fingerprint,
        }
        verify(root, manifest, authorization)
        write_json(directory / "manifest.json", manifest)
        write_json(directory / "authorization.json", authorization)
        cells.append(
            {
                "name": name,
                "baseline": baseline,
                "manifest": ref(root, directory / "manifest.json"),
                "authorization": ref(root, directory / "authorization.json"),
            }
        )
        print(f"prepared {name}", flush=True)
    write_json(
        plan_path, {
            "allocation_cny": "4" if provenance else "8",
            "render_version": SUMMARY_RENDER_VERSION, "cells": cells,
            "settled_results": settled_results, "settled_cost_cny": str(settled_cost),
        }
    )


def summarize(root: Path):
    """Summarize completed cells only; pending cells never become zero-cost successes."""
    from datetime import datetime
    from decimal import Decimal

    rows = []
    out = root / DIRECTORY
    for cell in sorted((out / "results").iterdir()):
        if not (cell / "summary.json").exists():
            continue
        manifest = read(cell / "run.json")["manifest"]
        for result in read(cell / "summary.json")["results"]:
            directory = cell / result["identity"]
            requests = read(directory / "receipt.json")["requests"]
            stats = (
                read(directory / "statistics.json")
                if (directory / "statistics.json").exists()
                else {}
            )
            protocol = stats.get("by_protocol", {}).get("fragment_compaction_v1", {})
            framework = stats.get("framework_diagnostics", {})
            row = {
                "cell": cell.name,
                "mode": result["mode"],
                "configuration": result["configuration"],
                "passed": result["passed"],
                "C": manifest["trials"][0]["budget"]["max_context_tokens"],
                "reason": (result.get("report") or {}).get("summary") or result.get("error"),
                "api_requests": result["api_requests"],
                "cost_cny_upper": result["cost_cny"],
                "usage_known": result["usage_known"],
                "input_tokens": sum(q.get("usage", {}).get("input_tokens", 0) for q in requests),
                "output_tokens": sum(q.get("usage", {}).get("output_tokens", 0) for q in requests),
                "cache_hit_tokens": sum(
                    q.get("usage", {}).get("cache_hit_tokens") or 0 for q in requests
                ),
                "cache_detail_complete": all(
                    q.get("usage", {}).get("cache_hit_tokens_source") == "reported"
                    for q in requests
                ),
                "elapsed_provider_seconds": sum(
                    (
                        datetime.fromisoformat(q["finished_utc"])
                        - datetime.fromisoformat(q["started_utc"])
                    ).total_seconds()
                    for q in requests
                    if "finished_utc" in q
                ),
                "compaction": protocol.get("totals", {}),
                "rejected_by_window": protocol.get("window_diagnostics", {}).get(
                    "requests_rejected_by_W_or_M", 0
                ),
                "published": protocol.get("window_diagnostics", {}).get("publications", []),
                "reduction_commits": framework.get("reduction_commits", 0),
                "read_history_calls": framework.get("read_history_calls", 0),
                "post_publication": framework.get("post_publication", []),
                "selected_tiers": [c["selected_tier"] for c in protocol.get("cycles", [])],
            }
            if (directory / "task-result.json").exists():
                task = read(directory / "task-result.json")
                row["runtime_condition"] = task["runtime_condition"]
                row["tool_calls"] = (task.get("report") or {}).get("tool_calls")
            rows.append(row)
    report = {
        "completed_cells": len(rows),
        "rows": rows,
        "known_cost_cny_upper": str(
            sum(
                (
                    Decimal(row["cost_cny_upper"])
                    for row in rows
                    if row["cost_cny_upper"] is not None
                ),
                Decimal(0),
            )
        ),
        "unknown_usage_cells": [row["cell"] for row in rows if not row["usage_known"]],
        "scope": "Structural/runtime results; semantic review is a separate artifact. "
        "CNY costs are peak-rate upper estimates, not an account billing export.",
    }
    write_json(out / "aggregate.json", report)
    print({key: value for key, value in report.items() if key != "rows"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=(
            "prepare", "prepare-runtime", "prepare-repair", "prepare-provenance", "run", "report"
        )
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--plan", type=Path, default=DIRECTORY / "diagnostic-plan.json")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.root.resolve())
    elif args.action == "prepare-runtime":
        prepare_runtime(args.root.resolve())
    elif args.action == "prepare-repair":
        prepare_repair(args.root.resolve())
    elif args.action == "prepare-provenance":
        prepare_repair(args.root.resolve(), provenance=True)
    elif args.action == "report":
        summarize(args.root.resolve())
    else:
        execute(args.root.resolve(), args.plan.resolve(), limit=args.limit)
