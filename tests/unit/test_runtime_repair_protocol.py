"""Repair revisions cannot authorize calls, reset spend, or rerun completed samples."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from benchmarks import run_retrieval_agent as runner
from patchloop.domain import Task, TaskReport, TaskStatus
from patchloop.evaluation import retrieval_runtime_repair as repair
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.swebench import write_json
from patchloop.providers.contracts import (
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderGeneration,
    ProviderPricing,
    ProviderProtocol,
)


@pytest.fixture
def repair_batch(tmp_path, monkeypatch):
    private = tmp_path / ".patchloop/retrieval_experiment"
    public = tmp_path / "benchmarks/retrieval_experiment"
    public.mkdir(parents=True)
    (private / "gold").mkdir(parents=True)
    source = tmp_path / "runtime.py"
    source.write_text("original runtime")
    retrieval = tmp_path / "src/patchloop/intelligence/search.py"
    retrieval.parent.mkdir(parents=True)
    retrieval.write_text("frozen retrieval logic")
    paths = sorted([source, retrieval])
    monkeypatch.setattr(repair, "_source_paths", lambda _root: paths)
    monkeypatch.setattr("patchloop.evaluation.retrieval_lock._source_paths", lambda _root: paths)
    baseline_inventory = private / "source-inventory.json"
    write_json(baseline_inventory, {"files": repair.inventory(tmp_path)})
    write_json(
        private / "agent-budget-revision.json",
        {
            "baseline_inventory_path": baseline_inventory.name,
            "baseline_inventory_sha256": repair.sha(baseline_inventory),
        },
    )
    binding = ProviderBinding(
        profile_id="local-openai",
        model="gpt-5.6-luna",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        base_url="https://fixture.invalid",
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(
            tools=True, context_window_tokens=128000, max_output_tokens=8192
        ),
        generation=ProviderGeneration(max_output_tokens=8192),
        pricing=ProviderPricing(version="fixture", input_per_million=0, output_per_million=0),
    )
    monkeypatch.setattr(repair.ProfileResolver, "resolve", lambda *_args, **_kwargs: binding)
    metadata, development, holdout, repositories = [], [], [], []
    for prefix, repository in (("d", "django"), ("p", "patchloop"), ("r", "requests")):
        corpus = private / "corpora" / repository
        corpus.mkdir(parents=True)
        (corpus / "sample.py").write_text("fixture evidence")
        repositories.append(
            {"repository_id": repository, "corpus_sha256": repository_tree_sha256(corpus)}
        )
        for number in range(1, 7):
            task_id = f"agent-{prefix}{number:02}"
            metadata.append(
                {
                    "id": task_id,
                    "repository_id": repository,
                    "revision": "fixed",
                    "family_id": task_id,
                    "split": "development" if number <= 2 else "holdout",
                    "category": "feature",
                    "language": "en",
                    "prompt": "Find evidence",
                }
            )
            if number <= 2:
                development.append({"task_id": task_id, "arms": ["A", "B", "C"]})
            else:
                holdout.extend(
                    {
                        "task_id": task_id,
                        "repeat": repeat,
                        "arms": ["A", "B"] if repeat == 1 else ["B", "A"],
                    }
                    for repeat in (1, 2)
                )
    write_json(public / "manifest.json", {"repositories": repositories, "source_sha256": "offline"})
    write_json(public / "agent_tasks.json", metadata)
    write_json(public / "offline_tasks.json", [])
    for name in (
        "agent_gold",
        "offline_gold",
        "agent_gold_development",
        "offline_gold_development",
    ):
        write_json(private / "gold" / (name + ".json"), [])
    expected = {
        "profile_id": binding.profile_id,
        "model": binding.model,
        "base_url": binding.base_url,
        "protocol": binding.protocol.value,
        "generation": binding.generation.model_dump(mode="json"),
        "pricing": binding.pricing.model_dump(mode="json"),
    }
    baseline = {
        "protocol_revision": "budget-v2",
        "source_sha256": "old-runtime",
        "offline_source_sha256": "offline",
        "manifest_sha256": repair.sha(public / "manifest.json"),
        "task_budget": {
            "max_steps": 16,
            "max_seconds": 600,
            "max_context_tokens": 64000,
            "max_input_tokens": 1100000,
            "max_output_tokens": 32000,
            "max_tool_calls": 40,
            "max_tool_result_tokens": 4000,
            "max_tool_result_chars": 16000,
        },
        "provider": expected,
        "limits_usd": {"per_trial": 1.5, "development": 27, "holdout": 72, "total": 100},
        "context_features": {},
        "append_only_optimization": "layered_v1",
        "tool_contract_version": "recovery_v1",
        "schedule": {"development": development, "holdout_A_B": holdout},
    }
    for name in ("agent_tasks", "offline_tasks"):
        baseline[name + "_sha256"] = repair.sha(public / (name + ".json"))
    for name in (
        "agent_gold",
        "offline_gold",
        "agent_gold_development",
        "offline_gold_development",
    ):
        baseline[name + "_sha256"] = repair.sha(private / "gold" / (name + ".json"))
    write_json(private / "agent-preflight.json", baseline)
    write_json(
        private / "evaluation-budget.json",
        {
            "limit_usd": "100",
            "entries": {
                "development:old:1:A": {
                    "state": "settled",
                    "cap_usd": "1.5",
                    "cost_usd": "0.15462832",
                }
            },
        },
    )
    e0 = tmp_path / "e0.json"
    write_json(
        e0,
        {
            "passed": True,
            "source_sha256": repair.source_digest(tmp_path),
            "unknown_usage_attempts": 0,
            "reserved_cost_usd": 0,
        },
    )
    directory = repair.freeze(tmp_path, e0)
    lock = repair.verify(tmp_path, directory)
    authorization = {
        "experiment": "P3-04",
        "approved": True,
        "protocol_revision": repair.REVISION,
        "authorized_substages": ["E1", "E2"],
        "runtime_settings": repair.settings(),
        "limits_usd": lock["limits_usd"],
        "manifest_sha256": lock["manifest_sha256"],
        "source_sha256": lock["source_sha256"],
        "limit_usd": 100,
        "authorized_by": "fixture",
        "authorized_at": "fixture",
        "billing_evidence": "fixture receipt",
        "proxy_url": binding.base_url,
        "verified_pricing": expected["pricing"],
        "schedule_sha256": hashlib.sha256(
            json.dumps(lock["schedule"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    }
    auth_path = tmp_path / "authorization.json"
    write_json(auth_path, authorization)
    for name in (
        "verify_gold_review",
        "verify_query_provenance",
        "verify_holdout_overlap",
        "verify_offline_development",
        "verify_offline_holdout",
    ):
        monkeypatch.setattr(runner, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner.CredentialResolver, "resolve", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "HttpxTransport", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(runner.ProviderFactory, "create", lambda *_args, **_kwargs: object())
    attempts = []

    def trial(_provider, **kwargs):
        attempts.append(kwargs["task_id"])
        state = kwargs["state_directory"]
        state.mkdir()
        result = Task(
            id=kwargs["task_id"],
            goal="fixture",
            repository=str(kwargs["corpus"]),
            status=TaskStatus.COMPLETED,
            report=TaskReport(
                cost_usd=0.01,
                cost_status="estimated",
                summary='{"findings":[],"uncertainties":[],"answer_status":"done"}',
            ),
        )
        (state / "result.json").write_text(result.model_dump_json())
        return result

    monkeypatch.setattr(runner, "run_agent_trial", trial)
    return tmp_path, directory, auth_path, attempts


def invoke(fixture, substage="E1"):
    root, _, auth, _ = fixture
    return runner.run(
        root,
        stage="development",
        authorization_path=auth,
        profile_id="local-openai",
        model="gpt-5.6-luna",
        per_trial_cap_usd=1.5,
        stage_cap_usd=27,
        total_cap_usd=100,
        revision=repair.REVISION,
        substage=substage,
    )


def test_staged_schedule_resumes_without_duplicate_attempts_or_resetting_spend(repair_batch):
    root, directory, _, attempts = repair_batch
    assert len(repair.read(directory / "schedule.json")["E1"]) == 3
    run_dir = invoke(repair_batch)
    assert len(attempts) == 6
    # Settlement can precede the final scheduler row when a process dies.
    rows = repair.read(run_dir / "results.json")
    write_json(run_dir / "results.json", rows[:-1])
    assert invoke(repair_batch) == run_dir
    assert len(attempts) == 6
    assert invoke(repair_batch, "E2") == run_dir
    assert len(attempts) == 12 == len(set(attempts))
    assert runner._spent(
        root / ".patchloop/retrieval_experiment/evaluation-budget.json"
    ) == Decimal("0.27462832")


def test_lock_uses_the_actual_recovery_tool_schema(repair_batch):
    from patchloop.tools.readonly import ReadFileTool

    _, directory, _, _ = repair_batch
    schema = next(
        spec
        for spec in repair.read(directory / "protocol-lock.json")["tool_schemas"]["A"]
        if spec["name"] == "read_file"
    )
    assert schema == ReadFileTool().specification("recovery_v1").model_dump(mode="json")
    assert schema != ReadFileTool().specification("legacy_v1").model_dump(mode="json")


@pytest.mark.parametrize("gate", ["source", "authorization", "budget", "unknown"])
def test_repair_rejects_invalid_gate_before_credentials(repair_batch, monkeypatch, gate):
    root, _directory, auth, attempts = repair_batch
    if gate == "source":
        (root / "runtime.py").write_text("changed capacity settings")
    elif gate == "authorization":
        value = repair.read(auth)
        value["protocol_revision"] = "budget-v2"
        write_json(auth, value)
    else:
        ledger = root / ".patchloop/retrieval_experiment/evaluation-budget.json"
        value = repair.read(ledger)
        value["entries"].update(
            {
                f"development:extra-{index}:1:A": {
                    "cost_usd": "1.4",
                    "cap_usd": "1.5",
                    "state": "settled",
                }
                for index in range(19)
            }
        )
        if gate == "unknown":
            value["entries"]["development:extra-0:1:A"]["state"] = "unknown"
        write_json(ledger, value)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("credentials reached before rejection")

    monkeypatch.setattr(runner.ProfileResolver, "resolve", forbidden)
    with pytest.raises(ValueError):
        invoke(repair_batch)
    assert not attempts


def test_e2_cannot_skip_e1_and_e3_cannot_use_old_or_failed_score(repair_batch):
    with pytest.raises(ValueError, match="incomplete"):
        invoke(repair_batch, "E2")
    with pytest.raises(ValueError, match="E2"):
        repair.verify_e2_score({"batch_status": "complete", "source_sha256": "source"}, "source")


def test_freeze_rejects_changed_retrieval_logic_and_ledger_reset(repair_batch):
    root, directory, _, _ = repair_batch
    (root / "src/patchloop/intelligence/search.py").write_text("new ranking")
    with pytest.raises(ValueError, match="preserve frozen"):
        repair.retrieval_logic_hashes(root, root / ".patchloop/retrieval_experiment")
    ledger = root / ".patchloop/retrieval_experiment/evaluation-budget.json"
    write_json(ledger, {"limit_usd": "100", "entries": {}})
    with pytest.raises(ValueError, match="historical spend"):
        repair.verify(root, directory)


def test_holdout_reuse_is_rejected_before_credentials(repair_batch, monkeypatch):
    root, _, auth, attempts = repair_batch
    run_dir = invoke(repair_batch)
    invoke(repair_batch, "E2")
    score = {
        "source_sha256": repair.read(auth)["source_sha256"],
        "batch_status": "complete",
        "runtime_repair_gate": {
            "passed": True,
            "internal_failures": 0,
            "scorable_by_arm": {"A": 6, "B": 6},
            "evidence_correctness_by_arm": {"A": 0.8, "B": 0.9},
        },
    }
    write_json(run_dir / "score-report.json", score)
    authorization = repair.read(auth)
    authorization.update(
        authorized_substages=["E3"],
        selected_contrast="A_B",
        agent_holdout_unexecuted_unexposed=True,
        development_score_report_sha256=repair.sha(run_dir / "score-report.json"),
    )
    write_json(auth, authorization)
    ledger_path = root / ".patchloop/retrieval_experiment/evaluation-budget.json"
    ledger = repair.read(ledger_path)
    ledger["entries"]["holdout:old:agent-d03:1:A"] = {
        "state": "settled",
        "cost_usd": "0.01",
        "cap_usd": "1.5",
    }
    write_json(ledger_path, ledger)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("credentials reached before holdout exposure gate")

    monkeypatch.setattr(runner.ProfileResolver, "resolve", forbidden)
    with pytest.raises(ValueError, match="already executed"):
        runner.run(
            root,
            stage="holdout",
            authorization_path=auth,
            profile_id="local-openai",
            model="gpt-5.6-luna",
            per_trial_cap_usd=1.5,
            stage_cap_usd=72,
            total_cap_usd=100,
            revision=repair.REVISION,
            substage="E3",
        )
    assert len(attempts) == 12


def _freeze_zero_token_recovery(repair_batch):
    root, v4_directory, auth_path, attempts = repair_batch
    development_run = invoke(repair_batch)
    invoke(repair_batch, "E2")
    score = {
        "source_sha256": repair.read(auth_path)["source_sha256"],
        "batch_status": "complete",
        "runtime_repair_gate": {
            "passed": True,
            "internal_failures": 0,
            "scorable_by_arm": {"A": 6, "B": 6},
            "evidence_correctness_by_arm": {"A": 0.8, "B": 0.9},
        },
    }
    write_json(development_run / "score-report.json", score)
    v4_authorization = repair.read(auth_path)
    v4_authorization.update(
        authorized_substages=["E3"],
        selected_contrast="A_B",
        agent_holdout_unexecuted_unexposed=True,
        development_score_report_sha256=repair.sha(development_run / "score-report.json"),
    )
    write_json(v4_directory / "authorization-E3.json", v4_authorization)
    holdout = root / ".patchloop/retrieval_experiment/runs/holdout-runtime-repair-v4"
    state = holdout / "holdout-runtime-repair-v4-agent-d03-1-B"
    state.mkdir(parents=True)
    write_json(state / "result.json", {"status": "running"})
    (state / "trace.jsonl").write_text("zero-token rejection\n")
    write_json(
        holdout / "results.json",
        [
            {
                "task_id": "agent-d03",
                "repeat": 1,
                "arm": "B",
                "status": "running",
                "state_directory": str(state),
                "failure_attribution": "unknown_usage",
                "scorable_answer": False,
                "stop_batch": True,
            }
        ],
    )
    ledger_path = root / ".patchloop/retrieval_experiment/evaluation-budget.json"
    ledger = repair.read(ledger_path)
    prior_key = "holdout:runtime-repair-v4:agent-d03:1:B"
    ledger["entries"][prior_key] = {
        "state": "settled",
        "cap_usd": "1.5",
        "cost_usd": "0.0",
    }
    write_json(ledger_path, ledger)
    artifacts = root / "repair-artifacts/v4"
    write_json(
        artifacts / "e2-v4-report.json",
        {
            "sha256": {
                "protocol_lock": repair.sha(v4_directory / "protocol-lock.json"),
                "score_report": repair.sha(development_run / "score-report.json"),
            }
        },
    )
    write_json(
        artifacts / "e3-v4-stop-report.json",
        {
            "request_id": "provider-request-zero-token",
            "provider_error": "HTTP 503",
            "attempts_started": 1,
            "sha256": {
                "results": repair.sha(holdout / "results.json"),
                "authorization_E3": repair.sha(v4_directory / "authorization-E3.json"),
                "task_result": repair.sha(state / "result.json"),
                "trace": repair.sha(state / "trace.jsonl"),
            },
        },
    )
    write_json(
        artifacts / "e3-v4-zero-cost-reconciliation.json",
        {
            "original_stop_report_sha256": repair.sha(artifacts / "e3-v4-stop-report.json"),
            "reconciled_ledger_sha256": repair.sha(ledger_path),
            "original_results_sha256": repair.sha(holdout / "results.json"),
        },
    )
    write_json(
        artifacts / "e3-v4-zero-token-confirmation.json",
        {
            "request_id": "provider-request-zero-token",
            "user_confirmation": "确认 0 Tokens、未推理",
            "original_stop_report_sha256": repair.sha(artifacts / "e3-v4-stop-report.json"),
            "zero_cost_reconciliation_sha256": repair.sha(
                artifacts / "e3-v4-zero-cost-reconciliation.json"
            ),
        },
    )
    e0 = root / "e0-v5.json"
    write_json(
        e0,
        {
            "passed": True,
            "source_sha256": repair.source_digest(root),
            "unknown_usage_attempts": 0,
            "reserved_cost_usd": 0,
        },
    )
    v5_directory = repair.freeze_recovery(root, e0)
    return root, v4_directory, v5_directory, attempts


def test_zero_token_recovery_uses_new_batch_without_changing_v4(repair_batch):
    root, _v4_directory, v5_directory, attempts = _freeze_zero_token_recovery(repair_batch)
    lock = repair.verify_recovery(root, v5_directory)
    auth = {
        **repair.read(repair_batch[2]),
        "protocol_revision": repair.RECOVERY_REVISION,
        "source_sha256": lock["source_sha256"],
        "authorized_substages": ["E3"],
        "selected_contrast": "A_B",
        "agent_holdout_unexecuted_unexposed": True,
        "development_score_report_sha256": lock["development_score_report_sha256"],
        "zero_token_confirmation_sha256": lock["zero_token_confirmation_sha256"],
    }
    auth_path = v5_directory / "authorization-E3.json"
    write_json(auth_path, auth)
    v4_results = (
        root / ".patchloop/retrieval_experiment/runs/holdout-runtime-repair-v4/results.json"
    )
    v4_hash = repair.sha(v4_results)
    new_run = runner.run(
        root,
        stage="holdout",
        authorization_path=auth_path,
        profile_id="local-openai",
        model="gpt-5.6-luna",
        per_trial_cap_usd=1.5,
        stage_cap_usd=72,
        total_cap_usd=100,
        revision=repair.RECOVERY_REVISION,
        substage="E3",
    )
    assert len(repair.read(new_run / "results.json")) == 48
    assert len(attempts) == 60
    assert repair.sha(v4_results) == v4_hash
    assert (
        runner.run(
            root,
            stage="holdout",
            authorization_path=auth_path,
            profile_id="local-openai",
            model="gpt-5.6-luna",
            per_trial_cap_usd=1.5,
            stage_cap_usd=72,
            total_cap_usd=100,
            revision=repair.RECOVERY_REVISION,
            substage="E3",
        )
        == new_run
    )
    assert len(attempts) == 60


def test_recovery_rejects_changed_zero_token_evidence(repair_batch):
    root, _v4_directory, v5_directory, _attempts = _freeze_zero_token_recovery(repair_batch)
    confirmation = root / "repair-artifacts/v4/e3-v4-zero-token-confirmation.json"
    record = repair.read(confirmation)
    record["user_confirmation"] = "zero cost only"
    write_json(confirmation, record)
    with pytest.raises(ValueError, match="zero-token"):
        repair.verify_recovery(root, v5_directory)


def test_recovery_rejects_other_prior_holdout_attempt(repair_batch):
    root, _v4_directory, v5_directory, _attempts = _freeze_zero_token_recovery(repair_batch)
    ledger_path = root / ".patchloop/retrieval_experiment/evaluation-budget.json"
    ledger = repair.read(ledger_path)
    ledger["entries"]["holdout:other:agent-d03:1:A"] = {
        "state": "settled",
        "cap_usd": "1.5",
        "cost_usd": "0.0",
    }
    write_json(ledger_path, ledger)
    with pytest.raises(ValueError, match="recovery lock"):
        repair.verify_recovery(root, v5_directory)


def _freeze_stopped_diagnostic(repair_batch):
    root, _, v5_directory, attempts = _freeze_zero_token_recovery(repair_batch)
    private = root / ".patchloop/retrieval_experiment"
    v5_lock = repair.read(v5_directory / "protocol-lock.json")
    for block in v5_lock["schedule"]["E3"]:
        if block["task_id"] == "agent-d05" and block.get("repeat", 1) == 2:
            block["arms"] = ["A", "B"]
    for name in ("protocol-lock.json", "agent-preflight.json"):
        write_json(v5_directory / name, v5_lock)
    write_json(v5_directory / "schedule.json", v5_lock["schedule"])
    write_json(v5_directory / "authorization-E3.json", {"approved": True})
    run = private / "runs/holdout-runtime-repair-v5"
    run.mkdir(parents=True)
    planned = [
        (block["task_id"], block.get("repeat", 1), arm)
        for block in v5_lock["schedule"]["E3"]
        for arm in block["arms"]
    ]
    rows = []
    ledger_path = private / "evaluation-budget.json"
    ledger = repair.read(ledger_path)
    for index, (task_id, repeat, arm) in enumerate(planned[:12]):
        failed = index == 11
        identity = f"holdout:runtime-repair-v5:{task_id}:{repeat}:{arm}"
        state = run / identity.replace(":", "-")
        state.mkdir()
        (state / "trace.jsonl").write_text(f"attempt {index}\n")
        rows.append(
            {
                "task_id": task_id,
                "repeat": repeat,
                "arm": arm,
                "status": "running" if failed else "completed",
                "usage_known": not failed,
                "state_directory": str(state),
                "failure_attribution": "unknown_usage" if failed else "none",
                "stop_batch": failed,
            }
        )
        ledger["entries"][identity] = {
            "state": "unknown" if failed else "settled",
            "cap_usd": "1.5",
            "cost_usd": "0.01",
        }
    write_json(run / "results.json", rows)
    write_json(ledger_path, ledger)
    artifacts = root / "repair-artifacts/v5"
    write_json(
        artifacts / "e3-v5-stop-report.json",
        {
            "batch_status": "stopped_unknown_usage",
            "attempts_started": 12,
            "attempts_completed": 11,
            "failed_entry": "holdout:runtime-repair-v5:agent-d05:2:B",
            "sha256": {
                "results": repair.sha(run / "results.json"),
                "ledger_unreconciled": repair.sha(ledger_path),
                "authorization_E3": repair.sha(v5_directory / "authorization-E3.json"),
                "protocol_lock": repair.sha(v5_directory / "protocol-lock.json"),
                "stopped_trace": repair.sha(Path(rows[-1]["state_directory"]) / "trace.jsonl"),
            },
        },
    )
    e0 = root / "e0-v6.json"
    write_json(e0, {"passed": True, "source_sha256": repair.source_digest(root)})
    directory = repair.freeze_diagnostic(root, e0)
    return root, directory, attempts


def test_diagnostic_continuation_runs_only_unstarted_attempts(repair_batch, monkeypatch):
    root, directory, attempts = _freeze_stopped_diagnostic(repair_batch)
    lock = repair.verify_diagnostic(root, directory)
    assert lock["diagnostic_remaining_attempts"] == 36
    normal_trial = runner.run_agent_trial
    first_attempt = True

    def diagnostic_trial(provider, **kwargs):
        nonlocal first_attempt
        if not first_attempt:
            return normal_trial(provider, **kwargs)
        first_attempt = False
        attempts.append(kwargs["task_id"])
        state = kwargs["state_directory"]
        state.mkdir()
        result = Task(
            id=kwargs["task_id"],
            goal="fixture",
            repository=str(kwargs["corpus"]),
            status=TaskStatus.RUNNING,
            report=TaskReport(
                summary="", cost_usd=0.01, cost_status="unknown", unknown_usage_attempts=1
            ),
        )
        (state / "result.json").write_text(result.model_dump_json())
        return result

    monkeypatch.setattr(runner, "run_agent_trial", diagnostic_trial)
    authorization = {
        **repair.read(repair_batch[2]),
        "protocol_revision": repair.DIAGNOSTIC_REVISION,
        "source_sha256": lock["source_sha256"],
        "authorized_substages": ["E3"],
        "runtime_settings": lock["runtime_settings"],
        "limits_usd": lock["limits_usd"],
        "selected_contrast": "A_B",
        "development_score_report_sha256": lock["development_score_report_sha256"],
        "diagnostic_continuation": True,
        "max_new_attempts": 36,
        "v5_stop_report_sha256": lock["v5_stop_report_sha256"],
        "v5_results_sha256": lock["v5_results_sha256"],
        "schedule_sha256": hashlib.sha256(
            json.dumps(lock["schedule"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    }
    auth_path = directory / "authorization-E3.json"
    write_json(auth_path, authorization)
    run = runner.run(
        root,
        stage="holdout",
        authorization_path=auth_path,
        profile_id="local-openai",
        model="gpt-5.6-luna",
        per_trial_cap_usd=1.5,
        stage_cap_usd=72,
        total_cap_usd=100,
        revision=repair.DIAGNOSTIC_REVISION,
        substage="E3",
    )
    rows = repair.read(run / "results.json")
    assert len(rows) == 36
    assert rows[0]["failure_attribution"] == "unknown_usage"
    assert rows[0]["diagnostic_transport_failure"] is True
    assert rows[0]["stop_batch"] is False
    diagnostic_ledger = repair.read(
        root / ".patchloop/retrieval_experiment/evaluation-budget-v6-diagnostic.json"
    )
    assert (
        diagnostic_ledger["entries"]["holdout:runtime-repair-v6-diagnostic:agent-d06:1:A"]["state"]
        == "unknown"
    )
    assert len(attempts) == 48
    v5_results = (
        root / ".patchloop/retrieval_experiment/runs/holdout-runtime-repair-v5/results.json"
    )
    assert len(repair.read(v5_results)) == 12
    assert (
        runner.run(
            root,
            stage="holdout",
            authorization_path=auth_path,
            profile_id="local-openai",
            model="gpt-5.6-luna",
            per_trial_cap_usd=1.5,
            stage_cap_usd=72,
            total_cap_usd=100,
            revision=repair.DIAGNOSTIC_REVISION,
            substage="E3",
        )
        == run
    )
    assert len(attempts) == 48


def test_diagnostic_budget_counts_unknown_at_full_cap(tmp_path):
    path = tmp_path / "diagnostic-budget.json"
    budget = runner.DiagnosticBudgetLedger(path, 100)
    budget.reserve("first", 1.5)
    budget.settle("first", 0.01, usage_known=False)
    assert runner._spent(path, allow_unknown=True) == Decimal("1.5")
    budget.reserve("second", 1.5)
    with pytest.raises(ValueError, match="duplicate or outstanding"):
        budget.reserve("third", 1.5)
    budget.settle("second", 0.02, usage_known=True)
    assert runner._spent(path, allow_unknown=True) == Decimal("1.52")
