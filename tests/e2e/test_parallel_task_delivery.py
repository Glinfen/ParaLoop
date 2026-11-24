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

from patchloop import cli
from patchloop.cli import app
from patchloop.domain import Task, ToolCall
from patchloop.execution.approvals import ApprovalService
from patchloop.persistence import SQLiteStore
from patchloop.persistence.project_delivery import DeliveryStore
from patchloop.persistence.projects import ProjectStore
from patchloop.project import integration
from patchloop.project.delivery import ProjectIntegrator
from patchloop.project.models import (
    ArtifactManifest,
    Dispatcher,
    IntentScope,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectStatus,
    ProjectTask,
    TaskSpec,
    now,
)
from patchloop.project.runner import ProjectRunner
from patchloop.project.service import ProjectService
from patchloop.providers.base import ModelMessage, ModelResponse, ModelUsage, ToolSpec
from patchloop.providers.fake import FakeProvider
from patchloop.sandbox import LocalProcessSandbox, SandboxResult
from patchloop.session.service import SessionService
from patchloop.sqlite_support import connect
from patchloop.workspace.git import GitAdapter, GitError
from patchloop.workspace.ownership import WorkspaceConflict
from patchloop.workspace.service import WorkspaceService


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
    inline: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    checks = repo.parent / "checks.json"
    command_argv = argv or [sys.executable, "check.py"]
    checks.write_text(json.dumps({"checks": [command_argv]}), encoding="utf-8")
    args = ["init", "--base", "HEAD", "--sandbox", "local"]
    if coordination:
        args.extend(["--coordination", coordination])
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
    assert first_session["checks"] == [[sys.executable, "check.py"]]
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
                    "SELECT task_id,repository_path FROM workspace_leases WHERE lease_expires_at>? "
                    "AND task_id IN (SELECT value FROM json_each(?))",
                    (now().isoformat(), json.dumps([j.runtime_id for j in jobs.values()])),
                ).fetchall()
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
            events = store.list_events(jobs[1].session_id)
            admitted = {e.data.get("event_id") for e in events if e.type == "input/admitted"}
            peers = [
                d["task"]
                for e in events
                if e.type == "project/intent_advisory" and e.id in admitted
                for d in e.data["declarations"]
                if d["task"] != jobs[1].id
            ]
            assert sorted(peers) == sorted(jobs[n].id for n in related)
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
                    "patchloop",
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
                "patchloop",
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
                    "patchloop",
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
                    "SELECT task_id,repository_path FROM workspace_leases "
                    "WHERE task_id IN (?,?) AND lease_expires_at>?",
                    (a["runtime_task_id"], b["runtime_task_id"], now().isoformat()),
                ).fetchall()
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
            assert len(combined["results"]) == 3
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


def test_native_intent_before_writes_and_withdrawal_before_admission(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from patchloop.project.coordination import IntentAdvisory
    from patchloop.project.models import IntentScope

    initial, _ = initialization(repo, coordination="intent_advisory_v1")
    db = repo / ".patchloop" / "patchloop.db"
    service = ProjectService(SQLiteStore(db))
    project = service.projects.get(initial["project_id"])
    lease = service.projects.acquire(project.id, "advisory", 600)
    keys = ("GET /reports", "GET /summary")
    jobs = {
        label: service.projects.submit(
            project.id,
            label,
            TaskSpec(
                goal=label,
                checks=project.checks.checks,
                scopes=tuple(IntentScope(kind="api", key=k, operation="rename") for k in keys)
                if label == "A"
                else (),
            ),
        )
        for label in ("A", "B")
    }
    received: dict[str, list[list[str]]] = {"A": [], "B": []}
    schemas: dict[str, dict] = {}
    usage = ModelUsage(
        input_tokens=10,
        output_tokens=6,
        cost_status="estimated",
        input_tokens_reported=True,
        output_tokens_reported=True,
    )

    def environment(task: Task) -> SessionService:
        label = task.goal.splitlines()[0]

        class Model:
            name = "scripted-intent"
            binding = task.execution.provider

            def complete(
                self, messages: list[ModelMessage], tools: list[ToolSpec]
            ) -> ModelResponse:
                plan = next(t for t in tools if t.name in ("update_plan", "rewrite_todo_list"))
                assert "scopes" in plan.parameters["properties"]
                assert schemas.setdefault(label, plan.parameters) == plan.parameters
                assert not any(t.name == "coordinate_task" for t in tools)
                received[label].append(
                    [
                        json.loads(m.content.split("\n", 1)[1])["key"]
                        for m in messages
                        if m.role == "user"
                        and m.content.startswith("[Parallel project observation")
                    ]
                )
                n = len(received[label])
                if label == "B" and n in (1, 3):
                    args: dict[str, Any] = {
                        "items": [{"description": "Implement the endpoint"}],
                        "scopes": [
                            {"kind": "api", "key": k, "operation": "extend"}
                            for k in (keys if n == 1 else keys[:1])
                        ],
                    }
                    if plan.name == "rewrite_todo_list":
                        old = service.store.get_checkpoint(task.id).plan
                        args["expected_revision"] = old.revision if old else 0
                        if old:
                            args["items"][0]["id"] = old.items[0].id
                    call = ToolCall(name=plan.name, arguments=args)
                elif (label == "A" and n == 1) or (label == "B" and n in (2, 4)):
                    call = ToolCall(
                        name="create_file", arguments={"path": f"{label}-{n}.txt", "content": label}
                    )
                else:
                    return ModelResponse(content="Done", usage=usage)
                return ModelResponse(tool_calls=[call], usage=usage)

        return cli._session_runtime_service(cli.WorkspaceServices(repo), task, provider=Model())

    runner = ProjectRunner(service, environment)

    def advance(label: str, *, resume: bool = False) -> ProjectTask:
        other = {j.id for k, j in jobs.items() if k != label}
        for i in range(8):
            job = service.projects.task(project.id, jobs[label].id)
            if job.status == JobStatus.FREEZING:
                return job
            if job.approval_id:
                approval = service.store.get_approval(job.approval_id)
                if service.store.get_effect(approval.effect_id).tool_name == "create_file" and (
                    i or not resume
                ):
                    return job
                ApprovalService(service.store).decide_current(
                    approval.id, approved=True, source="test"
                )
            claim = service.projects.claim(lease, other)
            assert claim and claim.id == job.id, (job.status, job.reason)
            runner._drive(lease, project, claim)
        pytest.fail("worker did not reach an edit approval or freeze")

    advance("A")
    assert received["A"] == [[]]
    advance("B")
    assert received["B"] == [[], list(keys)]
    for job in jobs.values():
        (handle,) = service.store.list_workspaces(job.session_id)
        assert not git(handle.effective_root, "status", "--porcelain")
    notices = IntentAdvisory(service, project, jobs["A"]).next_messages()
    assert [e.data["key"] for e in notices] == list(keys)
    assert all({v["source"] for v in e.data["declarations"]} == {"user", "worker"} for e in notices)
    assert not IntentAdvisory(service, project, jobs["B"]).next_messages()
    advance("B", resume=True)
    # A had an unadmitted event for each target. The withdrawn one must not survive restart.
    restarted = ProjectService(SQLiteStore(db))
    assert [e.id for e in IntentAdvisory(restarted, project, jobs["A"]).next_messages()] == [
        notices[0].id
    ]
    assert not IntentAdvisory(restarted, project, jobs["B"]).next_messages()
    # Replay the old selection to simulate the peer committing a withdrawal between
    # the observation read and input/admitted. Only A's still-valid notice may enter.
    monkeypatch.setattr(IntentAdvisory, "next_messages", lambda self: notices)
    a = advance("A", resume=True)
    assert a.status == JobStatus.FREEZING, a.reason
    assert received["A"] == [[], [keys[0]]]
    assert not any(
        e.type == "input/admitted" and e.data.get("event_id") == notices[1].id
        for e in service.store.list_events(a.session_id)
    )
    a = advance_freeze(runner, lease, project, a)
    assert a.manifest and a.manifest.user_input
    assert not a.manifest.user_input.turns  # Advisory observations were never human turns.
    a = advance_delivery(service, lease, a)
    assert (
        a.status == JobStatus.DELIVERED
        and service.result(project.id, [a.session_id])["accepted_checks"]["joint_status"]
        == "not_registered"
    )


def test_directed_handoff_on_fresh_requests_across_approval_resumes(repo: Path) -> None:
    from patchloop.project.coordination import DirectedCoordination, HandoffInput
    from patchloop.project.models import IntegrationAttempt
    from patchloop.project.rework import matching_handoffs

    projection, _ = initialization(repo, coordination="directed_v1")
    assert projection["coordination"] == "directed_v1"
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    project = store.projects.get(projection["project_id"])
    service = ProjectService(store)
    lease = store.projects.acquire(project.id, "handoff-test", 600)
    received: dict[str, list[list[dict]]] = {label: [] for label in ("A", "B", "C", "D")}
    channels = {"A": "project/received_propose", "B": "project/conflict"}
    jobs = {}

    def environment(task: Task) -> SessionService:
        label = task.goal.splitlines()[0]

        class Model:
            name = "scripted-handoff"
            binding = task.execution.provider

            def complete(
                self, messages: list[ModelMessage], tools: list[ToolSpec]
            ) -> ModelResponse:
                assert any(t.name == "coordinate_task" for t in tools)
                notices = [
                    json.loads(m.content.split("\n", 1)[1])
                    for m in messages
                    if m.role == "user" and m.content.startswith("[Parallel project observation")
                ]
                received[label].append(notices)
                turn = len(received[label])
                signal = next((n for n in notices if n["kind"] == channels.get(label)), None)
                if label == "D" and turn == 1:
                    call = ToolCall(name="read_file", arguments={"path": "check.py"})
                elif turn == 1:
                    call = ToolCall(
                        name="replace_text",
                        arguments={"path": "tracked.txt", "old_text": "initial", "new_text": label},
                    )
                elif (label, turn) in {("A", 3), ("B", 2)}:
                    assert (
                        signal
                        and signal["path"] == "tracked.txt"
                        and "common base" in signal["excerpt"]
                    )
                    call = ToolCall(
                        name="coordinate_task",
                        arguments={
                            "issue": signal["issue"],
                            "version": signal["version"],
                            "action": "propose" if label == "B" else "reply",
                            "message": "Suggestion " + label,
                        },
                    )
                else:
                    call = ToolCall(
                        name="create_file",
                        arguments={"path": f"marker-{label}-{turn}.txt", "content": label},
                    )
                return ModelResponse(
                    tool_calls=[call],
                    usage=ModelUsage(
                        input_tokens=20,
                        output_tokens=8,
                        cost_status="estimated",
                        input_tokens_reported=True,
                        output_tokens_reported=True,
                    ),
                )

        return cli._session_runtime_service(cli.WorkspaceServices(repo), task, provider=Model())

    runner = ProjectRunner(service, environment)

    def until_wait(label: str, operation: str, *, resume: bool = False) -> None:
        other = {j.id for k, j in jobs.items() if k != label}
        for attempt in range(9):
            job = store.projects.task(project.id, jobs[label].id)
            if job.approval_id:
                approval = store.get_approval(job.approval_id)
                if approval.status == "pending":
                    if store.get_effect(approval.effect_id).tool_name == operation and (
                        attempt or not resume
                    ):
                        return
                    ApprovalService(store).decide_current(approval.id, approved=True, source="test")
            claimed = store.projects.claim(lease, other)
            assert claimed and claimed.id == job.id, (job.status, job.reason)
            runner._drive(lease, project, claimed)
        pytest.fail(f"{label} did not reach {operation}")

    for label in ("A", "B"):
        jobs[label] = store.projects.submit(
            project.id,
            label,
            TaskSpec(goal=label, checks=((sys.executable, "verify-answer.py", label),)),
        )
        until_wait(label, "create_file")
    until_wait("A", "create_file", resume=True)
    until_wait("B", "create_file", resume=True)
    assert not received["A"][0]
    assert [n["kind"] for n in received["B"][0]] == ["project/brief"]
    assert received["B"][0][0]["confirmed_peer_paths"] == ["tracked.txt"]
    assert [n["kind"] for n in received["B"][-1]].count("project/conflict") == 1
    assert [n["message"] for n in received["B"][-1] if n["kind"] == "project/received_reply"] == [
        "Suggestion A"
    ]
    assert [n["message"] for n in received["A"][-1] if n["kind"] == "project/received_propose"] == [
        "Suggestion B"
    ]
    signal = next(n for n in received["B"][-1] if n["kind"] == "project/conflict")
    channel = DirectedCoordination(service, project, jobs["B"])
    args = HandoffInput(
        issue=signal["issue"], version=signal["version"], action="propose", message="another"
    )
    assert "already" in channel.send(args)
    assert not channel.next_messages()
    frozen = {
        label: git(store.list_workspaces(job.session_id)[0].effective_root, "stash", "create")
        for label, job in jobs.items()
    }
    b = jobs["B"].model_copy(update={"artifact_sha": frozen["B"]})
    attempt = IntegrationAttempt(
        job_id=b.id,
        expected_sha=frozen["A"],
        expected_sequence=1,
        artifact_sha=frozen["B"],
        config_digest=project.config_digest,
        sources=(),
        dispatcher=lease,
    )
    matching = matching_handoffs(service, project, b, [jobs["A"]], attempt, repo, ["tracked.txt"])
    assert len(matching) == 1 and matching[0]["reply"] == "Suggestion A"
    assert not matching_handoffs(
        service,
        project,
        b,
        [jobs["A"]],
        attempt.model_copy(update={"expected_sha": project.initial_sha}),
        repo,
        ["tracked.txt"],
    )
    # An external edit does not belong to either confirmed version.
    (store.list_workspaces(jobs["A"].session_id)[0].effective_root / "tracked.txt").write_bytes(
        b"external\n"
    )
    assert "no longer current" in channel.send(args)
    assert not channel.next_messages()

    # D has three older siblings. Admit two briefs first and carry the third to its next turn.
    for label, before in (("C", "replace_text"), ("D", "create_file")):
        jobs[label] = store.projects.submit(
            project.id, label, TaskSpec(goal=label, checks=project.checks.checks)
        )
        until_wait(label, before)
    first, second = received["D"]
    assert [n["peer"] for n in first if n["kind"] == "project/brief"] == [
        jobs["A"].id,
        jobs["B"].id,
    ]
    assert any(n["kind"] == "project/brief" and n["peer"] == jobs["C"].id for n in second)


@pytest.mark.parametrize("mode", ["peer_notes_v1", "shared_work_v1"])
def test_workers_choose_and_transfer_a_part_through_approved_calls(repo: Path, mode: str) -> None:
    projection, _ = initialization(repo, coordination=mode)
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    project = store.projects.get(projection["project_id"])
    service = ProjectService(store)
    lease = store.projects.acquire(project.id, "work-part-test", 600)
    jobs, turns = {}, {"A": 0, "B": 0}
    notices = {"A": set(), "B": set()}
    shared = mode == "shared_work_v1"
    usage = ModelUsage(
        input_tokens=20,
        output_tokens=8,
        cost_status="estimated",
        input_tokens_reported=True,
        output_tokens_reported=True,
    )

    def environment(task: Task) -> SessionService:
        label = task.goal.splitlines()[0]
        other = "B" if label == "A" else "A"

        class Model:
            name = "work-part-script"
            binding = project.execution.provider

            def complete(self, messages, tools):
                specs = {t.name for t in tools}
                assert "send_peer_note" in specs
                assert ("apply_shared_work" in specs) == shared
                seen = [
                    json.loads(m.content.split("\n", 1)[1])
                    for m in messages
                    if m.role == "user" and m.content.startswith("[Parallel project observation")
                ]
                notices[label].update(m["kind"] for m in seen)
                turn = turns[label]
                turns[label] += 1
                if turn == 0:
                    name, args = "create_file", {"path": f"start-{label}", "content": label}
                elif turn == 1:
                    name, args = (
                        "send_peer_note",
                        {"peer": jobs[other].id, "message": "shared idea"},
                    )
                    if shared:
                        if label == "B":
                            name, args = "offer_work_part", {**args, "owner": "peer"}
                        else:
                            name, args = "accept_work_part", {"peer": jobs[other].id}
                elif label == "A" and turn == 2:
                    name, args = "create_file", {"path": "part.txt", "content": "owned by A\n"}
                elif shared and turn == 3:
                    name = "publish_work_part" if label == "A" else "apply_shared_work"
                    args = {"peer": jobs[other].id, "path": "part.txt"}
                    if label == "B":
                        part = next(m for m in seen if m["kind"] == "project/heard_part")
                        args["artifact"] = part["artifact"]
                        assert "content" not in part and "base_text" not in part
                else:
                    name, args = "create_file", {"path": f"wait-{label}-{turn}", "content": label}
                return ModelResponse(usage=usage, tool_calls=[ToolCall(name=name, arguments=args)])

        return cli._session_runtime_service(cli.WorkspaceServices(repo), task, provider=Model())

    runner = ProjectRunner(service, environment)

    def advance(label):
        j = store.projects.task(project.id, jobs[label].id)
        if j.approval_id:
            ApprovalService(store).decide_current(j.approval_id, approved=True, source="test")
        claimed = store.projects.claim(lease, {other.id for k, other in jobs.items() if k != label})
        assert claimed and claimed.id == j.id
        runner._drive(lease, project, claimed)
        j = store.projects.task(project.id, j.id)
        assert j.status == JobStatus.WAITING, (label, j.status, j.reason)
        return store.get_effect(store.get_approval(j.approval_id).effect_id).tool_name

    for label in ("A", "B"):
        jobs[label] = store.projects.submit(
            project.id,
            label,
            TaskSpec(goal=label, checks=((sys.executable, "verify-answer.py", label),)),
        )
        for _ in range(4):
            if advance(label) == "create_file":
                break
        else:
            pytest.fail("worker did not reach first edit")
    assert advance("B") == ("offer_work_part" if shared else "send_peer_note")
    assert advance("B") == "create_file"
    assert advance("A") == ("accept_work_part" if shared else "send_peer_note")
    assert advance("A") == "create_file"
    if shared:
        assert advance("A") == "publish_work_part"
        assert advance("A") == "create_file"
        assert advance("B") == "apply_shared_work"
        assert advance("B") == "create_file"
        recipient = store.list_workspaces(jobs["B"].session_id)[0]
        assert (recipient.effective_root / "part.txt").read_text() == "owned by A\n"
        record = next(c for c in store.list_changes(recipient.id) if c.path == "part.txt")
        effect = store.get_effect(record.effect_ids[-1])
        assert effect.tool_name == "apply_shared_work" and effect.file_preconditions
        assert effect.status == "succeeded"
    else:
        assert "project/heard_note" in notices["A"]
    assert all("project/peer_brief" in v for v in notices.values())


@pytest.mark.parametrize("mode", ["receipt_optional_v1", "receipt_required_v1"])
def test_interface_receipt_scopes_write_gate_across_approvals(repo: Path, mode: str) -> None:
    source = "class Editor:\n    def edit_file(self, path):\n        return path\n"
    (repo / "api.py").write_text(source)
    git(repo, "add", "api.py")
    git(repo, "commit", "-qm", "interface fixture", "--", "api.py")
    projection, _ = initialization(repo, coordination=mode)
    store = SQLiteStore(repo / ".patchloop" / "patchloop.db")
    project = store.projects.get(projection["project_id"])
    service = ProjectService(store)
    lease = store.projects.acquire(project.id, "receipt-test", 600)
    jobs, requests = {}, {"A": 0, "B": 0}
    held = mode == "receipt_required_v1"
    usage = ModelUsage(
        input_tokens=20,
        output_tokens=8,
        cost_status="estimated",
        input_tokens_reported=True,
        output_tokens_reported=True,
    )

    def environment(task: Task) -> SessionService:
        label = task.goal.splitlines()[0]

        class Model:
            name = "receipt-script"
            binding = project.execution.provider

            def complete(self, messages, tools):
                assert "respond_interface" in {tool.name for tool in tools}
                turn = requests[label]
                requests[label] += 1
                if label == "A" and turn == 0:
                    name, args = (
                        "replace_text",
                        {
                            "path": "api.py",
                            "old_text": "def edit_file(",
                            "new_text": "def edit_files(",
                        },
                    )
                elif label == "B" and turn == 0:
                    name, args = "read_file", {"path": "api.py"}
                elif label == "B" and turn in (1, 4):
                    name, args = (
                        "replace_text",
                        {
                            "path": "api.py",
                            "old_text": "return path",
                            "new_text": "return str(path)",
                        },
                    )
                elif label == "B" and turn == 3:
                    notices = [
                        json.loads(m.content.split("\n", 1)[1])
                        for m in messages
                        if m.role == "user"
                        and m.content.startswith("[Parallel project observation")
                    ]
                    notice = next(n for n in notices if n["kind"] == "project/interface_notice")
                    name, args = (
                        "respond_interface",
                        {
                            "interface_id": notice["interface_id"],
                            "depends_on": "path is passed to editor",
                            "plan": "retain the conversion at the shared entry",
                            "joint_check": "multiple paths converted once",
                        },
                    )
                else:
                    name, args = "create_file", {"path": f"marker-{label}{turn}", "content": label}
                return ModelResponse(usage=usage, tool_calls=[ToolCall(name=name, arguments=args)])

        return cli._session_runtime_service(cli.WorkspaceServices(repo), task, provider=Model())

    runner = ProjectRunner(service, environment)

    def advance(label):
        j = store.projects.task(project.id, jobs[label].id)
        if j.approval_id:
            ApprovalService(store).decide_current(j.approval_id, approved=True, source="test")
        claimed = store.projects.claim(lease, {other.id for k, other in jobs.items() if k != label})
        assert claimed and claimed.id == j.id
        runner._drive(lease, project, claimed)
        j = store.projects.task(project.id, j.id)
        assert j.status == JobStatus.WAITING, (j.reason, label, requests)
        return store.get_effect(store.get_approval(j.approval_id).effect_id).tool_name

    for label in ("A", "B"):
        jobs[label] = store.projects.submit(
            project.id,
            label,
            TaskSpec(goal=label, checks=((sys.executable, "verify-answer.py", label),)),
        )
        for _ in range(5):
            if advance(label) == "replace_text":
                break
        else:
            pytest.fail("did not reach a proposed edit")
        assert advance(label) == "create_file"
    target = store.list_workspaces(jobs["B"].session_id)[0].effective_root / "api.py"
    assert ("return str(path)" in target.read_text()) == (not held)
    events = store.list_events(jobs["B"].session_id)
    writes = [e.data["outcome"] for e in events if e.type == "project/interface_write"]
    assert writes == (["receipt_required"] if held else ["allowed_without_receipt"])
    if held:
        assert advance("B") == "respond_interface"
        assert advance("B") == "replace_text"
        assert advance("B") == "create_file"
        assert "return str(path)" in target.read_text()
        assert any(
            e.type == "project/interface_peer_receipt"
            for e in store.list_events(jobs["A"].session_id)
        )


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
    responses.append(ModelResponse(content="Done", usage=usage))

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
        service, lambda task: cli._session_runtime_service(services, task, provider=model)
    )
    job = (
        repair
        or submitted
        or service.projects.submit(
            project.id, label.replace(" ", "-"), TaskSpec(goal=label, checks=checks)
        )
    )
    for _ in range(8):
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


@pytest.mark.parametrize("first", ["A", "B"])
def test_joint_check_blocks_clean_merge_in_either_order_and_keeps_user_input(
    repo: Path, first: str
) -> None:
    from patchloop.project.models import JointCheck
    from patchloop.project.rework import _user_excerpts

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
        result = cli_runner.invoke(
            app, [*base, *args, "--", sys.executable, "verify-answer.py", label, f"{label}.txt"]
        )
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
    assert [r["command"][-1] for r in final["results"]] == [
        "check.py",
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
from patchloop.execution.ownership import ExecutionOwnershipManager, LeasePolicy
from patchloop.persistence import SQLiteStore
from patchloop.project import workspaces
from patchloop.project.delivery import ProjectIntegrator
from patchloop.project.models import Dispatcher
from patchloop.project.service import ProjectService
from patchloop.workspace.git import GitAdapter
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
        from patchloop.sqlite_support import connect_write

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
    assert attempt.failed_command == argv and len(attempt.verification_ids) == 1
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
