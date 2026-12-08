"""Public entry points for a repository's parallel task queue."""

from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Annotated
from uuid import uuid4

import typer
from pydantic import TypeAdapter

from paraloop.domain import TaskBudget, TaskExecutionConfig
from paraloop.execution.approvals import ApprovalService
from paraloop.execution.models import ApprovalStatus
from paraloop.intelligence.tree_sitter_index import load_tree_sitter
from paraloop.persistence import SQLiteStore
from paraloop.persistence_contracts import ApprovalConflict, StaleVersion
from paraloop.project.behavior_models import BehaviorPolicy
from paraloop.project.models import (
    Checks,
    CoordinationMode,
    IntentScope,
    JointCheck,
    Project,
    ProjectConflict,
    ProjectStatus,
    ProjectTask,
    TaskSpec,
)
from paraloop.project.runner import ProjectRunner
from paraloop.project.service import ProjectService
from paraloop.providers.config import ProfileResolver
from paraloop.providers.contracts import ProviderError
from paraloop.security import SecretRedactor
from paraloop.workspace.git import GitAdapter
from paraloop.workspace.models import RepositoryInfo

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


@dataclass(frozen=True)
class ProjectCheckout:
    info: RepositoryInfo
    service: ProjectService

    def project(self, project_id: str | None = None) -> Project:
        if project_id is not None:
            project = self.service.projects.get(project_id)
            if project.identity != self.info.identity:
                raise ProjectConflict("project belongs to a different repository")
            return project
        existing = self.service.projects.for_repository(self.info.identity)
        if existing is None:
            raise ValueError("initialize this repository with paraloop project init first")
        return existing


def project_checkout(repo: Path) -> ProjectCheckout:
    git = GitAdapter()
    info = git.discover(repo)
    # All linked checkouts address the same queue; their working trees and indexes stay separate.
    primary = git.worktrees(info.repository_root)[0].path.resolve()
    state = primary / ".patchloop"
    if state.is_symlink() or state.is_junction():
        raise ValueError("project state directory was replaced by an alias")
    return ProjectCheckout(info, ProjectService(SQLiteStore(state / "patchloop.db")))


@project_app.callback()
def project_group(
    ctx: typer.Context, repo: Annotated[Path, typer.Option("--repo")] = Path(".")
) -> None:
    with project_errors():
        ctx.obj = project_checkout(repo)


@project_app.command("init")
def initialize(
    ctx: typer.Context,
    checks: Annotated[Path | None, typer.Option("--checks")] = None,
    command: Annotated[
        list[str] | None, typer.Argument(help="Optional initial revision check, after --.")
    ] = None,
    base: Annotated[str, typer.Option("--base")] = "HEAD",
    sandbox: Annotated[str, typer.Option("--sandbox")] = "docker",
    sandbox_image: Annotated[str | None, typer.Option("--sandbox-image")] = None,
    command_execution_policy: Annotated[
        str, typer.Option("--command-execution-policy")
    ] = "restricted_v1",
    command_workdir_policy: Annotated[
        str, typer.Option("--command-workdir-policy")
    ] = "repository_root_v1",
    provider_profile: Annotated[str | None, typer.Option("--provider-profile")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    provider_config: Annotated[Path | None, typer.Option("--provider-config")] = None,
    env_file: Annotated[Path | None, typer.Option("--env-file")] = None,
    code_index: Annotated[
        bool, typer.Option("--code-index", help="Enable multilingual code indexing.")
    ] = False,
    task_budget: Annotated[
        Path | None,
        typer.Option(
            "--task-budget",
            envvar=["PARALOOP_PROJECT_TASK_BUDGET", "PATCHLOOP_PROJECT_TASK_BUDGET"],
            help="JSON task budget overrides for every development session in this project.",
        ),
    ] = None,
    coordination: Annotated[
        CoordinationMode | None,
        typer.Option(
            "--coordination",
            help="Off disables the startup note. All enabled profiles use the same one-time note.",
        ),
    ] = None,
    behavior_acceptance: Annotated[
        BehaviorPolicy | None,
        typer.Option(
            "--behavior-acceptance",
            help=(
                "Require replayable worker-authored checks with worker_v1. "
                "Default for new projects: off."
            ),
        ),
    ] = None,
) -> None:
    with project_errors():
        checkout: ProjectCheckout = ctx.obj
        service = checkout.service
        if command and checks is not None:
            raise ValueError("choose either a base check after -- or a --checks JSON file")
        regression = (
            Checks.model_validate_json(checks.read_bytes())
            if checks is not None
            else Checks(checks=(tuple(command),) if command else ())
        )
        if sandbox not in {"local", "docker"}:
            raise ValueError("project sandbox must be local or docker")
        if sandbox_image and sandbox != "docker":
            raise ValueError("--sandbox-image requires the Docker sandbox")
        env_file = env_file.resolve(strict=True) if env_file else None
        binding = ProfileResolver().resolve(provider_profile, model, provider_config, env_file)
        if code_index:
            load_tree_sitter()
        execution = TaskExecutionConfig.for_new_task(
            provider=binding,
            multilingual_code_index=code_index,
            sandbox_backend=sandbox,
            command_execution_policy=command_execution_policy,
            command_workdir_policy=command_workdir_policy,
            allowed_permissions=["read", "write", "execute"],
            **({"sandbox_image": sandbox_image} if sandbox_image else {}),
        )
        budget = None
        if task_budget is not None:
            overrides = json.loads(task_budget.read_bytes())
            if not isinstance(overrides, dict) or overrides.keys() - TaskBudget.model_fields.keys():
                raise ValueError(
                    "task budget must be a JSON object containing only TaskBudget fields"
                )
            budget = TaskBudget.for_new_task(
                context_budget_policy=execution.context_budget_policy, **overrides
            )
        project = service.initialize(
            checkout.info.repository_root,
            base,
            regression,
            execution,
            env_file,
            coordination=coordination,
            behavior_acceptance=behavior_acceptance,
            task_budget=budget,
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
        service = ctx.obj.service
        job = service.projects.submit(
            project_id, request_id, TaskSpec.model_validate_json(spec.read_bytes())
        )
        emit(service.task_status(job))


def launch_session(
    checkout: ProjectCheckout,
    goal: str,
    command: list[str] | None,
    request_id: str | None,
    *,
    joint_checks: Path | None = None,
    scopes: list[str] | None = None,
) -> ProjectTask:
    project = checkout.project()
    declarations = []
    for raw in scopes or ():
        kind, sep, rest = raw.partition(":")
        key, eq, operation = rest.rpartition("=")
        if not sep or not eq:
            raise ValueError("expected --scope KIND:KEY=OPERATION")
        declarations.append(
            IntentScope.model_validate(dict(kind=kind, key=key, operation=operation))
        )
    spec = TaskSpec(
        goal=goal,
        checks=(tuple(command),) if command else (),
        scopes=tuple(declarations),
        joint_checks=TypeAdapter(tuple[JointCheck, ...]).validate_json(joint_checks.read_bytes())
        if joint_checks is not None
        else (),
    )
    return checkout.service.projects.submit(
        project.id, uuid4().hex if request_id is None else request_id, spec
    )


@project_app.command("status")
def status(ctx: typer.Context, project_id: Annotated[str | None, typer.Argument()] = None) -> None:
    with project_errors():
        checkout: ProjectCheckout = ctx.obj
        service = checkout.service
        project, jobs = service.projects.snapshot(checkout.project(project_id).id)
        result = service.project_status(project, jobs)
        result["tasks"] = [service.task_status(j) for j in jobs]
        emit(result)


@project_app.command("cancel")
def cancel(ctx: typer.Context, project_id: str, task_id: str) -> None:
    with project_errors():
        service = ctx.obj.service
        emit(service.task_status(service.cancel(project_id, task_id)))


@project_app.command("result")
def result(
    ctx: typer.Context,
    session: Annotated[
        list[str] | None, typer.Option("--session", help="Select a session; repeat for a group.")
    ] = None,
    branch: Annotated[
        str | None, typer.Option("--branch", help="Create a local branch at the verified commit.")
    ] = None,
) -> None:
    """Get the combined delivery for the selected sessions or all non-cancelled requests."""
    with project_errors():
        checkout: ProjectCheckout = ctx.obj
        receipt = checkout.service.result(checkout.project().id, session or [], branch)
        emit(receipt)
        if receipt["status"] != "delivered":
            raise typer.Exit(13 if receipt["status"] == "needs_attention" else 11)


@project_app.command("run")
def run(
    ctx: typer.Context,
    project_id: Annotated[str | None, typer.Argument()] = None,
    max_workers: Annotated[
        int | None,
        typer.Option(
            "--max-workers",
            min=1,
            help="Concurrent development tasks. Saved per project, initially 8.",
        ),
    ] = None,
    review: Annotated[
        bool, typer.Option("--review", help="Present pending approvals in this terminal.")
    ] = False,
) -> None:
    from paraloop.cli import WorkspaceServices, _session_runtime_service

    with project_errors():
        checkout: ProjectCheckout = ctx.obj
        service = checkout.service
        project_id = checkout.project(project_id).id
        workspace = WorkspaceServices(service.store.path.parent.parent)
        runner = ProjectRunner(
            service, lambda task: _session_runtime_service(workspace, task), max_workers=max_workers
        )
        if review:
            run_with_review(runner, project_id)
        else:
            runner.run(project_id)
        emit(service.project_status(service.projects.get(project_id)))


def run_with_review(runner: ProjectRunner, project_id: str) -> None:
    """Keep dispatching other sessions while the operator reads an approval."""
    stop = Event()
    approvals = ApprovalService(runner.store)
    with ThreadPoolExecutor(max_workers=1) as pool:
        dispatch = pool.submit(runner.run, project_id, stop)
        last_status = None
        try:
            while not dispatch.done():
                project, jobs = runner.projects.snapshot(project_id)
                if project.status == ProjectStatus.ACTIVE and last_status != project.status:
                    typer.echo(
                        "Project ready. Submit work with paraloop session launch.", err=True
                    )
                last_status = project.status
                pending = dict.fromkeys([project.approval_id, *(job.approval_id for job in jobs)])
                for key in pending:
                    if key is None:
                        continue
                    approval = approvals.get(key)
                    if approval.status != ApprovalStatus.PENDING:
                        continue
                    effect = runner.store.get_effect(approval.effect_id)
                    emit(
                        {
                            "approval_id": key,
                            "task_id": effect.task_id,
                            "action": effect.tool_name,
                            "workspace": approval.workspace_ref,
                            "arguments": effect.arguments_summary,
                        }
                    )
                    allowed = typer.confirm("Approve this operation once?", default=False)
                    try:
                        approvals.decide_current(key, approved=allowed, source="project-cli")
                    except (ApprovalConflict, StaleVersion):
                        # An operator in another terminal may have decided in the meantime.
                        if approvals.get(key).status == ApprovalStatus.PENDING:
                            raise
                stop.wait(runner.interval)
        finally:
            stop.set()
        dispatch.result()
