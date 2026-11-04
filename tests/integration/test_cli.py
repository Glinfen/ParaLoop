import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchloop.cli import app
from patchloop.domain import PromptCacheLayout, Task, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.execution.models import ApprovalStatus
from patchloop.memory import (
    MemoryKind,
    MemoryRecord,
    MemorySource,
    MemorySourceKind,
)
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.providers import FakeProvider, ModelMessage, ModelResponse, ModelUsage

runner = CliRunner()


def test_cli_creates_and_reads_task(tmp_path: Path) -> None:
    created = runner.invoke(app, ["task", "create", "Fix the bug", "--repo", str(tmp_path)])

    assert created.exit_code == 0, created.output
    task_id = json.loads(created.output)["id"]

    shown = runner.invoke(app, ["task", "show", task_id, "--repo", str(tmp_path)])

    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["goal"] == "Fix the bug"
    assert (tmp_path / ".patchloop" / "patchloop.db").is_file()


def test_memory_cli_filters_records_and_explains_recall(tmp_path: Path) -> None:
    task = Task(id="memory-cli", goal="Inspect payment contract", repository=str(tmp_path))
    store = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db")
    store.save_task(task)
    source = MemorySource(
        id="memory-cli-source",
        task_id=task.id,
        kind=MemorySourceKind.TOOL_RESULT,
        evidence_hash="a" * 64,
        event_id="tool:payment-read",
        tool_call_id="payment-read",
        step_index=4,
        path="src/payment.py",
    )
    record = MemoryRecord(
        id="memory-cli-record",
        task_id=task.id,
        kind=MemoryKind.SEMANTIC,
        scope_id=task.id,
        content={"fact": "payment contract v2"},
        retrieval_text="payment contract v2",
        source_ids=[source.id],
        importance=0.9,
        confidence=0.95,
        estimated_tokens=12,
    )
    store.memory.save_batch(sources=[source], records=[record])

    result = runner.invoke(
        app,
        [
            "memory",
            task.id,
            "--repo",
            str(tmp_path),
            "--kind",
            "semantic",
            "--query",
            "payment contract",
            "--step",
            "4",
            "--status",
            "active",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["filters"] == {
        "kinds": ["semantic"],
        "statuses": ["active"],
        "step": 4,
        "limit": 20,
    }
    assert payload["results"][0]["record"]["id"] == record.id
    assert payload["results"][0]["sources"][0]["path"] == "src/payment.py"
    assert "kind=semantic" in payload["results"][0]["why_recalled"]
    assert payload["results"][0]["score"]["total"] > 0

    invalid = runner.invoke(
        app,
        ["memory", task.id, "--repo", str(tmp_path), "--kind", "unknown"],
    )
    assert invalid.exit_code == 2
    assert "unknown" in invalid.output


def test_run_requires_environment_key(tmp_path: Path, monkeypatch: object) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)  # type: ignore[attr-defined]

    result = runner.invoke(app, ["run", "Inspect repository", "--repo", str(tmp_path)])

    assert result.exit_code == 2
    assert "DEEPSEEK_API_KEY or LLM_API_KEY is not set" in result.output


def test_code_benchmark_requires_environment_key_without_creating_run(
    tmp_path: Path, monkeypatch: object
) -> None:
    for name in ("DEEPSEEK_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)  # type: ignore[attr-defined]
    project_root = Path(__file__).parents[2]
    work_root = tmp_path / "runs"

    result = runner.invoke(
        app,
        [
            "benchmark-code",
            "--manifest",
            str(project_root / "benchmarks" / "coding_tasks.json"),
            "--root",
            str(tmp_path),
            "--work-root",
            str(work_root),
            "--output",
            str(tmp_path / "report.json"),
            "--sandbox",
            "local",
        ],
    )

    assert result.exit_code == 2
    assert "DEEPSEEK_API_KEY or LLM_API_KEY is not set" in result.output
    assert not work_root.exists()


def test_code_benchmark_rejects_unknown_task_filter(tmp_path: Path) -> None:
    project_root = Path(__file__).parents[2]

    result = runner.invoke(
        app,
        [
            "benchmark-code",
            "--manifest",
            str(project_root / "benchmarks" / "coding_tasks_hard.json"),
            "--root",
            str(tmp_path),
            "--work-root",
            str(tmp_path / "runs"),
            "--output",
            str(tmp_path / "report.json"),
            "--task",
            "missing-task",
        ],
    )

    assert result.exit_code == 2
    assert "unknown coding task ids: missing-task" in result.output


def test_memory_benchmark_runs_deterministically_without_api_key(
    tmp_path: Path, monkeypatch: object
) -> None:
    for name in ("DEEPSEEK_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)  # type: ignore[attr-defined]
    project_root = Path(__file__).parents[2]
    output = tmp_path / "memory.json"

    result = runner.invoke(
        app,
        [
            "benchmark-memory",
            "--manifest",
            str(project_root / "benchmarks" / "memory_tasks.json"),
            "--root",
            str(project_root),
            "--output",
            str(output),
            "--variant",
            "recent_only",
            "--mode",
            "deterministic",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["total_runs"] == 8
    assert payload["variant"] == "recent_only"
    assert payload["stable_outcomes_across_repeats"] is True
    assert payload["provider"] == "deterministic-context-inspection"


def test_memory_model_benchmark_requires_explicit_evaluation_credentials(
    tmp_path: Path, monkeypatch: object
) -> None:
    for name in ("DEEPSEEK_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)  # type: ignore[attr-defined]
    project_root = Path(__file__).parents[2]

    result = runner.invoke(
        app,
        [
            "benchmark-memory",
            "--manifest",
            str(project_root / "benchmarks" / "memory_tasks.json"),
            "--root",
            str(tmp_path),
            "--output",
            str(tmp_path / "memory.json"),
            "--variant",
            "task_memory_v1",
            "--mode",
            "model",
            "--task",
            "memory-poisoning-defense",
        ],
    )

    assert result.exit_code == 2
    assert "DEEPSEEK_API_KEY or LLM_API_KEY is not set" in result.output
    assert not (tmp_path / "memory.json").exists()


@pytest.mark.parametrize("scope", ["off", "scope_check_v1"])
@pytest.mark.parametrize("recovery_policy", [None, "legacy_limits_v1"])
def test_run_uses_provider_and_persists_result(
    tmp_path: Path, monkeypatch: object, scope, recovery_policy
) -> None:
    provider = FakeProvider(
        [
            ModelResponse(
                content="Repository inspected.",
                usage=ModelUsage(
                    input_tokens=10,
                    cache_hit_tokens=8,
                    cache_miss_tokens=2,
                ),
            )
        ]
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "patchloop.cli._provider_from_env",
        lambda *_: provider,
    )

    result = runner.invoke(
        app,
        [
            "run",
            "Inspect repository",
            "--repo",
            str(tmp_path),
            *(["--repair-scope-policy", scope] if scope != "off" else []),
            *(["--tool-recovery-policy", recovery_policy] if recovery_policy else []),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "completed"
    assert payload["result"] == "Repository inspected."
    assert (tmp_path / ".patchloop" / "patchloop.db").is_file()
    assert (tmp_path / ".patchloop" / "artifacts" / payload["id"] / "report.json").is_file()

    status = runner.invoke(app, ["status", payload["id"], "--repo", str(tmp_path)])
    diff = runner.invoke(app, ["diff", payload["id"], "--repo", str(tmp_path)])
    context = runner.invoke(app, ["context", payload["id"], "--repo", str(tmp_path)])
    metrics = runner.invoke(app, ["metrics", payload["id"], "--repo", str(tmp_path)])
    replay = runner.invoke(app, ["replay", payload["id"], "--repo", str(tmp_path)])

    assert status.exit_code == 0
    status_payload = json.loads(status.output)
    saved = SQLiteStore(tmp_path / ".patchloop/patchloop.db").get_task(payload["id"])
    assert saved.execution.repair_scope_policy == scope
    assert saved.execution.tool_recovery_policy == (recovery_policy or "feedback_v1")
    assert saved.report.tool_recovery_policy == saved.execution.tool_recovery_policy
    expected_prompt = "not a" if recovery_policy is None else "Replan when verification fails"
    assert expected_prompt in provider.requests[0][0][0].content
    assert status_payload["status"] == "completed"
    assert status_payload["report"]["cache_hit_rate"] == 0.8
    assert diff.exit_code == 0 and "No changes." in diff.output
    assert context.exit_code == 0
    assert "context [" in context.output
    assert metrics.exit_code == 0
    metrics_payload = json.loads(metrics.output)
    assert metrics_payload["status"] == "completed"
    assert metrics_payload["cache_hit_tokens"] == 8
    assert metrics_payload["cache_miss_tokens"] == 2
    assert replay.exit_code == 0
    replay_payload = json.loads(replay.output)
    assert replay_payload["frames"][-1]["type"] == "task.completed"
    assert replay_payload["provider_usages"][0]["cache_hit_rate"] == 0.8


def test_cli_cancels_created_task(tmp_path: Path) -> None:
    created = runner.invoke(app, ["task", "create", "Cancel me", "--repo", str(tmp_path)])
    task_id = json.loads(created.output)["id"]

    cancelled = runner.invoke(app, ["cancel", task_id, "--repo", str(tmp_path)])

    assert cancelled.exit_code == 0
    assert json.loads(cancelled.output)["status"] == "cancelled"


def test_cli_resumes_running_task(tmp_path: Path, monkeypatch: object) -> None:
    task = Task(
        goal="Resume me",
        repository=str(tmp_path),
        # The manually constructed checkpoint below predates append-only state.
        execution=TaskExecutionConfig(
            allowed_permissions=["read"], prompt_cache_layout=PromptCacheLayout.LEGACY
        ),
    )
    task.transition(TaskStatus.RUNNING)
    store = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db")
    store.save_task(task)
    store.save_checkpoint(
        RuntimeCheckpoint(
            task_id=task.id,
            next_step_index=0,
            messages=[
                ModelMessage(role="system", content="system"),
                ModelMessage(role="user", content=task.goal),
            ],
        )
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "patchloop.cli._provider_from_env",
        lambda *_: FakeProvider([ModelResponse(content="Resumed successfully.")]),
    )

    result = runner.invoke(app, ["resume", task.id, "--repo", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "completed"
    assert store.get_task(task.id).status is TaskStatus.COMPLETED


def test_legacy_run_requires_persisted_approval_before_non_interactive_write(
    tmp_path: Path, monkeypatch: object
) -> None:
    target = tmp_path / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="plan-legacy",
                        name="update_plan",
                        arguments={
                            "items": [{"description": "Update README", "status": "running"}]
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="write-legacy",
                        name="replace_text",
                        arguments={
                            "path": "README.md",
                            "old_text": "Before",
                            "new_text": "After",
                        },
                    )
                ]
            ),
            ModelResponse(content="Updated after explicit approval."),
        ]
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "patchloop.cli._provider_from_env",
        lambda *_: provider,
    )

    started = runner.invoke(
        app,
        [
            "run",
            "Update README",
            "--repo",
            str(tmp_path),
            "--allow-write",
            "--sandbox",
            "local",
            "--non-interactive",
        ],
    )

    assert started.exit_code == 10, started.output
    waiting = json.loads(started.output)
    assert waiting["status"] == "waiting_for_approval"
    assert waiting["pending_approvals"][0]["id"]
    assert target.read_text(encoding="utf-8") == "# Before\n"

    status = runner.invoke(
        app,
        ["status", waiting["task_id"], "--repo", str(tmp_path)],
    )
    status_payload = json.loads(status.output)
    assert status.exit_code == 0, status.output
    assert status_payload["session_id"] == waiting["session_id"]
    assert status_payload["status"] == "waiting_for_approval"
    assert status_payload["pending_approvals"][0]["id"]

    approval_id = waiting["pending_approvals"][0]["id"]
    decided = runner.invoke(
        app,
        [
            "approval",
            "--repo",
            str(tmp_path),
            "decide",
            approval_id,
            "--approve",
            "--source",
            "ci",
        ],
    )
    resumed = runner.invoke(
        app,
        ["resume", waiting["task_id"], "--repo", str(tmp_path)],
    )

    assert decided.exit_code == 0, decided.output
    assert resumed.exit_code == 0, resumed.output
    assert json.loads(resumed.output)["status"] == "completed"
    assert target.read_text(encoding="utf-8") == "# After\n"
    store = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db")
    assert store.get_approval(approval_id).status is ApprovalStatus.CONSUMED


def test_cli_indexes_searches_and_benchmarks_repository(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "math_service.py").write_text(
        "def divide(left: int, right: int) -> float:\n"
        '    """Return the quotient."""\n'
        "    return left / right\n",
        encoding="utf-8",
    )
    tasks = tmp_path / "retrieval.json"
    tasks.write_text(
        json.dumps(
            [
                {
                    "id": "locate-division",
                    "repository": "repository",
                    "query": "division implementation",
                    "expected_paths": ["math_service.py"],
                    "k": 1,
                }
            ]
        ),
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"

    indexed = runner.invoke(app, ["index", "--repo", str(repository)])
    searched = runner.invoke(
        app,
        ["search", "division implementation", "--repo", str(repository), "--limit", "1"],
    )
    benchmarked = runner.invoke(
        app,
        [
            "benchmark-search",
            "--tasks",
            str(tasks),
            "--root",
            str(tmp_path),
            "--output",
            str(report_path),
        ],
    )

    assert indexed.exit_code == 0, indexed.output
    assert json.loads(indexed.output)["symbols"] == 2
    assert (repository / ".patchloop" / "repository-index.json").is_file()
    assert searched.exit_code == 0, searched.output
    assert json.loads(searched.output)["results"][0]["path"] == "math_service.py"
    assert benchmarked.exit_code == 0, benchmarked.output
    assert json.loads(benchmarked.output)["hybrid_recall_at_k"] == 1.0
    assert report_path.is_file()


def test_run_freezes_wide_configuration_and_explicit_cumulative_limit(tmp_path, monkeypatch):
    provider = FakeProvider(
        [
            ModelResponse(
                content="Done",
                usage=ModelUsage(
                    input_tokens=10,
                    output_tokens=2,
                    input_tokens_reported=True,
                    output_tokens_reported=True,
                ),
            )
        ]
    )
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda *_: provider)
    result = runner.invoke(
        app,
        [
            "run",
            "Inspect repository",
            "--repo",
            str(tmp_path),
            "--harness-summary-profile",
            "wide_64k",
            "--max-input-tokens",
            "none",
            "--max-output-tokens",
            "90000",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    task = SQLiteStore(tmp_path / ".patchloop/patchloop.db").get_task(payload["id"])
    assert task.budget.max_context_tokens == 128000
    assert task.budget.max_input_tokens is None and task.budget.max_output_tokens == 90000
    assert task.execution.harness_summary_tiers_units["high"] == 64000
    status = runner.invoke(app, ["status", task.id, "--repo", str(tmp_path)])
    capacity = json.loads(status.output)["context_budget"]
    assert capacity["cumulative"]["input"] == {"enabled": False, "limit": None}
    assert capacity["command_execution_policy"] == "restricted_v1"


@pytest.mark.parametrize("policy", ["legacy_limits_v1", "feedback_v1"])
def test_tools_preview_selects_recovery_description(tmp_path, policy):
    result = runner.invoke(
        app, ["tools", "--repo", str(tmp_path), "--tool-recovery-policy", policy]
    )
    assert result.exit_code == 0, result.output
    plan = next(item for item in json.loads(result.output) if item["name"] == "update_plan")
    assert ("optional" in plan["description"]) == (policy == "feedback_v1")


def test_cli_rejects_unknown_recovery_policy(tmp_path):
    result = runner.invoke(
        app, ["tools", "--repo", str(tmp_path), "--tool-recovery-policy", "unknown"]
    )
    assert result.exit_code != 0


def test_run_freezes_explicit_capability_flags(tmp_path, monkeypatch):
    provider = FakeProvider([ModelResponse(content="Done")])
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda *_: provider)
    result = runner.invoke(
        app,
        [
            "run",
            "Inspect",
            "--repo",
            str(tmp_path),
            "--post-edit-diagnostics",
            "python_compile_v1",
            "--command-output-presentation",
            "head_tail_v1",
            "--environment-observation",
            "workspace_v1",
            "--tool-scheduling-policy",
            "read_parallel_v1",
        ],
    )
    assert result.exit_code == 0, result.output
    saved = SQLiteStore(tmp_path / ".patchloop/patchloop.db").get_task(
        json.loads(result.output)["id"]
    )
    assert len(saved.execution.enabled_capabilities) == 4
    assert saved.report.capabilities == saved.execution.enabled_capabilities


def test_tools_preview_only_exposes_workdir_when_enabled(tmp_path):
    original = runner.invoke(app, ["tools", "--repo", str(tmp_path)])
    enabled = runner.invoke(
        app,
        [
            "tools",
            "--repo",
            str(tmp_path),
            "--command-execution-policy",
            "sandboxed_argv_v1",
            "--command-workdir-policy",
            "repository_relative_v1",
        ],
    )
    assert original.exit_code == enabled.exit_code == 0
    for result, expected in [(original, False), (enabled, True)]:
        tool = next(x for x in json.loads(result.output) if x["name"] == "run_command")
        assert ("workdir" in tool["parameters"]["properties"]) is expected


def test_recovery_flags_archive_and_expose_restore_file(tmp_path, monkeypatch):
    provider = FakeProvider([ModelResponse(content="Done")])
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda *_: provider)
    flags = [
        "--tool-contract-version",
        "recovery_v1",
        "--output-recovery-policy",
        "history_hint_v1",
        "--edit-recovery-policy",
        "last_edit_v1",
        "--repair-feedback-policy",
        "repeat_check_v1",
    ]
    result = runner.invoke(app, ["run", "Inspect", "--repo", str(tmp_path), *flags])
    assert result.exit_code == 0, result.output
    saved = SQLiteStore(tmp_path / ".patchloop/patchloop.db").get_task(
        json.loads(result.output)["id"]
    )
    assert saved.execution.enabled_capabilities == {
        "output_recovery_policy": "history_hint_v1",
        "edit_recovery_policy": "last_edit_v1",
        "repair_feedback_policy": "repeat_check_v1",
    }
    assert saved.report.capabilities == saved.execution.enabled_capabilities
    assert "restore_file" in {spec.name for spec in provider.requests[0][1]}
