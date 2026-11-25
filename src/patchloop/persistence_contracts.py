"""Backend-neutral SRF-01 persistence contracts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from patchloop.domain import (
    AgentStep,
    Task,
    ToolCall,
    ToolResult,
)
from patchloop.events import (
    SessionEvent,
)
from patchloop.execution.approvals import (
    ApprovalResolution,
)
from patchloop.execution.models import (
    Approval,
    ControlRequest,
    ControlStatus,
    Effect,
    EffectStatus,
    Execution,
    RecoveryDisposition,
    WorkspaceLease,
)
from patchloop.execution.policy import (
    ActionDescriptor,
    ApprovalGrant,
    ApprovalScopeKind,
    PolicyEvaluation,
    PolicyRule,
)
from patchloop.providers.base import (
    ModelResponse,
    ModelUsage,
    ProviderRequest,
    ProviderRequestPurpose,
)
from patchloop.session.models import Session, SessionCheckpoint, Turn
from patchloop.workspace.store import WorkspaceStore as WorkspaceStore

if TYPE_CHECKING:
    from patchloop.context.mutations import PreparedTaskMutation
    from patchloop.workspace.models import ChangeRecord


class ContractError(RuntimeError):
    """Base class for structured persistence boundary errors."""

    code = "contract_error"

    def __init__(self, message: str, **details: object) -> None:
        super().__init__(message)
        self.details = details


class CheckpointSchemaError(RuntimeError):
    """Raised when a persisted checkpoint cannot be safely adapted."""


class StateConsistencyError(ContractError):
    """A local snapshot conflicts with authoritative committed task state."""

    code = "state_consistency"


class TieredPublicationConflict(StateConsistencyError):
    def __init__(self, reason_code: str, task_id: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code, task_id=task_id)


class StaleVersion(ContractError):
    code = "stale_version"

    def __init__(self, entity_id: str, expected: int, actual: int) -> None:
        super().__init__(
            f"stale version for {entity_id}: expected {expected}, actual {actual}",
            entity_id=entity_id,
            expected=expected,
            actual=actual,
        )
        self.entity_id = entity_id
        self.expected = expected
        self.actual = actual


class LeaseConflict(ContractError):
    code = "lease_conflict"

    def __init__(self, resource_id: str, owner_id: str | None = None) -> None:
        super().__init__(
            f"execution lease is already held for {resource_id}",
            resource_id=resource_id,
            owner_id=owner_id,
        )
        self.resource_id = resource_id
        self.owner_id = owner_id


class LeaseLost(ContractError):
    code = "lease_lost"

    def __init__(self, resource_id: str) -> None:
        super().__init__(
            f"execution lease is no longer valid for {resource_id}", resource_id=resource_id
        )
        self.resource_id = resource_id


class ApprovalConflict(ContractError):
    code = "approval_conflict"

    def __init__(self, approval_id: str, actual: str, requested: str) -> None:
        super().__init__(
            f"approval {approval_id} already has decision {actual}; cannot apply {requested}",
            approval_id=approval_id,
            actual=actual,
            requested=requested,
        )
        self.approval_id = approval_id
        self.actual = actual
        self.requested = requested


class EffectIdentityConflict(ContractError):
    code = "effect_identity_conflict"

    def __init__(self, effect_id: str, identity_key: tuple[str, str, int]) -> None:
        super().__init__(
            f"effect identity conflict for {effect_id}",
            effect_id=effect_id,
            identity_key=identity_key,
        )
        self.effect_id = effect_id
        self.identity_key = identity_key


class RecoveryRequired(ContractError):
    code = "recovery_required"

    def __init__(
        self, task_id: str, effect_id: str | None = None, *, reason: str | None = None
    ) -> None:
        message = f"recovery disposition is required for task {task_id}"
        if reason is not None:
            message = f"workspace recovery required for task {task_id}: {reason}"
        super().__init__(
            message,
            task_id=task_id,
            effect_id=effect_id,
        )
        self.task_id = task_id
        self.effect_id = effect_id


class SubmissionConflict(ContractError):
    code = "submission_conflict"

    def __init__(self, session_id: str, client_submission_id: str) -> None:
        super().__init__(
            f"client submission {client_submission_id} conflicts in session {session_id}",
            session_id=session_id,
            client_submission_id=client_submission_id,
        )
        self.session_id = session_id
        self.client_submission_id = client_submission_id


class ExpiredObservation(ContractError):
    code = "expired_observation"

    def __init__(self, event_id: str) -> None:
        super().__init__("advisory expired before input admission", event_id=event_id)
        self.event_id = event_id


class InputRevisionConflict(ContractError):
    code = "input_revision_conflict"

    def __init__(self, session_id: str, expected: int, actual: int) -> None:
        super().__init__(
            f"input revision changed for {session_id}: expected {expected}, actual {actual}",
            session_id=session_id,
            expected=expected,
            actual=actual,
        )
        self.session_id = session_id
        self.expected = expected
        self.actual = actual


class ControlRequested(ContractError):
    code = "control_requested"

    def __init__(self, task_id: str, request_id: str) -> None:
        super().__init__(
            f"control request {request_id} is pending for task {task_id}",
            task_id=task_id,
            request_id=request_id,
        )
        self.task_id = task_id
        self.request_id = request_id


@dataclass(frozen=True)
class LeaseGuard:
    """Opaque execution fencing data required by execution-owned writes."""

    execution_id: str
    task_id: str
    token: str
    generation: int
    owner_id: str


@dataclass(frozen=True)
class WorkspaceLeaseGuard:
    """Opaque fencing data for a workspace writer."""

    workspace_id: str
    execution_id: str
    token: str
    generation: int
    owner_id: str


class ProviderRequestStatus(StrEnum):
    PENDING = "pending"
    RESPONSE_READY = "response_ready"
    COMPLETED = "completed"
    INVALIDATED = "invalidated"


class ProviderAttemptStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ProviderUsageStatus(StrEnum):
    REPORTED = "reported"
    UNKNOWN = "unknown"
    UNREPORTED = "unreported"


class ProviderRequestRecord(BaseModel):
    """Durable identity and completion state for one logical provider request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str = Field(min_length=1, max_length=256)
    task_id: str = Field(min_length=1, max_length=128)
    purpose: ProviderRequestPurpose
    step_index: int = Field(ge=0)
    epoch_generation: int = Field(default=0, ge=0)
    input_revision: int = Field(default=0, ge=0)
    compression_part: str = Field(
        default="",
        pattern=r"^(|segment-[0-3]|merge|repair|tier-select|summary-[1-3])$",
        exclude_if=lambda value: value == "",
    )
    binding_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    session_event_sequence: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    input_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    status: ProviderRequestStatus = ProviderRequestStatus.PENDING
    response: ModelResponse | None = None
    response_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    usage: ModelUsage | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def logical_key(self) -> tuple[str, ProviderRequestPurpose, int, int, int, str]:
        return (
            self.task_id,
            self.purpose,
            self.step_index,
            self.epoch_generation,
            self.input_revision,
            self.compression_part,
        )

    @model_validator(mode="after")
    def validate_response_state(self) -> ProviderRequestRecord:
        if self.compression_part in {"tier-select", "summary-1", "summary-2", "summary-3"} and (
            self.purpose is not ProviderRequestPurpose.EPOCH_COMPRESSION
        ):
            raise ValueError("tiered parts require epoch compression purpose")
        if self.response is None and self.response_sha256 is not None:
            raise ValueError("provider response digest requires a stored response")
        if self.response is not None and self.response_sha256 is None:
            raise ValueError("stored provider response requires an integrity digest")
        if (
            self.status in {ProviderRequestStatus.RESPONSE_READY, ProviderRequestStatus.COMPLETED}
            and self.response is None
        ):
            raise ValueError("completed provider request requires its full response")
        if self.status is ProviderRequestStatus.INVALIDATED and self.response is not None:
            raise ValueError("invalidated provider request cannot retain a replayable response")
        return self


@dataclass(frozen=True)
class RequestHistory:
    header: dict[str, object]
    context: dict[str, object]
    request: ProviderRequest | None = None


class ProviderAttemptOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    interrupted_text: str | None = Field(default=None, exclude=True)
    timeout_layer: str | None = Field(default=None, exclude_if=lambda v: v is None)
    status: ProviderAttemptStatus
    error_kind: str | None = Field(default=None, max_length=128)
    safe_message: str | None = Field(default=None, max_length=2_000)
    usage_status: ProviderUsageStatus = ProviderUsageStatus.UNKNOWN
    usage: ModelUsage | None = None
    request_sent: bool | None = None
    finish_reason: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    response_status: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    incomplete_reason: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_terminal_outcome(self) -> ProviderAttemptOutcome:
        if self.status not in {
            ProviderAttemptStatus.FAILED,
            ProviderAttemptStatus.CANCELLED,
            ProviderAttemptStatus.INTERRUPTED,
        }:
            raise ValueError("provider attempt outcome must be terminal and unsuccessful")
        return self


class ProviderAttemptRecord(BaseModel):
    """One network attempt, including failed/unknown remote usage states."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt_id: str = Field(min_length=1, max_length=256)
    request_id: str = Field(min_length=1, max_length=256)
    execution_id: str = Field(min_length=1, max_length=128)
    ordinal: int = Field(ge=1)
    timeout_layer: str | None = Field(default=None, exclude_if=lambda v: v is None)
    status: ProviderAttemptStatus = ProviderAttemptStatus.RUNNING
    user_interrupted: bool = Field(default=False, exclude_if=lambda value: not value)
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    error_kind: str | None = Field(default=None, max_length=128)
    safe_message: str | None = Field(default=None, max_length=2_000)
    usage_status: ProviderUsageStatus = ProviderUsageStatus.UNREPORTED
    usage: ModelUsage | None = None
    failed_response: ModelResponse | None = Field(default=None, exclude_if=lambda v: v is None)
    failed_response_sha256: str | None = Field(default=None, exclude_if=lambda v: v is None)
    request_sent: bool | None = None
    usage_conflict: bool = Field(default=False, exclude_if=lambda value: value is False)
    finish_reason: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    response_status: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    incomplete_reason: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    budget_reservation_usd: float = Field(default=0.0, ge=0.0)
    input_reservation_tokens: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    output_reservation_tokens: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )

    @property
    def rejected_credentials(self) -> bool:
        return (
            self.status is ProviderAttemptStatus.FAILED
            and self.error_kind == "authentication"
            and self.usage is None
            and not self.usage_conflict
            and (
                self.usage_status is ProviderUsageStatus.UNREPORTED
                or self.safe_message == "provider rejected the configured credentials"
            )
        )

    @property
    def usage_resolved(self) -> bool:
        return (
            self.request_sent is False
            or self.rejected_credentials
            or (
                self.usage is not None
                and self.usage.input_tokens_reported is True
                and self.usage.output_tokens_reported is True
                and self.usage.usage_consistent
                and self.usage.cost_status != "unknown"
            )
        )

    @model_validator(mode="after")
    def validate_terminal_state(self) -> ProviderAttemptRecord:
        if self.status is ProviderAttemptStatus.RUNNING and self.finished_at is not None:
            raise ValueError("running provider attempt cannot have a finish time")
        if self.status is not ProviderAttemptStatus.RUNNING and self.finished_at is None:
            raise ValueError("terminal provider attempt requires a finish time")
        return self


def has_accounted_interruption(
    status: ProviderRequestStatus,
    attempts: Sequence[ProviderAttemptRecord],
    checkpoint: SessionCheckpoint,
) -> bool:
    return (
        status is ProviderRequestStatus.INVALIDATED
        and bool(attempts)
        and attempts[-1].user_interrupted
        and attempts[-1].attempt_id in checkpoint.accounted_provider_attempt_ids
    )


def requires_provider_reconciliation(attempt: ProviderAttemptRecord) -> bool:
    return attempt.request_sent is not False and attempt.error_kind not in {
        "authentication",
        "configuration",
        "rate_limit",
    }


def can_retry_provider_request(
    request: ProviderRequestRecord,
    attempts: Sequence[ProviderAttemptRecord],
    *,
    task_id: str,
    active_execution_id: str | None,
) -> bool:
    """Check the same transport facts for the CLI hint and the fenced authorization."""
    if (
        request.task_id != task_id
        or request.purpose is not ProviderRequestPurpose.AGENT_STEP
        or request.status is not ProviderRequestStatus.PENDING
        or request.response is not None
        or not attempts
        or attempts[-1].user_interrupted
        or any(
            a.status is ProviderAttemptStatus.RUNNING and a.execution_id == active_execution_id
            for a in attempts
        )
    ):
        return False
    ambiguous = [a for a in attempts if requires_provider_reconciliation(a)]
    return bool(ambiguous) and all(
        a.status is ProviderAttemptStatus.RUNNING
        or (
            a.status in {ProviderAttemptStatus.FAILED, ProviderAttemptStatus.INTERRUPTED}
            and not a.user_interrupted
            and (
                a.error_kind in {"timeout", "connection", "truncated"}
                or (a.status is ProviderAttemptStatus.INTERRUPTED and a.error_kind is None)
            )
        )
        for a in ambiguous
    )


class ProviderRequestConflict(ContractError):
    code = "provider_request_conflict"

    def __init__(
        self, request_id: str, message: str = "provider request identity conflict"
    ) -> None:
        super().__init__(message, request_id=request_id)
        self.request_id = request_id


class AdvanceStatus(StrEnum):
    PROGRESSED = "progressed"
    WAITING = "waiting"
    PAUSED = "paused"
    RECOVERY_REQUIRED = "recovery_required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class AdvanceResult:
    """Stable Runtime port result; callers need not parse exception text."""

    status: AdvanceStatus
    execution: Execution
    detail: str = ""


class SessionStore(Protocol):
    def create_session(self, session: Session) -> Session: ...

    def list_sessions(self, workspace_ref: str | None = None) -> list[Session]: ...

    def get_session(self, session_id: str) -> Session: ...

    def append_turn(
        self,
        turn: Turn,
        *,
        expected_version: int | None = None,
        expected_task_id: str | None = None,
    ) -> Turn: ...

    def list_turns(self, session_id: str, *, after_sequence: int = 0) -> list[Turn]: ...

    def append_event(
        self, event: SessionEvent, *, expected_sequence: int | None = None
    ) -> SessionEvent: ...

    def list_events(self, session_id: str, *, after_sequence: int = 0) -> list[SessionEvent]: ...

    def start_task(self, session_id: str, task: Task, *, expected_version: int) -> Task: ...

    def request_pause(
        self, request: ControlRequest, *, expected_version: int
    ) -> ControlRequest: ...

    def request_cancel(
        self, request: ControlRequest, *, expected_version: int
    ) -> ControlRequest: ...

    def close_session(self, session_id: str, *, expected_version: int) -> Session: ...


class ModelCallStore(Protocol):
    """Request/attempt transactions, without task or effect mutation."""

    def begin_provider_request(
        self,
        record: ProviderRequestRecord,
        *,
        lease_guard: LeaseGuard,
        request_history: RequestHistory | None = None,
        explicit_retry: bool = False,
    ) -> ProviderRequestRecord: ...

    def begin_provider_attempt(
        self, record: ProviderAttemptRecord, *, lease_guard: LeaseGuard
    ) -> ProviderAttemptRecord: ...

    def finish_provider_attempt(
        self,
        attempt_id: str,
        outcome: ProviderAttemptOutcome,
        *,
        lease_guard: LeaseGuard,
    ) -> ProviderAttemptRecord: ...

    def record_provider_usage(
        self,
        attempt_id: str,
        usage: ModelUsage | None,
        *,
        lease_guard: LeaseGuard,
        diagnostics: dict[str, str] | None = None,
    ) -> ProviderAttemptRecord: ...

    def commit_provider_response(
        self,
        request_id: str,
        response: ModelResponse,
        *,
        lease_guard: LeaseGuard,
    ) -> ProviderRequestRecord: ...

    def get_provider_request(self, request_id: str) -> ProviderRequestRecord: ...

    def list_provider_attempts(self, request_id: str) -> list[ProviderAttemptRecord]: ...

    def invalidate_provider_request(
        self, request_id: str, *, lease_guard: LeaseGuard
    ) -> ProviderRequestRecord: ...

    def list_task_provider_attempts(self, task_id: str) -> list[ProviderAttemptRecord]: ...

    def record_provider_failed_response(
        self, attempt_id: str, response: ModelResponse, *, lease_guard: LeaseGuard
    ) -> None: ...


class RuntimeStore(ModelCallStore, Protocol):
    def replace_effect_approval(
        self,
        effect_id: str,
        replacement: Effect,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]: ...

    def create_task(self, task: Task) -> Task: ...

    def get_task(self, task_id: str) -> Task: ...

    def update_task(
        self,
        task: Task,
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> Task: ...

    def commit_tool_result(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        expected_version: int | None = None,
        lease_guard: LeaseGuard | None = None,
    ) -> ToolResult: ...

    def get_tool_result(self, task_id: str, call_id: str) -> ToolResult | None: ...

    def list_tool_results(self, task_id: str) -> list[ToolResult]: ...

    def can_reconcile_reads(self, task_id: str) -> bool: ...

    def get_execution(self, execution_id: str) -> Execution: ...

    def list_executions(self, task_id: str) -> list[Execution]: ...

    def claim_execution(
        self,
        execution: Execution,
        *,
        expected_version: int | None = None,
        now: datetime | None = None,
    ) -> Execution: ...

    def renew_execution(
        self, lease_guard: LeaseGuard, *, now: datetime, lease_expires_at: datetime
    ) -> Execution: ...

    def release_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> None: ...

    def assert_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> Execution: ...

    def acquire_workspace_writer(
        self, lease: WorkspaceLease, *, lease_guard: LeaseGuard, now: datetime
    ) -> WorkspaceLease: ...

    def renew_workspace_writer(
        self,
        lease_guard: WorkspaceLeaseGuard,
        *,
        now: datetime,
        lease_expires_at: datetime,
    ) -> WorkspaceLease: ...

    def release_workspace_writer(
        self, lease_guard: WorkspaceLeaseGuard, *, now: datetime
    ) -> None: ...

    def assert_workspace_writer(
        self, lease_guard: WorkspaceLeaseGuard, *, now: datetime
    ) -> WorkspaceLease: ...

    def prepare_effects(
        self,
        effects: Sequence[Effect],
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> list[Effect]: ...

    def prepare_effect_batch(
        self,
        step: AgentStep,
        effects: Sequence[Effect],
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
        provider_request_id: str | None = None,
    ) -> list[Effect]: ...

    def decide_approval(
        self, approval: Approval, *, expected_version: int | None = None
    ) -> Approval: ...

    def request_effect_approval(
        self,
        effect_id: str,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]: ...

    def resolve_effect_approval(
        self,
        approval_id: str,
        *,
        approved: bool,
        source: str,
        expected_version: int,
        workspace_ref: str,
        policy_version: str,
        config_version: str,
        scope_kind: ApprovalScopeKind = ApprovalScopeKind.ONCE,
        expires_at: datetime | None = None,
        reason: str | None = None,
    ) -> ApprovalResolution: ...

    def claim_effect(
        self,
        effect_id: str,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
        effect_fingerprint: str | None = None,
        workspace_ref: str | None = None,
        policy_version: str | None = None,
        config_version: str | None = None,
        policy_decision: str | None = None,
        configured_rules: tuple[PolicyRule, ...] = (),
        current_evaluation: PolicyEvaluation | None = None,
        expected_input_sequence: int | None = None,
    ) -> Effect: ...

    def commit_effect(
        self,
        effect: Effect,
        *,
        expected_version: int,
        result_ref: str | None,
        observation_ref: str | None,
        lease_guard: LeaseGuard,
        call: ToolCall | None = None,
        result: ToolResult | None = None,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
        workspace_change: ChangeRecord | None = None,
    ) -> Effect: ...

    def settle_unexecuted_effect(
        self,
        effect_id: str,
        *,
        status: EffectStatus,
        expected_version: int,
        call: ToolCall,
        result: ToolResult,
        lease_guard: LeaseGuard,
    ) -> Effect: ...

    def mark_effect_unknown(
        self,
        effect_id: str,
        *,
        expected_version: int,
        evidence: dict[str, object],
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Task]: ...

    def request_control(
        self, request: ControlRequest, *, expected_version: int
    ) -> ControlRequest: ...

    def settle_control(
        self,
        request_id: str,
        *,
        status: ControlStatus,
        expected_version: int,
        cleanup_info: str | None = None,
    ) -> ControlRequest: ...

    def get_pending_control(self, task_id: str) -> ControlRequest | None: ...

    def get_control_request(self, request_id: str) -> ControlRequest: ...

    def resolve_recovery(
        self,
        disposition: RecoveryDisposition,
        *,
        task_id: str,
        expected_version: int,
        confirmed_call: ToolCall | None = None,
        confirmed_result: ToolResult | None = None,
        retry_effect: Effect | None = None,
        retry_approval: Approval | None = None,
    ) -> Task: ...

    def get_recovery_disposition(self, disposition_id: str) -> RecoveryDisposition: ...

    def get_recovery_disposition_for_effect(self, effect_id: str) -> RecoveryDisposition | None: ...

    def commit_checkpoint(
        self,
        checkpoint: SessionCheckpoint,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> SessionCheckpoint: ...

    def get_session_checkpoint(self, task_id: str) -> SessionCheckpoint: ...


class PolicyStore(Protocol):
    def put_policy_rule(self, rule: PolicyRule) -> PolicyRule: ...

    def list_policy_rules(self, workspace_ref: str) -> list[PolicyRule]: ...

    def get_grant(self, grant_id: str) -> ApprovalGrant: ...

    def list_grants(self, scope_id: str) -> list[ApprovalGrant]: ...

    def consume_grant(
        self,
        grant_id: str,
        descriptor: ActionDescriptor,
        *,
        expected_version: int,
        policy_version: str,
        config_version: str,
        configured_rules: tuple[PolicyRule, ...] = (),
    ) -> ApprovalGrant: ...

    def revoke_grant(
        self, grant_id: str, *, source: str, reason: str | None = None, expected_version: int
    ) -> ApprovalGrant: ...


class Store(SessionStore, RuntimeStore, PolicyStore, Protocol):
    """Combined backend boundary for a composition root."""

    pass


class RuntimePort(Protocol):
    def advance(self, execution: Execution) -> AdvanceResult: ...


class EffectPort(Protocol):
    def prepare(self, execution: Execution, effects: Sequence[Effect]) -> list[Effect]: ...

    def execute(self, execution: Execution, effect: Effect) -> Effect: ...

    def reconcile(self, execution: Execution, effect: Effect) -> Effect: ...


__all__ = [
    "AdvanceResult",
    "AdvanceStatus",
    "ApprovalConflict",
    "CheckpointSchemaError",
    "ContractError",
    "ControlRequested",
    "EffectIdentityConflict",
    "EffectPort",
    "InputRevisionConflict",
    "LeaseConflict",
    "LeaseGuard",
    "LeaseLost",
    "ModelCallStore",
    "PolicyStore",
    "ProviderAttemptOutcome",
    "ProviderAttemptRecord",
    "ProviderAttemptStatus",
    "ProviderRequestConflict",
    "ProviderRequestRecord",
    "ProviderRequestStatus",
    "ProviderUsageStatus",
    "RecoveryRequired",
    "RuntimePort",
    "RuntimeStore",
    "SessionStore",
    "StaleVersion",
    "StateConsistencyError",
    "Store",
    "SubmissionConflict",
    "TieredPublicationConflict",
    "WorkspaceLeaseGuard",
    "WorkspaceStore",
]
