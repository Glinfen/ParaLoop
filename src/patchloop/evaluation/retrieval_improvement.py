"""Offline protocol preparation and conservative historical budget accounting."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any


def aggregate_ledgers(paths: list[Path], *, limit: Decimal = Decimal("100")) -> dict[str, Any]:
    """Deduplicate immutable ledger entry identities; never release an unknown reservation."""
    entries: dict[str, dict[str, Any]] = {}
    sources = []
    for path in paths:
        sources.append({"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        ledger = json.loads(path.read_text(encoding="utf-8"))
        for identity, record in ledger["entries"].items():
            if identity in entries and entries[identity] != record:
                raise ValueError(f"conflicting historical ledger entry: {identity}")
            entries[identity] = record
    settled = sum(
        (
            Decimal(str(row.get("cost_usd", "0")))
            for row in entries.values()
            if row["state"] == "settled"
        ),
        Decimal(0),
    )
    unknown = sum(
        (
            Decimal(str(row.get("cap_usd", "1.5")))
            for row in entries.values()
            if row["state"] != "settled"
        ),
        Decimal(0),
    )
    remaining = max(Decimal(0), limit - settled - unknown)
    return {
        "schema_version": "retrieval-improvement-v1/ledger-view",
        "sources": sources,
        "entries": entries,
        "settled_usd": str(settled),
        "reserved_unknown_usd": str(unknown),
        "limit_usd": str(limit),
        "remaining_usd": str(remaining),
        "development_available_after_formal_reserve_usd": str(
            max(Decimal(0), min(Decimal(27), remaining - Decimal(72)))
        ),
    }


def batch_gate(
    attempts: list[dict[str, Any]], available: Decimal, cap: Decimal = Decimal("1.5")
) -> str:
    """Pure preflight gate for a future authorized batch, exercised without transport."""
    fatal = {"state_consistency", "identity_corruption", "corpus_drift", "scoring_leak", "internal"}
    if any(str(row.get("failure", "")).startswith("tiered_") for row in attempts):
        return "stop_tiered_compaction_failure"
    if any(row.get("failure") in fatal for row in attempts):
        return "stop_internal_failure"
    infrastructure = [
        row.get("failure") in {"infrastructure", "infrastructure_failure", "unknown_usage"}
        for row in attempts
    ]
    if len(infrastructure) >= 3 and all(infrastructure[-3:]):
        return "stop_consecutive_infrastructure_failures"
    if len(infrastructure) >= 10 and sum(infrastructure) / len(infrastructure) > 0.10:
        return "stop_infrastructure_rate"
    # The caller supplies available after all settled charges and conservative reservations.
    return "next_unstarted_trial" if available >= cap else "stop_budget"


def draft_schedule(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    from patchloop.domain import TaskBudget

    development = sorted(
        (row for row in tasks if row["split"] == "development"),
        key=lambda row: (row["repository_id"], row["id"]),
    )
    seen = set()
    schedule = []
    for task in development:
        stage = "E1b" if task["repository_id"] in seen else "E1a"
        seen.add(task["repository_id"])
        for arm in ("A", "B0", "B1"):
            schedule.append({"stage": stage, "task_id": task["id"], "arm": arm, "repeat": 1})
    return {
        "revision": "retrieval-improvement-v1",
        "authorization": "not_granted",
        "schedule": sorted(schedule, key=lambda row: (row["stage"], row["task_id"], row["arm"])),
        "E2": "pending independent new task construction and review; old tasks ineligible",
        "retrieval_profiles": {"A": "legacy_v1", "B0": "legacy_v1", "B1": "evidence_v1"},
        "exploration_policy": "bounded_v1",
        "max_logical_tool_calls": 40,
        "max_steps": 16,
        "max_seconds": 600,
        "per_trial_usd": "1.5",
        "task_budget": TaskBudget(
            max_steps=16,
            max_seconds=600,
            max_context_tokens=64000,
            max_input_tokens=1100000,
            max_output_tokens=32000,
            max_logical_tool_calls=40,
            max_tool_output_chars=16000,
            max_cost_usd=1.5,
        ).model_dump(mode="json"),
        "provider_retries": 0,
        "unknown_usage": "reserve full cap; never resend same trial",
        "E1_limit": 18,
        "E2_limit": 48,
    }


def candidate_lock(root: Path, offline_report: Path, schedule: dict[str, Any]) -> dict[str, Any]:
    """Freeze local protocols without emitting an executable payment authorization."""
    from patchloop.evaluation.retrieval_agent import build_gateway
    from patchloop.evaluation.retrieval_lock import source_digest
    from patchloop.tools.base import ToolContext
    from patchloop.tools.intelligence import EvidenceSearchCodeInput, SearchCodeInput

    tool_schemas = {}
    for arm in ("A", "B0", "B1"):
        context = ToolContext(root)
        context.layered_context = True
        context.tool_contract_version = "recovery_v1"
        gateway = build_gateway(context, None, arm, root / ".patchloop", "draft")
        tool_schemas[arm] = [tool.model_dump(mode="json") for tool in gateway.specifications()]

    report = json.loads(offline_report.read_text(encoding="utf-8"))
    return {
        "revision": "retrieval-improvement-v1",
        "source_sha256": source_digest(root),
        "offline_report_sha256": hashlib.sha256(offline_report.read_bytes()).hexdigest(),
        "candidate_offline_gate": report["candidate_gate"],
        "presentation_version": "bounded_v1",
        "scoring_version": "evidence_v1",
        "query_protocol": "prompt-only-deterministic-v1",
        "index_schema": 2,
        "schemas": {
            "B0": SearchCodeInput.model_json_schema(),
            "B1": EvidenceSearchCodeInput.model_json_schema(),
        },
        "all_tool_schemas": tool_schemas,
        "schedule": schedule,
        "authorization": "not_granted",
        "final_output_reserve_cap": 8192,
        "pending_gates": [
            "historical source receipt audit",
            "E1 independent blind review",
            "new E2 tasks and gold review",
            "explicit paid execution scope",
        ],
    }
