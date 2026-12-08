"""Parallel development and the delivery boundary via public project commands."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from typer.testing import CliRunner

from paraloop import cli, locking
from paraloop.cli import app
from paraloop.domain import Task, TaskBudget, ToolCall
from paraloop.events import journal_event_id
from paraloop.execution.approvals import ApprovalService
from paraloop.persistence import SQLiteStore
from paraloop.persistence.project_delivery import DeliveryStore
from paraloop.persistence.projects import ProjectStore
from paraloop.project import integration
from paraloop.project.behavior import ACCEPTANCE_TEST_GUIDANCE
from paraloop.project.delivery import ProjectIntegrator
from paraloop.project.models import (
    ArtifactManifest,
    Dispatcher,
    IntentScope,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectStatus,
    ProjectTask,
    TaskSpec,
)
from paraloop.project.runner import ProjectRunner
from paraloop.project.service import ProjectService
from paraloop.providers.base import ModelMessage, ModelResponse, ModelUsage, ToolSpec
from paraloop.providers.fake import FakeProvider
from paraloop.sandbox import (
    DockerSandbox,
    DockerSandboxConfig,
    LocalProcessSandbox,
    ManagedCommandIdentity,
    ManagedCommandStatus,
    SandboxResult,
)
from paraloop.session.service import SessionService
from paraloop.sqlite_support import connect
from paraloop.workspace.git import GitAdapter, GitError
from paraloop.workspace.ownership import WorkspaceConflict
from paraloop.workspace.service import WorkspaceService


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.test")
    (root / "tracked.txt").write_bytes(b"initial\n")
    (root / "check.py").write_text(
        "from pathlib import Path\nassert Path('tracked.txt').read_bytes() == b'initial\\n'\n",
        encoding="utf-8",
    )
    (root / "verify-answer.py").write_text(
        "from pathlib import Path\nimport sys\n"
        "path = sys.argv[2] if len(sys.argv) > 2 else 'answer.txt'\n"
        "assert Path(path).read_text() == sys.argv[1]\n",
        encoding="utf-8",
    )
    (root / ".gitignore").write_text(".patchloop/\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "baseline")
    (root / "tracked.txt").write_bytes(b"staged\n")
    git(root, "add", "tracked.txt")
    (root / "tracked.txt").write_bytes(b"unstaged\n")
    (root / "local-plan.md").write_bytes(b"untracked plan")
    return root


def command(repo: Path, *args: str, expected: tuple[int, ...] = (0,)) -> dict[str, Any]:
    result = CliRunner().invoke(app, ["project", "--repo", str(repo), *args])
    assert result.exit_code in expected, (result.stdout, result.exception)
    return json.loads(result.stdout)


def initialization(
    repo: Path,
    argv: list[str] | None = None,
    *,
    coordination: str | None = None,
    behavior_acceptance: str | None = None,
    inline: bool = False,
    task_budget: Path | None = None,
    native_image: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    checks = repo.parent / "checks.json"
    command_argv = [sys.executable, "check.py"] if argv is None else argv
    checks.write_text(json.dumps({"checks": [command_argv]}), encoding="utf-8")
    args = ["init", "--base", "HEAD", "--sandbox", "docker" if native_image else "local"]
    if behavior_acceptance is not None:
        args.extend(["--behavior-acceptance", behavior_acceptance])
    if native_image:
        args.extend(
            [
                "--sandbox-image",
                native_image,
                "--command-execution-policy",
                "sandboxed_argv_v1",
                "--command-workdir-policy",
                "repository_relative_v1",
            ]
        )
    if task_budget:
        args.extend(["--task-budget", str(task_budget)])
    if coordination:
        args.extend(["--coordination", coordination])
    if command_argv:
        args.extend(["--", *command_argv] if inline else ["--checks", str(checks)])
    result = command(repo, *args, expected=(10,))
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    approvals = []
    for _ in range(4):
        if result["status"] != "waiting_for_approval":
            break
        assert not GitAdapter().project_head(repo, result["project_id"])
        approval = store.get_approval(result["approval_id"])
        approvals.append(store.get_effect(approval.effect_id).tool_name)
        assert result["next_command"][-2:] == [approval.id, "--approve"]
        ApprovalService(store).decide_current(approval.id, approved=True, source="test")
        result = command(repo, *args, expected=(0, 1, 10))
    return result, approvals


def test_project_init_freezes_multilingual_code_index(repo: Path, monkeypatch) -> None:
    from paraloop.project import cli as project_cli

    loaded = []
    monkeypatch.setattr(project_cli, "load_tree_sitter", lambda: loaded.append(True))
    result = command(repo, "init", "--sandbox", "local", "--code-index", expected=(10,))
    project = SQLiteStore(repo / ".patchloop" / "patchloop.db").projects.get(result["project_id"])
    assert loaded and result["multilingual_code_index"]
    assert project.execution.multilingual_code_index


@pytest.mark.parametrize("prefix", ["PARALOOP", "PATCHLOOP"])
def test_project_init_budget_environment(repo: Path, monkeypatch, prefix: str) -> None:
    budget = repo.parent / "budget.json"
    budget.write_text(json.dumps({"max_steps": 37}), encoding="utf-8")
    monkeypatch.setenv(f"{prefix}_PROJECT_TASK_BUDGET", str(budget))
    result = command(repo, "init", "--sandbox", "local", expected=(10,))
    assert result["task_budget"]["max_steps"] == 37


def test_project_init_freezes_the_native_command_environment(repo: Path) -> None:
    result = command(
        repo,
        "init",
        "--sandbox",
        "docker",
        "--sandbox-image",
        "native:fixture",
        "--command-execution-policy",
        "sandboxed_argv_v1",
        "--command-workdir-policy",
        "repository_relative_v1",
        expected=(10,),
    )
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    project = store.projects.get(result["project_id"])
    assert project.execution.sandbox_image == "native:fixture"
    assert project.execution.command_execution_policy == "sandboxed_argv_v1"
    assert project.execution.command_workdir_policy == "repository_relative_v1"
    assert project.execution.sandbox_backend == "docker"
    assert not project.verification_ids


def test_project_verified_base_dirty_checkout_and_idempotent_queue(repo: Path) -> None:
    index = (repo / ".git" / "index").read_bytes()
    original = git(repo, "rev-parse", "HEAD")
    project, approvals = initialization(repo)
    assert approvals == [
        "workspace.open_worktree",
        "workspace.verify",
        "workspace.initialize_project_ref",
    ]
    assert project["status"] == "active", project
    p = project["project_id"]
    assert git(repo, "rev-parse", project["ref"]) == original == project["accepted_sha"]
    assert len(project["verification_ids"]) == 1
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    source = store.get_workspace(project["source_workspace_id"]).effective_root
    # Reopen the exact crash boundary after the Git effect and terminal verification
    # were persisted but before the project transaction made the base visible.
    saved = store.projects.get(p)
    interrupted = store.projects.update_project(
        saved,
        status=ProjectStatus.INITIALIZING,
        phase="verify",
        accepted_sha=None,
        verification_ids=(),
    )
    attempts = store.list_executions(saved.verification_task_id)
    recovered = ProjectService(store).advance_initialization(interrupted)
    assert (
        recovered.status == ProjectStatus.ACTIVE
        and recovered.verification_ids == saved.verification_ids
    )
    assert store.list_executions(saved.verification_task_id) == attempts
    assert store.get_task(saved.verification_task_id).runtime_condition == "ended"
    close = CliRunner().invoke(
        app, ["workspace", "close", project["source_workspace_id"], "--repo", str(repo)]
    )
    assert close.exit_code != 0 and "fixed project source" in close.output
    assert source.is_dir()
    assert store.get_session(saved.session_id).active_task_id is None
    assert (source / "tracked.txt").read_bytes() == b"initial\n"
    assert not (source / "local-plan.md").exists()
    assert (repo / ".git" / "index").read_bytes() == index
    assert (repo / "tracked.txt").read_bytes() == b"unstaged\n"
    checks = str(repo.parent / "checks.json")
    assert command(repo, "init", "--checks", checks, "--sandbox", "local")["project_id"] == p
    spec = repo.parent / "spec.json"
    frozen = {
        "goal": "change tracked.txt",
        "plan_text": "preserve the API",
        "checks": [["python", "--version"]],
    }
    spec.write_text(json.dumps(frozen), encoding="utf-8")
    args = ["submit", p, "--request-id", "A", "--spec", str(spec)]
    first = command(repo, *args)
    assert first["start_sha"] is None and first["sequence"] == 1
    assert command(source, *args)["project_task_id"] == first["project_task_id"]
    spec.write_text(json.dumps({**frozen, "goal": "different"}), encoding="utf-8")
    assert command(repo, *args, expected=(12,))["status"] == "conflict"
    assert store.projects.task(p, first["project_task_id"]).spec.plan_text == frozen["plan_text"]
    assert command(repo, "cancel", p, first["project_task_id"])["status"] == "cancelled"
    assert command(repo, "status", p)["tasks"][0]["runtime_status"] is None
    assert (
        command(repo, "init", "--checks", checks, "--sandbox", "docker", expected=(12,))["status"]
        == "conflict"
    )
    launch = ["session", "--repo", str(repo), "launch", "fix pagination"]
    submitted = CliRunner().invoke(app, launch)
    assert submitted.exit_code == 0, submitted.output
    first_session = json.loads(submitted.stdout)
    assert first_session["checks"] == []
    retry = CliRunner().invoke(app, [*launch, "--request-id", first_session["request_id"]])
    assert (
        retry.exit_code == 0
        and json.loads(retry.stdout)["session_id"] == first_session["session_id"]
    )
    assert len(command(repo, "status")["tasks"]) == 2
    missing = command(
        repo, "result", "--session", "unknown", "--branch", "delivery/bad", expected=(1,)
    )
    assert "unknown project session" in missing["reason"] and not git(
        repo, "branch", "--list", "delivery/bad"
    )


def test_foreground_review_records_approval_and_denial(repo: Path) -> None:
    project = command(
        repo, "init", "--sandbox", "local", "--", sys.executable, "check.py", expected=(10,)
    )
    review = CliRunner().invoke(
        app, ["project", "--repo", str(repo), "run", "--review"], input="y\nn\n"
    )
    assert review.exit_code == 12, (review.output, review.exception)
    assert "workspace.open_worktree" in review.output and "workspace.verify" in review.output
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    opened = store.get_approval(project["approval_id"])
    (denied,) = store.list_approvals(project["verification_task_id"])
    assert opened.status == "consumed" and denied.status == "denied"
    assert opened.decision_source == denied.decision_source == "project-cli"
    assert GitAdapter().project_head(repo, project["project_id"]) is None


def test_failed_base_check_never_creates_ref(repo: Path) -> None:
    project, approvals = initialization(repo, [sys.executable, "missing-check.py"])
    assert approvals == ["workspace.open_worktree", "workspace.verify"]
    assert project["status"] == "initial_check_failed" and "exited" in project["reason"]
    assert len(project["verification_ids"]) == 1
    assert project["accepted_sha"] is None
    assert GitAdapter().project_head(repo, project["project_id"]) is None


def test_default_eight_workers_queue_the_ninth_and_deliver_while_full(repo: Path) -> None:
    initial, _ = initialization(repo, coordination="intent_advisory_v1")
    assert initial["max_workers"] == 8
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = service.projects.get(initial["project_id"])
    entered = {n: Event() for n in range(1, 10)}
    calls = dict.fromkeys(entered, 0)
    release_first, release_others, stop = Event(), Event(), Event()
    related = {3, 6, 8}
    usage = ModelUsage(
        input_tokens=40,
        output_tokens=10,
        cost_status="estimated",
        input_tokens_reported=True,
        output_tokens_reported=True,
    )

    def submit(n: int) -> ProjectTask:
        scopes = ()
        if n == 1 or n in related:
            scopes = (
                IntentScope(
                    kind="api", key="GET /reports", operation="rename" if n == 1 else "extend"
                ),
            )
        return service.projects.submit(
            project.id, str(n), TaskSpec(goal=str(n), checks=project.checks.checks, scopes=scopes)
        )

    def environment(task: Task) -> SessionService:
        n = int(task.goal.splitlines()[0])

        class Worker:
            name = "concurrency-test"
            binding = task.execution.provider

            def complete(
                self, messages: list[ModelMessage], tools: list[ToolSpec]
            ) -> ModelResponse:
                calls[n] += 1
                entered[n].set()
                if not (release_first if n == 1 else release_others).wait(480):
                    raise RuntimeError("worker barrier timed out")
                if n == 1 and calls[n] <= 2:
                    path = ("tracked.txt", "check.py")[calls[n] - 1]
                    return ModelResponse(
                        tool_calls=[ToolCall(name="read_file", arguments={"path": path})],
                        usage=usage,
                    )
                return ModelResponse(content="Done", usage=usage)

        return cli._session_runtime_service(cli.WorkspaceServices(repo), task, provider=Worker())

    jobs = {n: submit(n) for n in range(1, 9)}
    runner = ProjectRunner(service, environment, interval=0.1)
    approvals = ApprovalService(store)

    def wait_for(predicate: Callable[[], bool], *, hold_first_freeze: bool = False) -> None:
        deadline = time.monotonic() + 240
        while not predicate():
            if dispatch.done():
                dispatch.result()
                pytest.fail("dispatcher stopped before the worker barrier")
            tasks = service.projects.tasks(project.id)
            for job in tasks:
                assert job.status not in (
                    JobStatus.ATTENTION,
                    JobStatus.ENVIRONMENT_ERROR,
                    JobStatus.FAILED,
                ), (job.request_id, job.reason)
                if (
                    hold_first_freeze
                    and job.id == jobs[1].id
                    and job.phase in ("freeze", "integration")
                ):
                    continue
                if job.approval_id and store.get_approval(job.approval_id).status == "pending":
                    approvals.decide_current(job.approval_id, approved=True, source="test")
            assert time.monotonic() < deadline, [
                (j.request_id, j.status, j.phase, j.reason) for j in tasks
            ]
            time.sleep(0.1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        dispatch = pool.submit(runner.run, project.id, stop)
        try:
            wait_for(lambda: all(entered[n].is_set() for n in jobs))
            jobs[9] = submit(9)
            queued = service.projects.task(project.id, jobs[9].id)
            assert queued.status == JobStatus.QUEUED and queued.start_sha is None
            with connect(store.path) as db:
                writers = db.execute(
                    "SELECT task_id,repository_path,session_id FROM workspace_leases "
                    "WHERE task_id IN (SELECT value FROM json_each(?))",
                    (json.dumps([j.runtime_id for j in jobs.values()]),),
                ).fetchall()
            writers = [
                r for r in writers if locking.occupied(locking.session_path(store.path, r[2]))
            ]
            assert {row[0] for row in writers} == {jobs[n].runtime_id for n in range(1, 9)}
            assert len({row[1] for row in writers}) == 8
            assert not entered[9].is_set()
            release_first.set()
            wait_for(entered[9].is_set, hold_first_freeze=True)
            wait_for(
                lambda: service.projects.task(project.id, jobs[1].id).status == JobStatus.DELIVERED
            )
            assert (
                sum(j.status == JobStatus.DEVELOPING for j in service.projects.tasks(project.id))
                == 8
            )
            assert service.result(project.id, [jobs[1].session_id])["commit"] == git(
                repo, "rev-parse", project.ref
            )
            assert (
                store.get_session_event(
                    journal_event_id("inbox/observation", jobs[1].runtime_id, "startup")
                )
                is None
            )
            for n in related:
                notice = store.get_session_event(
                    journal_event_id("inbox/observation", jobs[n].runtime_id, "startup")
                )
                assert notice is not None
                peers = json.loads(notice.data["content"])["sessions"]
                first = next(p for p in peers if p["session"] == jobs[1].session_id)
                assert first["declared_conflicts"][0]["risk"] == "may_break_existing_use"
        finally:
            stop.set()
            release_first.set()
            release_others.set()
            dispatch.result(timeout=120)


def test_second_cli_submits_while_first_worker_holds_writer(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projection, _ = initialization(repo, inline=True)
    assert projection["status"] == "active", projection
    p = projection["project_id"]
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    anchor = store.get_workspace(projection["source_workspace_id"])
    untrusted = anchor.effective_root / ".patchloop"
    untrusted.mkdir(exist_ok=True)
    (untrusted / "policy.json").write_text("invalid worker-controlled policy")
    entered = {name: Event() for name in ("A", "B")}
    release = {name: Event() for name in ("A", "B")}
    stop = Event()
    runtime = cli._session_runtime_service

    def scripted(services: cli.WorkspaceServices, task: Task) -> SessionService:
        label = task.goal.splitlines()[0]
        assert "Requested checks (argv)" in task.goal
        local_settings = Path(task.repository) / ".patchloop"
        local_settings.mkdir(exist_ok=True)
        (local_settings / "policy.json").write_text("invalid worker-controlled policy")

        class Model:
            name = "test-script"
            binding = task.execution.provider

            def complete(
                self, messages: list[ModelMessage], tools: list[ToolSpec]
            ) -> ModelResponse:
                result = Path(task.repository) / f"answer-{label}.txt"
                usage = ModelUsage(
                    input_tokens=40,
                    output_tokens=10,
                    cost_status="estimated",
                    input_tokens_reported=True,
                    output_tokens_reported=True,
                )
                if not result.exists():
                    return ModelResponse(
                        usage=usage,
                        tool_calls=[
                            ToolCall(
                                name="create_file",
                                arguments={"path": result.name, "content": label},
                            )
                        ],
                    )
                assert result.read_text() == label
                (result.parent / ".coverage").write_bytes(b"test output")
                entered[label].set()
                if not release[label].wait(480):
                    raise RuntimeError("test worker barrier timed out")
                return ModelResponse(content="Development finished", usage=usage)

        return runtime(services, task, provider=Model())

    monkeypatch.setattr(cli, "_session_runtime_service", scripted)
    run = ProjectRunner.run

    def foreground(runner: ProjectRunner, project_id: str) -> None:
        runner.interval = 0.05
        run(runner, project_id, stop)

    monkeypatch.setattr(ProjectRunner, "run", foreground)

    linked = repo.parent / "second checkout"
    git(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")

    def external_submit(label: str) -> dict[str, Any]:
        if label in {"A", "B"}:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "paraloop",
                    "session",
                    "--repo",
                    str(linked if label == "B" else repo),
                    "launch",
                    "--request-id",
                    label,
                    label,
                    "--",
                    sys.executable,
                    "verify-answer.py",
                    label,
                    f"answer-{label}.txt",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            return json.loads(result.stdout)
        spec = repo.parent / f"{label}.json"
        spec.write_text(
            json.dumps(
                {
                    "goal": label,
                    "plan_text": f"Implement {label}",
                    "checks": [[sys.executable, "verify-answer.py", label, f"answer-{label}.txt"]],
                }
            ),
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "paraloop",
                "project",
                "--repo",
                str(repo),
                "submit",
                p,
                "--request-id",
                label,
                "--spec",
                str(spec),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return json.loads(result.stdout)

    def wait_until(predicate: Callable[[], bool]) -> None:
        started = time.monotonic()
        progress_at = started
        observed = None
        while not predicate():
            tasks = store.projects.tasks(p)
            progress = tuple(
                (j.id, j.phase, j.status, j.approval_id, j.artifact_sha) for j in tasks
            )
            if progress != observed:
                observed = progress
                progress_at = time.monotonic()
            for job in tasks:
                assert job.status not in {
                    JobStatus.ATTENTION,
                    JobStatus.FAILED,
                    JobStatus.ENVIRONMENT_ERROR,
                }, (job.request_id, job.reason)
                if (
                    job.request_id != "Q"
                    and job.approval_id
                    and store.get_approval(job.approval_id).status == "pending"
                ):
                    ApprovalService(store).decide_current(
                        job.approval_id, approved=True, source="test"
                    )
            if dispatch.done():
                dispatch.result()
                assert predicate(), "dispatcher stopped before the requested boundary"
                return
            # Several separately approved Git operations can take over 90s on Windows.
            # Preserve the stall deadline and also bound total time if states oscillate.
            elapsed = time.monotonic()
            assert elapsed - progress_at < 90 and elapsed - started < 300, [
                (j.status, j.phase, j.reason) for j in tasks
            ]
            time.sleep(0.05)

    a = external_submit("A")
    show = CliRunner().invoke(app, ["session", "--repo", str(linked), "show", a["session_id"]])
    assert show.exit_code == 0 and json.loads(show.stdout)["status"] == "queued"
    assert command(repo, "result", "--branch", "demo/combined", expected=(11,))["commit"] is None
    with ThreadPoolExecutor(max_workers=1) as executor:
        dispatch = executor.submit(
            app,
            args=["project", "--repo", str(repo), "run", "--max-workers", "2"],
            standalone_mode=False,
        )
        try:
            wait_until(entered["A"].is_set)
            rival = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "paraloop",
                    "project",
                    "--repo",
                    str(repo),
                    "run",
                    p,
                    "--max-workers",
                    "1",
                ],
                capture_output=True,
                text=True,
                timeout=25,
            )
            assert rival.returncode == 12 and json.loads(rival.stdout)["status"] == "conflict"
            # A user's new commit advances HEAD while A still owns the old detached checkout.
            git(repo, "commit", "-qm", "user commit")
            user_head = git(repo, "rev-parse", "HEAD")
            user_index = (repo / ".git" / "index").read_bytes()
            resumed = command(
                repo, "init", "--checks", str(repo.parent / "checks.json"), "--sandbox", "local"
            )
            assert resumed["accepted_sha"] == projection["accepted_sha"]
            assert resumed["max_workers"] == 2
            q = external_submit("Q")
            wait_until(
                lambda: store.projects.task(p, q["project_task_id"]).status == JobStatus.WAITING
            )
            b = external_submit("B")
            wait_until(entered["B"].is_set)
            c = external_submit("C")
            assert command(repo, "status", p)["tasks"][-1]["status"] == "queued"
            with connect(store.path) as db:
                writers = db.execute(
                    "SELECT task_id,repository_path,session_id FROM workspace_leases "
                    "WHERE task_id IN (?,?)",
                    (a["runtime_task_id"], b["runtime_task_id"]),
                ).fetchall()
            writers = [
                r for r in writers if locking.occupied(locking.session_path(store.path, r[2]))
            ]
            assert {r[0] for r in writers} == {a["runtime_task_id"], b["runtime_task_id"]}
            assert len({r[1] for r in writers}) == 2
            assert command(repo, "cancel", p, c["project_task_id"])["status"] == "cancelled"
            command(repo, "cancel", p, q["project_task_id"])
            wait_until(
                lambda: store.projects.task(p, q["project_task_id"]).status == JobStatus.CANCELLED
            )
            release["B"].set()
            wait_until(
                lambda: store.projects.task(p, b["project_task_id"]).status == JobStatus.DELIVERED
            )
            assert a["session_id"] != b["session_id"]
            partial = command(linked, "result", "--session", b["session_id"])
            assert partial["commit"] == git(repo, "rev-parse", projection["ref"])
            assert (
                command(repo, "result", "--branch", "demo/combined", expected=(11,))["commit"]
                is None
            )
            assert "demo/combined" not in git(repo, "branch", "--list", "demo/combined")
            jobs = [j for j in command(repo, "status", p)["tasks"] if j["request_id"] in {"A", "B"}]
            assert jobs[0]["status"] == "developing" and jobs[1]["runtime_status"] == "completed"
            assert jobs[1]["delivery_sequence"] == jobs[1]["ready_sequence"] == 1
            artifact = jobs[1]["artifact_sha"]
            assert artifact == git(repo, "rev-parse", jobs[1]["input_ref"])
            assert jobs[1]["delivery_sha"] == artifact == git(repo, "rev-parse", projection["ref"])
            assert git(repo, "show", artifact + ":answer-B.txt") == "B"
            assert jobs[1]["artifact_kind"] == "changes"
            assert list(jobs[1]["artifact_manifest"]["paths"]) == ["answer-B.txt"]
            assert jobs[1]["artifact_manifest"]["excluded_paths"] == [".coverage"]
            assert (
                ".coverage" not in git(repo, "ls-tree", "-r", "--name-only", artifact).splitlines()
            )
            assert len(jobs[1]["artifact_manifest"]["verification_ids"]) == 1
            for row in jobs[:2]:
                worktree = Path(row["effective_root"])
                assert (worktree / f"answer-{row['request_id']}.txt").read_text() == row[
                    "request_id"
                ]
                assert (worktree / "tracked.txt").read_bytes() == b"initial\n"
                assert not (worktree / "local-plan.md").exists()
                assert row["start_sha"] == projection["accepted_sha"]
                assert git(worktree, "rev-parse", "HEAD") == (
                    row["artifact_sha"] or row["start_sha"]
                )
                assert (store.path.parent / "traces" / (row["runtime_task_id"] + ".jsonl")).exists()
            assert not (repo / "answer-B.txt").exists()
            interrupted = Event()
            transition = ProjectStore.transition

            def stop_at_result(
                db: ProjectStore, lease: Dispatcher, job: ProjectTask, **changes: Any
            ) -> ProjectTask:
                if (
                    job.request_id == "A"
                    and changes.get("status") == JobStatus.FREEZING
                    and (not interrupted.is_set() or stop.is_set())
                ):
                    stop.set()
                    interrupted.set()
                    raise ProjectConflict("simulated exit before recording the runtime outcome")
                return transition(db, lease, job, **changes)

            monkeypatch.setattr(ProjectStore, "transition", stop_at_result)
            release["A"].set()
            assert interrupted.wait(30)
            dispatch.result(timeout=30)
            assert store.get_task(a["runtime_task_id"]).status == "completed"
            assert store.projects.task(p, a["project_task_id"]).status == JobStatus.DEVELOPING
            attempts = store.list_executions(a["runtime_task_id"])
            pinned = Event()

            def stop_after_pin(
                db: ProjectStore, lease: Dispatcher, job: ProjectTask, **changes: Any
            ) -> ProjectTask:
                if job.request_id == "A" and changes.get("status") == JobStatus.READY:
                    stop.set()
                    pinned.set()
                    raise ProjectConflict("simulated exit after Git pin before recording artifact")
                return transition(db, lease, job, **changes)

            monkeypatch.setattr(ProjectStore, "transition", stop_after_pin)
            stop.clear()
            dispatch = executor.submit(
                app, args=["project", "--repo", str(repo), "run", p], standalone_mode=False
            )
            wait_until(pinned.is_set)
            dispatch.result(timeout=30)
            recorded = store.projects.task(p, a["project_task_id"])
            assert recorded.status == JobStatus.FREEZING and recorded.artifact_sha is None
            assert store.get_task(recorded.freeze_id).status == "completed"
            assert recorded.manifest and recorded.manifest.plan_id
            sha = git(repo, "rev-parse", recorded.input_ref)
            assert store.get_commit_plan(recorded.manifest.plan_id).commit_revision == sha
            before = store.list_effects(recorded.freeze_id)
            assert sorted(e.tool_name for e in before if e.status == "succeeded") == [
                "workspace.commit",
                "workspace.pin_project_input",
                "workspace.verify",
            ]
            monkeypatch.setattr(ProjectStore, "transition", transition)
            published = Event()
            finish = DeliveryStore.finish

            def crash_after_git(
                db: DeliveryStore, lease: Dispatcher, attempt: Any, actual: str | None
            ) -> ProjectTask:
                stop.set()
                published.set()
                raise ProjectConflict("simulated exit after settling the Git publication")

            monkeypatch.setattr(DeliveryStore, "finish", crash_after_git)
            stop.clear()
            dispatch = executor.submit(
                app, args=["project", "--repo", str(repo), "run", p], standalone_mode=False
            )
            wait_until(published.is_set)
            dispatch.result(timeout=30)
            pending = command(repo, "status", p)
            assert pending["accepted_sha"] == artifact and pending["delivery_sequence"] == 1
            settled_head = git(repo, "rev-parse", projection["ref"])
            assert settled_head != artifact and pending["publishing_attempt"]
            candidate_task = "workspace-maintenance-verify-" + pending["publishing_attempt"]
            settled_effects = store.list_effects(candidate_task)
            monkeypatch.setattr(DeliveryStore, "finish", finish)
            stop.clear()
            dispatch = executor.submit(
                app, args=["project", "--repo", str(repo), "run", p], standalone_mode=False
            )
            wait_until(
                lambda: store.projects.task(p, a["project_task_id"]).status == JobStatus.DELIVERED
            )
            assert store.list_effects(candidate_task) == settled_effects
            assert store.projects.task(p, recorded.id).artifact_sha == sha
            assert store.list_effects(recorded.freeze_id) == before
            assert store.list_executions(a["runtime_task_id"]) == attempts
            status = command(repo, "status", p)
            assert status["delivery_sequence"] == 2
            assert status["accepted_sha"] == git(repo, "rev-parse", projection["ref"])
            assert git(repo, "show", "-s", "--format=%P", status["accepted_sha"]).split() == [
                artifact,
                sha,
            ]
            combined = next(j for j in status["tasks"] if j["request_id"] == "A")[
                "integration_attempts"
            ][-1]
            assert [s["owner"] for s in combined["sources"]] == [
                p,
                b["project_task_id"],
                a["project_task_id"],
            ]
            assert len(combined["results"]) == 2
            assert all(
                r["head"] == status["accepted_sha"]
                and r["returncode"] == 0
                and r["sandbox_backend"] == "local"
                for r in combined["results"]
            )
            handed_off = command(linked, "result", "--branch", "demo/combined")
            assert (
                handed_off["status"] == "delivered"
                and handed_off["commit"] == status["accepted_sha"]
            )
            assert {s["session_id"] for s in handed_off["sessions"]} == {
                a["session_id"],
                b["session_id"],
            }
            assert command(repo, "result", "--branch", "demo/combined") == handed_off
            assert git(repo, "rev-parse", "refs/heads/demo/combined") == status["accepted_sha"]
            current_branch = git(repo, "branch", "--show-current")
            assert (
                command(repo, "result", "--branch", current_branch, expected=(1,))["status"]
                == "error"
            )
            checkout = repo.parent / "independent-review"
            git(
                repo,
                "worktree",
                "add",
                "--quiet",
                "--detach",
                str(checkout),
                "demo/combined",
            )
            assert (checkout / "tracked.txt").read_bytes() == b"initial\n"
            for name in ("A", "B"):
                assert (checkout / f"answer-{name}.txt").read_text() == name
            assert git(repo, "rev-parse", "HEAD") == user_head
            assert (repo / ".git" / "index").read_bytes() == user_index
            # Losing the anchor's marker blocks fresh work before any runtime task starts.
            assert anchor.worktree_git_dir is not None
            (anchor.worktree_git_dir / "patchloop-owner").write_text("different owner")
            d = external_submit("D")
            deadline = time.monotonic() + 30
            while store.projects.task(p, d["project_task_id"]).status != JobStatus.ATTENTION:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            failed = command(repo, "status", p)["tasks"][-1]
            assert "ownership" in failed["reason"] and failed["runtime_status"] is None
        finally:
            release["A"].set()
            release["B"].set()
            stop.set()
            dispatch.result(timeout=45)


def test_later_session_gets_one_startup_observation_and_resumes_past_step_twenty(
    repo: Path,
) -> None:
    (repo / "numbers.txt").write_text("".join(f"{n}\n" for n in range(25)))
    git(repo, "add", "numbers.txt")
    git(repo, "commit", "-qm", "numbered fixture", "--", "numbers.txt")
    profile = Path(__file__).resolve().parents[2] / "benchmarks/repository_task_budget.json"
    info, _ = initialization(repo, [], task_budget=profile)
    store = SQLiteStore(repo / ".patchloop/patchloop.db")
    service = ProjectService(store)
    project = service.projects.get(info["project_id"])
    assert project.task_budget == TaskBudget.for_new_task(**json.loads(profile.read_bytes()))
    assert info["task_budget"]["max_steps"] == 300
    assert command(repo, "init", "--sandbox", "local")["task_budget"] == info["task_budget"]
    approvals = ApprovalService(store)
    lease = service.projects.acquire(project.id, "startup-test", 1800)
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=10,
        cost_status="estimated",
        input_tokens_reported=True,
        output_tokens_reported=True,
    )
    done = ModelResponse(content="Done", usage=usage)
    first = service.projects.submit(project.id, "A", TaskSpec(goal="Rename reports"))
    second = service.projects.submit(project.id, "B", TaskSpec(goal="Add export"))

    class Worker(FakeProvider):
        binding = project.execution.provider

    first_model = Worker([done])
    second_model = Worker(
        [
            ModelResponse(
                usage=usage,
                tool_calls=[
                    ToolCall(name="create_file", arguments={"path": "b.txt", "content": "export"})
                ],
            ),
            *(
                ModelResponse(
                    usage=usage,
                    tool_calls=[
                        ToolCall(
                            name="read_file",
                            arguments={"path": "numbers.txt", "start_line": n, "end_line": n},
                        )
                    ],
                )
                for n in range(1, 21)
            ),
            done,
        ]
    )

    def drive(job: ProjectTask, model: FakeProvider, excluded: set[str]) -> ProjectTask:
        # Reopen the database and rebuild the runtime on every approval.
        fresh = ProjectService(SQLiteStore(store.path))
        worker = ProjectRunner(
            fresh,
            lambda task: cli._session_runtime_service(
                cli.WorkspaceServices(repo), task, provider=model
            ),
        )
        claim = fresh.projects.claim(lease, excluded)
        assert claim and claim.id == job.id
        worker._drive(lease, fresh.projects.get(project.id), claim)
        return fresh.projects.task(project.id, job.id)

    third = None
    for job, model in ((first, first_model), (second, second_model)):
        for _ in range(6):
            excluded = {
                other.id for other in service.projects.tasks(project.id) if other.id != job.id
            }
            state = drive(job, model, excluded)
            if state.status == JobStatus.FREEZING:
                break
            assert state.status == JobStatus.WAITING and state.approval_id, state.reason
            if job == second and second_model.requests and third is None:
                third = service.projects.submit(project.id, "C", TaskSpec(goal="Later feature"))
            approvals.decide_current(state.approval_id, approved=True, source="test")
        else:
            pytest.fail("worker never completed development")

    assert len(first_model.requests) == 1 and len(second_model.requests) == 22
    assert store.get_task(second.runtime_id).budget == project.task_budget
    assert store.get_task(second.runtime_id).goal == second.spec.goal
    assert third is not None
    first_messages, tools = first_model.requests[0]
    assert all("parallel_startup" not in msg.content for msg in first_messages)
    solo = SessionService(store)
    session = solo.create(str(repo))
    ordinary = solo.start_task(session.id, first.spec.goal, execution=project.execution)
    assert ordinary.budget == TaskBudget.for_new_task()
    ordinary_model = Worker([done])
    cli._session_runtime_service(
        cli.WorkspaceServices(repo), ordinary, provider=ordinary_model
    ).resume(session.id)
    assert tools == ordinary_model.requests[0][1]
    assert not any(t.name == "declare_behavior_check" for t in tools)
    for messages in (first_messages, second_model.requests[0][0]):
        assert [m.role for m in messages if ACCEPTANCE_TEST_GUIDANCE in m.content] == ["system"]
    assert all(ACCEPTANCE_TEST_GUIDANCE not in m.content for m in ordinary_model.requests[0][0])
    assert not any(
        t.name in {"coordinate_task", "respond_interface", "apply_shared_work"} for t in tools
    )
    for messages, exposed in second_model.requests:
        assert exposed == tools
        notices = [m for m in messages if '"type": "parallel_startup"' in m.content]
        assert len(notices) == 1
        assert notices[0].role in {"user", "tool_context"}
        peers = json.loads(notices[0].content)["sessions"]
        assert [p["session"] for p in peers] == [first.session_id]
    events = store.list_events(second.session_id)
    notice = store.get_session_event(
        journal_event_id("inbox/observation", second.runtime_id, "startup")
    )
    assert notice is not None
    assert (
        sum(e.type == "input/admitted" and e.data.get("event_id") == notice.id for e in events) == 1
    )
    assert (
        store.get_session_event(journal_event_id("inbox/observation", first.runtime_id, "startup"))
        is None
    )
    assert not store.pending_step_messages(second.runtime_id, 289)
    (reminder,) = store.pending_step_messages(second.runtime_id, 290)
    assert "at most 10 of 300 model steps" in reminder.data["content"]
    assert not store.pending_step_messages(ordinary.id, ordinary.budget.max_steps - 1)
    service.projects.release(lease)


@pytest.mark.parametrize(("limit", "finishes"), [(20, True), (3, False)])
def test_worker_handoff_step_reminder_survives_approval_and_keeps_the_hard_limit(
    repo: Path, limit: int, finishes: bool
) -> None:
    (repo / "lines").write_text("".join(f"{n}\n" for n in range(limit)))
    git(repo, "add", "lines")
    git(repo, "commit", "-qm", "numbered lines", "--", "lines")
    budget = repo.parent / "budget.json"
    budget.write_text(json.dumps({"max_steps": limit}))
    info, _ = initialization(repo, [], coordination="off", task_budget=budget)
    db = repo / ".patchloop/patchloop.db"
    service = ProjectService(SQLiteStore(db))
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "reminder-test", 600)
    job = service.projects.submit(project.id, "worker", TaskSpec(goal="Save the last line"))

    class Worker(FakeProvider):
        binding = project.execution.provider

    before_notice = 18 if finishes else 2
    calls = [
        ToolCall(name="read_file", arguments={"path": "lines", "start_line": n, "end_line": n})
        for n in range(1, before_notice + 1)
    ]
    calls.append(ToolCall(name="create_file", arguments={"path": "answer.txt", "content": "ok"}))
    replies = [ModelResponse(tool_calls=[call]) for call in calls]
    if finishes:
        replies.append(ModelResponse(content="Wrote the requested file."))
    model = Worker(replies)
    edit_approved = False
    for _ in range(6):
        service = ProjectService(SQLiteStore(db))
        runner = ProjectRunner(
            service,
            lambda task: cli._session_runtime_service(
                cli.WorkspaceServices(repo), task, provider=model
            ),
        )
        claim = service.projects.claim(lease, set())
        assert claim and claim.id == job.id
        runner._drive(lease, project, claim)
        job = service.projects.task(project.id, job.id)
        if job.status != JobStatus.WAITING:
            break
        assert job.approval_id
        approval = service.store.get_approval(job.approval_id)
        if service.store.get_effect(approval.effect_id).tool_name == "create_file":
            assert len(model.requests) == before_notice + 1
            edit_approved = True
        ApprovalService(service.store).decide_current(approval.id, approved=True, source="test")

    assert edit_approved and len(model.requests) == limit
    assert job.status == (JobStatus.FREEZING if finishes else JobStatus.FAILED), job.reason
    if not finishes:
        assert job.reason == f"step budget exceeded ({limit})"
    for index, (messages, tools) in enumerate(model.requests):
        notices = [m for m in messages if m.content.startswith("Step budget reminder.")]
        assert len(notices) == int(index >= before_notice)
        if notices:
            assert notices[0].wire_message().role == "user"
            assert f"at most {limit - before_notice} of {limit}" in notices[0].content
            assert any(t.name == "create_file" for t in tools)
    events = service.store.list_events(job.session_id)
    (notice,) = [e for e in events if e.data.get("content", "").startswith("Step budget reminder.")]
    assert [
        e.data["step"]
        for e in events
        if e.type == "input/admitted" and e.data.get("event_id") == notice.id
    ] == [before_notice]
    service.projects.release(lease)


@pytest.mark.parametrize("coordination", [None, "off"])
def test_live_text_conflict_reaches_later_writer_once_across_approval(
    repo: Path, coordination: str | None
) -> None:
    info, _ = initialization(repo, [], coordination=coordination)
    store = SQLiteStore(repo / ".patchloop/patchloop.db")
    service = ProjectService(store)
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "conflict-reminder", 1800)
    jobs = [
        service.projects.submit(project.id, label, TaskSpec(goal=label)) for label in ("A", "B")
    ]

    class Worker(FakeProvider):
        binding = project.execution.provider

    def worker(label: str) -> Worker:
        def call(name: str, **arguments: str) -> ModelResponse:
            return ModelResponse(tool_calls=[ToolCall(name=name, arguments=arguments)])

        return Worker(
            [
                call("read_file", path="tracked.txt"),
                call("replace_text", path="tracked.txt", old_text="initial", new_text=label),
                call("create_file", path=f"{label}.txt", content=label),
                call("read_file", path="tracked.txt"),
                ModelResponse(content="Done"),
            ]
        )

    def advance(job: ProjectTask, model: Worker) -> ProjectTask:
        if job.approval_id:
            ApprovalService(store).decide_current(job.approval_id, approved=True, source="test")
        fresh = ProjectService(SQLiteStore(store.path))
        runner = ProjectRunner(
            fresh,
            lambda task: cli._session_runtime_service(
                cli.WorkspaceServices(repo), task, provider=model
            ),
        )
        claim = fresh.projects.claim(lease, {other.id for other in jobs if job.id != other.id})
        assert claim and claim.id == job.id
        runner._drive(lease, project, claim)
        return fresh.projects.task(project.id, job.id)

    # B starts later but writes the shared file first. Hold it live at its next write approval.
    a, b = jobs
    early, late = worker("B"), worker("A")
    for _ in range(6):
        b = advance(b, early)
        assert b.status == JobStatus.WAITING and b.approval_id, b.reason
        spaces = store.list_workspaces(b.session_id)
        if spaces and (spaces[0].effective_root / "tracked.txt").read_text().strip() == "B":
            break
    else:
        pytest.fail("first writer never produced its tracked edit")
    for _ in range(7):
        a = advance(a, late)
        if a.status == JobStatus.FREEZING:
            break
        assert a.status == JobStatus.WAITING and a.approval_id, a.reason
    assert a.status == JobStatus.FREEZING
    for model, job, expected in ((early, b, False), (late, a, coordination != "off")):
        events = store.list_events(job.session_id)
        notices = [e for e in events if e.type == "project/text_advisory"]
        assert len(notices) == int(expected)
        seen = [
            [m for m in messages if '"parallel_text_conflict"' in m.content]
            for messages, _ in model.requests
        ]
        assert all(len(matches) <= 1 for matches in seen)
        assert bool(seen[-1]) == expected
        if expected:
            # Providers that lack a tool-context role project advisory data as a user message.
            assert not seen[0] and seen[-1][0].role in {"user", "tool_context"}
            data = json.loads(seen[-1][0].content)
            assert data["path"] == "tracked.txt"
            assert data["excerpt"].splitlines() == [
                "first writer",
                "B",
                "common base",
                "initial",
                "later writer",
                "A",
            ]
            assert (
                sum(
                    e.type == "input/admitted" and e.data.get("event_id") == notices[0].id
                    for e in events
                )
                == 1
            )
            admissions = service.projects.admitted_text_conflicts(job.runtime_id)
            assert set(admissions) == {notices[0].data["issue"]}
            _, recovered = store.admitted_step_sources(
                job.runtime_id, next(iter(admissions.values()))
            )
            assert [event.id for event in recovered if event.type == "project/text_advisory"] == [
                notices[0].id
            ]
    service.projects.release(lease)


def finish_worker(
    service: ProjectService,
    lease: Dispatcher,
    project: Project,
    label: str,
    checks: tuple[tuple[str, ...], ...],
    *,
    write: bool = False,
    change: tuple[str, str] | None = None,
    repair: ProjectTask | None = None,
    edit: ToolCall | None = None,
    submitted: ProjectTask | None = None,
    at_edit_approval: Callable[[ProjectTask], None] | None = None,
    calls: tuple[ToolCall, ...] = (),
    review_calls: tuple[ToolCall, ...] | None = None,
    second_review_calls: tuple[ToolCall, ...] | None = None,
    final_reply: str = "Done",
    sandbox: DockerSandbox | None = None,
) -> tuple[ProjectRunner, ProjectTask]:
    """Stop at the actual development/freeze boundary without a polling thread."""
    services = cli.WorkspaceServices(project.repository)
    usage = ModelUsage(
        input_tokens=20,
        output_tokens=8,
        cost_status="estimated",
        input_tokens_reported=True,
        output_tokens_reported=True,
    )
    responses = []
    if edit:
        responses.append(ModelResponse(usage=usage, tool_calls=[edit]))
    elif write or change:
        path, content = change or ("answer.txt", label)
        responses.append(
            ModelResponse(
                usage=usage,
                tool_calls=[
                    ToolCall(name="create_file", arguments={"path": path, "content": content})
                ],
            )
        )
    responses.extend(ModelResponse(usage=usage, tool_calls=[call]) for call in calls)
    responses.append(ModelResponse(content=final_reply, usage=usage))
    for correction in (review_calls, second_review_calls):
        if correction is not None:
            responses.extend(ModelResponse(usage=usage, tool_calls=[call]) for call in correction)
            responses.append(ModelResponse(content=final_reply, usage=usage))

    class Model(FakeProvider):
        binding = project.execution.provider
        retried_edit = False

        def complete(self, messages: list[ModelMessage], tools: list[ToolSpec]) -> ModelResponse:
            # Mid-approval user input can supersede the proposed edit. The scripted
            # worker inspects its worktree and issues a fresh call for the amended request.
            if submitted and change and self.requests and not self.retried_edit:
                (handle,) = service.store.list_workspaces(submitted.session_id)
                if not (handle.effective_root / change[0]).exists():
                    self.retried_edit = True
                    return ModelResponse(
                        usage=usage,
                        tool_calls=[
                            ToolCall(
                                name="create_file",
                                arguments={"path": change[0], "content": change[1]},
                            )
                        ],
                    )
            return super().complete(messages, tools)

    model = Model(responses)
    runner = ProjectRunner(
        service,
        lambda task: cli._session_runtime_service(
            services, task, provider=model, docker_sandbox=sandbox
        ),
    )
    job = (
        repair
        or submitted
        or service.projects.submit(
            project.id, label.replace(" ", "-"), TaskSpec(goal=label, checks=checks)
        )
    )
    for _ in range(8 + len(calls) + len(review_calls or ()) + len(second_review_calls or ())):
        service.projects.renew(lease, 600)
        others = (
            {other.id for other in service.projects.tasks(project.id) if other.id != job.id}
            if submitted
            else set()
        )
        claim = service.projects.claim(lease, others)
        assert claim and claim.id == job.id
        runner._drive(lease, project, claim)
        job = service.projects.task(project.id, job.id)
        if job.status == JobStatus.FREEZING:
            return runner, job
        assert job.status == JobStatus.WAITING and job.approval_id, job.reason
        if (
            at_edit_approval
            and service.store.get_effect(
                service.store.get_approval(job.approval_id).effect_id
            ).tool_name
            == "create_file"
        ):
            at_edit_approval(job)
            at_edit_approval = None
        ApprovalService(service.store).decide_current(job.approval_id, approved=True, source="test")
    pytest.fail("worker did not finish")


def test_worker_receives_registration_feedback_and_retries_before_delivery(repo, monkeypatch):
    info, _ = initialization(repo, [], behavior_acceptance="worker_v1")
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    goal = "Read the initial text"
    path = "test_public_text.py"
    argv = ["python", "-m", "pytest", "-q", path]
    example = {
        "requirement": goal,
        "entries": ["file:tracked.txt"],
        "expected": "initial",
        "test_path": path,
        "command": argv,
    }
    tool = "declare_behavior_check"
    wrapped = ToolCall(
        name=tool,
        arguments={
            "example": {
                **example,
                "command": [
                    "sh",
                    "-c",
                    " ".join(argv),
                ],
            }
        },
    )
    premature = ToolCall(name=tool, arguments={"example": example})
    launcher = ToolCall(
        name=tool, arguments={"example": {**example, "command": ["yarn", "test", path]}}
    )
    run = ToolCall(name="run_tests", arguments={"command": argv})
    corrected = ToolCall(
        name=tool, arguments={"example": {k: v for k, v in example.items() if k != "command"}}
    )
    feedback = {}
    complete = FakeProvider.complete

    def observe(self, messages, tools):
        guidance = [m for m in messages if ACCEPTANCE_TEST_GUIDANCE in m.content]
        assert [m.role for m in guidance] == ["system"]
        if not self.requests:
            registration = next(spec for spec in tools if spec.name == tool)
            assert ACCEPTANCE_TEST_GUIDANCE not in registration.model_dump_json()
        for message in messages:
            if message.role == "tool" and message.tool_call_id in (
                wrapped.id,
                launcher.id,
                premature.id,
            ):
                feedback.setdefault(message.tool_call_id, message.content)
            if message.role == "user" and "Behavior handoff correction" in message.content:
                feedback[message.content] = message.content
        response = complete(self, messages, tools)
        if response.tool_calls and response.tool_calls[0].id == corrected.id:
            (worker,) = service.projects.tasks(project.id)
            ref = next(
                entry.ref
                for entry in service.store.list_task_history(worker.runtime_id, kind="tool_result")
                if entry.call_id == run.id
            )
            response = response.model_copy(
                update={
                    "tool_calls": [
                        corrected.model_copy(
                            update={"arguments": {**corrected.arguments, "run_ref": ref}}
                        )
                    ]
                }
            )
        return response

    monkeypatch.setattr(FakeProvider, "complete", observe)
    runner, job = finish_worker(
        service,
        lease,
        project,
        goal,
        (),
        change=(
            path,
            "from pathlib import Path\ndef test_text():\n"
            "    assert Path('tracked.txt').read_text().strip() == 'initial'\n",
        ),
        calls=(wrapped,),
        review_calls=(launcher,),
        second_review_calls=(premature, run, corrected),
    )
    assert "example.command" in feedback[wrapped.id]
    assert "direct test runner" in feedback[wrapped.id]
    assert "call declare_behavior_check again" in feedback[wrapped.id]
    assert "choose_alternative" not in feedback[wrapped.id]
    assert "yarn launcher" in feedback[launcher.id]
    assert any("1/2" in k and "Shell-wrapped" in k for k in feedback)
    assert any("2/2" in k and "yarn launcher" in k for k in feedback)
    assert "run this exact argv and workdir first" in feedback[premature.id]
    assert "call declare_behavior_check again" in feedback[premature.id]
    job = advance_freeze(runner, lease, project, job)
    assert job.status == JobStatus.READY, job.reason
    (saved,) = job.manifest.behaviors
    assert saved.observation.status == "passed" and saved.observation.call_id == run.id
    assert advance_delivery(service, lease, job).status == JobStatus.DELIVERED
    service.projects.release(lease)


def test_worker_acceptance_replays_both_workers_and_requires_a_combined_public_call(repo):
    api = (
        "import json\nfrom pathlib import Path\n"
        "def replay(name, forget=False):\n"
        "    handler = json.loads(Path('commands.json').read_text())[name]\n"
        "    if forget and handler == 'replay' and Path('forget.enabled').exists():\n"
        "        return 'cleared'\n"
        "    return 'replayed'\n"
    )
    (repo / "public_api.py").write_text(api)
    (repo / "commands.json").write_text('{"repeat-command":"replay"}')
    git(repo, "add", "public_api.py", "commands.json")
    git(repo, "commit", "-qm", "public command registry", "--", "public_api.py", "commands.json")
    info, _ = initialization(repo, [], behavior_acceptance="worker_v1")
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = store.projects.get(info["project_id"])
    assert project.behavior_acceptance == info["behavior_acceptance"] == "worker_v1"
    reopened = command(repo, "init", "--sandbox", "local")
    assert reopened["project_id"] == project.id and reopened["behavior_acceptance"] == "worker_v1"
    lease = service.projects.acquire(project.id, "test", 600)

    def behavior_calls(goal, filename, assertion, entries, *, joint=None):
        argv = ["python", "-m", "pytest", "-q", filename]
        return (
            ToolCall(
                name="create_file",
                arguments={
                    "path": filename,
                    "content": (
                        "from public_api import replay\n\ndef test_public_behavior():\n"
                        f"    assert {assertion}\n"
                    ),
                },
            ),
            ToolCall(name="run_tests", arguments={"command": argv}),
            ToolCall(
                name="declare_behavior_check",
                arguments={
                    "example": {
                        "requirement": goal,
                        "expected": assertion,
                        "entries": entries,
                        "test_path": filename,
                        "command": argv,
                        "joint_entry": joint,
                    }
                },
            ),
        )

    b_goal = "Clear history after one-shot replay"
    a_goal = "Expose the renamed replay command"
    old, new = "command:repeat-command", "command:cmd-repeat-last"
    runner, b = finish_worker(
        service,
        lease,
        project,
        b_goal,
        (),
        change=("forget.enabled", "on"),
        calls=behavior_calls(
            b_goal, "test_forget.py", "replay('repeat-command', forget=True) == 'cleared'", [old]
        ),
    )
    b = advance_freeze(runner, lease, project, b)
    assert b.status == JobStatus.READY, b.reason
    assert b.manifest.behaviors[0].observation.status == "passed"
    runner, a = finish_worker(
        service,
        lease,
        project,
        a_goal,
        (),
        edit=ToolCall(
            name="write_file",
            arguments={
                "path": "commands.json",
                "content": '{"repeat-command":"replay","cmd-repeat-last":"v2"}',
            },
        ),
        calls=behavior_calls(
            a_goal, "test_rename.py", "replay('cmd-repeat-last') == 'replayed'", [old, new]
        ),
    )
    a = advance_freeze(runner, lease, project, a)
    assert a.status == JobStatus.READY, a.reason
    b = advance_delivery(service, lease, b)
    assert b.status == JobStatus.DELIVERED, b.reason
    a = advance_delivery(service, lease, a)
    assert a.status == JobStatus.REWORK, a.reason
    initial = service.deliveries.history(a.id)[-1]
    assert initial.failure_kind == "joint_check_required" and len(initial.verification_ids) == 2
    assert initial.candidate_sha and initial.expected_sha == b.delivery_sha
    repair = service.projects.task(project.id, a.repair_job_id)
    assert old in repair.spec.plan_text and b_goal in repair.spec.plan_text
    create_joint, run_joint, declare_joint = behavior_calls(
        b_goal,
        "test_joint.py",
        "replay('cmd-repeat-last', forget=True) == 'cleared'",
        [old, new],
        joint=old,
    )
    fix_joint = ToolCall(
        name="write_file",
        arguments={
            "path": "commands.json",
            "content": '{"repeat-command":"replay","cmd-repeat-last":"replay"}',
        },
    )
    rerun_joint = ToolCall(name=run_joint.name, arguments=run_joint.arguments)
    runner, repair = finish_worker(
        service,
        lease,
        project,
        a_goal,
        (),
        repair=repair,
        calls=(create_joint, run_joint, fix_joint, rerun_joint, declare_joint),
    )
    joint_runs = {
        c.id: r.validation.exit_code
        for c, r in store.list_committed_tool_calls(repair.runtime_id)
        if c.name == "run_tests" and r.validation
    }
    assert joint_runs == {run_joint.id: 1, rerun_joint.id: 0}
    repair = advance_freeze(runner, lease, project, repair)
    assert repair.status == JobStatus.READY, repair.reason
    waiting = advance_delivery(service, lease, a, before_publish=True)
    assert waiting.status == JobStatus.WAITING, waiting.reason
    before = service.deliveries.history(a.id)[-1]
    assert len(before.verification_ids) == len(before.behaviors) == 3
    ApprovalService(store).decide_current(waiting.approval_id, approved=True, source="test")
    delivered = advance_delivery(ProjectService(SQLiteStore(store.path)), lease, waiting)
    assert delivered.status == JobStatus.DELIVERED, delivered.reason
    after = service.deliveries.history(a.id)[-1]
    assert after.verification_ids == before.verification_ids
    assert len({s.identity for s in after.behaviors}) == 3
    checks = service._candidate_checks(after, [b, delivered])
    assert all(check["status"] == "passed" for check in checks["behavior_checks"])
    assert not checks["missing_combined_entries"]
    assert service.git.project_head(repo, project.id) == after.candidate_sha
    service.projects.release(lease)


@pytest.mark.parametrize("recover", [False, True], ids=["blocked", "public-test"])
def test_unverified_worker_can_recover_or_hand_off_a_candidate(repo, recover):
    goal = "Expose the greeting as public output"
    (repo / "public_api.py").write_text("def greeting():\n    return 'hello'\n")
    git(repo, "add", "public_api.py")
    git(repo, "commit", "-qm", "existing public greeting", "--", "public_api.py")
    argv = ["python", "-m", "pytest", "-q", "test_greeting.py"]
    review_calls = (
        (
            ToolCall(
                name="create_file",
                arguments={
                    "path": "test_greeting.py",
                    "content": (
                        "from public_api import greeting\n\ndef test_greeting():\n"
                        "    assert greeting() == 'hello'\n"
                    ),
                },
            ),
            ToolCall(name="run_tests", arguments={"command": argv}),
            ToolCall(
                name="declare_behavior_check",
                arguments={
                    "example": {
                        "requirement": goal,
                        "expected": "hello",
                        "entries": ["api:greeting"],
                        "test_path": "test_greeting.py",
                        "command": argv,
                    }
                },
            ),
        )
        if recover
        else ()
    )
    info, _ = initialization(repo, [], behavior_acceptance="worker_v1")
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = store.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    runner, job = finish_worker(
        service,
        lease,
        project,
        goal,
        (),
        calls=(
            ToolCall(
                name="declare_behavior_check",
                arguments={"blocked_reason": "missing browser fixture"},
            ),
        ),
        review_calls=review_calls,
        second_review_calls=None if recover else (),
    )
    job = advance_freeze(runner, lease, project, job)
    if recover:
        assert job.status == JobStatus.READY, job.reason
        assert job.manifest.behaviors[0].observation.status == "passed"
    else:
        assert job.status == JobStatus.READY and job.artifact_sha
        assert job.manifest.behaviors[0].observation.status == "unverified"
        job = advance_delivery(service, lease, job)
        assert job.status == JobStatus.ATTENTION and "missing browser fixture" in job.reason
        checks = service.result(project.id, [job.session_id])["sessions"][0]["candidate_checks"]
        assert checks["candidate_sha"] == job.artifact_sha
        assert checks["behavior_gaps"][job.id]["local_status"] == "unverified"
    assert service.git.project_head(repo, project.id) == project.accepted_sha
    service.projects.release(lease)


def test_incomplete_candidate_keeps_code_and_rechecks_the_next_delivered_worker(repo):
    info, _ = initialization(repo, [], behavior_acceptance="worker_v1")
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    path = "test_draft.py"
    runner, a = finish_worker(
        service,
        lease,
        project,
        "Include the draft",
        (),
        change=("draft.txt", "A"),
        calls=(
            ToolCall(
                name="create_file",
                arguments={
                    "path": path,
                    "content": "from pathlib import Path\ndef test_draft():\n"
                    "    assert Path('draft.txt').exists()\n",
                },
            ),
        ),
        review_calls=(),
        second_review_calls=(),
    )
    a = advance_freeze(runner, lease, project, a)
    assert a.status == JobStatus.READY and a.artifact_sha
    assert git(repo, "show", f"{a.input_ref}:draft.txt") == "A"
    assert git(repo, "show", f"{a.input_ref}:{path}").startswith("from pathlib")
    a = advance_delivery(service, lease, a)
    assert a.status == JobStatus.ATTENTION and service.deliveries.claim(lease) is None
    goal = "Include the checked change"
    target = "test_peer.py"
    runner, b = finish_worker(
        service,
        lease,
        project,
        goal,
        (),
        change=("peer.txt", "B"),
        calls=(
            ToolCall(
                name="create_file",
                arguments={
                    "path": target,
                    "content": "from pathlib import Path\ndef test_peer():\n"
                    "    assert Path('peer.txt').read_text() == 'B'\n",
                },
            ),
            ToolCall(
                name="run_tests", arguments={"command": ["python", "-m", "pytest", "-q", target]}
            ),
            ToolCall(
                name="declare_behavior_check",
                arguments={
                    "example": {
                        "requirement": goal,
                        "entries": ["peer"],
                        "expected": "B",
                        "test_path": target,
                    }
                },
            ),
        ),
    )
    b = advance_delivery(service, lease, advance_freeze(runner, lease, project, b))
    assert b.status == JobStatus.DELIVERED, b.reason
    a = advance_delivery(service, lease, a)
    result = service.result(project.id, [a.session_id, b.session_id])
    current = result["sessions"][0]["candidate_checks"]
    assert result["status"] == "needs_attention" and result["commit"] is None
    assert current["failure_kind"] == "behavior_handoff_incomplete"
    assert current["behavior_gaps"][a.id]["local_status"] == "unverified"
    assert [(item["owner"], item["status"]) for item in current["behavior_checks"]] == [
        (b.id, "passed")
    ]
    sha = current["candidate_sha"]
    assert (
        git(repo, "show", f"{sha}:draft.txt") == "A" and git(repo, "show", f"{sha}:peer.txt") == "B"
    )
    assert service.git.project_head(repo, project.id) == b.delivery_sha != sha
    assert service.deliveries.claim(lease) is None
    service.projects.release(lease)


def test_clean_candidate_reproduces_a_delivered_workers_broken_behavior(repo):
    tests = {
        "label.txt": "Room avatar",
        "test_label.py": (
            "from pathlib import Path\ndef test_label():\n"
            "    assert Path('label.txt').read_text() == 'Room avatar'\n"
        ),
        "test_picture.py": (
            "from pathlib import Path\ndef test_picture():\n"
            "    assert Path('picture.svg').read_text() == '<svg/>'\n"
        ),
    }
    for path, content in tests.items():
        (repo / path).write_text(content)
    git(repo, "add", "--", *tests)
    git(repo, "commit", "-qm", "public accessible label and image checks", "--", *tests)
    info, _ = initialization(repo, [], behavior_acceptance="worker_v1")
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)

    def check(goal, path, entry, expected):
        argv = ["python", "-m", "pytest", "-q", path]
        return (
            ToolCall(name="run_tests", arguments={"command": argv}),
            ToolCall(
                name="declare_behavior_check",
                arguments={
                    "example": {
                        "requirement": goal,
                        "entries": [entry],
                        "expected": expected,
                        "test_path": path,
                        "command": argv,
                    }
                },
            ),
        )

    label = "Preserve the accessible Room avatar label"
    runner, first = finish_worker(
        service,
        lease,
        project,
        label,
        (),
        calls=check(label, "test_label.py", "ui:avatar-name", "Room avatar"),
    )
    first = advance_freeze(runner, lease, project, first)
    assert first.status == JobStatus.READY and not first.manifest.paths, first.reason
    picture = "Provide an SVG picture"
    change_label = ToolCall(
        name="write_file", arguments={"path": "label.txt", "content": "Room profile picture"}
    )
    runner, second = finish_worker(
        service,
        lease,
        project,
        picture,
        (),
        change=("picture.svg", "<svg/>"),
        calls=(change_label, *check(picture, "test_picture.py", "ui:avatar-image", "SVG picture")),
    )
    second = advance_freeze(runner, lease, project, second)
    assert (
        second.status == JobStatus.READY
        and second.manifest.behaviors[0].observation.status == "passed"
    ), second.reason
    first = advance_delivery(service, lease, first)
    assert first.status == JobStatus.DELIVERED, first.reason
    second = advance_delivery(service, lease, second)
    assert second.status == JobStatus.REWORK, second.reason
    initial, repeat = service.deliveries.history(second.id)
    original = next(s for s in initial.behaviors if s.owner == first.id)
    assert initial.failure_kind == repeat.failure_kind == "check_failed"
    assert initial.failed_behavior == repeat.failed_behavior == original.identity
    assert initial.candidate_sha == repeat.candidate_sha and repeat.reproduction_of == initial.id
    assert repeat.session_id != initial.session_id and not initial.conflicts
    assert service.git.project_head(repo, project.id) == first.delivery_sha
    service.projects.release(lease)


class _NativeFixtureSandbox(DockerSandbox):
    """Exercise the managed receipt protocol with local fixture programs and real Git/SQLite."""

    def __init__(self):
        super().__init__(DockerSandboxConfig(image="native:fixture", user="1000:1000"))
        self.invocations = []

    def _resolve_image_id(self):
        return "sha256:" + "a" * 64

    def execute(self, command, repository, *, timeout_seconds, max_output_chars, workdir=None):
        import os
        import shutil

        assert self._execution_id and self._command_started and self._command_finished
        assert "native-commands" in repository.parts and (repository / ".git").read_bytes() == b""
        args = list(command)
        if args[0] == "gofmt" and not shutil.which("gofmt"):
            args = [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys\n"
                "for name in sys.argv[1:]:\n"
                " p=Path(name); p.write_bytes(p.read_bytes().replace(b'x=1', b'x = 1'))",
                *args[2:],
            ]
        elif args[0] == "python":
            args[0] = sys.executable
        self.invocations.append(command)
        ident = ManagedCommandIdentity(
            execution_id=self._execution_id,
            backend="docker",
            process_id=os.getpid(),
            process_start_marker="fixture",
        )
        self._command_started(ident)
        done = subprocess.run(
            args, cwd=repository / (workdir or "."), capture_output=True, timeout=timeout_seconds
        )
        self._command_finished(ident.model_copy(update={"status": ManagedCommandStatus.EXITED}))
        return SandboxResult(
            exit_code=done.returncode,
            output=(done.stdout + done.stderr).decode(),
            backend="docker",
            execution_id=self._execution_id,
            managed_command_id=ident.id,
            image_id=self._resolve_image_id(),
        )


@pytest.mark.parametrize("outcome", ["complete", "prepare_error", "command_error"])
def test_parallact_preflight_requires_private_worker_receipt(repo, monkeypatch, outcome):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    import parallact_sandbox
    from parallact_preflight import probe_worker, run_preflight

    from paraloop.workspace.native_commands import NativeCommandWorkspace

    pin = git(repo, "rev-parse", "HEAD")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{pin},e")
    git(repo, "commit", "-qm", "Record unavailable module")
    sandbox = _NativeFixtureSandbox()
    if outcome == "command_error":
        argv = ["python", "-c", "import sys; sys.exit(7)"]
        with pytest.raises(RuntimeError, match=r"executed command .*exit=7"):
            probe_worker(repo, sandbox, argv)
        assert sandbox.invocations == [argv]
    elif outcome == "prepare_error":

        def broken(*args):
            raise ValueError("private checkout unavailable")

        monkeypatch.setattr(NativeCommandWorkspace, "prepare", broken)
        with pytest.raises(RuntimeError, match="private checkout unavailable"):
            probe_worker(repo, sandbox, ["python", "-V"])
        assert not sandbox.invocations
    else:
        command = ["python", "-c", "from pathlib import Path; assert Path('e').is_dir()"]
        module = repo / "lib"
        module.mkdir()
        git(module, "init", "-q")
        (module / "data.txt").write_bytes(b"pinned")
        git(module, "add", ".")
        git(
            module, "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-qm", "lib"
        )
        module_pin = git(module, "rev-parse", "HEAD")
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{module_pin},lib")
        git(repo, "commit", "-qm", "Add local initialized module")
        (module / "data.txt").write_bytes(b"private dirty data")
        prepared = repo.parent / "prepared.json"
        base = git(repo, "rev-parse", "HEAD")
        prepared.write_text(json.dumps({"repository": str(repo), "base": base}), encoding="utf-8")
        monkeypatch.setattr(parallact_sandbox, "ParallACTSandbox", lambda *_: sandbox)
        proof = run_preflight(prepared, command)
        assert proof["route"] == "project_worker_private_view" and proof["private_view"]
        assert proof["effect_id"] and proof["approval_id"] and proof["command_id"]
        assert proof["exit"] == 0 and proof["unavailable_submodules"] == {"e": pin}
        assert sandbox.invocations == [command]
        assert proof["base"] == base and not (repo / ".patchloop").exists()
        assert (module / "data.txt").read_bytes() == b"private dirty data"


def test_native_large_deletion_is_held_as_one_group_until_exact_review(repo):
    original = b"test case\n" * 1172
    (repo / "big.txt").write_bytes(original)
    git(repo, "add", "big.txt")
    git(repo, "commit", "--only", "-qm", "Large original", "--", "big.txt")
    data, _ = initialization(repo, [], native_image="native:fixture")
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = service.projects.get(data["project_id"])
    lease = service.projects.acquire(project.id, "large-change", 600)
    args = {"source_call": 1, "path_numbers": [1, 2]}
    calls = (
        ToolCall(
            name="run_command",
            arguments={
                "command": [
                    "python",
                    "-c",
                    "from pathlib import Path; Path('big.txt').unlink(); "
                    "Path('new.txt').write_bytes(b'companion')",
                ],
                "write_paths": ["big.txt", "new.txt"],
            },
        ),
        ToolCall(name="accept_command_changes", arguments=args),
        ToolCall(
            name="run_command",
            arguments={
                "command": [
                    "python",
                    "-c",
                    "from pathlib import Path; lines=Path('big.txt').read_bytes().splitlines(); "
                    "assert len(lines) == 1172 "
                    "and not Path('new.txt').exists()",
                ]
            },
        ),
        ToolCall(name="inspect_command_changes", arguments={"source_call": 1, "path_number": 1}),
        ToolCall(
            name="read_file", arguments={"path": "big.txt", "start_line": 501, "end_line": 531}
        ),
        ToolCall(name="write_file", arguments={"path": "big.txt", "content": "test case\n" * 38}),
        ToolCall(name="accept_command_changes", arguments={**args, "review_large_deletion": True}),
    )
    try:
        _, job = finish_worker(
            service,
            lease,
            project,
            "Review bulk change",
            (),
            calls=calls,
            sandbox=_NativeFixtureSandbox(),
        )
        observations = [store.get_tool_result(job.runtime_id, call.id) for call in calls]
        summary = json.loads(observations[0].output)["native_changes"]
        assert summary["status"] == "pending_acceptance" and "1172 -> 0" in str(summary)
        assert not observations[1].success and "large_deletion" in observations[1].output
        assert all(row.success for row in observations[2:5])
        assert not observations[5].success and "1172 -> 38" in observations[5].output
        assert observations[-1].success
        effects = {e.provider_call_id: e for e in store.list_effects(job.runtime_id)}
        accepted = effects[calls[-1].id]
        assert accepted.consumed_exact_approval
        assert len(accepted.action_descriptor.large_deletions) == 1
        (handle,) = store.list_workspaces(job.session_id)
        assert service.projects.get(project.id).accepted_sha == project.initial_sha
        assert all(
            effects[calls[5].id].id not in r.effect_ids for r in store.list_changes(handle.id)
        )
        assert not (handle.effective_root / "big.txt").exists()
        assert (handle.effective_root / "new.txt").read_bytes() == b"companion"
        assert {r.path for r in store.list_changes(handle.id) if accepted.id in r.effect_ids} == {
            "big.txt",
            "new.txt",
        }
        assert SQLiteStore(store.path).edit_reference_lines(job.runtime_id, "big.txt") == 0
    finally:
        service.projects.release(lease)


def test_go_package_with_both_submodule_mount_aliases(repo, monkeypatch):
    import os

    image = os.getenv("PARALOOP_PARALLACT_GO_TEST_IMAGE") or os.getenv(
        "PATCHLOOP_PARALLACT_GO_TEST_IMAGE"
    )
    if not image:
        pytest.skip(
            "Set PARALOOP_PARALLACT_GO_TEST_IMAGE to a local Go image for live Docker mounts"
        )
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    from parallact_preflight import run_preflight

    module = repo / "lib"
    module.mkdir()
    git(module, "init", "-q")
    (module / "data.txt").write_bytes(b"committed")
    git(module, "add", ".")
    git(module, "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-qm", "lib")
    oid = git(module, "rev-parse", "HEAD")
    (module / "data.txt").write_bytes(b"uncommitted")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{oid},lib")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{oid},e")
    (repo / "go.mod").write_bytes(b"module example.org/probe\n\ngo 1.18\n")
    (repo / "pkg").mkdir()
    (repo / "pkg/module_test.go").write_bytes(b"""package probe
import ("errors"; "os"; "syscall"; "testing")
func TestMounts(t *testing.T) {
    for _, root := range []string{"/workspace", "/app"} {
        name := root + "/lib/data.txt"
        data, err := os.ReadFile(name)
        if err != nil || string(data) != "committed" { t.Fatalf("pinned data: %s %v", data, err) }
        for _, dest := range []string{name, root + "/e/attempt"} {
            if err = os.WriteFile(dest, []byte("attempt"), 0644); !errors.Is(err, syscall.EROFS) {
                t.Fatalf("expected read-only mount for %s, got %v", dest, err)
            }
        }
    }
}
""")
    git(repo, "add", "go.mod", "pkg")
    git(repo, "commit", "-qm", "Probe both mounts from a parent Go package")
    prepared = repo.parent / "prepared.json"
    prepared.write_text(
        json.dumps(
            {
                "repository": str(repo),
                "base": git(repo, "rev-parse", "HEAD"),
                "image": image,
                "environment": {
                    "HOME": "/tmp",
                    "GOPATH": "/tmp/gopath",
                    "GOCACHE": "/tmp/gocache",
                    "GOTOOLCHAIN": "local",
                },
                "frozen_links": {},
                "volumes": {},
                "files": {},
            }
        ),
        encoding="utf-8",
    )
    proof = run_preflight(prepared, ["go", "test", "-vet=off", "./pkg"])
    assert proof["exit"] == 0 and proof["unavailable_submodules"] == {"e": oid}
    assert (module / "data.txt").read_bytes() == b"uncommitted"


@pytest.mark.parametrize("external", ["none", "before_install", "after_receipt"])
def test_formatted_worker_source_has_an_exact_delivery_receipt(repo, external, monkeypatch):
    for name in ("a.go", "b.go"):
        (repo / name).write_text("package test\n\nvar x=0\n")
    git(repo, "add", "a.go", "b.go")
    git(repo, "commit", "--only", "-qm", "Go fixture", "--", "a.go", "b.go")
    data, _ = initialization(repo, [], native_image="native:fixture")
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(data["project_id"])
    lease = service.projects.acquire(project.id, "format-test", 600)
    first, second = [
        json.loads(CliRunner().invoke(app, ["session", "--repo", str(repo), "launch", goal]).stdout)
        for goal in ("change both Go values", "add an independent feature")
    ]
    sandbox = _NativeFixtureSandbox()
    if external == "before_install":
        commit = SQLiteStore.commit_effect

        def external_edit(store, effect, **kwargs):
            if effect.tool_name == "run_command" and effect.status == "succeeded":
                (handle,) = store.list_workspaces(first["session_id"])
                (handle.effective_root / "a.go").write_text("external edit\n")
            return commit(store, effect, **kwargs)

        monkeypatch.setattr(SQLiteStore, "commit_effect", external_edit)
    edits = [
        ToolCall(
            name="apply_patch",
            arguments={"path": name, "edits": [{"old_text": "x=0", "new_text": "x=1"}]},
        )
        for name in ("a.go", "b.go")
    ]
    formatter = ToolCall(name="run_command", arguments={"command": ["gofmt", "-w", "a.go", "b.go"]})
    worker, job = finish_worker(
        service,
        lease,
        project,
        "format",
        (),
        submitted=service.projects.task_for_session(first["session_id"]),
        calls=(*edits, formatter),
        sandbox=sandbox,
    )
    (fmt,) = [e for e in service.store.list_effects(job.runtime_id) if e.tool_name == "run_command"]
    observed = service.store.get_tool_result(job.runtime_id, fmt.provider_call_id)
    (handle,) = service.store.list_workspaces(job.session_id)
    if external == "before_install":
        assert observed and not observed.success and "No files installed" in observed.output
        assert fmt.status == "failed" and "native_writes" not in fmt.reconciliation_evidence
        assert "x=1" in (handle.effective_root / "b.go").read_text()
    else:
        assert observed and observed.success, (
            observed.output if observed else "missing tool receipt"
        )
        receipt = fmt.reconciliation_evidence["native_writes"]
        assert [f["path"] for f in receipt["files"]] == ["a.go", "b.go"]
        assert all(f["before"] != f["after"] for f in receipt["files"])
        original_edit = next(
            e
            for e in service.store.list_effects(job.runtime_id)
            if e.edit_snapshot and e.edit_snapshot.path == "a.go"
        )
        restored = service.store.committed_edit_for_restore(
            job.runtime_id, original_edit.provider_call_id, "a.go"
        )
        assert restored and restored[1], "formatting must supersede the earlier edit snapshot"
    if external == "after_receipt":
        (handle.effective_root / "a.go").write_text("external edit\n")
    job = advance_freeze(worker, lease, project, job)
    if external != "none":
        assert job.status == JobStatus.ATTENTION and "a.go" in job.reason
        assert (handle.effective_root / "a.go").read_text() == "external edit\n"
        assert service.projects.get(project.id).accepted_sha == project.accepted_sha
        return
    assert job.status == JobStatus.READY, job.reason
    job = advance_delivery(service, lease, job)
    assert job.status == JobStatus.DELIVERED, job.reason
    other, job2 = finish_worker(
        service,
        lease,
        project,
        "other",
        (),
        submitted=service.projects.task_for_session(second["session_id"]),
        change=("other.txt", "independent"),
        sandbox=sandbox,
    )
    job2 = advance_delivery(service, lease, advance_freeze(other, lease, project, job2))
    assert job2.status == JobStatus.DELIVERED, job2.reason
    for name in ("a.go", "b.go"):
        assert "x = 1" in git(repo, "show", f"{job2.delivery_sha}:{name}")
    assert git(repo, "show", f"{job2.delivery_sha}:other.txt") == "independent"
    assert len(sandbox.invocations) == 1


@pytest.mark.parametrize("outage", ["after_first_file", "while_replacing_second"])
def test_native_proposal_isolated_until_accepted_and_recovers_after_partial_install(
    repo, monkeypatch, outage
):
    from paraloop.persistence import native_writes
    from paraloop.workspace.native_commands import private_root

    data, _ = initialization(repo, [], native_image="native:fixture")
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = service.projects.get(data["project_id"])
    lease = service.projects.acquire(project.id, "native-recovery", 600)
    sandbox = _NativeFixtureSandbox()
    program = (
        "from pathlib import Path\n"
        "assert Path('tracked.txt').read_bytes() == b'initial\\n'\n"
        "p=Path('scratch'); p.write_bytes(b'changed'); p.replace('tracked.txt')\n"
        "Path('new.txt').write_bytes(b'created'); Path('extra.txt').write_bytes(b'proposal only')"
    )
    failures = []
    installs = []
    original_install = native_writes._install
    publish = native_writes._publish_new_file
    normal_commit = SQLiteStore.commit_effect

    class PowerLoss(Exception):
        pass

    def interrupted_install(root, change, staging):
        original_install(root, change, staging)
        installs.append(change.path)
        if outage == "after_first_file" and len(installs) == 1:
            raise PowerLoss

    def interrupted_publish(source, target):
        if outage == "while_replacing_second" and target.name == "tracked.txt" and not failures:
            assert not target.exists()
            raise PowerLoss
        publish(source, target)

    def restart(store, effect, **kwargs):
        try:
            return normal_commit(store, effect, **kwargs)
        except PowerLoss:
            failures.append(effect.id)
            assert store.get_effect(effect.id).status == "executing"
            fresh_store = SQLiteStore(store.path)
            native_writes.recover_install(fresh_store, effect.task_id, kwargs["lease_guard"])
            native_writes.recover_install(fresh_store, effect.task_id, kwargs["lease_guard"])
            return normal_commit(store, effect, **kwargs)  # Lost acknowledgement of the replay.

    monkeypatch.setattr(native_writes, "_install", interrupted_install)
    monkeypatch.setattr(native_writes, "_publish_new_file", interrupted_publish)
    monkeypatch.setattr(SQLiteStore, "commit_effect", restart)
    calls = (
        ToolCall(
            name="run_command",
            arguments={"command": ["python", "-c", program], "write_paths": ["tracked.txt"]},
        ),
        ToolCall(name="inspect_command_changes", arguments={"source_call": 1, "path_number": 3}),
        ToolCall(
            name="run_command",
            arguments={
                "command": [
                    "python",
                    "-c",
                    "from pathlib import Path; assert Path('tracked.txt').read_bytes()=="
                    "b'initial\\n' and not Path('extra.txt').exists()",
                ]
            },
        ),
        ToolCall(
            name="accept_command_changes", arguments={"source_call": 1, "path_numbers": [2, 3]}
        ),
        ToolCall(
            name="accept_command_changes", arguments={"source_call": 1, "path_numbers": [2, 3]}
        ),
    )
    worker, job = finish_worker(
        service, lease, project, "use the selected files", (), calls=calls, sandbox=sandbox
    )
    assert len(failures) == 1 and installs == ["new.txt", "tracked.txt"]
    assert len(sandbox.invocations) == 2
    for call in calls:
        result = store.get_tool_result(job.runtime_id, call.id)
        assert result and result.success, result
    first = store.get_tool_result(job.runtime_id, calls[0].id)
    assert json.loads(first.output)["native_changes"]["status"] == "pending_acceptance"
    assert "+changed" in store.get_tool_result(job.runtime_id, calls[1].id).output
    (handle,) = store.list_workspaces(job.session_id)
    assert not (handle.effective_root / "extra.txt").exists()
    assert not (private_root(store.path, job.runtime_id) / "install.json").exists()
    assert all(r.effect_ids == failures for r in store.list_changes(handle.id))
    job = advance_delivery(service, lease, advance_freeze(worker, lease, project, job))
    assert job.status == JobStatus.DELIVERED, job.reason
    assert git(repo, "show", f"{job.delivery_sha}:tracked.txt") == "changed"


def advance_freeze(
    runner: ProjectRunner,
    lease: Dispatcher,
    project: Project,
    job: ProjectTask,
    before_approve: Callable[[str, ProjectTask], Dispatcher | None] | None = None,
) -> ProjectTask:
    for _ in range(12):
        runner.projects.renew(lease, 600)
        claim = runner.projects.claim_freeze(lease)
        assert claim and claim.id == job.id
        runner._freeze(lease, project, claim)
        job = runner.projects.task(project.id, job.id)
        if job.status != JobStatus.WAITING:
            return job
        assert job.approval_id
        approval = runner.store.get_approval(job.approval_id)
        if before_approve:
            lease = (
                before_approve(runner.store.get_effect(approval.effect_id).tool_name, job) or lease
            )
        ApprovalService(runner.store).decide_current(approval.id, approved=True, source="test")
    pytest.fail("artifact did not settle")


def advance_delivery(
    service: ProjectService, lease: Dispatcher, job: ProjectTask, *, before_publish: bool = False
) -> ProjectTask:
    for _ in range(18):
        service.projects.renew(lease, 600)
        claimed = service.deliveries.claim(lease)
        assert claimed and claimed[0].id == job.id
        ProjectIntegrator(service, lease, *claimed).run()
        job = service.projects.task(job.project_id, job.id)
        if job.status == JobStatus.INTEGRATING:
            continue
        if job.status != JobStatus.WAITING:
            return job
        assert job.approval_id
        approval = service.store.get_approval(job.approval_id)
        if (
            before_publish
            and service.store.get_effect(approval.effect_id).tool_name
            == "workspace.publish_project"
        ):
            return job
        ApprovalService(service.store).decide_current(approval.id, approved=True, source="test")
    pytest.fail("candidate did not settle")


@pytest.mark.parametrize("base_check,write", [(True, True), (False, False), (False, True)])
def test_natural_session_has_no_implicit_checks(repo: Path, base_check: bool, write: bool) -> None:
    info, approvals = initialization(repo, None if base_check else [])
    assert info["status"] == "active"
    assert ("workspace.verify" in approvals) == base_check
    svc = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = svc.projects.get(info["project_id"])
    result = CliRunner().invoke(app, ["session", "--repo", str(repo), "launch", "my request"])
    assert result.exit_code == 0, result.output
    submitted = svc.projects.task(project.id, json.loads(result.stdout)["project_task_id"])
    assert submitted.spec.prompt() == "my request" and submitted.spec.checks == ()
    lease = svc.projects.acquire(project.id, "test", 600)
    runner, job = finish_worker(
        svc, lease, project, "my request", (), write=write, submitted=submitted
    )
    job = advance_freeze(runner, lease, project, job)
    assert job.status == JobStatus.READY and job.manifest, job.reason
    assert not job.manifest.verification_ids
    if write:
        assert job.manifest.plan_id
        assert svc.store.get_commit_plan(job.manifest.plan_id).verification_id is None
    job = advance_delivery(svc, lease, job)
    assert job.status == JobStatus.DELIVERED, job.reason
    (attempt,) = svc.deliveries.history(job.id)
    assert not attempt.commands and not attempt.verification_ids
    for task_id in (job.freeze_id, job.check_task_id, attempt.task_id):
        assert all(e.tool_name != "workspace.verify" for e in svc.store.list_effects(task_id))
    receipt = svc.result(project.id, [job.session_id])
    assert receipt["commit"] == job.delivery_sha and receipt["accepted_checks"]["single"] == []
    if write:
        assert git(repo, "show", str(job.delivery_sha) + ":answer.txt") == "my request"


def test_default_delivers_two_unregistered_workers_and_preserves_the_local_receipt(
    repo: Path,
) -> None:
    info, _ = initialization(repo, [])
    assert info["behavior_acceptance"] == "off"
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "local-test", 600)
    test_path = "test_export.py"
    run = ToolCall(
        name="run_tests", arguments={"command": ["python", "-m", "pytest", "-q", test_path]}
    )
    a_note = "Reading the export yields CSV. I checked the user-visible file."
    b_note = "Opening the first page should show page 1. I did not run that check."
    runner, a = finish_worker(
        service,
        lease,
        project,
        "export CSV",
        (),
        change=("export.txt", "CSV"),
        final_reply=a_note,
        calls=(
            ToolCall(
                name="create_file",
                arguments={
                    "path": test_path,
                    "content": (
                        "from pathlib import Path\n\ndef test_export():\n"
                        "    assert Path('export.txt').read_text() == 'CSV'\n"
                    ),
                },
            ),
            run,
        ),
    )
    a = advance_freeze(runner, lease, project, a)
    runner, b = finish_worker(
        service, lease, project, "pagination", (), change=("page.txt", "page 1"), final_reply=b_note
    )
    b = advance_freeze(runner, lease, project, b)
    assert a.start_sha == b.start_sha == project.initial_sha
    for job in (a, b):
        assert advance_delivery(service, lease, job).status == JobStatus.DELIVERED
    result = ProjectService(SQLiteStore(service.store.path)).result(project.id, [], "combined")
    assert result["status"] == "delivered"
    assert result["commit"] == git(repo, "rev-parse", "combined")
    for path, expected in (("export.txt", "CSV"), ("page.txt", "page 1")):
        assert git(repo, "show", f"combined:{path}") == expected
    assert git(repo, "show", f"combined:{test_path}").startswith("from pathlib import Path")
    for row in result["sessions"]:
        assert row["accepted_verification"] == {"status": "unverified", "verification_ids": []}
    assert [row["runtime_task_id"] for row in result["sessions"]] == [a.runtime_id, b.runtime_id]
    first, second = (row["test_handoff"] for row in result["sessions"])
    assert [row["goal"] for row in result["sessions"]] == [a.spec.goal, b.spec.goal]
    assert first["source_revision"] == a.artifact_sha and first["worker_note"] == a_note
    assert first["test_files"] == [test_path]
    (receipt,) = first["local_runs"]
    assert (receipt["call_id"], receipt["workdir"], receipt["exit_code"]) == (run.id, ".", 0)
    assert second == {
        "source_revision": b.artifact_sha,
        "worker_note": b_note,
        "test_files": [],
        "local_runs": [],
    }
    report = service.store.get_task(a.runtime_id).report
    assert report and any(r.call_id == run.id and r.exit_code == 0 for r in report.validations)
    assert not result["accepted_checks"]["behavior_gaps"]


def test_conflict_repair_reads_each_workers_frozen_test_only_on_request(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info, _ = initialization(repo, [])
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "test-handoff", 600)
    path = "test_entry.py"
    workers = []
    local_run = ToolCall(
        name="run_tests", arguments={"command": ["python", "-m", "pytest", "-q", path]}
    )
    for goal, expected in (("Add CSV export", "csv header"), ("Support empty pages", "page empty")):
        output = "export.txt" if not workers else "page.txt"
        runner, job = finish_worker(
            service,
            lease,
            project,
            goal,
            (),
            change=(
                path,
                "from pathlib import Path\n\ndef test_entry():\n"
                f"    assert Path('{output}').read_text() == '{expected}'\n",
            ),
            calls=(
                ToolCall(name="create_file", arguments={"path": output, "content": expected}),
                *((local_run,) if not workers else ()),
            ),
            final_reply=f"Worker's own interpretation: {expected}.",
        )
        workers.append(advance_freeze(runner, lease, project, job))
    a, b = workers
    a = advance_delivery(service, lease, a)
    assert a.status == JobStatus.DELIVERED
    blocked = advance_delivery(service, lease, b)
    assert blocked.repair_job_id
    reopened = ProjectService(SQLiteStore(service.store.path))
    repair = reopened.projects.task(project.id, blocked.repair_job_id)
    prompt = repair.spec.prompt()
    assert path in prompt and "same user operation" in prompt
    assert "assert Path(" not in prompt and "Worker's own interpretation" not in prompt
    assert local_run.id not in prompt and "pytest" not in prompt
    reads = []
    for job in (a, b):
        assert job.spec.goal in prompt
        ref = f"worker-tests:{job.sequence}"
        assert f'read_history(ref="{ref}")' in prompt
        reads.append(ToolCall(name="read_history", arguments={"ref": ref}))
    outsider = reopened.projects.submit(project.id, "other", TaskSpec(goal="unrelated task"))
    unknown = ToolCall(name="read_history", arguments={"ref": f"worker-tests:{outsider.sequence}"})
    first_page = ToolCall(name="read_history", arguments={**reads[0].arguments, "limit": 24})
    complete = FakeProvider.complete

    def observe(self, messages, tools):
        if not self.requests:
            first_input = "\n".join(m.content for m in messages)
            assert ACCEPTANCE_TEST_GUIDANCE not in first_input
            assert "Worker's own interpretation" not in first_input
            assert all(
                f"assert Path('{name}.txt')" not in first_input for name in ("export", "page")
            )
            assert [t.name for t in tools].count("read_history") == 1
        return complete(self, messages, tools)

    monkeypatch.setattr(FakeProvider, "complete", observe)
    finish_worker(
        reopened, lease, project, "repair", (), repair=repair, calls=(*reads, first_page, unknown)
    )
    for job, expected, call in ((a, "csv header", reads[0]), (b, "page empty", reads[1])):
        reply = reopened.store.get_tool_result(repair.runtime_id, call.id)
        assert reply.success, reply.output
        page = json.loads(reply.output)
        assert page["complete"]
        packet = json.loads(page["content"].split("\n", 1)[1])
        assert packet["source_revision"] == job.artifact_sha
        assert expected in packet["worker_note"] and expected in packet["frozen_tests"][path]
        assert ("page empty" if job == a else "csv header") not in packet["frozen_tests"][path]
        local_ids = [r["call_id"] for r in packet["local_commands"]]
        assert local_ids == ([local_run.id] if job == a else [])
    short = json.loads(reopened.store.get_tool_result(repair.runtime_id, first_page.id).output)
    assert short["next_offset"] == 24 and not short["complete"]
    assert not reopened.store.get_tool_result(repair.runtime_id, unknown.id).success
    assert not repair.spec.checks
    assert reopened.git.project_head(repo, project.id) == a.delivery_sha


@pytest.mark.parametrize("first", ["A", "B"])
def test_joint_check_blocks_clean_merge_in_either_order_and_keeps_user_input(
    repo: Path, first: str
) -> None:
    from paraloop.project.models import JointCheck
    from paraloop.project.rework import _user_excerpts

    script = "joint-check.py"
    (repo / script).write_text(
        "from pathlib import Path\n"
        "assert Path('A.txt').read_text() == 'A' and Path('B.txt').read_text() == 'B'\n"
        "assert Path('compatible').is_file(), 'old calls must work with both features'\n",
        encoding="utf-8",
    )
    git(repo, "add", "--", script)
    git(repo, "commit", "--only", "-qm", "trusted joint check", "--", script)
    info, _ = initialization(repo)
    db = repo / ".patchloop" / "patchloop.db"
    service = ProjectService(SQLiteStore(db))
    project = service.projects.get(info["project_id"])
    lease = service.projects.acquire(project.id, "joint-check", 600)
    cli_runner = CliRunner()
    base = ["session", "--repo", str(repo)]
    jobs: dict[str, ProjectTask] = {}
    turns: dict[str, str] = {}
    for label in ("A", "B"):
        args = [
            "launch",
            label,
            "--request-id",
            label,
            "--scope",
            f"api:GET /items={'rename' if label == 'A' else 'extend'}",
        ]
        if label == "B":
            joint = JointCheck(
                with_session=jobs["A"].session_id,
                command=(sys.executable, script),
                check_paths=(script,),
            )
            path = repo.parent / "joint.json"
            path.write_text(json.dumps([joint.model_dump(mode="json")]), encoding="utf-8")
            args += ["--joint-checks", str(path)]
        if label == "A":
            args += ["--", sys.executable, "verify-answer.py", label, f"{label}.txt"]
        result = cli_runner.invoke(app, [*base, *args])
        assert result.exit_code == 0, (result.output, result.exception)
        session_id = json.loads(result.stdout)["session_id"]
        job = service.projects.task_for_session(session_id)
        assert job and job.spec.scopes[0].key == "GET /items"
        jobs[label] = job

    def amend(job: ProjectTask) -> None:
        body = "旧调用仍要可用" if job.request_id == "A" else "Keep B available together with A."
        args = [*base, "send", job.session_id, body, "--client-submission-id", "amendment"]
        for _ in range(2):
            sent = cli_runner.invoke(app, args)
            assert sent.exit_code == 0, (sent.output, sent.exception)
            turn_id = json.loads(sent.stdout)["id"]
            assert turns.setdefault(job.id, turn_id) == turn_id
        with pytest.raises(ValueError, match=turn_id):
            service.projects.freeze_user_input(job)

    second = "B" if first == "A" else "A"
    for label in (first, second):
        runner, job = finish_worker(
            service,
            lease,
            project,
            label,
            (),
            submitted=jobs[label],
            change=(f"{label}.txt", label),
            at_edit_approval=amend,
        )
        job = advance_freeze(runner, lease, project, job)
        assert job.status == JobStatus.READY, job.reason
        assert job.manifest and job.manifest.user_input
        assert turns[job.id] in [t.id for t in job.manifest.user_input.turns]
        assert job.manifest.user_input.input_digest == job.input_digest
        legacy = job.model_copy(
            update={
                "manifest": ArtifactManifest.model_validate(
                    job.manifest.model_dump(exclude={"user_input"})
                )
            }
        )
        fallback = _user_excerpts(service, legacy, 4000)
        assert "Legacy artifact" in fallback and turns[job.id] not in fallback
        late = cli_runner.invoke(app, [*base, "send", job.session_id, "arrived too late"])
        assert late.exit_code != 0 and "follow-up" in late.output
        previous = next(
            t for t in service.store.list_turns(job.session_id) if t.id == turns[job.id]
        )
        replay = cli_runner.invoke(
            app,
            [
                *base,
                "send",
                job.session_id,
                previous.content,
                "--client-submission-id",
                "amendment",
            ],
        )
        assert replay.exit_code == 0 and json.loads(replay.stdout)["id"] == turns[job.id]
        assert json.loads(replay.stdout)["task_id"] == job.runtime_id
        jobs[label] = job

    delivered = advance_delivery(service, lease, jobs[first])
    assert delivered.status == JobStatus.DELIVERED, delivered.reason
    initial_result = service.result(project.id, [delivered.session_id])
    assert initial_result["accepted_checks"]["joint_status"] == "pending"
    assert initial_result["accepted_checks"]["joint"][0]["verification_id"] is None
    blocked = advance_delivery(service, lease, jobs[second])
    assert blocked.status == JobStatus.REWORK and blocked.repair_job_id, blocked.reason
    failed, reproduced = service.task_status(blocked)["integration_attempts"]
    assert not failed["conflicts"] and reproduced["reproduction_of"] == failed["id"]
    assert failed["candidate_checks"]["joint_status"] == "failed"
    assert all(r["status"] == "passed" for r in failed["candidate_checks"]["single"])
    assert all(r["owner"] != jobs["B"].id for r in failed["candidate_checks"]["single"])
    assert git(repo, "rev-parse", project.ref) == delivered.delivery_sha
    # A new service has only persisted artifacts, inputs and candidate receipts.
    service = ProjectService(SQLiteStore(db))
    repair = service.projects.task(project.id, blocked.repair_job_id)
    for invalid_peer in (project.session_id, repair.session_id, "unknown-project-session"):
        with pytest.raises(ValueError, match="earlier original"):
            service.projects.submit(
                project.id,
                "invalid",
                TaskSpec(
                    goal="invalid",
                    checks=project.checks.checks,
                    joint_checks=(
                        JointCheck(with_session=invalid_peer, command=(sys.executable, script)),
                    ),
                ),
            )
    prompt = repair.spec.prompt()
    assert all(
        s in prompt
        for s in (*turns.values(), "旧调用仍要可用", "Keep B available together with A.")
    )
    assert "arrived too late" not in prompt
    runner, repair = finish_worker(
        service, lease, project, "", (), repair=repair, change=("compatible", "yes")
    )
    assert advance_freeze(runner, lease, project, repair).status == JobStatus.READY
    fixed = advance_delivery(service, lease, blocked)
    assert fixed.status == JobStatus.DELIVERED, fixed.reason
    result = service.result(project.id, [jobs["A"].session_id, jobs["B"].session_id], "joint-demo")
    evidence = result["accepted_checks"]
    assert evidence["joint_status"] == "passed"
    assert result["commit"] == evidence["candidate_sha"] == git(repo, "rev-parse", "joint-demo")
    (proof,) = evidence["joint"]
    assert proof["owner"] == jobs["B"].id and proof["with_session"] == jobs["A"].session_id
    assert proof["verification_id"] and proof["returncode"] == 0
    assert proof["source_sha"] == project.initial_sha
    for row in result["sessions"]:
        assert row["accepted_verification"]["status"] == "checks_passed"
        assert proof["verification_id"] in row["accepted_verification"]["verification_ids"]
    # All subsequent candidates inherit the same cross-task contract.
    runner, c = finish_worker(service, lease, project, "C", ((sys.executable, "check.py"),))
    c = advance_freeze(runner, lease, project, c)
    claimed = service.deliveries.claim(lease)
    assert claimed and claimed[0].id == c.id
    owners = [s.owner for s in claimed[1].sources if s.joint_checks]
    assert owners == [jobs["B"].id] and (sys.executable, script) in claimed[1].commands
    c = advance_delivery(service, lease, c)
    assert c.status == JobStatus.DELIVERED, c.reason
    later = service.result(project.id, [c.session_id])["accepted_checks"]
    assert later["joint_status"] == "passed" and later["candidate_sha"] == c.delivery_sha
    assert later["joint"][0]["verification_id"] != proof["verification_id"]


def test_reproducible_combined_failure_repairs_from_candidate_and_preserves_export(
    repo: Path,
) -> None:
    files = {
        "catalog.py": (
            "from pathlib import Path\ndef rows():\n"
            "    return [{'name': 'one'}] if Path('new-format').exists() else ['one']\n"
        ),
        "check-export.py": "from exporter import export\nassert export() == 'ONE'\n",
        "check-api.py": "from catalog import rows\nassert rows() == [{'name': 'one'}]\n",
    }
    for path, content in files.items():
        (repo / path).write_text(content, encoding="utf-8")
    git(repo, "add", "--", *files)
    git(repo, "commit", "--only", "-qm", "visible feature acceptance", "--", *files)
    initial, _ = initialization(repo)
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(initial["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    runner, b = finish_worker(
        service,
        lease,
        project,
        "export",
        ((sys.executable, "check-export.py"),),
        change=(
            "exporter.py",
            "from catalog import rows\ndef export():\n"
            "    return ','.join(v.upper() for v in rows())\n",
        ),
    )
    b = advance_freeze(runner, lease, project, b)
    runner, a = finish_worker(
        service,
        lease,
        project,
        "api",
        ((sys.executable, "check-api.py"),),
        change=("new-format", "enabled"),
    )
    a = advance_freeze(runner, lease, project, a)
    assert (
        a.status == b.status == JobStatus.READY
        and a.start_sha == b.start_sha == project.initial_sha
    )
    b = advance_delivery(service, lease, b)
    assert b.status == JobStatus.DELIVERED, b.reason
    a = advance_delivery(service, lease, a)
    assert a.status == JobStatus.REWORK and a.repair_job_id, a.reason
    attempt, repeat = service.task_status(a)["integration_attempts"]
    assert repeat["reproduction_of"] == attempt["id"]
    assert repeat["workspace_id"] != attempt["workspace_id"]
    assert len(repeat["results"]) == 1 and repeat["results"][0]["head"] == attempt["candidate_sha"]
    assert attempt["failure_kind"] == "check_failed" and attempt["conflicts"] == []
    assert git(repo, "show", "-s", "--format=%P", attempt["candidate_sha"]).split() == [
        b.artifact_sha,
        a.artifact_sha,
    ]
    failed = attempt["results"][-1]
    assert failed["command"][-1] == "check-export.py" and failed["returncode"] != 0
    assert (
        "AttributeError" in failed["result_summary"] and failed["head"] == attempt["candidate_sha"]
    )
    assert attempt["publication_id"] is None and a.delivery_sha is None
    latest = service.projects.get(project.id)
    assert latest.delivery_sequence == 1 and latest.accepted_sha == b.delivery_sha == git(
        repo, "rev-parse", project.ref
    )
    repair = service.projects.task(project.id, a.repair_job_id)
    assert (
        repair.start_sha == attempt["candidate_sha"]
        and repair.runtime_id == repeat["repair_task_id"]
    )
    for value in ("export", "api", "check-export.py", "AttributeError"):
        assert value in repair.spec.prompt()
    runner, repair = finish_worker(
        service,
        lease,
        project,
        "",
        (),
        repair=repair,
        edit=ToolCall(
            name="replace_text",
            arguments={
                "path": "exporter.py",
                "old_text": "v.upper()",
                "new_text": "(v['name'] if isinstance(v, dict) else v).upper()",
            },
        ),
    )
    repair = advance_freeze(runner, lease, project, repair)
    assert repair.status == JobStatus.READY, repair.reason
    a = advance_delivery(service, lease, a)
    assert a.status == JobStatus.DELIVERED and a.delivery_sequence == 2, a.reason
    status = command(repo, "status", project.id)
    assert len(status["tasks"]) == 2 and status["accepted_sha"] == a.delivery_sha
    record = next(j for j in status["tasks"] if j["project_task_id"] == a.id)
    assert record["repair"]["artifact_sha"] == repair.artifact_sha
    final = record["integration_attempts"][-1]
    assert final["repair_of"] == repeat["id"] and final["repair_sha"] == repair.artifact_sha
    assert project.source_id
    initial_checks = service.store.list_verifications(project.source_id)
    assert [
        (r.head, r.command[-1]) for r in initial_checks if r.id in project.verification_ids
    ] == [(project.initial_sha, "check.py")]
    assert [r["command"][-1] for r in final["results"]] == [
        "check-export.py",
        "check-api.py",
    ]
    assert git(repo, "rev-parse", a.input_ref) == a.artifact_sha
    checkout = repo.parent / "independent-repaired"
    git(repo, "worktree", "add", "-q", "--detach", str(checkout), str(a.delivery_sha))
    for script in ("check-export.py", "check-api.py"):
        subprocess.run([sys.executable, script], cwd=checkout, check=True)
    old_handle = service.store.get_workspace(attempt["workspace_id"])
    workspace = WorkspaceService(service.store)
    workspace.check_project_action(old_handle, "close")
    receipt_ref = final["publication_intent"]["receipt"]
    git(repo, "update-ref", receipt_ref, project.initial_sha, str(a.delivery_sha))
    with pytest.raises(WorkspaceConflict, match="publication receipt"):
        workspace.check_project_action(old_handle, "close")
    assert old_handle.effective_root.is_dir()


@pytest.mark.parametrize("repair_content", ["B+A", "only A", "keep accepted"])
def test_text_repair_from_accepted_head_checks_later_deliveries_and_stops_once(
    repo: Path,
    repair_content: str,
) -> None:
    (repo / "contains.py").write_text(
        "from pathlib import Path\nimport sys\n"
        "value = Path('answer.txt').read_text()\n"
        "assert value if sys.argv[1] == 'nonempty' else sys.argv[1] in value\n",
        encoding="utf-8",
    )
    git(repo, "add", "--", "contains.py")
    git(repo, "commit", "--only", "-qm", "membership checks", "--", "contains.py")
    initial, _ = initialization(repo)
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(initial["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    workers = []
    for label in ("B", "A", "independent"):
        required = "nonempty" if label == "A" and repair_content == "keep accepted" else label
        check = (
            ((sys.executable, "contains.py", required),)
            if label in ("B", "A")
            else ((sys.executable, "verify-answer.py", label, "extra.txt"),)
        )
        runner, dev = finish_worker(
            service,
            lease,
            project,
            label,
            check,
            change=("extra.txt" if label == "independent" else "answer.txt", label),
        )
        workers.append(advance_freeze(runner, lease, project, dev))
    b, a, other = workers
    b = advance_delivery(service, lease, b)
    a = advance_delivery(service, lease, a)
    assert a.status == JobStatus.REWORK and a.repair_job_id, a.reason
    (conflict,) = service.deliveries.history(a.id)
    repair = service.projects.task(project.id, a.repair_job_id)
    assert conflict.conflicts == ("answer.txt",) and conflict.candidate_sha is None
    assert repair.start_sha == b.delivery_sha and repair.runtime_id == conflict.repair_task_id
    assert "diff --git" in repair.spec.prompt() and "+A" in repair.spec.prompt()
    # Widen the accepted head and its contract while the repair is still queued.
    other = advance_delivery(service, lease, other)
    assert other.status == JobStatus.DELIVERED
    runner, repair = finish_worker(
        service,
        lease,
        project,
        "",
        (),
        repair=repair,
        edit=ToolCall(
            name="replace_text",
            arguments={"path": "answer.txt", "old_text": "B", "new_text": repair_content},
        )
        if repair_content != "keep accepted"
        else None,
    )
    repair = advance_freeze(runner, lease, project, repair)
    assert repair.status == JobStatus.READY, repair.reason
    a = advance_delivery(service, lease, a)
    latest = service.projects.get(project.id)
    first, last = service.deliveries.history(a.id)
    assert last.repair_of == first.id and last.repair_sha == repair.artifact_sha
    assert last.expected_sha == other.delivery_sha and [s.owner for s in last.sources] == [
        project.id,
        b.id,
        other.id,
        a.id,
    ]
    assert len(service.projects.tasks(project.id)) == 3
    assert service.projects.claim(lease, set()) is None and service.deliveries.claim(lease) is None
    export = (
        "result",
        "--session",
        b.session_id,
        "--session",
        a.session_id,
        "--branch",
        "delivery/pair",
    )
    if repair_content == "only A":
        assert a.status == JobStatus.ATTENTION and a.repair_job_id == repair.id
        assert last.failure_kind == "check_failed" and last.failed_command == b.spec.checks[0]
        assert latest.delivery_sequence == 2 and latest.accepted_sha == other.delivery_sha
        receipt = command(repo, *export, expected=(13,))
        assert receipt["status"] == "needs_attention" and receipt["commit"] is None
        assert not git(repo, "branch", "--list", "delivery/pair")
    else:
        assert a.status == JobStatus.DELIVERED and latest.delivery_sequence == 3, a.reason
        assert latest.accepted_sha == a.delivery_sha
        assert (
            command(repo, *export)["commit"]
            == git(repo, "rev-parse", "delivery/pair")
            == a.delivery_sha
        )
        assert git(repo, "show", project.ref + ":answer.txt") == (
            "B" if repair_content == "keep accepted" else "B+A"
        )
        if repair_content == "keep accepted":
            assert repair.artifact_sha == repair.start_sha == b.delivery_sha
        assert git(repo, "show", project.ref + ":extra.txt") == "independent"
        for sha in (b.delivery_sha, a.artifact_sha, repair.artifact_sha, other.delivery_sha):
            git(repo, "merge-base", "--is-ancestor", str(sha), project.ref)
    assert git(repo, "rev-parse", project.ref) == latest.accepted_sha


def test_no_change_publication_invalidates_pending_candidate_even_at_same_sha(repo: Path) -> None:
    initial, _ = initialization(repo)
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(initial["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    check = (sys.executable, "check.py")
    runner, a = finish_worker(service, lease, project, "first", (check,))
    a = advance_freeze(runner, lease, project, a)
    a = advance_delivery(service, lease, a, before_publish=True)
    assert a.status == JobStatus.WAITING and a.approval_id, a.reason
    old = service.deliveries.history(a.id)[0]
    assert old.publication_id and old.expected_sequence == 0
    extra = (*check, "extra-acceptance")
    runner, b = finish_worker(service, lease, project, "second", (check, extra))
    b = advance_freeze(runner, lease, project, b)
    b = advance_delivery(service, lease, b)
    assert b.delivery_sha == project.initial_sha and b.delivery_sequence == 1, b.reason
    a = advance_delivery(service, lease, a)
    assert a.delivery_sha == project.initial_sha and a.delivery_sequence == 2, a.reason
    obsolete, final = service.deliveries.history(a.id)
    assert obsolete.phase == "superseded" and final.expected_sequence == 1
    assert final.publication_id != old.publication_id and final.candidate_sha == old.candidate_sha
    assert final.commands == (check, extra) and len(final.verification_ids) == 2
    assert not set(old.verification_ids).intersection(final.verification_ids)
    assert service.deliveries.claim(lease) is None


def test_passing_clean_reproduction_requires_review_without_spending_repair(repo: Path) -> None:
    flag = repo.parent / "first-candidate-failed"
    (repo / "flaky.py").write_text(
        "from pathlib import Path\n"
        f"flag = Path({str(flag)!r})\n"
        "if 'project-candidate-' in Path.cwd().name and not flag.exists():\n"
        "    flag.touch()\n    assert False, 'transient failure'\n"
        "assert Path('tracked.txt').read_bytes() == b'initial\\n'\n",
        encoding="utf-8",
    )
    git(repo, "add", "--", "flaky.py")
    git(repo, "commit", "--only", "-qm", "controlled transient check", "--", "flaky.py")
    initial, _ = initialization(repo)
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(initial["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    runner, job = finish_worker(service, lease, project, "flaky", ((sys.executable, "flaky.py"),))
    job = advance_freeze(runner, lease, project, job)
    job = advance_delivery(service, lease, job)
    assert job.status == JobStatus.ATTENTION and job.repair_job_id is None, job.reason
    original, repeat = service.deliveries.history(job.id)
    assert original.failure_kind == "check_failed" and repeat.reproduction_of == original.id
    assert repeat.failure_kind == "check_not_reproduced" and len(repeat.verification_ids) == 1
    assert git(repo, "rev-parse", project.ref) == project.initial_sha
    assert service.projects.claim(lease, set()) is None


@pytest.mark.parametrize(
    ("stop_at", "intervention", "same_sha", "expected"),
    [
        ("before_reservation", "cancel", False, JobStatus.CANCELLED),
        ("before", "none", False, JobStatus.DELIVERED),
        ("before", "cancel", True, JobStatus.CANCELLED),
        ("after", "cancel", True, JobStatus.DELIVERED),
        ("ack_lost", "none", False, JobStatus.DELIVERED),
        ("before", "external_ref", False, JobStatus.ATTENTION),
        ("after", "unknown_check", False, JobStatus.ATTENTION),
    ],
)
def test_process_exit_during_approved_publication(
    repo: Path, stop_at: str, intervention: str, same_sha: bool, expected: JobStatus
) -> None:
    initial, _ = initialization(repo)
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = store.projects.get(initial["project_id"])
    lease = store.projects.acquire(project.id, "original", 600)
    # Seed the already-frozen input boundary. Verification, approval, Git, crash
    # and recovery below all use the production path.
    job = store.projects.submit(
        project.id, "publication", TaskSpec(goal="publish", checks=project.checks.checks)
    )
    claimed = store.projects.claim(lease, set())
    assert claimed and claimed.id == job.id
    base = project.initial_sha
    revision = (
        base
        if same_sha
        else service.git.build_commit(repo, base, "input", {"feature": (b"ok", 0o100644)})
    )
    frozen = store.projects.transition(lease, claimed, status=JobStatus.FREEZING)
    service.git.create_project_input(repo, project.id, job.id, revision)
    frozen = store.projects.transition(
        lease,
        frozen,
        manifest=ArtifactManifest(
            checked_base=base,
            paths={} if same_sha else {"feature": "fixture"},
            verification_ids=("worker-check",),
        ),
    )
    job = store.projects.transition(lease, frozen, artifact_sha=revision, status=JobStatus.READY)
    waiting = advance_delivery(service, lease, job, before_publish=True)
    assert waiting.approval_id and waiting.integration_id
    ApprovalService(store).decide_current(waiting.approval_id, approved=True, source="test")
    if stop_at == "before_reservation":
        service.cancel(project.id, job.id)
        ProjectRunner(service, lambda _: pytest.fail("cancel invoked a worker"))._settle_cancels(
            lease, set()
        )
        assert store.projects.task(project.id, job.id).status == JobStatus.CANCELLED
        assert (
            service.deliveries.claim(lease) is None
            and store.projects.get(project.id).publishing_attempt is None
        )
        assert not store.get_effect(
            store.get_approval(waiting.approval_id).effect_id
        ).approval_consumed
        assert git(repo, "rev-parse", project.ref) == base
        return
    script = """
import os, sys
from datetime import timedelta
from functools import partial
from pathlib import Path
from paraloop.execution.ownership import ExecutionOwnershipManager, LeasePolicy
from paraloop.persistence import SQLiteStore
from paraloop.project import workspaces
from paraloop.project.delivery import ProjectIntegrator
from paraloop.project.models import Dispatcher
from paraloop.project.service import ProjectService
from paraloop.workspace.git import GitAdapter
service = ProjectService(SQLiteStore(Path(sys.argv[1])))
lease = Dispatcher.model_validate_json(sys.argv[2])
workspaces.ExecutionOwnershipManager = partial(ExecutionOwnershipManager, policy=LeasePolicy(
    ttl=timedelta(seconds=3), heartbeat_interval=timedelta(seconds=1)))
publish = GitAdapter.publish_project_ref
def interrupt(self, *args, **kwargs):
    if sys.argv[3] in ("after", "ack_lost"):
        publish(self, *args, **kwargs)
    if sys.argv[3] == "ack_lost":
        raise OSError("lost acknowledgement after Git committed")
    os._exit(67)
GitAdapter.publish_project_ref = interrupt
ProjectIntegrator(service, lease, *service.deliveries.claim(lease)).run()
if sys.argv[3] == "ack_lost":
    sys.exit(67)
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(store.path), lease.model_dump_json(), stop_at],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert child.returncode == 67, child.stderr
    attempt = service.deliveries.attempt(waiting.integration_id)
    assert (
        attempt.publication_id and store.projects.get(project.id).publishing_attempt == attempt.id
    )
    effect = store.get_effect(store.get_approval(waiting.approval_id).effect_id)
    assert effect.status == ("unknown" if stop_at == "ack_lost" else "executing")
    if intervention == "cancel":
        service.cancel(project.id, job.id)
    if intervention == "external_ref":
        external = service.git.build_commit(
            repo, base, "external", {"outside": (b"outside", 0o100644)}
        )
        git(repo, "update-ref", project.ref, external, base)
    if intervention == "unknown_check":
        from paraloop.sqlite_support import connect_write

        with connect_write(store.path) as db:
            db.execute(
                "UPDATE effects SET status='unknown',"
                "payload_json=json_set(payload_json,'$.status','unknown') "
                "WHERE task_id=? AND json_extract(payload_json,'$.tool_name')='workspace.verify'",
                (attempt.task_id,),
            )
    store.projects.release(lease)
    replacement = store.projects.acquire(project.id, "replacement", 600)
    with pytest.raises(ProjectConflict):
        service.deliveries.finish(lease, attempt, revision)
    deadline = time.monotonic() + 30
    while not (next_claim := service.deliveries.claim(replacement)):
        assert time.monotonic() < deadline, "crashed process still owns candidate"
        time.sleep(0.1)
    ProjectIntegrator(service, replacement, *next_claim).run()
    runner = ProjectRunner(service, lambda _: pytest.fail("recovery invoked a worker"))
    runner._settle_cancels(replacement, set())
    settled = store.projects.task(project.id, job.id)
    latest = store.projects.get(project.id)
    assert settled.status == expected, settled.reason
    assert service.deliveries.claim(replacement) is None
    released, veto = service.git.publication_receipts(repo, project.id, attempt.publication_id)
    effect = store.get_effect(store.get_approval(waiting.approval_id).effect_id)
    if expected == JobStatus.DELIVERED:
        assert (released, veto, effect.status) == (revision, None, "succeeded")
        assert settled.delivery_sha == revision == git(repo, "rev-parse", project.ref)
        assert latest.delivery_sequence == 1 and latest.publishing_attempt is None
        assert service.cancel(project.id, job.id) == settled
    elif expected == JobStatus.CANCELLED:
        assert (released, veto, effect.status) == (None, base, "failed")
        assert latest.publishing_attempt is None and settled.delivery_sha is None
        with pytest.raises(GitError):
            service.git.publish_project_ref(
                repo, project.id, base, revision, publication_id=attempt.publication_id
            )
        assert latest.delivery_sequence == 0 and git(repo, "rev-parse", project.ref) == base
    else:
        assert settled.delivery_sha is None and latest.accepted_sha == base
        assert latest.publishing_attempt == attempt.id and effect.status == "executing"
        assert service.deliveries.attempt(attempt.id).failure_kind == "publication_unconfirmed"
        assert store.list_workspaces(attempt.session_id)[0].effective_root.is_dir()


def test_candidate_check_mutating_source_and_unregistered_ref_drift(repo: Path) -> None:
    script = "check-stable.py"
    (repo / script).write_text(
        "from pathlib import Path\n"
        "source = Path('tracked.txt')\n"
        "assert source.read_text().strip() == 'initial'\n"
        "if Path.cwd().name.startswith('project-candidate-'):\n"
        "    source.write_text('accidental test output')\n",
        encoding="utf-8",
    )
    git(repo, "add", "--", script)
    git(repo, "commit", "--only", "-qm", "check fixture", "--", script)
    initial, _ = initialization(repo)
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(initial["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    argv = (sys.executable, script)
    runner, first = finish_worker(service, lease, project, "mutation", (argv,))
    first = advance_freeze(runner, lease, project, first)
    first = advance_delivery(service, lease, first)
    (mutated,) = service.deliveries.history(first.id)
    assert first.status == JobStatus.ATTENTION and mutated.failure_kind == "source_modified"
    assert mutated.failed_command == argv and mutated.publication_id is None
    assert git(repo, "rev-parse", project.ref) == project.initial_sha

    runner, next_job = finish_worker(
        service, lease, project, "drift", ((sys.executable, "check.py"),)
    )
    next_job = advance_freeze(runner, lease, project, next_job)
    waiting = advance_delivery(service, lease, next_job, before_publish=True)
    assert waiting.approval_id
    external = service.git.build_commit(
        repo, project.initial_sha, "unregistered move", {"external.txt": (b"external", 0o100644)}
    )
    git(repo, "update-ref", project.ref, external, project.initial_sha)
    ApprovalService(service.store).decide_current(waiting.approval_id, approved=True, source="test")
    held = advance_delivery(service, lease, waiting)
    (attempt,) = service.deliveries.history(held.id)
    assert held.status == JobStatus.ATTENTION and attempt.failure_kind == "project_ref_changed"
    assert service.projects.get(project.id).accepted_sha == project.initial_sha
    assert service.projects.get(project.id).delivery_sequence == 0
    assert git(repo, "rev-parse", project.ref) == external


def test_candidate_timeout_records_the_interrupted_check(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = "check-latency.py"
    (repo / script).write_text(
        "from pathlib import Path\nimport time\n"
        "assert Path('tracked.txt').read_text().strip() == 'initial'\n"
        "if Path.cwd().name.startswith('project-candidate-'):\n    time.sleep(10)\n",
        encoding="utf-8",
    )
    git(repo, "add", "--", script)
    git(repo, "commit", "--only", "-qm", "latency check fixture", "--", script)
    initial, _ = initialization(repo)
    service = ProjectService(SQLiteStore(repo / ".patchloop" / "patchloop.db"))
    project = service.projects.get(initial["project_id"])
    lease = service.projects.acquire(project.id, "test", 600)
    argv = (sys.executable, script)
    runner, job = finish_worker(service, lease, project, "slow-check", (argv,))
    job = advance_freeze(runner, lease, project, job)
    execute = LocalProcessSandbox.execute

    def short_deadline(
        sandbox: LocalProcessSandbox, command: list[str], repository: Path, **limits: Any
    ) -> SandboxResult:
        if tuple(command) == argv:
            limits["timeout_seconds"] = 0.25
        return execute(sandbox, command, repository, **limits)

    monkeypatch.setattr(LocalProcessSandbox, "execute", short_deadline)
    job = advance_delivery(service, lease, job)
    (attempt,) = service.deliveries.history(job.id)
    assert job.status == JobStatus.ENVIRONMENT_ERROR and attempt.failure_kind == "check_timeout"
    assert attempt.failed_command == argv and not attempt.verification_ids
    assert attempt.publication_id is None and job.delivery_sha is None
    assert git(repo, "rev-parse", project.ref) == project.initial_sha


def test_no_change_checks_current_project_commit_in_clean_worktree(repo: Path) -> None:
    initial, _ = initialization(repo)
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = store.projects.get(initial["project_id"])
    lease = store.projects.acquire(project.id, "test", 600)
    passing = ((sys.executable, "new-check.py"),)
    failing = (("python", "--version"), (sys.executable, "check.py"))
    runner, good = finish_worker(service, lease, project, "already fixed", passing)
    runner, bad = finish_worker(service, lease, project, "old behavior", failing)
    # Stand in for a different task already integrated after both workers started.
    (repo / "new-check.py").write_text(
        "from pathlib import Path\nassert Path('tracked.txt').read_text().strip() == 'staged'\n"
        "Path('.coverage').write_text('test result')\n",
        encoding="utf-8",
    )
    git(repo, "add", "new-check.py")
    new = git(
        repo,
        "commit-tree",
        git(repo, "write-tree"),
        "-p",
        project.initial_sha,
        "-m",
        "new accepted version",
    )
    git(repo, "update-ref", project.ref, new, project.initial_sha)
    project = store.projects.update_project(project, accepted_sha=new)

    def restore_settled_marker(action: str, waiting: ProjectTask) -> None:
        if action == "workspace.pin_project_input":
            (handle,) = store.list_workspaces(waiting.check_session_id)
            (verification,) = store.list_verifications(handle.id)
            assert (
                verification.effect_id
                and store.get_effect(verification.effect_id).status == "succeeded"
            )
            handle.active_effect_id = verification.effect_id
            store.update_workspace(handle)

    good = advance_freeze(runner, lease, project, good, restore_settled_marker)
    assert good.status == JobStatus.READY, good.reason
    assert (
        good.start_sha == initial["accepted_sha"]
        and good.artifact_sha == new
        and good.delivery_sha is None
    )
    assert service.task_status(good)["artifact_kind"] == "already_satisfied"
    assert git(repo, "rev-parse", good.input_ref) == new
    (checked,) = store.list_workspaces(good.check_session_id)
    (worker,) = store.list_workspaces(good.session_id)
    assert (
        checked.effective_root != worker.effective_root
        and not (worker.effective_root / "new-check.py").exists()
    )
    (record,) = store.list_verifications(checked.id)
    assert (
        record.head == new
        and record.returncode == 0
        and (checked.effective_root / ".coverage").is_file()
    )
    assert (
        good.manifest
        and good.manifest.verification_ids == (record.id,)
        and good.manifest.plan_id is None
    )
    assert store.get_session(good.check_session_id).active_task_id is None
    bad = advance_freeze(runner, lease, project, bad)
    assert bad.status == JobStatus.ATTENTION and "exited" in (bad.reason or "")
    assert bad.manifest and len(bad.manifest.verification_ids) == 2
    assert (
        bad.artifact_sha is None
        and service.git.project_input_head(repo, project.id, bad.id) is None
    )
    assert git(repo, "rev-parse", project.ref) == new

    runner, foreign = finish_worker(service, lease, project, "foreign ref", passing)
    service.git.create_project_input(repo, project.id, foreign.id, new)
    foreign = advance_freeze(runner, lease, project, foreign)
    assert foreign.status == JobStatus.ATTENTION and "settled pin" in (foreign.reason or "")
    assert foreign.artifact_sha is None and foreign.delivery_sha is None
    assert git(repo, "rev-parse", foreign.input_ref) == new


def test_unattributed_changes_and_unsettled_pin_preserve_workspace(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial, _ = initialization(repo)
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = service.projects.get(initial["project_id"])
    lease = store.projects.acquire(project.id, "test", 600)
    checks = ((sys.executable, "check.py"),)
    for label, path in (("unknown", "other.py"), ("mixed", "answer.txt")):
        runner, job = finish_worker(service, lease, project, label, checks, write=label == "mixed")
        (handle,) = store.list_workspaces(job.session_id)
        (handle.effective_root / path).write_text("unrecorded change", encoding="utf-8")
        job = advance_freeze(runner, lease, project, job)
        assert job.status == JobStatus.ATTENTION and path in (job.reason or "")
        assert (
            job.artifact_sha is None
            and service.git.project_input_head(repo, project.id, job.id) is None
        )
        assert (handle.effective_root / path).is_file()
    runner, job = finish_worker(service, lease, project, "uncertain pin", checks, write=True)
    (handle,) = store.list_workspaces(job.session_id)
    pin = GitAdapter.create_project_input

    def lose_acknowledgement(
        adapter: GitAdapter, root: Path, project_id: str, job_id: str, revision: str
    ) -> None:
        pin(adapter, root, project_id, job_id, revision)
        raise OSError("lost Git acknowledgement")

    monkeypatch.setattr(GitAdapter, "create_project_input", lose_acknowledgement)

    def check_pending(action: str, waiting: ProjectTask) -> Dispatcher | None:
        nonlocal lease
        if action == "workspace.commit":
            assert (
                waiting.manifest and waiting.manifest.plan_id and waiting.manifest.verification_ids
            )
            assert store.get_commit_plan(waiting.manifest.plan_id).commit_revision is None
            blocked = CliRunner().invoke(
                app, ["workspace", "close", handle.id, "--repo", str(repo)]
            )
            assert blocked.exit_code and "retain worktree" in blocked.output
            assert store.get_session(job.session_id).active_task_id == job.freeze_id
            store.projects.release(lease)
            lease = store.projects.acquire(project.id, "replacement dispatcher", 600)
            return lease
        return None

    job = advance_freeze(runner, lease, project, job, check_pending)
    assert job.status == JobStatus.ATTENTION and job.artifact_sha is None, job.reason
    assert job.manifest and job.manifest.plan_id
    assert store.get_commit_plan(job.manifest.plan_id).commit_revision == git(
        repo, "rev-parse", job.input_ref
    )
    assert any(
        e.tool_name == "workspace.pin_project_input" and e.status == "unknown"
        for e in store.list_effects(job.freeze_id)
    )
    assert store.projects.claim_freeze(lease) is None
    blocked = CliRunner().invoke(app, ["workspace", "close", handle.id, "--repo", str(repo)])
    assert blocked.exit_code and handle.effective_root.is_dir()
    assert git(repo, "rev-parse", project.ref) == project.initial_sha


def test_frozen_input_survives_approved_worktree_cleanup(repo: Path) -> None:
    initial, _ = initialization(repo)
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = store.projects.get(initial["project_id"])
    lease = store.projects.acquire(project.id, "test", 600)
    runner, job = finish_worker(
        service,
        lease,
        project,
        "deliverable",
        ((sys.executable, "verify-answer.py", "deliverable"),),
        write=True,
    )
    job = advance_freeze(runner, lease, project, job)
    assert job.status == JobStatus.READY and job.artifact_sha, job.reason
    (handle,) = store.list_workspaces(job.session_id)
    args = ["workspace", "close", handle.id, "--repo", str(repo)]
    git(repo, "update-ref", job.input_ref, project.initial_sha, job.artifact_sha)
    blocked = CliRunner().invoke(app, args)
    assert blocked.exit_code == 1 and "retain worktree" in blocked.output
    git(repo, "update-ref", job.input_ref, job.artifact_sha, project.initial_sha)
    pending = CliRunner().invoke(app, args)
    assert pending.exit_code == 3 and handle.effective_root.is_dir()
    ApprovalService(store).decide_current(
        json.loads(pending.output)["approval_id"], approved=True, source="test"
    )
    closed = CliRunner().invoke(app, args)
    assert closed.exit_code == 0, closed.output
    assert not handle.effective_root.exists()
    assert git(repo, "show", job.input_ref + ":answer.txt") == "deliverable"
    assert git(repo, "rev-parse", project.ref) == job.start_sha == project.initial_sha


@pytest.mark.parametrize("moved", ["accepted", "input"])
def test_no_change_version_moves_between_pin_and_ready(
    repo: Path, monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    initial, _ = initialization(repo)
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    service = ProjectService(store)
    project = store.projects.get(initial["project_id"])
    lease = store.projects.acquire(project.id, "test", 600)
    runner, job = finish_worker(
        service, lease, project, "satisfied", ((sys.executable, "check.py"),)
    )
    new = git(
        repo, "commit-tree", git(repo, "write-tree"), "-p", project.initial_sha, "-m", "other task"
    )
    complete = integration.complete_maintenance

    def advance_common_version(workspace: WorkspaceService, task: Task) -> None:
        complete(workspace, task)
        if task.id == job.freeze_id:
            assert git(repo, "rev-parse", job.input_ref) == project.initial_sha
            if moved == "accepted":
                git(repo, "update-ref", project.ref, new, project.initial_sha)
                store.projects.update_project(project, accepted_sha=new)
            else:
                git(repo, "update-ref", job.input_ref, new, project.initial_sha)

    monkeypatch.setattr(integration, "complete_maintenance", advance_common_version)
    job = advance_freeze(runner, lease, project, job)
    assert job.status == JobStatus.ATTENTION and "changed" in (job.reason or "")
    assert job.artifact_sha is None and job.delivery_sha is None
    assert job.manifest and job.manifest.checked_base == job.start_sha == project.initial_sha
    assert git(repo, "rev-parse", project.ref) == (
        new if moved == "accepted" else project.initial_sha
    )
