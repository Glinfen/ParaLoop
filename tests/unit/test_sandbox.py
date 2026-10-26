import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import patchloop.sandbox as sandbox_module
from patchloop.domain import TaskExecutionConfig
from patchloop.sandbox import (
    DockerSandbox,
    DockerSandboxConfig,
    LocalProcessSandbox,
    ManagedCommandIdentity,
    ManagedCommandStatus,
    SandboxCleanupError,
    SandboxError,
    SandboxInterruptedError,
    SandboxTimeoutError,
    _inspect_docker_container,
    create_command_sandbox,
    reconcile_managed_command,
)


def test_docker_sandbox_command_is_networkless_and_resource_bounded(tmp_path: Path) -> None:
    sandbox = DockerSandbox(
        DockerSandboxConfig(
            image="patchloop-sandbox:py313",
            cpus=0.5,
            memory_mb=256,
            pids_limit=64,
        )
    )

    command = sandbox.build_command(["python", "-m", "pytest", "-q"], tmp_path)

    assert command[:3] == ["docker", "run", "--rm"]
    assert command[command.index("--network") + 1] == "none"
    assert command[command.index("--cpus") + 1] == "0.5"
    assert command[command.index("--memory") + 1] == "256m"
    assert command[command.index("--memory-swap") + 1] == "256m"
    assert command[command.index("--pids-limit") + 1] == "64"
    assert "--read-only" in command
    assert command[command.index("--cap-drop") + 1] == "ALL"
    assert command[command.index("--security-opt") + 1] == "no-new-privileges"
    assert command[command.index("--log-driver") + 1] == "none"
    assert "nodev" in command[command.index("--tmpfs") + 1]
    mount = command[command.index("--mount") + 1]
    assert f"source={tmp_path.resolve()}" in mount
    assert "target=/workspace" in mount
    assert "bind-recursive=disabled" in mount
    if sys.platform != "win32":
        assert command[command.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert command[-4:] == ["python", "-m", "pytest", "-q"]


def test_network_can_only_be_enabled_explicitly(tmp_path: Path) -> None:
    sandbox = DockerSandbox(DockerSandboxConfig(network_enabled=True))

    command = sandbox.build_command(["git", "status", "--short"], tmp_path)

    assert command[command.index("--network") + 1] == "bridge"


def test_general_execution_masks_originals_and_refuses_unsafe_layout(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for relative in (".env", "nested/.env.local", ".git/config", ".patchloop/state.db"):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("sentinel")
    sandbox = DockerSandbox(DockerSandboxConfig(user="1000:1000"))
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: "sha256:fixture")
    monkeypatch.setattr(sandbox_module.tempfile, "tempdir", str(tmp_path))
    identity = sandbox.prepare_general_execution(repo)
    assert set(identity["masks"]) == {
        (".env", False),
        ("nested/.env.local", False),
        (".git", True),
        (".patchloop", True),
    }
    arguments = sandbox._sandbox_arguments(repo)
    mounts = [arguments[i + 1] for i, arg in enumerate(arguments) if arg == "--mount"][1:]
    assert len(mounts) == 4 and all(m.endswith(",readonly") for m in mounts)
    for mount in mounts:
        source = Path(mount.split("source=", 1)[1].split(",", 1)[0])
        assert not source.is_relative_to(repo)
        assert list(source.iterdir()) == [] if source.is_dir() else source.read_bytes() == b""
    assert (repo / ".env").read_text() == "sentinel"
    with pytest.raises(SandboxError, match="non-root"):
        DockerSandbox(DockerSandboxConfig(user="0:0")).prepare_general_execution(repo)
    with pytest.raises(SandboxError, match="network"):
        DockerSandbox(
            DockerSandboxConfig(user="1000:1000", network_enabled=True)
        ).prepare_general_execution(repo)


@pytest.mark.parametrize("user", ["0:0", "00:1000", "000:1000", "1000:1000", "01000:1000"])
def test_general_execution_checks_numeric_uid_before_resolving_image(tmp_path, monkeypatch, user):
    sandbox = DockerSandbox(DockerSandboxConfig(user=user))
    resolutions = []

    def resolve_image():
        resolutions.append(True)
        return "sha256:fixture"

    monkeypatch.setattr(sandbox, "_resolve_image_id", resolve_image)
    if int(user.split(":")[0]) == 0:
        with pytest.raises(SandboxError, match="non-root"):
            sandbox.prepare_general_execution(tmp_path)
        assert resolutions == []
    else:
        assert sandbox.prepare_general_execution(tmp_path)["config"]["user"] == user
        assert resolutions == [True]


def test_general_execution_refuses_hardlink_alias(tmp_path, monkeypatch):
    repo = tmp_path
    (repo / ".env").write_text("secret")
    sandbox = DockerSandbox(DockerSandboxConfig(user="1000:1000"))
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: "sha256:fixture")
    try:
        os.link(repo / ".env", repo / "alias")
    except OSError:
        pytest.skip("hard links unavailable")
    with pytest.raises(SandboxError, match="linked workspace"):
        sandbox.prepare_general_execution(repo)


def test_explicit_numeric_container_user_and_tmpfs_are_validated(tmp_path: Path) -> None:
    sandbox = DockerSandbox(DockerSandboxConfig(user="1234:5678", tmpfs_mb=96))

    command = sandbox.build_command(["git", "status"], tmp_path)

    assert command[command.index("--user") + 1] == "1234:5678"
    assert command[command.index("--tmpfs") + 1].endswith("size=96m")
    with pytest.raises(ValueError, match="pattern"):
        DockerSandboxConfig(user="root")


def test_central_sandbox_factory_preserves_workspace_configuration() -> None:
    execution = TaskExecutionConfig(
        sandbox_backend="docker",
        sandbox_image="custom/image:tag",
        sandbox_workspace_limit_mb=128,
        sandbox_workspace_inode_limit=4096,
    )

    sandbox = create_command_sandbox(execution)

    assert isinstance(sandbox, DockerSandbox)
    assert sandbox.config.image == "custom/image:tag"
    assert sandbox.config.workspace_limit_mb == 128
    assert sandbox.config.workspace_inode_limit == 4096


def test_local_backend_rejects_workspace_capacity_claim() -> None:
    with pytest.raises(ValueError, match="workspace limits require"):
        TaskExecutionConfig(
            sandbox_backend="local",
            sandbox_workspace_limit_mb=128,
        )


def test_configured_workspace_limit_is_not_silently_ignored(tmp_path: Path) -> None:
    sandbox = DockerSandbox(DockerSandboxConfig(workspace_limit_mb=128))

    with pytest.raises(SandboxError, match="workspace_capacity_unverified"):
        sandbox.execute(
            ["python", "-m", "pytest"],
            tmp_path,
            timeout_seconds=5,
            max_output_chars=1000,
        )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership evidence")
def test_preflight_evidence_requires_identity_and_cgroup_limits(tmp_path: Path) -> None:
    user = f"{os.getuid()}:{os.getgid()}"
    sandbox = DockerSandbox(DockerSandboxConfig(user=user, memory_mb=256, pids_limit=64))
    output = tmp_path / "preflight-output"
    output.write_text("token", encoding="utf-8")
    evidence = {
        "token": "token",
        "uid": os.getuid(),
        "gid": os.getgid(),
        "memory_max": str(256 * 1024 * 1024),
        "memory_swap_max": "0",
        "pids_max": "64",
        "cpu_max": "100000 100000",
    }

    sandbox._validate_preflight_evidence(evidence, "token", output, user)

    with pytest.raises(SandboxError, match=r"memory\.swap\.max mismatch"):
        sandbox._validate_preflight_evidence(
            {**evidence, "memory_swap_max": str(256 * 1024 * 1024)},
            "token",
            output,
            user,
        )


def test_managed_docker_command_has_verifiable_identity_labels(tmp_path: Path) -> None:
    sandbox = DockerSandbox()

    command, container_name = sandbox.build_managed_command(
        ["python", "-m", "pytest", "-q"],
        tmp_path,
        command_id="command-1",
        execution_id="execution-1",
    )

    assert container_name == "patchloop-command-1"
    assert command[command.index("--name") + 1] == container_name
    assert "patchloop.command_id=command-1" in command
    assert "patchloop.execution_id=execution-1" in command


def test_docker_recovery_distinguishes_absent_container_from_daemon_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = ManagedCommandIdentity(
        id="command-1",
        execution_id="execution-1",
        backend="docker",
        process_id=1,
        process_start_marker="docker-client",
        container_name="patchloop-command-1",
    )
    monkeypatch.setattr(
        sandbox_module,
        "_run_docker_control",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 1, "", "error: no such object: patchloop-command-1"
        ),
    )

    recovered = reconcile_managed_command(identity)

    assert recovered.status is ManagedCommandStatus.TERMINATED
    assert recovered.cleanup_reason == "recovery_already_stopped"

    monkeypatch.setattr(
        sandbox_module,
        "_run_docker_control",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 1, "", "Cannot connect to the Docker daemon"
        ),
    )
    with pytest.raises(SandboxCleanupError, match="Docker daemon"):
        reconcile_managed_command(identity)


def test_docker_recovery_verifies_label_removal_and_final_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = ManagedCommandIdentity(
        id="command-1",
        execution_id="execution-1",
        backend="docker",
        process_id=1,
        process_start_marker="docker-client",
        container_name="patchloop-command-1",
    )
    responses = iter(
        [
            subprocess.CompletedProcess(
                [],
                0,
                '[{"Id":"container-id-1234567890","Name":"/patchloop-command-1",'
                '"Config":{"Labels":{"patchloop.command_id":"command-1",'
                '"patchloop.execution_id":"execution-1"}},"State":{"Running":true}}]',
                "",
            ),
            subprocess.CompletedProcess([], 0, "patchloop-command-1\n", ""),
            subprocess.CompletedProcess(
                [], 1, "", "Error: No such object: container-id-1234567890"
            ),
        ]
    )
    monkeypatch.setattr(
        sandbox_module, "_run_docker_control", lambda *args, **kwargs: next(responses)
    )

    recovered = reconcile_managed_command(identity)

    assert recovered.status is ManagedCommandStatus.TERMINATED
    assert recovered.cleanup_reason == "recovery_terminated"


@pytest.mark.parametrize(
    ("stderr", "match"),
    [
        ("permission denied", "permission denied"),
        ("Cannot connect to the Docker daemon", "Docker daemon"),
        ("Error: No such object: some-other-container", "No such object"),
    ],
)
def test_docker_inspect_does_not_treat_unknown_failures_as_absent(
    monkeypatch: pytest.MonkeyPatch, stderr: str, match: str
) -> None:
    monkeypatch.setattr(
        sandbox_module,
        "_run_docker_control",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, "", stderr),
    )

    with pytest.raises(SandboxCleanupError, match=match):
        _inspect_docker_container("patchloop-command-1")


def test_docker_recovery_rejects_label_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = ManagedCommandIdentity(
        id="command-1",
        execution_id="execution-1",
        backend="docker",
        process_id=1,
        process_start_marker="docker-client",
        container_name="patchloop-command-1",
    )
    monkeypatch.setattr(
        sandbox_module,
        "_run_docker_control",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0],
            0,
            '[{"Id":"container-id-1234567890","Name":"/patchloop-command-1",'
            '"Config":{"Labels":{"patchloop.command_id":"other",'
            '"patchloop.execution_id":"execution-1"}},"State":{}}]',
            "",
        ),
    )

    with pytest.raises(SandboxCleanupError, match="identity changed"):
        reconcile_managed_command(identity)


def test_docker_inspect_rejects_malformed_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sandbox_module,
        "_run_docker_control",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "not-json", ""),
    )

    with pytest.raises(SandboxCleanupError, match="malformed JSON"):
        _inspect_docker_container("patchloop-command-1")


def test_local_sandbox_records_verifiable_process_lifecycle(tmp_path: Path) -> None:
    started = []
    finished = []
    sandbox = LocalProcessSandbox()
    sandbox.bind_execution(
        "execution-1",
        command_started=started.append,
        command_finished=finished.append,
        interruption_probe=lambda: None,
    )

    result = sandbox.execute(
        [sys.executable, "-c", "print('managed')"],
        tmp_path,
        timeout_seconds=5,
        max_output_chars=1_000,
    )
    sandbox.unbind_execution()

    assert result.exit_code == 0
    assert result.output.strip() == "managed"
    assert len(started) == len(finished) == 1
    assert started[0].execution_id == "execution-1"
    assert started[0].process_start_marker
    assert finished[0].status is ManagedCommandStatus.EXITED


def test_local_timeout_terminates_the_child_process_tree(tmp_path: Path) -> None:
    child_marker = tmp_path / "child-survived.txt"
    child_code = (
        "import pathlib,time; time.sleep(1); "
        f"pathlib.Path({str(child_marker)!r}).write_text('alive')"
    )
    parent_code = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        "time.sleep(10)"
    )
    finished = []
    sandbox = LocalProcessSandbox()
    sandbox.bind_execution(
        "execution-1",
        command_started=lambda identity: None,
        command_finished=finished.append,
        interruption_probe=lambda: None,
    )

    with pytest.raises(SandboxTimeoutError):
        sandbox.execute(
            [sys.executable, "-c", parent_code],
            tmp_path,
            timeout_seconds=0.3,
            max_output_chars=1_000,
        )
    sandbox.unbind_execution()
    time.sleep(1.1)

    assert not child_marker.exists()
    assert finished[0].status is ManagedCommandStatus.TERMINATED
    assert finished[0].cleanup_reason == "timeout"


def test_local_sandbox_interrupts_for_runtime_control(tmp_path: Path) -> None:
    finished = []
    sandbox = LocalProcessSandbox()
    sandbox.bind_execution(
        "execution-1",
        command_started=lambda identity: None,
        command_finished=finished.append,
        interruption_probe=lambda: "pause",
    )

    with pytest.raises(SandboxInterruptedError, match="pause") as interrupted:
        sandbox.execute(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            tmp_path,
            timeout_seconds=5,
            max_output_chars=1_000,
        )
    sandbox.unbind_execution()

    assert interrupted.value.captured is not None
    assert finished[0].status is ManagedCommandStatus.TERMINATED
    assert finished[0].cleanup_reason == "pause"


def test_failed_outcome_callback_is_retried_without_regressing_status(tmp_path: Path) -> None:
    attempts: list[ManagedCommandIdentity] = []

    def finish(identity: ManagedCommandIdentity) -> None:
        attempts.append(identity)
        if len(attempts) == 1:
            raise RuntimeError("temporary database failure")

    sandbox = LocalProcessSandbox()
    sandbox.bind_execution(
        "execution-1",
        command_started=lambda identity: None,
        command_finished=finish,
        interruption_probe=lambda: None,
    )

    with pytest.raises(SandboxCleanupError, match="persist managed command outcome"):
        sandbox.execute(
            [sys.executable, "-c", "print('finished')"],
            tmp_path,
            timeout_seconds=5,
            max_output_chars=1_000,
        )
    sandbox.terminate_all("late cleanup")
    sandbox.unbind_execution()

    assert len(attempts) == 2
    assert attempts[0].status is attempts[1].status is ManagedCommandStatus.EXITED


def test_docker_workdir_preserves_mount_root(tmp_path):
    (tmp_path / "sub folder").mkdir()
    sandbox = DockerSandbox(DockerSandboxConfig(user="1000:1000"))
    command = sandbox.build_command(["python", "check.py"], tmp_path, workdir="sub folder")
    assert command[command.index("--workdir") + 1] == "/workspace/sub folder"
    assert f"type=bind,source={tmp_path},target=/workspace,bind-recursive=disabled" in command
    created, _ = sandbox.build_create_command(
        ["pwd"], tmp_path, command_id="test", execution_id="execution", workdir="sub folder"
    )
    assert created[created.index("--workdir") + 1] == "/workspace/sub folder"


@pytest.mark.parametrize(
    "workdir", ["../escape", "/absolute", "C:\\absolute", ".git", ".venv", "file.txt"]
)
def test_workdir_rejects_escape_protected_and_non_directory(tmp_path, workdir):
    from patchloop.sandbox import resolve_command_workdir

    (tmp_path / ".git").mkdir()
    (tmp_path / ".venv").mkdir()
    (tmp_path / "file.txt").write_text("x")
    with pytest.raises(ValueError):
        resolve_command_workdir(tmp_path, workdir)
