"""Read-only integration contract audit. No Provider or environment credentials."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from xml.etree import ElementTree


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def audit(
    matrix: dict[str, Any],
    junit: list[Path],
    issues: list[dict[str, Any]],
    environment: dict[str, Any],
) -> dict[str, Any]:
    """Require every collected parameter and retain failures across independent runs."""
    errors: list[str] = []
    results: dict[str, list[str]] = defaultdict(list)
    collected: set[str] = set(environment.get("collected_nodeids", []))
    revision = environment.get("source_revision")
    runs = environment.get("runs", [])
    if not revision or not runs or not collected:
        errors.append("missing source revision or run provenance")
    seen_files: set[Path] = set()
    for path in junit:
        resolved = path.resolve()
        if resolved in seen_files:
            errors.append(f"duplicate JUnit input: {path}")
            continue
        seen_files.add(resolved)
        matching = [run for run in runs if Path(run["junit"]).resolve() == resolved]
        if len(matching) != 1:
            errors.append(f"missing or duplicate run provenance: {path}")
            continue
        run = matching[0]
        if run.get("source_revision") != revision:
            errors.append(f"source version mismatch: {path}")
            continue
        if run.get("source_unchanged") is False:
            errors.append(f"source changed during run: {path}")
            continue
        if not path.is_file():
            errors.append(f"missing JUnit: {path}")
            continue
        if run.get("junit_sha256") != hashlib.sha256(path.read_bytes()).hexdigest():
            errors.append(f"JUnit integrity mismatch: {path}")
            continue
        nodes = run.get("collected_nodeids", [])
        if not nodes or len(nodes) != len(set(nodes)):
            errors.append(f"missing or duplicate collection inventory: {path}")
            continue
        if not set(nodes) <= collected:
            errors.append(f"run collection outside full source inventory: {path}")
            continue
        aliases = {
            (
                node.split("::")[0].removesuffix(".py").replace("/", ".")
                + "".join("." + part for part in node.split("::")[1:-1]),
                node.split("::")[-1],
            ): node
            for node in nodes
        }
        seen_nodes: set[str] = set()
        try:
            root = ElementTree.parse(path).getroot()
        except ElementTree.ParseError:
            errors.append(f"invalid JUnit: {path}")
            continue
        for case in root.iter("testcase"):
            key = (case.get("classname", ""), case.get("name", ""))
            node = aliases.get(key)
            if node is None:
                errors.append(f"result outside collection inventory: {key}")
                continue
            if node in seen_nodes:
                errors.append(f"duplicate result in one run: {node}")
            seen_nodes.add(node)
            status = "passed"
            if case.find("failure") is not None or case.find("error") is not None:
                status = "failed"
            elif case.find("skipped") is not None:
                status = "blocked"
            results[node].append(status)
        for node in set(nodes) - seen_nodes:
            results[node].append("not_run")
        if any(suite.findall("error") for suite in root.iter("testsuite")):
            errors.append(f"collection or suite error: {path}")

    scenarios = matrix.get("scenarios", [])
    ids = [item.get("scenario_id") for item in scenarios]
    if not ids or len(ids) != len(set(ids)):
        errors.append("missing or duplicate scenario IDs")
    required_contracts = {f"C{i:02}" for i in range(1, 13)}
    declared_contracts = {c for s in scenarios for c in s.get("contract_ids", [])}
    required_chains = {f"M{i:02}" for i in range(1, 11)}
    if declared_contracts != required_contracts:
        errors.append("contract inventory must cover C01 through C12")
    if not required_chains <= {s.get("chain") for s in scenarios}:
        errors.append("chain inventory must cover M01 through M10")
    capabilities = set(environment.get("capabilities", []))
    rows: list[dict[str, Any]] = []
    for item in scenarios:
        missing_fields = [
            field
            for field in (
                "scenario_id",
                "contract_ids",
                "configuration",
                "fault_point",
                "invariants",
                "nodeids",
                "requires",
                "coverage",
                "chain",
                "critical",
            )
            if field not in item
        ]
        statuses: list[str] = []
        resolved_nodes: list[str] = []
        if missing_fields or not item.get("nodeids") or not item.get("invariants"):
            errors.append(f"incomplete scenario: {item.get('scenario_id')}")
            statuses.append("not_run")
        for selector in item.get("nodeids", []):
            matches = sorted(n for n in collected if n == selector or n.startswith(selector + "["))
            if not matches:
                errors.append(f"uncollected node ID: {selector}")
                statuses.append("not_run")
            resolved_nodes.extend(matches)
            for node in matches:
                statuses.extend(results.get(node, ["not_run"]))
        missing_capabilities = sorted(set(item.get("requires", [])) - capabilities)
        if missing_capabilities:
            statuses.append("blocked")
        if item.get("coverage") != "cross_module":
            statuses.append("not_run")
        status = next((s for s in ("failed", "blocked", "not_run") if s in statuses), "passed")
        rows.append(
            {
                "scenario_id": item.get("scenario_id"),
                "contract_ids": item.get("contract_ids", []),
                "critical": item.get("critical", True),
                "status": status,
                "nodeids": resolved_nodes,
                "missing_capabilities": missing_capabilities,
            }
        )
    open_critical = [
        i["id"]
        for i in issues
        if i.get("severity") in {"S0", "S1"} and i.get("status") != "verified"
    ]
    for issue in issues:
        if issue.get("status") == "verified" and not issue.get("verification"):
            errors.append(f"verified issue lacks evidence: {issue.get('id')}")
    if len({i.get("id") for i in issues}) != len(issues):
        errors.append("duplicate issue IDs")
    critical_passed = bool(rows) and all(r["status"] == "passed" for r in rows if r["critical"])
    matrix_complete = not errors
    static = environment.get("checks", {})
    baseline_regressions = environment.get("baseline_regressions")
    if baseline_regressions is None:
        errors.append("missing baseline comparison")
        matrix_complete = False
    gate = matrix_complete and critical_passed and not open_critical and not baseline_regressions
    return {
        "schema_version": 1,
        "source_revision": revision,
        "matrix_complete": matrix_complete,
        "critical_contracts_passed": critical_passed,
        "open_s0_s1": open_critical,
        "environment_coverage": sorted(capabilities),
        "baseline_regressions": baseline_regressions,
        "checks": static,
        "quality_checks_passed": bool(static) and all(v == 0 for v in static.values()),
        "offline_gate": bool(gate),
        "scenarios": rows,
        "status_counts": dict(Counter(r["status"] for r in rows)),
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--junit", type=Path, action="append", required=True)
    parser.add_argument("--issues", type=Path, required=True)
    parser.add_argument("--environment", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = audit(_read(args.matrix), args.junit, _read(args.issues), _read(args.environment))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report = {"offline_gate": False, "errors": [f"invalid audit input: {exc}"]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"offline_gate": report["offline_gate"], "errors": report["errors"]}))
    return 0 if report["offline_gate"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
