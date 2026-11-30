"""Exercise the public worker's command and approval path without calling a model."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from patchloop import cli
from patchloop.domain import TaskExecutionConfig, ToolCall
from patchloop.execution.approvals import ApprovalService
from patchloop.project.models import Checks, JobStatus, ProjectStatus, TaskSpec
from patchloop.project.runner import ProjectRunner
from patchloop.project.service import ProjectService
from patchloop.providers.base import ModelResponse, ModelUsage
from patchloop.providers.config import ProfileResolver
from patchloop.providers.fake import FakeProvider
from patchloop.sandbox import DockerSandbox
from patchloop.workspace.git import GitAdapter, GitCommandError
from patchloop.workspace.native_submodules import local_module_objects


def probe_worker(repo: Path, sandbox: DockerSandbox, command: list[str]) -> dict:
    """Run in a disposable repository, with normal leases, effects and a persistent receipt."""
    services = cli.WorkspaceServices(repo)
    store = services.store
    service = ProjectService(store)
    approvals = ApprovalService(store)
    execution = TaskExecutionConfig.for_new_task(
        provider=ProfileResolver().resolve("deepseek"),
        sandbox_backend="docker",
        sandbox_image=sandbox.config.image,
        command_execution_policy="sandboxed_argv_v1",
        command_workdir_policy="repository_relative_v1",
        allowed_permissions=["read", "write", "execute"],
    )
    call = ToolCall(name="run_command", arguments={"command": command, "timeout_seconds": 180})
    approved = set()

    def approve(approval_id: str | None) -> None:
        if not approval_id or approval_id in approved or len(approved) >= 8:
            raise RuntimeError("probe approval did not advance")
        effect = store.get_effect(store.get_approval(approval_id).effect_id)
        if effect.tool_name == "run_command":
            if (
                effect.provider_call_id != call.id
                or effect.arguments_summary.get("command") != command
            ):
                raise RuntimeError("probe command differs from its exact approval")
        elif effect.tool_name not in {
            "workspace.open_worktree",
            "workspace.initialize_project_ref",
        }:
            raise RuntimeError(f"unexpected probe operation: {effect.tool_name}")
        approvals.decide_current(approval_id, approved=True, source="parallact-worker-preflight")
        approved.add(approval_id)

    project = service.initialize(repo, "HEAD", Checks(), execution)
    while project.status == ProjectStatus.WAITING:
        approve(project.approval_id)
        project = service.advance_initialization(project)
    if project.status != ProjectStatus.ACTIVE:
        raise RuntimeError(f"probe initialization: {project.reason}")

    class ScriptedProvider(FakeProvider):
        binding = execution.provider

    usage = ModelUsage(
        input_tokens=20,
        output_tokens=8,
        cost_status="estimated",
        input_tokens_reported=True,
        output_tokens_reported=True,
    )
    model = ScriptedProvider(
        [
            ModelResponse(tool_calls=[call], usage=usage),
            ModelResponse(content="Probe finished.", usage=usage),
        ]
    )
    runner = ProjectRunner(
        service,
        lambda task: cli._session_runtime_service(
            services,
            task,
            provider=model,
            docker_sandbox=sandbox,
        ),
    )
    job = service.projects.submit(
        project.id, "probe", TaskSpec(goal="Check the worker command environment.")
    )
    lease = service.projects.acquire(project.id, "worker-preflight", 600)
    try:
        while claim := service.projects.claim(lease, set()):
            runner._drive(lease, project, claim)
            job = service.projects.task(project.id, job.id)
            if job.status != JobStatus.WAITING:
                break
            approve(job.approval_id)
        result = store.get_tool_result(job.runtime_id, call.id)
        if job.status != JobStatus.FREEZING or not result or not result.success:
            detail = result.output if result else job.reason or job.status.value
            try:
                failed = json.loads(detail)
            except (TypeError, ValueError):
                failed = {}
            if isinstance(failed, dict) and (native := failed.get("native_command")):
                raise RuntimeError(
                    f"worker probe executed command {native['command_id']}, "
                    f"exit={failed.get('exit_code')}: {str(failed.get('output', ''))[-1200:]}"
                )
            raise RuntimeError(
                f"worker probe has no completed private command: {str(detail)[-1500:]}"
            )
        payload = json.loads(result.output)
        native = payload.get("native_command", {})
        effects = [e for e in store.list_effects(job.runtime_id) if e.provider_call_id == call.id]
        if len(effects) != 1:
            raise RuntimeError("probe command has no unique worker effect")
        effect = effects[0]
        processes = [
            c
            for c in store.list_managed_commands(native.get("execution_id", ""))
            if c.id == native.get("command_id")
            and c.purpose == "workload"
            and c.status == "exited"
            and c.backend == "docker"
        ]
        decisions = [
            a.id
            for a in store.list_approvals(job.runtime_id)
            if a.effect_id == effect.id
            and a.id in approved
            and a.status == "consumed"
            and a.scope_kind == "once"
        ]
        if (
            effect.status != "succeeded"
            or len(decisions) != 1
            or not effect.consumed_exact_approval
            or not native.get("private_view")
            or not native.get("image_id")
            or len(processes) != 1
            or payload.get("exit_code") != 0
        ):
            raise RuntimeError(
                "worker probe lacks a successful private, approved, managed command receipt"
            )
        return {
            "route": "project_worker_private_view",
            "base": project.initial_sha,
            "command": command,
            "exit": payload["exit_code"],
            "effect_id": effect.id,
            "approval_id": decisions[0],
            **native,
            "unavailable_submodules": payload.get("unavailable_submodules", {}),
        }
    finally:
        service.projects.release(lease)


def _git(cwd: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_LFS_SKIP_SMUDGE="1",
        GIT_TERMINAL_PROMPT="0",
    )
    subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=True,
    )


def _alternate_repository(path: Path, objects: Path, pin: str) -> None:
    """A fresh offline object reader with no remotes, filters or hooks inherited from the source."""
    object_format = "sha256" if len(pin) == 64 else "sha1"
    _git(path.parent, "init", "-q", "--template=", f"--object-format={object_format}", str(path))
    target = path / ".git" / "objects" / "info" / "alternates"
    source = os.fsencode(objects.resolve(strict=True))
    if b"\n" in source or b"\r" in source:
        raise ValueError("unsupported object directory for offline preflight")
    target.write_bytes(source + b"\n")


def _command(repo: Path) -> list[str]:
    if (repo / "go.mod").is_file() or (repo / "go.work").is_file():
        return ["go", "test", "-run=^$", "errors"]
    if (repo / "package.json").is_file():
        manifest = json.loads((repo / "package.json").read_bytes())
        deps = {**manifest.get("dependencies", {}), **manifest.get("devDependencies", {})}
        module = next((name for name in ("jest", "typescript", "mocha") if name in deps), None)
        return ["node", "-p", f"require.resolve('{module or './package.json'}')"]
    if any(
        (repo / p).is_file()
        for p in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")
    ):
        return ["python", "-m", "pytest", "--version"]
    return ["true"]


def run_preflight(environment: Path, command: list[str] | None = None) -> dict:
    from parallact_sandbox import ParallACTSandbox

    prepared = json.loads(environment.read_bytes())
    source = Path(prepared["repository"]).resolve(strict=True)
    git = GitAdapter()
    info = git.discover(source)
    base = git.resolve_revision(source, prepared["base"])
    with tempfile.TemporaryDirectory(
        dir=environment.resolve().parent, prefix="worker-probe-"
    ) as tmp:
        parent = Path(tmp)
        repo = parent / "repo"
        _alternate_repository(repo, info.common_dir / "objects", base)
        _git(repo, "checkout", "-q", "--detach", "--no-recurse-submodules", base)
        _, modules = git.command_index(repo, repo / ".git")
        for path, pin in modules.items():
            objects = local_module_objects(source, path, (info.git_dir, info.common_dir))
            if objects:
                try:
                    kind = git.read_local_objects(source, objects, ["cat-file", "-t", pin])
                except GitCommandError:
                    continue
                if kind.strip() != b"commit":
                    continue
                object_path = git.read_local_objects(
                    source,
                    objects,
                    ["rev-parse", "--path-format=absolute", "--git-path", "objects"],
                ).rstrip(b"\r\n")
                module = repo / path
                _alternate_repository(module, Path(os.fsdecode(object_path)), pin)
                # Only the isolated object reader is shared. No live worktree bytes enter the probe.
                (module / ".git" / "HEAD").write_text(pin + "\n", encoding="ascii")
        return probe_worker(
            repo, ParallACTSandbox(prepared, parent / "home"), command or _command(repo)
        )


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    print(json.dumps(run_preflight(args.environment, command), ensure_ascii=False))
