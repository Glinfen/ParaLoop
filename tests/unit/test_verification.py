import json
import sys

import pytest

from patchloop.domain import TaskReport, ToolCall, ToolResult, ValidationRecord
from patchloop.evaluation.public_checks import PublicCheckEntry, PublicChecks, run_public_checks
from patchloop.sandbox import (
    DockerSandbox,
    DockerSandboxConfig,
    LocalProcessSandbox,
    SandboxError,
    SandboxInterruptedError,
    SandboxResult,
    SandboxTimeoutError,
)
from patchloop.tools import (
    PermissionLevel,
    RunCommandTool,
    RunTestsTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
)
from patchloop.verification import brief, verification_summary


class FakeSandbox:
    name = "fake"

    def __init__(self, results=None):
        self.results = iter(results or [SandboxResult(exit_code=0, output="", backend="fake")])
        self.commands = []

    def execute(self, command, repository, **kwargs):
        self.commands.append(command)
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result


def gateway_at(path, sandbox):
    return ToolGateway(
        ToolContext(path, sandbox),
        [RunTestsTool(), RunCommandTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.EXECUTE}), require_plan_for_mutations=False),
    )


def test_legacy_and_future_records_remain_unknown():
    from patchloop.context.models import VerificationProjectionV1
    from patchloop.context.presentation import VerificationEvidenceV1

    assert "freshness" not in VerificationProjectionV1().model_dump()
    legacy_evidence = VerificationEvidenceV1(call_id="old", workspace_ref="repo", history_ref="ref")
    assert "command_kind" not in legacy_evidence.model_dump()
    old = ToolResult(call_id="old", tool_name="run_tests", success=True)
    assert "validation" not in old.model_dump()
    assert "verification_summary" not in TaskReport(summary="old").model_dump()
    old.validation = ValidationRecord(tool_name="run_tests", passed=True)
    future = old.model_copy(deep=True)
    future.validation.schema_version = 99
    future.validation.command_kind = "test"
    future.validation.command_outcome = "future_success"
    future.validation.reason_code = "future_reason"
    for result in (old, future):
        restored = ToolResult.model_validate_json(result.model_dump_json())
        summary = verification_summary([restored])
        assert summary["status"] == "not_run"
        assert summary["observations"][0]["command_outcome"] == "unknown"


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        (None, "test"),
        (["py.test.exe", "-q"], "test"),
        (["pytest", "--version"], "probe"),
        (["pytest", "--help"], "probe"),
        (["pytest", "--co"], "collection"),
        (["pytest", "--collect-only"], "collection"),
        (["python", "-m", "unittest"], "test"),
    ],
)
def test_validated_command_modes_and_default(tmp_path, command, kind):
    sandbox = FakeSandbox()
    gateway = gateway_at(tmp_path, sandbox)
    result = gateway.execute(
        "task",
        ToolCall(name="run_tests", arguments=({} if command is None else {"command": command})),
    )
    fact = result.validation
    assert fact.command_kind == kind
    assert fact.command_outcome == "succeeded"
    assert fact.requested_command == (command or ["python", "-m", "pytest", "-q"])
    assert fact.effective_command == sandbox.commands[0]
    assert fact.effective_command[0] == sys.executable
    assert not any("junit" in arg for arg in sandbox.commands[0])
    assert len(json.dumps(brief(fact))) < 1024
    assert fact.details == ""


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (0, "command_succeeded"),
        (1, "nonzero_exit"),
        (2, "interrupted_or_collection_error"),
        (3, "runner_error"),
        (4, "usage_error"),
        (5, "no_tests"),
        (77, "nonzero_exit"),
    ],
)
def test_pytest_exit_reasons(tmp_path, code, reason):
    gateway = gateway_at(
        tmp_path,
        FakeSandbox([SandboxResult(exit_code=code, output="irrelevant output", backend="fake")]),
    )
    result = gateway.execute("task", ToolCall(name="run_tests"))
    assert result.validation.reason_code == reason
    assert result.validation.termination == "exited"
    assert result.validation.passed == (code == 0)


@pytest.mark.parametrize(
    ("result", "termination"),
    [
        (SandboxTimeoutError("timeout"), "timeout"),
        (SandboxInterruptedError("cancel"), "cancelled"),
        (SandboxError("not enough memory"), "backend_error"),
        (SandboxResult(exit_code=0, output="", backend="fake", oom_killed=True), "oom"),
    ],
)
def test_termination_precedes_exit_code_and_never_guesses_from_text(tmp_path, result, termination):
    gateway = gateway_at(tmp_path, FakeSandbox([result]))
    gateway.context.tool_output_policy = "bounded_evidence_v2"
    observed = gateway.execute("task", ToolCall(name="run_tests"))
    assert observed.validation.termination == termination
    assert observed.validation.command_outcome == "failed"
    assert not observed.validation.passed
    if termination == "oom":
        assert json.loads(observed.output)["termination"] == "oom"
    if isinstance(result, Exception):
        assert observed.validation.exit_code is None


def test_diagnostics_and_rejection_do_not_inherit_test_facts(tmp_path):
    sandbox = FakeSandbox([SandboxResult(exit_code=0, output="", backend="fake")] * 2)
    gateway = gateway_at(tmp_path, sandbox)
    test = gateway.execute("task", ToolCall(name="run_tests"))
    diagnostic = gateway.execute(
        "task",
        ToolCall(
            name="run_command",
            arguments={
                "command": ["git", "status"],
            },
        ),
    )
    assert diagnostic.validation.command_kind == "diagnostic"
    assert verification_summary([test, diagnostic])["status"] == "observed"
    assert verification_summary([diagnostic])["status"] == "not_run"
    rejected = gateway.execute(
        "task",
        ToolCall(
            name="run_tests",
            arguments={
                "command": ["python", "-c", "print(1)"],
            },
        ),
    )
    assert rejected.validation.termination == "not_started"
    assert rejected.validation.effective_command is None
    assert rejected.validation.exit_code is None
    assert len(sandbox.commands) == 2


def test_scope_failure_and_reverted_write_remain_visible(tmp_path):
    gateway = gateway_at(
        tmp_path,
        FakeSandbox(
            [
                SandboxResult(exit_code=1, output="", backend="fake"),
                SandboxResult(exit_code=0, output="", backend="fake"),
            ]
        ),
    )
    failed = gateway.execute(
        "task",
        ToolCall(
            name="run_tests",
            arguments={
                "command": ["pytest", "test_a.py"],
            },
        ),
    )
    gateway.context.requires_replan = False
    passed = gateway.execute(
        "task",
        ToolCall(
            name="run_tests",
            arguments={
                "command": ["pytest", "test_b.py"],
            },
        ),
    )
    results = [failed, passed]
    summary = verification_summary(results)
    assert [entry["command_outcome"] for entry in summary["observations"]] == [
        "failed",
        "succeeded",
    ]
    assert "all_passed" not in summary
    for index in range(2):
        results.append(ToolResult(call_id=f"write{index}", tool_name="apply_patch", success=True))
    assert verification_summary(results)["freshness"] == "needs_recheck"
    assert (
        verification_summary(results, restored_call_ids={failed.call_id})["freshness"]
        == "needs_recheck"
    )
    assert (
        verification_summary([passed], restored_call_ids={passed.call_id})["freshness"] == "unknown"
    )


@pytest.mark.parametrize(
    ("body", "args", "code", "kind"),
    [
        ("def test_ok(): assert True", [], 0, "test"),
        ("def test_fail(): assert False", [], 1, "test"),
        ("raise RuntimeError('collection')", [], 2, "test"),
        ("VALUE = 1", [], 5, "test"),
        ("import pytest\n@pytest.mark.skip\ndef test_skip(): assert False", [], 0, "test"),
        ("def test_ok(): assert True", ["--co"], 0, "collection"),
        ("def test_ok(): assert True", ["--version"], 0, "probe"),
    ],
)
def test_local_pytest_reports_only_command_facts(tmp_path, body, args, code, kind):
    (tmp_path / "test_sample.py").write_text(body + "\n", encoding="utf-8")
    gateway = gateway_at(tmp_path, LocalProcessSandbox())
    result = gateway.execute(
        "task",
        ToolCall(
            name="run_tests",
            arguments={
                "command": ["pytest", "-q", "test_sample.py", *args],
            },
        ),
    )
    assert result.validation.exit_code == code
    assert result.validation.command_kind == kind
    assert brief(result.validation)["assertion_status"] == "not_assessed"


def test_docker_metadata_does_not_claim_host_python_or_immutable_tag(tmp_path, monkeypatch):
    sandbox = DockerSandbox(DockerSandboxConfig(image="example:latest"))
    monkeypatch.setattr(
        sandbox,
        "execute",
        lambda *args, **kwargs: SandboxResult(
            exit_code=0,
            output="x" * 6000,
            backend="docker",
            output_truncated=True,
        ),
    )
    fact = gateway_at(tmp_path, sandbox).execute("task", ToolCall(name="run_tests")).validation
    assert fact.environment_ref["backend"] == "docker"
    assert fact.environment_ref["image_reference"] == "example:latest"
    assert "image_id" not in fact.environment_ref
    assert fact.output_truncated
    assert len(fact.details) == 5000


def entry_data():
    return dict(
        instance_id="example__repo-1",
        repo="example/repo",
        base_commit="a" * 40,
        source_paths=["README.md"],
        collection={"argv": ["pytest", "--co"], "timeout_seconds": 30},
        smoke={"argv": ["pytest", "-q"], "timeout_seconds": 30},
    )


@pytest.mark.parametrize(
    "change",
    [
        {"unexpected": True},
        {"collection": None, "smoke": None},
        {"source_paths": ["../README.md"]},
        {"collection": {"argv": ["pytest"], "timeout_seconds": 30}},
        {"smoke": {"argv": ["python", "-c", "print(1)"], "timeout_seconds": 30}},
        {"smoke": {"argv": ["pytest"], "timeout_seconds": 301}},
    ],
)
def test_public_config_rejects_invalid_commands_and_sources(change):
    with pytest.raises(ValueError):
        PublicCheckEntry.model_validate({**entry_data(), **change})


def test_public_config_rejects_duplicate_and_mismatched_identity():
    with pytest.raises(ValueError, match="duplicate"):
        PublicChecks(schema_version=1, entries=[entry_data(), entry_data()])
    config = PublicChecks(schema_version=1, entries=[entry_data()])
    with pytest.raises(ValueError, match="mismatch"):
        config.bind([])


@pytest.mark.parametrize(
    ("codes", "status", "blocked"),
    [
        ([0, 0, 0], "declared_checks_succeeded", False),
        ([0, 0, 1], "baseline_check_failed", False),
        ([0, 2], "collection_failed", True),
        ([0, 5], "collection_failed", True),
        ([0, 0, SandboxTimeoutError()], "check_failed", True),
        ([SandboxError("cannot start")], "check_failed", True),
    ],
)
def test_public_checks_gate_execution_not_baseline_correctness(
    tmp_path, monkeypatch, codes, status, blocked
):
    monkeypatch.setattr("patchloop.evaluation.public_checks.public_sources", lambda *args: [])
    sandbox = FakeSandbox(
        [
            code
            if isinstance(code, Exception)
            else SandboxResult(exit_code=code, output="", backend="fake")
            for code in codes
        ]
    )
    report = run_public_checks(PublicCheckEntry(**entry_data()), tmp_path, sandbox)
    assert report["public_checks"] == status
    assert report["blocked"] == blocked
    assert len(report["checks"]) == len(codes)


def test_no_public_config_only_probes(tmp_path):
    sandbox = FakeSandbox()
    report = run_public_checks(None, tmp_path, sandbox)
    assert report["public_checks"] == "not_configured"
    assert not report["blocked"]
    assert len(sandbox.commands) == 1


def test_known_workspace_observation_invalidates_and_unknown_environment_does_not_merge(tmp_path):
    gateway = gateway_at(tmp_path, FakeSandbox())
    result = gateway.execute("task", ToolCall(name="run_tests"))
    previous = result.validation.environment_ref["workspace_observation"]
    assert (
        verification_summary([result], current_workspace=previous)["freshness"]
        == "no_observed_changes"
    )
    changed = {**previous, "known_changes_digest": "external-change-observed-by-ledger"}
    assert verification_summary([result], current_workspace=changed)["freshness"] == "needs_recheck"
    result.validation.environment_ref = None
    newer = result.model_copy(deep=True)
    newer.call_id = "another"
    assert len(verification_summary([result, newer])["observations"]) == 2


def test_public_source_reads_exported_base_not_working_copy(tmp_path):
    import subprocess

    from patchloop.evaluation.public_checks import public_sources

    for args in (
        ["init"],
        ["config", "user.name", "test"],
        ["config", "user.email", "test@example.invalid"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "README.md").write_text("pytest -q\n")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "test:公开来源"], cwd=tmp_path, check=True, capture_output=True
    )
    entry = PublicCheckEntry(**entry_data())
    before = public_sources(entry, tmp_path)
    (tmp_path / "README.md").write_text("changed later\n")
    assert public_sources(entry, tmp_path) == before
    assert before[0]["declared_base_commit"] == entry.base_commit


def test_runner_blocks_before_model_and_records_public_configuration(tmp_path, monkeypatch):

    from benchmarks import run_swebench as runner
    from patchloop.evaluation.swebench import SuiteLock
    from patchloop.providers.contracts import ProviderPricing, ProviderProtocol
    from tests.e2e.test_provider_session import _binding

    lock = SuiteLock.model_validate_json(runner.LOCK_PATH.read_text())
    instance = lock.selected("smoke")[0]
    data = entry_data()
    data.update(
        instance_id=instance.instance_id, repo=instance.repo, base_commit=instance.base_commit
    )
    config = PublicChecks(schema_version=1, entries=[data])
    config_path = tmp_path / "checks.json"
    config_path.write_text(config.model_dump_json())
    root = tmp_path / "work"
    root.mkdir()
    (root / "environment-readiness.json").write_text(
        json.dumps(
            {
                "passed": True,
                "source_sha256": "source",
                "grading_proxy": None,
                "public_checks": config.archive(),
            }
        )
    )
    (root / "images.lock.json").write_text("{}")
    monkeypatch.setattr(runner, "ROOT", tmp_path / "framework")
    monkeypatch.setattr(runner, "source_digest", lambda: "source")
    monkeypatch.setattr(runner, "check_host", lambda *args, **kwargs: {"passed": True})
    monkeypatch.setattr(
        runner, "load_rows", lambda *args: {i.instance_id: {} for i in lock.instances}
    )
    monkeypatch.setattr(runner, "public_problem", lambda *args: "Public issue")
    harness = tmp_path / "harness-venv" / "bin" / "python"
    monkeypatch.setattr(
        runner,
        "command",
        lambda argv, **kwargs: (
            runner.HARNESS_REVISION
            if argv[0] == "git"
            else str(tmp_path / "SWE-bench" / "swebench" / "__init__.py")
        ),
    )
    binding = _binding(ProviderProtocol.CHAT_COMPLETIONS).model_copy(
        update={
            "pricing": ProviderPricing(
                version="fixture", input_per_million=1, output_per_million=1
            ),
        }
    )
    monkeypatch.setattr(runner.ProfileResolver, "resolve", lambda *args: binding)

    def prepare(root, instance, workspace, image=None):
        workspace.mkdir(parents=True)
        return "digest", "sha256:" + "a" * 64

    monkeypatch.setattr(runner, "prepare_workspace", prepare)
    monkeypatch.setattr("patchloop.evaluation.public_checks.public_sources", lambda *args: [])
    monkeypatch.setattr(
        runner,
        "sandbox_for",
        lambda image: FakeSandbox(
            [
                SandboxResult(exit_code=0, output="pytest", backend="docker"),
                SandboxTimeoutError(),
            ]
        ),
    )
    calls = []
    monkeypatch.setattr(runner, "run_agent", lambda *args: calls.append(args))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_swebench.py",
            "run",
            "--execute-real",
            "--work-root",
            str(root),
            "--public-checks",
            str(config_path),
            "--harness-python",
            str(harness),
            "--provider",
            "fixture",
            "--model",
            "fixture",
            "--task-cost-usd",
            "1",
            "--batch-cost-usd",
            "2",
        ],
    )
    runner.main()
    assert calls == []
    run_dir = next((root / "runs").iterdir())
    configuration = json.loads((run_dir / "configuration.json").read_text())
    assert configuration["public_checks"] == config.archive()
    assert configuration["public_environments"][instance.instance_id]["agent_image_id"].startswith(
        "sha256:"
    )
    results = json.loads((run_dir / "results.json").read_text())["results"]
    assert results[0]["public_checks"]["blocked"]
    assert not any(secret in json.dumps(configuration) for secret in ("test_patch", "FAIL_TO_PASS"))


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["python", "-bb", "-m", "pytest", "tests/test_target.py", "-q"], "test"),
        (["python", "-m", "unittest", "-h"], "probe"),
        (["pytest", "--collect-only"], "collection"),
        (["python", "repro_case.py"], "diagnostic"),
        (["python", "-c", "print('passed')", "-m", "pytest"], "diagnostic"),
        (["python", "-Icprint(1)", "-m", "pytest"], "diagnostic"),
        (["python", "--", "-m", "pytest"], "diagnostic"),
        (["python", "repro.py", "-m", "pytest"], "diagnostic"),
        (["python3.12", "-W", "error", "-Xdev", "-m", "pytest"], "test"),
        (["npm", "test"], "diagnostic"),
    ],
)
def test_general_command_classification_is_conservative(argv, expected):
    from patchloop.verification import command_kind

    assert command_kind("run_command", argv) == expected
