"""Public entry points for a repository's parallel task queue."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from patchloop.domain import TaskExecutionConfig
from patchloop.persistence import SQLiteStore
from patchloop.project.models import (
    Checks,
    CoordinationMode,
    ProjectConflict,
    ProjectStatus,
    TaskSpec,
)
from patchloop.project.runner import ProjectRunner
from patchloop.project.service import ProjectService
from patchloop.providers.config import ProfileResolver
from patchloop.providers.contracts import ProviderError
from patchloop.security import SecretRedactor
from patchloop.workspace.git import GitAdapter

project_app = typer.Typer(
    no_args_is_help=True, help="Run independent development sessions in a Git repository."
)


def emit(data: object) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False))


@contextmanager
def project_errors() -> Iterator[None]:
    try:
        yield
    except typer.Exit:
        raise
    except (RuntimeError, ValueError, OSError, LookupError, ProviderError) as exc:
        code = 12 if isinstance(exc, ProjectConflict) else 1
        emit(
            {
                "status": "conflict" if code == 12 else "error",
                "reason": SecretRedactor().redact_text(str(exc)),
            }
        )
        raise typer.Exit(code) from exc


@project_app.callback()
def project_group(
    ctx: typer.Context, repo: Annotated[Path, typer.Option("--repo")] = Path(".")
) -> None:
    with project_errors():
        git = GitAdapter()
        info = git.discover(repo)
        # Linked checkouts share one coordinator. Each worker still uses its own gitdir/index.
        primary = git.worktrees(info.repository_root)[0].path.resolve()
        state = primary / ".patchloop"
        if state.is_symlink() or state.is_junction():
            raise ValueError("project state directory was replaced by an alias")
        ctx.obj = (info.repository_root, ProjectService(SQLiteStore(state / "patchloop.db")))


@project_app.command("init")
def initialize(
    ctx: typer.Context,
    checks: Annotated[Path, typer.Option("--checks")],
    base: Annotated[str, typer.Option("--base")] = "HEAD",
    sandbox: Annotated[str, typer.Option("--sandbox")] = "docker",
    provider_profile: Annotated[str | None, typer.Option("--provider-profile")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    provider_config: Annotated[Path | None, typer.Option("--provider-config")] = None,
    env_file: Annotated[Path | None, typer.Option("--env-file")] = None,
    coordination: Annotated[CoordinationMode, typer.Option("--coordination")] = "off",
) -> None:
    with project_errors():
        root, service = ctx.obj
        if sandbox not in {"local", "docker"}:
            raise ValueError("project sandbox must be local or docker")
        env_file = env_file.resolve(strict=True) if env_file else None
        binding = ProfileResolver().resolve(provider_profile, model, provider_config, env_file)
        execution = TaskExecutionConfig.for_new_task(
            provider=binding,
            sandbox_backend=sandbox,
            allowed_permissions=["read", "write", "execute"],
        )
        project = service.initialize(
            root,
            base,
            Checks.model_validate_json(checks.read_bytes()),
            execution,
            env_file,
            coordination=coordination,
        )
        emit(service.project_status(project))
        if project.status == ProjectStatus.WAITING:
            raise typer.Exit(10)
        if project.status != ProjectStatus.ACTIVE:
            raise typer.Exit(13 if project.status == ProjectStatus.ATTENTION else 1)


@project_app.command("submit")
def submit(
    ctx: typer.Context,
    project_id: str,
    request_id: Annotated[str, typer.Option("--request-id")],
    spec: Annotated[Path, typer.Option("--spec")],
) -> None:
    with project_errors():
        _, service = ctx.obj
        job = service.projects.submit(
            project_id, request_id, TaskSpec.model_validate_json(spec.read_bytes())
        )
        emit(service.task_status(job))


@project_app.command("status")
def status(ctx: typer.Context, project_id: str) -> None:
    with project_errors():
        _, service = ctx.obj
        project, jobs = service.projects.snapshot(project_id)
        result = service.project_status(project, jobs)
        result["tasks"] = [service.task_status(j) for j in jobs]
        emit(result)


@project_app.command("cancel")
def cancel(ctx: typer.Context, project_id: str, task_id: str) -> None:
    with project_errors():
        _, service = ctx.obj
        emit(service.task_status(service.cancel(project_id, task_id)))


@project_app.command("run")
def run(ctx: typer.Context, project_id: str) -> None:
    from patchloop.cli import WorkspaceServices, _session_runtime_service

    with project_errors():
        _, service = ctx.obj
        workspace = WorkspaceServices(service.store.path.parent.parent)
        runner = ProjectRunner(service, lambda task: _session_runtime_service(workspace, task))
        runner.run(project_id)
        emit(service.project_status(service.projects.get(project_id)))
