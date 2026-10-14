"""Manifest-bound framework orchestration; compression stays in the production Runtime."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from benchmarks.post_stability_common import digest, read, verified_ref
from benchmarks.tiered_compaction_experiment import (
    check_framework,
    framework_completion_policy,
    framework_configurations,
    framework_retention_policy,
)
from patchloop.domain import TaskBudget
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_cny import CNY_RATES, SERVICE_INPUT_CEILING
from patchloop.providers.base import ToolSpec
from patchloop.providers.contracts import ProviderBinding

REVISION = "compaction-framework-v1"


class FrozenFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RuntimeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    corpus_path: str
    corpus_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prompt: str = Field(min_length=1)
    arm: Literal["A", "B", "C", "B0", "B1"]
    tool_schemas: list[ToolSpec] = Field(min_length=1)


def runtime_tool_schemas(corpus, arm, corpus_sha256):
    """Freeze the exact existing retrieval Gateway surface, without executing a tool."""
    from tempfile import TemporaryDirectory

    from patchloop.evaluation.retrieval_agent import build_gateway
    from patchloop.events import EventLogger
    from patchloop.tools import ToolContext

    with TemporaryDirectory(prefix="framework-tool-schema-") as temporary:
        context = ToolContext(corpus)
        context.tool_contract_version = "recovery_v1"
        context.tool_output_policy = "bounded_evidence_v2"
        context.exploration_policy = "bounded_v1"
        context.layered_context = True
        gateway = build_gateway(
            context,
            EventLogger(Path(temporary) / "trace.jsonl"),
            arm,
            Path(temporary) / "index",
            corpus_sha256,
        )
        return gateway.specifications()


class FrameworkTrial(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    repeat: int = Field(ge=0)
    configuration: str
    purpose: Literal[
        "reduction_comparison", "none_baseline", "boundary_control", "uncompressed_control"
    ]
    source: FrozenFile
    preflight_lock: FrozenFile
    preflight_lock_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    budget: TaskBudget
    cap_cny: Decimal = Field(gt=0, allow_inf_nan=False)
    task: RuntimeInput | None = None
    capture_context: bool = Field(default=False, exclude_if=lambda v: not v)


class FrameworkManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision: Literal["compaction-framework-v1"]
    run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    mode: Literal["frozen_source_diagnostic", "task_continuation"]
    binding: ProviderBinding
    trials: list[FrameworkTrial] = Field(min_length=1)
    run_order: list[str] = Field(min_length=1)
    total_cap_cny: Decimal = Field(gt=0, allow_inf_nan=False)
    max_output_tokens: int = Field(gt=0)
    rates_per_million: dict[str, str]
    peak_upper_bound: bool
    input_ceiling: int = Field(gt=0, le=SERVICE_INPUT_CEILING)
    authorization_basis: str = Field(min_length=1)
    results_directory: str

    @model_validator(mode="after")
    def validate_scope(self):
        names = [trial.name for trial in self.trials]
        if (
            len(set(names)) != len(names)
            or len(self.run_order) != len(names)
            or set(self.run_order) != set(names)
        ):
            raise ValueError("run_order must list every distinct trial exactly once")
        if self.rates_per_million != CNY_RATES:
            raise ValueError("framework rates must match the existing CNY ledger")
        if self.binding.transport.max_retries != 0:
            raise ValueError("framework metering requires max_retries=0")
        for trial in self.trials:
            if (trial.task is not None) != (self.mode == "task_continuation"):
                raise ValueError(
                    "runtime tasks require an explicit workspace and prompt; diagnostics do not"
                )
            if trial.cap_cny > self.total_cap_cny:
                raise ValueError("trial cap exceeds run cap")
        return self


def trial_identity(manifest: FrameworkManifest, trial: FrameworkTrial) -> str:
    return (
        "framework-"
        + digest(
            {
                "run_id": manifest.run_id,
                "mode": manifest.mode,
                "name": trial.name,
                "source": trial.source.model_dump(),
                "task": trial.task.model_dump() if trial.task else None,
                "configuration": trial.configuration,
                "repeat": trial.repeat,
            }
        )[:40]
    )


def verify(root: Path, manifest_data: dict, authorization: dict | None, *, check_only=False):
    """No client, credential resolution or network activity may precede this gate."""
    root = root.resolve()
    manifest = FrameworkManifest.model_validate(manifest_data)
    manifest_hash = digest(manifest_data)
    out = (root / manifest.results_directory).resolve()
    if not out.is_relative_to(root) or out == root:
        raise ValueError("results directory must be inside the project")
    if not check_only:
        if authorization is None or authorization.get("authorization") != "approved":
            raise ValueError("explicit framework execution authorization required")
        expected = {
            "revision": REVISION,
            "run_id": manifest.run_id,
            "manifest_sha256": manifest_hash,
            "authorization_basis": manifest.authorization_basis,
            "total_cap_cny": str(manifest.total_cap_cny),
            "max_output_tokens": manifest.max_output_tokens,
            "binding_fingerprint": manifest.binding.fingerprint,
        }
        if any(authorization.get(key) != value for key, value in expected.items()):
            raise ValueError("framework authorization scope does not match the manifest")
    configurations = framework_configurations(include_practical=True)
    checked_locks = {}
    resolved = {}
    for trial in manifest.trials:
        if trial.configuration not in configurations:
            raise ValueError("unknown framework configuration")
        source = read(verified_ref(root, trial.source.model_dump()))
        lock = read(verified_ref(root, trial.preflight_lock.model_dump()))
        if lock.get("lock_sha256") != trial.preflight_lock_sha256:
            raise ValueError("manifest preflight lock hash mismatch")
        key = trial.preflight_lock.sha256
        if key not in checked_locks:
            checked_locks[key] = check_framework(lock, source, manifest.binding, root)
        elif lock["source_sha256"] != digest(source):
            raise ValueError("trial source differs from its checked lock")
        rows = [
            row for row in lock["configurations"] if row["configuration"] == trial.configuration
        ]
        if len(rows) != 1:
            raise ValueError("selected configuration is not uniquely frozen")
        captured = rows[0]["capture"]
        uncompressed = framework_retention_policy(trial.configuration) == "uncompressed_v1"
        if uncompressed != (trial.purpose == "uncompressed_control"):
            raise ValueError("uncompressed policy and trial purpose must agree")
        if uncompressed and manifest.mode != "task_continuation":
            raise ValueError("uncompressed control requires task_continuation mode")
        if captured["capacity_gate"] != "passed" and not (
            uncompressed and captured["capacity_gate"] == "not_applicable"
        ):
            raise ValueError("selected trial capacity gate failed")
        policy = configurations[trial.configuration]
        if trial.purpose == "reduction_comparison" and (
            policy.history_reduction == "none" or captured["reduction_probe_gate"] != "passed"
        ):
            raise ValueError("reduction comparison requires a passed reduction probe")
        if trial.purpose == "none_baseline" and (
            policy.history_reduction != "none" or captured["omitted_fragment_count"] != 0
        ):
            raise ValueError("none baseline must preserve every body")
        if trial.budget.max_context_tokens != rows[0]["window_budget"]["C"]:
            raise ValueError("task context budget differs from preflight")
        if (
            manifest.mode == "frozen_source_diagnostic"
            and trial.budget != TaskBudget.model_validate(source["task"]["budget"])
        ):
            raise ValueError("diagnostic task budget differs from frozen source")
        if (
            manifest.mode == "task_continuation" or captured.get("branch") != "history_reduction"
        ) and (
            trial.budget.max_output_tokens < manifest.binding.generation.max_output_tokens
            or manifest.max_output_tokens < manifest.binding.generation.max_output_tokens
        ):
            raise ValueError("output budget cannot admit one fixed-G request")
        if manifest.mode == "task_continuation" or captured.get("branch") != "history_reduction":
            if trial.budget.max_cost_usd is not None and manifest.binding.pricing is None:
                raise ValueError("Runtime cost budget requires explicitly frozen provider pricing")
            reserve = (
                Decimal(manifest.input_ceiling + manifest.binding.generation.max_output_tokens * 4)
                * (2 if manifest.peak_upper_bound else 1)
                / 1_000_000
            )
            if trial.cap_cny < reserve:
                raise ValueError("trial cost budget cannot reserve one fixed-G request")
        if trial.task:
            corpus = (root / trial.task.corpus_path).resolve(strict=True)
            if not corpus.is_relative_to(root) or not corpus.is_dir() or out.is_relative_to(corpus):
                raise ValueError(
                    "runtime corpus must be a project directory outside result storage"
                )
            if repository_tree_sha256(corpus) != trial.task.corpus_sha256:
                raise ValueError("runtime corpus changed")
            if trial.task.tool_schemas != runtime_tool_schemas(
                corpus, trial.task.arm, trial.task.corpus_sha256
            ):
                raise ValueError("runtime tool schema changed")
        resolved[trial.name] = (trial, source, policy, captured)
    return manifest, manifest_hash, out, resolved


class DeferredClient:
    """Use the existing factory only after both run and trial send guards admit a request."""

    def __init__(self, root, binding):
        self.root, self.binding = root, binding
        self.client = None

    @property
    def name(self):
        return self.binding.profile_id

    def complete_request(self, request, *, control=None, on_event=None):
        if self.client is None:
            from patchloop.providers.config import CredentialResolver
            from patchloop.providers.factory import ProviderFactory
            from patchloop.providers.transport import HttpxTransport

            credential = CredentialResolver().resolve(self.binding, env_file=self.root / ".env")
            self.client = ProviderFactory().create(
                self.binding,
                HttpxTransport(
                    self.binding.base_url, credential=credential, config=self.binding.transport
                ),
            )
        return self.client.complete_request(request, control=control, on_event=on_event)


class RunOutputGuard:
    """Enforce the shared output ceiling before each delegate send, including restarts."""

    def __init__(self, delegate, manifest, output):
        self.delegate, self.manifest, self.output = delegate, manifest, output
        self.binding = manifest.binding

    @property
    def name(self):
        return self.delegate.name

    def complete_request(self, request, *, control=None, on_event=None):
        from patchloop.providers.contracts import ProviderError, ProviderErrorKind

        spent = 0
        for path in self.output.glob("*/receipt.json"):
            for row in read(path)["requests"]:
                if row["state"] != "settled":
                    raise ProviderError(
                        ProviderErrorKind.BUDGET_EXCEEDED,
                        "run has unknown usage; audit required",
                        request_sent=False,
                    )
                spent += row["usage"]["output_tokens"]
        if (
            spent + (request.max_output_tokens or self.binding.generation.max_output_tokens)
            > self.manifest.max_output_tokens
        ):
            raise ProviderError(
                ProviderErrorKind.BUDGET_EXCEEDED,
                "run output allowance cannot reserve fixed G",
                request_sent=False,
            )
        return self.delegate.complete_request(request, control=control, on_event=on_event)


def _finalize_trial(directory, manifest, manifest_hash, trial, identity, ledger):
    """Complete the outcome/ledger pair after any interruption, without a model call."""
    from benchmarks.post_stability_common import sha
    from patchloop.evaluation.retrieval_cny import CnyTrialProvider
    from patchloop.evaluation.swebench import write_json

    outcome = read(directory / "trial-outcome.json")
    result = outcome["result"]
    if (
        outcome["manifest_sha256"] != manifest_hash
        or result["identity"] != identity
        or outcome["result_sha256"] != digest(result)
        or outcome["receipt_sha256"] != sha(directory / "receipt.json")
    ):
        raise ValueError("saved trial outcome or receipt changed")
    metered = CnyTrialProvider(
        None,
        manifest.binding,
        trial.cap_cny,
        directory / "receipt.json",
        peak_upper_bound=manifest.peak_upper_bound,
        input_ceiling=manifest.input_ceiling,
    )
    if result["usage_known"] != (not metered.unknown) or result["cost_cny"] != (
        None if metered.unknown else str(metered.spent)
    ):
        raise ValueError("saved trial outcome accounting differs from receipts")
    entry = read(ledger.path)["entries"][identity]
    if entry["state"] == "reserved":
        ledger.settle(identity, metered.spent, usage_known=not metered.unknown)
    elif (
        entry["state"] != ("unknown" if metered.unknown else "settled")
        or Decimal(entry["cost_cny"]) != metered.spent
        or Decimal(entry["cap_cny"]) != trial.cap_cny
    ):
        raise ValueError("saved trial outcome conflicts with settled ledger")
    result_path = directory / "result.json"
    if result_path.exists() and read(result_path) != result:
        raise ValueError("saved trial result changed")
    if not result_path.exists():
        write_json(result_path, result)
    return result


def run(root, manifest_data, authorization=None, *, check_only=False, resume=False, provider=None):
    from benchmarks.compaction_statistics import from_traces
    from benchmarks.tiered_compaction_experiment import (
        DiagnosticRuntime,
        diagnostic_gateway,
        diagnostic_task,
        export_framework_review,
    )
    from patchloop.evaluation.locking import exclusive_process_lock
    from patchloop.evaluation.retrieval_cny import CnyTrialProvider
    from patchloop.evaluation.swebench import (
        EvaluationBudgetError,
        EvaluationBudgetLedger,
        write_json,
    )
    from patchloop.events import EventLogger
    from patchloop.persistence import SQLiteStore
    from patchloop.persistence_contracts import LeaseConflict

    root = root.resolve()
    manifest, manifest_hash, out, resolved = verify(
        root, manifest_data, authorization, check_only=check_only
    )
    if provider is not None and getattr(provider, "binding", manifest.binding) != manifest.binding:
        raise ValueError("injected Provider binding differs from manifest")
    if check_only:
        return {
            "verified": True,
            "revision": REVISION,
            "paid_calls": 0,
            "manifest_sha256": manifest_hash,
        }
    if out.exists():
        if not resume:
            raise ValueError("results directory exists; explicit resume required")
        saved = read(out / "run.json")
        if saved != {
            "manifest_sha256": manifest_hash,
            "manifest": manifest_data,
            "authorization": authorization,
        }:
            raise ValueError("manifest or authorization changed; create a new run")
    else:
        if resume:
            raise ValueError("cannot resume a missing run")
        out.mkdir(parents=True)
        write_json(
            out / "run.json",
            {
                "manifest_sha256": manifest_hash,
                "manifest": manifest_data,
                "authorization": authorization,
            },
        )
    with exclusive_process_lock(out / "batch.guard", legacy_path=out / "batch.lock"):
        ledger_path = out / "ledger-cny.json"
        ledger = EvaluationBudgetLedger(
            ledger_path, float(manifest.total_cap_cny), currency="CNY", crash_safe_lock=True
        )
        results = []
        stop_reason = None
        for name in manifest.run_order:
            trial, source, config, captured = resolved[name]
            identity = trial_identity(manifest, trial)
            directory = out / identity
            directory.mkdir(exist_ok=True)
            result_path = directory / "result.json"
            if result_path.exists():
                result = _finalize_trial(
                    directory, manifest, manifest_hash, trial, identity, ledger
                )
                results.append(result)
                if not result["passed"]:
                    break
                continue
            if (directory / "trial-outcome.json").exists():
                result = _finalize_trial(
                    directory, manifest, manifest_hash, trial, identity, ledger
                )
                results.append(result)
                if not result["passed"]:
                    break
                continue
            entries = read(ledger_path)["entries"] if ledger_path.exists() else {}
            if identity in entries:
                if not resume or entries[identity]["state"] != "reserved":
                    raise ValueError("unfinished trial ledger requires audit")
            else:
                try:
                    ledger.reserve(identity, float(trial.cap_cny))
                except EvaluationBudgetError as exc:
                    stop_reason = str(exc)
                    write_json(
                        out / "stopped.json",
                        {
                            "identity": identity,
                            "reason": stop_reason,
                            "manifest_sha256": manifest_hash,
                            "request_sent": False,
                        },
                    )
                    break
            delegate = provider
            metered = CnyTrialProvider(
                delegate,
                manifest.binding,
                trial.cap_cny,
                directory / "receipt.json",
                peak_upper_bound=manifest.peak_upper_bound,
                input_ceiling=manifest.input_ceiling,
            )
            guarded = RunOutputGuard(metered, manifest, out)
            state_dir = (
                directory if manifest.mode == "frozen_source_diagnostic" else directory / "state"
            )
            if resume and metered.unknown and (state_dir / "state.sqlite").exists():
                evidence_store = SQLiteStore(state_dir / "state.sqlite")
                for receipt in metered.requests:
                    if receipt["state"] != "settled":
                        request_id = receipt["request_id"]
                        metered.reconcile(
                            evidence_store.get_provider_request(request_id),
                            evidence_store.list_provider_attempts(request_id),
                        )
            if metered.unknown:
                raise ValueError("prior usage cannot be reconciled; no client or request created")
            try:
                if delegate is None:
                    metered.delegate = DeferredClient(root, manifest.binding)
                if manifest.mode == "frozen_source_diagnostic":
                    has_checkpoint = (state_dir / "state.sqlite").exists()
                    store = SQLiteStore(state_dir / "state.sqlite")
                    runtime = DiagnosticRuntime(
                        guarded,
                        diagnostic_gateway(root, config),
                        state_store=store,
                        event_logger=EventLogger(directory / "trace.jsonl"),
                        source=source,
                    )
                    task = diagnostic_task(source, manifest.binding, config, identity, root)
                    if has_checkpoint:
                        task = runtime.resume(
                            store.get_task(identity), store.get_checkpoint(identity)
                        )
                    else:
                        task = runtime.run(task)
                    checkpoint = store.get_checkpoint(identity)
                    passed = bool(
                        checkpoint.last_tiered_compaction or checkpoint.last_context_reduction
                    )
                else:
                    from patchloop.evaluation.retrieval_agent import run_agent_trial
                    from patchloop.runtime import AgentRuntime

                    runtime_factory = AgentRuntime
                    if trial.capture_context:
                        from benchmarks.framework_capture import AttributionRuntime

                        runtime_factory = AttributionRuntime
                    task = run_agent_trial(
                        guarded,
                        arm=trial.task.arm,
                        corpus=root / trial.task.corpus_path,
                        cache_directory=directory / "index",
                        corpus_sha256=trial.task.corpus_sha256,
                        state_directory=state_dir,
                        task_id=identity,
                        prompt=trial.task.prompt,
                        binding=manifest.binding,
                        budget=trial.budget,
                        exploration_policy="bounded_v1",
                        exploration_completion_policy=framework_completion_policy(
                            trial.configuration
                        ),
                        compression_policy="tiered_summary_v1",
                        tiered_compaction=config,
                        context_budget_policy="separated_v2",
                        context_retention_policy=framework_retention_policy(trial.configuration),
                        tool_output_policy="bounded_evidence_v2",
                        resume=resume and state_dir.exists(),
                        runtime_factory=runtime_factory,
                    )
                    store = SQLiteStore(state_dir / "state.sqlite")
                    passed = task.status.value == "completed"
                write_json(directory / "task-result.json", task.model_dump(mode="json"))
                export_framework_review(
                    store, identity, directory / "review.json", trace_path=state_dir / "trace.jsonl"
                )
                write_json(directory / "statistics.json", from_traces([state_dir / "trace.jsonl"]))
                result = {
                    "passed": passed,
                    "task_status": task.status.value,
                    "report": task.report.model_dump(mode="json") if task.report else None,
                }
                if framework_retention_policy(trial.configuration) == "uncompressed_v1":
                    limited = any(e.type == "context.capacity_limited"
                                  for e in EventLogger(state_dir / "trace.jsonl").read())
                    result["control_outcome"] = (
                        "capacity_limited" if limited else "completed" if passed else "other_stop"
                    )
                    result["context_retention_policy"] = "uncompressed_v1"
            except LeaseConflict as exc:
                # The OS lock can be free before the dead worker's durable lease expires.
                # Keep the trial resumable instead of committing a terminal failed outcome.
                metered.save()
                stop_reason = f"{exc}; retry --resume after execution lease expiry"
                executions = SQLiteStore(state_dir / "state.sqlite").list_executions(identity)
                expirations = [
                    execution.lease_expires_at
                    for execution in executions
                    if execution.status.value
                    in {"claimed", "running", "waiting_for_approval", "paused"}
                ]
                write_json(
                    out / "stopped.json",
                    {
                        "identity": identity,
                        "reason": stop_reason,
                        "manifest_sha256": manifest_hash,
                        "retryable": True,
                        "retry_after_utc": max(expirations).isoformat() if expirations else None,
                    },
                )
                break
            except Exception as exc:
                result = {"passed": False, "exception_type": type(exc).__name__, "error": str(exc)}
                try:
                    failed_store = SQLiteStore(state_dir / "state.sqlite")
                    export_framework_review(
                        failed_store,
                        identity,
                        directory / "review.json",
                        trace_path=state_dir / "trace.jsonl",
                    )
                except Exception as export_error:
                    write_json(
                        directory / "review.json",
                        {
                            "semantic_review": "pending",
                            "semantic_validation": "not_performed",
                            "artifact_status": "checkpoint_unavailable",
                            "error_type": type(export_error).__name__,
                        },
                    )
            except BaseException:
                # Keep the reservation and checkpoint; recovery must reuse request identities.
                metered.save()
                raise
            metered.save()
            attempts = None
            if (state_dir / "state.sqlite").exists():
                attempt_store = SQLiteStore(state_dir / "state.sqlite")
                attempts = sum(
                    len(attempt_store.list_provider_attempts(row["request_id"]))
                    for row in metered.requests
                )
            result.update(
                identity=identity,
                mode=manifest.mode,
                configuration=trial.configuration,
                cost_cny=str(metered.spent) if not metered.unknown else None,
                usage_known=not metered.unknown,
                api_requests=attempts,
                request_reservations=len(metered.requests),
                admission=captured["capacity_gate"],
                reduction_probe_gate=captured["reduction_probe_gate"],
                blocked_reason=metered.blocked_reason,
                semantic_review="pending",
                real_experiment_ready=False,
                environment_ready=None,
                server_protocol_acceptance="unverified",
                real_effect="not_evaluated",
            )
            from benchmarks.post_stability_common import sha

            write_json(
                directory / "trial-outcome.json",
                {
                    "manifest_sha256": manifest_hash,
                    "result": result,
                    "result_sha256": digest(result),
                    "receipt_sha256": sha(directory / "receipt.json"),
                },
            )
            result = _finalize_trial(directory, manifest, manifest_hash, trial, identity, ledger)
            results.append(result)
            if not result["passed"] or metered.unknown:
                break
        summary = {
            "revision": REVISION,
            "run_id": manifest.run_id,
            "mode": manifest.mode,
            "manifest_sha256": manifest_hash,
            "results": results,
            "stop_reason": stop_reason,
            "semantic_review": "pending",
            "real_experiment_ready": False,
            "environment_ready": None,
            "server_protocol_acceptance": "unverified",
            "real_effect": "not_evaluated",
        }
        write_json(out / "summary.json", summary)
        return summary
