"""Run explicitly authorized v3 or tiered diagnostics without an Agent tool loop."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import SecretStr

from benchmarks.post_stability_common import (
    REVISION,
    TIERED_REVISIONS,
    account,
    digest,
    output_root,
    publication,
    read,
    verified_ref,
    verify_lock,
)
from benchmarks.prepare_post_stability_experiment import RecordingProvider, capture_repair
from patchloop.context.compaction import check_publication
from patchloop.context.models import ContextCompactionIntent
from patchloop.domain import Task
from patchloop.evaluation.retrieval_cny import CNY_RATES, CnyTrialProvider, offpeak_window
from patchloop.evaluation.swebench import EvaluationBudgetLedger, write_json
from patchloop.providers.base import ModelResponse, ProviderRequest
from patchloop.providers.chat import ChatCompletionsAdapter
from patchloop.providers.config import ProfileResolver
from patchloop.providers.context_budget import admit_context, context_safety_units
from patchloop.providers.contracts import ProviderError
from patchloop.providers.factory import ProviderFactory
from patchloop.providers.transport import HttpxTransport
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext, ToolGateway


def make_repair(fixture, response, binding):
    builder, kwargs = publication(fixture, binding)
    runtime = AgentRuntime(RecordingProvider(binding), ToolGateway(ToolContext(Path.cwd()), []))
    runtime._emit = lambda *a, **kw: None
    original = ProviderRequest.model_validate(fixture["full_request"])
    task = Task.model_validate(fixture["task"])
    intent = ContextCompactionIntent.model_validate(fixture["intent"])
    request = capture_repair(runtime, task, intent, original, response, builder, kwargs)
    request = request.model_copy(
        update={
            "request_id": "ds3-D0-03-"
            + digest(
                {
                    "request": request.model_dump(mode="json", exclude={"request_id"}),
                    "response_sha256": digest(response.model_dump(mode="json")),
                }
            ),
            "task_id": "ds3-D0-03",
        }
    )
    return request


def validate_response(number, response, fixture, binding):
    if response.tool_calls or response.finish_reason != "stop":
        return {"passed": False, "reason": "unexpected_tools_or_termination"}
    if number == 1:
        return {
            "passed": response.content.strip() == "PATCHLOOP_DIAG_OK",
            "reason": "exact_short_response",
        }
    builder, kwargs = publication(fixture, binding)
    try:
        measured, candidate = check_publication(builder, response.content, **kwargs)
    except ValueError:
        return {"passed": False, "reason": "summary_schema_invalid"}
    within = measured.reason_code == "within_budget"
    repairable = number == 2 and measured.reason_code == "summary_capacity_exceeded"
    return {
        "passed": within or repairable,
        "publishable": within,
        "repairable": repairable,
        "reason": measured.reason_code,
        "measurement": measured.model_dump(exclude={"normalized_summary"}),
        "publication_decision": candidate.decision.model_dump(mode="json"),
        "runtime_checkpoint": False,
    }


def verify(root, auth, *, check_only):
    if auth.get("revision") != REVISION or auth.get("stage") != "D0":
        raise ValueError("unsupported diagnostic revision or stage")
    if auth.get("authorization") != "approved" and not (
        check_only and auth.get("authorization") == "not_granted"
    ):
        raise ValueError("D0 execution authorization missing")
    if auth.get("authorization") == "approved" and not auth.get("authorization_basis"):
        raise ValueError("D0 explicit authorization basis missing")
    lock = verify_lock(root, auth)
    if (
        auth.get("currency") != "CNY"
        or auth.get("batch_cap_cny") != "25"
        or auth.get("per_trial_cap_cny") != "2.75"
        or auth.get("concurrency") != 1
        or auth.get("rates_per_million") != CNY_RATES
    ):
        raise ValueError("D0 budget or rates differ")
    binding = ProfileResolver().resolve("deepseek", config_path=root / "providers.toml")
    if binding.model_dump(mode="json") != lock["binding"] or auth["binding"] != lock["binding"]:
        raise ValueError("D0 binding changed")
    fixture = read(verified_ref(root, lock["artifacts"]["fixture"]))
    for key in ("short_request", "full_request", "fallback_repair_request"):
        request = ProviderRequest.model_validate(fixture[key])
        if not admit_context(
            request, binding, task_input_limit=64000, safety_units=context_safety_units(binding)
        ).fits:
            raise ValueError("D0 shared admission failed")
        ChatCompletionsAdapter(binding.dialect).encode(request, binding)
    # Both pre-registered repair source branches use the same current Runtime template.
    make_repair(fixture, ModelResponse.model_validate(fixture["fallback_response"]), binding)
    return lock, fixture, binding


def run(root, authorization_path, *, check_only=False, provider=None, resume=False):
    framework_auth = read(authorization_path)
    if framework_auth.get("revision") == "compaction-framework-v1":
        from benchmarks.window_v2_experiment import run as run_framework

        return run_framework(
            root, framework_auth, check_only=check_only, provider=provider, resume=resume
        )
    auth = read(authorization_path)
    if auth.get("revision") in TIERED_REVISIONS:
        from benchmarks.tiered_compaction_experiment import run as run_tiered

        return run_tiered(root, authorization_path, check_only=check_only, provider=provider)
    lock, fixture, binding = verify(root, auth, check_only=check_only)
    out = output_root(root)
    stage = out / "D0"
    if check_only:
        _, remaining = account(root, lock["parent_ledger"])
        if remaining < Decimal("2.75"):
            raise ValueError("budget cannot reserve next diagnostic")
        return {"verified": True, "paid_calls": 0, "remaining_cny": str(remaining)}
    process_lock = out / "batch.lock"
    process_lock.open("x").close()
    try:
        # Reverify inside the shared lock, before creating a transport or reading credentials.
        lock, fixture, binding = verify(root, auth, check_only=False)
        return _run_locked(root, stage, auth, lock, fixture, binding, provider)
    finally:
        process_lock.unlink()


def _run_locked(root, stage, auth, lock, fixture, binding, provider):
    ledger_path = stage.parent / "ledger-cny.json"
    if not ledger_path.exists():
        parent = lock["parent_ledger"]
        write_json(ledger_path, {**read(verified_ref(root, parent)), "imported_parent": parent})
    ledger = EvaluationBudgetLedger(ledger_path, 25, currency="CNY", allow_unknown=True)
    rows_path = stage / "results.json"
    rows = read(rows_path) if rows_path.exists() else []
    current, _ = account(root, lock["parent_ledger"])
    ids = {f"ds3-D0-{i:02}" for i in (1, 2, 3)}
    entries = set(current["entries"]) & ids
    if entries != {row["identity"] for row in rows}:
        raise ValueError("D0 result/ledger disagreement: audit without replay")
    for row in rows:
        case = stage / row["identity"]
        if digest(read(case / "result.json")) != digest(row):
            raise ValueError("diagnostic receipt/result disagreement")
        receipt = read(case / "receipt.json")
        if (
            len(receipt["requests"]) != 1
            or receipt["requests"][0]["request_id"] != row["request_id"]
        ):
            raise ValueError("diagnostic request identity corrupted")
    if (stage / "summary.json").exists():
        summary = read(stage / "summary.json")
        if summary.get("protocol_lock_sha256") != auth["protocol_lock"]["sha256"]:
            raise ValueError("diagnostic summary lock mismatch")
        return summary
    if any(not row["passed"] for row in rows):
        return save_summary(stage, auth, rows, "prior_diagnostic_failed")
    if provider is None:
        credential = SecretStr(json.load(sys.stdin)["key"])
        provider = ProviderFactory().create(
            binding,
            HttpxTransport(
                binding.base_url,
                credential=credential,
                config=binding.transport,
            ),
        )
    stop = None
    for number in (1, 2, 3):
        identity = f"ds3-D0-{number:02}"
        if identity in entries:
            continue
        _, remaining = account(root, lock["parent_ledger"])
        if remaining < Decimal("2.75"):
            stop = "stop_budget"
            break
        if not offpeak_window(datetime.now(UTC), 240):
            stop = "offpeak_window_too_short"
            break
        case = stage / identity
        case.mkdir(parents=True, exist_ok=True)
        frozen_path = case / "input.json"
        if frozen_path.exists():
            frozen = read(frozen_path)
            request = ProviderRequest.model_validate(frozen["request"])
        else:
            selected = "fixed"
            response_hash = None
            if number == 3:
                previous = rows[-1]
                if previous.get("repairable"):
                    selected_response = ModelResponse.model_validate(
                        read(stage / "ds3-D0-02/response.json")
                    )
                    selected = "D0-02"
                    request = make_repair(fixture, selected_response, binding)
                else:
                    selected_response = ModelResponse.model_validate(fixture["fallback_response"])
                    selected = "historical_fallback"
                    request = ProviderRequest.model_validate(fixture["fallback_repair_request"])
                response_hash = digest(selected_response.model_dump(mode="json"))
                write_json(case / "repair-source.json", selected_response.model_dump(mode="json"))
            else:
                request = ProviderRequest.model_validate(
                    fixture["short_request" if number == 1 else "full_request"]
                )
            encoded = ChatCompletionsAdapter(binding.dialect).encode(request, binding)
            frozen = {
                "request": request.model_dump(mode="json"),
                "payload_sha256": digest(encoded.body),
                "selected_source": selected,
                "response_sha256": response_hash,
                "input_sha256": digest(request.model_dump(mode="json")),
            }
            write_json(frozen_path, frozen)
        if digest(request.model_dump(mode="json")) != frozen["input_sha256"]:
            raise ValueError("frozen diagnostic input changed")
        events = []

        def observe(event, events=events, case=case):
            events.append(event.model_dump(mode="json"))
            write_json(case / "events.json", events)

        ledger.reserve(identity, Decimal("2.75"))
        guarded = CnyTrialProvider(provider, binding, Decimal("2.75"), case / "receipt.json")
        result = {
            "identity": identity,
            "request_id": request.request_id,
            "input_sha256": frozen["input_sha256"],
            "passed": False,
            "selected_source": frozen["selected_source"],
            "runtime_checkpoint": False,
        }
        try:
            response = guarded.complete_request(request, on_event=observe)
            write_json(case / "response.json", response.model_dump(mode="json"))
            result.update(validate_response(number, response, fixture, binding))
            result.update(
                finish_reason=response.finish_reason,
                response_sha256=digest(response.model_dump(mode="json")),
            )
        except Exception as exc:
            result.update(reason="provider_or_local_failure", error_type=type(exc).__name__)
            if isinstance(exc, ProviderError):
                result.update(
                    error_kind=exc.kind.value,
                    **{
                        k: exc.details[k]
                        for k in (
                            "finish_reason",
                            "response_status",
                            "incomplete_reason",
                            "usage_conflict",
                        )
                        if k in exc.details
                    },
                )
        known = (
            bool(guarded.requests)
            and not guarded.unknown
            and all(r["state"] == "settled" for r in guarded.requests)
        )
        result.update(
            usage_known=known,
            cost_cny=str(guarded.spent) if known else None,
            actually_sent=any(e["type"] == "attempt_started" for e in events),
            attempted_requests=len(guarded.requests),
        )
        result["passed"] = result["passed"] and known
        write_json(case / "result.json", result)
        ledger.settle(identity, guarded.spent, usage_known=known)
        rows.append(result)
        write_json(rows_path, rows)
        print(f"D0 {identity}: {result.get('reason')}; CNY={result['cost_cny']}", flush=True)
        if not result["passed"]:
            stop = result.get("reason", "diagnostic_failed")
            break
    return save_summary(stage, auth, rows, stop)


def save_summary(stage, auth, rows, stop):
    complete = len(rows) == 3
    capacity_gate = complete and all(r["passed"] for r in rows)
    summary = {
        "revision": REVISION,
        "stage": "D0",
        "attempted": len(rows),
        "api_requests": sum(r["attempted_requests"] for r in rows),
        "protocol_lock_sha256": auth["protocol_lock"]["sha256"],
        "schedule_complete": complete,
        "capacity_gate": capacity_gate,
        "stage_gate": False,
        "semantic_review": "pending" if capacity_gate else "not_eligible",
        "stop_reason": stop,
        "results_sha256": digest(rows),
        "known_cost_cny": str(sum((Decimal(r["cost_cny"] or "0") for r in rows), Decimal(0))),
        "unknown_cases": [r["identity"] for r in rows if not r["usage_known"]],
        "evidence_scope": "Provider and publication candidate; no Runtime epoch checkpoint",
    }
    write_json(stage / "summary.json", summary)
    return summary


if __name__ == "__main__":
    from benchmarks.window_v2_experiment import add_framework_arguments, framework_cli_preflight

    parser = argparse.ArgumentParser(description=__doc__)
    add_framework_arguments(parser)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--authorization", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    if args.framework_profile:
        if args.framework_manifest:
            from benchmarks.framework_execution import run as run_framework

            if not args.check_only and args.authorization is None:
                parser.error("framework execution requires --authorization")
            if any(
                (
                    args.framework_source,
                    args.framework_binding,
                    args.framework_lock,
                    args.framework_configuration,
                )
            ):
                parser.error("manifest execution cannot override its frozen inputs")
            result = run_framework(
                args.root.resolve(),
                read(args.framework_manifest),
                read(args.authorization) if args.authorization else None,
                check_only=args.check_only,
                resume=args.resume,
            )
        else:
            if not args.check_only:
                parser.error("framework execution requires --framework-manifest")
            result = framework_cli_preflight(parser, args, check_only=True)
    else:
        if args.authorization is None:
            parser.error("--authorization is required")
        result = run(
            args.root.resolve(), args.authorization, check_only=args.check_only, resume=args.resume
        )
    print(json.dumps(result))
