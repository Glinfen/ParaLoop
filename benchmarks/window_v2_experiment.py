"""Window-v2 stage orchestration using the existing Runtime, review and CNY ledger."""

from __future__ import annotations

import copy
import json
import subprocess
from decimal import Decimal

from benchmarks import compaction_fidelity_review as fidelity
from benchmarks.post_stability_common import (
    account,
    digest,
    inventory,
    output_root,
    read,
    ref,
    verified_ref,
)
from patchloop.compaction_config import tiered_experiment_profile
from patchloop.domain import TaskBudget
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_cny import CNY_RATES, CnyTrialProvider
from patchloop.evaluation.swebench import EvaluationBudgetLedger, write_json
from patchloop.providers.base import ModelMessage, ProviderRequest, ToolSpec
from patchloop.providers.config import ProfileResolver

REVISION = "context-budget-window-v2"
STAGES = {
    "E1": "endpoint-contract",
    "E2": "source-diagnostics",
    "E3": "runtime-single",
    "E4": "runtime-pressure",
}


def add_framework_arguments(parser):
    from pathlib import Path

    parser.add_argument("--framework-profile", choices=["fragment-framework-v1"])
    parser.add_argument("--framework-source", type=Path)
    parser.add_argument("--framework-binding", type=Path)
    parser.add_argument("--framework-lock", type=Path)
    parser.add_argument("--framework-configuration")
    parser.add_argument("--framework-manifest", type=Path)
    parser.add_argument("--resume", action="store_true")


def framework_preflight(
    root, *, source_path, binding_path, lock_path, configuration=None, check_only=False
):
    """File-facing prepare/check-only adapter; no endpoint resolution or real client."""
    from benchmarks.tiered_compaction_experiment import check_framework, prepare_framework
    from patchloop.providers.contracts import ProviderBinding

    source = read(source_path)
    binding = ProviderBinding.model_validate(read(binding_path))
    if check_only:
        return check_framework(read(lock_path), source, binding, root)
    lock = prepare_framework(source, binding, root, configuration=configuration)
    if lock_path.exists() and read(lock_path) != lock:
        raise ValueError("preflight lock already exists with different evidence; use a new path")
    write_json(lock_path, lock)
    return {
        "prepared": True,
        "paid_calls": 0,
        "protocol_lock": str(lock_path),
        "configuration_count": len(lock["configurations"]),
        "infeasible_configurations": [
            row["configuration"] for row in lock["configurations"] if not row["capture"]["passed"]
        ],
        "semantic_review": "pending",
        "real_experiment_ready": False,
    }


def framework_cli_preflight(parser, args, *, check_only=False):
    required = (args.framework_source, args.framework_binding, args.framework_lock)
    if any(value is None for value in required):
        parser.error(
            "framework preflight requires --framework-source, "
            "--framework-binding and --framework-lock"
        )
    if getattr(args, "profile", None) or getattr(args, "authorization", None):
        parser.error(
            "framework preflight cannot be combined with a legacy profile or authorization"
        )
    return framework_preflight(
        args.root.resolve(),
        source_path=args.framework_source,
        binding_path=args.framework_binding,
        lock_path=args.framework_lock,
        configuration=args.framework_configuration,
        check_only=check_only,
    )


def prepare(root, *, profile):
    from benchmarks.tiered_compaction_experiment import capture_source, prepare_window_configuration
    from patchloop.context import tiered

    out = output_root(root, REVISION)
    if (out / "ledger-cny.json").exists():
        raise ValueError(
            "paid revision already frozen; preserve evidence and create a new lock version"
        )
    evidence = read(out / "capability-evidence.json")
    binding = ProfileResolver().resolve(
        "deepseek", config_path=out / "providers.toml", env_file=root / ".env"
    )
    if (
        evidence["endpoint"] != binding.base_url
        or evidence["model"] != binding.model
        or evidence["documented_max_output"] < 65536
        or not evidence["sources"]
    ):
        raise ValueError("capability evidence does not cover actual binding")
    pending = prepare_window_configuration(binding)
    write_json(out / "pending-configuration.json", pending)
    cfg = tiered_experiment_profile(profile)
    parent_path = root / ".patchloop/compaction-fidelity-agent-v2/ledger-cny.json"
    parent = ref(root, parent_path)
    _, remaining = account(root, parent, REVISION)
    parent_lock = read(parent_path.with_name("protocol-lock.json"))
    cases = []
    for number in (1, 2):
        old = next(
            c for c in parent_lock["cases"] if c["arm"] == "B" and c["source_number"] == number
        )
        original = read(verified_ref(root, old["source"]))
        verified_ref(root, old["facts"])
        directory = out / "E2" / f"source-{number:02}"
        source = copy.deepcopy(original)
        source["task"]["budget"].update(
            max_context_tokens=32000,
            max_input_tokens=500000,
            max_output_tokens=262144,
            max_seconds=600,
        )
        write_json(directory / "source-projection.json", source)
        identity = f"window-v2-E2-source-{number:02}"
        captured = capture_source(source, binding, cfg, identity, root)
        write_json(directory / "preflight.json", captured)
        cases.append(
            {
                "identity": identity,
                "stage": "E2",
                "source_number": number,
                "arm": "B",
                "directory": directory.relative_to(root).as_posix(),
                "source": old["source"],
                "facts": old["facts"],
                "projection": ref(root, directory / "source-projection.json"),
                "preflight": ref(root, directory / "preflight.json"),
                "cap_cny": "2.75",
                "maximum_requests": 4,
            }
        )
    corpus = root / ".patchloop/retrieval_experiment/corpora/patchloop"
    corpus_hash = repository_tree_sha256(corpus)
    tasks = read(root / "benchmarks/retrieval_experiment/agent_tasks.json")
    base_budget = read(verified_ref(root, cases[0]["source"]))["task"]["budget"]
    runtime_cases = []
    for stage, task_id in (("E3", "agent-p01"), ("E4", "agent-p01"), ("E4", "agent-p02")):
        row = next(t for t in tasks if t["id"] == task_id)
        if row["split"] != "development":
            raise ValueError("only development tasks are authorized")
        pressure = stage == "E4"
        budget = {
            **base_budget,
            "max_context_tokens": 9000 if pressure else 32000,
            "max_input_tokens": 4000000 if pressure else 2000000,
            "max_output_tokens": 1048576 if pressure else 524288,
            "max_seconds": 1200 if pressure else 900,
            "max_steps": 32 if pressure else 24,
            "max_logical_tool_calls": 80 if pressure else 60,
            "max_tool_output_chars": 16000,
        }
        TaskBudget.model_validate(budget)
        runtime_cases.append(
            {
                "identity": f"window-v2-{stage}-{task_id}",
                "stage": stage,
                "task": row,
                "task_sha256": digest(row),
                "budget": budget,
                "directory": (out / stage / task_id).relative_to(root).as_posix(),
                "cap_cny": "2.75",
                "maximum_requests": 64 if pressure else 48,
            }
        )
    inv = inventory(root)
    write_json(out / "source-inventory.json", inv)
    diff = subprocess.check_output(["git", "diff", "--binary", "HEAD"], cwd=root)
    (out / "source.diff").write_bytes(diff)
    # Include untracked implementation in the frozen inventory and an exact source archive.
    import tarfile

    with tarfile.open(out / "source-snapshot.tar.gz", "w:gz") as archive:
        for path in inv["files"]:
            archive.add(root / path, arcname=path)
    lock = {
        "revision": REVISION,
        "profile": profile,
        "config": cfg.model_dump(mode="json"),
        "binding": binding.model_dump(mode="json"),
        "template_hash": tiered.template_hash(cfg),
        "provider_config": ref(root, out / "providers.toml"),
        "capability_evidence": ref(root, out / "capability-evidence.json"),
        "source_sha256": inv["source_sha256"],
        "source_diff": ref(root, out / "source.diff"),
        "source_archive": ref(root, out / "source-snapshot.tar.gz"),
        "parent_ledger": parent,
        "git_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        "context_budget_policy": "separated_v2",
        "cases": cases,
        "runtime_cases": runtime_cases,
        "corpus_path": corpus.relative_to(root).as_posix(),
        "corpus_sha256": corpus_hash,
        "schedule": STAGES,
        "prices": CNY_RATES,
        "peak_upper_bound": True,
        "input_ceiling": 128000,
        "concurrency": 1,
        "review_policy": {
            "reviewer_type": "agent",
            "context_inheritance": "none",
            "authorization_basis": "User requested this experiment, including independent reviews.",
        },
        "failure_policy_override": (
            "User 2026-10-09: continue after non-financial failures; report actual gates."
        ),
        "stage_caps": {"E1": "1.00", "E2": "5.50", "E3": "2.75", "E4": "5.50"},
    }
    write_json(out / "protocol-lock.json", lock)
    write_json(out / "parent-ledger-ref.json", parent)
    for stage, name in STAGES.items():
        write_json(
            out / stage / "authorization.json",
            {
                "revision": REVISION,
                "stage": name,
                "stage_id": stage,
                "protocol_lock": ref(root, out / "protocol-lock.json"),
                "authorization": "not_granted",
                "concurrency": 1,
            },
        )
    return {"prepared": True, "paid_calls": 0, "remaining_cny": str(remaining)}


def verify(root, auth, *, check_only):
    from benchmarks.tiered_compaction_experiment import capture_source
    from patchloop.context import tiered

    lock = read(verified_ref(root, auth["protocol_lock"]))
    if lock["revision"] != REVISION or auth["stage"] != STAGES.get(auth["stage_id"]):
        raise ValueError("invalid window-v2 stage")
    if auth.get("authorization") != "approved" and not (
        check_only and auth.get("authorization") == "not_granted"
    ):
        raise ValueError("explicit execution authorization required")
    if auth.get("concurrency") != 1 or lock["context_budget_policy"] != "separated_v2":
        raise ValueError("window-v2 policy mismatch")
    if inventory(root)["source_sha256"] != lock["source_sha256"]:
        raise ValueError("implementation drift")
    for name in ("source_diff", "source_archive", "capability_evidence"):
        verified_ref(root, lock[name])
    binding = ProfileResolver().resolve(
        "deepseek", config_path=verified_ref(root, lock["provider_config"])
    )
    if binding.model_dump(mode="json") != lock["binding"]:
        raise ValueError("provider binding drift")
    cfg = tiered_experiment_profile(lock["profile"])
    if (
        cfg.model_dump(mode="json") != lock["config"]
        or tiered.template_hash(cfg) != lock["template_hash"]
    ):
        raise ValueError("compaction policy drift")
    if lock["prices"] != CNY_RATES:
        raise ValueError("pricing drift")
    fidelity.review_type(lock)
    for case in lock["cases"]:
        original = read(verified_ref(root, case["source"]))
        projection = read(verified_ref(root, case["projection"]))
        for key in original:
            if key != "task" and original[key] != projection[key]:
                raise ValueError("projection changed historical evidence")
        fidelity.verify_facts(root, case, reviewer_type="agent")
        frozen = read(verified_ref(root, case["preflight"]))
        current = capture_source(projection, binding, cfg, case["identity"], root)
        if current != frozen:
            raise ValueError("production preflight drift")
        if not current["passed"]:
            raise ValueError("production preflight rejected source")
    if repository_tree_sha256(root / lock["corpus_path"]) != lock["corpus_sha256"]:
        raise ValueError("frozen corpus drift")
    tasks = read(root / "benchmarks/retrieval_experiment/agent_tasks.json")
    for case in lock["runtime_cases"]:
        if digest(next(t for t in tasks if t["id"] == case["task"]["id"])) != case["task_sha256"]:
            raise ValueError("task drift")
    _, remaining = account(root, lock["parent_ledger"], REVISION)
    if not check_only:
        if not auth.get("authorization_basis"):
            raise ValueError("authorization basis missing")
        out = output_root(root, REVISION)
        e0 = read(out / "E0/manifest.json")
        if e0.get("source_sha256") != lock["source_sha256"] or not e0.get("passed"):
            raise ValueError("final E0 regression missing or stale")
        for record in e0["artifacts"]:
            verified_ref(root, record)
        stage_index = list(STAGES).index(auth["stage_id"])
        # The user's override permits failed gates, but never skips their recorded outcomes.
        for prior in list(STAGES)[:stage_index]:
            if not (out / prior / "stage-result.json").exists():
                raise ValueError("preceding stage has no recorded outcome")
        if auth["stage_id"] == "E2":
            review = read(out / "E2/source-review.json")
            if (
                review.get("reviewer_type") != "agent"
                or review.get("context_inheritance") != "none"
                or review.get("status") != "ready"
            ):
                raise ValueError("independent source review missing/stale")
            for case, reviewed in zip(lock["cases"], review["cases"], strict=True):
                if reviewed["identity"] != case["identity"] or any(
                    reviewed["files"][key] != case[key]
                    for key in ("source", "facts", "projection", "preflight")
                ):
                    raise ValueError("source review artifact binding drift")
    return lock, binding, cfg, remaining


class LimitedProvider:
    """Persist every request/response; count all purposes against the same sample cap."""

    def __init__(self, metered, directory, maximum):
        self.metered, self.directory, self.maximum = metered, directory, maximum
        self.binding = metered.binding

    @property
    def name(self):
        return self.metered.name

    def complete_request(self, request, **kwargs):
        from patchloop.context import tiered

        if len(self.metered.requests) >= self.maximum:
            self.metered.reject("sample request cap reached")
        number = len(self.metered.requests) + 1
        write_json(
            self.directory / f"request-{number:02}.json",
            {
                "request": request.model_dump(mode="json"),
                "encoded_sha256": digest(tiered.encoded_prefix(request, self.binding)),
            },
        )
        response = self.metered.complete_request(request, **kwargs)
        write_json(self.directory / f"response-{number:02}.json", response.model_dump(mode="json"))
        return response


def endpoint(provider, directory):
    responses = []
    messages = [ModelMessage(role="user", content='Return exactly {"ok":true}.')]
    tool = ToolSpec(
        name="contract_probe",
        description="Return a fixed test value; no side effects.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
    )
    passed = True
    for index in range(3):
        if index == 1:
            messages = [
                ModelMessage(
                    role="user",
                    content=(
                        "Call contract_probe exactly once with {}. After its result, "
                        "reply briefly with that result and do not call tools again."
                    ),
                )
            ]
        request = ProviderRequest(
            request_id=f"window-v2-E1-{index + 1}",
            task_id="window-v2-E1",
            step_index=index,
            purpose="agent_step",
            messages=tuple(messages),
            tools=() if index == 0 else (tool,),
            max_output_tokens=65536,
            input_estimator_version="request_projection_v3",
        )
        response = provider.complete_request(request)
        responses.append(response.model_dump(mode="json"))
        if index == 0:
            try:
                passed = json.loads(response.content) == {"ok": True} and not response.tool_calls
            except ValueError:
                passed = False
        elif index == 1:
            if (
                len(response.tool_calls) != 1
                or response.tool_calls[0].name != tool.name
                or response.tool_calls[0].arguments
            ):
                return {"passed": False, "reason": "unexpected_tool_calls", "responses": responses}
            messages.extend(
                [
                    ModelMessage(
                        role="assistant",
                        content=response.content,
                        tool_calls=response.tool_calls,
                        continuation=response.continuation,
                    ),
                    ModelMessage(
                        role="tool",
                        tool_call_id=response.tool_calls[0].id,
                        content='{"probe_value":"window-v2-ok"}',
                    ),
                ]
            )
        else:
            passed = passed and not response.tool_calls and "window-v2-ok" in response.content
    report = {
        "passed": bool(passed),
        "scope": "parameter and short conversation contract only",
        "responses": responses,
    }
    write_json(directory / "endpoint-contract.json", report)
    return report


def diagnostic(root, case, binding, cfg, provider, lock_ref):
    from benchmarks.tiered_compaction_experiment import (
        DiagnosticRuntime,
        diagnostic_gateway,
        diagnostic_task,
    )
    from patchloop.events import EventLogger
    from patchloop.persistence import SQLiteStore

    directory = root / case["directory"]
    source = read(verified_ref(root, case["projection"]))
    store = SQLiteStore(directory / "state.sqlite")
    runtime = DiagnosticRuntime(
        provider,
        diagnostic_gateway(root, cfg),
        state_store=store,
        event_logger=EventLogger(directory / "trace.jsonl"),
        source=source,
    )
    result = runtime.run(diagnostic_task(source, binding, cfg, case["identity"], root))
    write_json(directory / "task-result.json", result.model_dump(mode="json"))
    checkpoint = store.get_checkpoint(result.id)
    intent = checkpoint.last_tiered_compaction or checkpoint.pending_context_compaction
    state = intent.tiered_state if intent else None
    if state:
        write_json(directory / "tiered-state.json", state.model_dump(mode="json"))
    artifacts = fidelity.export_artifacts(root, directory, case, lock_ref, checkpoint, state)
    return {
        "passed": bool(checkpoint.last_tiered_compaction),
        "publication_committed": bool(checkpoint.last_tiered_compaction),
        "reason_code": state.terminal_reason if state else "no_intent",
        "artifacts": artifacts,
        "agent_continued": False,
        "selected_tier": state.selected_tier if state else None,
        "attempts_used": state.attempts_used if state else 0,
    }


def runtime_trial(root, case, lock, binding, cfg, provider, lock_ref):
    from patchloop.evaluation.retrieval_agent import run_agent_trial
    from patchloop.persistence import SQLiteStore

    directory = root / case["directory"]
    result = run_agent_trial(
        provider,
        arm="A",
        corpus=root / lock["corpus_path"],
        cache_directory=directory / "index",
        corpus_sha256=lock["corpus_sha256"],
        state_directory=directory / "state",
        task_id=case["identity"],
        prompt=case["task"]["prompt"],
        binding=binding,
        budget=TaskBudget.model_validate(case["budget"]),
        exploration_policy="bounded_v1",
        compression_policy="tiered_summary_v1",
        tiered_compaction=cfg,
        context_budget_policy="separated_v2",
    )
    checkpoint = SQLiteStore(directory / "state/state.sqlite").get_checkpoint(result.id)
    artifacts = fidelity.export_runtime_artifacts(root, directory, lock_ref, checkpoint, result)
    return {
        "passed": result.status.value == "completed",
        "task_status": result.status.value,
        "artifacts": artifacts,
        "semantic_review": "pending",
    }


def run(root, auth, *, check_only=False, provider=None, resume=False):
    if auth.get("revision") == "compaction-framework-v1":
        from benchmarks.framework_execution import run as run_framework

        manifest = read(verified_ref(root, auth["manifest"]))
        return run_framework(
            root, manifest, auth, check_only=check_only, provider=provider, resume=resume
        )
    lock, binding, cfg, remaining = verify(root, auth, check_only=check_only)
    if check_only:
        return {"verified": True, "paid_calls": 0, "remaining_cny": str(remaining)}
    out = output_root(root, REVISION)
    stage = auth["stage_id"]
    stage_result = out / stage / "stage-result.json"
    if stage_result.exists():
        return read(stage_result)
    if stage == "E1":
        cases = [
            {
                "identity": "window-v2-E1",
                "stage": "E1",
                "cap_cny": "1.00",
                "maximum_requests": 3,
                "directory": (out / stage).relative_to(root).as_posix(),
            }
        ]
    else:
        cases = [c for c in lock["cases"] + lock["runtime_cases"] if c["stage"] == stage]
    mutex = out / "batch.lock"
    mutex.open("x").close()
    try:
        ledger_path = out / "ledger-cny.json"
        if not ledger_path.exists():
            write_json(
                ledger_path,
                {
                    **read(verified_ref(root, lock["parent_ledger"])),
                    "imported_parent": lock["parent_ledger"],
                },
            )
        ledger = EvaluationBudgetLedger(ledger_path, 25, currency="CNY", allow_unknown=True)
        results = []
        for case in cases:
            directory = root / case["directory"]
            result_path = directory / "result.json"
            if result_path.exists():
                results.append(read(result_path))
                continue
            if stage == "E2" and results:
                previous = root / cases[len(results) - 1]["directory"] / "review.json"
                reviewed = read(previous)
                if (
                    reviewed.get("reviewer_type") != "agent"
                    or reviewed.get("context_inheritance") != "none"
                    or reviewed.get("status")
                    not in {"passed", "failed", "not_comparable_no_published_summary"}
                    or reviewed.get("result_sha256")
                    != ref(root, previous.with_name("result.json"))["sha256"]
                ):
                    raise ValueError("previous diagnostic requires independent result review")
            current, remaining = account(root, lock["parent_ledger"], REVISION)
            if case["identity"] in current["entries"]:
                raise ValueError("unfinished sample: audit receipts without reissuing requests")
            cap = Decimal(case["cap_cny"])
            if remaining < cap:
                raise ValueError("continuous budget cannot reserve sample")
            ledger.reserve(case["identity"], float(cap))
            if provider is None:
                from patchloop.providers.config import CredentialResolver
                from patchloop.providers.factory import ProviderFactory
                from patchloop.providers.transport import HttpxTransport

                credential = CredentialResolver().resolve(binding, env_file=root / ".env")
                delegate = ProviderFactory().create(
                    binding,
                    HttpxTransport(
                        binding.base_url, credential=credential, config=binding.transport
                    ),
                )
            else:
                delegate = provider
            metered = CnyTrialProvider(
                delegate,
                binding,
                cap,
                directory / "receipt.json",
                peak_upper_bound=lock["peak_upper_bound"],
                input_ceiling=lock["input_ceiling"],
            )
            limited = LimitedProvider(metered, directory, case["maximum_requests"])
            try:
                if stage == "E1":
                    row = endpoint(limited, directory)
                elif stage == "E2":
                    row = diagnostic(root, case, binding, cfg, limited, auth["protocol_lock"])
                else:
                    row = runtime_trial(
                        root, case, lock, binding, cfg, limited, auth["protocol_lock"]
                    )
            except Exception as exc:
                row = {"passed": False, "exception_type": type(exc).__name__, "error": str(exc)}
            finally:
                metered.save()
                ledger.settle(case["identity"], metered.spent, usage_known=not metered.unknown)
            row.update(
                identity=case["identity"],
                cost_cny=str(metered.spent),
                usage_known=not metered.unknown,
                api_requests=len(metered.requests),
                blocked_reason=metered.blocked_reason,
            )
            write_json(result_path, row)
            results.append(row)
            if metered.unknown or (
                metered.blocked_reason and "allowance" in metered.blocked_reason
            ):
                break
            # Each historical source is independently reviewed before the next is executed.
            if stage == "E2" and case != cases[-1]:
                return {"results": results, "review_required": case["identity"]}
        report = {
            "results": results,
            "passed": len(results) == len(cases) and all(r["passed"] for r in results),
            "accounting_gate": all(r["usage_known"] for r in results),
            "failure_policy_override": lock["failure_policy_override"],
        }
        write_json(stage_result, report)
        return report
    finally:
        mutex.unlink()
