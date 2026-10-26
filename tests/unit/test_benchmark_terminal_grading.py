"""Terminal grading must never rerun an agent or hide its failed task state."""

import hashlib
import json
import shutil

import pytest

from tests.unit.test_benchmark_approval import agent_case as agent_case
from tests.unit.test_benchmark_approval import modules as modules
from tests.unit.test_component_ablation import (
    archive_scope,
    write_scope_cell,
)
from tests.unit.test_component_ablation import (
    scope_driver as scope_driver,
)


@pytest.fixture
def saved_failure(agent_case, modules, monkeypatch, tmp_path):
    c = agent_case
    runner, driver = modules
    task, _ = c.run([c.done])
    root = tmp_path / "experiment"
    run = root / "runs" / f"{c.instance.instance_id}-r1-A"
    workspace = run / "workspaces" / c.instance.instance_id
    shutil.copytree(c.repo, workspace)
    data = task.model_dump(mode="json")
    data.update(
        status="failed", outcome="failed", runtime_condition="ended", repository=str(workspace)
    )
    data["report"].update(termination_kind="no_progress", summary="retry limit reached")
    task = type(task).model_validate(data)
    patch = "diff --git a/example.py b/example.py\n"
    runner.write_json(run / f"{c.instance.instance_id}.task.json", task.model_dump(mode="json"))
    runner.write_json(
        run / "configuration.json",
        {
            "instances": [c.instance.instance_id],
            "execution": c.execution.model_dump(mode="json"),
            "budget": c.budget.model_dump(mode="json"),
            "provider_binding": c.binding.model_dump(mode="json"),
        },
    )
    runner.write_json(
        run / "results.json",
        {
            "complete": False,
            "results": [
                {
                    "instance_id": c.instance.instance_id,
                    "task_id": task.id,
                    "task_status": "failed",
                    "runtime_condition": "ended",
                    "outcome": "not_evaluated",
                    "metrics": task.report.model_dump(mode="json"),
                    "usage_complete": True,
                    "patch_sha256": hashlib.sha256(patch.encode()).hexdigest(),
                    "stop_reason": "task_not_completed",
                    "seconds": 30,
                }
            ],
        },
    )
    (run / "predictions.jsonl").write_text(
        json.dumps(
            {
                "instance_id": c.instance.instance_id,
                "model_name_or_path": "patchloop",
                "model_patch": patch,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    runner.write_json(run / "cell-manifest.json", driver.cell_manifest(run))

    def forbidden(*a, **kw):
        pytest.fail("grading must not run the agent, tools or model")

    monkeypatch.setattr(runner, "run_agent", forbidden)
    monkeypatch.setattr(runner, "prepare_workspace", forbidden)
    monkeypatch.setattr(runner, "export_patch", forbidden)
    monkeypatch.setattr(runner.ProviderFactory, "create", forbidden)

    def grade():
        return runner.grade_saved_failure(
            root,
            run,
            c.instance,
            {},
            task.id,
            c.execution,
            c.budget,
            c.binding,
            tmp_path / "harness/bin/python",
            None,
        )

    return root, run, task, patch, grade


@pytest.mark.parametrize("outcome", ["unresolved", "resolved", "evaluation_error"])
def test_grading_saved_failure_preserves_agent_and_uses_only_frozen_patch(
    saved_failure, agent_case, modules, monkeypatch, outcome
):
    runner, driver = modules
    root, run, task, patch, finish = saved_failure
    before = driver.cell_manifest(run)
    driver.archive_terminal_failure(root, run, agent_case.instance.instance_id, task.id)
    calls = []

    def grade(*args):
        assert args[4]["model_patch"] == patch
        calls.append(args)
        if outcome == "evaluation_error":
            raise TimeoutError("grader unavailable")
        return outcome

    monkeypatch.setattr(runner, "grade", grade)
    assert finish() == (1 if outcome == "evaluation_error" else 0)
    assert len(calls) == 1
    result = json.loads((run / "results.json").read_text(encoding="utf-8"))
    item = result["results"][0]
    assert item["task_status"] == "failed" and item["runtime_condition"] == "ended"
    assert item["outcome"] == outcome and item["seconds"] == 30
    assert item["metrics"] == task.report.model_dump(mode="json")
    assert result["complete"] is (outcome != "evaluation_error")
    archive = root / "interruptions" / (run.name + "-before-terminal-grade")
    assert driver.verify_cell_manifest(archive, required=True) == "verified"
    for name, digest in before.items():
        if name != "results.json":
            assert runner.sha256_file(run / name) == digest
    runner.write_json(run / "cell-manifest.json", driver.cell_manifest(run))
    if outcome != "evaluation_error":
        driver.verify_completed_cell(run, require_manifest=True)
    else:
        assert item["stop_reason"] == "evaluation_error"
        with pytest.raises(ValueError, match="incomplete cell"):
            driver.verify_completed_cell(run, require_manifest=True)


@pytest.mark.parametrize("tamper", ["task", "patch", "config", "archive"])
def test_finalization_rejects_changed_evidence_before_grading(
    saved_failure, agent_case, modules, monkeypatch, tamper
):
    runner, driver = modules
    root, run, task, _patch, finish = saved_failure
    driver.archive_terminal_failure(root, run, agent_case.instance.instance_id, task.id)
    target = {
        "task": run / f"{agent_case.instance.instance_id}.task.json",
        "patch": run / "predictions.jsonl",
        "config": run / "configuration.json",
        "archive": root / "interruptions" / (run.name + "-before-terminal-grade") / "results.json",
    }[tamper]
    target.write_bytes(target.read_bytes() + b" ")
    monkeypatch.setattr(runner, "grade", lambda *a: pytest.fail("must reject before grading"))
    with pytest.raises(ValueError, match="evidence changed"):
        finish()


@pytest.mark.parametrize("authorized", [False, True])
def test_terminal_grading_keeps_unknown_usage_and_requires_recovery_evidence(
    saved_failure, agent_case, modules, monkeypatch, authorized
):
    runner, driver = modules
    root, run, task, _patch, finish = saved_failure
    data = task.model_dump(mode="json")
    data["report"].update(
        unknown_usage_attempts=1, unknown_model_usage_calls=1, model_usage_exact=False
    )
    task = type(task).model_validate(data)
    runner.write_json(
        run / f"{agent_case.instance.instance_id}.task.json", task.model_dump(mode="json")
    )
    saved = json.loads((run / "results.json").read_text(encoding="utf-8"))
    saved["results"][0].update(metrics=task.report.model_dump(mode="json"), usage_complete=False)
    runner.write_json(run / "results.json", saved)
    trace = run / "workspaces" / agent_case.instance.instance_id / ".patchloop/trace.jsonl"
    events = [
        {"type": "provider.request.started", "data": {"request_id": "uncertain", "step": 3}},
        {"type": "model.usage_unknown", "data": {"step": 3}},
        {
            "type": "provider.attempt.finished",
            "data": {"request_id": "uncertain", "attempt_id": "failed", "usage_unknown": True},
        },
        {"type": "provider.request.completed", "data": {"request_id": "uncertain"}},
    ]
    if authorized:
        events.append(
            {"type": "provider.request.retry_authorized", "data": {"request_id": "uncertain"}}
        )
    with trace.open("a", encoding="utf-8") as out:
        out.write("".join(json.dumps(e) + "\n" for e in events))
    runner.write_json(run / "cell-manifest.json", driver.cell_manifest(run))
    driver.archive_terminal_failure(root, run, agent_case.instance.instance_id, task.id)
    monkeypatch.setattr(runner, "grade", lambda *a: "unresolved")
    assert finish() == (0 if authorized else 1)
    result = json.loads((run / "results.json").read_text(encoding="utf-8"))
    assert result["complete"] is authorized
    assert result["results"][0]["usage_complete"] is False
    assert result["results"][0]["metrics"]["unknown_usage_attempts"] == 1


@pytest.mark.parametrize(
    "status,condition,kind,eligible",
    [
        ("failed", "ended", "no_progress", True),
        ("failed", "ended", "budget_exceeded", True),
        ("failed", "ended", "provider_error", False),
        ("failed", "ended", "state_consistency", False),
        ("running", "paused", "provider_error", False),
        ("running", "waiting_for_approval", None, False),
    ],
)
def test_terminal_failure_boundary(saved_failure, modules, status, condition, kind, eligible):
    runner, _ = modules
    task = saved_failure[2]
    data = task.model_dump(mode="json")
    data.update(
        status=status,
        runtime_condition=condition,
        outcome="active" if status == "running" else "failed",
    )
    data["report"]["termination_kind"] = kind
    task = type(task).model_validate(data)
    assert runner.evaluable_task(task) is eligible
    assert (runner.task_stop_reason(task, usage_known=True, recovered=False) is None) is eligible


def test_failed_scored_cell_is_in_outcome_comparison_but_unknown_cost_stays_unknown(
    scope_driver, tmp_path
):
    cells = archive_scope(scope_driver, tmp_path)
    for cell in cells[:2]:
        write_scope_cell(
            scope_driver,
            tmp_path,
            cell,
            task_status="failed",
            runtime_condition="ended",
            evaluation_complete=True,
            terminal_grading_policy="failed_task_v1",
            usage_complete=False,
            metrics={
                "termination_kind": "no_progress",
                "input_tokens": 100,
                "output_tokens": 20,
                "unknown_usage_attempts": 1,
            },
        )
    result = scope_driver.summarize_scope(tmp_path, cells)
    assert all(row["complete"] for row in result["rows"][:2])
    assert result["pairs"][0]["outcome"] == "neither"
    assert result["pairs"][0]["b_over_a"]["total_tokens"] is None
    assert result["pairs"][0]["b_over_a"]["seconds"] is None


def test_cli_failed_task_mode_dispatches_without_agent(
    saved_failure, agent_case, modules, monkeypatch, tmp_path
):
    runner, _ = modules
    root, run, task, _patch, _finish = saved_failure
    c = agent_case
    runner.write_json(root / "environment-readiness.json", {})
    monkeypatch.setattr(runner, "check_host", lambda *a, **kw: {"passed": True})
    monkeypatch.setattr(
        runner,
        "command",
        lambda argv, **kw: (
            runner.HARNESS_REVISION
            if argv[0] == "git"
            else str(tmp_path / "SWE-bench/swebench/__init__.py")
        ),
    )
    monkeypatch.setattr(runner, "load_rows", lambda *a: {c.instance.instance_id: {}})
    monkeypatch.setattr(runner, "public_problem", lambda *a: "issue")
    monkeypatch.setattr(runner, "validate_readiness", lambda *a, **kw: None)
    monkeypatch.setattr(runner.ProfileResolver, "resolve", lambda *a: c.binding)
    calls = []
    monkeypatch.setattr(runner, "grade_saved_failure", lambda *a: calls.append(a) or 0)
    assert (
        runner.main(
            [
                "run",
                "--execute-real",
                "--work-root",
                str(root),
                "--stage",
                "diagnostic",
                "--instance-id",
                c.instance.instance_id,
                "--run-label",
                run.name,
                "--provider",
                "fixture",
                "--model",
                c.binding.model,
                "--harness-python",
                str(tmp_path / "env/bin/python"),
                "--no-cost-limit",
                "--benchmark-approval",
                "sandboxed_benchmark_v1",
                "--grade-failed-task",
                task.id,
            ]
        )
        == 0
    )
    assert len(calls) == 1 and calls[0][1] == run and calls[0][4] == task.id
