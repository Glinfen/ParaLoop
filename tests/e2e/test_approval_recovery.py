import json
from pathlib import Path

import pytest

from patchloop.domain import (
    AppendOnlyOptimizationVersion,
    PromptCacheLayout,
    Task,
    TaskExecutionConfig,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
)
from patchloop.execution.approvals import ApprovalService
from patchloop.execution.models import ApprovalStatus, EffectStatus
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import ApprovalConflict
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.security import PolicyDecision, RiskLevel
from patchloop.tools import (
    PermissionLevel,
    ReadFileTool,
    ReplaceTextTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    UpdatePlanTool,
)


def _plan_response() -> ModelResponse:
    return ModelResponse(
        tool_calls=[
            ToolCall(
                id="plan-1",
                name="update_plan",
                arguments={
                    "items": [
                        {"description": "Update README", "status": "running"},
                        {"description": "Verify README", "status": "pending"},
                    ]
                },
            )
        ]
    )


def _replace_response(*, path: str = "README.md") -> ModelResponse:
    return ModelResponse(
        tool_calls=[
            ToolCall(
                id="replace-1",
                name="replace_text",
                arguments={
                    "path": path,
                    "old_text": "Before",
                    "new_text": "After",
                },
            )
        ]
    )


@pytest.mark.parametrize("layout", [PromptCacheLayout.LEGACY, PromptCacheLayout.APPEND_ONLY])
@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
@pytest.mark.parametrize(
    "resume_while_waiting", [False, True], ids=["approve-first", "resume-first"]
)
def test_runtime_persists_approval_and_yields_without_tool_failure(
    tmp_path: Path, layout: PromptCacheLayout, recovery_policy: str, resume_while_waiting: bool
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    callbacks: list[str] = []
    policy = ToolPolicy(
        frozenset({PermissionLevel.READ, PermissionLevel.WRITE}),
        approval_threshold=RiskLevel.MEDIUM,
        approval_handler=lambda request: callbacks.append(request.call_id) or True,
    )
    batch = _replace_response()
    batch.tool_calls.append(
        ToolCall(id="read-after", name="read_file", arguments={"path": "README.md"})
    )
    provider = FakeProvider([_plan_response(), batch])
    tools = [UpdatePlanTool(), ReplaceTextTool(), ReadFileTool()]
    task = Task(
        id="task-1",
        goal="Update README",
        repository=str(repository),
        execution=TaskExecutionConfig(
            prompt_cache_layout=layout, tool_recovery_policy=recovery_policy
        ),
    )

    result = AgentRuntime(
        provider,
        ToolGateway(
            ToolContext(repository),
            tools,
            policy=policy,
        ),
        state_store=store,
        owner_id="approval-worker",
    ).run(task)

    assert result.status is TaskStatus.RUNNING
    assert result.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL
    assert result.error is None
    assert target.read_text(encoding="utf-8") == "# Before\n"
    assert callbacks == []
    effects = store.list_effects(task.id)
    waiting = next(effect for effect in effects if effect.provider_call_id == "replace-1")
    assert waiting.status is EffectStatus.WAITING_FOR_APPROVAL
    assert waiting.policy_result["decision"] == PolicyDecision.REQUIRE_APPROVAL.value
    assert store.get_tool_result(task.id, "replace-1") is None
    approval = store.get_approval(waiting.approval_id or "")
    assert approval.status is ApprovalStatus.PENDING
    assert approval.effect_id == waiting.id
    assert approval.policy_version == policy.version
    assert approval.config_version == "1"
    assert store.list_approvals(task.id) == [approval]

    checkpoint = store.get_checkpoint(task.id)
    if resume_while_waiting:
        resume_provider = FakeProvider([])
        resumed = AgentRuntime(
            resume_provider,
            ToolGateway(ToolContext(repository), tools, policy=policy),
            state_store=store,
            owner_id="approval-worker-after-restart",
        ).resume(store.get_task(task.id), checkpoint)

        assert resumed.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL
        assert resume_provider.requests == []
        assert store.get_tool_result(task.id, "read-after") is None
        assert store.list_approvals(task.id) == [approval]
        assert target.read_text(encoding="utf-8") == "# Before\n"

    decided, authorized_effect, ready_task = ApprovalService(store).decide(
        approval.id,
        approved=True,
        source="operator",
        expected_version=approval.version,
        workspace_ref=str(repository),
        policy_version=policy.version,
        config_version="1",
    )
    assert decided.status is ApprovalStatus.APPROVED
    assert authorized_effect.status is EffectStatus.PREPARED
    assert ready_task.runtime_condition is TaskRuntimeCondition.IDLE
    assert target.read_text(encoding="utf-8") == "# Before\n"
    assert (
        ApprovalService(store).decide(
            approval.id,
            approved=True,
            source="operator",
            expected_version=approval.version,
            workspace_ref=str(repository),
            policy_version=policy.version,
            config_version="1",
        )[0]
        == decided
    )
    with pytest.raises(ApprovalConflict):
        ApprovalService(store).decide(
            approval.id,
            approved=False,
            source="operator",
            expected_version=decided.version,
            workspace_ref=str(repository),
            policy_version=policy.version,
            config_version="1",
        )

    completion_provider = FakeProvider([ModelResponse(content="README updated.")])
    completed = AgentRuntime(
        completion_provider,
        ToolGateway(
            ToolContext(repository),
            tools,
            policy=policy,
        ),
        state_store=store,
        owner_id="approved-effect-worker",
    ).resume(store.get_task(task.id), checkpoint)

    assert completed.status is TaskStatus.COMPLETED
    assert target.read_text(encoding="utf-8") == "# After\n"
    committed_effect = store.get_effect(authorized_effect.id)
    assert committed_effect.status is EffectStatus.SUCCEEDED
    assert committed_effect.approval_id is None
    assert committed_effect.approval_consumed is True
    assert store.get_approval(approval.id).status is ApprovalStatus.CONSUMED
    assert store.get_tool_result(task.id, "replace-1") is not None
    assert len(completion_provider.requests) == 1
    after = store.get_tool_result(task.id, "read-after")
    assert after.success and "After" in after.output
    assert (
        ApprovalService(store)
        .decide(
            approval.id,
            approved=True,
            source="operator",
            expected_version=approval.version,
            workspace_ref=str(repository),
            policy_version=policy.version,
            config_version="1",
        )[0]
        .status
        is ApprovalStatus.CONSUMED
    )


def test_hard_permission_denial_cannot_be_approved(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    callbacks: list[str] = []
    policy = ToolPolicy(
        frozenset({PermissionLevel.READ}),
        approval_threshold=RiskLevel.MEDIUM,
        approval_handler=lambda request: callbacks.append(request.call_id) or True,
    )
    provider = FakeProvider(
        [_plan_response(), _replace_response(), ModelResponse(content="Write was denied.")]
    )
    task = Task(id="task-1", goal="Update README", repository=str(repository))

    result = AgentRuntime(
        provider,
        ToolGateway(
            ToolContext(repository),
            [UpdatePlanTool(), ReplaceTextTool()],
            policy=policy,
        ),
        state_store=store,
        owner_id="denied-worker",
    ).run(task)

    assert result.status is TaskStatus.COMPLETED
    assert target.read_text(encoding="utf-8") == "# Before\n"
    assert callbacks == []
    denied = next(
        effect for effect in store.list_effects(task.id) if effect.provider_call_id == "replace-1"
    )
    assert denied.policy_result["decision"] == PolicyDecision.DENY.value
    assert denied.preparation_error is not None
    assert denied.status is EffectStatus.DENIED
    observation = store.get_tool_result(task.id, "replace-1")
    assert observation is not None
    payload = json.loads(observation.output)
    assert payload["backend_invoked"] is False
    assert payload["effect_status"] == "denied"
    assert payload["next_action"] == "choose_alternative"
    assert store.list_approvals(task.id) == []


@pytest.mark.parametrize(
    ("layout", "optimization_version"),
    [
        (PromptCacheLayout.LEGACY, "baseline_v1"),
        (PromptCacheLayout.APPEND_ONLY, "baseline_v1"),
        (PromptCacheLayout.APPEND_ONLY, "balanced_v1"),
    ],
)
def test_operator_can_deny_pending_effect(
    tmp_path: Path,
    layout: PromptCacheLayout,
    optimization_version: AppendOnlyOptimizationVersion,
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
        id="task-1",
        goal="Update README",
        repository=str(repository),
        execution=TaskExecutionConfig(
            prompt_cache_layout=layout,
            append_only_optimization=optimization_version,
        ),
    )
    AgentRuntime(
        FakeProvider([_plan_response(), _replace_response()]),
        ToolGateway(
            ToolContext(repository),
            [UpdatePlanTool(), ReplaceTextTool()],
            policy=policy,
        ),
        state_store=store,
    ).run(task)
    approval = store.list_approvals(task.id)[0]

    decided, denied_effect, ready_task = ApprovalService(store).decide(
        approval.id,
        approved=False,
        source="operator",
        expected_version=approval.version,
        workspace_ref=str(repository),
        policy_version=policy.version,
        config_version="1",
    )

    assert decided.status is ApprovalStatus.DENIED
    assert denied_effect.status is EffectStatus.DENIED
    assert ready_task.runtime_condition is TaskRuntimeCondition.IDLE
    assert target.read_text(encoding="utf-8") == "# Before\n"

    resume_provider = FakeProvider([ModelResponse(content="Selected a safe alternative.")])
    result = AgentRuntime(
        resume_provider,
        ToolGateway(
            ToolContext(repository),
            [UpdatePlanTool(), ReplaceTextTool()],
            policy=policy,
        ),
        state_store=store,
        owner_id="denial-observer",
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))

    assert result.status is TaskStatus.COMPLETED
    assert len(resume_provider.requests) == 1
    observation = store.get_tool_result(task.id, "replace-1")
    assert observation is not None
    payload = json.loads(observation.output)
    assert payload["backend_invoked"] is False
    assert payload["effect_status"] == "denied"
    assert payload["next_action"] == "choose_alternative"
    assert target.read_text(encoding="utf-8") == "# Before\n"


def test_changed_execution_conditions_expire_old_approval(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "README.md").write_text("# Before\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    policy = ToolPolicy(
        frozenset({PermissionLevel.READ, PermissionLevel.WRITE}),
        approval_threshold=RiskLevel.MEDIUM,
    )
    task = Task(id="task-1", goal="Update README", repository=str(repository))
    AgentRuntime(
        FakeProvider([_plan_response(), _replace_response()]),
        ToolGateway(
            ToolContext(repository),
            [UpdatePlanTool(), ReplaceTextTool()],
            policy=policy,
        ),
        state_store=store,
    ).run(task)
    approval = store.list_approvals(task.id)[0]

    expired, waiting_effect, waiting_task = ApprovalService(store).decide(
        approval.id,
        approved=True,
        source="operator",
        expected_version=approval.version,
        workspace_ref=str(repository),
        policy_version="changed-policy",
        config_version="1",
    )

    assert expired.status is ApprovalStatus.EXPIRED
    assert waiting_effect.status is EffectStatus.PREPARED
    assert waiting_effect.approval_id is None
    assert waiting_task.runtime_condition is TaskRuntimeCondition.IDLE


@pytest.mark.parametrize("cut", ["interrupt", "database_error", "changed_text", "changed_eol"])
def test_invalid_approval_closes_the_batch_before_dispatch(tmp_path, monkeypatch, cut):
    import sqlite3

    target = tmp_path / "README.md"
    target.write_bytes(b"Before\r\n")
    store = SQLiteStore(tmp_path / "state.db")
    policy = ToolPolicy(
        frozenset({PermissionLevel.READ, PermissionLevel.WRITE}),
        approval_threshold=RiskLevel.MEDIUM,
    )

    def runtime(provider):
        return AgentRuntime(
            provider,
            ToolGateway(
                ToolContext(tmp_path),
                [UpdatePlanTool(), ReplaceTextTool(), ReadFileTool()],
                policy=policy,
            ),
            state_store=store,
        )

    batch = _replace_response()
    batch.tool_calls.append(
        ToolCall(id="read-after", name="read_file", arguments={"path": "README.md"})
    )
    task = runtime(FakeProvider([_plan_response(), batch])).run(
        Task(goal="update README", repository=str(tmp_path))
    )
    (approval,) = store.list_approvals(task.id)
    ApprovalService(store).decide(
        approval.id,
        approved=True,
        source="operator",
        expected_version=approval.version,
        workspace_ref=str(tmp_path),
        policy_version=policy.version,
        config_version="1",
    )

    def interrupt(*args, **kwargs):
        if cut == "database_error":
            raise sqlite3.OperationalError("before approved claim")
        raise KeyboardInterrupt("before approved claim")

    if cut in {"interrupt", "database_error"}:
        with monkeypatch.context() as patch:
            patch.setattr(store, "claim_effect", interrupt)
            if cut == "interrupt":
                with pytest.raises(KeyboardInterrupt, match="before approved claim"):
                    runtime(FakeProvider([])).resume(
                        store.get_task(task.id), store.get_checkpoint(task.id)
                    )
            else:
                paused = runtime(FakeProvider([])).resume(
                    store.get_task(task.id), store.get_checkpoint(task.id)
                )
                assert paused.runtime_condition is TaskRuntimeCondition.PAUSED
    else:
        target.write_bytes(b"Changed\r\n" if cut == "changed_text" else b"Before\n")
    before_resume = target.read_bytes()
    provider = FakeProvider([ModelResponse(content="Checked the interrupted operation.")])
    assert (
        runtime(provider).resume(store.get_task(task.id), store.get_checkpoint(task.id)).status
        is TaskStatus.COMPLETED
    )
    assert target.read_bytes() == before_resume
    assert [
        store.get_tool_result(task.id, call_id).recovery_source
        for call_id in ("replace-1", "read-after")
    ] == ["not_executed", "not_executed"]
    assert store.get_approval(approval.id).status is ApprovalStatus.EXPIRED
