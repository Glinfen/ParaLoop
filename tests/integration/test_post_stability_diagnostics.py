"""Bounded real adapter/HTTP/receipt execution and crash-safe no-resend behavior."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from benchmarks.post_stability_common import account, read
from benchmarks.run_post_stability_diagnostics import _run_locked
from patchloop.evaluation.swebench import EvaluationBudgetLedger
from patchloop.providers.config import ProfileResolver
from patchloop.providers.contracts import ProviderBinding
from patchloop.providers.factory import ProviderFactory
from patchloop.providers.transport import HttpxTransport
from tests.support.post_stability_fixtures import setup_batch, summary
from tests.support.provider_http_server import ProviderHTTPServer


def body(content, *, reason="stop", usage=True):
    return {
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "reasoning_content": "private reasoning",
                },
                "finish_reason": reason,
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10} if usage else None,
    }


@pytest.mark.parametrize(
    "scenario,calls,passed",
    [
        ("normal_fallback", 3, True),
        ("overflow_repair", 3, True),
        ("length_known", 2, False),
        ("unknown", 2, False),
        ("invalid", 2, False),
        ("repair_overflow", 3, False),
        ("short_failed", 1, False),
        ("budget", 0, False),
    ],
)
def test_diagnostics_real_http_stop_and_settlement(tmp_path, scenario, calls, passed):
    with ProviderHTTPServer() as server:
        binding = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
        binding = ProviderBinding.model_validate(
            {
                **binding.model_dump(mode="json"),
                "base_url": server.base_url,
                "auth": "none",
                "credential_env": None,
                "fingerprint": "",
            }
        )
        stage, auth, lock, data = setup_batch(
            tmp_path, binding, parent_cost="24" if scenario == "budget" else "8.92242164"
        )
        server.enqueue_json(
            "/chat/completions",
            body("wrong" if scenario == "short_failed" else "PATCHLOOP_DIAG_OK"),
        )
        content = summary(scenario in {"overflow_repair", "repair_overflow"})
        server.enqueue_json(
            "/chat/completions",
            body(
                "bad json" if scenario == "invalid" else content,
                reason="length" if scenario == "length_known" else "stop",
                usage=scenario != "unknown",
            ),
        )
        server.enqueue_json("/chat/completions", body(summary(scenario == "repair_overflow")))
        provider = ProviderFactory().create(binding, HttpxTransport(server.base_url))
        result = _run_locked(tmp_path, stage, auth, lock, data, binding, provider)
        assert len(server.requests) == calls
        assert result["capacity_gate"] is passed
        assert result["api_requests"] == calls
        # Restart cannot send another request, including after a known-fee failed generation.
        assert _run_locked(tmp_path, stage, auth, lock, data, binding, provider) == result
        assert len(server.requests) == calls
        if calls >= 2:
            rows = read(stage / "results.json")
            receipt = read(stage / "ds3-D0-02/receipt.json")
            assert rows[1]["usage_known"] is (scenario != "unknown")
            if scenario == "length_known":
                assert receipt["requests"][0]["state"] == "settled"
                assert receipt["requests"][0]["outcome"] == "failed"
                assert rows[1]["finish_reason"] == "length"
            if calls == 3:
                expected = "D0-02" if scenario != "normal_fallback" else "historical_fallback"
                assert rows[2]["selected_source"] == expected
                repair = read(stage / "ds3-D0-03/input.json")["request"]
                assert repair["tools"] == []
                assert repair["max_output_tokens"] == 2048
        _, remaining = account(tmp_path, lock["parent_ledger"])
        assert remaining >= 0


def test_interrupted_after_send_never_resends(tmp_path):
    binding = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
    stage, auth, lock, data = setup_batch(tmp_path, binding)

    class Interrupted:
        count = 0

        def complete_request(self, *a, **kw):
            self.count += 1
            raise KeyboardInterrupt()

    provider = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        _run_locked(tmp_path, stage, auth, lock, data, binding, provider)
    assert provider.count == 1
    with pytest.raises(ValueError, match="unfinished reservation"):
        _run_locked(tmp_path, stage, auth, lock, data, binding, provider)
    assert provider.count == 1


def test_receipt_written_but_result_missing_requires_audit(tmp_path):
    binding = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
    stage, auth, lock, data = setup_batch(tmp_path, binding)
    ledger = EvaluationBudgetLedger(stage.parent / "ledger-cny.json", 25, currency="CNY")
    ledger.reserve("ds3-D0-01", Decimal("2.75"))
    ledger.settle("ds3-D0-01", Decimal("0.001"), usage_known=True)
    # Supply the correct parent provenance while leaving the inconsistent result absent.
    record = read(ledger.path)
    record["entries"]["parent"] = read(tmp_path / "parent.json")["entries"]["parent"]
    record["imported_parent"] = lock["parent_ledger"]
    ledger.path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="disagreement"):
        _run_locked(tmp_path, stage, auth, lock, data, binding, object())


def test_v3_agent_sixth_failure_blocks_seventh_http_and_reservation(tmp_path, monkeypatch):
    import io

    from benchmarks import run_retrieval_improvement_agent as runner
    from benchmarks.post_stability_common import REVISION, ref
    from patchloop.domain import TaskBudget
    from patchloop.evaluation.swebench import write_json

    with ProviderHTTPServer() as server:
        selected = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
        selected = ProviderBinding.model_validate(
            {
                **selected.model_dump(mode="json"),
                "base_url": server.base_url,
                "auth": "none",
                "credential_env": None,
                "fingerprint": "",
            }
        )
        budget = TaskBudget(
            max_steps=16,
            max_seconds=600,
            max_logical_tool_calls=40,
            max_context_tokens=64000,
            max_input_tokens=1100000,
            max_output_tokens=32000,
            max_tool_output_chars=16000,
            max_cost_usd=1.5,
        )
        tasks = {
            f"agent-{r}01": {"id": f"agent-{r}01", "repository_id": r, "prompt": "Read and answer"}
            for r in ("d", "p", "r")
        }
        records = {r: {"corpus_sha256": "fixed"} for r in ("d", "p", "r")}
        for r in records:
            corpus = tmp_path / ".patchloop/retrieval_experiment/corpora" / r
            corpus.mkdir(parents=True)
            (corpus / "source.py").write_text("value = 1\n")
        parent = tmp_path / "parent.json"
        write_json(
            parent,
            {
                "limit_cny": "25",
                "entries": {
                    "parent": {"state": "settled", "cost_cny": "8.92242164", "cap_cny": "25"},
                },
            },
        )
        trials = [
            {"stage": "E1a", "task_id": task_id, "arm": arm, "repeat": 1}
            for task_id in tasks
            for arm in ("A", "B0", "B1")
        ]
        auth = {
            "revision": REVISION,
            "stage": "E1a",
            "trials": trials,
            "parent_ledger": ref(tmp_path, parent),
            "protocol_lock": {"sha256": "frozen"},
        }
        output = tmp_path / ".patchloop" / REVISION / "E1a"
        output.mkdir(parents=True)
        for i in range(6):
            server.enqueue_json(
                "/chat/completions",
                body(
                    json.dumps(
                        {
                            "answer": "value is 1",
                            "claims": [],
                            "uncertainties": [],
                            "answer_status": "complete",
                        }
                    ),
                    reason="stop" if i < 3 else "length",
                ),
            )
        monkeypatch.setattr(runner.sys, "stdin", io.StringIO('{"key":"fake-local-only"}'))
        monkeypatch.setattr(runner, "repository_tree_sha256", lambda _: "fixed")
        result = runner._run_locked(tmp_path, output, auth, selected, budget, tasks, records)
        assert result["attempted"] == 6
        assert result["stop_reason"] == "stop_consecutive_infrastructure_failures"
        assert len(server.requests) == 6
        ledger = read(output.parent / "ledger-cny.json")
        assert "ds3-E1a-agent-r01-A" not in ledger["entries"]
        assert ledger["entries"]["parent"]["cost_cny"] == "8.92242164"
        # A resumed runner reevaluates the same six results without another HTTP request.
        monkeypatch.setattr(runner.sys, "stdin", io.StringIO('{"key":"fake-local-only"}'))
        assert (
            runner._run_locked(tmp_path, output, auth, selected, budget, tasks, records)[
                "attempted"
            ]
            == 6
        )
        assert len(server.requests) == 6
