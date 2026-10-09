"""Shared fail-closed identity and accounting checks for the v3 experiment."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from patchloop.context.builder import ContextBuilder
from patchloop.context.models import ExecutionStateV1
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.providers.base import ModelMessage, ToolSpec

REVISION = "retrieval-improvement-deepseek-cny-v3"
TIERED_REVISION = "tiered-compaction-v1"
TIERED_SELECTION_REVISION = "tiered-compaction-v2"
TIERED_WINDOW_REVISION = "tiered-compaction-v3"
TIERED_ADMISSION_REVISION = "tiered-compaction-v4"
SEPARATED_WINDOW_REVISION = "context-budget-window-v2"
FIDELITY_REVISION = "compaction-fidelity-v1"
FIDELITY_AGENT_REVISION = "compaction-fidelity-agent-v1"
FIDELITY_AGENT_REVIEW_FIX_REVISION = "compaction-fidelity-agent-v2"
TIERED_REVISIONS = frozenset(
    {
        TIERED_REVISION,
        TIERED_SELECTION_REVISION,
        TIERED_WINDOW_REVISION,
        TIERED_ADMISSION_REVISION,
        SEPARATED_WINDOW_REVISION,
        FIDELITY_REVISION,
        FIDELITY_AGENT_REVISION,
        FIDELITY_AGENT_REVIEW_FIX_REVISION,
    }
)
BASELINE = "88ed2795306f5ee05393bda8faf2799c727ed9ac418e97984f171fe441797e9d"
HISTORICAL_ID = "provider-request-47e7864488d6604e6e0fcafebb24ef37a7948333011fab4fc84ed7e35456c56b"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def output_root(root, revision=REVISION):
    if revision not in {REVISION, *TIERED_REVISIONS}:
        raise ValueError("unsupported experiment revision")
    return root / ".patchloop" / revision


def inventory(root):
    paths = {
        p.relative_to(root).as_posix(): sha(p)
        for folder in ("src", "tests", "benchmarks")
        for p in (root / folder).rglob("*")
        if p.is_file()
        and p.suffix in {".py", ".json", ".toml", ".ini"}
        and "__pycache__" not in p.parts
        and "results" not in p.parts
    }
    paths.update({n: sha(root / n) for n in ("pyproject.toml", "uv.lock", "providers.toml")})
    return {"files": paths, "source_sha256": digest(paths)}


def source_digest(root):
    return inventory(root)["source_sha256"]


def ref(root, path):
    return {"path": path.relative_to(root).as_posix(), "sha256": sha(path)}


def verified_ref(root, record):
    path = (root / record["path"]).resolve()
    if not path.is_relative_to(root.resolve()) or sha(path) != record["sha256"]:
        raise ValueError("frozen evidence changed or escaped project")
    return path


def account(root, parent, revision=REVISION):
    imported = read(verified_ref(root, parent))
    shared = output_root(root, revision) / "ledger-cny.json"
    current = read(shared) if shared.exists() else imported
    if Decimal(current["limit_cny"]) != 25 or any(
        e["state"] not in {"settled", "unknown"} for e in current["entries"].values()
    ):
        raise ValueError("unfinished reservation: zero-call audit required")
    if shared.exists() and (
        current.get("imported_parent") != parent
        or any(current["entries"].get(k) != v for k, v in imported["entries"].items())
    ):
        raise ValueError("continuous budget lost parent entries")
    occupied = sum(
        (
            Decimal(e["cost_cny"] if e["state"] == "settled" else e["cap_cny"])
            for e in current["entries"].values()
        ),
        Decimal(0),
    )
    if not occupied.is_finite() or not 0 <= occupied <= 25:
        raise ValueError("invalid continuous CNY budget")
    return current, Decimal(25) - occupied


def verify_lock(root, authorization):
    lock_path = verified_ref(root, authorization["protocol_lock"])
    lock = read(lock_path)
    if lock["revision"] != REVISION or source_digest(root) != lock["source_sha256"]:
        raise ValueError("v3 execution source changed")
    for record in lock["artifacts"].values():
        verified_ref(root, record)
    if authorization["source_sha256"] != lock["source_sha256"]:
        raise ValueError("authorization source mismatch")
    if any(authorization.get(k) != lock.get(k) for k in ("binding", "budget", "protocol")):
        raise ValueError("authorization changed a frozen protocol setting")
    if authorization.get("authorization") == "approved":
        verification = lock.get("verification", {})
        if not verification.get("p0_gate") or not verification.get("linux_gate"):
            raise ValueError("final offline regression gate missing")
        for record in verification["evidence"].values():
            verified_ref(root, record)
        if not lock.get("pricing_verified_utc") or lock.get("rates_per_million") != {
            "cache_hit": "0.02",
            "cache_miss": "1",
            "output": "4",
        }:
            raise ValueError("pricing freeze missing")
    account(root, lock["parent_ledger"])
    return lock


def publication(fixture, binding):
    config = fixture["builder"]
    builder = ContextBuilder(provider_binding=binding, **config)
    data = fixture["publication"]
    kwargs = {
        **data,
        "messages": [ModelMessage.model_validate(x) for x in data["messages"]],
        "tools": [ToolSpec.model_validate(x) for x in data["tools"]],
        "state": ExecutionStateV1.model_validate(data["state"]),
        "notes": [TaskNoteContentV1.model_validate(x) for x in data["notes"]],
    }
    return builder, kwargs


def verify_review(root, record, *, lock_sha256, summary_sha256):
    review = read(verified_ref(root, record))
    if (
        review.get("status") != "passed"
        or review.get("protocol_lock_sha256") != lock_sha256
        or review.get("summary_sha256") != summary_sha256
        or not review.get("items")
    ):
        raise ValueError("semantic review missing or stale")
    required = (
        "constraints_preserved",
        "unfinished_preserved",
        "uncertainty_preserved",
        "no_false_test_success",
        "evidence_relationships_preserved",
    )
    for item in review["items"]:
        if not all(item.get(k) is True for k in required) or not all(
            item.get(k)
            for k in ("reviewer", "input_sha256", "output_sha256", "source_refs", "notes")
        ):
            raise ValueError("semantic review incomplete")
    return review
