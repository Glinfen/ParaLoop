"""Offline recovery contracts using real receipts and deterministic provider/backend doubles."""

import json

import pytest

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider as BaseFakeProvider
from patchloop.providers import ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.sandbox import SandboxResult
from patchloop.sandbox_output import CapturedOutput
from patchloop.tools import (
    CreateFileTool,
    PermissionLevel,
    ReadFileTool,
    ReadHistoryTool,
    ReplaceTextTool,
    RestoreFileTool,
    RunTestsTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    WriteFileTool,
)
from tests.support.layered_harness_fixtures import fixture_binding


class FakeProvider(BaseFakeProvider):
    def complete(self, messages, tools):
        try:
            return super().complete(messages, tools)
        except (AssertionError, KeyError, StopIteration) as exc:
            # Test-script errors must not masquerade as a transport pause.
            pytest.fail(str(exc))


def response(call_id, name, **arguments):
    return ModelResponse(tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)])


def shown(provider, call_id):
    return json.loads(
        next(
            message.content
            for message in reversed(provider.requests[-1][0])
            if message.tool_call_id == call_id
        )
    )


def runtime_for(root, provider, store, *, sandbox=None, policy=None):
    gateway = ToolGateway(
        ToolContext(root, sandbox),
        [
            ReadFileTool(),
            WriteFileTool(),
            ReplaceTextTool(),
            RestoreFileTool(),
            CreateFileTool(),
            RunTestsTool(),
            ReadHistoryTool(),
        ],
        policy=policy or ToolPolicy(frozenset(PermissionLevel), require_plan_for_mutations=False),
    )
    return AgentRuntime(provider, gateway, state_store=store)


def task_for(root, **config):
    return Task(
        goal="Repair the targeted behavior",
        repository=str(root),
        budget=TaskBudget.for_new_task(max_steps=20, max_context_tokens=20000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(
            tool_contract_version="recovery_v1",
            sandbox_backend="local",
            allowed_permissions=["read", "write", "execute"],
            **config,
        ),
    )


def test_partial_read_cannot_replace_original_large_suite(tmp_path):
    text = "".join(f"case-{i}\r\n" for i in range(1172))
    path = tmp_path / "suite.txt"
    path.write_bytes(text.encode())
    candidate = "".join(text.splitlines(True)[500:538])
    provider = FakeProvider(
        [
            response("partial", "read_file", path="suite.txt", start_line=501, end_line=531),
            response("overwrite", "write_file", path="suite.txt", content=candidate),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path)
    result = runtime_for(tmp_path, provider, store).run(task)
    assert result.status == TaskStatus.COMPLETED and not result.report.changed_files
    assert store.get_tool_result(task.id, "partial").success
    blocked = store.get_tool_result(task.id, "overwrite")
    assert not blocked.success and blocked.failure.code == "large_deletion"
    assert "1172 -> 38" in blocked.output and "@@" in blocked.output
    assert len(blocked.failure.message) <= 2000
    assert store.edit_reference_lines(task.id, "suite.txt") is None
    assert path.read_bytes() == text.encode()


@pytest.mark.parametrize("outcome", ["approve", "external", "unattended"])
def test_large_reduction_cumulative_exact_approval_after_restart(tmp_path, monkeypatch, outcome):
    from pathlib import Path

    from patchloop.domain import TaskRuntimeCondition
    from patchloop.execution.approvals import ApprovalService
    from patchloop.execution.policy import ApprovalScopeKind

    source = tmp_path / "suite.txt"
    lines = [f"user line {i}\n" for i in range(400)]
    source.write_bytes("".join(lines).encode())
    partial, candidate = "".join(lines[:300]), "".join(lines[:200])
    final = "small follow-up\n" + candidate
    provider = FakeProvider(
        [
            response("partial", "write_file", path="suite.txt", content=partial),
            response("held", "write_file", path="suite.txt", content=candidate),
            response(
                "review",
                "write_file",
                path="suite.txt",
                content=candidate,
                review_large_deletion=True,
            ),
            *(
                [response("next", "write_file", path="suite.txt", content=final)]
                if outcome == "approve"
                else []
            ),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path, edit_recovery_policy="last_edit_v1")
    result = runtime_for(tmp_path, provider, store).run(task)
    assert result.runtime_condition == TaskRuntimeCondition.WAITING_FOR_APPROVAL, result.error
    assert source.read_bytes() == partial.encode()
    assert store.get_tool_result(task.id, "held").failure.code == "large_deletion"
    assert store.edit_reference_lines(task.id, "suite.txt") == 400
    effect = next(e for e in store.list_effects(task.id) if e.provider_call_id == "review")
    (review,) = effect.action_descriptor.large_deletions
    assert (review.reference_lines, review.before_lines, review.after_lines) == (400, 300, 200)
    with pytest.raises(ValueError, match="one-time"):
        ApprovalService(store).decide_current(
            effect.approval_id,
            approved=True,
            source="operator",
            scope_kind=ApprovalScopeKind.SESSION,
        )
    if outcome == "unattended":
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
        import parallact_observer

        monkeypatch.setattr(parallact_observer, "DB", store.path)
        parallact_observer.approve(store, effect.approval_id)
        assert store.get_approval(effect.approval_id).status == "denied"
    else:
        ApprovalService(store).decide_current(effect.approval_id, approved=True, source="operator")
    if outcome == "external":
        source.write_bytes(("external change\n" + partial).encode())
    restarted = SQLiteStore(store.path)
    result = runtime_for(tmp_path, provider, restarted).resume(
        restarted.get_task(task.id), restarted.get_checkpoint(task.id)
    )
    if outcome == "approve":
        assert (
            result.status == TaskStatus.COMPLETED
            and restarted.get_tool_result(task.id, "next").success
        )
        assert source.read_bytes() == final.encode()
        assert restarted.edit_reference_lines(task.id, "suite.txt") == 200
        assert restarted.get_effect(effect.id).edit_snapshot.original_content == partial
    else:
        assert (
            source.read_bytes()
            == (("external change\n" if outcome == "external" else "") + partial).encode()
        )
        assert restarted.edit_reference_lines(task.id, "suite.txt") == 400
        assert restarted.get_effect(effect.id).status != "succeeded"


def test_v14_task_survives_size_reference_migration(tmp_path):
    import sqlite3

    from patchloop.persistence.edit_sizes import record

    database = tmp_path / "state.db"
    store = SQLiteStore(database)
    task = store.create_task(task_for(tmp_path))
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE task_edit_size_references")
        connection.execute(
            "UPDATE patchloop_schema_migrations SET version=14 WHERE component='runtime'"
        )
    migrated = SQLiteStore(database)
    assert migrated.get_task(task.id).goal == task.goal
    assert migrated.edit_reference_lines(task.id, "suite.txt") is None
    with sqlite3.connect(database) as connection:
        record(connection, task.id, "suite.txt", 400, None)
        record(connection, task.id, "suite.txt", 300, 200)
        assert connection.execute(
            "SELECT original_lines,reference_lines FROM task_edit_size_references"
        ).fetchone() == (400, 200)
    migrated.delete_task(task.id)
    assert migrated.edit_reference_lines(task.id, "suite.txt") is None


def test_large_deletion_thresholds():
    from patchloop.execution.edit_size import LargeDeletion

    for before, after, blocked in (
        (199, 0, False),
        (200, 101, False),
        (200, 100, True),
        (501, 251, False),
        (501, 250, True),
        (200, 200, False),
    ):
        assert bool(LargeDeletion.inspect("a", "a\n" * before, "b\n" * after, None)) == blocked
    assert LargeDeletion.inspect("new", None, "created", 1000) is None
    assert LargeDeletion.inspect("same", "a\n", "a\n", 1000) is None


def test_edit_observation_restore_file_combined_workflow(tmp_path, monkeypatch):
    original = "# User's unsaved change\n" + "\n".join(
        f"def fn{i}(): return {i}" for i in range(100)
    )
    source = tmp_path / "a.py"
    source.write_text(original, encoding="utf-8")
    executions = []

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            executions.append(1)
            failed = len(executions) == 1
            return SandboxResult(
                exit_code=int(failed), output="1 failed" if failed else "1 passed", backend="local"
            )

    def responses():
        yield response("overwrite", "write_file", path="a.py", content="pass\n")
        edit = shown(provider, "overwrite")
        assert edit["edit_observation"]["large_reduction"]
        assert edit["post_edit_diagnostics"]["status"] == "clean"
        assert edit["restore_access"]["arguments"] == {
            "path": "a.py",
            "source_call_id": "overwrite",
        }
        yield response("failed", "run_tests")
        yield response("undo", "restore_file", **edit["restore_access"]["arguments"])
        assert source.read_text(encoding="utf-8") == original
        from patchloop.verification import verification_summary

        assert "needs_recheck" in json.dumps(verification_summary(runtime.gateway.history))
        assert "verification needs recheck" in json.dumps(shown(provider, "undo"))
        yield response(
            "fix", "replace_text", path="a.py", old_text="return 0", new_text="return 42"
        )
        yield response("passed", "run_tests")
        yield ModelResponse(content="Done")

    provider = FakeProvider(responses())
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(
        tmp_path, edit_recovery_policy="last_edit_v1", post_edit_diagnostics="python_compile_v1"
    )
    runtime = runtime_for(tmp_path, provider, store, sandbox=Sandbox())

    def full_scan(*args):
        pytest.fail("looking up one managed edit scanned the entire task")

    with monkeypatch.context() as patch:
        patch.setattr(store, "list_effects", full_scan)
        patch.setattr(store, "list_committed_tool_calls", full_scan)
        result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert source.read_text(encoding="utf-8") == original.replace("return 0", "return 42")
    assert len(executions) == 2
    assert all(
        store.get_tool_result(task.id, call).success
        for call in ("overwrite", "undo", "fix", "passed")
    )
    assert len([e for e in store.list_effects(task.id) if e.tool_name == "restore_file"]) == 1


@pytest.mark.parametrize("crash", ["before", "after"])
def test_restore_file_crash_reconciliation_never_writes_twice(tmp_path, monkeypatch, crash):
    from patchloop.tools import write

    class Store(SQLiteStore):
        interrupted = False

        def commit_effect(self, effect, **kwargs):
            if effect.tool_name == "restore_file" and not self.interrupted:
                self.interrupted = True
                if crash == "before":
                    raise KeyboardInterrupt("receipt")
                super().commit_effect(effect, **kwargs)
                raise KeyboardInterrupt("receipt")
            return super().commit_effect(effect, **kwargs)

    source = tmp_path / "a.py"
    source.write_text("# user version\npass\n", encoding="utf-8")
    source_bytes = source.read_bytes()
    writes = []
    atomic = write._atomic_write

    def counted(path, content, **kwargs):
        writes.append(content)
        return atomic(path, content, **kwargs)

    monkeypatch.setattr(write, "_atomic_write", counted)
    provider = FakeProvider(
        [
            response("edit", "write_file", path="a.py", content="x=1\n"),
            response("undo", "restore_file", path="a.py", source_call_id="edit"),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    store = Store(tmp_path / "state.db")
    task = task_for(tmp_path, edit_recovery_policy="last_edit_v1")
    with pytest.raises(KeyboardInterrupt):
        runtime_for(tmp_path, provider, store).run(task)
    result = runtime_for(tmp_path, provider, store).resume(
        store.get_task(task.id), store.get_checkpoint(task.id)
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert writes == ["x=1\n", source_bytes.decode("utf-8")]
    assert source.read_bytes() == source_bytes
    receipt = store.get_tool_result(task.id, "undo")
    if crash == "before":
        assert receipt.edit_observation is None and receipt.recovery_source == "interrupted_unknown"
    else:
        assert receipt.edit_observation.analysis_status == "checked"
    assert source.read_text(encoding="utf-8") == "# user version\npass\n"


@pytest.mark.parametrize(
    "case,code",
    [
        ("old", "restore_conflict"),
        ("external", "restore_conflict"),
        ("wrong_path", "unsupported_restore"),
        ("unknown", "source_not_committed"),
        ("redacted", "snapshot_unavailable"),
        ("large", "snapshot_unavailable"),
        ("created", "unsupported_restore"),
        ("restore", "unsupported_restore"),
    ],
)
def test_restore_file_refuses_unsafe_sources_without_disk_changes(tmp_path, case, code):
    source = tmp_path / "a.py"
    before = (
        'API_KEY = "abcdef1234567890"\n'
        if case == "redacted"
        else "#" + "x" * (1024 * 1024)
        if case == "large"
        else "# user's version\npass\n"
    )
    if case != "created":
        source.write_text(before, encoding="utf-8")
    (tmp_path / "other.py").write_text("x=1", encoding="utf-8")

    def responses():
        yield response(
            "edit", "create_file" if case == "created" else "write_file", path="a.py", content="x=1"
        )
        source_id, path = "edit", "a.py"
        if case == "old":
            yield response("later", "write_file", path="a.py", content="x=2")
        elif case == "external":
            source.write_text("# external edit", encoding="utf-8")
        elif case == "wrong_path":
            path = "other.py"
        elif case == "unknown":
            source_id = "another-task-call"
        elif case == "restore":
            yield response("undo", "restore_file", path="a.py", source_call_id="edit")
            source_id = "undo"
        expected = source.read_bytes()
        yield response("rejected", "restore_file", path=path, source_call_id=source_id)
        assert source.read_bytes() == expected
        yield ModelResponse(content="Done")

    provider = FakeProvider(responses())
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path, edit_recovery_policy="last_edit_v1")
    result = runtime_for(tmp_path, provider, store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    receipt = store.get_tool_result(task.id, "rejected")
    assert not receipt.success and receipt.failure.code == code, receipt


@pytest.mark.parametrize("external_eol_change", [False, True])
def test_restore_compares_and_restores_exact_line_endings(tmp_path, external_eol_change):
    source = tmp_path / "a.py"
    original = b"a=0\r\nb=0\nc=0\r\n"
    source.write_bytes(original)

    def replies():
        yield response("edit", "write_file", path="a.py", content="a=1\r\nb=1\r\n")
        assert source.read_bytes() == b"a=1\r\nb=1\r\n"
        if external_eol_change:
            source.write_bytes(b"a=1\nb=1\n")
        yield response("undo", "restore_file", path="a.py", source_call_id="edit")
        yield ModelResponse(content="Done")

    provider = FakeProvider(replies())
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path, edit_recovery_policy="last_edit_v1")
    result = runtime_for(tmp_path, provider, store).run(task)
    assert result.status is TaskStatus.COMPLETED
    receipt = store.get_tool_result(task.id, "undo")
    if external_eol_change:
        assert not receipt.success and receipt.failure.code == "restore_conflict"
        assert source.read_bytes() == b"a=1\nb=1\n"
    else:
        assert receipt.success and source.read_bytes() == original
        assert result.report.changed_files == []


def test_restore_file_source_in_same_uncommitted_batch_is_rejected(tmp_path):
    (tmp_path / "a.py").write_text("pass", encoding="utf-8")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="edit", name="write_file", arguments={"path": "a.py", "content": "x=1"}
                    ),
                    ToolCall(
                        id="undo",
                        name="restore_file",
                        arguments={"path": "a.py", "source_call_id": "edit"},
                    ),
                ]
            ),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path, edit_recovery_policy="last_edit_v1")
    result = runtime_for(tmp_path, provider, store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert store.get_tool_result(task.id, "undo").failure.code == "source_not_committed"
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x=1"


def test_history_hint_actual_model_pagination_recovers_middle_without_execution(tmp_path):
    text = "FIRST\n" + "a" * 6000 + "MIDDLE_EVIDENCE" + "b" * 6000 + "\nLAST"
    executions = []
    recovered = []

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            executions.append(1)
            return SandboxResult(
                exit_code=1,
                output=text[-8000:],
                backend="local",
                output_truncated=True,
                history_stdout=text,
                stdout_bytes=len(text),
                captured=CapturedOutput(
                    stdout_head=text[:8000],
                    stdout_tail=text[-8000:],
                    stdout_chars=len(text),
                    stdout_bytes=len(text),
                ),
            )

    def responses():
        yield response("check", "run_tests")
        access = shown(provider, "check")["output_access"]
        assert access["capture_status"] == "complete"
        arguments = access["next_read"]
        for index in range(12):
            call_id = f"page-{index}"
            yield response(call_id, "read_history", **arguments)
            page = shown(provider, call_id)["output"]
            assert "output_access" not in shown(provider, call_id)
            recovered.append(page["content"])
            if page["next_offset"] is None:
                break
            assert page["next_offset"] == arguments["offset"] + len(page["content"])
            arguments = {**arguments, "offset": page["next_offset"]}
        assert "MIDDLE_EVIDENCE" in "".join(recovered)
        yield ModelResponse(content="Done")

    provider = FakeProvider(responses())
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(
        tmp_path,
        output_recovery_policy="history_hint_v1",
        command_output_presentation="head_tail_v1",
    )
    task.budget = task.budget.model_copy(update={"max_context_tokens": 80000})
    result = runtime_for(tmp_path, provider, store, sandbox=Sandbox()).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert executions == [1]


@pytest.mark.parametrize("quota_exhausted", [False, True])
def test_repeat_check_runtime_continues_to_edit_and_success(tmp_path, monkeypatch, quota_exhausted):
    if quota_exhausted:
        import patchloop.persistence.history as history

        monkeypatch.setattr(history, "HISTORY_BODY_QUOTA_BYTES", 40000)
    (tmp_path / "a.py").write_text("value=0", encoding="utf-8")
    executions = []

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            executions.append(1)
            return SandboxResult(
                exit_code=int(len(executions) < 4),
                output="check result",
                backend="local",
                history_stdout="x" * 100000
                if quota_exhausted and len(executions) == 2
                else "check result",
            )

    def responses():
        for index in range(3):
            yield response(f"check{index}", "run_tests")
        feedback = shown(provider, "check2")["repair_feedback"]
        expected_calls = ["check2"] if quota_exhausted else ["check1", "check2"]
        entries = {
            entry.call_id: entry
            for entry in store.list_task_history(task.id, kind="tool_result")
            if entry.source_key == f"tool-result:{entry.call_id}"
        }
        assert feedback["failure_count"] == 3
        assert feedback["evidence_refs"] == [entries[call_id].ref for call_id in expected_calls]
        for call_id, ref in zip(expected_calls, feedback["evidence_refs"], strict=True):
            read_call_id = f"read-{call_id}"
            yield response(read_call_id, "read_history", ref=ref, offset=0, limit=4000)
            page = shown(provider, read_call_id)["output"]
            assert page["ref"] == ref and call_id in page["content"]
            assert store.get_tool_result(task.id, read_call_id).success
        yield response("fix", "replace_text", path="a.py", old_text="0", new_text="1")
        yield response("ok", "run_tests")
        yield ModelResponse(content="Done")

    provider = FakeProvider(responses())
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path, repair_feedback_policy="repeat_check_v1")
    result = runtime_for(tmp_path, provider, store, sandbox=Sandbox()).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(provider.requests) == (7 if quota_exhausted else 8)
    assert len(executions) == 4


@pytest.mark.parametrize("changed", [False, True])
def test_restore_file_approval_revalidates_file(tmp_path, changed):
    from patchloop.domain import TaskRuntimeCondition
    from patchloop.execution.approvals import ApprovalService
    from patchloop.security import RiskLevel

    source = tmp_path / "a.py"
    source.write_text("# user baseline\npass", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [
            response("edit", "write_file", path="a.py", content="x=1"),
            response("undo", "restore_file", path="a.py", source_call_id="edit"),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    policy = ToolPolicy(
        frozenset(PermissionLevel),
        require_plan_for_mutations=False,
        approval_threshold=RiskLevel.MEDIUM,
    )
    task = task_for(tmp_path, edit_recovery_policy="last_edit_v1")
    runtime = runtime_for(tmp_path, provider, store, policy=policy)
    result = runtime.run(task)
    for call_id in ("edit", "undo"):
        assert result.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL
        effect = next(e for e in store.list_effects(task.id) if e.provider_call_id == call_id)
        approval = store.get_approval(effect.approval_id)
        ApprovalService(store).decide(
            approval.id,
            approved=True,
            source="fixture",
            expected_version=approval.version,
            workspace_ref=task.repository,
            policy_version=policy.version,
            config_version="1",
        )
        if call_id == "undo" and changed:
            source.write_text("# external edit", encoding="utf-8")
        runtime = runtime_for(tmp_path, provider, store, policy=policy)
        result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.error
    assert source.read_text(encoding="utf-8") == (
        "# external edit" if changed else "# user baseline\npass"
    )
    assert store.get_tool_result(task.id, "undo").success is not changed


def test_restore_file_protected_path_and_missing_store(tmp_path):
    (tmp_path / ".env").write_text("user private data", encoding="utf-8")
    context = ToolContext(tmp_path)
    context.edit_recovery_policy = "last_edit_v1"
    context.tool_contract_version = "recovery_v1"
    gateway = ToolGateway(
        context,
        [RestoreFileTool()],
        policy=ToolPolicy(frozenset(PermissionLevel), require_plan_for_mutations=False),
    )
    result = gateway.execute(
        "task", ToolCall(name="restore_file", arguments={"path": ".env", "source_call_id": "edit"})
    )
    assert result.failure.code == "protected_resource"
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "user private data"
    provider = FakeProvider([])
    provider.binding = fixture_binding()
    with pytest.raises(ValueError, match="persistent SQLiteStore"):
        runtime_for(tmp_path, provider, None).run(
            task_for(tmp_path, edit_recovery_policy="last_edit_v1")
        )
    assert not provider.requests


@pytest.mark.parametrize("boundary", ["receipt", "checkpoint"])
def test_repeat_check_committed_replay_has_one_trigger(tmp_path, boundary):
    class Store(SQLiteStore):
        interrupted = False

        def commit_effect(self, effect, **kwargs):
            committed = super().commit_effect(effect, **kwargs)
            if (
                boundary == "receipt"
                and effect.provider_call_id == "check2"
                and not self.interrupted
            ):
                self.interrupted = True
                raise KeyboardInterrupt("repeat recovery")
            return committed

        def save_checkpoint(self, checkpoint, **kwargs):
            if (
                boundary == "checkpoint"
                and not self.interrupted
                and any(r.call_id == "check2" for r in checkpoint.tool_history)
            ):
                self.interrupted = True
                raise KeyboardInterrupt("repeat recovery")
            return super().save_checkpoint(checkpoint, **kwargs)

    executions = []

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            executions.append(1)
            return SandboxResult(exit_code=1, output="1 failed", backend="local")

    provider = FakeProvider(
        [*(response(f"check{i}", "run_tests") for i in range(4)), ModelResponse(content="Done")]
    )
    provider.binding = fixture_binding()
    store = Store(tmp_path / "state.db")
    task = task_for(tmp_path, repair_feedback_policy="repeat_check_v1")
    with pytest.raises(KeyboardInterrupt, match="repeat recovery"):
        runtime_for(tmp_path, provider, store, sandbox=Sandbox()).run(task)
    result = runtime_for(tmp_path, provider, store, sandbox=Sandbox()).resume(
        store.get_task(task.id), store.get_checkpoint(task.id)
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(executions) == 4
    receipts = [json.loads(m.content) for m in provider.requests[-1][0] if m.role == "tool"]
    assert [r["call_id"] for r in receipts if "repair_feedback" in r] == ["check2"]


def test_output_access_corrupt_history_does_not_promise_readability(tmp_path):
    class Store(SQLiteStore):
        def list_task_history(self, task_id, **kwargs):
            entries = super().list_task_history(task_id, **kwargs)
            return [
                entry.model_copy(update={"content": "damaged"})
                if entry.source_key == "tool-result:check"
                else entry
                for entry in entries
            ]

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            return SandboxResult(
                exit_code=0,
                output="body",
                backend="local",
                history_stdout="body",
                output_truncated=True,
            )

    provider = FakeProvider([response("check", "run_tests"), ModelResponse(content="Done")])
    provider.binding = fixture_binding()
    store = Store(tmp_path / "state.db")
    result = runtime_for(tmp_path, provider, store, sandbox=Sandbox()).run(
        task_for(tmp_path, output_recovery_policy="history_hint_v1")
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    value = shown(provider, "check")
    assert value["output_access"]["history_readable"] is False
    assert value["output_access"]["capture_status"] == "unavailable"
    assert "next_read" not in value["output_access"]


def test_output_access_does_not_use_display_record_when_primary_exceeds_quota(
    tmp_path, monkeypatch
):
    import patchloop.persistence.history as history

    monkeypatch.setattr(history, "HISTORY_BODY_QUOTA_BYTES", 40000)
    executions = []

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            executions.append(1)
            return SandboxResult(
                exit_code=0,
                output="display tail",
                backend="local",
                history_stdout="x" * 100000,
                output_truncated=True,
            )

    provider = FakeProvider([response("check", "run_tests"), ModelResponse(content="Done")])
    provider.binding = fixture_binding()
    store = SQLiteStore(tmp_path / "state.db")
    task = task_for(tmp_path, output_recovery_policy="history_hint_v1")
    result = runtime_for(tmp_path, provider, store, sandbox=Sandbox()).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    entries = {entry.source_key: entry for entry in store.list_task_history(task.id)}
    assert entries["tool-display:check"].readable
    assert entries["tool-display:check"].content
    assert not entries["tool-result:check"].readable
    assert entries["tool-result:check"].content is None
    value = shown(provider, "check")
    access = value["output_access"]
    assert not access["history_readable"]
    assert access["capture_status"] == "unavailable" and access["display_omitted"]
    assert "next_read" not in access and "history_ref" not in value
    assert value["capture_incomplete"] and value["missing_bytes"] > 100000
    assert executions == [1]
