"""Rebuild diagnostic requests through the current Runtime, with no external transport."""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from contextlib import suppress
from pathlib import Path

from benchmarks.post_stability_common import (
    BASELINE,
    HISTORICAL_ID,
    REVISION,
    TIERED_REVISIONS,
    digest,
    inventory,
    output_root,
    read,
    ref,
    sha,
)
from benchmarks.run_retrieval_improvement_agent import compression_protocol
from patchloop.context.compaction import check_publication
from patchloop.context.engine import ContextEngine
from patchloop.context.layered_workflow import LayeredWorkflow
from patchloop.context.runtime_contracts import ContextRuntimeSnapshot
from patchloop.evaluation.retrieval_agent import build_gateway
from patchloop.evaluation.retrieval_cny import CNY_RATES
from patchloop.evaluation.retrieval_improvement import draft_schedule
from patchloop.evaluation.swebench import write_json
from patchloop.persistence import SQLiteStore
from patchloop.providers.base import ModelMessage, ModelResponse, ProviderRequest
from patchloop.providers.chat import ChatCompletionsAdapter
from patchloop.providers.config import ProfileResolver
from patchloop.providers.context_budget import admit_context, context_safety_units
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext


class Captured(BaseException):
    """Stop before sending; deliberately bypass Runtime's ordinary error recovery."""


class RecordingProvider:
    def __init__(self, binding):
        self.binding = binding

    def complete_request(self, *args, **kwargs):
        raise AssertionError("preparation cannot send a provider request")


def capture_repair(runtime, task, intent, original, response, builder, kwargs):
    runtime._assembly.context_service._pending_context_compaction = intent.model_copy(
        update={
            "repair_state": "unused",
            "repair_request": None,
            "repair_original_ref": None,
            "repair_input_fingerprint": None,
            "repair_measurement": None,
            "repair_stage": None,
            "accepted_response_ref": None,
        }
    )
    captured = []

    def record(_task, request):
        captured.append(request)
        raise Captured()

    runtime._assembly.context_service._request_model = record
    with suppress(Captured):
        runtime._assembly.context_service._validate_or_repair_summary(
            runtime._assembly.bridge.turn_input(task),
            response,
            original,
            "publication_capacity",
            builder,
            kwargs,
            original.max_output_tokens,
            lambda: None,
        )
    if len(captured) != 1 or captured[0].compression_part != "repair":
        raise ValueError("historical fallback did not construct exactly one repair")
    return captured[0]


def rebuild(root):
    old = root / ".patchloop/retrieval-improvement-deepseek-cny-v2/E1a/ds2-E1a-agent-p01-A"
    source = old / "state.sqlite"
    # Read the old DB exclusively with mode=ro, then use an independent temporary snapshot.
    with tempfile.TemporaryDirectory(prefix="patchloop-diag-") as tmp:
        copied = Path(tmp) / "state.sqlite"
        with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as src:
            with sqlite3.connect(copied) as dst:
                src.backup(dst)
            stored = src.execute(
                "SELECT response_json,response_sha256,input_digest "
                "FROM provider_requests WHERE id=?",
                (HISTORICAL_ID,),
            ).fetchone()
        src.close()
        dst.close()
        if not stored or not stored[0]:
            raise ValueError("missing historical full response")
        response = ModelResponse.model_validate_json(stored[0])
        store = SQLiteStore(copied)
        task = store.get_task("ds2-E1a-agent-p01-A")
        checkpoint = store.get_checkpoint(task.id)
        binding = ProfileResolver().resolve("deepseek", config_path=root / "providers.toml")
        task = task.model_copy(
            update={"execution": task.execution.model_copy(update={"provider": binding})}
        )
        corpus = root / ".patchloop/retrieval_experiment/corpora/patchloop"
        gateway = build_gateway(ToolContext(corpus), None, "A", Path(tmp) / "index", "offline")
        gateway.context.plan = checkpoint.plan
        gateway.context.requires_replan = checkpoint.requires_replan
        gateway.history = list(checkpoint.tool_history)
        runtime = AgentRuntime(RecordingProvider(binding), gateway, state_store=store)
        runtime._assembly.context_service.restore(
            runtime._assembly.bridge.turn_input(task),
            ContextRuntimeSnapshot.from_checkpoint_fields(checkpoint.model_dump()),
            gateway.specifications(),
        )
        runtime._assembly.writer.save_checkpoint = lambda *a, **kw: None
        runtime._assembly.model_calls.commit_response = lambda _id, value: value
        runtime._assembly.bind_context_preparation(task, checkpoint)
        intent = checkpoint.pending_context_compaction
        if intent is None or intent.request_id != HISTORICAL_ID or intent.mode != "full_source_v1":
            raise ValueError("historical source identity mismatch")
        # Clear the old pending identity in the temporary coordinator, never in old state.
        runtime._assembly.context_service._require_cache().fail_layered_compression("0" * 64)
        requests = []
        captured = {}

        def record_full(_task, request):
            requests.append(request)
            return response.model_copy(update={"request_id": request.request_id})

        def record_publication(_task, value, request, stage, builder, kwargs, limit, persist):
            captured.update(
                builder=builder,
                kwargs=kwargs,
                intent=runtime._assembly.context_service._pending_context_compaction,
            )
            raise Captured()

        runtime._assembly.context_service._request_model = record_full
        runtime._assembly.context_service._validate_or_repair_summary = record_publication
        with suppress(Captured):
            runtime._assembly.bind_context_preparation(task, checkpoint)
            runtime._assembly.bridge.prepare_window(
                task,
                checkpoint,
                list(checkpoint.messages),
                checkpoint.tool_specifications,
                ContextEngine(
                    max_tokens=task.budget.max_context_tokens,
                    max_tool_output_chars=16000,
                    recent_steps=3,
                ),
                replay=False,
                inputs=runtime._assembly.inputs,
            )
        if len(requests) != 1 or requests[0].compression_part or not captured:
            raise ValueError("current Runtime did not reconstruct a single full request")
        full = requests[0]
        # The new identity is derived from content and is unrelated to an old paid attempt.
        full = full.model_copy(
            update={
                "request_id": "ds3-D0-02-"
                + digest(full.model_dump(mode="json", exclude={"request_id"})),
                "task_id": "ds3-D0-02",
            }
        )
        builder, kwargs = captured["builder"], captured["kwargs"]
        new_intent = captured["intent"].model_copy(update={"request_id": full.request_id})
        runtime._assembly.context_service._validate_or_repair_summary = (
            LayeredWorkflow._validate_or_repair_summary.__get__(runtime._assembly.context_service)
        )
        repair = capture_repair(runtime, task, new_intent, full, response, builder, kwargs)
        repair = repair.model_copy(
            update={
                "request_id": "ds3-D0-03-"
                + digest(repair.model_dump(mode="json", exclude={"request_id"})),
                "task_id": "ds3-D0-03",
            }
        )
        # Recording transport: adapter encoding performs the original continuation replay checks.
        adapter = ChatCompletionsAdapter(binding.dialect)
        admissions = {}
        for name, request in (("full", full), ("historical_repair", repair)):
            admission = admit_context(
                request, binding, task_input_limit=64000, safety_units=context_safety_units(binding)
            )
            if not admission.fits:
                raise ValueError(f"{name} cannot be admitted")
            admissions[name] = admission.model_dump(mode="json")
            adapter.encode(request, binding)
        fallback_measure, _ = check_publication(builder, response.content, **kwargs)
        if fallback_measure.reason_code != "summary_capacity_exceeded":
            raise ValueError("historical fallback no longer has the registered repairable overflow")
        serialized_kwargs = {
            **kwargs,
            "messages": [m.model_dump(mode="json") for m in kwargs["messages"]],
            "tools": [t.model_dump(mode="json") for t in kwargs["tools"]],
            "state": kwargs["state"].model_dump(mode="json"),
            "notes": [n.model_dump(mode="json") for n in kwargs["notes"]],
        }
        fixture = {
            "full_request": full.model_dump(mode="json"),
            "fallback_response": response.model_dump(mode="json"),
            "fallback_repair_request": repair.model_dump(mode="json"),
            "intent": new_intent.model_dump(mode="json"),
            "task": task.model_dump(mode="json"),
            "publication": serialized_kwargs,
            "builder": {
                k: getattr(builder, k)
                for k in (
                    "ordinary_limit",
                    "state_cap",
                    "summary_cap",
                    "stale_ratio",
                    "max_output_tokens",
                    "reserved_guard_units",
                )
            },
            "fallback_measurement": fallback_measure.model_dump(mode="json"),
            "admissions": admissions,
            "source": {
                "database": ref(root, source),
                "old_request_id": HISTORICAL_ID,
                "old_input_digest": stored[2],
                "old_response_sha256": stored[1],
                "history_sha256": digest([m.model_dump(mode="json") for m in checkpoint.messages]),
                "response_sha256": digest(response.model_dump(mode="json")),
            },
            "repair_selection": (
                "D0-02 iff repairable overflow; otherwise fixed historical fallback"
            ),
        }
        short = ProviderRequest(
            request_id="ds3-D0-01-" + digest("PATCHLOOP_DIAG_OK"),
            task_id="ds3-D0-01",
            step_index=0,
            purpose="agent_step",
            messages=(
                ModelMessage(
                    role="user",
                    content="Reply with exactly PATCHLOOP_DIAG_OK and no additional text.",
                ),
            ),
            max_output_tokens=binding.generation.max_output_tokens,
        )
        fixture["short_request"] = short.model_dump(mode="json")
        return fixture, binding, task.budget


def prepare(root, *, revision=REVISION, profile=None):
    if revision in TIERED_REVISIONS:
        from benchmarks.tiered_compaction_experiment import prepare as prepare_tiered

        return prepare_tiered(root, profile=profile, revision=revision)
    if revision != REVISION or profile is not None:
        raise ValueError("unsupported preparation revision/profile")
    out = output_root(root)
    if (out / "ledger-cny.json").exists():
        raise ValueError("execution has started; frozen preparation cannot be replaced")
    baseline_dir = root / ".patchloop/integration-stability-v1/quality-fix-20261003"
    baseline = read(baseline_dir / "source.json")
    accepted = read(baseline_dir / "acceptance-report.json")
    if baseline["source_revision"] != BASELINE or not accepted["all_quality_checks_passed"]:
        raise ValueError("stable baseline acceptance missing")
    allowed = {"benchmarks/run_retrieval_improvement_agent.py"}
    drift = [n for n, h in baseline["files"].items() if sha(root / n) != h]
    if set(drift) - allowed:
        raise ValueError(f"unexpected stable baseline drift: {drift}")
    out.mkdir(parents=True, exist_ok=True)
    fixture, binding, budget = rebuild(root)
    write_json(out / "D0/fixture.json", fixture)
    files = inventory(root)
    write_json(out / "source-inventory.json", files)
    public = root / "benchmarks/retrieval_experiment"
    schemas = {}
    with tempfile.TemporaryDirectory() as tmp:
        for arm in ("A", "B0", "B1"):
            gateway = build_gateway(ToolContext(root), None, arm, Path(tmp), "freeze")
            schemas[arm] = [s.model_dump(mode="json") for s in gateway.specifications()]
    write_json(out / "tool-schemas.json", schemas)
    tasks = read(public / "agent_tasks.json")
    lock = {
        "revision": REVISION,
        "baseline_commit": "ceb98854b8c11f5287f534fb885fb243016cc83a",
        "baseline_source_sha256": BASELINE,
        "adaptation_files": drift,
        "source_sha256": files["source_sha256"],
        "binding": binding.model_dump(mode="json"),
        "budget": budget.model_dump(mode="json"),
        "protocol": compression_protocol(),
        "parent_ledger": ref(
            root, root / ".patchloop/retrieval-improvement-deepseek-cny-v2/ledger-cny.json"
        ),
        "artifacts": {
            "fixture": ref(root, out / "D0/fixture.json"),
            "source_inventory": ref(root, out / "source-inventory.json"),
            "schemas": ref(root, out / "tool-schemas.json"),
            "manifest": ref(root, public / "manifest.json"),
            "tasks": ref(root, public / "agent_tasks.json"),
            "baseline_acceptance": ref(root, baseline_dir / "acceptance-report.json"),
        },
        "schedule": draft_schedule(tasks)["schedule"],
        "rates_per_million": CNY_RATES,
        "paid_calls_preparation": 0,
    }
    write_json(out / "protocol-lock.json", lock)
    for stage in ("D0", "E1a", "E1b"):
        auth = {
            "revision": REVISION,
            "stage": stage,
            "authorization": "not_granted",
            "protocol_lock": ref(root, out / "protocol-lock.json"),
            "source_sha256": files["source_sha256"],
            "binding": lock["binding"],
            "budget": lock["budget"],
            "protocol": lock["protocol"],
            "compression_policy": "summary_repair_v1",
            "currency": "CNY",
            "batch_cap_cny": "25",
            "per_trial_cap_cny": "2.75",
            "concurrency": 1,
            "rates_per_million": CNY_RATES,
            "parent_ledger": lock["parent_ledger"],
            "input_sha256": {n: sha(public / n) for n in ("manifest.json", "agent_tasks.json")},
            "trials": [x for x in lock["schedule"] if x["stage"] == stage],
        }
        write_json(out / stage / "authorization.json", auth)
    report = {
        "prepared": True,
        "paid_calls": 0,
        "baseline_drift": drift,
        "protocol_lock": ref(root, out / "protocol-lock.json"),
    }
    write_json(out / "preparation-report.json", report)
    return report


if __name__ == "__main__":
    from benchmarks.window_v2_experiment import add_framework_arguments, framework_cli_preflight

    parser = argparse.ArgumentParser(description=__doc__)
    add_framework_arguments(parser)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--revision", choices=(REVISION, *sorted(TIERED_REVISIONS)), default=REVISION
    )
    parser.add_argument(
        "--profile",
        choices=(
            "tiers-1024-2048-4096-v1",
            "tiers-1024-2048-4096-evidence-v1",
            "tiers-1024-2048-4096-evidence-window-v2",
        ),
    )
    args = parser.parse_args()
    result = (
        framework_cli_preflight(parser, args)
        if args.framework_profile
        else prepare(args.root.resolve(), revision=args.revision, profile=args.profile)
    )
    print(json.dumps(result))
