"""Harbor adapter boundaries without network, Docker or model calls."""

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchloop.domain import TaskExecutionConfig
from patchloop.persistence import SQLiteStore
from patchloop.sandbox import (
    GeneralCommandSandbox,
    LocalProcessSandbox,
    SandboxError,
    SandboxResult,
    create_command_sandbox,
)
from tests.unit.test_benchmark_approval import agent_case, modules  # noqa: F401


@pytest.fixture
def harbor(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "benchmarks"))
    return importlib.import_module("harbor_worker")


def manifest(tmp_path, repo):
    path = tmp_path / "harbor.json"
    path.write_text(
        json.dumps(
            {
                "runner": "harbor",
                "hostname": "fixture",
                "execution": {
                    "image": "sha256:" + "a" * 64,
                    "repository": str(repo),
                    "trial_id": "1",
                },
            }
        )
    )
    return path


def attest(monkeypatch, harbor):
    original = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda p: str(p) in {"/.dockerenv", "\\.dockerenv"} or original(p)
    )
    monkeypatch.setattr(
        harbor.os, "uname", lambda: SimpleNamespace(nodename="fixture"), raising=False
    )


def test_ordinary_local_execution_cannot_acquire_managed_authority():
    assert not isinstance(LocalProcessSandbox(), GeneralCommandSandbox)
    config = TaskExecutionConfig.for_new_task(sandbox_backend="managed")
    with pytest.raises(ValueError, match="unsupported sandbox backend"):
        create_command_sandbox(config)


def test_managed_backend_cannot_claim_unenforced_workspace_quota():
    with pytest.raises(ValueError, match="workspace limits require the Docker sandbox"):
        TaskExecutionConfig.for_new_task(sandbox_backend="managed", sandbox_workspace_limit_mb=1024)


@pytest.mark.parametrize("url", ["http://example.com:16443/v1", "https://172.17.0.1:16443/v1"])
def test_recorder_relay_rejects_unexpected_destination(harbor, url):
    with (
        pytest.raises(ValueError, match="unexpected Harbor recorder endpoint"),
        harbor.loopback_transport(url),
    ):
        pytest.fail("invalid destination accepted")


def test_harbor_requires_outer_container_and_matching_manifest(harbor, tmp_path, monkeypatch):
    path = manifest(tmp_path, tmp_path)
    monkeypatch.setattr(Path, "is_file", lambda _: False)
    with pytest.raises(SandboxError, match="attestation"):
        harbor.HarborProcessSandbox(path)


def test_harbor_identity_workdir_and_task_environment(harbor, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sub").mkdir()
    attest(monkeypatch, harbor)
    path = manifest(tmp_path, repo)
    sandbox = harbor.HarborProcessSandbox(path)
    assert isinstance(sandbox, GeneralCommandSandbox)
    assert sandbox.effective_cwd(repo, "sub") == str(repo / "sub")
    for key, value in {
        "HOME": "/root",
        "GOPATH": "/root/go",
        "OPENAI_API_KEY": "fixture",
        "PYTHONPATH": "worker-only",
    }.items():
        monkeypatch.setenv(key, value)
    env = sandbox._environment()
    assert env["HOME"] == "/root" and env["GOPATH"] == "/root/go"
    assert "OPENAI_API_KEY" not in env and "PYTHONPATH" not in env
    with pytest.raises(SandboxError, match="repository identity"):
        sandbox.prepare_general_execution(tmp_path)
    path.write_text("{}")
    with pytest.raises(SandboxError, match="manifest changed"):
        sandbox.prepare_general_execution(repo)


def test_managed_runtime_uses_exact_approval_and_external_state(
    request, harbor, tmp_path, monkeypatch
):
    c = request.getfixturevalue("agent_case")
    attest(monkeypatch, harbor)
    sandbox = harbor.HarborProcessSandbox(manifest(tmp_path, c.repo))
    commands = []

    def execute(command, repository, **kwargs):
        commands.append(command)
        return SandboxResult(exit_code=0, output="verified", backend="managed")

    monkeypatch.setattr(sandbox, "execute", execute)
    config = TaskExecutionConfig.model_validate(
        {
            **c.execution.model_dump(mode="json"),
            "sandbox_backend": "managed",
            "command_workdir_policy": "repository_relative_v1",
        }
    )
    state = tmp_path / "logs"
    task, _ = c.run(
        [c.plan, c.command, c.done],
        mode="sandboxed_benchmark_v1",
        sandbox_override=sandbox,
        state_directory=state,
        execution_override=config,
    )
    assert task.status.value == "completed"
    assert commands == [["python", "-c", "print(1)"]]
    assert not (c.repo / ".patchloop").exists()
    approvals = SQLiteStore(state / "patchloop.db").list_approvals(task.id)
    assert len(approvals) == 1 and approvals[0].status.value == "consumed"


def test_worker_uses_none_on_wire_and_shared_instructions(harbor, monkeypatch):
    from harbor_protocol import configured_protocol, request_matches_protocol

    from patchloop.providers.base import ModelMessage, ProviderRequest
    from patchloop.providers.chat import ChatCompletionsAdapter

    monkeypatch.setenv("OPENAI_MODEL", "gpt-6.1-sol")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:16443/v1")
    protocol = configured_protocol()
    binding = harbor.provider_binding(Path(__file__).parents[2], protocol)
    assert binding.pricing is None
    assert binding.transport.max_retries == 2
    assert binding.transport.retry_delay_seconds == 60
    for purpose in ("agent_step", "epoch_compression"):
        request = ProviderRequest(
            request_id="fixture",
            task_id="fixture",
            step_index=0,
            purpose=purpose,
            messages=(ModelMessage(role="user", content="fixture"),),
        )
        encoded = ChatCompletionsAdapter().encode(request, binding)
        assert request_matches_protocol(encoded.body, protocol)
        assert encoded.body["reasoning_effort"] == "none"
    execution = harbor.worker_execution(protocol)
    assert execution.project_instructions == protocol["developer_instructions"]
    assert execution.sandbox_backend == "managed"
    assert execution.code_understanding_profile == "legacy_v1"
    assert execution.python_code_intelligence
    portable = harbor.worker_execution(
        {
            **protocol,
            "patchloop_execution_overrides": {
                "code_understanding_profile": "portable_v1",
                "python_code_intelligence": False,
            },
        }
    )
    assert portable.code_understanding_profile == "portable_v1"
    assert not portable.python_code_intelligence


def test_repair_variant_enables_scope_without_readonly_exploration(harbor):
    from harbor_protocol import configured_protocol

    baseline = configured_protocol()
    variant = configured_protocol("repair-latest-256k-v1")
    old = harbor.worker_execution(baseline)
    new = harbor.worker_execution(variant)
    assert old.repair_scope_policy == "off"
    assert new.repair_scope_policy == "scope_check_v1"
    assert new.model_dump(exclude={"repair_scope_policy"}) == old.model_dump(
        exclude={"repair_scope_policy"}
    )
    assert new.python_navigation == "jedi_v1"
    assert new.exploration_policy == new.exploration_completion_policy == "legacy_v1"
    # Benchmark's existing write/execute permission setup must remain valid.
    TaskExecutionConfig.model_validate(
        {**new.model_dump(mode="json"), "allowed_permissions": ["read", "write", "execute"]}
    )
    old_budget, new_budget = harbor.worker_budget(baseline), harbor.worker_budget(variant)
    assert old_budget.max_context_tokens == 128000
    assert new_budget.max_context_tokens == 256000
    assert old_budget.model_dump(exclude={"max_context_tokens"}) == new_budget.model_dump(
        exclude={"max_context_tokens"}
    )
    assert new_budget.max_cost_usd is None
    assert new_budget.max_input_tokens is None and new_budget.max_output_tokens is None


@pytest.mark.parametrize("drift", ["workspace", "manifest"])
def test_unattended_command_approval_binds_container_not_background_cache_writes(
    request, harbor, tmp_path, monkeypatch, drift
):
    c = request.getfixturevalue("agent_case")
    runner = importlib.import_module("run_swebench")
    attest(monkeypatch, harbor)
    path = manifest(tmp_path, c.repo)
    sandbox = harbor.HarborProcessSandbox(path)
    commands = []
    monkeypatch.setattr(
        sandbox, "execute",
        lambda command, *a, **kw: commands.append(command) or SandboxResult(
            exit_code=0, output="verified", backend="managed"
        ),
    )
    decide = runner.ApprovalService.decide_current

    def mutate_after_decision(service, *args, **kwargs):
        result = decide(service, *args, **kwargs)
        if drift == "workspace":
            (c.repo / "example.py").write_text("background_cache_changed = True\n")
        else:
            path.write_text("{}")
        return result

    monkeypatch.setattr(runner.ApprovalService, "decide_current", mutate_after_decision)
    execution = TaskExecutionConfig.model_validate({
        **c.execution.model_dump(mode="json"), "sandbox_backend": "managed",
        "command_workdir_policy": "repository_relative_v1",
    })
    output = tmp_path / "state"
    task, provider = c.run(
        [c.plan, c.command, c.done], mode="sandboxed_benchmark_v1",
        sandbox_override=sandbox, state_directory=output, execution_override=execution,
    )
    approvals = SQLiteStore(output / "patchloop.db").list_approvals(task.id)
    if drift == "workspace":
        assert task.status.value == "completed", task.error
        assert len(commands) == 1 and len(provider.requests) == 3
        assert len(approvals) == 1 and approvals[0].status.value == "consumed"
    else:
        assert commands == []
        assert not any(a.status.value == "consumed" for a in approvals)
