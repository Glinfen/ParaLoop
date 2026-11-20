"""FakeProvider executes recovery calls through persisted Effects."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from patchloop.domain import (
    ContextFeaturesV1,
    ErrorKind,
    Task,
    TaskBudget,
    TaskExecutionConfig,
    TaskStatus,
    ToolCall,
)
from patchloop.execution.approvals import ApprovalService
from patchloop.execution.models import ApprovalStatus
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.security import RiskLevel
from patchloop.tools import (
    PermissionLevel,
    ReadFileTool,
    ReadHistoryTool,
    ReplaceTextTool,
    SearchTextTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    UpdatePlanTool,
)


class _InterruptAfterDiagnosticCommit(SQLiteStore):
    interrupted = False

    def settle_unexecuted_effect(self, effect_id: str, **kwargs):
        settled = super().settle_unexecuted_effect(effect_id, **kwargs)
        if not self.interrupted and kwargs["call"].id == "bad":
            self.interrupted = True
            raise KeyboardInterrupt("after diagnostic commit")
        return settled


class _ModifyFileAfterPrepare(SQLiteStore):
    def __init__(self, path: Path, target: Path) -> None:
        super().__init__(path)
        self.target = target
        self.modified = False

    def prepare_effect_batch(self, step, effects, **kwargs):
        prepared = super().prepare_effect_batch(step, effects, **kwargs)
        if not self.modified and any(effect.tool_name == "replace_text" for effect in prepared):
            self.modified = True
            self.target.write_text("# Updated requirement\n", encoding="utf-8")
        return prepared


def test_empty_path_feedback_new_call_and_history_readback(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "a.txt").write_text("needle\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="bad", name="search_text", arguments={"query": "needle", "path": ""}
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="good", name="search_text", arguments={"query": "needle", "path": "."}
                    )
                ]
            ),
            ModelResponse(content="Found it."),
        ]
    )
    gateway = ToolGateway(ToolContext(repository), [SearchTextTool(), ReadHistoryTool()])
    task = Task(
        goal="Find the needle",
        repository=str(repository),
        budget=TaskBudget(max_steps=4),
        execution=TaskExecutionConfig(
            tool_contract_version="recovery_v1", tool_recovery_policy="legacy_limits_v1"
        ),
    )
    result = AgentRuntime(provider, gateway, state_store=store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    bad = store.get_tool_result(task.id, "bad")
    assert bad is not None and bad.failure is not None
    assert bad.error_kind is ErrorKind.INVALID_ARGUMENTS
    assert bad.failure.code == "empty_path"
    assert bad.failure.diagnostic_ref is not None
    page = store.read_history(task.id, bad.failure.diagnostic_ref)
    diagnostic = json.loads(page.content)
    assert diagnostic["code"] == "empty_path"
    assert "'.'" in diagnostic["suggestions"][0]
    assert store.get_tool_result(task.id, "good").success  # type: ignore[union-attr]
    messages = provider.requests[1][0]
    observed = [json.loads(item.content) for item in messages if item.role == "tool"]
    assert observed[-1]["result"]["diagnostic"]["code"] == "empty_path"
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.tool_recovery_state is not None
    assert checkpoint.tool_recovery_state.cursor == 2


def test_changed_query_cannot_evade_empty_path_retry_limit(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id=f"bad-{index}",
                        name="search_text",
                        arguments={"query": str(index), "path": ""},
                    )
                ]
            )
            for index in range(4)
        ]
    )
    task = Task(
        goal="Find a file",
        repository=str(repository),
        budget=TaskBudget(max_steps=5, max_repeated_errors=3),
        execution=TaskExecutionConfig(
            tool_contract_version="recovery_v1", tool_recovery_policy="legacy_limits_v1"
        ),
    )
    result = AgentRuntime(
        provider, ToolGateway(ToolContext(repository), [SearchTextTool()]), state_store=store
    ).run(task)
    assert result.status is TaskStatus.FAILED
    assert "retry limit" in (result.error or "")
    assert len(provider.requests) == 3
    assert result.report is not None
    assert result.report.tool_recovery is not None
    assert result.report.tool_recovery["retry_limit_reached"] == 1


def test_edit_mismatch_read_replan_and_correct_edit(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "a.txt"
    target.write_text("before\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    plan = {"items": [{"description": "Edit a.txt", "status": "running"}]}
    provider = FakeProvider(
        [
            ModelResponse(tool_calls=[ToolCall(id="plan-1", name="update_plan", arguments=plan)]),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="bad-edit",
                        name="replace_text",
                        arguments={
                            "path": "a.txt",
                            "old_text": "absent",
                            "new_text": "after",
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "a.txt"})]
            ),
            ModelResponse(tool_calls=[ToolCall(id="plan-2", name="update_plan", arguments=plan)]),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="good-edit",
                        name="replace_text",
                        arguments={
                            "path": "a.txt",
                            "old_text": "before",
                            "new_text": "after",
                        },
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    gateway = ToolGateway(
        ToolContext(repository),
        [UpdatePlanTool(), ReadFileTool(), ReplaceTextTool(), ReadHistoryTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    task = Task(
        goal="Edit a.txt",
        repository=str(repository),
        budget=TaskBudget(max_steps=7),
        execution=TaskExecutionConfig(
            tool_contract_version="recovery_v1", allowed_permissions=["read", "write"]
        ),
    )
    result = AgentRuntime(provider, gateway, state_store=store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert target.read_text(encoding="utf-8") == "after\n"
    bad = store.get_tool_result(task.id, "bad-edit")
    assert bad is not None and bad.failure is not None
    assert bad.failure.code == "edit_match_missing"
    assert bad.failure.backend_invoked is False
    assert result.report is not None and result.report.tool_recovery is not None
    assert result.report.tool_recovery["issue_resolved"] >= 1


@pytest.mark.parametrize("detailed", [False, True])
def test_layered_failure_detail_switch_keeps_code_and_ref(
    tmp_path: Path,
    detailed: bool,
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "a.txt").write_text("needle\n", encoding="utf-8")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="bad", name="search_text", arguments={"query": "needle", "path": ""}
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="good", name="search_text", arguments={"query": "needle", "path": "."}
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    task = Task(
        goal="Find a match",
        repository=str(repository),
        budget=TaskBudget(max_steps=4),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            tool_contract_version="recovery_v1",
            context_features=ContextFeaturesV1(detailed_errors=detailed),
        ),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [SearchTextTool(), ReadHistoryTool()]),
        state_store=SQLiteStore(tmp_path / "state.db"),
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    messages = provider.requests[1][0]
    tool_messages = [item.content for item in messages if item.role == "tool"]
    body = json.loads(tool_messages[-1])["result"]["diagnostic"]
    assert body["code"] == "empty_path"
    assert body["category"] == "input"
    assert body["diagnostic_ref"].startswith("history:h-")
    assert ("suggestions" in body) is detailed


def test_tiny_tool_budget_pauses_with_persisted_failure(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(id="bad", name="search_text", arguments={"query": "x", "path": ""})
                ]
            ),
        ]
    )
    task = Task(
        goal="Find x",
        repository=str(repository),
        budget=TaskBudget(max_steps=3, max_tool_output_chars=128),
        execution=TaskExecutionConfig(
            tool_contract_version="recovery_v1", tool_recovery_policy="legacy_limits_v1"
        ),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [SearchTextTool()]),
        state_store=store,
    ).run(task)
    assert result.runtime_condition.value == "paused"
    assert store.get_tool_result(task.id, "bad") is not None
    assert len(provider.requests) == 1


@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
def test_protected_read_stays_denied_and_next_safe_read_succeeds(
    tmp_path: Path, recovery_policy
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / ".env").write_text("private-token", encoding="utf-8")
    (repository / "public.txt").write_text("public-data", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="denied", name="read_file", arguments={"path": ".env"})]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(id="allowed", name="read_file", arguments={"path": "public.txt"})
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    task = Task(
        goal="Read public data",
        repository=str(repository),
        budget=TaskBudget(max_steps=4),
        execution=TaskExecutionConfig(
            tool_contract_version="recovery_v1", tool_recovery_policy=recovery_policy
        ),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool(), ReadHistoryTool()]),
        state_store=store,
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    denied = store.get_tool_result(task.id, "denied")
    assert denied is not None and denied.failure is not None
    assert denied.error_kind is ErrorKind.PATH_DENIED
    assert denied.failure.code == "protected_resource"
    assert denied.failure.backend_invoked is False
    assert "private-token" not in denied.model_dump_json()
    allowed = store.get_tool_result(task.id, "allowed")
    assert allowed is not None and allowed.success
    assert "public-data" in allowed.output


@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
def test_actual_edit_validates_latest_file_then_new_edit_succeeds(
    tmp_path: Path, recovery_policy
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    store = _ModifyFileAfterPrepare(tmp_path / "state.db", target)
    plan = {"items": [{"description": "Update README", "status": "running"}]}
    provider = FakeProvider(
        [
            ModelResponse(tool_calls=[ToolCall(id="plan-1", name="update_plan", arguments=plan)]),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="old-edit",
                        name="replace_text",
                        arguments={
                            "path": "README.md",
                            "old_text": "Before",
                            "new_text": "After",
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read",
                        name="read_file",
                        arguments={
                            "path": "README.md",
                        },
                    )
                ]
            ),
            ModelResponse(tool_calls=[ToolCall(id="plan-2", name="update_plan", arguments=plan)]),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="new-edit",
                        name="replace_text",
                        arguments={
                            "path": "README.md",
                            "old_text": "Updated requirement",
                            "new_text": "Final requirement",
                        },
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    gateway = ToolGateway(
        ToolContext(repository),
        [UpdatePlanTool(), ReplaceTextTool(), ReadFileTool(), ReadHistoryTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    task = Task(
        goal="Update README",
        repository=str(repository),
        budget=TaskBudget(max_steps=7),
        execution=TaskExecutionConfig(
            tool_recovery_policy=recovery_policy,
            tool_contract_version="recovery_v1",
            allowed_permissions=["read", "write"],
        ),
    )
    result = AgentRuntime(provider, gateway, state_store=store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    old = store.get_tool_result(task.id, "old-edit")
    assert old is not None and old.failure is not None
    assert old.failure.code == "edit_match_missing"
    assert old.failure.backend_invoked is False
    assert store.get_tool_result(task.id, "new-edit").success  # type: ignore[union-attr]
    assert target.read_text(encoding="utf-8") == "# Final requirement\n"


@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
def test_approval_denial_keeps_typed_reason_and_does_not_write(
    tmp_path: Path, recovery_policy
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    policy = ToolPolicy(
        frozenset({PermissionLevel.READ, PermissionLevel.WRITE}),
        approval_threshold=RiskLevel.MEDIUM,
    )
    task = Task(
        goal="Update README",
        repository=str(repository),
        execution=TaskExecutionConfig(
            tool_recovery_policy=recovery_policy,
            tool_contract_version="recovery_v1",
            allowed_permissions=["read", "write"],
        ),
    )

    def gateway() -> ToolGateway:
        return ToolGateway(
            ToolContext(repository), [UpdatePlanTool(), ReplaceTextTool()], policy=policy
        )

    AgentRuntime(
        FakeProvider(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="plan",
                            name="update_plan",
                            arguments={
                                "items": [{"description": "Update README", "status": "running"}],
                            },
                        )
                    ]
                ),
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="edit",
                            name="replace_text",
                            arguments={
                                "path": "README.md",
                                "old_text": "Before",
                                "new_text": "After",
                            },
                        )
                    ]
                ),
            ]
        ),
        gateway(),
        state_store=store,
    ).run(task)
    approval = store.list_approvals(task.id)[0]
    decided, _, _ = ApprovalService(store).decide(
        approval.id,
        approved=False,
        source="operator",
        expected_version=approval.version,
        workspace_ref=str(repository),
        policy_version=policy.version,
        config_version="1",
    )
    assert decided.status is ApprovalStatus.DENIED
    result = AgentRuntime(
        FakeProvider([ModelResponse(content="Done.")]),
        gateway(),
        state_store=store,
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.error
    denied = store.get_tool_result(task.id, "edit")
    assert denied is not None and denied.failure is not None
    assert denied.failure.code == "approval_denied"
    assert denied.failure.backend_invoked is False
    assert target.read_text(encoding="utf-8") == "# Before\n"


def test_crash_after_result_commit_replays_and_counts_once(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "a.txt").write_text("needle\n", encoding="utf-8")
    store = _InterruptAfterDiagnosticCommit(tmp_path / "state.db")
    task = Task(
        id="task",
        goal="Find needle",
        repository=str(repository),
        budget=TaskBudget(max_steps=4),
        execution=TaskExecutionConfig(
            tool_contract_version="recovery_v1", tool_recovery_policy="legacy_limits_v1"
        ),
    )
    with pytest.raises(KeyboardInterrupt, match="after diagnostic commit"):
        AgentRuntime(
            FakeProvider(
                [
                    ModelResponse(
                        tool_calls=[
                            ToolCall(
                                id="bad",
                                name="search_text",
                                arguments={"query": "needle", "path": ""},
                            )
                        ]
                    )
                ]
            ),
            ToolGateway(ToolContext(repository), [SearchTextTool(), ReadHistoryTool()]),
            state_store=store,
            owner_id="before-crash",
        ).run(task)
    failed = store.get_tool_result(task.id, "bad")
    assert failed is not None and failed.failure is not None
    assert store.get_tool_diagnostic(task.id, "bad")[1] == "recorded"
    assert store.get_checkpoint(task.id).tool_recovery_state.cursor == 0  # type: ignore[union-attr]

    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="good", name="search_text", arguments={"query": "needle", "path": "."}
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [SearchTextTool(), ReadHistoryTool()]),
        state_store=store,
        owner_id="after-crash",
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.error
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.tool_recovery_state is not None
    assert checkpoint.tool_recovery_state.cursor == 2
    assert len(checkpoint.tool_recovery_state.counted_call_ids) == 2
    assert len(provider.requests) == 2


@pytest.mark.parametrize("contract", ["legacy_v1", "recovery_v1"])
def test_feedback_repeated_failures_and_reads_continue_until_completion(tmp_path, contract):
    """R2/R5/R6: errors in a batch and repeated valid reads remain paired."""
    (tmp_path / "a.txt").write_text("needle")
    calls = [ToolCall(id=f"bad-{i}", name="read_file", arguments={}) for i in range(11)]
    calls += [
        ToolCall(id=f"read-{i}", name="read_file", arguments={"path": "a.txt"}) for i in range(4)
    ]
    responses = [ModelResponse(tool_calls=calls[:4])]
    responses += [ModelResponse(tool_calls=[call]) for call in calls[4:]]
    provider = FakeProvider([*responses, ModelResponse(content="Done.")])
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(
        goal="Read",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=20),
        execution=TaskExecutionConfig(
            tool_contract_version=contract, tool_recovery_policy="feedback_v1"
        ),
    )
    result = AgentRuntime(
        provider, ToolGateway(ToolContext(tmp_path), [ReadFileTool()]), state_store=store
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert result.report.failed_tool_calls == 11
    assert result.report.successful_tool_calls == 4
    assert all("needle" in store.get_tool_result(task.id, f"read-{i}").output for i in range(4))
    assert result.report.tool_recovery["retry_limit_reached"] == 0
    assert result.report.tool_recovery["failure_observed"] == 11
    assert not result.report.legacy_limits_enforced
    messages = provider.requests[-1][0]
    assert [m.tool_call_id for m in messages if m.role == "tool"] == [c.id for c in calls]
    assert store.get_checkpoint(task.id).tool_failures == 11


def test_feedback_persistent_errors_stop_at_real_step_budget(tmp_path):
    provider = FakeProvider(
        [
            ModelResponse(tool_calls=[ToolCall(id=f"bad-{i}", name="read_file", arguments={})])
            for i in range(5)
        ]
    )
    task = Task(
        goal="Read",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=4),
        execution=TaskExecutionConfig(tool_recovery_policy="feedback_v1"),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [ReadFileTool()]),
        state_store=SQLiteStore(tmp_path / "state.db"),
    ).run(task)
    assert result.status is TaskStatus.FAILED
    assert result.report.termination_kind is ErrorKind.BUDGET_EXCEEDED
    assert "step" in result.error
    assert len(provider.requests) == 4
    assert result.report.failed_tool_calls == 4


@pytest.mark.parametrize("contract", ["legacy_v1", "recovery_v1"])
def test_feedback_red_edit_red_edit_red_edit_green_with_memory(tmp_path, contract):
    """R1/R4: the same command actually runs against four implementations, without TODO."""
    from patchloop.sandbox import SandboxResult
    from patchloop.tools import RunTestsTool, WriteFileTool

    target = tmp_path / "implementation.py"
    target.write_text("0")
    versions = []

    class Sandbox:
        def execute(self, *args, **kwargs):
            version = target.read_text()
            versions.append(version)
            return SandboxResult(
                exit_code=0 if version == "3" else 1,
                output=f"implementation {version}",
                backend="fake",
            )

    responses = []
    for i in range(4):
        responses.append(
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id=f"test-{i}", name="run_tests", arguments={"command": ["pytest", "-q"]}
                    )
                ]
            )
        )
        if i < 3:
            responses.append(
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id=f"edit-{i}",
                            name="write_file",
                            arguments={"path": "implementation.py", "content": str(i + 1)},
                        )
                    ]
                )
            )
    provider = FakeProvider([*responses, ModelResponse(content="Done.")])
    gateway = ToolGateway(
        ToolContext(tmp_path, sandbox=Sandbox()),
        [RunTestsTool(), WriteFileTool()],
        policy=ToolPolicy(
            frozenset({PermissionLevel.READ, PermissionLevel.WRITE, PermissionLevel.EXECUTE})
        ),
    )
    task = Task(
        goal="Repair",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(
            tool_contract_version=contract,
            tool_recovery_policy="feedback_v1",
            allowed_permissions=["read", "write", "execute"],
        ),
    )
    result = AgentRuntime(provider, gateway, state_store=SQLiteStore(tmp_path / "state.db")).run(
        task
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert versions == ["0", "1", "2", "3"]
    assert [v.passed for v in result.report.validations] == [False, False, False, True]
    assert result.report.episodes_created > 0
    assert result.report.replans == 0
    assert not gateway.context.requires_replan
    assert result.plan is None
    assert any(m.tool_call_id == "test-2" for m in provider.requests[5][0])


def test_feedback_invalid_todos_do_not_block_code_or_change_plan(tmp_path):
    """R3: invalid IDs retain correction evidence and the committed plan."""
    from patchloop.domain import Plan, PlanItem
    from patchloop.tools import WriteFileTool
    from patchloop.tools.plan import UpdateTodoStatusTool

    (tmp_path / "a.py").write_text("before")
    plan = Plan(items=[PlanItem(description="Repair")])
    calls = [
        ToolCall(
            id=f"todo-{i}",
            name="update_todo_status",
            arguments={"expected_revision": 1, "item_id": "wrong-id", "status": "completed"},
        )
        for i in range(3)
    ]
    calls += [ToolCall(id="fix", name="write_file", arguments={"path": "a.py", "content": "after"})]
    provider = FakeProvider(
        [*[ModelResponse(tool_calls=[c]) for c in calls], ModelResponse(content="Done.")]
    )
    task = Task(
        goal="Repair",
        repository=str(tmp_path),
        plan=plan,
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            tool_contract_version="recovery_v1",
            tool_recovery_policy="feedback_v1",
            allowed_permissions=["read", "write"],
        ),
    )
    store = SQLiteStore(tmp_path / "state.db")
    gateway = ToolGateway(
        ToolContext(tmp_path),
        [UpdateTodoStatusTool(), WriteFileTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    result = AgentRuntime(provider, gateway, state_store=store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert result.plan == plan
    assert result.report.plan_revision_updates == 0
    assert (tmp_path / "a.py").read_text() == "after"
    for call in calls[:3]:
        error = store.get_tool_result(task.id, call.id)
        assert error.failure.code == "unknown_todo_id"
        assert plan.items[0].id in error.model_dump_json()
        assert "plan:1" in error.model_dump_json()
    assert not store.get_checkpoint(task.id).requires_replan


@pytest.mark.parametrize("completed", [True, False])
def test_feedback_more_than_five_plan_revisions_do_not_control_completion(tmp_path, completed):
    """R4/R8: revision submissions are distinct from replans and task completion."""
    (tmp_path / "a.txt").write_text("evidence")
    calls = [
        ToolCall(
            id=f"plan-{i}",
            name="update_plan",
            arguments={
                "items": [
                    {"description": f"Phase {i}", "status": "completed" if completed else "pending"}
                ]
            },
        )
        for i in range(8)
    ]
    calls += [ToolCall(id="verify", name="read_file", arguments={"path": "a.txt"})]
    provider = FakeProvider(
        [*[ModelResponse(tool_calls=[c]) for c in calls], ModelResponse(content="Done.")]
    )
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget(max_replans=0),
        execution=TaskExecutionConfig(tool_recovery_policy="feedback_v1"),
    )
    gateway = ToolGateway(ToolContext(tmp_path), [UpdatePlanTool(), ReadFileTool()])
    result = AgentRuntime(provider, gateway, state_store=SQLiteStore(tmp_path / "state.db")).run(
        task
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert result.report.plan_revision_updates == 7
    assert result.report.replans == 0
    assert gateway.history[-1].call_id == "verify"


def test_feedback_crash_after_third_failure_replays_batch_and_write_once(tmp_path):
    """R6: third failure committed mid-batch; earlier write and receipts survive."""
    from patchloop.tools import CreateFileTool

    store = _InterruptAfterDiagnosticCommit(tmp_path / "state.db")
    calls = [
        ToolCall(id="write", name="create_file", arguments={"path": "a.txt", "content": "needle"})
    ]
    calls += [
        ToolCall(id=name, name="search_text", arguments={"query": "needle", "path": ""})
        for name in ["bad-1", "bad-2", "bad"]
    ]
    calls += [ToolCall(id="good", name="read_file", arguments={"path": "a.txt"})]
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(
            tool_contract_version="recovery_v1",
            tool_recovery_policy="feedback_v1",
            allowed_permissions=["read", "write"],
        ),
    )
    executions = []

    class Gateway(ToolGateway):
        def execute_claimed(self, task_id, call, **kwargs):
            executions.append(call.id)
            return super().execute_claimed(task_id, call, **kwargs)

    def gateway():
        return Gateway(
            ToolContext(tmp_path),
            [CreateFileTool(), SearchTextTool(), ReadFileTool()],
            policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
        )

    with pytest.raises(KeyboardInterrupt):
        AgentRuntime(
            FakeProvider([ModelResponse(tool_calls=calls)]), gateway(), state_store=store
        ).run(task)
    checkpoint = store.get_checkpoint(task.id)
    provider = FakeProvider([ModelResponse(content="Done.")])
    result = AgentRuntime(provider, gateway(), state_store=store).resume(
        store.get_task(task.id), checkpoint
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert executions.count("write") == 1
    assert (tmp_path / "a.txt").read_text() == "needle"
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.tool_failures == result.report.failed_tool_calls == 3
    assert checkpoint.tool_recovery_state.counted_call_ids == ["write", "bad-1", "bad-2", "bad"]
    assert store.get_tool_result(task.id, "good").recovery_source == "not_executed"
    assert result.report.tool_recovery["failure_observed"] == 3
    assert [m.tool_call_id for m in provider.requests[0][0] if m.role == "tool"] == [
        c.id for c in calls
    ]


def test_recovery_policy_mismatch_fails_before_provider_or_tools(tmp_path):
    from patchloop.persistence import CheckpointSchemaError, RuntimeCheckpoint

    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(tool_recovery_policy="feedback_v1"),
    )
    task.transition(TaskStatus.RUNNING)
    checkpoint = RuntimeCheckpoint(task_id=task.id, next_step_index=0, messages=[])
    assert "tool_recovery_policy" not in checkpoint.model_dump()
    provider = FakeProvider([])
    gateway = ToolGateway(ToolContext(tmp_path), [ReadFileTool()])
    with pytest.raises(CheckpointSchemaError, match="tool recovery policy"):
        AgentRuntime(provider, gateway).resume(task, checkpoint)
    assert provider.requests == []
    assert gateway.history == []


@pytest.mark.parametrize("contract", ["legacy_v1", "recovery_v1"])
@pytest.mark.parametrize("crash_after_cancel", [False, True])
def test_feedback_new_input_invalidates_old_write_without_requiring_todo(
    tmp_path, contract, crash_after_cancel
):
    from patchloop.execution.models import EffectStatus
    from patchloop.session.models import Turn, TurnRole
    from patchloop.tools import WriteFileTool

    target = tmp_path / "a.py"
    target.write_text("before")

    class Store(SQLiteStore):
        armed = True
        interrupted = False

        def claim_effect(self, effect_id, **kwargs):
            if self.armed:
                self.armed = False
                task = self.get_task(kwargs["lease_guard"].task_id)
                self.append_turn(
                    Turn(
                        session_id=task.session_id,
                        role=TurnRole.USER,
                        content="Write fresh instead.",
                        client_submission_id="new-input",
                    )
                )
            return super().claim_effect(effect_id, **kwargs)

        def save_checkpoint(self, checkpoint, **kwargs):
            super().save_checkpoint(checkpoint, **kwargs)
            if crash_after_cancel and not self.interrupted and checkpoint.repair_tail:
                self.interrupted = True
                raise KeyboardInterrupt("after cancellation commit")

    store = Store(tmp_path / "state.db")
    calls = [
        ToolCall(id=name, name="write_file", arguments={"path": "a.py", "content": name})
        for name in ["stale-1", "stale-2", "fresh"]
    ]
    provider = FakeProvider(
        [
            ModelResponse(tool_calls=calls[:2]),
            ModelResponse(tool_calls=calls[2:]),
            ModelResponse(content="Done."),
        ]
    )
    executions = []

    class Gateway(ToolGateway):
        def execute_claimed(self, task_id, call, **kwargs):
            executions.append(call.id)
            return super().execute_claimed(task_id, call, **kwargs)

    def make_gateway():
        return Gateway(
            ToolContext(tmp_path),
            [WriteFileTool()],
            policy=ToolPolicy(frozenset({PermissionLevel.WRITE})),
        )

    gateway = make_gateway()
    task = Task(
        goal="Write",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(
            tool_contract_version=contract,
            tool_recovery_policy="feedback_v1",
            allowed_permissions=["write"],
        ),
    )
    runtime = AgentRuntime(provider, gateway, state_store=store)
    if crash_after_cancel:
        with pytest.raises(KeyboardInterrupt, match="after cancellation commit"):
            runtime.run(task)
        assert target.read_text() == "before"
        gateway = make_gateway()
        result = AgentRuntime(provider, gateway, state_store=store).resume(
            store.get_task(task.id), store.get_checkpoint(task.id)
        )
    else:
        result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert executions == ["fresh"]
    assert target.read_text() == "fresh"
    effects = {e.provider_call_id: e for e in store.list_effects(task.id)}
    for call in calls[:2]:
        assert effects[call.id].status is EffectStatus.CANCELLED
        assert not store.get_tool_result(task.id, call.id).success
    assert store.get_tool_result(task.id, "fresh").success
    assert any("Write fresh instead." in m.content for m in provider.requests[1][0])
    assert not gateway.context.requires_replan
    assert result.plan is None
    checkpoint = store.get_checkpoint(task.id)
    assert result.report.failed_tool_calls == checkpoint.tool_failures == 0
    assert result.report.tool_recovery["failure_observed"] == 0
    assert result.report.tool_calls == 3
    assert checkpoint.tool_recovery_state.counted_call_ids == ["fresh"]
    assert [call.id for call, _ in store.list_committed_tool_calls(task.id)] == [
        call.id for call in calls
    ]
    assert [m.tool_call_id for m in provider.requests[-1][0] if m.role == "tool"] == [
        call.id for call in calls
    ]


def test_feedback_gateway_rebinding_does_not_inherit_legacy_gate(tmp_path):
    from patchloop.tools import WriteFileTool

    (tmp_path / "a.py").write_text("old")
    gateway = ToolGateway(
        ToolContext(tmp_path),
        [WriteFileTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.WRITE})),
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="fix", name="write_file", arguments={"path": "a.py", "content": "new"}
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    runtime = AgentRuntime(provider, gateway, state_store=SQLiteStore(tmp_path / "state.db"))
    gateway.context.requires_replan = True
    gateway.context.replan_count = 9
    task = Task(
        goal="Fix",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(tool_recovery_policy="feedback_v1"),
    )
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert (
        gateway.context.tool_recovery_policy == gateway.policy.tool_recovery_policy == "feedback_v1"
    )
    assert not gateway.context.requires_replan
    assert gateway.context.replan_count == 0
    legacy = Task(
        goal="Read",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(tool_recovery_policy="legacy_limits_v1"),
    )
    # Bootstrap itself is also used by callers reusing a Gateway across Tasks.
    from patchloop.agent_loop.lifecycle import reset_tool_context

    reset_tool_context(legacy, gateway, task.id)
    assert (
        gateway.context.tool_recovery_policy
        == gateway.policy.tool_recovery_policy
        == "legacy_limits_v1"
    )
    assert gateway.context.plan is None and gateway.history == []
