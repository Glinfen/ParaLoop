import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from patchloop.domain import (
    AgentStep,
    AppendOnlyOptimizationVersion,
    ErrorKind,
    PromptCacheLayout,
    StepStatus,
    Task,
    TaskBudget,
    TaskExecutionConfig,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
    ToolResult,
)
from patchloop.execution.effects import (
    persist_model_response_batch,
    stable_effect_id,
)
from patchloop.execution.models import ControlKind, ControlRequest, EffectStatus
from patchloop.execution.recovery import RecoveryService
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse, ModelUsage
from patchloop.runtime import AgentRuntime
from patchloop.session import SessionService
from patchloop.tools import (
    ListFilesTool,
    PermissionLevel,
    ReplaceTextTool,
    Tool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    UpdatePlanTool,
)
from patchloop.tools.base import ToolInputModel


class _InterruptBeforeFirstToolGateway(ToolGateway):
    def execute(self, task_id: str, call: ToolCall) -> ToolResult:
        raise KeyboardInterrupt("crash after Effect preparation")


class _InterruptAfterReplaceGateway(ToolGateway):
    def execute_claimed(
        self,
        task_id: str,
        call: ToolCall,
        *,
        approval_consumed: bool,
    ) -> ToolResult:
        result = super().execute_claimed(
            task_id,
            call,
            approval_consumed=approval_consumed,
        )
        if call.name == "replace_text":
            raise KeyboardInterrupt("crash after file mutation")
        return result


class _CountingListGateway(ToolGateway):
    def __init__(self, repository: Path, policy: ToolPolicy, calls: list[str]) -> None:
        super().__init__(ToolContext(repository), [ListFilesTool()], policy=policy)
        self.calls = calls

    def execute(self, task_id: str, call: ToolCall) -> ToolResult:
        self.calls.append(call.id)
        return super().execute(task_id, call)


class _ConfirmedFailureInput(ToolInputModel):
    pass


class _ConfirmedFailureTool(Tool):
    name = "confirmed_failure"
    description = "Return a backend-confirmed failure."
    input_model = _ConfirmedFailureInput
    permission = PermissionLevel.WRITE

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        self.calls.append("invoked")
        return "backend confirmed the action failed"

    def classify_output(self, output: str) -> ErrorKind | None:
        return ErrorKind.EXECUTION_ERROR


class _InterruptAfterFailureCommitStore(SQLiteStore):
    interrupted = False

    def commit_effect(self, effect, **kwargs):
        committed = super().commit_effect(effect, **kwargs)
        if effect.provider_call_id == "failure-1" and not self.interrupted:
            self.interrupted = True
            raise KeyboardInterrupt("crash after confirmed failure commit")
        return committed


class _CancelAfterPrepareStore(SQLiteStore):
    requested = False

    def prepare_effect_batch(self, step, effects, **kwargs):
        prepared = super().prepare_effect_batch(step, effects, **kwargs)
        lease_guard = kwargs.get("lease_guard")
        if not self.requested and prepared and lease_guard is not None:
            self.requested = True
            task = self.get_task(step.task_id)
            self.request_control(
                ControlRequest(
                    task_id=task.id,
                    execution_id=lease_guard.execution_id,
                    kind=ControlKind.CANCEL,
                ),
                expected_version=task.version,
            )
        return prepared


class _ModifyFileAfterPrepareStore(SQLiteStore):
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


def _gateway(repository: Path, *, interrupt: bool = False) -> ToolGateway:
    gateway_type = _InterruptBeforeFirstToolGateway if interrupt else ToolGateway
    return gateway_type(ToolContext(repository), [ListFilesTool()])


def test_effect_identity_is_stable_and_preserves_model_batch_order() -> None:
    task = Task(id="task-1", goal="Inspect", repository="workspace")
    step = AgentStep(id="step-1", task_id=task.id, index=2, status=StepStatus.RUNNING)
    response = ModelResponse(
        content="Inspect both views",
        tool_calls=[
            ToolCall(id="provider-b", name="list_files", arguments={"path": "b"}),
            ToolCall(id="provider-a", name="list_files", arguments={"path": "a"}),
        ],
        usage=ModelUsage(input_tokens=7, output_tokens=3, cost_usd=0.02),
    )

    persisted_step, effects = persist_model_response_batch(
        task,
        step,
        response,
        _gateway(Path.cwd()),
    )

    assert persisted_step.model_response == response.model_dump(mode="json")
    assert [effect.provider_call_id for effect in effects] == ["provider-b", "provider-a"]
    assert [effect.batch_position for effect in effects] == [0, 1]
    assert persisted_step.effect_ids == [effect.id for effect in effects]
    assert effects[0].id == stable_effect_id(task.id, step.id, 0)
    assert effects[0].id != effects[1].id


@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
@pytest.mark.parametrize("reader_registered", [True, False])
def test_interrupted_builtin_read_reports_unavailable_without_rerun(
    tmp_path: Path, recovery_policy, reader_registered
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    original_response = ModelResponse(
        content="Inspect the repository",
        tool_calls=[ToolCall(id="provider-call-1", name="list_files")],
        usage=ModelUsage(input_tokens=7, output_tokens=3, cost_usd=0.02),
    )
    first_provider = FakeProvider([original_response])
    task = Task(
        id="task-1",
        goal="Inspect",
        repository=str(repository),
        execution=TaskExecutionConfig(tool_recovery_policy=recovery_policy),
        budget=TaskBudget(max_tool_failures=0),
    )

    with pytest.raises(KeyboardInterrupt, match="Effect preparation"):
        AgentRuntime(
            first_provider,
            _gateway(repository, interrupt=True),
            state_store=store,
            owner_id="worker-before-crash",
        ).run(task)

    persisted_step = store.list_steps(task.id)[0]
    effects = store.list_effects(task.id)
    assert persisted_step.model_response == original_response.model_dump(mode="json")
    assert persisted_step.effect_ids == [effects[0].id]
    assert effects[0].provider_call_id == "provider-call-1"
    assert effects[0].batch_position == 0
    checkpoint = store.get_checkpoint(task.id)

    resume_provider = FakeProvider([ModelResponse(content="Used the recorded outcome.")])
    result = AgentRuntime(
        resume_provider,
        _gateway(repository) if reader_registered else ToolGateway(ToolContext(repository), []),
        state_store=store,
        owner_id="worker-after-crash",
    ).resume(store.get_task(task.id), checkpoint)

    assert result.status is TaskStatus.COMPLETED
    assert len(first_provider.requests) == len(resume_provider.requests) == 1
    effect = store.list_effects(task.id)[0]
    assert effect.status is EffectStatus.UNKNOWN
    assert effect.reconciliation_evidence["source"] == "read_output_unavailable"
    (observation,) = store.list_tool_results(task.id)
    assert "unavailable" in observation.output and not observation.success
    assert [m.tool_call_id for m in resume_provider.requests[0][0] if m.role == "tool"] == [
        "provider-call-1"
    ]


@pytest.mark.parametrize("read_only", [True, False])
def test_recovery_required_rechecks_all_uncertain_calls_before_acquiring(tmp_path, read_only):
    class LostReceiptStore(SQLiteStore):
        def claim_effect(self, effect_id, **kwargs):
            effect = super().claim_effect(effect_id, **kwargs)
            unknown, _ = self.mark_effect_unknown(
                effect_id,
                expected_version=effect.version,
                evidence={"source": "receipt unavailable"},
                lease_guard=kwargs["lease_guard"],
            )
            self.mark_effect_unknown(
                effect_id,
                expected_version=unknown.version,
                evidence=unknown.reconciliation_evidence,
                lease_guard=kwargs["lease_guard"],
            )
            raise KeyboardInterrupt("unknown before release")

    class PluginRead(ListFilesTool):
        pass

    tool = ListFilesTool() if read_only else PluginRead()
    store = LostReceiptStore(tmp_path / "state.db")
    provider = FakeProvider(
        [ModelResponse(tool_calls=[ToolCall(id="original", name="list_files", arguments={})])]
    )
    service = SessionService(
        store, AgentRuntime(provider, ToolGateway(ToolContext(tmp_path), [tool]), state_store=store)
    )
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "list files")
    with pytest.raises(KeyboardInterrupt):
        service.resume(session.id)
    assert store.get_task(task.id).runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
    assert store.can_reconcile_reads(task.id)
    assert sum(e.type == "effect.recovery_required" for e in store.list_events(session.id)) == 1
    reopened = SQLiteStore(store.path)
    final = FakeProvider([ModelResponse(content="finished")])
    attempted = []
    gateway = _CountingListGateway(tmp_path, ToolPolicy(), attempted)
    resumed = SessionService(reopened, AgentRuntime(final, gateway, state_store=reopened)).resume(
        session.id
    )
    assert attempted == []
    assert resumed.status is TaskStatus.COMPLETED
    marker = "unavailable" if read_only else "may already have taken effect"
    assert marker in reopened.get_tool_result(task.id, "original").output
    assert len(final.requests) == 1
    assert RecoveryService(reopened).pending(task.id) == []


def test_ownerless_cancel_pairs_unknown_write_and_closes_task(tmp_path):
    class BeforeReceipt(ToolGateway):
        def execute_claimed(self, task_id, call, *, approval_consumed):
            raise KeyboardInterrupt("after write claim")

    policy = ToolPolicy(frozenset({PermissionLevel.WRITE}), require_plan_for_mutations=False)
    store = SQLiteStore(tmp_path / "cancel.db")
    gateway = BeforeReceipt(ToolContext(tmp_path), [ReplaceTextTool()], policy=policy)
    target = tmp_path / "a.py"
    target.write_text("before", encoding="utf-8")
    call = ToolCall(
        id="original-write",
        name="replace_text",
        arguments={
            "path": "a.py",
            "old_text": "before",
            "new_text": "after",
        },
    )
    provider = FakeProvider([ModelResponse(tool_calls=[call])])
    service = SessionService(store, AgentRuntime(provider, gateway, state_store=store))
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "update file")
    with pytest.raises(KeyboardInterrupt, match="after write claim"):
        service.resume(session.id)
    assert store.list_effects(task.id)[0].status is EffectStatus.EXECUTING
    service = SessionService(SQLiteStore(store.path))
    control = service.request_cancel(session.id, request_id="stop-write")
    assert control.status.value == "settled"
    assert store.get_task(task.id).status is TaskStatus.CANCELLED
    assert store.list_effects(task.id)[0].status is EffectStatus.UNKNOWN
    assert RecoveryService(store).pending(task.id) == []
    assert store.get_session(session.id).active_task_id is None
    assert target.read_text(encoding="utf-8") == "before"
    assert len(provider.requests) == 1


def _file_gateway(repository: Path, *, interrupt: bool = False) -> ToolGateway:
    gateway_type = _InterruptAfterReplaceGateway if interrupt else ToolGateway
    return gateway_type(
        ToolContext(repository),
        [UpdatePlanTool(), ReplaceTextTool()],
        policy=ToolPolicy(
            frozenset({PermissionLevel.READ, PermissionLevel.WRITE}),
            approval_threshold=None,
        ),
    )


def _file_responses() -> list[ModelResponse]:
    return [
        ModelResponse(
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
        ),
        ModelResponse(
            tool_calls=[
                ToolCall(
                    id="replace-1",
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


@pytest.mark.parametrize("optimization_version", ["baseline_v1", "balanced_v1"])
def test_resume_pairs_missing_write_receipt_without_inference_or_rewrite(
    tmp_path: Path,
    optimization_version: AppendOnlyOptimizationVersion,
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(
        id="task-1",
        goal="Update README",
        repository=str(repository),
        execution=TaskExecutionConfig(
            prompt_cache_layout=PromptCacheLayout.APPEND_ONLY,
            append_only_optimization=optimization_version,
        ),
    )

    with pytest.raises(KeyboardInterrupt, match="file mutation"):
        AgentRuntime(
            FakeProvider(_file_responses()),
            _file_gateway(repository, interrupt=True),
            state_store=store,
            owner_id="worker-before-crash",
        ).run(task)

    assert target.read_text(encoding="utf-8") == "# After\n"
    interrupted = next(
        effect for effect in store.list_effects(task.id) if effect.provider_call_id == "replace-1"
    )
    assert interrupted.status is EffectStatus.EXECUTING
    assert store.get_tool_result(task.id, "replace-1") is None

    resume_provider = FakeProvider([ModelResponse(content="Recovered safely.")])
    result = AgentRuntime(
        resume_provider,
        _file_gateway(repository),
        state_store=store,
        owner_id="worker-after-crash",
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))

    assert result.status is TaskStatus.COMPLETED
    assert len(resume_provider.requests) == 1
    reconciled = store.get_effect(interrupted.id)
    assert reconciled.status is EffectStatus.UNKNOWN
    assert reconciled.reconciliation_evidence["source"] == "interrupted_unknown"
    assert store.get_tool_result(task.id, "replace-1") is not None
    assert target.read_text(encoding="utf-8") == "# After\n"


def test_resume_preserves_external_edits_and_returns_control_to_model(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(id="task-1", goal="Update README", repository=str(repository))

    with pytest.raises(KeyboardInterrupt, match="file mutation"):
        AgentRuntime(
            FakeProvider(_file_responses()),
            _file_gateway(repository, interrupt=True),
            state_store=store,
            owner_id="worker-before-crash",
        ).run(task)
    target.write_text("# User edit\n", encoding="utf-8")

    resume_provider = FakeProvider([ModelResponse(content="I will check before editing.")])
    result = AgentRuntime(
        resume_provider,
        _file_gateway(repository),
        state_store=store,
        owner_id="worker-after-crash",
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))

    assert result.status is TaskStatus.COMPLETED
    assert len(resume_provider.requests) == 1
    interrupted = next(
        effect for effect in store.list_effects(task.id) if effect.provider_call_id == "replace-1"
    )
    assert interrupted.status is EffectStatus.UNKNOWN
    assert interrupted.reconciliation_evidence["source"] == "interrupted_unknown"
    assert "may already have taken effect" in store.get_tool_result(task.id, "replace-1").output
    assert target.read_text(encoding="utf-8") == "# User edit\n"


def test_confirmed_failure_is_replayed_without_becoming_unknown(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = _InterruptAfterFailureCommitStore(tmp_path / "state.db")
    calls: list[str] = []
    task = Task(id="task-1", goal="Try an action", repository=str(repository))
    policy = ToolPolicy(
        frozenset({PermissionLevel.WRITE}),
        require_plan_for_mutations=False,
    )

    with pytest.raises(KeyboardInterrupt, match="confirmed failure commit"):
        AgentRuntime(
            FakeProvider(
                [ModelResponse(tool_calls=[ToolCall(id="failure-1", name="confirmed_failure")])]
            ),
            ToolGateway(
                ToolContext(repository),
                [_ConfirmedFailureTool(calls)],
                policy=policy,
            ),
            state_store=store,
            owner_id="worker-before-crash",
        ).run(task)

    failed = next(
        effect for effect in store.list_effects(task.id) if effect.provider_call_id == "failure-1"
    )
    assert failed.status is EffectStatus.FAILED
    assert store.get_tool_result(task.id, "failure-1") is not None
    assert calls == ["invoked"]

    resumed_gateway = ToolGateway(
        ToolContext(repository),
        [_ConfirmedFailureTool(calls)],
        policy=policy,
    )
    result = AgentRuntime(
        FakeProvider([ModelResponse(content="Chose a safe alternative.")]),
        resumed_gateway,
        state_store=store,
        owner_id="worker-after-crash",
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))

    assert result.status is TaskStatus.COMPLETED
    assert store.get_effect(failed.id).status is EffectStatus.FAILED
    assert resumed_gateway.context.requires_replan is True
    assert calls == ["invoked"]


def test_cancelled_prepared_effect_is_paired_without_backend_execution(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = _CancelAfterPrepareStore(tmp_path / "state.db")
    calls: list[str] = []
    task = Task(id="task-1", goal="Action superseded by input", repository=str(repository))
    policy = ToolPolicy(
        frozenset({PermissionLevel.WRITE}),
        require_plan_for_mutations=False,
    )

    result = AgentRuntime(
        FakeProvider(
            [ModelResponse(tool_calls=[ToolCall(id="cancel-1", name="confirmed_failure")])]
        ),
        ToolGateway(
            ToolContext(repository),
            [_ConfirmedFailureTool(calls)],
            policy=policy,
        ),
        state_store=store,
        owner_id="cancelling-worker",
    ).run(task)

    assert result.status is TaskStatus.CANCELLED
    cancelled = next(
        effect for effect in store.list_effects(task.id) if effect.provider_call_id == "cancel-1"
    )
    assert cancelled.status is EffectStatus.CANCELLED
    observation = store.get_tool_result(task.id, "cancel-1")
    assert observation is not None
    assert json.loads(observation.output) == {
        "backend_invoked": False,
        "effect_status": "cancelled",
        "next_action": "await_updated_requirements",
        "reason": "task cancelled before backend execution",
    }
    assert calls == []


def test_ordinary_edit_validates_the_actual_file_at_invocation(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    target = repository / "README.md"
    target.write_text("# Before\n", encoding="utf-8")
    store = _ModifyFileAfterPrepareStore(tmp_path / "state.db", target)
    task = Task(id="task-1", goal="Update README", repository=str(repository))
    provider = FakeProvider([*_file_responses(), ModelResponse(content="Requirements changed.")])

    result = AgentRuntime(
        provider,
        _file_gateway(repository),
        state_store=store,
        owner_id="constraint-aware-worker",
    ).run(task)

    assert result.status is TaskStatus.COMPLETED
    cancelled = next(
        effect for effect in store.list_effects(task.id) if effect.provider_call_id == "replace-1"
    )
    assert cancelled.status is EffectStatus.FAILED
    observation = store.get_tool_result(task.id, "replace-1")
    assert observation is not None and not observation.success
    assert cancelled.edit_snapshot is None
    assert target.read_text(encoding="utf-8") == "# Updated requirement\n"


@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
def test_explicit_retry_submits_one_turn_and_runs_only_the_new_model_call(
    tmp_path: Path, recovery_policy
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(
        id="task-1",
        goal="Inspect safely",
        repository=str(repository),
        execution=TaskExecutionConfig(tool_recovery_policy=recovery_policy),
    )

    class PluginListTool(ListFilesTool):
        # A plugin with the same name does not have the builtin read recovery guarantee.
        pass

    plugin = PluginListTool()
    with pytest.raises(KeyboardInterrupt, match="Effect preparation"):
        AgentRuntime(
            FakeProvider(
                [ModelResponse(tool_calls=[ToolCall(id="original-call", name="list_files")])]
            ),
            _InterruptBeforeFirstToolGateway(ToolContext(repository), [plugin]),
            state_store=store,
            owner_id="worker-before-crash",
        ).run(task)

    from patchloop.execution.ownership import ExecutionOwnershipManager

    current = store.get_task(task.id)
    manager = ExecutionOwnershipManager(store)
    owner = manager.acquire(
        session_id=current.session_id,
        task_id=task.id,
        owner_id="recovery",
        repository=repository,
        expected_version=current.version,
    )
    try:
        store.pair_interrupted_results(task.id, lease_guard=owner.lease_guard)
    finally:
        manager.release(owner)
    unknown = store.list_effects(task.id)[0]
    assert unknown.status is EffectStatus.UNKNOWN
    service = RecoveryService(store)
    options = dict(
        task_id=task.id,
        unknown_effect_id=unknown.id,
        duplicate_risk_acknowledged=True,
        evidence={"operator_note": "checked"},
        decision_source="operator",
        policy_version="1",
        config_version="1",
    )
    resolution = service.retry_pending(**options)
    assert service.retry_pending(**options).disposition == resolution.disposition
    assert not store.list_approvals(task.id)
    assert len(store.list_effects(task.id)) == 1

    backend_calls = []
    provider = FakeProvider(
        [
            ModelResponse(tool_calls=[ToolCall(id="new-model-call", name="list_files")]),
            ModelResponse(content="Done."),
        ]
    )
    runtime = AgentRuntime(
        provider, _CountingListGateway(repository, ToolPolicy(), backend_calls), state_store=store
    )
    result = SessionService(store, runtime).resume(current.session_id)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert backend_calls == ["new-model-call"]
    assert sum("Please reconsider" in m.content for m in provider.requests[0][0]) == 1
    assert store.get_effect(unknown.id).status is EffectStatus.UNKNOWN
    assert result.report.failed_tool_calls == 0
