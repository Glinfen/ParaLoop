"""No-network CNY admission, unknown reservation, and serial runner recovery checks."""

import io
import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from patchloop.evaluation.retrieval_cny import CnyTrialProvider, offpeak_window, usage_cny
from patchloop.evaluation.swebench import EvaluationBudgetError, EvaluationBudgetLedger
from patchloop.providers.base import ModelMessage, ModelResponse, ModelUsage, ProviderRequest
from patchloop.providers.config import ProfileResolver
from patchloop.providers.contracts import ProviderError, ProviderErrorKind


def trial_binding():
    """The experiment freezes zero retries; deployment defaults are not its protocol."""
    selected = ProfileResolver().resolve("deepseek")
    return selected.model_copy(
        update={"transport": selected.transport.model_copy(update={"max_retries": 0})}
    )


def request(identity="request"):
    return ProviderRequest(
        request_id=identity,
        task_id="fixture",
        step_index=1,
        purpose="agent_step",
        messages=(ModelMessage(role="user", content="x"),),
        max_output_tokens=32,
    )


def known_usage():
    return ModelUsage(
        input_tokens=100,
        output_tokens=10,
        cache_hit_tokens=20,
        cache_hit_tokens_source="reported",
        input_tokens_reported=True,
        output_tokens_reported=True,
        cost_status="estimated",
    )


def test_explicit_peak_reservation_and_restart_remain_budgeted(tmp_path):
    binding = trial_binding()
    delegate = SimpleNamespace(complete_request=lambda *a, **k: ModelResponse(usage=known_usage()))
    path = tmp_path / "peak.json"
    options = dict(
        peak_upper_bound=True,
        input_ceiling=128000,
        clock=lambda: datetime(2026, 10, 9, 1, tzinfo=UTC),
    )
    guard = CnyTrialProvider(delegate, binding, Decimal("1"), path, **options)
    guard.complete_request(request())
    assert guard.spent == usage_cny(known_usage()) * 2
    recovered = CnyTrialProvider(delegate, binding, Decimal("1"), path, **options)
    assert recovered.spent == guard.spent
    with pytest.raises(ValueError, match="mismatch"):
        CnyTrialProvider(delegate, binding, Decimal("1"), path)
    recovered.cap = Decimal("0.001")
    with pytest.raises(ProviderError, match="reserve"):
        recovered.complete_request(request("second"))


def test_cny_uses_native_rates_not_exchange_and_missing_cache_is_conservative():
    assert usage_cny(known_usage()) == Decimal("0.0001204")
    missing = known_usage().model_copy(update={"cache_hit_tokens_source": None})
    assert usage_cny(missing) == Decimal("0.00014")
    with pytest.raises(ValueError, match="unknown"):
        usage_cny(ModelUsage())


def test_offpeak_checks_entire_request_deadline_without_holiday_assumptions():
    assert offpeak_window(datetime(2026, 10, 2, 11, tzinfo=UTC), 240)
    assert not offpeak_window(datetime(2026, 10, 2, 5, 58, tzinfo=UTC), 240)
    assert not offpeak_window(datetime(2026, 10, 2, 1, tzinfo=UTC), 0)
    assert offpeak_window(datetime(2026, 10, 3, 1, tzinfo=UTC), 240)


def test_cny_ledger_preserves_unknowns_and_rejects_currency_or_duplicate(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EvaluationBudgetLedger(path, 25, currency="CNY", allow_unknown=True)
    ledger.reserve("unknown", 2.75)
    ledger.settle("unknown", 0.1, usage_known=False)
    ledger.reserve("next", 2.75)
    with pytest.raises(EvaluationBudgetError, match="outstanding"):
        ledger.reserve("while-running", 2.75)
    ledger.settle("next", 0.2, usage_known=True)
    with pytest.raises(EvaluationBudgetError, match="remaining"):
        ledger.reserve("too-large", 22.1)
    with pytest.raises(EvaluationBudgetError, match="duplicate"):
        ledger.reserve("unknown", 2.75)
    with pytest.raises(EvaluationBudgetError, match="differs"):
        EvaluationBudgetLedger(path, 25).reserve("usd", 1)
    assert "limit_cny" in json.loads(path.read_text())
    assert "_usd" not in path.read_text()


def test_provider_guard_does_not_send_outside_window_or_without_full_reserve(tmp_path):
    binding = trial_binding()
    sent = []
    delegate = SimpleNamespace(complete_request=lambda *a, **k: sent.append(a))
    guard = CnyTrialProvider(
        delegate,
        binding,
        Decimal("2.75"),
        tmp_path / "r.json",
        clock=lambda: datetime(2026, 10, 2, 1, tzinfo=UTC),
    )
    with pytest.raises(ProviderError, match="offpeak"):
        guard.complete_request(request())
    guard.clock = lambda: datetime(2026, 10, 2, 11, tzinfo=UTC)
    guard.cap = Decimal(1)
    with pytest.raises(ProviderError, match="reserve"):
        guard.complete_request(request())
    assert not sent


def test_provider_unknown_never_retries_and_keeps_receipt(tmp_path):
    count = 0

    def fail(*a, **k):
        nonlocal count
        count += 1
        raise ProviderError(ProviderErrorKind.CONNECTION, "fixture", usage_unknown=True)

    guard = CnyTrialProvider(
        SimpleNamespace(complete_request=fail),
        trial_binding(),
        Decimal("2.75"),
        tmp_path / "r.json",
        clock=lambda: datetime(2026, 10, 2, 11, tzinfo=UTC),
    )
    with pytest.raises(ProviderError):
        guard.complete_request(request())
    with pytest.raises(ProviderError, match="prior"):
        guard.complete_request(request("second"))
    assert count == 1
    assert json.loads(guard.receipt.read_text())["requests"][0]["state"] == "unknown"


@pytest.mark.parametrize("failures,expected", [(1, 9), (3, 3)])
def test_runner_advances_only_unstarted_trials_and_stops_at_failure_threshold(
    tmp_path,
    monkeypatch,
    failures,
    expected,
):
    from benchmarks import run_retrieval_improvement_agent as runner

    binding = trial_binding()
    calls = []

    def complete(req, **kwargs):
        calls.append(req.request_id)
        if len(calls) <= failures:
            raise ProviderError(ProviderErrorKind.CONNECTION, "fixture", usage_unknown=True)
        return ModelResponse(content="ok", usage=known_usage())

    monkeypatch.setattr(
        runner.ProviderFactory, "create", lambda *a, **k: SimpleNamespace(complete_request=complete)
    )
    monkeypatch.setattr(runner, "offpeak_window", lambda *a: True)
    monkeypatch.setattr("patchloop.evaluation.retrieval_cny.offpeak_window", lambda *a: True)
    monkeypatch.setattr(runner, "repository_tree_sha256", lambda *a: "digest")
    monkeypatch.setattr(
        runner,
        "run_agent_trial",
        lambda provider, **k: provider.complete_request(request(k["task_id"])),
    )
    monkeypatch.setattr(
        runner,
        "_result_row",
        lambda result, task, repeat, arm, *a, **k: {
            "task_id": task,
            "arm": arm,
            "repeat": repeat,
            "status": "completed",
            "usage_known": True,
            "failure_attribution": "none",
            "scorable_answer": True,
            "cost_usd": 0,
        },
    )
    trials = [{"task_id": t, "arm": a} for t in ("d", "p", "r") for a in ("A", "B0", "B1")]
    auth = {"preflight_cost_cny_upper_bound": "0.001", "trials": trials}
    tasks = {t: {"id": t, "repository_id": t, "prompt": "fixture"} for t in ("d", "p", "r")}
    records = {t: {"corpus_sha256": "digest"} for t in tasks}
    monkeypatch.setattr("sys.stdin", io.StringIO('{"key":"fixture"}'))
    report = runner._run_locked(tmp_path, tmp_path, auth, binding, None, tasks, records)
    assert report["attempted"] == expected
    assert len(calls) == expected and len(set(calls)) == expected
    entries = report["ledger"]["entries"]
    assert sum(e["state"] == "unknown" for e in entries.values()) == failures
    monkeypatch.setattr("sys.stdin", io.StringIO('{"key":"fixture"}'))
    runner._run_locked(tmp_path, tmp_path, auth, binding, None, tasks, records)
    assert len(calls) == expected  # Restart never resends completed/unknown samples.


@pytest.mark.parametrize("crash", ["reserved", "settled"])
def test_cny_restart_restores_spend_and_never_resends(tmp_path, crash):
    binding = trial_binding()
    calls = []

    def complete(req, **kw):
        calls.append(req.request_id)
        if crash == "reserved":
            raise KeyboardInterrupt("network response not durably available")
        return ModelResponse(content="done", usage=known_usage())

    path = tmp_path / "trial.json"
    kwargs = dict(clock=lambda: datetime(2026, 10, 2, 11, tzinfo=UTC))
    first = CnyTrialProvider(
        SimpleNamespace(complete_request=complete), binding, Decimal("2.75"), path, **kwargs
    )
    if crash == "reserved":
        with pytest.raises(KeyboardInterrupt):
            first.complete_request(request())
    else:
        first.complete_request(request())
    recovered = CnyTrialProvider(
        SimpleNamespace(complete_request=complete), binding, Decimal("2.75"), path, **kwargs
    )
    assert recovered.spent == first.spent
    assert recovered.unknown == (crash == "reserved")
    with pytest.raises(ProviderError):
        recovered.complete_request(request())
    assert calls == ["request"]
    assert len(json.loads(path.read_text())["requests"]) == 1
    before = path.read_bytes()
    with pytest.raises(ValueError, match="mismatch"):
        CnyTrialProvider(None, binding, Decimal("2"), path)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("success", 9),
        ("internal", 4),
        ("unknown", 3),
        ("runtime_unknown", 3),
    ],
)
def test_v2_mock_batch_continuous_budget_and_gate(tmp_path, monkeypatch, scenario, expected):
    from benchmarks import run_retrieval_improvement_agent as runner
    from patchloop.evaluation.retrieval_scoring import TrialAssessment

    binding = trial_binding()
    sent = []

    def complete(req, **kw):
        sent.append(req.request_id)
        if scenario in {"unknown", "runtime_unknown"}:
            raise ProviderError(ProviderErrorKind.CONNECTION, "fixture", usage_unknown=True)
        return ModelResponse(content="ok", usage=known_usage())

    monkeypatch.setattr(
        runner.ProviderFactory,
        "create",
        lambda *a, **kw: SimpleNamespace(complete_request=complete),
    )
    monkeypatch.setattr(runner, "offpeak_window", lambda *a: True)
    monkeypatch.setattr("patchloop.evaluation.retrieval_cny.offpeak_window", lambda *a: True)
    monkeypatch.setattr(runner, "repository_tree_sha256", lambda *a: "frozen")
    monkeypatch.setattr(
        runner,
        "run_agent_trial",
        lambda provider, **kw: provider.complete_request(request(kw["task_id"])),
    )
    monkeypatch.setattr(
        runner,
        "_result_row",
        lambda result, task, repeat, arm, *a, **kw: dict(
            task_id=task,
            arm=arm,
            repeat=1,
            status="completed",
            usage_known=True,
            scorable_answer=True,
            failure_attribution="none",
        ),
    )

    def assess(*a, **kw):
        failed = scenario == "internal" and len(sent) == 4
        return TrialAssessment(
            failure_category="internal" if failed else "none",
            runtime_reliability_ok=not failed,
            scorable=not failed,
            stop_batch=failed,
            reason_code="summary_repair_exhausted" if failed else "none",
        )

    monkeypatch.setattr(runner, "assess_trial", assess)
    if scenario == "runtime_unknown":
        from benchmarks.run_retrieval_agent import _result_row
        from patchloop.domain import Task, TaskReport
        from patchloop.evaluation.retrieval_scoring import assess_trial

        def paused_trial(provider, **kw):
            try:
                provider.complete_request(request(kw["task_id"]))
            except ProviderError:
                return Task(
                    goal="fixture",
                    repository=str(tmp_path),
                    status="running",
                    runtime_condition="paused",
                    report=TaskReport(
                        summary="truncated", cost_status="unknown", unknown_usage_attempts=1
                    ),
                )
            pytest.fail("expected provider failure")

        monkeypatch.setattr(runner, "run_agent_trial", paused_trial)
        monkeypatch.setattr(runner, "_result_row", _result_row)
        monkeypatch.setattr(runner, "assess_trial", assess_trial)
    monkeypatch.setattr(
        runner, "compression_diagnostics", lambda *a: {"repair": int(len(sent) == 2)}
    )
    parent = {
        "limit_cny": "25",
        "entries": {"prior-v1": {"state": "settled", "cost_cny": "0.49045772", "cap_cny": "2.75"}},
    }
    (tmp_path / "parent.json").write_text(json.dumps(parent))
    trials = [
        dict(task_id=t, arm=a, stage="E1a", repeat=1)
        for t in ("d", "p", "r")
        for a in ("A", "B0", "B1")
    ]
    auth = dict(
        revision="retrieval-improvement-deepseek-cny-v2",
        stage="E1a",
        trials=trials,
        parent_ledger={"path": "parent.json", "sha256": "frozen"},
    )
    tasks = {t: dict(id=t, repository_id=t, prompt="fixture") for t in ("d", "p", "r")}
    records = {t: {"corpus_sha256": "frozen"} for t in tasks}
    output = tmp_path / "v2/E1a"
    output.mkdir(parents=True)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"key":"fixture"}'))
    result = runner._run_locked(tmp_path, output, auth, binding, None, tasks, records)
    assert result["attempted"] == expected and len(sent) == expected
    assert result["ledger"]["entries"]["prior-v1"] == parent["entries"]["prior-v1"]
    assert not result["stage_gate"]  # pending semantic review or an actual failure
    if scenario == "success":
        assert result["schedule_complete"] and result["runtime_reliability_gate"]
        assert result["real_repair_coverage"]
    else:
        assert not result["schedule_complete"] and not result["runtime_reliability_gate"]
    if scenario == "runtime_unknown":
        rows = json.loads((output / "results.json").read_text())
        assert all(row["batch_failure"] == "unknown_usage" for row in rows)
        assert all(row["assessment"]["failure_category"] == "unknown_usage" for row in rows)
        assert all(
            result["ledger"]["entries"][row["identity"]]["state"] == "unknown" for row in rows
        )
