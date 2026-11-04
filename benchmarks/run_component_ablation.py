"""Paired P3-06 diagnostics, delegating execution and grading to run_swebench."""

from __future__ import annotations

import argparse
import io
import json
import shutil
import statistics
import subprocess
import sys
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path

import run_swebench as runner

from patchloop.evaluation.swebench import SuiteLock, sha256_file, write_json

SCOPE_PROTOCOL = Path(__file__).parent / "swebench/repair-scope-v1.protocol.json"


def scope_protocol(lock: SuiteLock) -> dict:
    protocol = json.loads(SCOPE_PROTOCOL.read_text(encoding="utf-8"))
    for field in ("dataset_revision", "harness_revision"):
        if protocol[field] != getattr(lock, field):
            raise ValueError(f"scope protocol {field} differs from suite lock")
    for stage, expected in (("diagnostic", 8), ("confirmation", 10)):
        ids = protocol["stages"][stage]
        split = "holdout" if stage == "confirmation" else "diagnostic"
        available = {i.instance_id for i in lock.selected(split, allow_holdout=True)}
        if len(ids) != expected or len(set(ids)) != expected or not set(ids) <= available:
            raise ValueError("scope protocol sample differs from suite lock")
    return protocol


def scope_schedule(protocol: dict, stage: str, repeats: int = 1) -> list[dict]:
    if repeats != 1:
        raise ValueError("repair_scope_v1 requires exactly one repeat")
    return [
        {"instance_id": instance, "repeat": 1, "arm": arm}
        for index, instance in enumerate(protocol["stages"][stage])
        for arm in ("AB" if index % 2 == 0 else "BA")
    ]


def validate_scope_binding(binding, protocol: dict) -> None:
    values = binding.model_dump(mode="json")
    if values.get("profile_id") != protocol["provider"] or values.get("model") != protocol["model"]:
        raise ValueError("actual provider/model differs from frozen scope protocol")
    for group in ("generation", "transport"):
        if any(values[group].get(k) != v for k, v in protocol[group].items()):
            raise ValueError(f"provider {group} differs from frozen scope protocol")


def cell_manifest(run_dir: Path) -> dict:
    return {
        path.relative_to(run_dir).as_posix(): sha256_file(path)
        for path in sorted(run_dir.rglob("*"))
        if path.is_file() and path.name != "cell-manifest.json"
    }


def verify_cell_manifest(run_dir: Path, *, required: bool = False) -> str:
    manifest = run_dir / "cell-manifest.json"
    if manifest.exists():
        try:
            recorded = json.loads(manifest.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"invalid cell manifest: {run_dir.name}") from exc
        if recorded != cell_manifest(run_dir):
            raise ValueError(f"cell evidence hash mismatch: {run_dir.name}")
        return "verified"
    if required:
        raise ValueError(f"completed cell manifest missing: {run_dir.name}")
    return "unverified" if run_dir.exists() else "missing"


def read_scope_cell(run_dir: Path, instance_id: str) -> tuple[dict, str]:
    evidence_status = verify_cell_manifest(run_dir)
    path = run_dir / "results.json"
    result = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if result.get("complete") and evidence_status != "verified":
        evidence_status = verify_cell_manifest(run_dir, required=True)
    items = result.get("results", [])
    if (items or result.get("complete")) and (
        len(items) != 1 or items[0].get("instance_id") != instance_id
    ):
        raise ValueError(f"cell result identity mismatch: {run_dir.name}")
    return result, evidence_status


def verify_completed_cell(run_dir: Path, *, require_manifest: bool) -> None:
    if require_manifest:
        result, _ = read_scope_cell(run_dir, run_dir.name.rsplit("-r", 1)[0])
    else:
        path = run_dir / "results.json"
        result = json.loads(path.read_text()) if path.exists() else {}
    if not result.get("complete"):
        raise ValueError(
            f"incomplete cell requires investigation, not silent retry: {run_dir.name}"
        )
    if require_manifest:
        items = result.get("results", [])
        if len(items) != 1 or not runner.evaluated_cell(items[0]):
            raise ValueError(f"incomplete cell task requires investigation: {run_dir.name}")


def accept_runner_maintenance(
    root: Path,
    previous: dict,
    current: dict,
    *,
    provider_resume: bool = False,
    terminal_task_id: str | None = None,
) -> None:
    """Audit a narrow recovery repair; prompts, binding and experiment identity stay frozen."""

    def comparable(value):
        value = json.loads(json.dumps(value))
        for key in ("source_sha256", "driver_sha256"):
            value.pop(key, None)
        argv = value["common_argv"]
        if "--benchmark-approval" in argv:
            index = argv.index("--benchmark-approval")
            del argv[index : index + 2]
        for preview in value.get("effective_arms", {}).values():
            preview.pop("source_sha256", None)
            preview.pop("benchmark_approval", None)
        return value

    if previous.get("version") != "repair-scope-v1" or comparable(previous) != comparable(current):
        raise ValueError("runner maintenance cannot change experiment or provider identity")
    manifest = json.loads((root / "source-manifest.json").read_text(encoding="utf-8"))
    files = {p.relative_to(runner.ROOT).as_posix(): sha256_file(p) for p in runner.source_files()}
    if set(files) != set(manifest["files"]):
        raise ValueError("runner maintenance cannot add/remove frozen runtime files")
    for name, expected in manifest["files"].items():
        if sha256_file(root / "source" / name) != expected:
            raise ValueError("archived source evidence changed")
    changed = sorted(name for name in files if files[name] != manifest["files"][name])
    allowed = {
        "benchmarks/run_swebench.py",
        "benchmarks/run_component_ablation.py",
    }
    if provider_resume:
        allowed |= {"src/patchloop/runtime.py", "src/patchloop/execution/model_calls.py"}
    if not changed or not set(changed) <= allowed:
        raise ValueError("maintenance changes exceed the explicitly allowed recovery files")
    carried = {}
    for cell in previous["cells"]:
        label = f"{cell['instance_id']}-r{cell['repeat']}-{cell['arm']}"
        path = root / "runs" / label
        if not path.exists():
            continue
        result, status = read_scope_cell(path, cell["instance_id"])
        if status != "verified":
            raise ValueError("maintenance requires verified existing cell evidence")
        if result.get("complete"):
            verify_completed_cell(path, require_manifest=True)
            carried[label] = sha256_file(path / "cell-manifest.json")
        elif terminal_task_id:
            item = result.get("results", [{}])[0]
            if (
                item.get("task_id") != terminal_task_id
                or item.get("task_status") != "failed"
                or item.get("runtime_condition") != "ended"
                or (item.get("metrics") or {}).get("termination_kind")
                not in runner.EVALUABLE_FAILURES
                or item.get("outcome") != "not_evaluated"
            ):
                raise ValueError("maintenance requires the exact saved terminal failure")
        elif result.get("results", [{}])[0].get("runtime_condition") != (
            "paused" if provider_resume else "waiting_for_approval"
        ):
            raise ValueError("maintenance cannot retry a different kind of interruption")
    archive = (
        root
        / "maintenance"
        / (
            "terminal-grading-v1"
            if terminal_task_id
            else "provider-resume-v1"
            if provider_resume
            else "approval-resume-v1"
        )
    )
    archive.mkdir(parents=True, exist_ok=False)
    for name in ("component-protocol.json", "source-manifest.json", "source-dirty.diff"):
        shutil.copyfile(root / name, archive / name)
    shutil.copytree(root / "source", archive / "source")
    write_json(
        archive / "change.json",
        {
            "reason": "Explicit user-authorized checkpoint recovery; no completed task rerun",
            "changed_files": changed,
            "carried_completed_cells": carried,
            "old_source_sha256": previous["source_sha256"],
            "new_source_sha256": current["source_sha256"],
            "previous_protocol_sha256": sha256_file(archive / "component-protocol.json"),
            "approval_mode": "sandboxed_benchmark_v1",
            "provider_resume": provider_resume,
            "terminal_task_id": terminal_task_id,
        },
    )
    runner.archive_source(root)
    write_json(root / "component-protocol.json", current)


def archive_approval_interruption(
    root: Path,
    run_dir: Path,
    instance_id: str,
    *,
    provider_request_id: str | None = None,
) -> None:
    result, status = read_scope_cell(run_dir, instance_id)
    if (
        status != "verified"
        or result.get("complete")
        or len(result.get("results", [])) != 1
        or result["results"][0].get("runtime_condition")
        != ("paused" if provider_request_id else "waiting_for_approval")
    ):
        raise ValueError("only a verified approval interruption can resume")
    archive = root / "interruptions" / run_dir.name
    shutil.copytree(run_dir, archive, symlinks=True)
    verify_cell_manifest(archive, required=True)
    write_json(
        run_dir / ("provider-resume.json" if provider_request_id else "approval-resume.json"),
        {
            "original_cell": str(archive),
            "original_manifest_sha256": sha256_file(archive / "cell-manifest.json"),
            "task_id": result["results"][0]["task_id"],
            "mode": "resume_existing_checkpoint",
            "original_seconds": result["results"][0]["seconds"],
            "provider_request_id": provider_request_id,
        },
    )
    # The previous manifest remains immutable in interruptions; resumed files get a new manifest.
    (run_dir / "cell-manifest.json").unlink()


def archive_terminal_failure(root: Path, run_dir: Path, instance_id: str, task_id: str) -> None:
    result, status = read_scope_cell(run_dir, instance_id)
    item = result.get("results", [{}])[0]
    if (
        status != "verified"
        or result.get("complete")
        or item.get("task_id") != task_id
        or item.get("task_status") != "failed"
        or item.get("runtime_condition") != "ended"
        or (item.get("metrics") or {}).get("termination_kind") not in runner.EVALUABLE_FAILURES
        or item.get("outcome") != "not_evaluated"
    ):
        raise ValueError("only the exact verified terminal failure can be graded")
    archive = root / "interruptions" / (run_dir.name + "-before-terminal-grade")
    shutil.copytree(run_dir, archive, symlinks=True)
    verify_cell_manifest(archive, required=True)
    write_json(
        run_dir / "terminal-grade.json",
        {
            "original_cell": str(archive),
            "task_id": task_id,
            "original_manifest_sha256": sha256_file(archive / "cell-manifest.json"),
            "mode": "grade_saved_failure_without_agent_execution",
        },
    )
    (run_dir / "cell-manifest.json").unlink()


def scope_summary_context(root: Path, cells: list[dict] | None, stage: str | None) -> dict:
    path = root / "component-protocol.json"
    if path.exists():
        archive = json.loads(path.read_text(encoding="utf-8"))
        if archive.get("version") != "repair-scope-v1":
            raise ValueError("archived experiment conflicts with repair_scope_v1")
        source = root / "source/benchmarks/swebench/repair-scope-v1.protocol.json"
        if not source.is_file() or sha256_file(source) != archive.get("protocol_sha256"):
            raise ValueError("archived scope protocol hash mismatch")
        rubric = json.loads(source.read_text(encoding="utf-8"))
        if rubric != archive.get("frozen_scope"):
            raise ValueError("archived scope protocol content mismatch")
        archived_stage = archive.get("stage")
        if stage is not None and stage != archived_stage:
            raise ValueError("explicit stage conflicts with archived stage")
        stage = archived_stage
        kind = "run_analysis"
    else:
        runs = root / "runs"
        if runs.exists() and any(runs.iterdir()):
            raise ValueError("run data requires a frozen component-protocol.json")
        rubric = scope_protocol(SuiteLock.model_validate_json(runner.LOCK_PATH.read_text()))
        if stage is None and cells is not None:
            stage = next((s for s in rubric["stages"] if scope_schedule(rubric, s) == cells), None)
        stage = stage or "diagnostic"
        archive = None
        kind = "preparation"
    if (
        rubric.get("kind") != "patchloop.repair-scope.v1"
        or stage not in {"diagnostic", "confirmation"}
        or rubric.get("repeats") != 1
        or rubric.get("arms") != {"A": "off", "B": "scope_check_v1"}
    ):
        raise ValueError("archived scope stage or grouping is inconsistent")
    ids = rubric.get("stages", {}).get(stage, [])
    if (
        not ids
        or len(set(ids)) != len(ids)
        or any(not isinstance(i, str) or not i or any(c in i for c in "/\\") for i in ids)
    ):
        raise ValueError("archived scope sample is inconsistent")
    expected = scope_schedule(rubric, stage)
    if archive is not None and (
        archive.get("cells") != expected
        or archive.get("arms")
        != {a: ["--repair-scope-policy", p] for a, p in rubric["arms"].items()}
    ):
        raise ValueError("archived scope cells or arms are inconsistent")
    if cells is not None and cells != expected:
        raise ValueError("summary cells conflict with frozen sample")
    return {"cells": expected, "frozen_scope": rubric, "stage": stage, "artifact_kind": kind}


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


def summarize(root: Path, cells: list[dict], *, experiment: str = "components_v1") -> dict:
    if experiment == "repair_scope_v1":
        return summarize_scope(root, cells)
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


def scope_reviews(root: Path, cells: list[dict], rubric: dict) -> list[dict]:
    path = root / "scope-review.jsonl"
    if not path.exists():
        return []
    allowed = {(c["instance_id"], c["arm"]) for c in cells}
    records, seen = [], set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if not set(rubric["review"]["required_fields"]) <= record.keys():
            raise ValueError("scope review missing required fields")
        key = (record["instance_id"], record["arm"], record["dimension"])
        choices = rubric["review"]["dimensions"].get(record["dimension"], [])
        if (
            key[:2] not in allowed
            or key in seen
            or record["assessment"] not in choices
            or record["rubric_version"] != rubric["rubric_version"]
        ):
            raise ValueError("scope review identity, dimension or assessment mismatch")
        seen.add(key)
        if record["assessment"] != "unknown":
            if not all(
                record[k] for k in ("reviewer", "public_basis_refs", "trajectory_refs", "rationale")
            ):
                raise ValueError(
                    "review judgments require reviewer, public basis and trace evidence"
                )
            for ref in [*record["public_basis_refs"], *record["trajectory_refs"]]:
                file = root / ref["path"]
                if (
                    not file.is_file()
                    or not ref.get("sha256")
                    or sha256_file(file) != ref["sha256"]
                ):
                    raise ValueError("review evidence reference hash mismatch")
                if "event_index" in ref:
                    events = file.read_text(encoding="utf-8").splitlines()
                    index = ref["event_index"]
                    if not isinstance(index, int) or not 1 <= index <= len(events):
                        raise ValueError("review event index outside trace")
                    json.loads(events[index - 1])
        records.append(record)
    return records


def summarize_scope(
    root: Path, cells: list[dict] | None = None, *, stage: str | None = None
) -> dict:
    context = scope_summary_context(root, cells, stage)
    cells, rubric = context["cells"], context["frozen_scope"]
    rows = []
    metric_names = (
        "input_tokens",
        "output_tokens",
        "provider_attempts",
        "provider_requests",
        "tool_calls",
        "unknown_usage_attempts",
        "cache_hit_tokens",
        "cache_miss_tokens",
        "cost_usd",
    )
    for cell in cells:
        label = f"{cell['instance_id']}-r{cell['repeat']}-{cell['arm']}"
        run_dir = root / "runs" / label
        path = run_dir / "results.json"
        row = {
            **cell,
            "outcome": "not_run",
            "complete": False,
            "seconds": None,
            "metrics": None,
            "usage_complete": False,
            "evidence": {
                "results": str(path),
                "task": str(run_dir / f"{cell['instance_id']}.task.json"),
                "trace": str(
                    run_dir / "workspaces" / cell["instance_id"] / ".patchloop/trace.jsonl"
                ),
                "patch": str(run_dir / "predictions.jsonl"),
                "grading": str(run_dir / "grading" / cell["instance_id"]),
            },
        }
        result, evidence_status = read_scope_cell(run_dir, cell["instance_id"])
        items = result.get("results", [])
        if items:
            row.update(items[0])
            row["complete"] = (
                bool(result.get("complete"))
                and runner.evaluated_cell(row)
                and evidence_status == "verified"
            )
            row["run_complete"] = bool(result.get("complete"))
        row["evidence_status"] = evidence_status
        metrics = row.get("metrics") or {}
        usage_known = row.get("usage_complete") is True and not (
            metrics.get("unknown_usage_attempts") or metrics.get("unknown_model_usage_calls")
        )
        row["usage_known"] = usage_known
        row["observed_metrics"] = {
            name: metrics.get(name)
            if (
                (
                    name
                    in {
                        "provider_attempts",
                        "provider_requests",
                        "tool_calls",
                        "unknown_usage_attempts",
                    }
                )
                or (
                    name == "cost_usd"
                    and usage_known
                    and metrics.get("cost_status") == "estimated"
                    and row.get("pricing_status") == "configured"
                )
                or (name != "cost_usd" and usage_known)
            )
            else None
            for name in metric_names
        }
        row["observed_metrics"]["seconds"] = row.get("seconds")
        rows.append(row)
    pairs = []
    for instance in dict.fromkeys(c["instance_id"] for c in cells):
        pair = {r["arm"]: r for r in rows if r["instance_id"] == instance}
        a, b = pair["A"], pair["B"]
        comparable = all(
            r["complete"]
            and r["outcome"] in {"resolved", "unresolved", "empty_patch", "patch_apply_failed"}
            for r in (a, b)
        )
        outcome = (
            (
                "both"
                if a["outcome"] == b["outcome"] == "resolved"
                else "a_only"
                if a["outcome"] == "resolved"
                else "b_only"
                if b["outcome"] == "resolved"
                else "neither"
            )
            if comparable
            else "unknown"
        )
        deltas = {}
        for metric in (*metric_names, "seconds"):
            av, bv = a["observed_metrics"][metric], b["observed_metrics"][metric]
            deltas[metric] = bv - av if av is not None and bv is not None else None
        ratios = {}
        for metric in ("seconds", "total_tokens"):
            values = []
            for row in (a, b):
                observed = row["observed_metrics"]
                components = (
                    [observed["input_tokens"], observed["output_tokens"]]
                    if metric == "total_tokens"
                    else [observed["seconds"]]
                )
                values.append(sum(components) if all(v is not None for v in components) else None)
            ratios[metric] = (
                values[1] / values[0]
                if all(r["usage_known"] and r["evidence_status"] == "verified" for r in (a, b))
                and all(v is not None and v > 0 for v in values)
                else None
            )
        pairs.append(
            {"instance_id": instance, "outcome": outcome, "b_minus_a": deltas, "b_over_a": ratios}
        )
    arms = {}
    for arm in "AB":
        selected = [r for r in rows if r["arm"] == arm]
        resolved = sum(r["outcome"] == "resolved" for r in selected)
        unknown = sum(
            r["outcome"] not in {"resolved", "unresolved", "empty_patch", "patch_apply_failed"}
            for r in selected
        )
        observed = {}
        for metric in (*metric_names, "seconds"):
            values = [
                r["observed_metrics"][metric]
                for r in selected
                if r["observed_metrics"][metric] is not None
            ]
            observed[metric] = {
                "total_observed": sum(values) if values else None,
                "median_observed": statistics.median(values) if values else None,
                "unknown": len(selected) - len(values),
            }
        arms[arm] = {
            "expected": len(selected),
            "complete": sum(r["complete"] for r in selected),
            "known_resolved": resolved,
            "unknown_official": unknown,
            "resolved_fraction": resolved / len(selected)
            if all(r["complete"] for r in selected) and not unknown
            else None,
            "reachable_resolved": [resolved, resolved + unknown],
            "outcomes": dict(Counter(r["outcome"] for r in selected)),
            "costs": observed,
        }
    reviews = scope_reviews(root, cells, rubric)
    return {
        **context,
        "experiment": "repair_scope_v1",
        "expected": len(cells),
        "complete": all(r["complete"] for r in rows),
        "arms": arms,
        "paired_outcomes": dict(Counter(p["outcome"] for p in pairs)),
        "pairs": pairs,
        "paired_cost_ratios": {
            metric: {
                "median": statistics.median(values) if values else None,
                "unknown": len(pairs) - len(values),
            }
            for metric in ("seconds", "total_tokens")
            for values in [
                [p["b_over_a"][metric] for p in pairs if p["b_over_a"][metric] is not None]
            ]
        },
        "rows": rows,
        "reviews": reviews,
        "unreviewed_dimensions": len(cells) * len(rubric["review"]["dimensions"])
        - sum(r["assessment"] != "unknown" for r in reviews),
        "decision": "requires offline evidence review; counts and self-reports are not proof",
    }


def write_scope_review(root: Path, cells: list[dict], summary: dict, rubric: dict) -> None:
    if rubric != summary["frozen_scope"] or cells != summary["cells"]:
        raise ValueError("report inputs conflict with summary archive")
    root.mkdir(parents=True, exist_ok=True)
    path = root / "scope-review.jsonl"
    if not path.exists():
        records = [
            {
                "instance_id": c["instance_id"],
                "arm": c["arm"],
                "reviewer": None,
                "rubric_version": rubric["rubric_version"],
                "public_basis_refs": [],
                "dimension": dimension,
                "assessment": "unknown",
                "trajectory_refs": [],
                "rationale": "",
                "official_failure_attribution": "unknown",
            }
            for c in cells
            for dimension in rubric["review"]["dimensions"]
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    lines = [
        "# Repair scope review",
        "",
        f"Artifact kind: {summary['artifact_kind']}; stage: {summary['stage']}.",
        "Preparation artifacts contain no experiment results. Unverified evidence is excluded "
        "from formal paired cost ratios.",
        "",
        "Review public issue and baseline contracts first; then patches and traces; "
        "official failure attribution last.",
        "",
        "References use path, sha256 and (for traces) one-based event_index. "
        "Retain uncertainty; never infer coverage from TODO or tool counts.",
        "",
        f"Complete cells: {sum(r['complete'] for r in summary['rows'])}/{summary['expected']}. "
        f"Unreviewed dimensions: {summary['unreviewed_dimensions']}.",
        "",
        "| Arm | Known resolved / fixed N | Reachable count | Incomplete |",
        "| --- | --- | --- | --- |",
    ]
    for arm, data in summary["arms"].items():
        lines.append(
            f"| {arm} | {data['known_resolved']}/{data['expected']} | "
            f"{data['reachable_resolved']} | {data['expected'] - data['complete']} |"
        )
    lines += [
        "",
        "| Instance | Pair | A outcome / state | B outcome / state |",
        "| --- | --- | --- | --- |",
    ]
    for pair in summary["pairs"]:
        rows = {r["arm"]: r for r in summary["rows"] if r["instance_id"] == pair["instance_id"]}
        lines.append(
            f"| {pair['instance_id']} | {pair['outcome']} | {rows['A']['outcome']} / "
            f"{rows['A'].get('task_status', 'missing')} | {rows['B']['outcome']} / "
            f"{rows['B'].get('task_status', 'missing')} |"
        )
    lines += [
        "",
        "Cost totals, medians, paired differences, unknown counts and original evidence paths: "
        "[component-summary.json](component-summary.json).",
        "",
        "Human assessments and separate official failure attribution: "
        "[scope-review.jsonl](scope-review.jsonl).",
        "",
        "No adoption conclusion is inferred automatically. "
        "Diagnostic and confirmation stages remain separate.",
    ]
    (root / "scope-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument(
        "--output-recovery-policy", choices=["legacy_v1", "history_hint_v1"], default="legacy_v1"
    )
    parser.add_argument("--edit-recovery-policy", choices=["off", "last_edit_v1"], default="off")
    parser.add_argument(
        "--repair-feedback-policy", choices=["off", "repeat_check_v1"], default="off"
    )
    parser.add_argument(
        "--post-edit-diagnostics", choices=["off", "python_compile_v1"], default="off"
    )
    parser.add_argument(
        "--command-output-presentation",
        choices=["legacy_tail_v1", "head_tail_v1"],
        default="legacy_tail_v1",
    )
    parser.add_argument(
        "--environment-observation", choices=["legacy_v1", "workspace_v1"], default="legacy_v1"
    )
    parser.add_argument(
        "--command-workdir-policy",
        choices=["repository_root_v1", "repository_relative_v1"],
        default="repository_root_v1",
    )
    parser.add_argument(
        "--tool-scheduling-policy", choices=["serial_v1", "read_parallel_v1"], default="serial_v1"
    )
    parser.add_argument(
        "--tool-recovery-policy",
        choices=["legacy_limits_v1", "feedback_v1"],
        default="legacy_limits_v1",
    )
    parser.add_argument("--experiment", choices=["components_v1", "repair_scope_v1"])
    parser.add_argument("--scope-stage", choices=["diagnostic", "confirmation"])
    parser.add_argument("--suite-lock", type=Path, default=runner.LOCK_PATH)
    parser.add_argument("--summary-only", action="store_true")
    parser.add_argument("--confirmation-audit", type=Path)
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--provider-config", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--harness-python", type=Path)
    parser.add_argument("--grading-proxy")
    parser.add_argument("--image-registry")
    parser.add_argument("--public-checks", type=Path)
    parser.add_argument("--mid-units", type=int, default=1024)
    parser.add_argument("--repeats", type=int)
    parser.add_argument(
        "--retain-ab-pair", nargs=2, action="append", default=[], metavar=("INSTANCE_ID", "REPEAT")
    )
    parser.add_argument("--execute-real", action="store_true")
    parser.add_argument(
        "--benchmark-approval", choices=["manual", "sandboxed_benchmark_v1"], default="manual"
    )
    parser.add_argument("--resume-approval", action="store_true")
    parser.add_argument("--resume-provider-request")
    parser.add_argument("--grade-failed-task")
    parser.add_argument("--accept-runner-maintenance", action="store_true")
    parser.add_argument("--no-cost-limit", action="store_true")
    args = parser.parse_args()
    if args.summary_only:
        archived = args.work_root / "component-protocol.json"
        if archived.exists():
            version = json.loads(archived.read_text(encoding="utf-8")).get("version")
            experiment = {
                "repair-scope-v1": "repair_scope_v1",
                "p306-components-v1": "components_v1",
            }.get(version)
            if experiment is None or (args.experiment and args.experiment != experiment):
                raise ValueError("explicit experiment conflicts with archived experiment")
        else:
            experiment = args.experiment or "components_v1"
        if experiment == "repair_scope_v1":
            summary = summarize_scope(args.work_root, stage=args.scope_stage)
            # All archive, cell and human review validation completes before any report write.
            write_json(args.work_root / "component-summary.json", summary)
            write_scope_review(args.work_root, summary["cells"], summary, summary["frozen_scope"])
            print(json.dumps(summary, indent=2))
            return 0
    args.experiment = args.experiment or "components_v1"
    args.scope_stage = args.scope_stage or "diagnostic"
    for option in ("model", "provider_config", "env_file", "harness_python", "no_cost_limit"):
        if not getattr(args, option):
            parser.error(f"--{option.replace('_', '-')} is required for execution/planning")
    scope = args.experiment == "repair_scope_v1"
    if not scope and any(
        (
            args.output_recovery_policy != "legacy_v1",
            args.edit_recovery_policy != "off",
            args.repair_feedback_policy != "off",
        )
    ):
        raise ValueError(
            "recovery policies require a bounded layered configuration; use run_swebench plan "
            "for E1/E2/E3 or the layered repair_scope_v1 preset"
        )
    if (
        sum(
            bool(x)
            for x in (args.resume_approval, args.resume_provider_request, args.grade_failed_task)
        )
        > 1
    ):
        raise ValueError("select one resume mode")
    if (
        args.resume_approval
        or args.resume_provider_request
        or args.grade_failed_task
        or args.accept_runner_maintenance
    ) and (
        not scope or not args.execute_real or args.benchmark_approval != "sandboxed_benchmark_v1"
    ):
        raise ValueError("approval continuation requires explicit real sandboxed scope execution")
    args.provider = args.provider or ("openai-wide" if scope else "local-openai")
    repeats = args.repeats if args.repeats is not None else (1 if scope else 2)
    runner.TaskExecutionConfig(
        append_only_optimization="harness_v1", harness_summary_mid_units=args.mid_units
    )
    lock = SuiteLock.model_validate_json(args.suite_lock.read_text())
    frozen_scope = scope_protocol(lock) if scope else None
    if scope and (args.retain_ab_pair or args.mid_units != 1024):
        raise ValueError("scope experiment does not accept component overrides")
    if scope and (args.provider != frozen_scope["provider"] or args.model != frozen_scope["model"]):
        raise ValueError("provider/model differs from frozen scope protocol")
    cells = (
        scope_schedule(frozen_scope, args.scope_stage, repeats)
        if scope
        else schedule(
            [i.instance_id for i in lock.selected("diagnostic")],
            repeats,
            [(instance, int(repeat)) for instance, repeat in args.retain_ab_pair],
        )
    )
    common = [
        "--work-root",
        str(args.work_root),
        "--stage",
        "holdout" if scope and args.scope_stage == "confirmation" else "diagnostic",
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
    if scope:
        common = common[: common.index("--max-steps")]
        common += ["--suite-lock", str(args.suite_lock)]
        for key, value in frozen_scope["common_options"].items():
            common += ["--" + key, str(value)]
        if args.scope_stage == "confirmation":
            common += ["--allow-holdout"]
        runner.validate_run_lock(
            lock,
            SuiteLock.model_validate_json(runner.LOCK_PATH.read_text()),
            set(frozen_scope["stages"][args.scope_stage]),
        )
    if args.grading_proxy:
        common += ["--grading-proxy", args.grading_proxy]
    if args.image_registry:
        common += ["--image-registry", args.image_registry]
    if args.public_checks:
        common += ["--public-checks", str(args.public_checks)]
    if args.benchmark_approval != "manual":
        common += ["--benchmark-approval", args.benchmark_approval]
    if args.output_recovery_policy != "legacy_v1":
        common += ["--output-recovery-policy", args.output_recovery_policy]
    if args.edit_recovery_policy != "off":
        common += ["--edit-recovery-policy", args.edit_recovery_policy]
    if args.repair_feedback_policy != "off":
        common += ["--repair-feedback-policy", args.repair_feedback_policy]
    if args.post_edit_diagnostics != "off":
        common += ["--post-edit-diagnostics", args.post_edit_diagnostics]
    if args.command_output_presentation != "legacy_tail_v1":
        common += ["--command-output-presentation", args.command_output_presentation]
    if args.environment_observation != "legacy_v1":
        common += ["--environment-observation", args.environment_observation]
    if args.command_workdir_policy != "repository_root_v1":
        common += ["--command-workdir-policy", args.command_workdir_policy]
    if args.tool_scheduling_policy != "serial_v1":
        common += ["--tool-scheduling-policy", args.tool_scheduling_policy]
    if args.tool_recovery_policy != "legacy_limits_v1":
        common += ["--tool-recovery-policy", args.tool_recovery_policy]
    protocol = {
        "version": "p306-components-v1",
        "source_sha256": runner.source_digest(),
        "driver_sha256": sha256_file(Path(__file__)),
        "provider_config_sha256": sha256_file(args.provider_config)
        if args.provider_config.exists()
        else None,
        "public_checks_sha256": sha256_file(args.public_checks) if args.public_checks else None,
        "common_argv": common,
        "mid_units": args.mid_units,
        "cells": cells,
        "arms": {a: arm_options(a, args.mid_units) for a in "ABC"},
        "primary": "official resolved; all attempts retained, no best-of",
    }
    if args.output_recovery_policy != "legacy_v1":
        protocol["output_recovery_policy"] = args.output_recovery_policy
    if args.edit_recovery_policy != "off":
        protocol["edit_recovery_policy"] = args.edit_recovery_policy
    if args.repair_feedback_policy != "off":
        protocol["repair_feedback_policy"] = args.repair_feedback_policy
    if args.post_edit_diagnostics != "off":
        protocol["post_edit_diagnostics"] = args.post_edit_diagnostics
    if args.command_output_presentation != "legacy_tail_v1":
        protocol["command_output_presentation"] = args.command_output_presentation
    if args.environment_observation != "legacy_v1":
        protocol["environment_observation"] = args.environment_observation
    if args.command_workdir_policy != "repository_root_v1":
        protocol["command_workdir_policy"] = args.command_workdir_policy
    if args.tool_scheduling_policy != "serial_v1":
        protocol["tool_scheduling_policy"] = args.tool_scheduling_policy
    if args.tool_recovery_policy != "legacy_limits_v1":
        protocol["tool_recovery_policy"] = args.tool_recovery_policy
    if scope:
        protocol.update(
            {
                "version": "repair-scope-v1",
                "stage": args.scope_stage,
                "frozen_scope": frozen_scope,
                "protocol_sha256": sha256_file(SCOPE_PROTOCOL),
                "master_suite_sha256": sha256_file(runner.LOCK_PATH),
                "run_suite_sha256": sha256_file(args.suite_lock),
                "arms": {a: ["--repair-scope-policy", p] for a, p in frozen_scope["arms"].items()},
                "images": {
                    i.instance_id: "pinned" if i.image_digest else "needs_pin"
                    for i in lock.instances
                    if i.instance_id in frozen_scope["stages"][args.scope_stage]
                },
                "confirmation_audit_sha256": sha256_file(args.confirmation_audit)
                if args.confirmation_audit
                else None,
            }
        )
        protocol.pop("mid_units")
        previews = {}
        for arm, options in protocol["arms"].items():
            output = io.StringIO()
            with redirect_stdout(output):
                runner.main(["plan", *common, "--instance-id", cells[0]["instance_id"], *options])
            previews[arm] = json.loads(output.getvalue())
            execution = runner.TaskExecutionConfig.model_validate(previews[arm]["execution"])
            if any(
                getattr(execution, key) != value
                for key, value in frozen_scope["derived_execution"].items()
            ):
                raise ValueError("effective execution differs from scope protocol")
        protocol["effective_arms"] = previews
    if args.summary_only:
        summary = summarize(args.work_root, cells, experiment=args.experiment)
        write_json(args.work_root / "component-summary.json", summary)
        if scope:
            write_scope_review(args.work_root, cells, summary, frozen_scope)
        print(json.dumps(summary, indent=2))
        return 0
    if not args.execute_real:
        print(json.dumps(protocol, indent=2))
        return 0
    if scope and "needs_pin" in protocol["images"].values():
        raise ValueError("all selected images must be pinned before real execution")
    protocol["provider_binding"] = (
        runner.ProfileResolver()
        .resolve(args.provider, args.model, args.provider_config, args.env_file)
        .model_dump(mode="json")
    )
    if scope:
        validate_scope_binding(
            runner.ProfileResolver().resolve(
                args.provider, args.model, args.provider_config, args.env_file
            ),
            frozen_scope,
        )
        if args.scope_stage == "confirmation":
            if args.confirmation_audit is None:
                raise ValueError(
                    "confirmation requires recorded diagnostic decision and contamination audit"
                )
            audit = json.loads(args.confirmation_audit.read_text())
            if (
                audit.get("passed") is not True
                or not audit.get("reviewer")
                or not audit.get("evidence_refs")
                or not audit.get("diagnostic_decision_ref")
                or audit.get("instance_ids") != frozen_scope["stages"]["confirmation"]
            ):
                raise ValueError("confirmation audit must cover the exact frozen sample")
    path = args.work_root / "component-protocol.json"
    if path.exists():
        if json.loads(path.read_text()) != protocol:
            if not args.accept_runner_maintenance:
                raise ValueError("frozen protocol changed; use a new experiment root")
            accept_runner_maintenance(
                args.work_root,
                json.loads(path.read_text()),
                protocol,
                **({"provider_resume": True} if args.resume_provider_request else {}),
                **({"terminal_task_id": args.grade_failed_task} if args.grade_failed_task else {}),
            )
    else:
        write_json(path, protocol)
        if scope:
            runner.archive_source(args.work_root)
    for cell in cells:
        if scope and (
            sha256_file(SCOPE_PROTOCOL) != protocol["protocol_sha256"]
            or sha256_file(args.suite_lock) != protocol["run_suite_sha256"]
            or (
                args.confirmation_audit
                and sha256_file(args.confirmation_audit) != protocol["confirmation_audit_sha256"]
            )
        ):
            raise ValueError("frozen scope protocol, audit or suite changed")
        if (
            runner.source_digest() != protocol["source_sha256"]
            or sha256_file(Path(__file__)) != protocol["driver_sha256"]
            or sha256_file(args.provider_config) != protocol["provider_config_sha256"]
            or (
                args.public_checks
                and sha256_file(args.public_checks) != protocol["public_checks_sha256"]
            )
            or runner.ProfileResolver()
            .resolve(args.provider, args.model, args.provider_config, args.env_file)
            .model_dump(mode="json")
            != protocol["provider_binding"]
        ):
            raise ValueError("frozen source or provider changed during experiment")
        label = f"{cell['instance_id']}-r{cell['repeat']}-{cell['arm']}"
        run_dir = args.work_root / "runs" / label
        resume_approval = False
        resume_provider = False
        grade_failed = False
        if run_dir.exists():
            result, _ = read_scope_cell(run_dir, cell["instance_id"]) if scope else ({}, None)
            if scope and args.grade_failed_task and not result.get("complete"):
                archive_terminal_failure(
                    args.work_root, run_dir, cell["instance_id"], args.grade_failed_task
                )
                grade_failed = True
            elif (
                scope
                and (args.resume_approval or args.resume_provider_request)
                and not result.get("complete")
            ):
                archive_approval_interruption(
                    args.work_root,
                    run_dir,
                    cell["instance_id"],
                    **(
                        {"provider_request_id": args.resume_provider_request}
                        if args.resume_provider_request
                        else {}
                    ),
                )
                resume_provider = bool(args.resume_provider_request)
                resume_approval = bool(args.resume_approval)
            else:
                verify_completed_cell(run_dir, require_manifest=scope)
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
            *protocol["arms"][cell["arm"]],
            *(["--resume-approval"] if resume_approval else []),
            *(["--grade-failed-task", args.grade_failed_task] if grade_failed else []),
            *(
                ["--resume-provider-request", args.resume_provider_request]
                if resume_provider
                else []
            ),
        ]
        with log.open(
            "a" if resume_approval or resume_provider or grade_failed else "w", encoding="utf-8"
        ) as stream:
            result = subprocess.run(argv, stdout=stream, stderr=subprocess.STDOUT, check=False)
        if scope and run_dir.exists():
            if (run_dir / "cell-manifest.json").exists():
                verify_cell_manifest(run_dir)
            else:
                write_json(run_dir / "cell-manifest.json", cell_manifest(run_dir))
        summary = summarize(args.work_root, cells, experiment=args.experiment)
        write_json(args.work_root / "component-summary.json", summary)
        if scope:
            write_scope_review(args.work_root, cells, summary, summary["frozen_scope"])
        if result.returncode:
            write_json(
                args.work_root / "component-progress.json",
                {"status": "blocked", **cell, "returncode": result.returncode},
            )
            return result.returncode
        if scope:
            verify_completed_cell(run_dir, require_manifest=True)
    write_json(
        args.work_root / "component-progress.json", {"status": "complete", "cells": len(cells)}
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
