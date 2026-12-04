"""Project recovery across admission, dispatcher replacement and prior runtime schemas."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from patchloop.domain import TaskExecutionConfig
from patchloop.execution.models import ControlStatus, Effect
from patchloop.execution.ownership import ExecutionOwnershipManager
from patchloop.execution.policy import PolicyAction, PolicyRule, PolicyRuleEffect, ResourceKind
from patchloop.persistence import SQLiteStore
from patchloop.project.intent import startup_observation
from patchloop.project.models import (
    ArtifactManifest,
    Checks,
    IntegrationAttempt,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectStatus,
    TaskSpec,
    WorkerTestHandoff,
)
from patchloop.project.rework import _worker_test_evidence, repair_spec
from patchloop.project.runner import ProjectRunner
from patchloop.project.service import ProjectService
from patchloop.sandbox import create_command_sandbox
from patchloop.session.service import SessionService
from patchloop.sqlite_support import connect_write


def active(store: SQLiteStore, root: Path) -> Project:
    return store.projects.register(
        Project(
            identity="test",
            repository=root,
            common_dir=root,
            initial_sha="a" * 40,
            checks=Checks(checks=(("python", "--version"),)),
            env_file=None,
            execution=TaskExecutionConfig.for_new_task(sandbox_backend="local"),
            policy_fingerprint="",
            config_digest="frozen",
            accepted_sha="a" * 40,
            status=ProjectStatus.ACTIVE,
        )
    )


def test_concurrent_ids_fifo_and_takeover_with_live_worker(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    db = store.projects
    project = active(store, tmp_path)
    spec = TaskSpec(goal="implement", checks=project.checks.checks)
    with ThreadPoolExecutor(max_workers=4) as pool:
        retried = list(pool.map(lambda _: db.submit(project.id, "A", spec), range(4)))
    assert len({j.id for j in retried}) == 1
    b = db.submit(project.id, "B", spec)
    c = db.submit(project.id, "C", spec)
    old = db.acquire(project.id, "old", 30, max_workers=2)
    a = db.claim(old, set())
    assert a and a.sequence == 1
    second = db.claim(old, {a.id})
    assert second and second.id == b.id
    assert db.claim(old, {a.id, b.id}) is None
    sessions = SessionService(store)
    sessions.create(str(tmp_path), session_id=a.session_id)
    task = sessions.start_task(a.session_id, spec.goal, task_id=a.runtime_id)
    manager = ExecutionOwnershipManager(store)
    ownership = manager.acquire(
        session_id=a.session_id, task_id=task.id, owner_id="still-alive", repository=task.repository
    )
    try:
        with connect_write(store.path) as conn:
            conn.execute("UPDATE project_dispatchers SET expires_at=0")
        new = db.acquire(project.id, "new", 30)
        assert db.get(project.id).max_workers == 2
        assert new.generation > old.generation
        with pytest.raises(ProjectConflict, match=r"expired|replaced"):
            db.transition(old, second, status=JobStatus.READY)
        db.release(old)
        adopted = db.claim(new, set())
        assert adopted and adopted.id == b.id and adopted.runtime_id == second.runtime_id
        assert db.claim(new, {b.id}) is None
        with pytest.raises(ProjectConflict, match="no eligible freeze"):
            db.transition(new, adopted, status=JobStatus.READY)
        db.transition(new, adopted, status=JobStatus.FREEZING, phase="freeze")
        db.update_project(db.get(project.id), accepted_sha="b" * 40)
        third = db.claim(new, set())
        assert third and third.id == c.id and third.start_sha == "b" * 40
        assert db.task(project.id, a.id).start_sha == "a" * 40
        with pytest.raises(ProjectConflict, match="immutable"):
            db.transition(new, third, start_sha="c" * 40)
        # Cancellation can race admission. A stale reader still cancels the claimed task.
        cancelled = db.cancel(c)
        assert cancelled.cancel_requested and cancelled.status == JobStatus.DEVELOPING
        sessions.create(str(tmp_path), session_id=c.session_id)
        with pytest.raises(ProjectConflict, match="no longer eligible"):
            sessions.start_task(c.session_id, spec.goal, task_id=c.runtime_id)
        ProjectRunner(ProjectService(store), lambda _: sessions)._settle_cancels(new, set())
        assert db.task(project.id, c.id).status == JobStatus.CANCELLED
        assert db.task(project.id, a.id).status == JobStatus.DEVELOPING
    finally:
        manager.release(ownership)


def test_dispatcher_resize_counts_old_workers_and_keeps_legacy_inputs(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    db = store.projects
    project = active(store, tmp_path)
    # Existing projects carry their frozen input digest and no capacity field.
    with connect_write(store.path) as conn:
        conn.execute("UPDATE projects SET payload_json=json_remove(payload_json,'$.max_workers')")
    assert db.get(project.id).max_workers == 8
    spec = TaskSpec(goal="change", checks=project.checks.checks)
    jobs = [db.submit(project.id, str(n), spec) for n in range(10)]
    original = db.acquire(project.id, "original", 30)
    claimed = set()
    for job in jobs[:8]:
        worker = db.claim(original, claimed)
        assert worker and worker.id == job.id
        claimed.add(worker.id)
    assert db.claim(original, claimed) is None

    sessions = SessionService(store)
    first = jobs[0]
    sessions.create(str(tmp_path), session_id=first.session_id)
    task = sessions.start_task(first.session_id, spec.goal, task_id=first.runtime_id)
    manager = ExecutionOwnershipManager(store)
    owner = manager.acquire(
        session_id=first.session_id,
        task_id=task.id,
        owner_id="old-worker",
        repository=task.repository,
    )
    try:
        db.release(original)
        reduced = db.acquire(project.id, "replacement", 30, max_workers=2)
        with pytest.raises(ProjectConflict, match="another dispatcher"):
            db.acquire(project.id, "rival", 30, max_workers=1)
        # One old execution and one resumed reservation fill the new limit.
        adopted = db.claim(reduced, set())
        assert adopted and adopted.id == jobs[1].id
        assert db.claim(reduced, {adopted.id}) is None
    finally:
        manager.release(owner)
    resumed = db.claim(reduced, {adopted.id})
    assert resumed and resumed.id == first.id
    assert db.claim(reduced, {adopted.id, resumed.id}) is None
    db.release(reduced)
    with pytest.raises(ValueError):
        db.acquire(project.id, "invalid", 30, max_workers=0)
    assert db.get(project.id).max_workers == 2

    expanded = db.acquire(project.id, "expanded", 30, max_workers=10)
    claimed.clear()
    for job in jobs:
        worker = db.claim(expanded, claimed)
        assert worker and worker.id == job.id and worker.start_sha == project.accepted_sha
        claimed.add(worker.id)
    persisted = ProjectService(SQLiteStore(store.path)).projects.get(project.id)
    assert persisted.max_workers == 10 and persisted.config_digest == project.config_digest
    db.release(expanded)


def test_v11_upgrade_keeps_existing_session_and_task(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    store = SQLiteStore(path)
    sessions = SessionService(store)
    session = sessions.create(str(tmp_path))
    task = sessions.start_task(session.id, "previous task")
    with connect_write(path) as db:
        for table in (
            "project_integration_attempts",
            "project_dispatchers",
            "project_tasks",
            "projects",
        ):
            db.execute(f"DROP TABLE {table}")
        db.execute("UPDATE patchloop_schema_migrations SET version=11 WHERE component='runtime'")
    upgraded = SQLiteStore(path)
    assert upgraded.last_migration_backup is not None
    assert upgraded.get_session(session.id).active_task_id == task.id
    assert upgraded.get_task(task.id).goal == "previous task"
    assert upgraded.projects.for_session(session.id) is None
    assert active(upgraded, tmp_path).status == ProjectStatus.ACTIVE


@pytest.mark.parametrize("legacy", ["parallel_v12", "main_v12", "main_v13"])
def test_both_published_v12_schemas_keep_their_existing_data(tmp_path: Path, legacy: str) -> None:
    path = tmp_path / "previous.db"
    store = SQLiteStore(path)
    sessions = SessionService(store)
    session = sessions.create(str(tmp_path))
    task = sessions.start_task(session.id, "existing task")
    if legacy == "parallel_v12":
        project = active(store, tmp_path)
        job = store.projects.submit(project.id, "original", TaskSpec(goal="existing job"))
        missing = ["session_request_inputs", "session_window_nodes", "session_content"]
    else:
        missing = [
            "project_integration_attempts",
            "project_dispatchers",
            "project_tasks",
            "projects",
        ]
    with connect_write(path) as db:
        for table in missing:
            db.execute(f"DROP TABLE {table}")
        db.execute(
            "UPDATE patchloop_schema_migrations SET version=? WHERE component='runtime'",
            (13 if legacy == "main_v13" else 12,),
        )
    upgraded = SQLiteStore(path)
    assert upgraded.last_migration_backup
    assert upgraded.get_task(task.id) == task
    with connect_write(path) as db:
        assert set(missing) <= {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
    if legacy == "parallel_v12":
        assert upgraded.projects.task(project.id, job.id) == job
        assert upgraded.projects.get(project.id).task_budget is None
    else:
        assert active(upgraded, tmp_path).status == ProjectStatus.ACTIVE


def test_startup_observation_uses_only_earlier_unfinished_originals(tmp_path: Path) -> None:
    from patchloop.project.models import IntentScope

    service = ProjectService(SQLiteStore(tmp_path / "state.db"))
    project = active(service.store, tmp_path)
    jobs = service.projects
    scope = IntentScope(kind="api", key="GET /reports", operation="rename")
    a = jobs.submit(project.id, "a", TaskSpec(goal="Rename API", scopes=(scope,)))
    cancelled = jobs.submit(project.id, "cancel", TaskSpec(goal="Discard"))
    jobs.cancel(cancelled)
    b = jobs.submit(
        project.id,
        "b",
        TaskSpec(goal="Export", scopes=(scope.model_copy(update={"operation": "extend"}),)),
    )
    jobs.submit(project.id, "later", TaskSpec(goal="Must not appear"))
    assert startup_observation(service, project, b) is None
    for mode in (
        "intent_advisory_v1",
        "directed_v1",
        "peer_notes_v1",
        "shared_work_v1",
        "receipt_optional_v1",
        "receipt_required_v1",
    ):
        enabled = project.model_copy(update={"coordination": mode})
        assert startup_observation(service, enabled, a) is None
        assert (
            startup_observation(service, enabled, b.model_copy(update={"repair_for": a.id})) is None
        )
        notice = json.loads(startup_observation(service, enabled, b))
        assert [p["session"] for p in notice["sessions"]] == [a.session_id]
        assert notice["sessions"][0]["declared_conflicts"] == [
            {"kind": "api", "target": "GET /reports", "risk": "may_break_existing_use"}
        ]
    jobs.cancel(a)
    assert startup_observation(service, enabled, b) is None


def test_freeze_requires_evidence_for_each_requested_check(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    project = active(store, tmp_path)
    jobs = store.projects
    jobs.submit(project.id, "work", TaskSpec(goal="work", checks=(("check-a",), ("check-b",))))
    lease = jobs.acquire(project.id, "dispatcher", 30)
    claimed = jobs.claim(lease, set())
    assert claimed is not None
    job = jobs.transition(lease, claimed, status=JobStatus.FREEZING, phase="freeze")
    manifest = ArtifactManifest(
        checked_base=project.initial_sha, paths={"file": "digest"}, verification_ids=("first",)
    )
    job = jobs.transition(lease, job, manifest=manifest)
    with pytest.raises(ProjectConflict, match="no eligible freeze"):
        jobs.transition(lease, job, status=JobStatus.READY, artifact_sha="b" * 40)


def test_previous_ready_record_is_adopted_for_freeze_only(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    project = active(store, tmp_path)
    job = store.projects.submit(
        project.id, "old", TaskSpec(goal="work", checks=project.checks.checks)
    )
    lease = store.projects.acquire(project.id, "new dispatcher", 30)
    claimed = store.projects.claim(lease, set())
    assert claimed and claimed.id == job.id
    previous = claimed.model_copy(
        update={"status": JobStatus.READY, "phase": "awaiting_integration"}
    )
    with connect_write(store.path) as db:
        db.execute(
            "UPDATE project_tasks SET status=?,payload_json=? WHERE id=?",
            (previous.status, previous.model_dump_json(exclude={"manifest"}), job.id),
        )
    assert (
        ProjectService(store).task_status(store.projects.task(project.id, job.id))["status"]
        == JobStatus.FREEZING
    )
    assert store.projects.claim(lease, set()) is None
    freeze = store.projects.claim_freeze(lease)
    assert freeze and freeze.id == job.id and freeze.start_sha == project.initial_sha
    assert freeze.artifact_sha is None and freeze.delivery_sha is None


def test_cancel_fences_artifact_effect_before_session_control_arrives(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    project = active(store, tmp_path)
    store.projects.submit(project.id, "cancel", TaskSpec(goal="work", checks=project.checks.checks))
    lease = store.projects.acquire(project.id, "test", 30)
    dev = store.projects.claim(lease, set())
    assert dev
    job = store.projects.transition(lease, dev, status=JobStatus.FREEZING, phase="freeze")
    sessions = SessionService(store)
    sessions.create(str(tmp_path), session_id=job.session_id)
    task = sessions.start_task(job.session_id, "freeze", task_id=job.freeze_id)
    manager = ExecutionOwnershipManager(store)
    owner = manager.acquire(
        session_id=job.session_id, task_id=task.id, owner_id="test", repository=tmp_path
    )
    try:
        effect = Effect(
            task_id=task.id,
            step_id="pin",
            batch_position=0,
            provider_call_id="pin",
            tool_name="workspace.pin_project_input",
        )
        (prepared,) = store.prepare_effects(
            [effect],
            expected_version=store.get_task(task.id).version,
            lease_guard=owner.lease_guard,
        )
        store.projects.cancel(job)
        assert store.get_pending_control(task.id) is None
        with pytest.raises(ProjectConflict, match="no longer eligible"):
            store.claim_effect(
                prepared.id, expected_version=prepared.version, lease_guard=owner.lease_guard
            )
        assert store.get_effect(prepared.id).status == "prepared"
    finally:
        manager.release(owner)


def test_running_cancel_waits_for_cleanup_and_keeps_other_task(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    service = ProjectService(store)
    project = active(store, tmp_path)
    db = store.projects
    spec = TaskSpec(goal="work", checks=project.checks.checks)
    job = db.submit(project.id, "first", spec)
    other = db.submit(project.id, "second", spec)
    lease = db.acquire(project.id, "dispatcher", 30)
    assert db.claim(lease, set())
    sessions = SessionService(store)
    sessions.create(str(tmp_path), session_id=job.session_id)
    task = sessions.start_task(job.session_id, "work", task_id=job.runtime_id)
    manager = ExecutionOwnershipManager(store)
    owner = manager.acquire(
        session_id=job.session_id, task_id=task.id, owner_id="worker", repository=str(tmp_path)
    )
    runner = ProjectRunner(service, lambda _: sessions)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            signals = [pool.submit(service.cancel, project.id, job.id) for _ in range(2)]
            assert all(f.result().cancel_requested for f in signals)
        runner._settle_cancels(lease, set())
        assert db.task(project.id, job.id).status == JobStatus.DEVELOPING
        pending = store.get_pending_control(job.runtime_id)
        assert pending is not None and pending.id == f"project-cancel-{job.runtime_id}"
        assert sum(e.type == "control.requested" for e in store.list_events(job.session_id)) == 1
        store.settle_control(
            pending.id,
            expected_version=pending.version,
            status=ControlStatus.CLEANUP_FAILED,
            cleanup_info="process still alive",
        )
    finally:
        manager.release(owner)
    runner._settle_cancels(lease, set())
    assert db.task(project.id, job.id).status == JobStatus.ATTENTION
    assert db.task(project.id, other.id).status == JobStatus.QUEUED


def test_repair_reuses_its_session_across_environment_error_and_cancel_fences_pending_write(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    service = ProjectService(store)
    project = active(store, tmp_path)
    db = store.projects
    spec = TaskSpec(goal="feature", checks=project.checks.checks)
    parent = db.submit(project.id, "A", spec)
    first = db.acquire(project.id, "first", 60)
    dev = db.claim(first, set())
    assert dev and dev.id == parent.id
    frozen = db.transition(first, dev, status=JobStatus.FREEZING)
    frozen = db.transition(
        first,
        frozen,
        manifest=ArtifactManifest(
            checked_base=project.initial_sha, paths={"a": "digest"}, verification_ids=("check",)
        ),
    )
    db.transition(first, frozen, status=JobStatus.READY, artifact_sha="b" * 40)
    claimed = service.deliveries.claim(first)
    assert claimed
    job, attempt = claimed
    conflict = attempt.model_copy(
        update={"phase": "failed", "failure_kind": "merge_conflict", "conflicts": ("a",)}
    )
    service.deliveries.after_failure(first, job, conflict, repair_spec=spec)
    with pytest.raises(ProjectConflict):
        service.deliveries.after_failure(first, job, conflict, repair_spec=spec)
    repair = db.claim(first, set())
    assert repair and repair.repair_for == parent.id
    db.transition(first, repair, status=JobStatus.ENVIRONMENT_ERROR, reason="workspace offline")
    assert db.task(project.id, parent.id).status == JobStatus.ENVIRONMENT_ERROR
    assert db.claim(first, set()) is None
    db.release(first)
    replacement = db.acquire(project.id, "after environment restored", 60)
    retried = db.claim(replacement, set())
    assert retried and retried.id == repair.id and retried.start_sha == project.initial_sha
    retried = db.transition(replacement, retried, phase="development")
    sessions = SessionService(store)
    sessions.create(str(tmp_path), session_id=repair.session_id)
    task = sessions.start_task(repair.session_id, spec.goal, task_id=repair.runtime_id)
    manager = ExecutionOwnershipManager(store)
    owner = manager.acquire(
        session_id=repair.session_id, task_id=task.id, owner_id="repair", repository=tmp_path
    )
    try:
        (effect,) = store.prepare_effects(
            [
                Effect(
                    task_id=task.id,
                    step_id="edit",
                    batch_position=0,
                    provider_call_id="write",
                    tool_name="create_file",
                )
            ],
            expected_version=store.get_task(task.id).version,
            lease_guard=owner.lease_guard,
        )
        db.cancel(parent)
        assert db.task(project.id, retried.id).cancel_requested
        assert store.get_pending_control(task.id) is None
        with pytest.raises(ProjectConflict, match="no longer eligible"):
            store.claim_effect(
                effect.id, expected_version=effect.version, lease_guard=owner.lease_guard
            )
        assert store.get_effect(effect.id).status == "prepared"
        with pytest.raises(ProjectConflict):
            db.transition(replacement, retried, status=JobStatus.FREEZING)
        other = db.submit(project.id, "independent", spec)
        next_job = db.claim(replacement, set())
        assert next_job and next_job.id == other.id and next_job.sequence == 2
    finally:
        manager.release(owner)
    runner = ProjectRunner(service, lambda _: pytest.fail("cancel should not invoke the model"))
    runner._settle_cancels(replacement, set())
    assert db.task(project.id, parent.id).status == JobStatus.CANCELLED
    assert db.task(project.id, repair.id).status == JobStatus.CANCELLED
    assert len(db.tasks(project.id)) == 2


def test_conflict_handoff_includes_only_diff_content_permitted_for_background_reads(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ("init", "-q"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.test"),
        ("commit", "--allow-empty", "-qm", "base"),
    ):
        subprocess.run(["git", *args], cwd=repo, check=True)
    service = ProjectService(SQLiteStore(tmp_path / "state.db"))
    project = active(service.store, repo)
    lease = service.projects.acquire(project.id, "test", 60)
    spec = TaskSpec(goal="feature", checks=project.checks.checks)
    service.projects.submit(project.id, "A", spec)
    job = service.projects.claim(lease, set())
    assert job
    sessions = SessionService(service.store)
    sessions.create(str(repo), session_id=job.session_id)
    task = sessions.start_task(job.session_id, spec.goal, task_id=job.runtime_id)
    for path, effect in (
        ("withheld.txt", PolicyRuleEffect.DENY),
        ("review.txt", PolicyRuleEffect.ASK),
    ):
        service.store.put_policy_rule(
            PolicyRule(
                id=path,
                source="project",
                workspace_ref=task.repository,
                action=PolicyAction.READ,
                resource_kind=ResourceKind.PATH,
                pattern=path,
                effect=effect,
                policy_version="worker",
            )
        )
    base = service.git.resolve_revision(repo, "HEAD")
    base = service.git.build_commit(
        repo,
        base,
        "existing user-facing test",
        {
            "ui/avatar.test.js": (b"expect(label()).toBe('Room avatar')", 0o100644),
            "test_existing.py": (
                b"# unrelated setup\n" * 100 + b"assert entry() == 'old'\n",
                0o100644,
            ),
            "test_large.py": (b"x" * 65537, 0o100644),
            "test_link.py": (b"withheld.txt", 0o120000),
        },
    )
    files = {
        "open.txt": b"public edit",
        "withheld.txt": b"private edit",
        "review.txt": b"needs consent",
        ".env": b"protected content",
        "test_existing.py": b"# unrelated setup\n" * 100 + b"assert entry() == 'new'\n",
    }
    incoming = service.git.build_commit(
        repo, base, "incoming", {k: (v, 0o100644) for k, v in files.items()}
    )
    attempt = IntegrationAttempt(
        job_id=job.id,
        expected_sha=base,
        expected_sequence=0,
        artifact_sha=incoming,
        config_digest=project.config_digest,
        sources=(),
        dispatcher=lease,
        conflicts=("open.txt",),
    )
    handoff = repair_spec(
        service,
        project,
        job.model_copy(update={"start_sha": base, "artifact_sha": incoming}),
        attempt,
        repo,
    ).prompt()
    assert "+public edit" in handoff
    assert "worker-tests:" not in handoff
    for withheld in ("private edit", "needs consent", "protected content"):
        assert withheld not in handoff

    # The worker reused a test from its base; only the frozen object is evidence.
    (repo / "ui").mkdir()
    (repo / "ui/avatar.test.js").write_text("live checkout has different expectations")
    advisory = WorkerTestHandoff(
        source_revision=incoming,
        worker_note="A caller opens the avatar.",
        local_runs=(),
        test_files=("withheld.txt", "review.txt", ".env", "ui/avatar.test.js"),
    )
    manifest = ArtifactManifest(
        checked_base=base, paths={"open.txt": "changed"}, test_handoff=advisory
    )
    frozen = job.model_copy(
        update={"start_sha": base, "artifact_sha": incoming, "manifest": manifest}
    )
    verification_failure = attempt.model_copy(update={"conflicts": ()})
    plan = repair_spec(service, project, frozen, verification_failure, repo).prompt()
    assert f"worker-tests:{job.sequence}" in plan
    assert "expect(label())" not in plan and advisory.worker_note not in plan
    record = _worker_test_evidence(service, project, frozen, repo, 8000, reader=job)
    assert "expect(label()).toBe('Room avatar')" in record
    for withheld in ("private edit", "needs consent", "protected content", "live checkout has"):
        assert withheld not in plan and withheld not in record
    assert set(json.loads(record.split("\n", 1)[1])["test_files"]) == {"ui/avatar.test.js"}
    submitted = service.projects.submit(project.id, "reviewer", spec)
    reviewer = service.projects.claim(lease, {job.id})
    assert reviewer and reviewer.id == submitted.id
    reviewer_root = tmp_path / "reviewer"
    reviewer_root.mkdir()
    sessions.create(str(reviewer_root), session_id=reviewer.session_id)
    task = sessions.start_task(reviewer.session_id, spec.goal, task_id=reviewer.runtime_id)
    service.store.put_policy_rule(
        PolicyRule(
            id="withhold-from-reviewer",
            source="project",
            workspace_ref=task.repository,
            action=PolicyAction.READ,
            resource_kind=ResourceKind.PATH,
            pattern="ui/avatar.test.js",
            effect=PolicyRuleEffect.DENY,
            policy_version="worker",
        )
    )
    restricted = _worker_test_evidence(service, project, frozen, repo, 8000, reader=reviewer)
    assert json.loads(restricted.split("\n", 1)[1])["test_files"] == []
    assert "expect(label())" not in restricted
    for path in ("test_large.py", "test_link.py", "missing.py"):
        assert service.git.small_regular_blob(repo, incoming, path, max_bytes=65536) is None
    wrong = advisory.model_copy(update={"source_revision": base})
    wrong_job = frozen.model_copy(
        update={"manifest": manifest.model_copy(update={"test_handoff": wrong})}
    )
    other_record = _worker_test_evidence(service, project, wrong_job, repo, 8000, reader=job)
    assert "could not be attributed" in other_record and "expect(label())" not in other_record
    changed = manifest.model_copy(
        update={
            "paths": {"test_existing.py": "changed"},
            "test_handoff": advisory.model_copy(update={"test_files": ("test_existing.py",)}),
        }
    )
    frozen_job = frozen.model_copy(update={"manifest": changed})
    with_source = _worker_test_evidence(service, project, frozen_job, repo, 8000, reader=job)
    sample = json.loads(with_source.split("\n", 1)[1])["frozen_tests"]["test_existing.py"]
    assert sample.startswith("# unrelated setup\n") and sample.endswith("assert entry() == 'new'\n")
    assert "'old'" not in sample
    with_patch = _worker_test_evidence(
        service,
        project,
        frozen_job,
        repo,
        2400,
    )
    assert "-assert entry() == 'old'" in with_patch and "+assert entry() == 'new'" in with_patch


def test_project_rule_binding_and_private_command_temp(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "state.db")
    project = active(store, tmp_path)
    rule = PolicyRule(
        id="deny-edit",
        source="project",
        workspace_ref=str(project.repository),
        action=PolicyAction.EDIT,
        resource_kind=ResourceKind.PATH,
        pattern="locked.txt",
        effect=PolicyRuleEffect.DENY,
        policy_version="test",
    )
    store.put_policy_rule(rule)
    spec = TaskSpec(goal="work", checks=project.checks.checks)

    def run_worker(label: str) -> Path:
        job = store.projects.submit(project.id, label, spec)
        cwd = tmp_path / label
        cwd.mkdir()
        (effective,) = store.list_policy_rules(str(cwd), job.session_id)
        assert effective.id == rule.id and effective.workspace_ref == str(cwd)
        assert store.list_policy_rules(str(cwd)) == []
        scratch = tmp_path / "tmp" / job.runtime_id
        sandbox = create_command_sandbox(project.execution, temp_directory=scratch)
        result = sandbox.execute(
            [sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],
            cwd,
            timeout_seconds=10,
            max_output_chars=2000,
        )
        assert result.exit_code == 0 and Path(result.output.strip()) == scratch
        return scratch

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(run_worker, ("one", "two"))
    assert first != second
