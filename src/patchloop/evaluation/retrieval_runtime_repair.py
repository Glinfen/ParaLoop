"""Freeze and validate the staged runtime repair experiment without authorizing calls."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from patchloop.context.compaction import MAX_HISTORY_SEGMENTS
from patchloop.context.tool_batch import TOOL_BATCH_MAX_CHARS, TOOL_BATCH_MAX_TOKENS
from patchloop.domain import Task
from patchloop.evaluation.retrieval_agent import build_gateway
from patchloop.evaluation.retrieval_lock import _source_paths, source_digest
from patchloop.evaluation.retrieval_scoring import parse_answer
from patchloop.evaluation.swebench import write_json
from patchloop.events import EventLogger
from patchloop.providers import ProfileResolver
from patchloop.providers.context_budget import ESTIMATOR_VERSION
from patchloop.providers.contracts import ProviderBinding
from patchloop.tools.base import ToolContext

REVISION = "runtime-repair-v4"
RECOVERY_REVISION = "runtime-repair-v5"
DIAGNOSTIC_REVISION = "runtime-repair-v6-diagnostic"
RECOVERY_HARNESS_PATHS = {
    "src/patchloop/evaluation/retrieval_runtime_repair.py",
    "benchmarks/run_retrieval_agent.py",
    "benchmarks/freeze_retrieval_runtime_repair.py",
}
STOP_CONDITIONS = [
    "state_consistency",
    "local_admission_mismatch",
    "uncontrolled_compression",
    "unknown_usage",
    "corpus_drift",
    "budget_exhausted",
]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def settings() -> dict[str, Any]:
    return {
        "estimator_version": ESTIMATOR_VERSION,
        "tool_batch_max_tokens": TOOL_BATCH_MAX_TOKENS,
        "tool_batch_max_chars": TOOL_BATCH_MAX_CHARS,
        "compression_modes": ["full_source_v1", "bounded_history_v1"],
        "max_segments": MAX_HISTORY_SEGMENTS,
        "max_merges": 1,
        "max_summary_output_tokens": 2048,
        "summary_validation": "reserved_summary_cap_then_epoch_admission_v1",
        "answer_extraction": "trailing_schema_json_or_fence_v1",
        "transport_timeout": "idle_120_total_180_no_retry_v1",
        "window_source": "binding_configuration_unverified",
        "arms": ["A", "B"],
        "stop_conditions": STOP_CONDITIONS,
        "judging": "existing_independent_context_blind_agent_review",
        "judge_external_fees": "unmeasured_without_receipts",
    }


def inventory(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): sha(path) for path in _source_paths(root)}


def retrieval_logic_hashes(root: Path, private: Path) -> dict[str, Any]:
    revision = read(private / "agent-budget-revision.json")
    path = (private / revision["baseline_inventory_path"]).resolve(strict=True)
    if (
        not path.is_relative_to(private.resolve())
        or sha(path) != revision["baseline_inventory_sha256"]
    ):
        raise ValueError("retrieval baseline inventory changed or escaped the experiment")
    baseline = read(path)["files"]
    current = {
        name: value
        for name, value in inventory(root).items()
        if name.startswith("src/patchloop/intelligence/")
        or name in {"src/patchloop/tools/readonly.py", "src/patchloop/tools/intelligence.py"}
    }
    if not current or any(baseline.get(name) != value for name, value in current.items()):
        raise ValueError("repair must preserve frozen A/B retrieval code")
    return current


def tool_schemas(root: Path, directory: Path) -> dict[str, Any]:
    context = ToolContext(root)
    context.tool_contract_version = "recovery_v1"
    context.layered_context = True
    return {
        arm: [
            spec.model_dump(mode="json")
            for spec in build_gateway(
                context,
                EventLogger(directory / "schema-build.jsonl"),
                arm,
                root / ".patchloop/retrieval_experiment/index",
                "schema-only",
            ).specifications()
        ]
        for arm in ("A", "B")
    }


def schedule_from_baseline(
    baseline: dict[str, Any], metadata: list[dict[str, Any]]
) -> dict[str, Any]:
    dev = [
        {**block, "arms": [arm for arm in block["arms"] if arm in {"A", "B"}]}
        for block in baseline["schedule"]["development"]
    ]
    by_id = {task["id"]: task for task in metadata}
    if len(dev) != 6 or len({block["task_id"] for block in dev}) != 6:
        raise ValueError("repair requires the original six development tasks")
    # First task per repository; retain the known TODO failure agent-r01.
    first = []
    seen = set()
    for block in dev:
        repository = by_id[block["task_id"]]["repository_id"]
        if repository not in seen:
            first.append(block)
            seen.add(repository)
    if len(first) != 3 or "agent-r01" not in {item["task_id"] for item in first}:
        raise ValueError("repair smoke schedule must cover three repositories and agent-r01")
    rest = [block for block in dev if block not in first]
    holdout = baseline["schedule"]["holdout_A_B"]
    if (
        len(holdout) != 24
        or len({block["task_id"] for block in holdout}) != 12
        or any(set(block["arms"]) != {"A", "B"} for block in holdout)
    ):
        raise ValueError("repair holdout must retain the 48 paired attempts")
    return {"E1": first, "E2": rest, "E3": holdout}


def freeze(root: Path, e0_path: Path) -> Path:
    """Create pending material; never create an authorization or reset the shared ledger."""
    private = root / ".patchloop/retrieval_experiment"
    baseline_path = private / "agent-preflight.json"
    baseline = read(baseline_path)
    e0 = read(e0_path)
    if (
        e0.get("passed") is not True
        or e0.get("source_sha256") != source_digest(root)
        or e0.get("unknown_usage_attempts") != 0
        or e0.get("reserved_cost_usd") != 0
    ):
        raise ValueError("a passing E0 report for the exact source is required")
    budget = baseline["task_budget"]
    required = {
        "max_steps": 16,
        "max_seconds": 600,
        "max_context_tokens": 64000,
        "max_input_tokens": 1100000,
        "max_output_tokens": 32000,
        "max_tool_calls": 40,
        "max_tool_result_tokens": 4000,
        "max_tool_result_chars": 16000,
    }
    if (
        baseline.get("protocol_revision") != "budget-v2"
        or any(budget.get(key) != value for key, value in required.items())
        or baseline["provider"]["profile_id"] != "local-openai"
        or baseline["provider"]["model"] != "gpt-5.6-luna"
        or baseline["provider"]["generation"]["max_output_tokens"] != 8192
        or baseline["limits_usd"]
        != {"per_trial": 1.5, "development": 27, "holdout": 72, "total": 100}
    ):
        raise ValueError("repair must preserve budget-v2 Provider and budgets")
    ledger = read(private / "evaluation-budget.json")
    if any(entry["state"] != "settled" for entry in ledger["entries"].values()):
        raise ValueError("unknown usage or outstanding reservation blocks repair freeze")
    metadata = read(root / "benchmarks/retrieval_experiment/agent_tasks.json")
    schedule = schedule_from_baseline(baseline, metadata)
    binding = ProfileResolver().resolve(
        "local-openai", "gpt-5.6-luna", config_path=root / "providers.toml"
    )
    current_provider = {
        "profile_id": binding.profile_id,
        "model": binding.model,
        "protocol": binding.protocol.value,
        "generation": binding.generation.model_dump(mode="json"),
        "pricing": binding.pricing.model_dump(mode="json") if binding.pricing else None,
    }
    if any(baseline["provider"][key] != value for key, value in current_provider.items()):
        raise ValueError("repair cannot change the frozen Provider or generation")
    # The historical endpoint came from an environment override. Retain its
    # locked address without opening the credential file during offline freeze.
    binding = ProviderBinding.model_validate(
        {
            **binding.model_dump(mode="json", exclude={"fingerprint"}),
            "base_url": baseline["provider"]["base_url"],
        }
    )
    directory = private / "revisions" / REVISION
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "baseline-preflight.json", baseline)
    write_json(directory / "baseline-ledger.json", ledger)
    write_json(directory / "e0-report.json", e0)
    lock = {
        **baseline,
        "protocol_revision": REVISION,
        "created_at": datetime.now(UTC).isoformat(),
        "source_sha256": source_digest(root),
        "source_inventory": inventory(root),
        "schedule": schedule,
        "runtime_settings": settings(),
        "retrieval_logic_hashes": retrieval_logic_hashes(root, private),
        "tool_schemas": tool_schemas(root, directory),
        "binding": binding.model_dump(mode="json"),
        "baseline_preflight_sha256": sha(directory / "baseline-preflight.json"),
        "baseline_ledger_sha256": sha(directory / "baseline-ledger.json"),
        "e0_report_sha256": sha(directory / "e0-report.json"),
        "diagnostic_baseline": "stopped runtime-repair-v1/v2/v3 and budget-v2 batches",
        "selection_rule": "first frozen development task per repository, including agent-r01",
        "authorization_status": "pending_new_revision_authorization",
        "blockers": {
            **baseline.get("blockers", {}),
            "batch_authorization": "pending_new_revision_authorization",
            "proxy_billing_verification": "pending",
        },
        "model_requests_sent": 0,
    }
    write_json(directory / "protocol-lock.json", lock)
    write_json(directory / "schedule.json", schedule)
    write_json(directory / "agent-preflight.json", lock)
    spent = sum((Decimal(entry["cost_usd"]) for entry in ledger["entries"].values()), Decimal(0))
    write_json(
        directory / "budget-status.json",
        {
            "ledger_path": "../../evaluation-budget.json",
            "entries": len(ledger["entries"]),
            "settled_cost_usd": str(spent),
            "remaining_total_usd": str(Decimal(100) - spent),
            "formal_reserve_usd": "72",
            "unknown_usage_attempts": 0,
            "reserved_cost_usd": 0,
            "ledger_sha256_at_freeze": sha(private / "evaluation-budget.json"),
            "limits_usd": baseline["limits_usd"],
        },
    )
    return directory


def verify(root: Path, directory: Path) -> dict[str, Any]:
    lock: dict[str, Any] = read(directory / "protocol-lock.json")
    baseline = read(directory / "baseline-preflight.json")
    e0 = read(directory / "e0-report.json")
    baseline_ledger = read(directory / "baseline-ledger.json")
    current_ledger = read(root / ".patchloop/retrieval_experiment/evaluation-budget.json")
    if (
        sha(directory / "baseline-ledger.json") != lock["baseline_ledger_sha256"]
        or Decimal(str(current_ledger["limit_usd"])) != Decimal(100)
        or any(
            current_ledger["entries"].get(key) != value
            for key, value in baseline_ledger["entries"].items()
        )
    ):
        raise ValueError("repair shared ledger lost or changed historical spend")
    if (
        lock.get("protocol_revision") != REVISION
        or lock.get("source_sha256") != source_digest(root)
        or lock.get("source_inventory") != inventory(root)
        or lock.get("runtime_settings") != settings()
        or lock.get("retrieval_logic_hashes")
        != retrieval_logic_hashes(root, root / ".patchloop/retrieval_experiment")
        or lock.get("tool_schemas") != tool_schemas(root, directory)
        or sha(directory / "baseline-preflight.json") != lock["baseline_preflight_sha256"]
        or sha(directory / "e0-report.json") != lock["e0_report_sha256"]
        or not e0.get("passed")
        or e0.get("source_sha256") != lock["source_sha256"]
        or any(
            lock[key] != baseline[key]
            for key in (
                "task_budget",
                "provider",
                "limits_usd",
                "offline_source_sha256",
                "manifest_sha256",
                "agent_tasks_sha256",
                "agent_gold_sha256",
                "offline_tasks_sha256",
                "offline_gold_sha256",
                "context_features",
                "append_only_optimization",
                "tool_contract_version",
            )
        )
        or lock["schedule"]
        != schedule_from_baseline(
            baseline, read(root / "benchmarks/retrieval_experiment/agent_tasks.json")
        )
    ):
        raise ValueError("runtime repair lock differs from exact source or frozen protocol")
    return lock


def verify_authorization(
    authorization: dict[str, Any], lock: dict[str, Any], substage: str
) -> None:
    if (
        authorization.get("protocol_revision") != REVISION
        or substage not in authorization.get("authorized_substages", [])
        or authorization.get("runtime_settings") != lock["runtime_settings"]
        or authorization.get("limits_usd") != lock["limits_usd"]
        or authorization.get("schedule_sha256")
        != hashlib.sha256(
            json.dumps(lock["schedule"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    ):
        raise ValueError("new matching repair scope, amount and stop authorization is required")


def sample_key(row: dict[str, Any]) -> tuple[str, int, str]:
    return row["task_id"], row.get("repeat", 1), row["arm"]


def check_rows(
    rows: list[dict[str, Any]], schedule: list[dict[str, Any]], minimum: int
) -> dict[str, Any]:
    expected = {
        (block["task_id"], block.get("repeat", 1), arm)
        for block in schedule
        for arm in block["arms"]
    }
    relevant = [row for row in rows if sample_key(row) in expected]
    if len(relevant) != len(expected) or {sample_key(row) for row in relevant} != expected:
        raise ValueError("previous repair substage has incomplete or duplicate samples")
    if any(
        row.get("failure_attribution")
        in {
            "state_consistency",
            "local_admission_mismatch",
            "uncontrolled_compression",
            "infrastructure_failure",
            "unknown_usage",
        }
        for row in relevant
    ):
        raise ValueError("internal reliability failure blocks the next repair substage")
    counts = Counter(row["arm"] for row in relevant if row.get("scorable_answer") is True)
    if any(counts[arm] < minimum for arm in ("A", "B")):
        raise ValueError("too few scorable answers for the next repair substage")
    return {"scorable_by_arm": dict(counts), "internal_failures": 0}


def completed_answer(result: Task) -> bool:
    return (
        result.status.value == "completed"
        and parse_answer(None if result.report is None else result.report.summary) is not None
    )


def verify_e2_score(report: dict[str, Any], source: str) -> None:
    gate = report.get("runtime_repair_gate", {})
    if (
        report.get("source_sha256") != source
        or report.get("batch_status") != "complete"
        or gate.get("passed") is not True
        or gate.get("internal_failures") != 0
        or any(gate.get("scorable_by_arm", {}).get(arm, 0) < 5 for arm in ("A", "B"))
        or gate.get("evidence_correctness_by_arm", {}).get("B", -1)
        < gate.get("evidence_correctness_by_arm", {}).get("A", 2)
    ):
        raise ValueError("E2 runtime completion and blinded evidence gates are not passed")


def _recovery_evidence(
    root: Path, v4_lock: dict[str, Any], baseline_ledger: dict[str, Any], baseline_ledger_path: Path
) -> dict[str, Any]:
    """Accept only the sealed, zero-token v4 rejection as a reusable holdout exception."""
    private = root / ".patchloop/retrieval_experiment"
    artifacts = root / "repair-artifacts/v4"
    run = private / f"runs/holdout-{REVISION}"
    stop_path = artifacts / "e3-v4-stop-report.json"
    reconciliation_path = artifacts / "e3-v4-zero-cost-reconciliation.json"
    confirmation_path = artifacts / "e3-v4-zero-token-confirmation.json"
    development_path = private / f"runs/development-{REVISION}/score-report.json"
    stop = read(stop_path)
    reconciliation = read(reconciliation_path)
    confirmation = read(confirmation_path)
    development = read(development_path)
    v4_directory = private / "revisions" / REVISION
    v4_lock_path = v4_directory / "protocol-lock.json"
    e2_report = read(artifacts / "e2-v4-report.json")
    results_path = run / "results.json"
    rows = read(results_path)
    entry = "holdout:runtime-repair-v4:agent-d03:1:B"
    holdout_entries = [key for key in baseline_ledger["entries"] if key.startswith("holdout:")]
    ledger_digest = sha(baseline_ledger_path)
    checks = {
        "v4_lock": sha(v4_lock_path) == e2_report["sha256"]["protocol_lock"],
        "development_source": v4_lock["source_sha256"] == development["source_sha256"],
        "development_score": sha(development_path) == e2_report["sha256"]["score_report"],
        "request_identity": stop.get("request_id") == confirmation.get("request_id"),
        "user_confirmation": confirmation.get("user_confirmation") == "确认 0 Tokens、未推理",
        "stop_receipt": confirmation.get("original_stop_report_sha256") == sha(stop_path),
        "reconciliation_receipt": confirmation.get("zero_cost_reconciliation_sha256")
        == sha(reconciliation_path),
        "reconciliation_stop": reconciliation.get("original_stop_report_sha256") == sha(stop_path),
        "reconciliation_ledger": reconciliation.get("reconciled_ledger_sha256") == ledger_digest,
        "reconciliation_results": reconciliation.get("original_results_sha256")
        == sha(results_path),
        "stop_results": stop["sha256"]["results"] == sha(results_path),
        "stop_authorization": stop["sha256"]["authorization_E3"]
        == sha(v4_directory / "authorization-E3.json"),
        "one_attempt": len(rows) == 1,
        "task": rows[0].get("task_id") == "agent-d03",
        "arm": rows[0].get("arm") == "B",
        "stopped": rows[0].get("stop_batch") is True,
        "unknown_usage": rows[0].get("failure_attribution") == "unknown_usage",
        "no_answer": rows[0].get("scorable_answer") is False,
        "http_503": stop.get("provider_error") == "HTTP 503",
        "stop_attempt_count": stop.get("attempts_started") == 1,
        "only_holdout_entry": holdout_entries == [entry],
        "zero_cost_entry": baseline_ledger["entries"][entry]
        == {"state": "settled", "cap_usd": "1.5", "cost_usd": "0.0"},
        "all_settled": all(
            item["state"] == "settled" for item in baseline_ledger["entries"].values()
        ),
    }
    failures = [name for name, passed in checks.items() if not passed]
    if failures:
        raise ValueError(f"v4 zero-token holdout rejection evidence failed: {failures}")
    verify_e2_score(development, v4_lock["source_sha256"])
    for path, expected in (
        (Path(rows[0]["state_directory"]) / "result.json", "task_result"),
        (Path(rows[0]["state_directory"]) / "trace.jsonl", "trace"),
    ):
        if (
            not path.resolve().is_relative_to(run.resolve())
            or sha(path) != stop["sha256"][expected]
        ):
            raise ValueError("v4 stopped task state changed")
    return {
        "v4_protocol_lock_sha256": sha(v4_lock_path),
        "v4_stop_report_sha256": sha(stop_path),
        "v4_zero_cost_reconciliation_sha256": sha(reconciliation_path),
        "zero_token_confirmation_sha256": sha(confirmation_path),
        "development_score_report_sha256": sha(development_path),
        "development_source_sha256": v4_lock["source_sha256"],
        "recovery_prior_holdout_entry": entry,
    }


def _preserved_execution_inventory(root: Path, v4_lock: dict[str, Any]) -> dict[str, str]:
    current = inventory(root)
    previous = v4_lock["source_inventory"]
    if set(current) != set(previous) or any(
        current[name] != previous[name] for name in previous if name not in RECOVERY_HARNESS_PATHS
    ):
        raise ValueError("v5 must preserve v4 model-facing runtime and retrieval code")
    return current


def freeze_recovery(root: Path, e0_path: Path) -> Path:
    """Freeze a fresh E3-only batch; never resume the stopped v4 run."""
    private = root / ".patchloop/retrieval_experiment"
    v4_lock: dict[str, Any] = read(private / "revisions" / REVISION / "protocol-lock.json")
    current_inventory = _preserved_execution_inventory(root, v4_lock)
    e0 = read(e0_path)
    if (
        e0.get("passed") is not True
        or e0.get("source_sha256") != source_digest(root)
        or e0.get("unknown_usage_attempts") != 0
        or e0.get("reserved_cost_usd") != 0
    ):
        raise ValueError("v5 requires passing exact-source no-model E0")
    baseline_ledger = read(private / "evaluation-budget.json")
    evidence = _recovery_evidence(
        root, v4_lock, baseline_ledger, private / "evaluation-budget.json"
    )
    directory = private / "revisions" / RECOVERY_REVISION
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "baseline-preflight.json", v4_lock)
    write_json(directory / "baseline-ledger.json", baseline_ledger)
    write_json(directory / "e0-report.json", e0)
    lock = {
        **v4_lock,
        **evidence,
        "protocol_revision": RECOVERY_REVISION,
        "created_at": datetime.now(UTC).isoformat(),
        "source_sha256": source_digest(root),
        "source_inventory": current_inventory,
        "e0_report_sha256": sha(directory / "e0-report.json"),
        "baseline_preflight_sha256": sha(directory / "baseline-preflight.json"),
        "baseline_ledger_sha256": sha(directory / "baseline-ledger.json"),
        "authorization_status": "pending_new_revision_authorization",
        "diagnostic_baseline": "stopped zero-token runtime-repair-v4 E3 batch",
        "model_requests_sent": 0,
    }
    lock["tool_schemas"] = tool_schemas(root, directory)
    write_json(directory / "protocol-lock.json", lock)
    write_json(directory / "schedule.json", lock["schedule"])
    write_json(directory / "agent-preflight.json", lock)
    return directory


def verify_recovery(root: Path, directory: Path) -> dict[str, Any]:
    lock: dict[str, Any] = read(directory / "protocol-lock.json")
    v4_lock: dict[str, Any] = read(
        root / ".patchloop/retrieval_experiment/revisions" / REVISION / "protocol-lock.json"
    )
    baseline = read(directory / "baseline-preflight.json")
    baseline_ledger = read(directory / "baseline-ledger.json")
    current_ledger = read(root / ".patchloop/retrieval_experiment/evaluation-budget.json")
    e0 = read(directory / "e0-report.json")
    evidence = _recovery_evidence(
        root, v4_lock, baseline_ledger, directory / "baseline-ledger.json"
    )
    allowed_new_entries = {
        f"holdout:{RECOVERY_REVISION}:{block['task_id']}:{block.get('repeat', 1)}:{arm}"
        for block in v4_lock["schedule"]["E3"]
        for arm in block["arms"]
    }
    new_entries = set(current_ledger["entries"]) - set(baseline_ledger["entries"])
    if (
        lock.get("protocol_revision") != RECOVERY_REVISION
        or lock.get("source_sha256") != source_digest(root)
        or lock.get("source_inventory") != _preserved_execution_inventory(root, v4_lock)
        or lock.get("runtime_settings") != settings()
        or lock.get("runtime_settings") != v4_lock["runtime_settings"]
        or lock.get("retrieval_logic_hashes")
        != retrieval_logic_hashes(root, root / ".patchloop/retrieval_experiment")
        or lock.get("tool_schemas") != tool_schemas(root, directory)
        or lock.get("binding") != v4_lock["binding"]
        or lock.get("schedule") != v4_lock["schedule"]
        or any(lock.get(key) != value for key, value in evidence.items())
        or sha(directory / "baseline-preflight.json") != lock["baseline_preflight_sha256"]
        or baseline != v4_lock
        or sha(directory / "baseline-ledger.json") != lock["baseline_ledger_sha256"]
        or sha(directory / "e0-report.json") != lock["e0_report_sha256"]
        or e0.get("passed") is not True
        or e0.get("source_sha256") != lock["source_sha256"]
        or Decimal(str(current_ledger["limit_usd"])) != Decimal(100)
        or any(
            current_ledger["entries"].get(key) != value
            for key, value in baseline_ledger["entries"].items()
        )
        or not new_entries <= allowed_new_entries
        or any(item["state"] != "settled" for item in current_ledger["entries"].values())
    ):
        raise ValueError("v5 recovery lock differs from frozen source or zero-token evidence")
    return lock


def verify_recovery_authorization(
    authorization: dict[str, Any], lock: dict[str, Any], substage: str
) -> None:
    if (
        authorization.get("protocol_revision") != RECOVERY_REVISION
        or substage != "E3"
        or authorization.get("authorized_substages") != ["E3"]
        or authorization.get("runtime_settings") != lock["runtime_settings"]
        or authorization.get("limits_usd") != lock["limits_usd"]
        or authorization.get("development_score_report_sha256")
        != lock["development_score_report_sha256"]
        or authorization.get("zero_token_confirmation_sha256")
        != lock["zero_token_confirmation_sha256"]
        or authorization.get("schedule_sha256")
        != hashlib.sha256(
            json.dumps(lock["schedule"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    ):
        raise ValueError("new matching v5 E3 scope and budget authorization is required")


def _diagnostic_evidence(
    root: Path, v5_lock: dict[str, Any], shared_ledger_path: Path
) -> dict[str, Any]:
    """Freeze the stopped v5 batch as history, including its unresolved HTTP 502."""
    private = root / ".patchloop/retrieval_experiment"
    run = private / f"runs/holdout-{RECOVERY_REVISION}"
    report_path = root / "repair-artifacts/v5/e3-v5-stop-report.json"
    report = read(report_path)
    results_path = run / "results.json"
    rows = read(results_path)
    ledger = read(shared_ledger_path)
    schedule = v5_lock["schedule"]["E3"]
    planned = [
        (block["task_id"], block.get("repeat", 1), arm)
        for block in schedule
        for arm in block["arms"]
    ]
    recorded = [sample_key(row) for row in rows]
    failed = "holdout:runtime-repair-v5:agent-d05:2:B"
    v5_entries = {
        key: value
        for key, value in ledger["entries"].items()
        if key.startswith(f"holdout:{RECOVERY_REVISION}:")
    }
    checks = {
        "stopped_report": report.get("batch_status") == "stopped_unknown_usage",
        "attempt_counts": (report.get("attempts_started"), report.get("attempts_completed"))
        == (12, 11),
        "original_results": sha(results_path) == report["sha256"]["results"],
        "original_ledger": sha(shared_ledger_path) == report["sha256"]["ledger_unreconciled"],
        "authorization": sha(private / "revisions" / RECOVERY_REVISION / "authorization-E3.json")
        == report["sha256"]["authorization_E3"],
        "protocol_lock": sha(private / "revisions" / RECOVERY_REVISION / "protocol-lock.json")
        == report["sha256"]["protocol_lock"],
        "exact_prefix": len(recorded) == 12 and recorded == planned[:12],
        "completed_prefix": all(
            row["status"] == "completed" and row["usage_known"] for row in rows[:11]
        ),
        "failed_original": rows[-1]["stop_batch"] is True
        and rows[-1]["failure_attribution"] == "unknown_usage"
        and rows[-1]["usage_known"] is False,
        "failed_entry": report.get("failed_entry") == failed
        and v5_entries.get(failed, {}).get("state") == "unknown",
        "entry_count": len(v5_entries) == 12,
        "entry_identity": set(v5_entries)
        == {
            f"holdout:{RECOVERY_REVISION}:{row['task_id']}:{row.get('repeat', 1)}:{row['arm']}"
            for row in rows
        },
        "trace": sha(Path(rows[-1]["state_directory"]) / "trace.jsonl")
        == report["sha256"]["stopped_trace"],
        "no_unrelated_unknown": all(
            entry["state"] == "settled" for key, entry in ledger["entries"].items() if key != failed
        ),
    }
    failures = [name for name, passed in checks.items() if not passed]
    if failures:
        raise ValueError(f"v5 diagnostic continuation evidence failed: {failures}")
    remaining = [
        {
            **block,
            "arms": [
                arm
                for arm in block["arms"]
                if (block["task_id"], block.get("repeat", 1), arm) not in set(recorded)
            ],
        }
        for block in schedule
    ]
    remaining = [block for block in remaining if block["arms"]]
    if sum(len(block["arms"]) for block in remaining) != 36:
        raise ValueError("diagnostic continuation must have exactly 36 unstarted attempts")
    return {
        "v5_stop_report_sha256": sha(report_path),
        "v5_results_sha256": sha(results_path),
        "v5_shared_ledger_sha256": sha(shared_ledger_path),
        "v5_completed_attempts": 11,
        "v5_failed_attempts": 1,
        "diagnostic_remaining_attempts": 36,
        "diagnostic_remaining_schedule": remaining,
    }


def freeze_diagnostic(root: Path, e0_path: Path) -> Path:
    """Create a separate exploratory continuation of only v5's unstarted attempts."""
    private = root / ".patchloop/retrieval_experiment"
    v5_lock: dict[str, Any] = read(private / "revisions" / RECOVERY_REVISION / "protocol-lock.json")
    current_inventory = _preserved_execution_inventory(root, v5_lock)
    e0 = read(e0_path)
    if e0.get("passed") is not True or e0.get("source_sha256") != source_digest(root):
        raise ValueError("diagnostic continuation requires passing exact-source E0")
    shared_path = private / "evaluation-budget.json"
    evidence = _diagnostic_evidence(root, v5_lock, shared_path)
    directory = private / "revisions" / DIAGNOSTIC_REVISION
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "baseline-preflight.json", v5_lock)
    write_json(directory / "baseline-shared-ledger.json", read(shared_path))
    write_json(directory / "e0-report.json", e0)
    diagnostic_ledger = private / "evaluation-budget-v6-diagnostic.json"
    if diagnostic_ledger.exists():
        raise ValueError("diagnostic ledger already exists")
    write_json(diagnostic_ledger, {"limit_usd": "100.0", "entries": {}})
    lock = {
        **v5_lock,
        **evidence,
        "protocol_revision": DIAGNOSTIC_REVISION,
        "created_at": datetime.now(UTC).isoformat(),
        "source_sha256": source_digest(root),
        "source_inventory": current_inventory,
        "schedule": {**v5_lock["schedule"], "E3": evidence["diagnostic_remaining_schedule"]},
        "e0_report_sha256": sha(directory / "e0-report.json"),
        "baseline_preflight_sha256": sha(directory / "baseline-preflight.json"),
        "baseline_shared_ledger_sha256": sha(directory / "baseline-shared-ledger.json"),
        "diagnostic_ledger_baseline_sha256": sha(diagnostic_ledger),
        "diagnostic_status": "exploratory_continuation_after_v5_stop",
        "claim_status": "not_a_new_blind_holdout_or_confirmatory_E3",
        "authorization_status": "pending_diagnostic_continuation_authorization_record",
        "model_requests_sent": 0,
    }
    lock["tool_schemas"] = tool_schemas(root, directory)
    write_json(directory / "protocol-lock.json", lock)
    write_json(directory / "schedule.json", lock["schedule"])
    write_json(directory / "agent-preflight.json", lock)
    return directory


def verify_diagnostic(root: Path, directory: Path) -> dict[str, Any]:
    lock: dict[str, Any] = read(directory / "protocol-lock.json")
    private = root / ".patchloop/retrieval_experiment"
    v5_lock: dict[str, Any] = read(private / "revisions" / RECOVERY_REVISION / "protocol-lock.json")
    evidence = _diagnostic_evidence(root, v5_lock, private / "evaluation-budget.json")
    diagnostic_ledger = read(private / "evaluation-budget-v6-diagnostic.json")
    allowed = {
        f"holdout:{DIAGNOSTIC_REVISION}:{block['task_id']}:{block.get('repeat', 1)}:{arm}"
        for block in evidence["diagnostic_remaining_schedule"]
        for arm in block["arms"]
    }
    if (
        lock.get("protocol_revision") != DIAGNOSTIC_REVISION
        or lock.get("source_sha256") != source_digest(root)
        or lock.get("source_inventory") != _preserved_execution_inventory(root, v5_lock)
        or lock.get("runtime_settings") != v5_lock["runtime_settings"]
        or lock.get("retrieval_logic_hashes") != retrieval_logic_hashes(root, private)
        or lock.get("tool_schemas") != tool_schemas(root, directory)
        or lock.get("binding") != v5_lock["binding"]
        or lock.get("schedule")
        != {**v5_lock["schedule"], "E3": evidence["diagnostic_remaining_schedule"]}
        or any(lock.get(key) != value for key, value in evidence.items())
        or read(directory / "baseline-preflight.json") != v5_lock
        or sha(directory / "baseline-preflight.json") != lock["baseline_preflight_sha256"]
        or sha(directory / "baseline-shared-ledger.json") != lock["baseline_shared_ledger_sha256"]
        or sha(directory / "e0-report.json") != lock["e0_report_sha256"]
        or read(directory / "e0-report.json").get("passed") is not True
        or read(directory / "e0-report.json").get("source_sha256") != lock["source_sha256"]
        or Decimal(str(diagnostic_ledger["limit_usd"])) != Decimal(100)
        or not set(diagnostic_ledger["entries"]) <= allowed
        or any(
            entry["state"] not in {"settled", "unknown", "reserved"}
            for entry in diagnostic_ledger["entries"].values()
        )
    ):
        raise ValueError("diagnostic continuation differs from frozen stopped v5 evidence")
    return lock


def verify_diagnostic_authorization(
    authorization: dict[str, Any], lock: dict[str, Any], substage: str
) -> None:
    if (
        authorization.get("protocol_revision") != DIAGNOSTIC_REVISION
        or substage != "E3"
        or authorization.get("authorized_substages") != ["E3"]
        or authorization.get("diagnostic_continuation") is not True
        or authorization.get("max_new_attempts") != 36
        or authorization.get("v5_stop_report_sha256") != lock["v5_stop_report_sha256"]
        or authorization.get("v5_results_sha256") != lock["v5_results_sha256"]
        or authorization.get("source_sha256") != lock["source_sha256"]
        or authorization.get("runtime_settings") != lock["runtime_settings"]
        or authorization.get("limits_usd") != lock["limits_usd"]
        or authorization.get("schedule_sha256")
        != hashlib.sha256(
            json.dumps(lock["schedule"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    ):
        raise ValueError("matching 36-attempt diagnostic continuation authorization is required")
