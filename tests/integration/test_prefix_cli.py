import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchloop.cli import app
from patchloop.domain import DEFAULT_PROMPT_CACHE_LAYOUT, PromptCacheLayout
from patchloop.evaluation import aop_source_fingerprint
from patchloop.persistence import SQLiteStore
from patchloop.providers import ModelResponse
from tests.support.layered_harness_fixtures import bound_fake as FakeProvider


@pytest.mark.parametrize("layout", [None, "legacy", "stable", "append_only"])
@pytest.mark.parametrize("entry", ["run", "session"])
def test_cli_task_entries_share_layout_selection(tmp_path, monkeypatch, layout, entry):
    provider = FakeProvider([ModelResponse(content="done")])
    # This test selects layouts; its fixture must admit the 128k product default.
    binding = provider.binding.model_dump(exclude={"fingerprint"})
    binding["capabilities"]["context_window_tokens"] = 200000
    provider.binding = type(provider.binding).model_validate(binding)
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)
    runner = CliRunner()
    if entry == "run":
        arguments = ["run", "Inspect the repository", "--repo", str(tmp_path)]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        assert created.exit_code == 0, created.output
        session_id = json.loads(created.stdout)["id"]
        arguments = [*prefix, "start", session_id, "Inspect the repository"]
    if layout is not None:
        arguments.extend(["--prompt-cache-layout", layout])
    result = runner.invoke(app, arguments)
    assert result.exit_code == 0, result.output
    task_id = json.loads(result.stdout)["id"]
    task = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db").get_task(task_id)
    expected = DEFAULT_PROMPT_CACHE_LAYOUT if layout is None else PromptCacheLayout(layout)
    assert task.execution.prompt_cache_layout is expected
    assert task.execution.append_only_optimization == (
        "layered_v1" if expected is PromptCacheLayout.APPEND_ONLY else "baseline_v1"
    )
    if expected is PromptCacheLayout.APPEND_ONLY:
        assert task.execution.compression_policy == "harness_v1"
        assert all("PATCHLOOP_MEMORY_" not in m.content for m in provider.requests[0][0])
        assert "rewrite_todo_list" in {tool.name for tool in provider.requests[0][1]}


@pytest.mark.parametrize("entry", ["run", "session"])
@pytest.mark.parametrize("optimization", ["baseline_v1", "balanced_v1", "harness_v1"])
def test_cli_creates_explicit_append_only_tasks_without_changing_resume_options(
    tmp_path, monkeypatch, entry, optimization
):
    provider = FakeProvider([ModelResponse(content="done")])
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)
    runner = CliRunner()
    if entry == "run":
        arguments = ["run", "Inspect the repository", "--repo", str(tmp_path)]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        assert created.exit_code == 0, created.output
        session_id = json.loads(created.stdout)["id"]
        arguments = [*prefix, "start", session_id, "Inspect the repository"]
    arguments.extend(
        [
            "--prompt-cache-layout",
            "append_only",
            "--append-only-optimization",
            optimization,
        ]
    )

    result = runner.invoke(app, arguments)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["execution"]["append_only_optimization"] == optimization
    task = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db").get_task(payload["id"])
    assert task.execution.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY
    assert task.execution.append_only_optimization == optimization


def test_run_cli_persists_explicit_time_budget(tmp_path, monkeypatch):
    provider = FakeProvider([ModelResponse(content="done")])
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "Inspect the repository",
            "--repo",
            str(tmp_path),
            "--max-seconds",
            "12.5",
        ],
    )

    assert result.exit_code == 0, result.output
    task_id = json.loads(result.stdout)["id"]
    task = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db").get_task(task_id)
    assert task.budget.max_seconds == 12.5


@pytest.mark.parametrize("entry", ["run", "session"])
@pytest.mark.parametrize(
    "optimization,policy,valid",
    [
        (None, "harness_v1", True),
        ("layered_v1", "harness_v1", True),
        ("harness_v1", "harness_v1", False),
        ("layered_v1", "unknown", False),
    ],
)
def test_layered_harness_cli_compression_axis(
    tmp_path, monkeypatch, entry, optimization, policy, valid
):
    provider = FakeProvider([ModelResponse(content="done")])
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)
    runner = CliRunner()
    if entry == "run":
        arguments = ["run", "Inspect", "--repo", str(tmp_path)]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        arguments = [*prefix, "start", json.loads(created.stdout)["id"], "Inspect"]
    if optimization is not None:
        arguments += ["--append-only-optimization", optimization]
    result = runner.invoke(app, [*arguments, "--compression-policy", policy])
    if valid:
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        saved = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db").get_task(payload["id"])
        assert saved.execution.append_only_optimization == "layered_v1"
        assert saved.execution.compression_policy == "harness_v1"
    else:
        assert result.exit_code != 0
        assert not provider.requests


def test_layered_harness_session_new_default_keeps_explicit_tasks(tmp_path):
    from patchloop.domain import Task, TaskExecutionConfig
    from patchloop.session import SessionService

    store = SQLiteStore(tmp_path / "state.db")
    service = SessionService(store)
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "Inspect")
    assert task.execution == TaskExecutionConfig.for_new_task()
    session2 = service.create(str(tmp_path))
    explicit = Task(goal="Old", repository=str(tmp_path))
    saved = service.start_task(session2.id, explicit)
    assert saved.execution == explicit.execution
    assert saved.execution.append_only_optimization == "harness_v1"


def test_layered_harness_evaluation_configuration_selects_layered_tools(tmp_path):
    from patchloop.domain import TaskExecutionConfig
    from patchloop.evaluation.coding import CodingBenchmarkRunner, _coding_tools

    # Inspect construction only: this acceptance does not execute a benchmark.
    runner = CodingBenchmarkRunner(tmp_path, tmp_path / "runs", lambda: None, lambda: None)
    assert runner.execution == TaskExecutionConfig.for_new_task(
        tool_recovery_policy="legacy_limits_v1"
    )
    assert runner.execution.code_understanding_profile == "portable_v1"
    assert not runner.execution.python_code_intelligence
    names = {
        tool.name
        for tool in _coding_tools(layered=runner.execution.append_only_optimization == "layered_v1")
    }
    assert {"rewrite_todo_list", "update_todo_status", "write_task_note"} <= names
    assert "update_plan" not in names
    legacy = TaskExecutionConfig(append_only_optimization="harness_v1")
    explicit = CodingBenchmarkRunner(
        tmp_path, tmp_path / "runs", lambda: None, lambda: None, execution=legacy
    )
    assert explicit.execution == legacy


@pytest.mark.parametrize("entry", ["run", "session"])
def test_cli_persists_opt_in_harness_soft_tiers(tmp_path, monkeypatch, entry):
    monkeypatch.setattr(
        "patchloop.cli._provider_from_env", lambda: FakeProvider([ModelResponse(content="done")])
    )
    runner = CliRunner()
    if entry == "run":
        arguments = ["run", "Inspect", "--repo", str(tmp_path)]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        assert created.exit_code == 0, created.output
        arguments = [*prefix, "start", json.loads(created.stdout)["id"], "Inspect"]
    result = runner.invoke(app, [*arguments, "--harness-summary-mid-units", "1024"])
    assert result.exit_code == 0, result.output
    task_id = json.loads(result.stdout)["id"]
    saved = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db").get_task(task_id)
    assert saved.execution.append_only_optimization == "layered_v1"
    assert saved.execution.compression_policy == "harness_v1"
    assert saved.execution.harness_summary_mid_units == 1024


@pytest.mark.parametrize("entry", ["run", "session"])
@pytest.mark.parametrize(
    ("layout", "optimization"),
    [("legacy", "balanced_v1"), ("append_only", "unknown_v1")],
)
def test_cli_rejects_invalid_append_only_optimization_before_loading_provider(
    tmp_path, monkeypatch, entry, layout, optimization
):
    provider_loaded = False

    def provider():
        nonlocal provider_loaded
        provider_loaded = True
        return FakeProvider([ModelResponse(content="done")])

    monkeypatch.setattr("patchloop.cli._provider_from_env", provider)
    runner = CliRunner()
    if entry == "run":
        arguments = ["run", "Inspect the repository", "--repo", str(tmp_path)]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        assert created.exit_code == 0, created.output
        session_id = json.loads(created.stdout)["id"]
        arguments = [*prefix, "start", session_id, "Inspect the repository"]
    arguments.extend(
        [
            "--prompt-cache-layout",
            layout,
            "--append-only-optimization",
            optimization,
        ]
    )

    result = runner.invoke(app, arguments)

    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["error_category"] == "usage_error"
    assert provider_loaded is False


def test_pps_gate_cli_writes_unverified_report_and_cannot_enable_simulated_rollout(tmp_path):
    from tests.unit.test_prefix_acceptance import _evidence

    _, local, _ = _evidence()
    report_path = tmp_path / "local.json"
    report_path.write_text(local.model_dump_json(), encoding="utf-8")
    output = tmp_path / "acceptance.json"
    result = CliRunner().invoke(
        app,
        [
            "validate-cache-gates",
            "--profile",
            "pps",
            "--report",
            str(report_path),
            "--output",
            str(output),
            "--allow-simulated",
            "--enable-append-only",
        ],
    )
    assert result.exit_code == 1
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["schema_version"] == "pps.v1"
    assert saved["rollout"]["enabled"] is False
    assert any(c["status"] == "unverified" for c in saved["checks"])


def test_aop_gate_cli_writes_bounded_readiness_report(tmp_path):
    from patchloop.cli import _git_revision
    from tests.unit.test_prefix_acceptance import _aop_evidence_report

    report, _ = _aop_evidence_report()
    repository = Path(__file__).parents[2]
    report = report.model_copy(
        update={
            "revision": _git_revision(repository),
            "source_fingerprint": aop_source_fingerprint(repository),
        }
    )
    report_path = tmp_path / "overhead.json"
    report_path.write_text(report.model_dump_json(), encoding="utf-8")
    output = tmp_path / "readiness.json"

    result = CliRunner().invoke(
        app,
        [
            "validate-cache-gates",
            "--profile",
            "aop",
            "--report",
            str(report_path),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["schema_version"] == "aop.v1"
    assert saved["ready_for_bounded_validation"] is True
    assert saved["evidence_files"][0]["path"] == "overhead.json"
    assert len(saved["evidence_files"][0]["sha256"]) == 64


def test_paused_compression_report_does_not_write_artifacts_after_lease_release(
    tmp_path, monkeypatch
):
    from tests.integration.test_prompt_prefix_recovery import _CompressingProvider, _Observe

    class InvalidSummaryProvider(_CompressingProvider):
        def complete(self, messages, tools):
            response = super().complete(messages, tools)
            if "PATCHLOOP_EPOCH_COMPRESSION_V1" in messages[-1].content:
                return response.model_copy(
                    update={
                        "content": (
                            '{"constraints":[],"paths":{"completed":[],"remaining":[]},'
                            '"decisions":[],"failures":[],"tests":[],"unfinished":[],'
                            '"next_step":"continue"}'
                        )
                    }
                )
            return response

    provider = InvalidSummaryProvider()
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)
    monkeypatch.setattr("patchloop.cli._all_tools", lambda **kwargs: [_Observe([], long=True)])
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "Read observations.",
            "--append-only-optimization",
            "harness_v1",
            "--repo",
            str(tmp_path),
            "--prompt-cache-layout",
            "append_only",
            "--max-context-tokens",
            "4500",
            "--max-tool-output-chars",
            "3000",
            "--max-steps",
            "20",
        ],
    )
    assert result.exit_code == 11, result.output
    task = json.loads(result.stdout)
    assert task["runtime_condition"] == "paused"
    assert "invalid_summary" in task["report"]["summary"]
    assert "compression summary field paths must be a list of strings" in task["report"]["summary"]
    trace_path = next((tmp_path / ".patchloop" / "traces").glob("*.jsonl"))
    events = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    failure = next(event for event in events if event["type"] == "cache.compression.failed")
    assert failure["data"]["reason_code"] == "invalid_summary"
    assert (
        failure["data"]["validation_error"]
        == "compression summary field paths must be a list of strings"
    )
    resumed = runner.invoke(app, ["resume", task["id"], "--repo", str(tmp_path)])
    assert resumed.exit_code == 11, resumed.output
    assert json.loads(resumed.stdout)["runtime_condition"] == "paused"
