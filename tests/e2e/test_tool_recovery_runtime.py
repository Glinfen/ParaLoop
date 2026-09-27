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
        execution=TaskExecutionConfig(tool_contract_version="recovery_v1"),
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
        execution=TaskExecutionConfig(tool_contract_version="recovery_v1"),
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
        execution=TaskExecutionConfig(tool_contract_version="recovery_v1"),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [SearchTextTool()]),
        state_store=store,
    ).run(task)
    assert result.runtime_condition.value == "paused"
    assert store.get_tool_result(task.id, "bad") is not None
    assert len(provider.requests) == 1


def test_protected_read_stays_denied_and_next_safe_read_succeeds(tmp_path: Path) -> None:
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
        execution=TaskExecutionConfig(tool_contract_version="recovery_v1"),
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


def test_file_change_cancels_old_effect_then_new_edit_succeeds(tmp_path: Path) -> None:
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
            tool_contract_version="recovery_v1", allowed_permissions=["read", "write"]
        ),
    )
    result = AgentRuntime(provider, gateway, state_store=store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    old = store.get_tool_result(task.id, "old-edit")
    assert old is not None and old.failure is not None
    assert old.failure.code == "file_precondition_changed"
    assert old.failure.backend_invoked is False
    assert store.get_tool_result(task.id, "new-edit").success  # type: ignore[union-attr]
    assert target.read_text(encoding="utf-8") == "# Final requirement\n"


def test_approval_denial_keeps_typed_reason_and_does_not_write(tmp_path: Path) -> None:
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
            tool_contract_version="recovery_v1", allowed_permissions=["read", "write"]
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
        execution=TaskExecutionConfig(tool_contract_version="recovery_v1"),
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
