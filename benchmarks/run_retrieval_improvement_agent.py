"""Run explicitly authorized retrieval trials, with revision gates and a durable CNY ceiling."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import perf_counter

from pydantic import SecretStr

from benchmarks.post_stability_common import TIERED_REVISIONS
from benchmarks.run_retrieval_agent import _result_row
from benchmarks.run_retrieval_improvement import identity_errors
from patchloop.domain import TaskBudget
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_agent import run_agent_trial
from patchloop.evaluation.retrieval_cny import CNY_RATES, CnyTrialProvider, offpeak_window
from patchloop.evaluation.retrieval_improvement import batch_gate, draft_schedule
from patchloop.evaluation.retrieval_lock import source_digest
from patchloop.evaluation.retrieval_scoring import (
    assess_trial,
    committed_visibility,
    stage_assessment,
)
from patchloop.evaluation.swebench import EvaluationBudgetLedger, write_json
from patchloop.events import EventLogger
from patchloop.providers.base import ModelUsage
from patchloop.providers.config import ProfileResolver
from patchloop.providers.factory import ProviderFactory
from patchloop.providers.transport import HttpxTransport


def trial_identity(item, *, v2=False, v3=False):
    if v3:
        return f"ds3-{item['stage']}-{item['task_id']}-{item['arm']}"
    return (
        f"ds2-{item['stage']}-{item['task_id']}-{item['arm']}"
        if v2
        else f"ds-cny-{item['task_id']}-{item['arm']}"
    )


def compression_protocol(*, revision=None, profile=None):
    if revision in TIERED_REVISIONS:
        from patchloop.compaction_config import tiered_experiment_profile
        from patchloop.context.tiered import SYSTEM_TEMPLATE, system_instruction, template_hash

        config = tiered_experiment_profile(profile)
        return {
            "policy": "tiered_summary_v1",
            "config": config.model_dump(mode="json"),
            "system_template": (
                system_instruction(config)
                if config.prompt_version == "tiered_compaction_evidence_v1"
                else SYSTEM_TEMPLATE
            ),
            "template_hash": template_hash(config),
            "maximum_selection_requests": 1,
            "maximum_summary_requests": 3,
        }
    from patchloop.context.compaction import REPAIR_INSTRUCTION, SUMMARY_REPAIR_INSTRUCTION
    from patchloop.context.models import ContextCompactionIntent

    return {
        "policy": "summary_repair_v1",
        "repair_instruction": REPAIR_INSTRUCTION,
        "initial_instruction": SUMMARY_REPAIR_INSTRUCTION,
        "intent_schema": ContextCompactionIntent.model_json_schema(),
        "assessment_version": "compression-reliability.v2.1",
        "retrieval_profiles": {"A": "legacy_v1", "B0": "legacy_v1", "B1": "evidence_v1"},
        "exploration_policy": "bounded_v1",
        "scoring_version": "evidence_v1",
    }


def receipts_complete(state: Path, receipt: Path) -> bool:
    if not receipt.is_file() or not (state / "state.sqlite").is_file():
        return False
    try:
        rows = json.loads(receipt.read_text("utf-8"))["requests"]
        ids = [r["request_id"] for r in rows]
        if not ids or len(ids) != len(set(ids)) or any(r["state"] != "settled" for r in rows):
            return False
        with sqlite3.connect(f"file:{(state / 'state.sqlite').as_posix()}?mode=ro", uri=True) as db:
            for row in rows:
                stored = db.execute(
                    "SELECT response_json,status FROM provider_requests WHERE id=?",
                    (row["request_id"],),
                ).fetchone()
                if not stored:
                    return False
                if stored[0] and stored[1] in {"completed", "response_ready"}:
                    usage = ModelUsage.model_validate(json.loads(stored[0])["usage"])
                else:
                    attempts = db.execute(
                        "SELECT payload_json FROM provider_attempts WHERE provider_request_id=?",
                        (row["request_id"],),
                    ).fetchall()
                    if len(attempts) != 1 or row.get("outcome") not in {"failed", "interrupted"}:
                        return False
                    attempt = json.loads(attempts[0][0])
                    if (
                        attempt.get("status") not in {"failed", "cancelled", "interrupted"}
                        or attempt.get("usage_conflict")
                        or attempt.get("usage_status") != "reported"
                    ):
                        return False
                    usage = ModelUsage.model_validate(attempt["usage"])
                if (
                    usage.input_tokens_reported is not True
                    or usage.output_tokens_reported is not True
                    or not usage.usage_consistent
                    or usage != ModelUsage.model_validate(row["usage"])
                ):
                    return False
        return True
    except (OSError, ValueError, KeyError, sqlite3.Error):
        return False


def compression_diagnostics(path):
    events = EventLogger(path).read()
    usages = [e.data for e in events if e.type == "context.compression.usage"]
    parts = Counter(x.get("compression_part") or "full" for x in usages)
    attempted = Counter()
    prepared = {
        e.data.get("request_id") for e in events if e.type == "context.compression.repair_prepared"
    }
    committed = {
        e.data.get("request_id")
        for e in events
        if e.type == "context.compression.usage" and e.data.get("compression_part") == "repair"
    }
    published = {
        e.data.get("accepted_response_ref", "").removeprefix("provider-response:")
        for e in events
        if e.type == "context.layered_compression.completed"
    }
    state = Path(path).with_name("state.sqlite")
    if state.is_file():
        with sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True) as conn:
            request_parts = dict(
                conn.execute(
                    "SELECT id, compression_part FROM provider_requests "
                    "WHERE purpose = 'epoch_compression'"
                )
            )
        # An intent may be prepared but never sent. Count actual attempt events,
        # including failures that produced no context.compression.usage event.
        sent = {e.data.get("request_id") for e in events if e.type == "provider.attempt.started"}
        attempted.update(request_parts[r] or "full" for r in sent if r in request_parts)
        prepared.update(r for r, part in request_parts.items() if part == "repair")
    return {
        "requests_by_part": dict(attempted),
        "committed_usage_by_part": dict(parts),
        "attempt_evidence_available": state.is_file(),
        "repair": attempted["repair"],
        "repair_prepared": len(prepared),
        "repair_attempted": attempted["repair"],
        "repair_committed": parts["repair"],
        "repair_published": len(committed & published),
        "repair_without_committed_usage": max(0, attempted["repair"] - parts["repair"]),
        "validation": [e.data for e in events if e.type == "context.compression.validation"],
        "failures": [e.data for e in events if e.type == "context.compression.failed"],
        "usage": usages,
    }


def verify(root: Path, authorization: dict, *, check_only=False) -> tuple:
    if authorization.get("revision") in TIERED_REVISIONS:
        from benchmarks.tiered_compaction_experiment import verify as verify_tiered

        return verify_tiered(root, authorization, check_only=check_only)
    if authorization.get("revision") not in {
        "retrieval-improvement-deepseek-cny-v1",
        "retrieval-improvement-deepseek-cny-v2",
        "retrieval-improvement-deepseek-cny-v3",
    }:
        raise ValueError("unknown protocol revision")
    v3 = authorization.get("revision") == "retrieval-improvement-deepseek-cny-v3"
    v2 = v3 or authorization.get("revision") == "retrieval-improvement-deepseek-cny-v2"
    stage = authorization.get("stage")
    approved = authorization.get("authorization") == "approved"
    if v3:
        from benchmarks.post_stability_common import read, verified_ref, verify_lock, verify_review

        lock = verify_lock(root, authorization)
        if stage == "E1a":
            previous = verified_ref(root, authorization["D0_summary"])
            diagnostic = read(previous)
            if (
                diagnostic.get("protocol_lock_sha256") != authorization["protocol_lock"]["sha256"]
                or not diagnostic.get("capacity_gate")
                or not diagnostic.get("schedule_complete")
                or diagnostic.get("api_requests") != 3
                or diagnostic.get("unknown_cases")
            ):
                raise ValueError("D0 gate not passed")
            verify_review(
                root,
                authorization["D0_review"],
                lock_sha256=authorization["protocol_lock"]["sha256"],
                summary_sha256=authorization["D0_summary"]["sha256"],
            )
        elif stage == "E1b":
            previous = root / ".patchloop" / authorization["revision"] / "E1a/summary.json"
            previous_summary = read(previous)
            if previous_summary.get("protocol_lock_sha256") != authorization["protocol_lock"][
                "sha256"
            ] or not previous_summary.get("real_compaction_publication_coverage"):
                raise ValueError("E1a actual publication gate not passed")
        if authorization.get("parent_ledger") != lock["parent_ledger"]:
            raise ValueError("v3 parent differs from protocol lock")
    if v2:
        if authorization.get("compression_policy") != "summary_repair_v1":
            raise ValueError("v2 requires the frozen repair policy")
        if authorization.get("protocol") != compression_protocol():
            raise ValueError("compression protocol changed")
        parent = authorization["parent_ledger"]
        path = root / parent["path"]
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("parent outside project")
        if hashlib.sha256(path.read_bytes()).hexdigest() != parent["sha256"]:
            raise ValueError("parent ledger changed")
        account = json.loads(path.read_text("utf-8"))
        if Decimal(account["limit_cny"]) != 25 or any(
            e["state"] == "reserved" for e in account["entries"].values()
        ):
            raise ValueError("parent budget unresolved")
        shared = root / ".patchloop" / authorization["revision"] / "ledger-cny.json"
        current = json.loads(shared.read_text("utf-8")) if shared.exists() else account
        if shared.exists() and (
            current.get("imported_parent") != parent
            or any(current["entries"].get(k) != v for k, v in account["entries"].items())
        ):
            raise ValueError("continuous budget lost its parent entries")
        occupied = sum(
            (
                Decimal(e["cost_cny"] if e["state"] == "settled" else e["cap_cny"])
                for e in current["entries"].values()
            ),
            Decimal(0),
        )
        if occupied > 25 or occupied < 0:
            raise ValueError("invalid continuous budget")
        if check_only and 25 - occupied < Decimal("2.75"):
            raise ValueError("remaining budget cannot reserve next trial")
        regression = authorization["regression"]
        path = root / regression["path"]
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("regression outside project")
        if hashlib.sha256(path.read_bytes()).hexdigest() != regression["sha256"]:
            raise ValueError("regression report changed")
        import xml.etree.ElementTree as ET

        suites = list(ET.parse(path).getroot().iter("testsuite"))
        if not suites or any(int(x.get("failures", 0)) or int(x.get("errors", 0)) for x in suites):
            raise ValueError("regression not passed")
        if not authorization.get("authorization_basis") and approved:
            raise ValueError("v2 requires its own execution authorization")
        if stage == "E1b":
            previous = root / ".patchloop" / authorization["revision"] / "E1a/summary.json"
            if hashlib.sha256(previous.read_bytes()).hexdigest() != authorization.get(
                "E1a_summary_sha256"
            ):
                raise ValueError("E1a summary changed")
            previous_summary = json.loads(previous.read_text("utf-8"))
            if not previous_summary.get("stage_gate"):
                review_record = authorization.get("E1a_review", {})
                review_path = root / review_record.get("path", "missing-review.json")
                if (
                    not review_path.is_file()
                    or not review_path.resolve().is_relative_to(root.resolve())
                    or hashlib.sha256(review_path.read_bytes()).hexdigest()
                    != review_record.get("sha256")
                ):
                    raise ValueError("E1a gate not passed; semantic review required")
                review = json.loads(review_path.read_text("utf-8"))
                required = (
                    previous_summary.get("schedule_complete")
                    and previous_summary.get("runtime_reliability_gate")
                    and previous_summary.get("scorable_gate")
                )
                previous_rows = json.loads(previous.with_name("results.json").read_text("utf-8"))
                repairs = {
                    u["request_id"]
                    for row in previous_rows
                    for u in row.get("compression_diagnostics", {}).get("usage", [])
                    if u.get("compression_part") == "repair"
                }
                reviewed = review.get("repairs", [])
                if (
                    not required
                    or review.get("summary_sha256") != authorization["E1a_summary_sha256"]
                    or review.get("source_sha256") != authorization["source_sha256"]
                    or len(reviewed) != len(repairs)
                    or {r["request_id"] for r in reviewed} != repairs
                    or not all(
                        r.get("constraints_preserved")
                        and r.get("uncertainty_preserved")
                        and r.get("unfinished_preserved")
                        and r.get("no_false_test_success")
                        and r.get("evidence")
                        for r in reviewed
                    )
                ):
                    raise ValueError("E1a semantic review incomplete")

    if (
        not (
            approved or (v2 and check_only and authorization.get("authorization") == "not_granted")
        )
        or authorization.get("currency") != "CNY"
        or stage not in ({"E1a", "E1b"} if v2 else {"E1a"})
        or Decimal(authorization["batch_cap_cny"]) != Decimal(25)
        or Decimal(authorization["per_trial_cap_cny"]) != Decimal("2.75")
        or authorization.get("rates_per_million") != CNY_RATES
        or authorization.get("concurrency") != 1
    ):
        raise ValueError("authorization does not match the CNY E1a protocol")
    if v3:
        from benchmarks.post_stability_common import source_digest as execution_source_digest
    else:
        execution_source_digest = source_digest
    if execution_source_digest(root) != authorization["source_sha256"]:
        raise ValueError("source changed after authorization freeze")
    public = root / "benchmarks/retrieval_experiment"
    for name, digest in authorization["input_sha256"].items():
        if name not in {"manifest.json", "agent_tasks.json"}:
            raise ValueError("unexpected experiment input")
        if hashlib.sha256((public / name).read_bytes()).hexdigest() != digest:
            raise ValueError("frozen experiment input changed")
    tasks = {t["id"]: t for t in json.loads((public / "agent_tasks.json").read_text("utf-8"))}
    trials = authorization["trials"]
    expected = (
        {
            (t["task_id"], t["arm"])
            for t in draft_schedule(list(tasks.values()))["schedule"]
            if t["stage"] == stage
        }
        if v2
        else {
            (task, arm)
            for task in ("agent-d01", "agent-p01", "agent-r01")
            for arm in ("A", "B0", "B1")
        }
    )
    if (
        len(trials) != 9
        or {(t["task_id"], t["arm"]) for t in trials} != expected
        or any(t["repeat"] != 1 or t["stage"] != stage for t in trials)
    ):
        raise ValueError("schedule differs from the approved nine trials")
    if v3 and trials != [
        t for t in draft_schedule(list(tasks.values()))["schedule"] if t["stage"] == stage
    ]:
        raise ValueError("ordered v3 schedule differs")
    binding = ProfileResolver().resolve("deepseek", config_path=root / "providers.toml")
    if (
        binding.model_dump(mode="json") != authorization["binding"]
        or binding.transport.max_retries != 0
        or binding.model != "deepseek-flash"
    ):
        raise ValueError("provider binding changed")
    budget = TaskBudget.model_validate(authorization["budget"])
    required = {
        "max_steps": 16,
        "max_seconds": 600,
        "max_logical_tool_calls": 40,
        "max_context_tokens": 64000,
        "max_input_tokens": 1100000,
        "max_output_tokens": 32000,
        "max_tool_output_chars": 16000,
        "max_cost_usd": 1.5,
    }
    if any(getattr(budget, k) != v for k, v in required.items()):
        raise ValueError("task budget differs from frozen operating limits")
    records = {
        r["repository_id"]: r
        for r in json.loads((public / "manifest.json").read_text("utf-8"))["repositories"]
    }
    for task_id, _ in expected:
        task = tasks[task_id]
        corpus = root / ".patchloop/retrieval_experiment/corpora" / task["repository_id"]
        if (
            task["split"] != "development"
            or repository_tree_sha256(corpus) != records[task["repository_id"]]["corpus_sha256"]
        ):
            raise ValueError("development corpus drift")
    return binding, budget, tasks, records


def run(root: Path, authorization_path: Path, *, check_only=False) -> dict:
    if (
        json.loads(authorization_path.read_text(encoding="utf-8")).get("revision")
        in TIERED_REVISIONS
    ):
        from benchmarks.tiered_compaction_experiment import run as run_tiered

        return run_tiered(root, authorization_path, check_only=check_only)
    authorization = json.loads(authorization_path.read_text("utf-8"))
    binding, budget, tasks, records = (
        verify(root, authorization, check_only=True) if check_only else verify(root, authorization)
    )
    if check_only:
        return {
            "verified": True,
            "paid_calls": 0,
            "offpeak": offpeak_window(datetime.now(UTC), 240),
        }
    revision = authorization.get("revision", "retrieval-improvement-deepseek-cny-v1")
    output = root / ".patchloop" / revision / authorization["stage"]
    output.mkdir(parents=True, exist_ok=True)
    process_lock = output.parent / "batch.lock"
    process_lock.open("x").close()
    try:
        if revision == "retrieval-improvement-deepseek-cny-v3":
            verify(root, authorization)
        return _run_locked(root, output, authorization, binding, budget, tasks, records)
    finally:
        process_lock.unlink()


def evidence_identity_errors(corpus: Path, state: Path) -> int:
    events = [event.model_dump(mode="json") for event in EventLogger(state / "trace.jsonl").read()]
    visible, _ = committed_visibility(events)
    errors = 0
    for event in visible:
        data = event.get("data", {})
        if data.get("call", {}).get("name") != "search_code":
            continue
        result = data.get("result", {})
        if not result.get("success"):
            continue
        try:
            errors += identity_errors(corpus, json.loads(result["output"]))
        except (OSError, ValueError, KeyError, TypeError):
            errors += 1
    return errors


def _run_locked(root, output, authorization, binding, budget, tasks, records):
    v3 = authorization.get("revision") == "retrieval-improvement-deepseek-cny-v3"
    v2 = v3 or authorization.get("revision") == "retrieval-improvement-deepseek-cny-v2"
    stage = authorization.get("stage", "E1a")
    ledger_path = output.parent / "ledger-cny.json" if v2 else output / "ledger-cny.json"
    ledger = EvaluationBudgetLedger(ledger_path, 25, currency="CNY", allow_unknown=True)
    if v2 and not ledger.path.exists():
        parent = authorization["parent_ledger"]
        account = json.loads((root / parent["path"]).read_text("utf-8"))
        write_json(ledger.path, {**account, "imported_parent": parent})
    if v2:
        account = json.loads(ledger.path.read_text("utf-8"))
        if account.get("imported_parent") != authorization["parent_ledger"]:
            raise ValueError("budget parent mismatch")
    if not ledger.path.exists():
        # Charge the earlier service probe conservatively at peak CNY rates.
        prior = Decimal(authorization["preflight_cost_cny_upper_bound"])
        if not 0 <= prior <= Decimal("0.01"):
            raise ValueError("invalid service preflight reservation")
        ledger.reserve("service-preflight", 0.01)
        ledger.settle("service-preflight", prior, usage_known=True)
    old = json.loads(ledger.path.read_text("utf-8"))
    if any(e["state"] == "reserved" for e in old["entries"].values()):
        raise ValueError("unfinished reservation: audit without rerunning the trial")
    rows_path = output / "results.json"
    rows = json.loads(rows_path.read_text("utf-8")) if rows_path.exists() else []
    completed = {row["identity"] for row in rows}
    stage_entries = (
        {
            identity
            for identity in old["entries"]
            if identity.startswith(f"{'ds3' if v3 else 'ds2'}-{stage}-")
        }
        if v2
        else set(old["entries"]) - {"service-preflight"}
    )
    if stage_entries != completed:
        raise ValueError("result/ledger disagreement: audit without replay")
    previous_auth = output / "authorization.json"
    if previous_auth.exists() and json.loads(previous_auth.read_text("utf-8")) != authorization:
        raise ValueError("authorization changed during a batch")
    write_json(previous_auth, authorization)
    write_json(rows_path, rows)
    # stdin carries only the selected key; it is never written to disk or exported.
    credential = SecretStr(json.load(sys.stdin)["key"])
    provider = ProviderFactory().create(
        binding, HttpxTransport(binding.base_url, credential=credential, config=binding.transport)
    )
    stop = None
    for item in authorization["trials"]:
        identity = trial_identity(item, v2=v2, v3=v3)
        if identity in completed:
            continue
        history = rows
        if v3 and stage == "E1b":
            history = [*json.loads((output.parent / "E1a/results.json").read_text("utf-8")), *rows]
        attempts = [{"failure": row.get("batch_failure")} for row in history]
        if v3 and any(
            r["task_id"] == item["task_id"] and not r.get("usage_known") for r in history
        ):
            continue  # Never send another arm of a task with unknown usage.
        account = json.loads(ledger.path.read_text("utf-8"))
        occupied = sum(
            (
                Decimal(e["cost_cny"] if e["state"] == "settled" else e["cap_cny"])
                for e in account["entries"].values()
            ),
            Decimal(0),
        )
        stop = batch_gate(attempts, Decimal(25) - occupied, Decimal("2.75"))
        if stop != "next_unstarted_trial":
            break
        if not offpeak_window(datetime.now(UTC), 240):
            stop = "offpeak_window_too_short"
            break
        task = tasks[item["task_id"]]
        corpus = root / ".patchloop/retrieval_experiment/corpora" / task["repository_id"]
        digest = records[task["repository_id"]]["corpus_sha256"]
        if repository_tree_sha256(corpus) != digest:
            stop = "corpus_drift"
            break
        ledger.reserve(identity, Decimal("2.75"))
        state = output / identity
        receipt = output / "receipts" / f"{identity}.json"
        guarded = CnyTrialProvider(provider, binding, Decimal("2.75"), receipt)
        started = perf_counter()
        print(f"START {identity}", flush=True)
        try:
            result = run_agent_trial(
                guarded,
                arm=item["arm"],
                corpus=corpus,
                cache_directory=root / ".patchloop/retrieval_experiment/index",
                corpus_sha256=digest,
                state_directory=state,
                task_id=identity,
                prompt=task["prompt"],
                binding=binding,
                budget=budget,
                exploration_policy="bounded_v1",
                **({"compression_policy": "summary_repair_v1"} if v2 else {}),
            )
            drift = repository_tree_sha256(corpus) != digest
            row = _result_row(
                result,
                task["id"],
                1,
                item["arm"],
                state,
                (perf_counter() - started) * 1000,
                repair=True,
                corpus_drift=drift,
            )
            known = row["usage_known"] and not guarded.unknown
            attribution = row["failure_attribution"]
            fatal = attribution in {
                "state_consistency",
                "local_admission_mismatch",
                "uncontrolled_compression",
            }
            identity_faults = evidence_identity_errors(corpus, state)
            row["evidence_identity_errors"] = identity_faults
            failure = (
                "corpus_drift"
                if drift
                else "identity_corruption"
                if identity_faults
                else "state_consistency"
                if fatal
                else "unknown_usage"
                if not known
                else "infrastructure"
                if attribution == "infrastructure_failure"
                else None
            )
        except Exception as exc:
            known = False
            failure = "state_consistency" if isinstance(exc, ValueError) else "infrastructure"
            row = {
                "task_id": task["id"],
                "arm": item["arm"],
                "repeat": 1,
                "status": "infrastructure_failure",
                "exception_type": type(exc).__name__,
                "state_directory": str(state),
                "usage_known": False,
                "scorable_answer": False,
            }
        if v2 and "result" in locals() and row.get("status") != "infrastructure_failure":
            assessment = assess_trial(
                result,
                state / "trace.jsonl",
                receipts_complete=receipts_complete(state, receipt) and known,
                evidence_identity_errors=row.get("evidence_identity_errors", 0),
                corpus_drift=drift,
            )
            if not known and assessment.failure_category != "internal":
                assessment = assessment.model_copy(
                    update={
                        "failure_category": "unknown_usage",
                        "runtime_reliability_ok": None,
                        "reason_code": "unknown_usage",
                    }
                )
            row["assessment"] = assessment.model_dump()
            failure = (
                None
                if assessment.failure_category in {"none", "quality", "resource"}
                else assessment.failure_category
            )
            row["compression_diagnostics"] = compression_diagnostics(state / "trace.jsonl")
        elif v2:
            row["assessment"] = {
                "failure_category": failure,
                "runtime_reliability_ok": None,
                "scorable": False,
                "stop_batch": failure == "state_consistency",
                "reason_code": row.get("exception_type", "unknown"),
            }
        ledger.settle(identity, guarded.spent, usage_known=known)
        # Retain Runtime USD diagnostics under an explicit auxiliary name, never CNY labels.
        if "cost_usd" in row:
            row["runtime_auxiliary_cost_usd"] = row.pop("cost_usd")
        row.update(
            identity=identity,
            currency="CNY",
            cost_cny=str(guarded.spent) if known else None,
            cap_cny="2.75",
            batch_failure=failure,
            stop_batch=failure
            in {"state_consistency", "corpus_drift", "identity_corruption", "internal"},
            blocked_reason=guarded.blocked_reason,
        )
        rows.append(row)
        write_json(rows_path, rows)
        print(f"DONE {identity}: {row['status']}; CNY={row['cost_cny']}", flush=True)
        if row["stop_batch"] or guarded.blocked_reason:
            stop = failure or guarded.blocked_reason
            break
    counts = Counter(row["arm"] for row in rows if row.get("scorable_answer"))
    summary = {
        "revision": "retrieval-improvement-deepseek-cny-v1",
        "stage": "E1a",
        "attempted": len(rows),
        "completed_schedule": len(rows) == 9,
        "stop_reason": None if len(rows) == 9 else stop,
        "scorable_by_arm": {arm: counts[arm] for arm in ("A", "B0", "B1")},
        "minimum_scorable_gate": len(rows) == 9 and all(counts[a] >= 2 for a in ("A", "B0", "B1")),
        "reliability_gate": not any(row.get("stop_batch") for row in rows),
        "E1b_authorized": False,
        "E2_authorized": False,
        "currency": "CNY",
        "ledger": json.loads(ledger.path.read_text("utf-8")),
    }
    if v2:
        assessed_rows = rows
        expected_ids = [trial_identity(t, v2=True, v3=v3) for t in authorization["trials"]]
        if stage == "E1b":
            previous_rows = json.loads((output.parent / "E1a/results.json").read_text("utf-8"))
            assessed_rows = [*previous_rows, *rows]
            expected_ids = [*[r["identity"] for r in previous_rows], *expected_ids]
        summary.update(
            revision=authorization["revision"],
            stage=stage,
            **stage_assessment(
                assessed_rows,
                expected_ids,
                threshold=2 if stage == "E1a" else 5,
                quality_gate=True if stage == "E1a" else None,
            ),
        )
        summary["reliability_gate"] = summary["runtime_reliability_gate"]
        summary["quality_status"] = (
            "not_applicable_E1a" if stage == "E1a" else "pending_blind_review"
        )
        summary["real_repair_coverage"] = any(
            r.get("compression_diagnostics", {}).get("repair", 0) for r in rows
        )
        summary["repair_semantic_review"] = (
            "pending" if summary["real_repair_coverage"] else "not_applicable"
        )
        if summary["real_repair_coverage"]:
            summary["stage_gate"] = False  # Explicit review record is required before E1b.
        if v3:
            summary["protocol_lock_sha256"] = authorization["protocol_lock"]["sha256"]
            summary["real_compaction_publication_coverage"] = any(
                any(
                    e.type == "context.layered_compression.completed"
                    for e in EventLogger(Path(r["state_directory"]) / "trace.jsonl").read()
                )
                for r in rows
            )
            if not summary["real_compaction_publication_coverage"]:
                summary["stage_gate"] = False
    write_json(output / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--authorization", type=Path, required=True)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.root.resolve(), args.authorization, check_only=args.check_only)))
