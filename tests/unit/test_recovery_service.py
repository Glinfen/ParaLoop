from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from patchloop.domain import Task, TaskRuntimeCondition, TaskStatus, ToolCall, ToolResult
from patchloop.execution.approvals import build_approval
from patchloop.execution.effects import arguments_fingerprint
from patchloop.execution.models import (
    Effect,
    EffectStatus,
    Execution,
)
from patchloop.execution.recovery import RecoveryService
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import LeaseGuard
from patchloop.security import PolicyDecision
from patchloop.session.models import Session
from tests.support.fake_store import FakeStore


@pytest.fixture(params=["fake", "sqlite"])
def recovery_store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[object]:
    if request.param == "fake":
        yield FakeStore()
    else:
        yield SQLiteStore(tmp_path / "recovery.db")


def _unknown_effect(store: object) -> tuple[Task, Effect]:
    session = store.create_session(Session(id="session-1", workspace_ref="workspace"))
    task = store.start_task(
        session.id,
        Task(id="task-1", goal="Recover safely", repository="workspace"),
        expected_version=session.version,
    )
    execution = store.claim_execution(
        Execution(
            id="execution-1",
            session_id=session.id,
            task_id=task.id,
            owner_id="worker-1",
            lease_token="lease-token",
            lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        ),
        expected_version=task.version,
    )
    guard = LeaseGuard(
        execution.id,
        task.id,
        execution.lease_token,
        execution.generation,
        execution.owner_id,
    )
    arguments = {"path": "result.txt"}
    prepared = store.prepare_effects(
        [
            Effect(
                id="effect-unknown",
                task_id=task.id,
                step_id="step-original",
                batch_position=0,
                provider_call_id="call-original",
                tool_name="external_action",
                action_kind="write",
                arguments_summary=arguments,
                arguments_fingerprint=arguments_fingerprint(arguments),
                policy_result={"decision": PolicyDecision.ALLOW.value},
            )
        ],
        expected_version=store.get_task(task.id).version,
        lease_guard=guard,
    )[0]
    claimed = store.claim_effect(
        prepared.id,
        expected_version=prepared.version,
        lease_guard=guard,
    )
    unknown, recovering = store.mark_effect_unknown(
        claimed.id,
        expected_version=claimed.version,
        evidence={"source": "result_missing"},
        lease_guard=guard,
    )
    return recovering, unknown


def test_confirm_result_persists_evidence_and_terminal_effect(recovery_store: object) -> None:
    task, unknown = _unknown_effect(recovery_store)
    call = ToolCall(
        id=unknown.provider_call_id,
        name=unknown.tool_name,
        arguments=unknown.arguments_summary,
    )
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=True,
        output="verified external result",
    )

    resolution = RecoveryService(recovery_store).confirm_result(
        task_id=task.id,
        unknown_effect_id=unknown.id,
        call=call,
        result=result,
        evidence={"ticket": "INC-42", "verified_by": "operator"},
        decision_source="operator",
        expected_version=task.version,
    )

    assert resolution.task.runtime_condition is TaskRuntimeCondition.IDLE
    resolved = recovery_store.get_effect(unknown.id)
    assert resolved.status is EffectStatus.SUCCEEDED
    assert resolved.reconciliation_evidence == resolution.disposition.evidence
    assert recovery_store.get_tool_result(task.id, call.id) == result
    assert (
        recovery_store.get_recovery_disposition(resolution.disposition.id) == resolution.disposition
    )


def test_persisted_recovery_helpers_do_not_require_callers_to_rebuild_effect_identity(
    recovery_store: object,
) -> None:
    task, unknown = _unknown_effect(recovery_store)
    service = RecoveryService(recovery_store)

    assert service.pending(task.id) == [unknown]

    resolution = service.confirm_persisted_result(
        task_id=task.id,
        unknown_effect_id=unknown.id,
        success=True,
        output="verified by operator",
        evidence={"ticket": "INC-43"},
        decision_source="cli",
    )

    assert resolution.task.runtime_condition is TaskRuntimeCondition.IDLE
    assert service.pending(task.id) == []
    result = recovery_store.get_tool_result(task.id, unknown.provider_call_id)
    assert result is not None
    assert result.output == "verified by operator"


def test_legacy_retry_builder_requests_model_reassessment(
    recovery_store: object,
) -> None:
    task, unknown = _unknown_effect(recovery_store)
    retry = Effect(
        id="effect-retry",
        task_id=task.id,
        step_id="step-recovery-retry",
        batch_position=0,
        provider_call_id="call-retry",
        retry_of_effect_id=unknown.id,
        tool_name=unknown.tool_name,
        action_kind=unknown.action_kind,
        arguments_summary=unknown.arguments_summary,
        arguments_fingerprint=unknown.arguments_fingerprint,
        policy_result={
            "decision": PolicyDecision.REQUIRE_APPROVAL.value,
            "approval_required": True,
        },
    )
    approval = build_approval(
        task,
        retry,
        policy_version="policy-1",
        config_version="1",
    )

    resolution = RecoveryService(recovery_store).create_retry(
        task_id=task.id,
        unknown_effect_id=unknown.id,
        retry_effect=retry,
        approval=approval,
        duplicate_risk_acknowledged=True,
        evidence={"duplicate_risk_acknowledged": True},
        decision_source="operator",
        expected_version=task.version,
    )

    assert resolution.task.runtime_condition is TaskRuntimeCondition.IDLE
    assert recovery_store.get_effect(unknown.id).status is EffectStatus.UNKNOWN
    assert [e.id for e in recovery_store.list_effects(task.id)] == [unknown.id]
    assert not recovery_store.list_approvals(task.id)
    assert (
        "may already have taken effect"
        in recovery_store.get_tool_result(task.id, unknown.provider_call_id).output
    )


def test_retry_pending_commits_an_operator_turn(recovery_store: object) -> None:
    task, unknown = _unknown_effect(recovery_store)

    resolution = RecoveryService(recovery_store).retry_pending(
        task_id=task.id,
        unknown_effect_id=unknown.id,
        duplicate_risk_acknowledged=True,
        evidence={"duplicate_risk_acknowledged": True},
        decision_source="cli",
        policy_version="policy-1",
        config_version="1",
    )

    assert resolution.retry_effect is None and resolution.retry_approval is None
    turns = recovery_store.list_turns(task.session_id)
    assert [t.client_submission_id for t in turns if t.client_submission_id] == [
        f"recover-retry:{resolution.disposition.id}"
    ]


def test_retry_pending_rejects_missing_duplicate_risk_acknowledgement_without_mutation(
    recovery_store: object,
) -> None:
    task, unknown = _unknown_effect(recovery_store)
    service = RecoveryService(recovery_store)

    with pytest.raises(ValueError, match="duplicate-risk acknowledgement"):
        service.retry_pending(
            task_id=task.id,
            unknown_effect_id=unknown.id,
            duplicate_risk_acknowledged=False,
            evidence={"operator_note": "retry requested"},
            decision_source="cli",
            policy_version="policy-1",
            config_version="1",
        )

    assert service.pending(task.id) == [unknown]
    assert recovery_store.list_effects(task.id) == [unknown]
    assert recovery_store.get_recovery_disposition_for_effect(unknown.id) is None


def test_abandon_cancels_task_but_preserves_unknown_evidence(recovery_store: object) -> None:
    task, unknown = _unknown_effect(recovery_store)
    execution = recovery_store.get_execution("execution-1")
    recovery_store.release_execution(
        LeaseGuard(
            execution.id, task.id, execution.lease_token, execution.generation, execution.owner_id
        ),
        now=datetime.now(UTC),
    )
    task = recovery_store.get_task(task.id)

    resolution = RecoveryService(recovery_store).abandon(
        task_id=task.id,
        unknown_effect_id=unknown.id,
        evidence={"reason": "operator chose not to risk a duplicate"},
        decision_source="operator",
        expected_version=task.version,
    )

    assert resolution.task.status is TaskStatus.CANCELLED
    assert resolution.task.runtime_condition is TaskRuntimeCondition.ENDED
    assert recovery_store.get_effect(unknown.id).status is EffectStatus.UNKNOWN
    assert recovery_store.get_session("session-1").active_task_id is None
    assert (
        recovery_store.get_recovery_disposition(resolution.disposition.id).evidence
        == resolution.disposition.evidence
    )


def test_confirm_result_rejects_changed_action_without_mutation(recovery_store: object) -> None:
    task, unknown = _unknown_effect(recovery_store)

    with pytest.raises(ValueError, match="does not belong"):
        RecoveryService(recovery_store).confirm_result(
            task_id=task.id,
            unknown_effect_id=unknown.id,
            call=ToolCall(
                id=unknown.provider_call_id,
                name=unknown.tool_name,
                arguments={"path": "different.txt"},
            ),
            result=ToolResult(
                call_id=unknown.provider_call_id,
                tool_name=unknown.tool_name,
                success=True,
            ),
            evidence={"verified": True},
            decision_source="operator",
            expected_version=task.version,
        )

    assert (
        recovery_store.get_task(task.id).runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
    )
    assert recovery_store.get_effect(unknown.id).status is EffectStatus.UNKNOWN


def test_confirmation_after_pairing_adds_evidence_without_replacing_receipt(tmp_path):
    from patchloop.persistence_contracts import RecoveryRequired

    store = SQLiteStore(tmp_path / "paired.db")
    task, unknown = _unknown_effect(store)
    (execution,) = store.list_executions(task.id)
    guard = LeaseGuard(
        execution.id, task.id, execution.lease_token, execution.generation, execution.owner_id
    )
    store.pair_interrupted_results(task.id, lease_guard=guard)
    original = store.get_tool_result(task.id, unknown.provider_call_id)
    service = RecoveryService(store)
    values = dict(
        task_id=task.id,
        unknown_effect_id=unknown.id,
        success=True,
        output="found in the workspace",
        evidence={"check": "observed file"},
        decision_source="operator",
    )
    first = service.confirm_persisted_result(**values)
    assert service.confirm_persisted_result(**values).disposition == first.disposition
    assert original.recovery_source == "interrupted_unknown"
    assert store.get_tool_result(task.id, unknown.provider_call_id) == original
    assert store.get_effect(unknown.id).status is EffectStatus.UNKNOWN
    with pytest.raises(RecoveryRequired):
        service.confirm_persisted_result(**{**values, "success": False})
    evidence = [e for e in store.list_events(task.session_id) if e.type == "recovery.resolved"]
    assert [e.data["confirmed_result"]["output"] for e in evidence] == [values["output"]]


def test_unconsumed_legacy_retry_becomes_one_user_turn(tmp_path):
    from patchloop.execution.models import RecoveryDisposition, RecoveryDispositionKind
    from patchloop.sqlite_support import connect_write

    store = SQLiteStore(tmp_path / "old-retry.db")
    task, old = _unknown_effect(store)
    (execution,) = store.list_executions(task.id)
    guard = LeaseGuard(
        execution.id, task.id, execution.lease_token, execution.generation, execution.owner_id
    )
    retry = Effect(
        task_id=task.id,
        step_id="old-retry-step",
        batch_position=0,
        provider_call_id="old-retry-call",
        action_kind="write",
        tool_name=old.tool_name,
        arguments_summary=old.arguments_summary,
        retry_of_effect_id=old.id,
    )
    store.prepare_effects([retry], expected_version=task.version, lease_guard=guard)
    decision = RecoveryDisposition(
        unknown_effect_id=old.id,
        kind=RecoveryDispositionKind.CREATE_RETRY,
        retry_effect_id=retry.id,
        evidence={"duplicate_risk_acknowledged": True},
        decision_source="old-cli",
    )
    with connect_write(store.path) as db:
        db.execute(
            "INSERT INTO recovery_dispositions "
            "(id,unknown_effect_id,kind,retry_effect_id,decision_source,created_at,payload_json) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                decision.id,
                old.id,
                decision.kind.value,
                retry.id,
                decision.decision_source,
                decision.created_at.isoformat(),
                decision.model_dump_json(),
            ),
        )
    for _ in range(2):
        store.pair_interrupted_results(task.id, lease_guard=guard)
    turns = store.list_turns(task.session_id)
    assert [t.client_submission_id for t in turns if t.client_submission_id] == [
        f"recover-retry:{decision.id}"
    ]
    assert store.get_effect(retry.id).status is EffectStatus.CANCELLED
    assert store.get_recovery_disposition(decision.id) == decision
    assert store.get_tool_result(task.id, retry.provider_call_id) is None
