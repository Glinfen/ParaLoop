"""SRF-03 step 7 recovery checks before execution/workspace takeover."""

from __future__ import annotations

import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from patchloop.domain import Task, TaskRuntimeCondition
from patchloop.execution.models import ExecutionStatus
from patchloop.execution.ownership import ExecutionOwnershipManager, LeasePolicy
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import RecoveryRequired
from patchloop.sandbox import (
    LocalProcessSandbox,
    ManagedCommandIdentity,
    ManagedCommandStatus,
)
from patchloop.session import SessionService


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


def _manager(
    store: SQLiteStore,
    clock: _Clock,
    execution_id: str,
) -> ExecutionOwnershipManager:
    return ExecutionOwnershipManager(
        store,
        clock=clock,
        id_factory=lambda: execution_id,
        policy=LeasePolicy(
            ttl=timedelta(seconds=1),
            heartbeat_interval=timedelta(milliseconds=200),
        ),
    )


def _acquire(
    manager: ExecutionOwnershipManager,
    task: Task,
    repository: Path,
    owner_id: str,
):
    return manager.acquire(
        session_id=task.session_id or "",
        task_id=task.id,
        owner_id=owner_id,
        repository=repository,
        expected_version=task.version,
        workspace_writer=True,
    )


@pytest.mark.parametrize("cancel", [False, True])
def test_takeover_confirms_absent_command_before_new_writer(tmp_path: Path, cancel: bool) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.prepare_task_execution(
        Task(id="task-1", goal="Recover", repository=str(repository))
    )
    clock = _Clock()
    first = _acquire(_manager(store, clock, "execution-1"), task, repository, "worker-1")
    store.register_managed_command(
        ManagedCommandIdentity(
            id="command-1",
            execution_id=first.execution.id,
            backend="local",
            process_id=2_147_483_647,
            process_start_marker="absent-process-marker",
        ),
        lease_guard=first.lease_guard,
    )
    first.close_handles()
    clock.now += timedelta(seconds=2)

    current = store.get_task(task.id)
    if cancel:
        service = SessionService(store)
        request = service.request_cancel(task.session_id, request_id="cancel-orphan")
        assert request.status.value == "settled"
        assert service.request_cancel(task.session_id, request_id=request.id) == request
        assert service.active_task(task.session_id) is None
    else:
        manager = _manager(store, clock, "execution-2")
        second = _acquire(manager, current, repository, "worker-2")
        assert second.execution.generation == first.execution.generation + 1
        assert second.workspace_lease is not None
        manager.release(second)

    recovered = store.list_managed_commands("execution-1")[0]
    assert recovered.status is ManagedCommandStatus.TERMINATED
    assert recovered.cleanup_reason == "recovery_already_stopped"


def test_takeover_terminates_verified_live_command_before_new_writer(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.prepare_task_execution(
        Task(id="task-1", goal="Recover live writer", repository=str(repository))
    )
    clock = _Clock()
    first = _acquire(_manager(store, clock, "execution-1"), task, repository, "worker-1")
    sandbox = LocalProcessSandbox()
    started = threading.Event()
    worker_errors: list[BaseException] = []
    sandbox.bind_execution(
        first.execution.id,
        command_started=lambda identity: (
            store.register_managed_command(identity, lease_guard=first.lease_guard),
            started.set(),
        ),
        command_finished=store.finish_managed_command,
        interruption_probe=lambda: None,
    )

    def run_old_command() -> None:
        try:
            sandbox.execute(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                repository,
                timeout_seconds=20,
                max_output_chars=1_000,
            )
        except BaseException as exc:
            worker_errors.append(exc)

    old_worker = threading.Thread(target=run_old_command)
    old_worker.start()
    assert started.wait(5)
    first.close_handles()
    clock.now += timedelta(seconds=2)

    current = store.get_task(task.id)
    second = _acquire(_manager(store, clock, "execution-2"), current, repository, "worker-2")
    old_worker.join(timeout=5)

    assert not old_worker.is_alive()
    assert store.list_managed_commands("execution-1")[0].status in {
        ManagedCommandStatus.EXITED,
        ManagedCommandStatus.TERMINATED,
    }
    assert second.workspace_lease is not None


def test_unverifiable_cleanup_blocks_takeover_and_requires_recovery(
    tmp_path: Path, monkeypatch
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.prepare_task_execution(
        Task(id="task-1", goal="Block unsafe takeover", repository=str(repository))
    )
    clock = _Clock()
    first = _acquire(_manager(store, clock, "execution-1"), task, repository, "worker-1")
    store.register_managed_command(
        ManagedCommandIdentity(
            id="command-1",
            execution_id=first.execution.id,
            backend="unverifiable",
            process_id=2_147_483_647,
            process_start_marker="unknown",
        ),
        lease_guard=first.lease_guard,
    )
    first.close_handles()
    clock.now += timedelta(seconds=2)

    with pytest.raises(RecoveryRequired) as raised:
        _acquire(
            _manager(store, clock, "execution-2"),
            store.get_task(task.id),
            repository,
            "worker-2",
        )

    assert raised.value.task_id == task.id
    assert store.get_task(task.id).runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
    assert store.get_execution(first.execution.id).status is ExecutionStatus.RECOVERY_REQUIRED
    command = store.list_managed_commands(first.execution.id)[0]
    assert command.status is ManagedCommandStatus.CLEANUP_FAILED
    assert task.session_id is not None
    control = SessionService(store).request_cancel(task.session_id, request_id="cancel-unclean")
    assert control.status.value == "cleanup_failed"
    assert command.id in control.cleanup_info
    assert store.get_session(task.session_id).active_task_id == task.id
    with pytest.raises(RecoveryRequired):
        _acquire(
            _manager(store, clock, "execution-3"),
            store.get_task(task.id),
            repository,
            "worker-3",
        )

    from patchloop.execution import ownership

    # The backend is available again and can establish that this identity has exited.
    monkeypatch.setattr(
        ownership,
        "reconcile_managed_command",
        lambda command: command.model_copy(
            update={
                "status": ManagedCommandStatus.TERMINATED,
                "cleanup_reason": "recovery_already_stopped",
            }
        ),
    )
    settled = SessionService(store).request_cancel(task.session_id, request_id=control.id)
    assert settled.status.value == "settled"
    assert store.get_session(task.session_id).active_task_id is None


def test_workspace_takeover_reconciles_command_from_another_task(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    first_task = store.prepare_task_execution(
        Task(id="task-1", goal="Old workspace writer", repository=str(repository))
    )
    second_task = store.prepare_task_execution(
        Task(id="task-2", goal="New workspace writer", repository=str(repository))
    )
    clock = _Clock()
    first = _acquire(
        _manager(store, clock, "execution-1"),
        first_task,
        repository,
        "worker-1",
    )
    store.register_managed_command(
        ManagedCommandIdentity(
            id="command-1",
            execution_id=first.execution.id,
            backend="local",
            process_id=2_147_483_647,
            process_start_marker="absent-process-marker",
        ),
        lease_guard=first.lease_guard,
    )
    first.close_handles()
    clock.now += timedelta(seconds=2)

    second = _acquire(
        _manager(store, clock, "execution-2"),
        store.get_task(second_task.id),
        repository,
        "worker-2",
    )

    recovered = store.list_managed_commands(first.execution.id)[0]
    assert recovered.status is ManagedCommandStatus.TERMINATED
    assert recovered.cleanup_reason == "recovery_already_stopped"
    assert second.workspace_lease is not None
    assert second.workspace_lease.execution_id == second.execution.id


def test_workspace_recovery_failure_releases_new_execution(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    first_task = store.prepare_task_execution(
        Task(id="task-1", goal="Unverifiable old writer", repository=str(repository))
    )
    second_task = store.prepare_task_execution(
        Task(id="task-2", goal="Blocked new writer", repository=str(repository))
    )
    clock = _Clock()
    first = _acquire(
        _manager(store, clock, "execution-1"),
        first_task,
        repository,
        "worker-1",
    )
    store.register_managed_command(
        ManagedCommandIdentity(
            id="command-1",
            execution_id=first.execution.id,
            backend="unverifiable",
            process_id=2_147_483_647,
            process_start_marker="unknown",
        ),
        lease_guard=first.lease_guard,
    )
    first.close_handles()
    clock.now += timedelta(seconds=2)

    with pytest.raises(RecoveryRequired) as raised:
        _acquire(
            _manager(store, clock, "execution-2"),
            store.get_task(second_task.id),
            repository,
            "worker-2",
        )

    assert raised.value.task_id == first_task.id
    assert store.get_task(first_task.id).runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
    assert store.get_task(second_task.id).runtime_condition is TaskRuntimeCondition.IDLE
    assert store.list_executions(second_task.id) == []
    assert store.list_managed_commands(first.execution.id)[0].status is (
        ManagedCommandStatus.CLEANUP_FAILED
    )


def test_late_finish_cannot_regress_a_terminal_managed_command(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.prepare_task_execution(
        Task(id="task-1", goal="Preserve terminal outcome", repository=str(repository))
    )
    lease = _acquire(_manager(store, _Clock(), "execution-1"), task, repository, "worker-1")
    running = ManagedCommandIdentity(
        id="command-1",
        execution_id=lease.execution.id,
        backend="docker",
        process_id=123,
        process_start_marker="marker",
        container_name="patchloop-command-1",
        container_id="container-id-1234567890",
        docker_host="unix:///run/docker.sock",
    )
    store.register_managed_command(running, lease_guard=lease.lease_guard)
    terminated = running.model_copy(
        update={"status": ManagedCommandStatus.TERMINATED, "cleanup_reason": "takeover"}
    )
    store.finish_managed_command(terminated)

    late = running.model_copy(update={"status": ManagedCommandStatus.EXITED})
    persisted = store.finish_managed_command(late)

    assert persisted.status is ManagedCommandStatus.TERMINATED
    assert store.list_managed_commands(lease.execution.id)[0].status is (
        ManagedCommandStatus.TERMINATED
    )


@pytest.mark.parametrize("verifiable", [True, False])
def test_cross_database_takeover_checks_registered_command(tmp_path, monkeypatch, verifiable):
    from patchloop.locking import command_refs

    monkeypatch.setenv("PATCHLOOP_LOCK_DIR", str(tmp_path / ("long-user-profile-" * 6) / "locks"))
    repo = tmp_path / "shared"
    repo.mkdir()
    a, b = SQLiteStore(tmp_path / "a.db"), SQLiteStore(tmp_path / "b.db")
    old = a.prepare_task_execution(Task(goal="first", repository=str(repo)))
    new = b.prepare_task_execution(Task(goal="second", repository=str(repo)))
    first = _acquire(ExecutionOwnershipManager(a), old, repo, "first")
    identity = ManagedCommandIdentity(
        id="orphan",
        execution_id=first.execution.id,
        backend="local" if verifiable else "unverifiable",
        process_id=2_147_483_647,
        process_start_marker="deliberate-mismatch",
    )
    a.register_managed_command(identity, lease_guard=first.lease_guard)
    first.close_handles()
    manager = ExecutionOwnershipManager(b)
    if verifiable:
        claimed = _acquire(manager, new, repo, "second")
        assert (
            a.list_managed_commands(identity.execution_id)[0].status
            is ManagedCommandStatus.TERMINATED
        )
        assert list(command_refs(claimed.workspace_lease.workspace_id)) == []
        manager.release(claimed)
    else:
        with pytest.raises(RecoveryRequired):
            _acquire(manager, new, repo, "second")
        assert a.get_task(old.id).runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
        assert b.list_executions(new.id) == []
        assert identity.id in a.get_task(old.id).error
        # A later verification can now prove that the resource has stopped.
        monkeypatch.setattr(
            "patchloop.execution.ownership.reconcile_managed_command",
            lambda item: item.model_copy(update={"status": ManagedCommandStatus.TERMINATED}),
        )
        previous = ExecutionOwnershipManager(a)
        claimed = _acquire(previous, a.get_task(old.id), repo, "recovered")
        assert a.get_task(old.id).error is None
        previous.release(claimed)


@pytest.mark.parametrize("invalid_reference", ["{}", "null", '{"database":42}'])
def test_unreadable_workspace_reference_records_reason_before_any_claim(
    tmp_path, monkeypatch, invalid_reference
):
    from patchloop.execution.ownership import workspace_id_for
    from patchloop.locking import workspace_path

    monkeypatch.setenv("PATCHLOOP_LOCK_DIR", str(tmp_path / "locks"))
    repo = tmp_path / "repo"
    repo.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    task = store.prepare_task_execution(Task(goal="recover", repository=str(repo)))
    manager = ExecutionOwnershipManager(store)
    marker = workspace_path(workspace_id_for(repo)).with_suffix(".broken.command.json")
    marker.parent.mkdir(parents=True)
    marker.write_text(invalid_reference, encoding="utf-8")
    with pytest.raises(RecoveryRequired, match="managed command reference"):
        _acquire(manager, task, repo, "writer")
    assert not store.list_executions(task.id)
    (event,) = [
        e for e in store.list_events(task.session_id) if e.type == "workspace.recovery_required"
    ]
    assert "managed command reference" in event.data["reason"]
    marker.unlink()
    manager.release(_acquire(manager, store.get_task(task.id), repo, "writer"))
