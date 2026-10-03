"""Generate E0 from server test results and deterministic receipts, without model access."""

from __future__ import annotations

import argparse
import hashlib
import json
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_lock import source_digest
from patchloop.evaluation.retrieval_runtime_repair import inventory, read, sha
from patchloop.evaluation.swebench import write_json


def audit(root: Path, artifacts: Path) -> Path:
    suites = [
        ET.parse(artifacts / name).getroot()
        for name in ("required-regression.xml", "persistence-provider-regression.xml")
    ]
    cases = [case for suite in suites for case in suite.iter("testcase")]
    failures = [
        case.attrib
        for case in cases
        if any(case.find(kind) is not None for kind in ("failure", "error", "skipped"))
    ]
    ruff = artifacts / "ruff-final.txt"
    if failures or "All checks passed!" not in ruff.read_text(encoding="utf-8"):
        raise ValueError("E0 requires all mandatory regressions and Ruff to pass")
    names = {case.get("name", "") for case in cases}
    required = [
        "test_r1_committed_plan_survives_read_and_legal_update",
        "test_r3_engine_accepts",
        "test_v10_provider_receipts",
        "test_staged_schedule_resumes",
        "test_holdout_reuse",
    ]
    if any(not any(name.startswith(prefix) for name in names) for prefix in required):
        raise ValueError("mandatory fixture coverage missing from final test reports")
    fixtures = [
        read(artifacts / f"thirty-step-{part}.json") for part in ("segment-0", "merge", "epoch")
    ]
    for fixture in fixtures:
        if (
            fixture["steps"] < 30
            or fixture["epochs"] < 2
            or fixture["process_recoveries"] < 1
            or len(set(fixture["plan_revisions"])) != 1
            or len(fixture["plan_revisions"]) != 4
            or fixture["duplicate_submissions"]
            or fixture["reserved_cost_usd"]
            or fixture["settled_cost_usd"]
        ):
            raise ValueError("deterministic receipt recovery fixture failed")
    modes = {mode for fixture in fixtures for mode in fixture["compaction_modes"]}
    if not {"full_source_v1", "bounded_history_v1"} <= modes:
        raise ValueError("both complete and bounded compaction must be exercised")
    pauses = [
        read(artifacts / f"controlled-pause-{reason}.json")
        for reason in ("mandatory", "segments", "tokens", "fees")
    ]
    if any(item["runtime_condition"] != "paused" or item["reserved_cost_usd"] for item in pauses):
        raise ValueError("unrecoverable fixtures did not pause cleanly")
    manifest = read(root / "benchmarks/retrieval_experiment/manifest.json")
    repositories = []
    for record in manifest["repositories"]:
        path = root / ".patchloop/retrieval_experiment/corpora" / record["repository_id"]
        if not path.resolve(strict=True).is_relative_to(root.resolve()):
            raise ValueError("corpus escaped the isolated server workspace")
        actual = repository_tree_sha256(path)
        if actual != record["corpus_sha256"]:
            raise ValueError("corpus snapshot differs from frozen experiment manifest")
        repositories.append({"repository_id": record["repository_id"], "corpus_sha256": actual})
    output = artifacts / "e0-report.json"
    report = {
        "schema_version": "patchloop.runtime-repair-e0.v1",
        "passed": True,
        "generated_at": datetime.now(UTC).isoformat(),
        "host": "lab-pc",
        "fixture_version": "runtime-repair-fixture.v1",
        "source_sha256": source_digest(root),
        "source_inventory": inventory(root),
        "test_inventory": {
            path.relative_to(root).as_posix(): sha(path)
            for path in sorted(root.joinpath("tests").rglob("*.py"))
        },
        "test_cases": len(cases),
        "test_failures": failures,
        "test_reports": {
            name: sha(artifacts / name)
            for name in (
                "required-regression.xml",
                "persistence-provider-regression.xml",
                "ruff-final.txt",
            )
        },
        "repositories": repositories,
        "fixtures": fixtures,
        "controlled_pauses": pauses,
        "unknown_usage_attempts": 0,
        "reserved_cost_usd": 0,
        "settled_fixture_cost_usd": 0,
        "real_provider_verified": False,
        "remote_window_verified": False,
        "request_validation": "real ProviderGateway with counted fake transport",
        "baseline_evidence": {
            name: sha(artifacts / name)
            for name in ("r1-before.txt", "r2-r3-before.txt", "r3-before.txt")
        },
        "binding_window_source": "configuration, not a remotely verified model fact",
    }
    report["fixture_evidence_sha256"] = hashlib.sha256(
        json.dumps(fixtures, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    write_json(output, report)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--artifacts", type=Path, required=True)
    args = parser.parse_args()
    print(audit(args.root.resolve(strict=True), args.artifacts.resolve(strict=True)))


if __name__ == "__main__":
    main()
