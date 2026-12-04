"""The ParallACT operator must confirm the requested project settings before admitting sessions."""

import json
from pathlib import Path

import pytest

from patchloop.domain import TaskBudget


@pytest.mark.parametrize(
    ("code_index", "mismatch"),
    [(False, None), (True, None), (True, "budget"), (True, "code-index")],
)
def test_operator_checks_effective_settings_before_accepting_sessions(
    tmp_path, monkeypatch, capsys, code_index, mismatch
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    import parallact_observer as observer
    import parallact_preflight
    from run_swe_rebench import repository_benchmark_budget

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(observer, "DB", tmp_path / "state.db")
    environment = tmp_path / "prepared.json"
    environment.write_text(json.dumps({"image": "native:test", "repository": str(tmp_path)}))
    monkeypatch.setenv("PARALLACT_ENVIRONMENT", str(environment))
    monkeypatch.setenv("PARALLACT_PROVIDER_CONFIG", str(tmp_path / "providers.toml"))
    if code_index:
        monkeypatch.setenv("PARALLACT_CODE_INDEX", "1")
    else:
        monkeypatch.delenv("PARALLACT_CODE_INDEX", raising=False)
    benchmark = repository_benchmark_budget()
    assert (benchmark.max_steps, benchmark.max_seconds) == (300, 3000)

    def preflight(path):
        assert path == environment
        return {"route": "project_worker_private_view", "exit": 0}

    monkeypatch.setattr(parallact_preflight, "run_preflight", preflight)

    def project(*args, expected):
        assert args[0] == "init"
        assert ("--code-index" in args) == code_index
        assert args[args.index("--sandbox") + 1] == "docker"
        assert args[args.index("--sandbox-image") + 1] == "native:test"
        assert args[args.index("--command-execution-policy") + 1] == "sandboxed_argv_v1"
        budget_file = Path(args[args.index("--task-budget") + 1])
        assert TaskBudget.for_new_task(**json.loads(budget_file.read_bytes())) == benchmark
        actual = TaskBudget.for_new_task() if mismatch == "budget" else benchmark
        return {
            "status": "active",
            "task_budget": actual.model_dump(mode="json"),
            "multilingual_code_index": not code_index if mismatch == "code-index" else code_index,
            "max_workers": 8,
            "project_id": "new-project",
            "verification_ids": [],
        }

    monkeypatch.setattr(observer, "project", project)
    if mismatch is None:
        observer.init()
    else:
        with pytest.raises(RuntimeError, match=mismatch):
            observer.init()
    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert events == (["worker_preflight", "ready"] if mismatch is None else ["worker_preflight"])
