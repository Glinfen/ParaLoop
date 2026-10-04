"""Tiered revision: capture and diagnose through the production Runtime, never a second loop."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path
from time import monotonic

from benchmarks.post_stability_common import (
    REVISION,
    TIERED_ADMISSION_REVISION,
    TIERED_REVISION,
    TIERED_REVISIONS,
    TIERED_SELECTION_REVISION,
    TIERED_WINDOW_REVISION,
    account,
    digest,
    inventory,
    output_root,
    read,
    ref,
    sha,
    verified_ref,
)
from patchloop.compaction_config import tiered_experiment_profile
from patchloop.context import tiered
from patchloop.context.builder import ContextBuilder
from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.history import HistoryEntry
from patchloop.context.models import ContextPublicationSnapshot, ExecutionStateV1
from patchloop.context.presentation import semantic_hash
from patchloop.domain import Task, TaskExecutionConfig, TaskRuntimeCondition
from patchloop.evaluation.swebench import write_json
from patchloop.events import EventLogger
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence import SQLiteStore
from patchloop.prompt_cache import PromptCacheCoordinator, compute_prefix_budget
from patchloop.providers.base import ModelMessage, ToolSpec
from patchloop.providers.contracts import ProviderBinding
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext, ToolGateway


class Captured(BaseException):
    pass


class RecordingProvider:
    def __init__(self, binding):
        self.binding = binding

    def complete_request(self, *args, **kwargs):
        raise AssertionError("offline preparation cannot send")


class DiagnosticRuntime(AgentRuntime):
    """Run the same compaction once with frozen source projections, without an Agent step.

    The frozen state/notes are independent diagnostic data, not mutations to live task state.
    An accepted candidate commits a diagnostic epoch; this does not prove Agent continuation.
    """

    def __init__(self, *args, source, capture=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.source = source
        self.capture = capture

    def _tiered_source_history(self, task):
        return [HistoryEntry.model_validate(e) for e in self.source["history"]]

    def _tiered_current_snapshot(self, task, environment):
        return semantic_hash(
            {
                "state": ExecutionStateV1.model_validate(self.source["state"]).model_dump(
                    mode="json"
                ),
                "notes": [
                    TaskNoteContentV1.model_validate(n).model_dump(mode="json")
                    for n in self.source["notes"]
                ],
                "environment": environment,
            }
        )

    def _request_model(self, task, request):
        if self.capture:
            raise Captured()
        return super()._request_model(task, request)

    def _execute(self, task, state):
        self._task_deadline_monotonic = monotonic() + max(
            0, task.budget.max_seconds - state.elapsed_seconds
        )
        if state.last_tiered_compaction is not None:
            return task
        messages = [ModelMessage.model_validate(m) for m in self.source["messages"]]
        tools = [ToolSpec.model_validate(t) for t in self.source["tools"]]
        self._prompt_cache = PromptCacheCoordinator.bootstrap(
            messages,
            tools,
            layout=task.execution.prompt_cache_layout,
            epoch_id=self.source["epoch_id"],
            prefix_message_count=self.source["root_count"],
            optimization_version="layered_v1",
        )
        self._context_publication = (
            ContextPublicationSnapshot.model_validate(self.source["publication"])
            if self.source.get("publication")
            else None
        )
        state = state.model_copy(
            update={
                "messages": messages,
                "tool_specifications": tools,
                **self._prompt_cache.checkpoint_fields(),
                "context_config_hash": self._context_identity(task, tools),
                "context_publication_state": self._context_publication,
            }
        )
        self._persist_checkpoint(state)
        budget = compute_prefix_budget(
            task.budget,
            self.provider_binding,
            tools,
            max_output_tokens=self._ordinary_output_limit(task),
            tiered_compaction=task.execution.tiered_compaction,
        )
        builder = ContextBuilder(
            ordinary_limit=budget.ordinary_limit,
            summary_cap=budget.summary_limit,
            provider_binding=self.provider_binding,
            max_output_tokens=self._ordinary_output_limit(task),
        )
        try:
            self._compact_tiered_window(
                task,
                state,
                messages,
                tools,
                ContextEngine(
                    max_tokens=task.budget.max_context_tokens,
                    max_tool_output_chars=task.budget.max_tool_output_chars,
                    recent_steps=task.budget.context_recent_steps,
                ),
                budget,
                builder,
                ExecutionStateV1.model_validate(self.source["state"]),
                [TaskNoteContentV1.model_validate(n) for n in self.source["notes"]],
                self.source["environment"],
                hard=True,
            )
        except ContextBudgetError as exc:
            task.report = self._build_report(str(exc))
            task.transition_runtime(TaskRuntimeCondition.PAUSING)
            task.transition_runtime(TaskRuntimeCondition.PAUSED)
            self._persist_task(task)
        return task


def diagnostic_task(source, binding, config, identity, repository):
    task = Task.model_validate(source["task"])
    execution = TaskExecutionConfig.model_validate(
        {
            **task.execution.model_dump(mode="json"),
            "provider": binding.model_dump(mode="json"),
            "compression_policy": "tiered_summary_v1",
            "tiered_compaction": config.model_dump(mode="json"),
            "sandbox_backend": "local",
            "sandbox_workspace_limit_mb": None,
        }
    )
    return Task(
        id=identity,
        goal=task.goal,
        repository=str(repository),
        budget=task.budget,
        execution=execution,
        plan=task.plan,
        created_at=task.created_at,
    )


def capture_source(source, binding, config, identity, repository):
    """Freeze the production Q0 and its intent without constructing a transport."""
    with tempfile.TemporaryDirectory(prefix="tiered-preflight-") as tmp:
        store = SQLiteStore(Path(tmp) / "state.sqlite")
        runtime = DiagnosticRuntime(
            RecordingProvider(binding),
            ToolGateway(ToolContext(repository), []),
            state_store=store,
            source=source,
            capture=True,
        )
        task = diagnostic_task(source, binding, config, identity, repository)
        with suppress(Captured):
            runtime.run(task)
        checkpoint = store.get_checkpoint(task.id)
        intent = checkpoint.pending_context_compaction
        if intent is None or intent.tiered_state is None:
            raise ValueError("Runtime did not freeze a tiered intent")
        value = intent.tiered_state
        if value.phase == "terminal":
            return {
                "passed": False,
                "reason_code": value.terminal_reason,
                "detail": value.last_failure,
                "capacity": value.capacity,
                "paid_calls": 0,
            }
        request = value.requests[0].request
        tiered.verify_prefix(value, binding)
        output_total = config.selection_max_output_tokens + sum(config.summary_output_token_limits)
        reserve = (
            runtime._final_output_reserve(task)
            if task.execution.exploration_policy == "bounded_v1"
            else 0
        )
        if output_total + reserve > task.budget.max_output_tokens:
            raise ValueError("task output budget cannot cover the frozen four-request sequence")
        return {
            "passed": True,
            "paid_calls": 0,
            "intent": intent.model_dump(mode="json"),
            "selection_request": request.model_dump(mode="json"),
            "encoded_selection_sha256": digest(tiered.encoded_prefix(request, binding)),
            "available_tiers": value.available_tiers,
            "capacity": value.capacity,
            "context_tokens": task.budget.max_context_tokens,
            "single_window_tokens": task.budget.single_window_tokens,
            "estimator_version": "request_projection_v2",
            "maximum_compaction_output_tokens": output_total,
            "final_output_reserve": reserve,
        }


def historical_source(
    database, *, task_id=None, full_request=None, state=None, notes=None, environment=None
):
    """Read old DBs exclusively in SQLite read-only mode; never migrate paid evidence."""
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT task_id,payload_json FROM checkpoints").fetchall()
        row = next(r for r in rows if task_id is None or r["task_id"] == task_id)
        checkpoint = json.loads(row["payload_json"])
        task_row = db.execute(
            "SELECT payload_json FROM tasks WHERE id=?", (row["task_id"],)
        ).fetchone()
        task = json.loads(task_row[0])
        history = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM task_history WHERE task_id=? ORDER BY sequence", (row["task_id"],)
            )
        ]
        if notes is None:
            notes = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT n.payload_json FROM task_note_revisions n JOIN "
                    "(SELECT note_id,MAX(revision) revision FROM task_note_revisions "
                    "WHERE task_id=? GROUP BY note_id) l "
                    "ON n.note_id=l.note_id AND n.revision=l.revision "
                    "WHERE n.task_id=? ORDER BY n.note_id",
                    (row["task_id"], row["task_id"]),
                )
            ]
    if state is None:
        from patchloop.context.presentation import project_execution_state
        from patchloop.domain import ToolResult

        state = project_execution_state(
            Task.model_validate(task),
            tool_results=[ToolResult.model_validate(r) for r in checkpoint.get("tool_history", [])],
            requires_replan=checkpoint.get("requires_replan", False),
        ).model_dump(mode="json")
    messages = full_request["messages"][:-1] if full_request else checkpoint["messages"]
    tools = full_request["tools"] if full_request else checkpoint["tool_specifications"]
    prefix = checkpoint["append_only_state"]
    return {
        "task": task,
        "messages": messages,
        "tools": tools,
        "history": history,
        "state": state,
        "notes": notes,
        "environment": environment,
        "root_count": prefix["root_prefix_message_count"],
        "epoch_id": checkpoint["cache_epoch_state"]["epoch_id"],
        "publication": checkpoint.get("context_publication_state"),
        "evidence_origin": "historical_source_only; candidate responses must be newly received",
    }


def prepare(root, *, profile, revision=TIERED_REVISION):
    from patchloop.providers.config import ProfileResolver

    if profile is None:
        raise ValueError("tiered revision requires an explicit --profile")
    cfg = tiered_experiment_profile(profile)
    if revision not in TIERED_REVISIONS:
        raise ValueError("unsupported tiered revision")
    out = output_root(root, revision)
    if (out / "ledger-cny.json").exists():
        raise ValueError("execution has started; create a new revision for configuration changes")
    v3 = output_root(root, REVISION)
    old_lock = read(v3 / "protocol-lock.json")
    binding = ProviderBinding.model_validate(old_lock["binding"])
    if ProfileResolver().resolve("deepseek", config_path=root / "providers.toml") != binding:
        raise ValueError("current binding differs from frozen v3 binding")
    fixture = read(v3 / "D0/fixture.json")
    db_path = verified_ref(root, fixture["source"]["database"])
    sources = [
        historical_source(
            db_path,
            full_request=fixture["full_request"],
            state=fixture["publication"]["state"],
            notes=fixture["publication"]["notes"],
            environment=fixture["publication"]["environment"],
        )
    ]
    b0 = (
        root
        / ".patchloop/retrieval-improvement-deepseek-cny-v1/E1a/ds-cny-agent-p01-B0/state.sqlite"
    )
    sources.append(historical_source(b0))
    cases = []
    for number, source in enumerate(sources, 1):
        identity = (
            f"tiered-D1-{number:02}"
            if revision == TIERED_REVISION
            else f"{revision}-D1-{number:02}"
        )
        captured = capture_source(source, binding, cfg, identity, root)
        source_path = out / "D1" / identity / "source.json"
        write_json(source_path, source)
        write_json(source_path.with_name("preflight.json"), captured)
        # This checklist is review material, kept outside all model inputs.
        checklist = {
            "status": "pending",
            "source_sha256": sha(source_path),
            "items": [],
            "required_categories": [
                "constraints",
                "unfinished",
                "useful_findings",
                "failures",
                "verification",
            ],
            "instruction": "Before real calls, record necessary facts with source refs; "
            "after calls review complete next context.",
        }
        write_json(source_path.with_name("facts.json"), checklist)
        cases.append(
            {
                "identity": identity,
                "source": ref(root, source_path),
                "preflight": ref(root, source_path.with_name("preflight.json")),
                "facts": ref(root, source_path.with_name("facts.json")),
            }
        )
    diff = subprocess.run(
        ["git", "diff", "--binary"], cwd=root, capture_output=True, check=True
    ).stdout
    diff_path = out / "source.diff"
    diff_path.parent.mkdir(parents=True, exist_ok=True)
    diff_path.write_bytes(diff)
    files = inventory(root)
    write_json(out / "source-inventory.json", files)
    lock = {
        "revision": revision,
        "profile": profile,
        "config": cfg.model_dump(mode="json"),
        "template_hash": tiered.template_hash(cfg),
        "system_template": tiered.system_instruction(cfg),
        "source_sha256": files["source_sha256"],
        "binding": binding.model_dump(mode="json"),
        "serialization_protocol": "request_projection_v2/tiered_compaction_v1",
        "window_policy": "context_plus_32768_estimated_tokens_v1",
        "parent_ledger": ref(
            root,
            (
                v3
                if revision == TIERED_REVISION
                else output_root(
                    root,
                    TIERED_WINDOW_REVISION
                    if revision == TIERED_ADMISSION_REVISION
                    else TIERED_SELECTION_REVISION
                    if revision == TIERED_WINDOW_REVISION
                    else TIERED_REVISION,
                )
            )
            / "ledger-cny.json",
        ),
        "cases": cases,
        "source_diff": ref(root, diff_path),
        "prices": old_lock.get("rates_per_million"),
        "price_hash": digest(old_lock.get("rates_per_million")),
        "pricing_verified_utc": None,
        "verification": {"p0_gate": False, "linux_gate": False},
        "maximum_stage_requests": 8,
        "per_case_cap_cny": "2.75",
        "batch_cap_cny": "25",
    }
    write_json(out / "protocol-lock.json", lock)
    auth = {
        "revision": revision,
        "stage": "D1",
        "authorization": "not_granted",
        "protocol_lock": ref(root, out / "protocol-lock.json"),
        "source_sha256": files["source_sha256"],
        "profile": profile,
        "config": lock["config"],
        "binding": lock["binding"],
        "cases": cases,
        "concurrency": 1,
        "batch_cap_cny": "25",
        "per_case_cap_cny": "2.75",
    }
    write_json(out / "D1/authorization.json", auth)
    _, remaining = account(root, lock["parent_ledger"], revision)
    report = {
        "revision": revision,
        "paid_calls": 0,
        "prepared": True,
        "preflight_passed": all(read(verified_ref(root, c["preflight"]))["passed"] for c in cases),
        "remaining_cny": str(remaining),
        "facts_review": "pending",
        "protocol_lock": ref(root, out / "protocol-lock.json"),
    }
    write_json(out / "preparation-report.json", report)
    return report


def verify(root, authorization, *, check_only):
    from patchloop.evaluation.retrieval_cny import CNY_RATES
    from patchloop.providers.config import ProfileResolver

    auth = authorization
    lock = read(verified_ref(root, auth["protocol_lock"]))
    revision = auth.get("revision")
    if revision not in TIERED_REVISIONS or lock.get("revision") != revision:
        raise ValueError("unsupported tiered revision")
    if auth.get("stage") not in {"D1", "runtime-single"}:
        raise ValueError("tiered exploration supports only D1 or one runtime-single")
    if auth.get("authorization") != "approved" and not (
        check_only and auth.get("authorization") == "not_granted"
    ):
        raise ValueError("tiered calls require new explicit authorization")
    if auth.get("concurrency") != 1 or any(
        auth.get(k) != lock.get(k)
        for k in (
            "profile",
            "config",
            "binding",
            "source_sha256",
            "cases",
            "batch_cap_cny",
            "per_case_cap_cny",
        )
    ):
        raise ValueError("tiered authorization changed frozen configuration")
    if auth["source_sha256"] != inventory(root)["source_sha256"]:
        raise ValueError("tiered execution source changed")
    verified_ref(root, lock["source_diff"])
    config = tiered_experiment_profile(lock["profile"])
    if (
        config.model_dump(mode="json") != lock["config"]
        or tiered.template_hash(config) != lock["template_hash"]
    ):
        raise ValueError("tiered config or templates changed")
    binding = ProviderBinding.model_validate(lock["binding"])
    if ProfileResolver().resolve("deepseek", config_path=root / "providers.toml") != binding:
        raise ValueError("frozen tiered binding changed")
    if len(lock["cases"]) != 2 or len({c["identity"] for c in lock["cases"]}) != 2:
        raise ValueError("two explicitly frozen D1 cases required")
    for case in lock["cases"]:
        source = read(verified_ref(root, case["source"]))
        frozen = read(verified_ref(root, case["preflight"]))
        current = capture_source(source, binding, config, case["identity"], root)
        if current != frozen:
            raise ValueError("production frozen request or admission changed")
    _, remaining = account(root, lock["parent_ledger"], revision)
    if remaining < 2.75:
        raise ValueError("continuous budget cannot reserve next case")
    if not check_only:
        if not auth.get("authorization_basis"):
            raise ValueError("explicit authorization basis is missing")
        evidence = lock.get("verification", {})
        if not evidence.get("p0_gate") or not evidence.get("linux_gate"):
            raise ValueError("offline verification evidence is not complete")
        for record in evidence.get("evidence", {}).values():
            verified_ref(root, record)
        if lock.get("prices") != CNY_RATES or not lock.get("pricing_verified_utc"):
            raise ValueError("current pricing has not been verified and frozen")
        for case in lock["cases"]:
            facts = read(verified_ref(root, case["facts"]))
            if (
                facts.get("status") != "ready"
                or not facts.get("items")
                or (facts.get("source_sha256") != case["source"]["sha256"])
            ):
                raise ValueError("source facts checklist required before real calls")
    return lock, binding, config, remaining


def verify_source_review(path, row):
    review = read(path)
    if review.get("status") != "passed" or review.get("result_sha256") != digest(row):
        raise ValueError("previous source semantic review missing or stale")
    requirements = (
        "constraints_preserved",
        "unfinished_preserved",
        "uncertainty_preserved",
        "no_false_test_success",
        "evidence_relationships_preserved",
    )
    if not review.get("items") or any(
        not all(item.get(k) is True for k in requirements)
        or not all(item.get(k) for k in ("reviewer", "source_refs", "notes"))
        for item in review["items"]
    ):
        raise ValueError("complete source semantic review required")
    return review


def run(root, authorization_path, *, check_only=False, provider=None):
    from decimal import Decimal

    from patchloop.evaluation.retrieval_cny import CnyTrialProvider
    from patchloop.evaluation.swebench import EvaluationBudgetLedger

    auth = read(authorization_path)
    lock, binding, cfg, remaining = verify(root, auth, check_only=check_only)
    if check_only:
        rows = [read(verified_ref(root, c["preflight"])) for c in lock["cases"]]
        return {
            "verified": True,
            "paid_calls": 0,
            "remaining_cny": str(remaining),
            "preflight_passed": all(r["passed"] for r in rows),
            "cases": [
                {
                    "identity": c["identity"],
                    "passed": r["passed"],
                    "reason_code": r.get("reason_code"),
                    "available_tiers": r.get(
                        "available_tiers", r.get("capacity", {}).get("available_tiers")
                    ),
                }
                for c, r in zip(lock["cases"], rows, strict=True)
            ],
        }
    if auth["stage"] != "D1":
        return run_runtime_single(root, auth, lock, binding, cfg, provider)
    out = output_root(root, auth["revision"])
    process_lock = out / "batch.lock"
    process_lock.open("x").close()
    try:
        verify(root, auth, check_only=False)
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
        results_path = out / "D1/results.json"
        results = read(results_path) if results_path.exists() else []
        entries, _ = account(root, lock["parent_ledger"], auth["revision"])
        case_ids = {c["identity"] for c in lock["cases"]}
        if set(entries["entries"]) & case_ids != {r["identity"] for r in results}:
            raise ValueError("unfinished case requires zero-call receipt audit")
        if any(not r["passed"] for r in results) or len(results) == 2:
            return {
                "results": results,
                "paid_calls_added": 0,
                "stage_gate": False,
                "stop_reason": "terminal_failure"
                if len(results) < 2
                else "semantic_review_required",
            }
        number = len(results)
        if number:
            previous = results[-1]
            review_path = out / "D1" / previous["identity"] / "review.json"
            if not review_path.exists():
                raise ValueError("previous source semantic review required before next case")
            verify_source_review(review_path, previous)
        case = lock["cases"][number]
        preflight = read(verified_ref(root, case["preflight"]))
        if not preflight["passed"]:
            return {
                "results": results,
                "paid_calls_added": 0,
                "stage_gate": False,
                "stop_reason": preflight["reason_code"],
                "preflight_failure": preflight,
            }
        source = read(verified_ref(root, case["source"]))
        directory = out / "D1" / case["identity"]
        ledger.reserve(case["identity"], 2.75)
        if provider is None:
            from patchloop.providers.config import CredentialResolver
            from patchloop.providers.factory import ProviderFactory
            from patchloop.providers.transport import HttpxTransport

            credential = CredentialResolver().resolve(binding, env_file=root / ".env")
            provider = ProviderFactory().create(
                binding,
                HttpxTransport(binding.base_url, credential=credential, config=binding.transport),
            )
        metered = CnyTrialProvider(provider, binding, Decimal("2.75"), directory / "receipt.json")
        store = SQLiteStore(directory / "state.sqlite")
        runtime = DiagnosticRuntime(
            metered,
            ToolGateway(ToolContext(root), []),
            event_logger=EventLogger(directory / "trace.jsonl"),
            state_store=store,
            source=source,
        )
        task = diagnostic_task(source, binding, cfg, case["identity"], root)
        result = runtime.run(task)
        metered.save()
        checkpoint = store.get_checkpoint(task.id)
        intent = checkpoint.pending_context_compaction or checkpoint.last_tiered_compaction
        tier_state = intent.tiered_state if intent else None
        accepted = bool(
            tier_state and tier_state.phase == "accepted" and checkpoint.last_tiered_compaction
        )
        ledger.settle(case["identity"], metered.spent, usage_known=not metered.unknown)
        if tier_state is not None:
            write_json(directory / "tiered-state.json", tier_state.model_dump(mode="json"))
        row = {
            "identity": case["identity"],
            "passed": accepted,
            "cost_cny": str(metered.spent),
            "usage_known": not metered.unknown,
            "api_requests": len(metered.requests),
            "runtime_epoch_committed": accepted,
            "agent_continued": False,
            "semantic_review": "pending" if accepted else "not_eligible",
            "reason_code": tier_state.terminal_reason if tier_state else "missing_intent",
            "tiered_state_ref": ref(root, directory / "tiered-state.json") if tier_state else None,
            "selected_tier": tier_state.selected_tier if tier_state else None,
            "available_tiers": tier_state.available_tiers if tier_state else [],
            "attempts_used": tier_state.attempts_used if tier_state else 0,
            "capacity": tier_state.capacity if tier_state else None,
            "requests": [
                {
                    "request_id": r.request.request_id,
                    "compression_part": r.request.compression_part,
                    "input_fingerprint": r.input_fingerprint,
                    "response_ref": r.response_ref,
                    "failure_receipt_refs": r.failure_receipt_refs,
                    "finish_reason": r.finish_reason,
                    "usage_trusted": r.usage_trusted,
                    "max_output_tokens": r.request.max_output_tokens,
                    **r.observation,
                }
                for r in tier_state.requests
            ]
            if tier_state
            else [],
            "task_ref": ref(root, directory / "state.sqlite"),
            "scope": "independent Runtime compression diagnostic",
        }
        write_json(directory / "result.json", row)
        write_json(directory / "task-result.json", result.model_dump(mode="json"))
        results.append(row)
        write_json(results_path, results)
        return {
            "results": results,
            "paid_calls_added": len(metered.requests),
            "stage_gate": False,
            "stop_reason": "semantic_review_required" if accepted else row["reason_code"],
        }
    finally:
        process_lock.unlink()


def run_runtime_single(root, auth, lock, binding, cfg, provider):
    """Only one explicitly authorized agent-p01/A after both human source reviews."""
    from decimal import Decimal

    from patchloop.evaluation.manifest import repository_tree_sha256
    from patchloop.evaluation.retrieval_agent import run_agent_trial
    from patchloop.evaluation.retrieval_cny import CnyTrialProvider
    from patchloop.evaluation.swebench import EvaluationBudgetLedger
    from patchloop.providers.factory import ProviderFactory

    out = output_root(root, auth["revision"])
    results = read(out / "D1/results.json")
    if len(results) != 2 or any(not r["passed"] for r in results):
        raise ValueError("both D1 cases must pass before the single Runtime trial")
    for row in results:
        verify_source_review(out / "D1" / row["identity"] / "review.json", row)
    identity = (
        "tiered-runtime-agent-p01-A"
        if auth["revision"] == TIERED_REVISION
        else f"{auth['revision']}-runtime-agent-p01-A"
    )
    result_path = out / "runtime-single/result.json"
    if result_path.exists():
        return read(result_path)
    process_lock = out / "batch.lock"
    process_lock.open("x").close()
    try:
        current, _ = account(root, lock["parent_ledger"], auth["revision"])
        if identity in current["entries"]:
            raise ValueError("unfinished Runtime trial requires zero-call audit")
        corpus = root / ".patchloop/retrieval_experiment/corpora/patchloop"
        task_rows = read(root / "benchmarks/retrieval_experiment/agent_tasks.json")
        task_row = next(t for t in task_rows if t["id"] == "agent-p01")
        if auth.get("runtime_source") != {
            "task_sha256": digest(task_row),
            "corpus_sha256": repository_tree_sha256(corpus),
        }:
            raise ValueError("runtime-single must explicitly freeze old task and corpus")
        ledger = EvaluationBudgetLedger(
            out / "ledger-cny.json", 25, currency="CNY", allow_unknown=True
        )
        ledger.reserve(identity, 2.75)
        metered = CnyTrialProvider(
            provider or ProviderFactory().create(binding),
            binding,
            Decimal("2.75"),
            out / "runtime-single/receipt.json",
        )
        from patchloop.domain import TaskBudget

        budget = TaskBudget.model_validate(
            read(verified_ref(root, lock["cases"][0]["source"]))["task"]["budget"]
        )
        result = run_agent_trial(
            metered,
            arm="A",
            corpus=corpus,
            cache_directory=out / "runtime-single/index",
            corpus_sha256=auth["runtime_source"]["corpus_sha256"],
            state_directory=out / "runtime-single/state",
            task_id=identity,
            prompt=task_row["prompt"],
            binding=binding,
            budget=budget,
            exploration_policy="bounded_v1",
            compression_policy="tiered_summary_v1",
            tiered_compaction=cfg,
        )
        metered.save()
        ledger.settle(identity, metered.spent, usage_known=not metered.unknown)
        checkpoint = SQLiteStore(out / "runtime-single/state/state.sqlite").get_checkpoint(identity)
        accepted = checkpoint.last_tiered_compaction
        continued = bool(
            accepted
            and accepted.tiered_state
            and any(
                r["request_id"]
                not in {s.request.request_id for s in accepted.tiered_state.requests}
                for r in metered.requests[-1:]
            )
        )
        report = {
            "identity": identity,
            "task_status": result.status.value,
            "runtime_epoch_committed": bool(accepted),
            "agent_continued": continued,
            "compaction_gate": bool(accepted) and continued,
            "retrieval_quality": "requires separate scoring",
            "usage_known": not metered.unknown,
            "cost_cny": str(metered.spent),
            "api_requests": len(metered.requests),
        }
        write_json(result_path, report)
        return report
    finally:
        process_lock.unlink()
