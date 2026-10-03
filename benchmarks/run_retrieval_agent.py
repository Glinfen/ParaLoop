"""Run an authorized P3-04 Agent batch through the production Runtime."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import perf_counter

from pydantic import TypeAdapter

from patchloop.domain import Task, TaskBudget
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_agent import run_agent_trial
from patchloop.evaluation.retrieval_experiment import AgentGold, AgentTask, OfflineGold
from patchloop.evaluation.retrieval_lock import (
    source_digest,
    verify_agent_budget_revision,
    verify_gold_review,
    verify_holdout_overlap,
    verify_offline_development,
    verify_offline_holdout,
    verify_query_provenance,
)
from patchloop.evaluation.retrieval_runtime_repair import (
    DIAGNOSTIC_REVISION,
    RECOVERY_REVISION,
    REVISION,
    check_rows,
    completed_answer,
    sample_key,
    verify_diagnostic,
    verify_diagnostic_authorization,
    verify_e2_score,
    verify_recovery,
    verify_recovery_authorization,
)
from patchloop.evaluation.retrieval_runtime_repair import (
    verify as verify_repair,
)
from patchloop.evaluation.retrieval_runtime_repair import (
    verify_authorization as verify_repair_authorization,
)
from patchloop.evaluation.retrieval_scoring import runtime_failure_attribution
from patchloop.evaluation.swebench import EvaluationBudgetLedger, write_json
from patchloop.providers import CredentialResolver, ProfileResolver, ProviderFactory
from patchloop.providers.transport import HttpxTransport


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _spent(ledger_path: Path, stage: str | None = None, *, allow_unknown: bool = False) -> Decimal:
    if not ledger_path.exists():
        return Decimal(0)
    data = json.loads(ledger_path.read_text(encoding="utf-8"))
    if Decimal(str(data["limit_usd"])) != Decimal(100):
        raise ValueError("shared ledger differs from the locked total ceiling")
    entries = data["entries"]
    if any(
        entry["state"] not in ({"settled", "unknown"} if allow_unknown else {"settled"})
        for entry in entries.values()
    ):
        raise ValueError("outstanding or unknown usage blocks further model calls")
    if any(
        not Decimal(entry["cost_usd"]).is_finite()
        or not 0 <= Decimal(entry["cost_usd"]) <= Decimal(entry["cap_usd"])
        for entry in entries.values()
    ):
        raise ValueError("invalid settled usage in shared ledger")
    return sum(
        (
            Decimal(entry["cap_usd"] if entry["state"] == "unknown" else entry["cost_usd"])
            for key, entry in entries.items()
            if stage is None or key.startswith(stage + ":")
        ),
        Decimal(0),
    )


class DiagnosticBudgetLedger(EvaluationBudgetLedger):
    """Keep unknown receipts visible while charging their full cap to the local ceiling."""

    def reserve(self, identity: str, cap_usd: float) -> None:
        cap = Decimal(str(cap_usd))
        if not cap.is_finite() or cap <= 0:
            raise ValueError("invalid diagnostic task cap")
        with self._transaction() as data:
            entries = data["entries"]
            if identity in entries or any(
                entry["state"] == "reserved" for entry in entries.values()
            ):
                raise ValueError("duplicate or outstanding diagnostic request")
            spent = sum(
                (
                    Decimal(entry["cap_usd"] if entry["state"] == "unknown" else entry["cost_usd"])
                    for entry in entries.values()
                ),
                Decimal(0),
            )
            if spent + cap > self.limit:
                raise ValueError("diagnostic budget ceiling reached")
            entries[identity] = {"state": "reserved", "cap_usd": str(cap)}


def _result_row(
    result: Task,
    task_id: str,
    repeat: int,
    arm: str,
    state: Path,
    elapsed_ms: float | None,
    *,
    repair: bool,
    corpus_drift: bool = False,
) -> dict:
    report = result.report
    known = bool(
        report
        and report.cost_status == "estimated"
        and not report.unknown_usage_attempts
        and not report.unknown_model_usage_calls
        and report.reserved_cost_usd == 0
    )
    attribution = runtime_failure_attribution(result, state / "trace.jsonl")
    return {
        "task_id": task_id,
        "repeat": repeat,
        "arm": arm,
        "status": "corpus_drift" if corpus_drift else result.status.value,
        "runtime_condition": result.runtime_condition.value,
        "cost_usd": report.cost_usd if known else None,
        "usage_known": known,
        "state_directory": str(state),
        "elapsed_ms": elapsed_ms,
        "scoring_status": "not scorable; corpus drift"
        if corpus_drift
        else "pending blinded Agent review",
        "failure_attribution_version": "runtime-repair.v1",
        "failure_attribution": attribution,
        "scorable_answer": completed_answer(result),
        "stop_batch": repair
        and (
            corpus_drift
            or attribution
            in {
                "state_consistency",
                "local_admission_mismatch",
                "uncontrolled_compression",
                "unknown_usage",
                "infrastructure_failure",
                "cumulative_budget_exhausted",
            }
        ),
    }


def run(
    root: Path,
    *,
    stage: str,
    authorization_path: Path,
    profile_id: str,
    model: str,
    per_trial_cap_usd: float,
    stage_cap_usd: float,
    total_cap_usd: float,
    revision: str | None = None,
    substage: str | None = None,
) -> Path:
    private = root / ".patchloop" / "retrieval_experiment"
    public = root / "benchmarks" / "retrieval_experiment"
    diagnostic = revision == DIAGNOSTIC_REVISION
    repair = revision in {REVISION, RECOVERY_REVISION, DIAGNOSTIC_REVISION}
    if revision not in {None, "v1", "budget-v2", REVISION, RECOVERY_REVISION, DIAGNOSTIC_REVISION}:
        raise ValueError("unknown protocol revision")
    if repair and (
        (
            stage == "development"
            and (
                revision in {RECOVERY_REVISION, DIAGNOSTIC_REVISION} or substage not in {"E1", "E2"}
            )
        )
        or (stage == "holdout" and substage != "E3")
    ):
        raise ValueError("repair requires explicit E1/E2 development or E3 holdout schedule")
    if not repair and substage is not None:
        raise ValueError("substages require the active runtime repair revision")
    protocol_directory = private / "revisions" / revision if repair else private
    preflight_path = protocol_directory / "agent-preflight.json"
    preflight = json.loads(preflight_path.read_text(encoding="utf-8"))
    protocol_lock = json.loads(
        (protocol_directory / "protocol-lock.json").read_text(encoding="utf-8")
    )
    schedule_lock = json.loads((protocol_directory / "schedule.json").read_text(encoding="utf-8"))
    if any(preflight.get(key) != value for key, value in protocol_lock.items()):
        raise ValueError("Agent preflight differs from protocol lock")
    if preflight.get("schedule") != schedule_lock:
        raise ValueError("Agent schedule differs from frozen schedule")
    authorization = json.loads(authorization_path.read_text(encoding="utf-8"))
    if repair:
        if diagnostic:
            verify_diagnostic(root, protocol_directory)
            verify_diagnostic_authorization(authorization, preflight, substage)
        elif revision == RECOVERY_REVISION:
            verify_recovery(root, protocol_directory)
            verify_recovery_authorization(authorization, preflight, substage)
        else:
            verify_repair(root, protocol_directory)
            verify_repair_authorization(authorization, preflight, substage)
    if preflight["source_sha256"] != source_digest(root):
        raise ValueError("source changed after preflight")
    if authorization.get("experiment") != "P3-04" or authorization.get("approved") is not True:
        raise ValueError("explicit P3-04 batch authorization is required")
    if authorization.get("manifest_sha256") != preflight["manifest_sha256"]:
        raise ValueError("authorization applies to a different corpus manifest")
    if authorization.get("source_sha256") != preflight["source_sha256"]:
        raise ValueError("authorization applies to different experiment code")
    if Decimal(str(authorization.get("limit_usd", 0))) != Decimal(100):
        raise ValueError("P3-04 authorization must specify the locked USD 100 ceiling")
    if not authorization.get("authorized_by") or not authorization.get("authorized_at"):
        raise ValueError("authorization identity and date are required")
    if not authorization.get("billing_evidence"):
        raise ValueError("proxy billing evidence is required")
    if (
        profile_id != preflight["provider"]["profile_id"]
        or model != preflight["provider"]["model"]
        or Decimal(str(per_trial_cap_usd)) != Decimal("1.5")
        or Decimal(str(total_cap_usd)) != Decimal(100)
    ):
        raise ValueError("requested Provider or task/total caps differ from frozen preflight")

    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    if _sha(public / "manifest.json") != preflight["manifest_sha256"]:
        raise ValueError("manifest changed after preflight")
    revision_id = preflight.get("protocol_revision", "v1")
    if revision is not None and revision_id != revision:
        raise ValueError("requested revision differs from preflight")
    if revision_id not in {"v1", REVISION, RECOVERY_REVISION, DIAGNOSTIC_REVISION}:
        revision = verify_agent_budget_revision(root, private, manifest)
        if (
            revision_id != revision["revision_id"]
            or preflight["task_budget"] != revision["task_budget"]
            or preflight.get("offline_source_sha256") != manifest["source_sha256"]
        ):
            raise ValueError("Agent budget revision differs from frozen preflight")
    agent_path = public / "agent_tasks.json"
    gold_path = private / "gold" / "agent_gold.json"
    offline_path = public / "offline_tasks.json"
    offline_gold_path = private / "gold" / "offline_gold.json"
    if _sha(agent_path) != preflight["agent_tasks_sha256"]:
        raise ValueError("Agent task list changed after preflight")
    if _sha(gold_path) != preflight["agent_gold_sha256"]:
        raise ValueError("private Agent gold changed after preflight")
    if (
        _sha(offline_path) != preflight["offline_tasks_sha256"]
        or _sha(offline_gold_path) != preflight["offline_gold_sha256"]
        or _sha(private / "gold" / "offline_gold_development.json")
        != preflight["offline_gold_development_sha256"]
        or _sha(private / "gold" / "agent_gold_development.json")
        != preflight["agent_gold_development_sha256"]
    ):
        raise ValueError("offline task or gold changed after preflight")
    tasks = TypeAdapter(list[AgentTask]).validate_json(agent_path.read_text(encoding="utf-8"))
    TypeAdapter(list[AgentGold]).validate_json(gold_path.read_text(encoding="utf-8"))
    TypeAdapter(list[OfflineGold]).validate_json(offline_gold_path.read_text(encoding="utf-8"))
    verify_gold_review(
        private,
        preflight["manifest_sha256"],
        offline_path,
        agent_path,
        offline_gold_path,
        gold_path,
    )
    verify_query_provenance(
        private,
        preflight["manifest_sha256"],
        preflight["offline_tasks_sha256"],
        offline_path,
    )
    verify_holdout_overlap(
        private,
        preflight["manifest_sha256"],
        preflight["offline_tasks_sha256"],
        preflight["agent_tasks_sha256"],
    )
    verify_offline_development(
        private,
        preflight["manifest_sha256"],
        preflight.get("offline_source_sha256", preflight["source_sha256"]),
        preflight["offline_tasks_sha256"],
        preflight["offline_gold_development_sha256"],
    )
    verify_offline_holdout(
        private,
        preflight["manifest_sha256"],
        preflight.get("offline_source_sha256", preflight["source_sha256"]),
        preflight["offline_tasks_sha256"],
        preflight["offline_gold_sha256"],
    )
    by_task = {task.id: task for task in tasks}
    development_revision = (
        REVISION if revision in {RECOVERY_REVISION, DIAGNOSTIC_REVISION} else revision_id
    )
    repair_development = private / "runs" / ("development-" + development_revision)
    prior_rows = (
        json.loads((repair_development / "results.json").read_text(encoding="utf-8"))
        if repair and (repair_development / "results.json").is_file()
        else []
    )
    if repair and substage == "E3":
        check_rows(prior_rows, [*preflight["schedule"]["E1"], *preflight["schedule"]["E2"]], 5)
        report_path = repair_development / "score-report.json"
        verify_e2_score(
            json.loads(report_path.read_text(encoding="utf-8")),
            preflight.get("development_source_sha256", preflight["source_sha256"]),
        )
        if (
            _sha(report_path) != authorization.get("development_score_report_sha256")
            or (
                not diagnostic
                and authorization.get("agent_holdout_unexecuted_unexposed") is not True
            )
            or authorization.get("selected_contrast") != "A_B"
        ):
            raise ValueError("E3 requires matching blinded development decision and holdout audit")
    if repair:
        schedule_key = substage
        stage_cap = Decimal(27 if stage == "development" else 72)
    elif stage == "holdout":
        if authorization.get("holdout_overlap_checked") is not True:
            raise ValueError("Agent holdout overlap check is pending")
        if authorization.get("selected_contrast") not in {"A_B", "B_C"}:
            raise ValueError("a development-selected contrast is required")
        development_runs = [
            path
            for path in (private / "runs").glob("development-*")
            if path.is_dir()
            and (path / "configuration.json").is_file()
            and json.loads((path / "configuration.json").read_text(encoding="utf-8")).get(
                "source_sha256"
            )
            == preflight["source_sha256"]
        ]
        if len(development_runs) != 1:
            raise ValueError("holdout requires exactly one frozen development Agent batch")
        development_report_path = development_runs[0] / "score-report.json"
        development_report = json.loads(development_report_path.read_text(encoding="utf-8"))
        if (
            development_report.get("batch_status") != "complete"
            or development_report.get("source_sha256") != preflight["source_sha256"]
            or development_report.get("selected_contrast") != authorization["selected_contrast"]
            or _sha(development_report_path) != authorization.get("development_score_report_sha256")
        ):
            raise ValueError("holdout contrast differs from the frozen development decision")
        schedule_key = "holdout_" + authorization["selected_contrast"]
        stage_cap = Decimal(72)
    elif stage == "development":
        schedule_key = "development"
        stage_cap = Decimal(27)
    else:
        raise ValueError("unknown Agent stage")
    if Decimal(str(stage_cap_usd)) != stage_cap:
        raise ValueError("requested stage cap differs from frozen preflight")
    schedule = preflight["schedule"][schedule_key]
    map_gate_path = private / "map-gate.json"
    map_gate = (
        json.loads(map_gate_path.read_text(encoding="utf-8")) if map_gate_path.is_file() else {}
    )
    map_ready = bool(
        map_gate.get("passed") is True
        and map_gate.get("manifest_sha256") == preflight["manifest_sha256"]
        and map_gate.get("source_sha256") == preflight["source_sha256"]
    )
    if stage == "holdout" and authorization["selected_contrast"] == "B_C" and not map_ready:
        raise ValueError("B/C holdout requires a passed frozen map correctness gate")
    if stage == "development" and not map_ready:
        schedule = [
            {**block, "arms": [arm for arm in block["arms"] if arm != "C"]} for block in schedule
        ]
    records = {record["repository_id"]: record for record in manifest["repositories"]}

    ledger_path = private / (
        "evaluation-budget-v6-diagnostic.json" if diagnostic else "evaluation-budget.json"
    )
    # Re-read old spend and unknown reservations before credentials or a new batch.
    _spent(ledger_path, allow_unknown=diagnostic)
    run_name = (
        stage + "-" + revision
        if repair
        else stage + "-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    )
    run_dir = private / "runs" / run_name
    full_schedule = (
        [*preflight["schedule"]["E1"], *preflight["schedule"]["E2"]]
        if repair and stage == "development"
        else schedule
    )
    configuration = {
        "stage": stage,
        "preflight_sha256": _sha(preflight_path),
        "source_sha256": preflight["source_sha256"],
        "offline_source_sha256": preflight.get("offline_source_sha256", preflight["source_sha256"]),
        "protocol_revision": revision_id,
        "provider": preflight["provider"],
        "schedule": full_schedule,
        "map_correctness_gate_passed": map_ready,
        "budget_ledger": str(ledger_path),
    }
    results = []
    if repair and (run_dir / "configuration.json").is_file():
        if (
            json.loads((run_dir / "configuration.json").read_text(encoding="utf-8"))
            != configuration
        ):
            raise ValueError("existing repair batch differs from frozen source or schedule")
        results = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
        keys = [sample_key(row) for row in results]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate completed samples in repair batch")
        if any(row.get("stop_batch") for row in results):
            raise ValueError("repair batch was stopped; a new revision is required")
    elif run_dir.exists():
        raise ValueError("incomplete batch directory requires an audit")
    completed = {sample_key(row) for row in results}
    pending_blocks = [
        {
            **block,
            "arms": [
                arm
                for arm in block["arms"]
                if (block["task_id"], block.get("repeat", 1), arm) not in completed
            ],
        }
        for block in schedule
    ]
    if repair:
        entries = (
            json.loads(ledger_path.read_text(encoding="utf-8"))["entries"]
            if ledger_path.is_file()
            else {}
        )
        expected_keys = {
            (block["task_id"], block.get("repeat", 1), arm)
            for block in full_schedule
            for arm in block["arms"]
        }
        if not completed <= expected_keys:
            raise ValueError("repair results contain samples outside the locked schedule")
        for row in results:
            identity = f"{stage}:{revision}:{row['task_id']}:{row.get('repeat', 1)}:{row['arm']}"
            entry = entries.get(identity, {})
            diagnostic_unknown = (
                diagnostic
                and row.get("usage_known") is False
                and row.get("failure_attribution") == "unknown_usage"
                and row.get("stop_batch") is False
                and entry.get("state") == "unknown"
            )
            if not diagnostic_unknown and (
                entry.get("state") != "settled"
                or not row.get("usage_known")
                or Decimal(entry["cost_usd"]) != Decimal(str(row["cost_usd"]))
            ):
                raise ValueError("completed repair result differs from shared ledger")
        recovered_rows = False
        for block in full_schedule:
            for arm in block["arms"]:
                identity = f"{stage}:{revision}:{block['task_id']}:{block.get('repeat', 1)}:{arm}"
                key = (block["task_id"], block.get("repeat", 1), arm)
                if identity not in entries or key in completed:
                    continue
                state = run_dir / identity.replace(":", "-")
                path = state / "result.json"
                if not path.resolve().is_relative_to(run_dir.resolve()) or not path.is_file():
                    raise ValueError(
                        "settled sample has no durable result; audit without rerunning"
                    )
                result = Task.model_validate_json(path.read_text(encoding="utf-8"))
                row = _result_row(result, *key, state, None, repair=True)
                if diagnostic and row["failure_attribution"] == "unknown_usage":
                    row["stop_batch"] = False
                    row["diagnostic_transport_failure"] = True
                matching_settled = (
                    row["usage_known"]
                    and entries[identity]["state"] == "settled"
                    and Decimal(entries[identity]["cost_usd"]) == Decimal(str(row["cost_usd"]))
                )
                matching_unknown = (
                    diagnostic
                    and not row["usage_known"]
                    and entries[identity]["state"] == "unknown"
                    and row["failure_attribution"] == "unknown_usage"
                )
                if result.id != identity.replace(":", "-") or not (
                    matching_settled or matching_unknown
                ):
                    raise ValueError("settled sample receipt conflicts with shared ledger")
                results.append(row)
                completed.add(key)
                recovered_rows = True
        if recovered_rows:
            write_json(run_dir / "results.json", results)
        if any(row.get("stop_batch") for row in results):
            raise ValueError("repair batch was stopped; a new revision is required")
        if substage == "E2":
            check_rows(results, preflight["schedule"]["E1"], 2)
        pending_blocks = [
            {
                **block,
                "arms": [
                    arm
                    for arm in block["arms"]
                    if (block["task_id"], block.get("repeat", 1), arm) not in completed
                ],
            }
            for block in schedule
        ]
        if stage == "holdout":
            old_holdout = [
                key
                for key in entries
                if key.startswith("holdout:")
                and not key.startswith(f"holdout:{revision}:")
                and not (
                    revision == RECOVERY_REVISION
                    and key == preflight["recovery_prior_holdout_entry"]
                )
            ]
            if old_holdout:
                raise ValueError("Agent holdout already executed under another revision")
    next_cap = next(
        (Decimal("1.5") * len(block["arms"]) for block in pending_blocks if block["arms"]),
        Decimal(0),
    )
    if _spent(ledger_path, stage, allow_unknown=diagnostic) + next_cap > stage_cap:
        raise ValueError("remaining stage budget cannot cover the next paired block")
    formal_reserve = Decimal(72) if repair and stage == "development" else Decimal(0)
    if _spent(ledger_path, allow_unknown=diagnostic) + next_cap + formal_reserve > Decimal(100):
        raise ValueError("remaining budget cannot preserve the formal reserve")
    if not any(block["arms"] for block in pending_blocks):
        return run_dir

    # Credential resolution is deliberately after all offline file and approval checks.
    binding = ProfileResolver().resolve(
        profile_id, model, config_path=root / "providers.toml", env_file=root / ".env"
    )
    expected = preflight["provider"]
    if repair and binding.model_dump(mode="json") != preflight["binding"]:
        raise ValueError("Provider binding differs from runtime repair lock")
    if (
        binding.profile_id != expected["profile_id"]
        or binding.model != expected["model"]
        or binding.base_url != expected["base_url"]
        or binding.protocol.value != expected["protocol"]
        or binding.generation.model_dump(mode="json") != expected["generation"]
    ):
        raise ValueError("Provider profile, model, endpoint or generation changed after preflight")
    pricing = binding.pricing.model_dump(mode="json") if binding.pricing else None
    if pricing != expected["pricing"] or pricing != authorization.get("verified_pricing"):
        raise ValueError("proxy pricing is not verified against the frozen configuration")
    if binding.base_url != authorization.get("proxy_url"):
        raise ValueError("authorized proxy identity differs from the resolved endpoint")
    credential = CredentialResolver().resolve(binding, env_file=root / ".env")
    transport = HttpxTransport(binding.base_url, credential=credential, config=binding.transport)
    provider = ProviderFactory().create(binding, transport)

    ledger = (
        DiagnosticBudgetLedger(ledger_path, total_cap_usd)
        if diagnostic
        else EvaluationBudgetLedger(ledger_path, total_cap_usd)
    )
    run_dir.mkdir(parents=True, exist_ok=repair)
    write_json(run_dir / "configuration.json", configuration)
    write_json(run_dir / f"authorization-{substage or stage}.json", authorization)
    write_json(run_dir / "results.json", results)
    for block in pending_blocks:
        block_cap = Decimal("1.5") * len(block["arms"])
        if _spent(ledger_path, stage, allow_unknown=diagnostic) + block_cap > stage_cap:
            raise ValueError("remaining stage budget cannot cover the next paired block")
        if _spent(ledger_path, allow_unknown=diagnostic) + block_cap + formal_reserve > Decimal(
            100
        ):
            raise ValueError("remaining total budget cannot cover the next paired block")
        task = by_task[block["task_id"]]
        record = records[task.repository_id]
        corpus = private / "corpora" / task.repository_id
        for arm in block["arms"]:
            if repository_tree_sha256(corpus) != record["corpus_sha256"]:
                raise ValueError("corpus drift before model call")
            repeat = block.get("repeat", 1)
            identity = f"{stage}:{task.id}:{repeat}:{arm}"
            if revision_id != "v1":
                identity = f"{stage}:{revision_id}:{task.id}:{repeat}:{arm}"
            state = run_dir / identity.replace(":", "-")
            runtime_task_id = identity.replace(":", "-")
            ledger.reserve(identity, per_trial_cap_usd)
            # An exception leaves the reservation outstanding for an explicit audit.
            started = perf_counter()
            try:
                result = run_agent_trial(
                    provider,
                    arm=arm,
                    corpus=corpus,
                    cache_directory=private / "index",
                    corpus_sha256=record["corpus_sha256"],
                    state_directory=state,
                    task_id=runtime_task_id,
                    prompt=task.prompt,
                    binding=binding,
                    budget=TaskBudget(
                        **{
                            key: preflight["task_budget"][key]
                            for key in (
                                "max_steps",
                                "max_seconds",
                                "max_context_tokens",
                                "max_input_tokens",
                                "max_output_tokens",
                            )
                        },
                        max_tool_output_chars=preflight["task_budget"]["max_tool_result_chars"],
                        max_cost_usd=per_trial_cap_usd,
                    ),
                )
            except Exception as exc:
                results.append(
                    {
                        "task_id": task.id,
                        "repeat": repeat,
                        "arm": arm,
                        "status": "infrastructure_failure",
                        "runtime_condition": "unknown",
                        "cost_usd": None,
                        "usage_known": False,
                        "state_directory": str(state),
                        "elapsed_ms": (perf_counter() - started) * 1000,
                        "exception_type": type(exc).__name__,
                        "scoring_status": "not scorable; reservation remains outstanding",
                    }
                )
                write_json(run_dir / "results.json", results)
                raise
            report = result.report
            corpus_drift = repository_tree_sha256(corpus) != record["corpus_sha256"]
            usage_known = bool(
                report
                and report.cost_status == "estimated"
                and not report.unknown_usage_attempts
                and not report.unknown_model_usage_calls
                and report.reserved_cost_usd == 0
            )
            cost = report.cost_usd if report else 0
            ledger.settle(identity, cost, usage_known=usage_known)
            row = _result_row(
                result,
                task.id,
                repeat,
                arm,
                state,
                (perf_counter() - started) * 1000,
                repair=repair,
                corpus_drift=corpus_drift,
            )
            if diagnostic and row["failure_attribution"] == "unknown_usage":
                row["stop_batch"] = False
                row["diagnostic_transport_failure"] = True
            results.append(row)
            write_json(run_dir / "results.json", results)
            print(f"{identity}: {row['status']}, usage_known={usage_known}", flush=True)
            if not usage_known and not diagnostic:
                raise ValueError("unknown model usage blocks further calls")
            if corpus_drift:
                raise ValueError("corpus changed during Agent trial")
            if row["stop_batch"]:
                raise ValueError("repair reliability stop condition reached")
    return run_dir


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", required=True, choices=["development", "holdout"])
    parser.add_argument("--authorization", required=True, type=Path)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--per-trial-cap-usd", required=True, type=float)
    parser.add_argument("--stage-cap-usd", required=True, type=float)
    parser.add_argument("--total-cap-usd", required=True, type=float)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument(
        "--revision", choices=["v1", "budget-v2", REVISION, RECOVERY_REVISION, DIAGNOSTIC_REVISION]
    )
    parser.add_argument("--substage", choices=["E1", "E2", "E3"])
    args = parser.parse_args()
    print(
        run(
            args.root.resolve(strict=True),
            stage=args.stage,
            authorization_path=args.authorization.resolve(strict=True),
            profile_id=args.provider,
            model=args.model,
            per_trial_cap_usd=args.per_trial_cap_usd,
            stage_cap_usd=args.stage_cap_usd,
            total_cap_usd=args.total_cap_usd,
            revision=args.revision,
            substage=args.substage,
        )
    )


if __name__ == "__main__":
    main()
