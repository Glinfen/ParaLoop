import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    return importlib.import_module("run_swebench")


def test_schedule_pairs_each_task_without_combining_components(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    driver = importlib.import_module("run_component_ablation")
    cells = driver.schedule(["one", "two"])
    assert len(cells) == 12
    assert len({(c["instance_id"], c["repeat"], c["arm"]) for c in cells}) == 12
    assert [c["arm"] for c in cells[:4]] == list("ABBA")
    assert all(c["arm"] == "C" for c in cells[8:])
    assert "--harness-summary-mid-units" in driver.arm_options("B", 1024)
    assert "--python-navigation" not in driver.arm_options("B", 1024)
    assert "--harness-summary-mid-units" not in driver.arm_options("C", 1024)


def test_dry_run_freezes_features_and_explicit_uncapped_mode(runner, monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_swebench",
            "plan",
            "--no-cost-limit",
            "--append-only-optimization",
            "harness_v1",
            "--harness-summary-mid-units",
            "1024",
        ],
    )
    assert runner.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["cost_limit_enabled"] is False
    assert payload["execution"]["harness_summary_mid_units"] == 1024
    assert payload["model_calls"] == 0


def test_reduced_schedule_keeps_current_ab_pair_without_repeating_remaining_tasks(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    driver = importlib.import_module("run_component_ablation")
    cells = driver.schedule(["one", "two"], 1, [("one", 2), ("one", 2), ("two", 1)])
    assert len(cells) == 8
    assert cells[:4] == driver.schedule(["one", "two"], 1)[:4]
    assert cells[4:6] == [
        {"instance_id": "one", "repeat": 2, "arm": "B"},
        {"instance_id": "one", "repeat": 2, "arm": "A"},
    ]
    assert [c["arm"] for c in cells[6:]] == ["C", "C"]
    with pytest.raises(ValueError):
        driver.schedule(["one"], 0)
    with pytest.raises(ValueError):
        driver.schedule(["one"], 1, [("unknown", 2)])


@pytest.mark.parametrize(
    "options,match",
    [
        (["--no-cost-limit", "--task-cost-usd", "20"], "dollar caps"),
        (["--harness-summary-mid-units", "1024"], "requires append_only/harness_v1"),
        (["--instance-id", "not-a-task"], "selected split"),
        (["--run-label", "../escape"], "simple directory"),
    ],
)
def test_invalid_run_never_reaches_credentials(runner, monkeypatch, options, match):
    monkeypatch.setattr(sys, "argv", ["run_swebench", "plan", *options])
    with pytest.raises(ValueError, match=match):
        runner.main()


def test_trigger_exposure_keeps_failures_and_nonuse_distinct(runner, tmp_path):
    trace = tmp_path / "trace.jsonl"
    events = [
        {"type": "cache.compression.requested", "data": {}},
        {"type": "cache.compression.failed", "data": {"reason": "invalid_summary"}},
        {
            "type": "tool.completed",
            "data": {"call": {"name": "navigate_python"}, "result": {"success": False}},
        },
    ]
    trace.write_text("\n".join(json.dumps(e) for e in events))
    observed = runner.component_observations(trace)
    assert observed["compression_triggered"]
    assert observed["checkpoints_published"] == 0
    assert observed["compression_failures"] == 1
    assert observed["navigation_calls"] == 1
    assert observed["navigation_successes"] == 0


@pytest.mark.parametrize("optimization", ["harness_v1", "layered_v1"])
def test_uncapped_runtime_still_accounts_usage_and_enforces_tokens(tmp_path, optimization):
    from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus
    from patchloop.persistence import SQLiteStore
    from patchloop.providers.base import ModelResponse, ModelUsage
    from patchloop.providers.contracts import ProviderProtocol
    from patchloop.runtime import AgentRuntime
    from patchloop.tools import ToolContext, ToolGateway
    from tests.integration.test_provider_runtime import _binding, _ScriptedGateway, _without_pricing

    binding = _without_pricing(_binding(ProviderProtocol.CHAT_COMPLETIONS))
    for limit, status in [(1000000, TaskStatus.COMPLETED), (10, TaskStatus.FAILED)]:
        repository = tmp_path / str(limit)
        repository.mkdir()
        provider = _ScriptedGateway(
            binding,
            [
                ModelResponse(
                    content="done",
                    usage=ModelUsage(input_tokens=100, output_tokens=20, cost_usd=99999),
                )
            ],
        )
        task = Task(
            goal="Answer",
            repository=str(repository),
            budget=TaskBudget(max_cost_usd=None, max_input_tokens=limit),
            execution=TaskExecutionConfig(append_only_optimization=optimization, provider=binding),
        )
        result = AgentRuntime(
            provider,
            ToolGateway(ToolContext(repository), []),
            state_store=SQLiteStore(repository / "state.db"),
        ).run(task)
        if status is TaskStatus.FAILED and optimization == "layered_v1":
            assert result.runtime_condition.value == "paused"
            assert len(list(provider.responses)) == 1  # rejected by attempt-start control
            assert result.report.input_tokens == 0
        else:
            assert result.status is status, result.error
        if status is TaskStatus.COMPLETED:
            assert result.report.cost_usd == 99999
        assert result.budget.max_cost_usd is None
        if status is TaskStatus.FAILED and optimization != "layered_v1":
            assert "token" in result.error


def test_image_mirror_preserves_locked_digest(runner):
    suite = runner.SuiteLock.model_validate_json(runner.LOCK_PATH.read_text())
    instance = suite.selected("smoke")[0]
    mirrored = runner.image_reference(instance, "127.0.0.1:25413")
    assert mirrored == "127.0.0.1:25413/" + instance.image_reference
    assert mirrored.split("@")[1] == instance.image_digest
    with pytest.raises(ValueError, match="hostname"):
        runner.image_reference(instance, "http://user:password@example.invalid/path")


def test_summary_keeps_unrun_cells_in_expected_denominator(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    driver = importlib.import_module("run_component_ablation")
    cells = driver.schedule(["one"])
    path = tmp_path / "runs/one-r1-A/results.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "complete": True,
                "results": [{"outcome": "resolved", "metrics": {"input_tokens": 123}}],
            }
        )
    )
    report = driver.summarize(tmp_path, cells)
    assert report["expected"] == 6
    assert not report["complete"]
    assert report["arms"]["A"]["expected"] == 2
    assert report["arms"]["A"]["complete"] == report["arms"]["A"]["resolved"] == 1
    assert report["arms"]["B"]["median_input_tokens_observed"] is None
