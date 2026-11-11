"""Synchronize actual read bodies; never assert elapsed-time speedups."""

import threading

import pytest

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.tools import (
    PermissionLevel,
    ReadFileTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    WriteFileTool,
)


def setup_runtime(tmp_path, calls, *, store=None, budget=None):
    (tmp_path / "a.txt").write_text("before")
    gateway = ToolGateway(
        ToolContext(tmp_path),
        [ReadFileTool(), WriteFileTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    task = Task(
        goal="Read, then edit",
        repository=str(tmp_path),
        budget=budget or TaskBudget(),
        execution=TaskExecutionConfig(
            allowed_permissions=["read", "write"],
            tool_recovery_policy="feedback_v1",
            tool_scheduling_policy="read_parallel_v1",
        ),
    )
    provider = FakeProvider([ModelResponse(tool_calls=calls), ModelResponse(content="Done")])
    return AgentRuntime(provider, gateway, state_store=store), task, gateway


def read_call(index):
    return ToolCall(id=str(index), name="read_file", arguments={"path": "a.txt"})


@pytest.mark.parametrize(
    "contract,error_kind", [("legacy_v1", "permission_denied"), ("recovery_v1", "path_denied")]
)
@pytest.mark.parametrize("lose_lease", [False, True])
def test_revalidation_rejection_waits_for_earlier_read(
    tmp_path, monkeypatch, contract, error_kind, lose_lease
):
    from patchloop.execution import tool_execution
    from patchloop.execution.policy import PolicyAction, PolicyRule, PolicyRuleEffect, ResourceKind
    from patchloop.persistence_contracts import LeaseLost
    from patchloop.tools import readonly

    (tmp_path / "b.txt").write_text("second")
    first_started = threading.Event()
    release_first = threading.Event()
    lease_lost = threading.Event()
    coordinator = threading.get_ident()
    commits = []
    invoked = []

    class Store(SQLiteStore):
        def commit_effect(self, effect, **kwargs):
            assert threading.get_ident() == coordinator
            result = super().commit_effect(effect, **kwargs)
            commits.append(kwargs["call"].id)
            if lose_lease:
                lease_lost.set()
            return result

        def settle_unexecuted_effect(self, effect_id, **kwargs):
            assert threading.get_ident() == coordinator
            result = super().settle_unexecuted_effect(effect_id, **kwargs)
            commits.append(kwargs["call"].id)
            return result

    store = Store(tmp_path / "state.db")
    original_can = tool_execution.ToolExecutionService.can_dispatch_read
    original_revalidate = tool_execution.revalidate_effect_call
    original_read = readonly._read_bytes

    def can_dispatch(self, task, call, effect, reserved):
        allowed = original_can(self, task, call, effect, reserved)
        if call.id == "second" and allowed:
            assert first_started.wait(5)
            store.put_policy_rule(
                PolicyRule(
                    id="late-deny",
                    source="project",
                    workspace_ref=str(tmp_path),
                    action=PolicyAction.READ,
                    resource_kind=ResourceKind.PATH,
                    pattern="b.txt",
                    effect=PolicyRuleEffect.DENY,
                    policy_version=self.gateway.policy.version,
                )
            )
        return allowed

    def revalidate(effect, call, gateway):
        try:
            return original_revalidate(effect, call, gateway)
        finally:
            if call.id == "second":
                # No timer: the first body finishes only after the second call
                # reaches revalidation, before the coordinator can settle either.
                release_first.set()

    def reading(path, context):
        invoked.append(context.call_id)
        if context.call_id == "first":
            first_started.set()
            assert release_first.wait(5)
        return original_read(path, context)

    monkeypatch.setattr(tool_execution.ToolExecutionService, "can_dispatch_read", can_dispatch)
    monkeypatch.setattr(tool_execution, "revalidate_effect_call", revalidate)
    monkeypatch.setattr(readonly, "_read_bytes", reading)
    calls = [
        ToolCall(id=label, name="read_file", arguments={"path": path})
        for label, path in (("first", "a.txt"), ("second", "b.txt"))
    ]
    runtime, task, gateway = setup_runtime(tmp_path, calls, store=store)
    task.execution.tool_contract_version = contract
    original_assert_owned = runtime._assembly.scope.assert_owned

    def assert_owned():
        if lease_lost.is_set():
            raise LeaseLost(task.id)
        original_assert_owned()

    monkeypatch.setattr(runtime._assembly.scope, "assert_owned", assert_owned)
    try:
        if lose_lease:
            with pytest.raises(LeaseLost):
                runtime.run(task)
        else:
            result = runtime.run(task)
            assert result.status is TaskStatus.COMPLETED, result.error
    finally:
        release_first.set()
    assert invoked == ["first"]
    assert commits == (["first"] if lose_lease else ["first", "second"])
    assert [r.call_id for r in gateway.history] == commits
    assert [r.call_id for r in store.list_tool_results(task.id)] == commits
    assert gateway.history[0].success
    if not lose_lease:
        assert not gateway.history[1].success
        assert gateway.history[1].error_kind.value == error_kind


def test_parallel_overlap_order_error_isolation_and_write_barrier(tmp_path, monkeypatch):
    from patchloop.tools import readonly

    original = readonly._read_bytes
    barrier = threading.Barrier(4)
    others = [threading.Event() for _ in range(3)]
    started = []
    coordinator = threading.get_ident()
    commits = []

    class Store(SQLiteStore):
        def commit_effect(self, effect, **kwargs):
            assert threading.get_ident() == coordinator
            commits.append(kwargs["call"].id)
            return super().commit_effect(effect, **kwargs)

    def reading(path, context):
        assert context.state_store is None and context.ledger is None
        assert threading.get_ident() != coordinator
        index = int(context.call_id)
        started.append(index)
        if index < 4:
            barrier.wait(timeout=10)
            if index == 0:
                assert all(event.wait(10) for event in others)
                assert set(started) == {0, 1, 2, 3}
            else:
                others[index - 1].set()
            if index == 1:
                raise OSError("ordinary read error")
        return original(path, context)

    monkeypatch.setattr(readonly, "_read_bytes", reading)
    calls = [read_call(i) for i in range(4)] + [
        ToolCall(id="write", name="write_file", arguments={"path": "a.txt", "content": "after"}),
        read_call(4),
    ]
    store = Store(tmp_path / "state.db")
    runtime, task, gateway = setup_runtime(tmp_path, calls, store=store)
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert commits == [call.id for call in calls]
    assert [r.call_id for r in gateway.history] == commits
    assert not gateway.history[1].success
    assert "before" in gateway.history[0].output and "after" in gateway.history[-1].output
    assert result.report.capabilities == {"tool_scheduling_policy": "read_parallel_v1"}


def test_parallel_budget_reservation_never_overstarts(tmp_path, monkeypatch):
    from patchloop.tools import readonly

    original = readonly._read_bytes
    barrier = threading.Barrier(2)
    invoked = []

    def reading(path, context):
        invoked.append(context.call_id)
        barrier.wait(timeout=10)
        return original(path, context)

    monkeypatch.setattr(readonly, "_read_bytes", reading)
    runtime, task, _ = setup_runtime(
        tmp_path,
        [read_call(i) for i in range(6)],
        budget=TaskBudget(max_logical_tool_calls=2),
    )
    runtime.run(task)
    assert set(invoked) == {"0", "1"}


def test_read_snapshot_retains_known_secret_redactor(tmp_path):
    from patchloop.security import SecretRedactor

    class Redactor(SecretRedactor):
        def redact_text(self, value):
            return super().redact_text(value).replace("private-value", "[REDACTED]")

    (tmp_path / "sample.txt").write_text("private-value")
    store = SQLiteStore(tmp_path / "state.db", redactor=Redactor())
    context = ToolContext(tmp_path)
    context.state_store = store
    context.tool_output_policy = "bounded_evidence_v2"
    gateway = ToolGateway(context, [ReadFileTool()])
    result = gateway.execute("t", ToolCall(name="read_file", arguments={"path": "sample.txt"}))
    assert result.success and "private-value" not in result.output
    assert "private-value" not in context.raw_history_capture[0]


def test_parallel_input_cancels_running_reads_and_pairs_unstarted_calls(tmp_path, monkeypatch):
    from patchloop.execution.tool_execution import ToolExecutionService
    from patchloop.session.models import Turn, TurnRole
    from patchloop.tools import readonly

    started = []
    both = threading.Event()
    gate = threading.Barrier(2)
    original_can = ToolExecutionService.can_dispatch_read

    def can_dispatch(self, task, call, effect, reserved):
        if call.id == "2":
            assert both.wait(10)
            return False
        return original_can(self, task, call, effect, reserved)

    def reading(path, context):
        started.append(context.call_id)
        gate.wait(timeout=10)
        both.set()
        assert context.cancellation.wait(10)
        context.check_cancelled()

    class Store(SQLiteStore):
        changed = False

        def get_pending_control(self, task_id):
            if both.is_set() and not self.changed:
                self.changed = True
                task = self.get_task(task_id)
                self.append_turn(
                    Turn(
                        session_id=task.session_id,
                        role=TurnRole.USER,
                        content="Stop editing; report.",
                        client_submission_id="new-requirement",
                    )
                )
            return super().get_pending_control(task_id)

    monkeypatch.setattr(ToolExecutionService, "can_dispatch_read", can_dispatch)
    monkeypatch.setattr(readonly, "_read_bytes", reading)
    calls = [read_call(i) for i in range(4)] + [
        ToolCall(id="write", name="write_file", arguments={"path": "a.txt", "content": "stale"}),
    ]
    store = Store(tmp_path / "state.db")
    runtime, task, _ = setup_runtime(tmp_path, calls, store=store)
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert set(started) == {"0", "1"}
    assert (tmp_path / "a.txt").read_text() == "before"
    receipts = store.list_tool_results(task.id)
    assert {r.call_id for r in receipts} == {call.id for call in calls}
    assert len(receipts) == 5


def test_uncooperative_read_blocks_cleanup_and_never_reaches_write(tmp_path, monkeypatch):
    import pytest

    from patchloop.sandbox import SandboxCleanupError
    from patchloop.tools import readonly

    release = threading.Event()
    entered = threading.Event()

    def blocked(path, context):
        entered.set()
        release.wait(10)
        return b"late"

    monkeypatch.setattr(readonly, "_read_bytes", blocked)
    runtime, task, _ = setup_runtime(
        tmp_path,
        [
            read_call(0),
            ToolCall(
                id="write", name="write_file", arguments={"path": "a.txt", "content": "stale"}
            ),
        ],
        budget=TaskBudget(max_seconds=0.5),
    )
    try:
        with pytest.raises(SandboxCleanupError, match="did not quiesce"):
            runtime.run(task)
        assert entered.is_set()
        assert (tmp_path / "a.txt").read_text() == "before"
    finally:
        release.set()


@pytest.mark.parametrize("crash_before_commit", [False, True])
def test_parallel_recovery_replays_receipts_but_does_not_retry_unknown_reads(
    tmp_path,
    monkeypatch,
    crash_before_commit,
):
    from patchloop.domain import TaskRuntimeCondition
    from patchloop.tools import readonly

    class Store(SQLiteStore):
        armed = True

        def commit_effect(self, effect, **kwargs):
            if self.armed:
                self.armed = False
                if not crash_before_commit:
                    super().commit_effect(effect, **kwargs)
                raise KeyboardInterrupt("receipt boundary")
            return super().commit_effect(effect, **kwargs)

    barrier = threading.Barrier(2)
    invoked = []
    original = readonly._read_bytes

    def reading(path, context):
        invoked.append(context.call_id)
        barrier.wait(timeout=10)
        return original(path, context)

    monkeypatch.setattr(readonly, "_read_bytes", reading)
    store = Store(tmp_path / "state.db")
    runtime, task, gateway = setup_runtime(tmp_path, [read_call(0), read_call(1)], store=store)
    with pytest.raises(KeyboardInterrupt, match="receipt boundary"):
        runtime.run(task)
    provider = FakeProvider([ModelResponse(content="Done")])
    result = AgentRuntime(provider, gateway, state_store=store).resume(
        store.get_task(task.id),
        store.get_checkpoint(task.id),
    )
    assert sorted(invoked) == ["0", "1"]
    if crash_before_commit:
        assert result.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
        assert provider.requests == []
        assert store.list_effects(task.id)[0].status.value == "unknown"
        assert len(store.list_tool_results(task.id)) == 1
    else:
        assert result.status is TaskStatus.COMPLETED, result.error
        assert len(store.list_tool_results(task.id)) == 2


def test_permission_denial_never_dispatches_a_read_worker(tmp_path, monkeypatch):
    from patchloop.tools import readonly

    def unexpected(*args):
        pytest.fail("permission denied read reached a worker")

    monkeypatch.setattr(readonly, "_read_bytes", unexpected)
    runtime, task, gateway = setup_runtime(tmp_path, [read_call(0), read_call(1)])
    gateway.policy = ToolPolicy(frozenset({PermissionLevel.WRITE}))
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(gateway.history) == 2
    assert all(not item.success for item in gateway.history)


def test_lease_loss_waits_for_reads_and_forbids_result_commits(tmp_path, monkeypatch):
    from patchloop.persistence_contracts import LeaseLost
    from patchloop.tools import readonly

    both = threading.Event()
    barrier = threading.Barrier(2)
    stopped = set()

    def reading(path, context):
        barrier.wait(timeout=10)
        both.set()
        try:
            assert context.cancellation.wait(10)
            context.check_cancelled()
        finally:
            stopped.add(context.call_id)

    monkeypatch.setattr(readonly, "_read_bytes", reading)
    store = SQLiteStore(tmp_path / "state.db")
    runtime, task, _ = setup_runtime(
        tmp_path,
        [
            read_call(0),
            read_call(1),
            ToolCall(
                id="write", name="write_file", arguments={"path": "a.txt", "content": "stale"}
            ),
        ],
        store=store,
    )
    assert_owned = runtime._assembly.scope.assert_owned

    def check():
        if both.is_set():
            raise LeaseLost(task.id)
        assert_owned()

    monkeypatch.setattr(runtime._assembly.scope, "assert_owned", check)
    with pytest.raises(LeaseLost):
        runtime.run(task)
    assert stopped == {"0", "1"}
    assert not store.list_tool_results(task.id)
    assert (tmp_path / "a.txt").read_text() == "before"
