"""The ParallACT operator must confirm the shared repository benchmark budget at startup."""

import json
from pathlib import Path

import pytest

from patchloop.domain import TaskBudget


@pytest.mark.parametrize("use_benchmark_budget", [True, False])
def test_operator_checks_effective_budget_before_accepting_sessions(
    tmp_path, monkeypatch, capsys, use_benchmark_budget
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    import parallact_observer as observer
    from run_swe_rebench import repository_benchmark_budget

    monkeypatch.setattr(observer, "DB", tmp_path / "state.db")
    environment = tmp_path / "prepared.json"
    environment.write_text(json.dumps({"image": "native:test"}))
    monkeypatch.setenv("PARALLACT_ENVIRONMENT", str(environment))
    monkeypatch.setenv("PARALLACT_PROVIDER_CONFIG", str(tmp_path / "providers.toml"))
    benchmark = repository_benchmark_budget()
    assert (benchmark.max_steps, benchmark.max_seconds) == (300, 3000)

    def project(*args, expected):
        assert args[0] == "init"
        assert args[args.index("--sandbox") + 1] == "docker"
        assert args[args.index("--sandbox-image") + 1] == "native:test"
        assert args[args.index("--command-execution-policy") + 1] == "sandboxed_argv_v1"
        budget_file = Path(args[args.index("--task-budget") + 1])
        assert TaskBudget.for_new_task(**json.loads(budget_file.read_bytes())) == benchmark
        actual = benchmark if use_benchmark_budget else TaskBudget.for_new_task()
        return {
            "status": "active",
            "task_budget": actual.model_dump(mode="json"),
            "max_workers": 8,
            "project_id": "new-project",
            "verification_ids": [],
        }

    monkeypatch.setattr(observer, "project", project)
    if use_benchmark_budget:
        observer.init()
        assert json.loads(capsys.readouterr().out)["event"] == "ready"
    else:
        with pytest.raises(RuntimeError, match="budget"):
            observer.init()
