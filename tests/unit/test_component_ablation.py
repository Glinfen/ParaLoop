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


@pytest.fixture
def scope_driver(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    return importlib.import_module("run_component_ablation")


def archive_scope(driver, root, ids=None, stage="diagnostic", rubric=None):
    rubric = rubric or json.loads(driver.SCOPE_PROTOCOL.read_text())
    if ids is not None:
        rubric["stages"][stage] = ids
    source = root / "source/benchmarks/swebench/repair-scope-v1.protocol.json"
    driver.write_json(source, rubric)
    cells = driver.scope_schedule(rubric, stage)
    archive = {
        "version": "repair-scope-v1",
        "stage": stage,
        "frozen_scope": rubric,
        "cells": cells,
        "protocol_sha256": driver.sha256_file(source),
        "arms": {a: ["--repair-scope-policy", p] for a, p in rubric["arms"].items()},
    }
    driver.write_json(root / "component-protocol.json", archive)
    return cells


def seal_cell(driver, directory):
    driver.write_json(directory / "cell-manifest.json", driver.cell_manifest(directory))


@pytest.mark.parametrize("stage,count", [("diagnostic", 16), ("confirmation", 20)])
@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
def test_scope_plan_is_offline_and_only_policy_differs(
    scope_driver, monkeypatch, capsys, tmp_path, stage, count, recovery_policy
):
    def forbidden(*args, **kwargs):
        pytest.fail("offline plan attempted credentials, Docker or network")

    monkeypatch.setattr(scope_driver.runner.ProfileResolver, "resolve", forbidden)
    monkeypatch.setattr(scope_driver.runner, "check_host", forbidden)
    monkeypatch.setattr(scope_driver.runner, "load_rows", forbidden)
    argv = [
        "driver",
        "--experiment",
        "repair_scope_v1",
        "--scope-stage",
        stage,
        "--work-root",
        str(tmp_path),
        "--model",
        "gpt-6-luna",
        "--no-cost-limit",
        "--provider-config",
        str(tmp_path / "missing.toml"),
        "--env-file",
        str(tmp_path / "missing.env"),
        "--harness-python",
        "missing-python",
    ]
    if recovery_policy == "feedback_v1":
        argv += ["--tool-recovery-policy", recovery_policy]
    monkeypatch.setattr(sys, "argv", argv)
    assert scope_driver.main() == 0
    plan = json.loads(capsys.readouterr().out)
    assert len(plan["cells"]) == count
    assert len({(c["instance_id"], c["arm"]) for c in plan["cells"]}) == count
    assert [c["arm"] for c in plan["cells"][:4]] == list("ABBA")
    a, b = plan["effective_arms"]["A"], plan["effective_arms"]["B"]
    assert (
        a.get("tool_recovery_policy", "legacy_limits_v1")
        == b.get("tool_recovery_policy", "legacy_limits_v1")
        == recovery_policy
    )
    assert a["execution"].get("tool_recovery_policy", "legacy_limits_v1") == recovery_policy
    assert ("--tool-recovery-policy" in plan["common_argv"]) == (recovery_policy == "feedback_v1")
    assert a["budget"] == b["budget"]
    assert a["budget"]["max_seconds"] == 7200
    assert a["budget"]["max_input_tokens"] is None
    assert a["execution"] == {k: v for k, v in b["execution"].items() if k != "repair_scope_policy"}
    for key in ("execution", "repair_scope_policy", "workflow_prompt", "workflow_prompt_sha256"):
        a.pop(key)
        b.pop(key)
    assert a == b
    assert ("--allow-holdout" in plan["common_argv"]) == (stage == "confirmation")
    if stage == "confirmation":
        assert set(plan["images"].values()) == {"needs_pin"}
        monkeypatch.setattr(sys, "argv", [*argv, "--execute-real"])
        with pytest.raises(ValueError, match="must be pinned"):
            scope_driver.main()
    monkeypatch.setattr(sys, "argv", [*argv, "--repeats", "2"])
    with pytest.raises(ValueError, match="one repeat"):
        scope_driver.main()


def test_scope_summary_retains_four_outcomes_missing_and_unknown_usage(scope_driver, tmp_path):
    ids = ["both", "a", "b", "neither", "missing"]
    cells = archive_scope(scope_driver, tmp_path, ids)
    for c in cells:
        if c["instance_id"] == "missing":
            continue
        resolved = c["instance_id"] == "both" or c["instance_id"] == c["arm"].lower()
        path = tmp_path / "runs" / f"{c['instance_id']}-r1-{c['arm']}" / "results.json"
        scope_driver.write_json(
            path,
            {
                "complete": True,
                "results": [
                    {
                        "instance_id": c["instance_id"],
                        "outcome": "resolved" if resolved else "unresolved",
                        "task_status": "completed",
                        "usage_complete": c["instance_id"] != "neither",
                        "seconds": 10,
                        "metrics": {
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "cost_status": "unknown",
                            "cost_usd": 0,
                        },
                    }
                ],
            },
        )
        seal_cell(scope_driver, path.parent)
    summary = scope_driver.summarize(tmp_path, cells, experiment="repair_scope_v1")
    assert summary["paired_outcomes"] == {
        "both": 1,
        "a_only": 1,
        "b_only": 1,
        "neither": 1,
        "unknown": 1,
    }
    assert not summary["complete"]
    assert summary["arms"]["A"]["expected"] == 5
    assert summary["arms"]["A"]["resolved_fraction"] is None
    assert summary["arms"]["A"]["reachable_resolved"] == [2, 3]
    assert summary["arms"]["A"]["costs"]["input_tokens"]["unknown"] == 2
    assert summary["arms"]["A"]["costs"]["cost_usd"]["total_observed"] is None
    assert summary["unreviewed_dimensions"] == 50
    rubric = summary["frozen_scope"]
    scope_driver.write_scope_review(tmp_path, cells, summary, rubric)
    records = [
        json.loads(line) for line in (tmp_path / "scope-review.jsonl").read_text().splitlines()
    ]
    evidence = tmp_path / "trace.jsonl"
    evidence.write_text('{"type":"tool.completed"}\n')
    ref = {"path": "trace.jsonl", "sha256": scope_driver.sha256_file(evidence), "event_index": 1}
    records[0].update(
        reviewer="maintainer",
        assessment="covered",
        public_basis_refs=[ref],
        trajectory_refs=[ref],
        rationale="public contract and changed shared path",
    )
    (tmp_path / "scope-review.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    checked = scope_driver.summarize_scope(tmp_path, cells)
    assert checked["unreviewed_dimensions"] == 49
    assert checked["reviews"][0]["trajectory_refs"][0]["event_index"] == 1
    evidence.write_text('{"type":"changed"}\n')
    with pytest.raises(ValueError, match="reference hash"):
        scope_driver.summarize_scope(tmp_path, cells)


def test_scope_cell_resume_verifies_evidence_and_incomplete_tasks(scope_driver, tmp_path):
    tmp_path = tmp_path / "one-r1-A"
    scope_driver.write_json(
        tmp_path / "results.json",
        {
            "complete": True,
            "results": [{"task_status": "completed", "instance_id": "one"}],
        },
    )
    scope_driver.write_json(tmp_path / "cell-manifest.json", scope_driver.cell_manifest(tmp_path))
    scope_driver.verify_completed_cell(tmp_path, require_manifest=True)
    (tmp_path / "trace.jsonl").write_text("changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        scope_driver.verify_completed_cell(tmp_path, require_manifest=True)
    scope_driver.write_json(tmp_path / "results.json", {"complete": False})
    seal_cell(scope_driver, tmp_path)
    with pytest.raises(ValueError, match="incomplete cell"):
        scope_driver.verify_completed_cell(tmp_path, require_manifest=True)


def test_layered_component_observations_use_report_semantics(runner, tmp_path):
    from patchloop.domain import TaskReport

    trace = tmp_path / "trace.jsonl"
    trace.write_text('{"type":"context.compacted","data":{}}\n')
    diagnostics = {"successful_compactions": 1, "failed_compactions": 2}
    result = runner.component_observations(
        trace, TaskReport(summary="done", context_diagnostics=diagnostics)
    )
    assert result["context_diagnostics"] == diagnostics
    assert result["checkpoints_published"] == 0  # historical field keeps its original meaning
    assert result["context_events"][0]["event_index"] == 1
    assert runner.component_observations(trace)["context_diagnostics"] is None


@pytest.mark.parametrize("drift", ["source", "protocol", "evidence"])
def test_scope_execution_reuses_runner_and_refuses_changed_resume(
    scope_driver, monkeypatch, tmp_path, drift
):
    from types import SimpleNamespace

    frozen_path = tmp_path / "scope-protocol.json"
    frozen_path.write_bytes(scope_driver.SCOPE_PROTOCOL.read_bytes())
    monkeypatch.setattr(scope_driver, "SCOPE_PROTOCOL", frozen_path)
    frozen = json.loads(frozen_path.read_text())
    binding = SimpleNamespace(
        model_dump=lambda **kwargs: {
            "profile_id": "openai-wide",
            "model": "gpt-6-luna",
            "generation": frozen["generation"],
            "transport": frozen["transport"],
        }
    )
    monkeypatch.setattr(scope_driver.runner.ProfileResolver, "resolve", lambda *a: binding)

    def archive_source(root):
        path = root / "source/benchmarks/swebench/repair-scope-v1.protocol.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(frozen_path.read_bytes())

    monkeypatch.setattr(scope_driver.runner, "archive_source", archive_source)
    config = tmp_path / "providers.toml"
    config.write_text("# fixture")
    work = tmp_path / "experiment"
    argv = [
        "driver",
        "--experiment",
        "repair_scope_v1",
        "--work-root",
        str(work),
        "--model",
        "gpt-6-luna",
        "--no-cost-limit",
        "--execute-real",
        "--provider-config",
        str(config),
        "--env-file",
        str(tmp_path / "missing.env"),
        "--harness-python",
        "fixture-python",
    ]
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        label = args[args.index("--run-label") + 1]
        instance = args[args.index("--instance-id") + 1]
        scope_driver.write_json(
            work / "runs" / label / "results.json",
            {
                "complete": True,
                "results": [
                    {"instance_id": instance, "outcome": "unresolved", "task_status": "completed"}
                ],
            },
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(scope_driver.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", argv)
    assert scope_driver.main() == 0
    assert len(calls) == 16
    assert all(
        "--repair-scope-policy" in call and "--command-execution-policy" in call for call in calls
    )
    assert scope_driver.main() == 0
    assert len(calls) == 16
    if drift == "source":
        monkeypatch.setattr(scope_driver.runner, "source_digest", lambda: "changed")
    elif drift == "protocol":
        frozen["review"]["unknown"] = "changed rubric"
        frozen_path.write_text(json.dumps(frozen))
    else:
        next((work / "runs").glob("*/results.json")).write_text('{"complete":true}')
    with pytest.raises(ValueError, match=r"frozen protocol|hash mismatch"):
        scope_driver.main()


def test_scope_summary_keeps_paused_official_result_separate(scope_driver, tmp_path):
    cells = archive_scope(scope_driver, tmp_path, ["paused"])
    scope_driver.write_json(
        tmp_path / "runs/paused-r1-A/results.json",
        {
            "complete": True,
            "results": [
                {
                    "instance_id": "paused",
                    "outcome": "resolved",
                    "task_status": "running",
                    "runtime_condition": "paused",
                }
            ],
        },
    )
    seal_cell(scope_driver, tmp_path / "runs/paused-r1-A")
    summary = scope_driver.summarize_scope(tmp_path, cells)
    assert not summary["complete"]
    assert summary["arms"]["A"]["known_resolved"] == 1
    assert summary["arms"]["A"]["resolved_fraction"] is None
    assert summary["paired_outcomes"] == {"unknown": 1}


@pytest.mark.parametrize("field", ["model", "generation", "transport"])
def test_scope_binding_cannot_fall_back_to_other_capacity(scope_driver, field):
    from types import SimpleNamespace

    protocol = json.loads(scope_driver.SCOPE_PROTOCOL.read_text())
    values = {
        "model": protocol["model"],
        "profile_id": protocol["provider"],
        "generation": dict(protocol["generation"]),
        "transport": dict(protocol["transport"]),
    }
    binding = SimpleNamespace(model_dump=lambda **kwargs: values)
    scope_driver.validate_scope_binding(binding, protocol)
    if field == "model":
        values["model"] = "other-model"
    elif field == "generation":
        values[field]["max_output_tokens"] = 1024
    else:
        values[field]["max_retries"] = 3
    with pytest.raises(ValueError, match="frozen scope protocol"):
        scope_driver.validate_scope_binding(binding, protocol)


def write_scope_cell(driver, root, cell, *, sealed=True, complete=True, **values):
    directory = root / "runs" / f"{cell['instance_id']}-r1-{cell['arm']}"
    item = {
        "instance_id": cell["instance_id"],
        "outcome": "unresolved",
        "task_status": "completed",
        "usage_complete": True,
        "seconds": 10,
        "metrics": {"input_tokens": 100, "output_tokens": 20},
        **values,
    }
    driver.write_json(directory / "results.json", {"complete": complete, "results": [item]})
    (directory / "trace.jsonl").write_text('{"type":"tool.completed"}\n')
    if sealed:
        seal_cell(driver, directory)
    return directory


def test_archived_summary_uses_old_rubric_without_runtime_dependencies(
    scope_driver, tmp_path, monkeypatch, capsys
):
    rubric = json.loads(scope_driver.SCOPE_PROTOCOL.read_text())
    rubric["stages"]["confirmation"].reverse()
    rubric["rubric_version"] = "archived-rubric"
    rubric["review"]["dimensions"] = {"archived_dimension": ["supported", "unknown"]}
    cells = archive_scope(scope_driver, tmp_path, stage="confirmation", rubric=rubric)
    directory = write_scope_cell(scope_driver, tmp_path, cells[0])
    monkeypatch.setattr(scope_driver, "SCOPE_PROTOCOL", tmp_path / "missing-current-protocol")

    def forbidden(*args, **kwargs):
        pytest.fail("offline analysis accessed execution configuration or credentials")

    monkeypatch.setattr(scope_driver.runner, "main", forbidden)
    monkeypatch.setattr(scope_driver.runner, "source_digest", forbidden)
    monkeypatch.setattr(scope_driver.runner.ProfileResolver, "resolve", forbidden)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "driver",
            "--summary-only",
            "--work-root",
            str(tmp_path),
            "--provider-config",
            str(tmp_path / "missing-provider"),
        ],
    )
    assert scope_driver.main() == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["stage"] == "confirmation"
    assert summary["cells"] == cells
    assert summary["frozen_scope"] == rubric
    assert summary["artifact_kind"] == "run_analysis"
    review = tmp_path / "scope-review.jsonl"
    records = [json.loads(line) for line in review.read_text().splitlines()]
    assert all(r["dimension"] == "archived_dimension" for r in records)
    ref = {
        "path": (directory / "trace.jsonl").relative_to(tmp_path).as_posix(),
        "sha256": scope_driver.sha256_file(directory / "trace.jsonl"),
        "event_index": 1,
    }
    records[0].update(
        assessment="supported",
        reviewer="maintainer",
        rationale="checked contract",
        public_basis_refs=[ref],
        trajectory_refs=[ref],
    )
    review.write_text("\n".join(json.dumps(r) for r in records))
    original_manifest = (directory / "cell-manifest.json").read_bytes()
    assert scope_driver.main() == 0
    assert json.loads(capsys.readouterr().out)["unreviewed_dimensions"] == 19
    assert (directory / "cell-manifest.json").read_bytes() == original_manifest


@pytest.mark.parametrize(
    "change",
    [
        "result",
        "trace",
        "manifest",
        "invalid_manifest",
        "identity",
        "rubric",
        "protocol_bytes",
        "cells",
        "arms",
        "explicit_stage",
        "explicit_experiment",
        "missing_archive",
    ],
)
def test_summary_rejects_bad_archive_without_overwriting_reports(
    scope_driver, tmp_path, monkeypatch, capsys, change
):
    cells = archive_scope(scope_driver, tmp_path)
    directory = write_scope_cell(scope_driver, tmp_path, cells[0])
    argv = [
        "driver",
        "--summary-only",
        "--experiment",
        "repair_scope_v1",
        "--work-root",
        str(tmp_path),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    assert scope_driver.main() == 0
    capsys.readouterr()
    outputs = {
        name: (tmp_path / name).read_bytes()
        for name in ("component-summary.json", "scope-review.jsonl", "scope-report.md")
    }
    if change in {"result", "identity"}:
        result = json.loads((directory / "results.json").read_text())
        result["results"][0]["outcome" if change == "result" else "instance_id"] = "resolved"
        scope_driver.write_json(directory / "results.json", result)
        if change == "identity":
            seal_cell(scope_driver, directory)
    elif change == "trace":
        (directory / "trace.jsonl").write_text("changed evidence")
    elif change == "manifest":
        (directory / "cell-manifest.json").unlink()
    elif change == "invalid_manifest":
        (directory / "cell-manifest.json").write_text("not json")
    elif change == "protocol_bytes":
        source = tmp_path / "source/benchmarks/swebench/repair-scope-v1.protocol.json"
        source.write_bytes(source.read_bytes() + b"\n")
    elif change == "explicit_stage":
        monkeypatch.setattr(sys, "argv", [*argv, "--scope-stage", "confirmation"])
    elif change == "explicit_experiment":
        monkeypatch.setattr(sys, "argv", [*argv, "--experiment", "components_v1"])
    elif change == "missing_archive":
        (tmp_path / "component-protocol.json").unlink()
    else:
        path = tmp_path / "component-protocol.json"
        archive = json.loads(path.read_text())
        if change == "rubric":
            archive["frozen_scope"]["rubric_version"] = "changed"
        elif change == "cells":
            archive["cells"].reverse()
        else:
            archive["arms"]["A"] = ["--repair-scope-policy", "scope_check_v1"]
        scope_driver.write_json(path, archive)
    with pytest.raises(ValueError):
        scope_driver.main()
    assert {name: (tmp_path / name).read_bytes() for name in outputs} == outputs


def test_scope_summary_retains_failed_missing_and_unverified_interrupted_cells(
    scope_driver, tmp_path
):
    cells = archive_scope(scope_driver, tmp_path, ["failed", "interrupted", "missing"])
    for cell in cells[:4]:
        write_scope_cell(
            scope_driver,
            tmp_path,
            cell,
            complete=False,
            sealed=cell["instance_id"] == "failed",
            task_status="failed",
        )
    result = scope_driver.summarize_scope(tmp_path)
    assert [r["evidence_status"] for r in result["rows"]] == [
        "verified",
        "verified",
        "unverified",
        "unverified",
        "missing",
        "missing",
    ]
    assert result["expected"] == 6 and not result["complete"]
    assert result["pairs"][0]["b_over_a"] == {"seconds": 1, "total_tokens": 1}
    assert result["pairs"][1]["b_over_a"] == {"seconds": None, "total_tokens": None}
    assert result["arms"]["A"]["costs"]["seconds"]["total_observed"] == 20
    # Even an incomplete cell with an existing manifest must match it.
    (tmp_path / "runs/failed-r1-A/trace.jsonl").write_text("changed")
    with pytest.raises(ValueError, match="failed-r1-A"):
        scope_driver.summarize_scope(tmp_path)


def test_scope_preparation_needs_no_runtime_arguments(scope_driver, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(scope_driver.runner, "main", lambda *a: pytest.fail("must not plan a run"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "driver",
            "--summary-only",
            "--experiment",
            "repair_scope_v1",
            "--scope-stage",
            "confirmation",
            "--work-root",
            str(tmp_path),
        ],
    )
    assert scope_driver.main() == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["artifact_kind"] == "preparation"
    assert summary["expected"] == 20 and summary["unreviewed_dimensions"] == 100
    assert not summary["complete"]
    (tmp_path / "runs/interrupted").mkdir(parents=True)
    with pytest.raises(ValueError, match="requires a frozen"):
        scope_driver.main()


@pytest.mark.parametrize("arm", ["A", "B"])
@pytest.mark.parametrize(
    "unknown",
    [
        "usage",
        "attempts",
        "calls",
        "seconds_missing",
        "seconds_zero",
        "tokens_missing",
        "tokens_zero",
        "unverified",
    ],
)
def test_scope_paired_cost_qualification(scope_driver, tmp_path, arm, unknown):
    cells = archive_scope(scope_driver, tmp_path, ["valid", "unknown"])
    for cell in cells:
        values = {
            "seconds": 10 if cell["arm"] == "A" else (11 if cell["instance_id"] == "valid" else 30),
            "metrics": {"input_tokens": 100, "output_tokens": 20},
        }
        affected = cell == next(
            c for c in cells if c["instance_id"] == "unknown" and c["arm"] == arm
        )
        if affected:
            if unknown == "usage":
                values["usage_complete"] = False
            elif unknown in {"attempts", "calls"}:
                values["metrics"][
                    "unknown_usage_attempts"
                    if unknown == "attempts"
                    else "unknown_model_usage_calls"
                ] = 1
            elif unknown.startswith("seconds"):
                values["seconds"] = None if unknown.endswith("missing") else 0
            elif unknown.startswith("tokens"):
                values["metrics"] = (
                    {"input_tokens": None, "output_tokens": 20}
                    if unknown.endswith("missing")
                    else {"input_tokens": 0, "output_tokens": 0}
                )
        write_scope_cell(
            scope_driver,
            tmp_path,
            cell,
            sealed=not (affected and unknown == "unverified"),
            complete=not (affected and unknown == "unverified"),
            **values,
        )
    summary = scope_driver.summarize_scope(tmp_path)
    for metric in ("seconds", "total_tokens"):
        excluded = not (
            (unknown.startswith("seconds") and metric == "total_tokens")
            or (unknown.startswith("tokens") and metric == "seconds")
        )
        assert summary["paired_cost_ratios"][metric]["unknown"] == int(excluded)
        if excluded:
            assert summary["pairs"][1]["b_over_a"][metric] is None
            assert summary["paired_cost_ratios"][metric]["median"] == (
                1.1 if metric == "seconds" else 1
            )
    if unknown in {"usage", "attempts", "calls"}:
        assert summary["pairs"][1]["b_minus_a"]["seconds"] == 20
        assert summary["paired_outcomes"] == {"neither": 2}


def test_scope_cost_ratios_all_unknown_stay_null(scope_driver, tmp_path):
    cells = archive_scope(scope_driver, tmp_path, ["unknown"])
    for cell in cells:
        write_scope_cell(scope_driver, tmp_path, cell, usage_complete=False)
    result = scope_driver.summarize_scope(tmp_path)
    assert result["paired_cost_ratios"] == {
        "seconds": {"median": None, "unknown": 1},
        "total_tokens": {"median": None, "unknown": 1},
    }


@pytest.mark.parametrize(
    "option,value",
    [
        ("post-edit-diagnostics", "python_compile_v1"),
        ("command-output-presentation", "head_tail_v1"),
        ("environment-observation", "workspace_v1"),
        ("command-workdir-policy", "repository_relative_v1"),
        ("tool-scheduling-policy", "read_parallel_v1"),
        ("output-recovery-policy", "history_hint_v1"),
        ("edit-recovery-policy", "last_edit_v1"),
        ("repair-feedback-policy", "repeat_check_v1"),
    ],
)
def test_capability_runner_dry_run_freezes_one_option(runner, monkeypatch, capsys, option, value):
    options = ["--command-execution-policy", "sandboxed_argv_v1"] if "workdir" in option else []
    if option == "edit-recovery-policy":
        options += ["--tool-contract-version", "recovery_v1"]
    if option == "repair-feedback-policy":
        options += ["--tool-recovery-policy", "feedback_v1"]
    options += ["--append-only-optimization", "layered_v1", "--compression-policy", "harness_v1"]
    monkeypatch.setattr(
        sys, "argv", ["runner", "plan", "--no-cost-limit", "--" + option, value, *options]
    )
    assert runner.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["execution"][option.replace("-", "_")] == value
    assert result["model_calls"] == 0


def test_recovery_component_driver_archives_arguments(monkeypatch, tmp_path, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    driver = importlib.import_module("run_component_ablation")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "driver",
            "--work-root",
            str(tmp_path),
            "--experiment",
            "repair_scope_v1",
            "--model",
            "gpt-6-luna",
            "--no-cost-limit",
            "--provider-config",
            str(tmp_path / "missing.toml"),
            "--env-file",
            str(tmp_path / "missing.env"),
            "--harness-python",
            "missing-python",
            "--output-recovery-policy",
            "history_hint_v1",
            "--edit-recovery-policy",
            "last_edit_v1",
            "--repair-feedback-policy",
            "repeat_check_v1",
            "--tool-recovery-policy",
            "feedback_v1",
        ],
    )
    assert driver.main() == 0
    protocol = json.loads(capsys.readouterr().out)
    assert protocol["edit_recovery_policy"] == "last_edit_v1"
    assert protocol["repair_feedback_policy"] == "repeat_check_v1"
    assert protocol["output_recovery_policy"] == "history_hint_v1"
    assert "--edit-recovery-policy" in protocol["common_argv"]
    assert all(
        arm["execution"]["edit_recovery_policy"] == "last_edit_v1"
        for arm in protocol["effective_arms"].values()
    )
