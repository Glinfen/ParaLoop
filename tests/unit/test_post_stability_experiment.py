"""Freeze and preflight boundaries, independent of real credentials and services."""

import copy
from decimal import Decimal
from pathlib import Path

import pytest

from benchmarks.post_stability_common import account, output_root, read, ref, verified_ref
from benchmarks.run_post_stability_diagnostics import make_repair, validate_response
from patchloop.evaluation.retrieval_improvement import batch_gate
from patchloop.evaluation.swebench import write_json
from patchloop.providers.base import ModelResponse
from patchloop.providers.config import ProfileResolver
from tests.support.post_stability_fixtures import fixture, setup_batch, summary


def test_current_runtime_repair_template_preserves_source_and_has_no_tools():
    binding = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
    data = fixture(binding)
    response = ModelResponse.model_validate(data["fallback_response"])
    request = make_repair(data, response, binding)
    assert request.compression_part == "repair" and not request.tools
    assert request.max_output_tokens == 2048
    assert "PATCHLOOP_SUMMARY_REPAIR_V1" in request.messages[0].content
    import json

    payload = json.loads(request.messages[1].content)
    assert json.loads(payload["quoted_summary"]) == json.loads(response.content)
    assert payload["target_local_units"] == 512
    assert payload["source_refs"] == ["provider-response:ds3-D0-02-full"]
    assert request == make_repair(data, response, binding)
    changed = response.model_copy(
        update={"content": summary(True).replace("source.py", "other.py")}
    )
    assert make_repair(data, changed, binding).request_id != request.request_id
    good = response.model_copy(update={"content": summary()})
    assert validate_response(2, good, data, binding)["publishable"]
    assert validate_response(2, response, data, binding)["repairable"]
    assert not validate_response(3, response, data, binding)["passed"]


def test_parent_import_idempotent_and_unknown_preserved(tmp_path):
    binding = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
    _, _, lock, _ = setup_batch(tmp_path, binding)
    parent = read(tmp_path / "parent.json")
    parent["entries"]["unknown-v2"] = {"state": "unknown", "cap_cny": "2.75", "cost_cny": "0"}
    write_json(tmp_path / "parent.json", parent)
    lock["parent_ledger"] = ref(tmp_path, tmp_path / "parent.json")
    write_json(
        output_root(tmp_path) / "ledger-cny.json",
        {**parent, "imported_parent": lock["parent_ledger"]},
    )
    assert account(tmp_path, lock["parent_ledger"])[1] == Decimal("13.32757836")
    assert account(tmp_path, lock["parent_ledger"])[0]["entries"] == parent["entries"]
    corrupted = copy.deepcopy(parent)
    corrupted["entries"]["unknown-v2"]["state"] = "settled"
    write_json(
        output_root(tmp_path) / "ledger-cny.json",
        {**corrupted, "imported_parent": lock["parent_ledger"]},
    )
    with pytest.raises(ValueError, match="lost parent"):
        account(tmp_path, lock["parent_ledger"])


def test_reference_cannot_escape_root(tmp_path):
    with pytest.raises(ValueError, match="escaped"):
        verified_ref(tmp_path, {"path": "../outside.json", "sha256": "irrelevant"})


def test_cumulative_failure_gate_spans_e1a_and_e1b():
    successes = [{"failure": None}] * 9
    assert (
        batch_gate([*successes, {"failure": "infrastructure"}], Decimal(10))
        == "next_unstarted_trial"
    )


def test_v3_preflight_order_d0_review_and_source_without_credentials(tmp_path, monkeypatch):
    import shutil

    from benchmarks import run_retrieval_improvement_agent as runner
    from benchmarks.post_stability_common import REVISION, source_digest
    from patchloop.domain import TaskBudget
    from patchloop.evaluation.retrieval_cny import CNY_RATES
    from patchloop.evaluation.retrieval_improvement import draft_schedule

    for name in ("providers.toml", "pyproject.toml", "uv.lock"):
        shutil.copyfile(name, tmp_path / name)
    binding = ProfileResolver().resolve("deepseek", config_path=tmp_path / "providers.toml")
    public = tmp_path / "benchmarks/retrieval_experiment"
    public.mkdir(parents=True)
    tasks = [
        {"id": f"agent-{repo}0{i}", "split": "development", "repository_id": repo}
        for repo in ("d", "p", "r")
        for i in (1, 2)
    ]
    write_json(public / "agent_tasks.json", tasks)
    write_json(
        public / "manifest.json",
        {
            "repositories": [
                {"repository_id": r, "corpus_sha256": "frozen"} for r in ("d", "p", "r")
            ]
        },
    )
    write_json(tmp_path / "parent.json", {"limit_cny": "25", "entries": {}})
    regression = tmp_path / "regression.xml"
    regression.write_text('<testsuites><testsuite tests="1" failures="0" errors="0"/></testsuites>')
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
    lock_path = output_root(tmp_path) / "protocol-lock.json"
    lock = {
        "revision": REVISION,
        "source_sha256": source_digest(tmp_path),
        "artifacts": {},
        "parent_ledger": ref(tmp_path, tmp_path / "parent.json"),
        "binding": binding.model_dump(mode="json"),
        "budget": budget.model_dump(mode="json"),
        "protocol": runner.compression_protocol(),
    }
    write_json(lock_path, lock)
    diagnostic = lock_path.parent / "D0/summary.json"
    lock_ref = ref(tmp_path, lock_path)
    write_json(
        diagnostic,
        {
            "protocol_lock_sha256": lock_ref["sha256"],
            "capacity_gate": True,
            "schedule_complete": True,
            "api_requests": 3,
            "unknown_cases": [],
        },
    )
    review_path = lock_path.parent / "reviews/summary-review.json"
    write_json(
        review_path,
        {
            "status": "passed",
            "protocol_lock_sha256": lock_ref["sha256"],
            "summary_sha256": ref(tmp_path, diagnostic)["sha256"],
            "items": [
                {
                    "constraints_preserved": True,
                    "unfinished_preserved": True,
                    "uncertainty_preserved": True,
                    "no_false_test_success": True,
                    "evidence_relationships_preserved": True,
                    "reviewer": "fixture",
                    "input_sha256": "input",
                    "output_sha256": "output",
                    "source_refs": ["synthetic-only"],
                    "notes": "test fixture",
                }
            ],
        },
    )
    auth = {
        **lock,
        "authorization": "not_granted",
        "stage": "E1a",
        "currency": "CNY",
        "batch_cap_cny": "25",
        "per_trial_cap_cny": "2.75",
        "concurrency": 1,
        "compression_policy": "summary_repair_v1",
        "rates_per_million": CNY_RATES,
        "protocol_lock": lock_ref,
        "regression": ref(tmp_path, regression),
        "D0_summary": ref(tmp_path, diagnostic),
        "D0_review": ref(tmp_path, review_path),
        "input_sha256": {p.name: ref(tmp_path, p)["sha256"] for p in public.iterdir()},
        "trials": [t for t in draft_schedule(tasks)["schedule"] if t["stage"] == "E1a"],
    }
    monkeypatch.setattr(runner, "repository_tree_sha256", lambda _: "frozen")
    monkeypatch.setattr(runner.ProviderFactory, "create", lambda *a, **kw: pytest.fail("network"))
    runner.verify(tmp_path, auth, check_only=True)
    swapped = copy.deepcopy(auth)
    swapped["trials"][0], swapped["trials"][1] = swapped["trials"][1], swapped["trials"][0]
    with pytest.raises(ValueError, match="ordered"):
        runner.verify(tmp_path, swapped, check_only=True)
    changed = copy.deepcopy(auth)
    changed["D0_review"]["sha256"] = "invalid"
    with pytest.raises(ValueError, match="evidence changed"):
        runner.verify(tmp_path, changed, check_only=True)
    with pytest.raises(ValueError, match="authorization"):
        runner.verify(tmp_path, auth)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/drift.py").write_text("changed = True")
    with pytest.raises(ValueError, match="source changed"):
        runner.verify(tmp_path, auth, check_only=True)
    assert (
        batch_gate(
            [
                *([{"failure": None}] * 9),
                {"failure": "infrastructure"},
                {"failure": "unknown_usage"},
            ],
            Decimal(10),
        )
        == "stop_infrastructure_rate"
    )
