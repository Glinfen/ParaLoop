"""Public SQLite facade with shared, replaceable resources."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import patchloop.persistence.approvals as approvals
import patchloop.persistence.checkpoints as checkpoints
import patchloop.persistence.edit_sizes as edit_sizes
import patchloop.persistence.effects as effect_ops
import patchloop.persistence.executions as executions
import patchloop.persistence.history as history
import patchloop.persistence.migrations as migrations
import patchloop.persistence.provider_requests as provider_requests
import patchloop.persistence.recovery as recovery
import patchloop.persistence.sessions as sessions
import patchloop.persistence.task_mutations as task_mutations
from patchloop.context.history import (
    HistoryEntry,
    HistoryKind,
    HistoryPage,
)
from patchloop.context.mutations import PreparedTaskMutation
from patchloop.context.presentation import ToolDiagnosticV1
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
    ControlKind,
    ControlRequest,
    ControlStatus,
    Effect,
    EffectStatus,
    Execution,
    RecoveryDisposition,
    RecoveryDispositionKind,
    WorkspaceLease,
)
from patchloop.execution.policy import (
    ActionDescriptor,
    ApprovalGrant,
    ApprovalScopeKind,
    PolicyEvaluation,
    PolicyRule,
)
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.memory.store import SQLiteMemoryStore
from patchloop.persistence.checkpoint_models import RuntimeCheckpoint
from patchloop.persistence.project_delivery import DeliveryStore
from patchloop.persistence.projects import ProjectStore
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseGuard,
    ProviderAttemptOutcome,
    ProviderAttemptRecord,
    ProviderRequestRecord,
    RequestHistory,
    WorkspaceLeaseGuard,
)
from patchloop.providers.base import (
    ModelResponse,
    ModelUsage,
    ProviderRequest,
)
from patchloop.providers.continuation import (
    ContinuationCodec,
)
from patchloop.sandbox import ManagedCommandIdentity
from patchloop.security import SecretRedactor
from patchloop.session.models import Session, SessionCheckpoint, Turn
from patchloop.sqlite_support import (
    MigrationBackup,
)
from patchloop.workspace.models import ChangeRecord
from patchloop.workspace.store import SQLiteWorkspaceMixin


class SQLiteStore(SQLiteWorkspaceMixin):
    def __init__(self, path: Path, redactor: SecretRedactor | None = None) -> None:
        redactor = redactor or SecretRedactor()
        continuation_codec = ContinuationCodec(redactor)
        path.parent.mkdir(parents=True, exist_ok=True)
        backup = migrations.initialize(path)
        memory = SQLiteMemoryStore(path, redactor)
        self._resources = StoreResources(path, redactor, continuation_codec, memory, backup)

    @property
    def projects(self) -> ProjectStore:
        return ProjectStore(self.path)

    @property
    def deliveries(self) -> DeliveryStore:
        return DeliveryStore(self._resources)

    @property
    def path(self) -> Path:
        return self._resources.path

    @path.setter
    def path(self, value: Path) -> None:
        self._resources.path = value
        self._resources.checkpoint_cache = self._resources.request_cache = None

    @property
    def redactor(self) -> SecretRedactor:
        return self._resources.redactor

    @redactor.setter
    def redactor(self, value: SecretRedactor) -> None:
        self._resources.redactor = value

    @property
    def continuation_codec(self) -> ContinuationCodec:
        return self._resources.continuation_codec

    @continuation_codec.setter
    def continuation_codec(self, value: ContinuationCodec) -> None:
        self._resources.continuation_codec = value

    @property
    def memory(self) -> SQLiteMemoryStore:
        return self._resources.memory

    @memory.setter
    def memory(self, value: SQLiteMemoryStore) -> None:
        self._resources.memory = value

    @property
    def last_migration_backup(self) -> MigrationBackup | None:
        return self._resources.last_migration_backup

    @last_migration_backup.setter
    def last_migration_backup(self, value: MigrationBackup | None) -> None:
        self._resources.last_migration_backup = value

    def get_task_note(
        self, task_id: str, note_id: str, revision: int | None = None
    ) -> TaskNoteContentV1:
        return task_mutations.get_task_note(self._resources, task_id, note_id, revision)

    def register_tool_call(
        self, task_id: str, call: ToolCall, *, lease_guard: LeaseGuard
    ) -> tuple[int, datetime]:
        return history.register_tool_call(self._resources, task_id, call, lease_guard=lease_guard)

    def get_tool_call_sequence(self, task_id: str, call_id: str) -> tuple[int, datetime]:
        return history.get_tool_call_sequence(self._resources, task_id, call_id)

    def note_tool_sources(self, task_id: str, ordinals: list[int]) -> dict[int, tuple[str, bool]]:
        return history.note_tool_sources(self._resources, task_id, ordinals)

    def get_registered_tool_call(self, task_id: str, call_id: str) -> ToolCall:
        return history.get_registered_tool_call(self._resources, task_id, call_id)

    def list_task_provider_attempts(self, task_id: str) -> list[ProviderAttemptRecord]:
        return provider_requests.list_task_provider_attempts(self._resources, task_id)

    def list_task_notes(
        self, task_id: str, *, include_archived: bool = False
    ) -> list[TaskNoteContentV1]:
        return task_mutations.list_task_notes(
            self._resources, task_id, include_archived=include_archived
        )

    def invalidate_task_note(
        self,
        task_id: str,
        note_id: str,
        *,
        expected_revision: int,
        lease_guard: LeaseGuard,
    ) -> TaskNoteContentV1:
        return task_mutations.invalidate_task_note(
            self._resources,
            task_id,
            note_id,
            expected_revision=expected_revision,
            lease_guard=lease_guard,
        )

    def append_history(
        self,
        task_id: str,
        *,
        source_key: str,
        kind: HistoryKind,
        content: str | None,
        created_at: datetime | None = None,
        readable: bool = True,
        capture_incomplete: bool = False,
        missing_bytes: int = 0,
        request_id: str | None = None,
        call_id: str | None = None,
        event_id: str | None = None,
        lease_guard: LeaseGuard | None = None,
    ) -> HistoryEntry:
        return history.append_history(
            self._resources,
            task_id,
            source_key=source_key,
            kind=kind,
            content=content,
            created_at=created_at,
            readable=readable,
            capture_incomplete=capture_incomplete,
            missing_bytes=missing_bytes,
            request_id=request_id,
            call_id=call_id,
            event_id=event_id,
            lease_guard=lease_guard,
        )

    def store_evidence_catalog(
        self,
        task_id: str,
        catalog: Any,
        fragments: Any,
        sources: Any,
        *,
        lease_guard: LeaseGuard | None = None,
    ) -> str:
        return history.store_evidence_catalog(
            self._resources, task_id, catalog, fragments, sources, lease_guard=lease_guard
        )

    def list_task_history(
        self, task_id: str, *, kind: HistoryKind | None = None
    ) -> list[HistoryEntry]:
        return history.list_task_history(self._resources, task_id, kind=kind)

    def tool_call_id_for_history(self, task_id: str, ref: str) -> str | None:
        return history.tool_call_id_for_history(self._resources, task_id, ref)

    def get_history_cursor(self, task_id: str) -> int:
        return history.get_history_cursor(self._resources, task_id)

    def read_history(
        self, task_id: str, ref: str, *, offset: int = 0, limit: int = 4_000
    ) -> HistoryPage:
        return history.read_history(self._resources, task_id, ref, offset=offset, limit=limit)

    def save_task(self, task: Task, *, lease_guard: LeaseGuard | None = None) -> None:
        return sessions.save_task(self._resources, task, lease_guard=lease_guard)

    def get_task(self, task_id: str) -> Task:
        return sessions.get_task(self._resources, task_id)

    def complete_task(
        self, task: Task, step: AgentStep, summary: str, *, lease_guard: LeaseGuard | None
    ) -> Task:
        return sessions.complete_task(self._resources, task, step, summary, lease_guard=lease_guard)

    def record_step(self, step: AgentStep, *, lease_guard: LeaseGuard | None = None) -> None:
        return sessions.record_step(self._resources, step, lease_guard=lease_guard)

    def get_step(self, task_id: str, index: int) -> AgentStep | None:
        return sessions.get_step(self._resources, task_id, index)

    def count_tool_results(self, task_id: str) -> int:
        return effect_ops.count_tool_results(self._resources, task_id)

    def effects_for_call(self, task_id: str, call_id: str) -> list[Effect]:
        return effect_ops.effects_for_call(self._resources, task_id, call_id)

    def edit_reference_lines(self, task_id: str, path: str) -> int | None:
        return edit_sizes.edit_reference_lines(self._resources, task_id, path)

    def committed_edit_for_restore(
        self, task_id: str, call_id: str, path: str
    ) -> tuple[Effect, bool] | None:
        return effect_ops.committed_edit_for_restore(self._resources, task_id, call_id, path)

    def step_effects(self, task_id: str, step_id: str) -> list[Effect]:
        return effect_ops.step_effects(self._resources, task_id, step_id)

    def list_steps(self, task_id: str) -> list[AgentStep]:
        return sessions.list_steps(self._resources, task_id)

    def record_tool_call(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        lease_guard: LeaseGuard | None = None,
    ) -> None:
        return effect_ops.record_tool_call(
            self._resources, task_id, call, result, lease_guard=lease_guard
        )

    def get_tool_result(self, task_id: str, call_id: str) -> ToolResult | None:
        return effect_ops.get_tool_result(self._resources, task_id, call_id)

    def list_tool_results(self, task_id: str) -> list[ToolResult]:
        return effect_ops.list_tool_results(self._resources, task_id)

    def list_committed_tool_calls(self, task_id: str) -> list[tuple[ToolCall, ToolResult]]:
        return effect_ops.list_committed_tool_calls(self._resources, task_id)

    def get_tool_diagnostic(
        self,
        task_id: str,
        call_id: str,
    ) -> tuple[ToolDiagnosticV1 | None, str]:
        return history.get_tool_diagnostic(self._resources, task_id, call_id)

    def save_checkpoint(
        self, checkpoint: RuntimeCheckpoint, *, lease_guard: LeaseGuard | None = None
    ) -> None:
        checkpoints.save_checkpoint(self._resources, checkpoint, lease_guard=lease_guard)

    def start_task_checkpoint(
        self, task: Task, checkpoint: RuntimeCheckpoint, *, lease_guard: LeaseGuard | None
    ) -> Task:
        started = checkpoints.save_checkpoint(
            self._resources,
            checkpoint,
            lease_guard=lease_guard,
            starting_task=task,
        )
        assert started is not None
        return started

    def pair_interrupted_results(
        self, task_id: str, *, lease_guard: LeaseGuard, defer_step_index: int | None = None
    ) -> None:
        recovery.pair_interrupted_results(
            self._resources, task_id, lease_guard=lease_guard, defer_step_index=defer_step_index
        )

    def can_reconcile_reads(self, task_id: str) -> bool:
        return executions.can_reconcile_reads(self._resources, task_id)

    def approval_continuations(self, task_id: str, *, lease_guard: LeaseGuard) -> set[str]:
        return executions.approval_continuations(self._resources, task_id, lease_guard=lease_guard)

    def record_execution_interruption(self, guard: LeaseGuard) -> None:
        executions.record_execution_interruption(self._resources, guard)

    def resume_checkpoint(
        self, task_id: str, *, lease_guard: LeaseGuard | None = None
    ) -> RuntimeCheckpoint:
        return checkpoints.get_checkpoint(
            self._resources, task_id, for_resume=True, lease_guard=lease_guard
        )

    def get_checkpoint(self, task_id: str) -> RuntimeCheckpoint:
        return checkpoints.get_checkpoint(self._resources, task_id)

    def record_artifact(
        self, task_id: str, path: Path, *, lease_guard: LeaseGuard | None = None
    ) -> None:
        return sessions.record_artifact(self._resources, task_id, path, lease_guard=lease_guard)

    def list_artifacts(self, task_id: str) -> list[Path]:
        return sessions.list_artifacts(self._resources, task_id)

    def cancel_task(self, task_id: str) -> Task:
        task = self.get_task(task_id)
        if task.outcome.value == "active":
            self.request_cancel(
                ControlRequest(task_id=task_id, kind=ControlKind.CANCEL),
                expected_version=task.version,
            )
            return self.get_task(task_id)
        return task

    def is_cancelled(self, task_id: str) -> bool:
        return recovery.is_cancelled(self._resources, task_id)

    def delete_task(self, task_id: str) -> None:
        sessions.delete_task(self._resources, task_id)
        self._resources.checkpoint_cache = self._resources.request_cache = None

    def create_session(self, session: Session) -> Session:
        return sessions.create_session(self._resources, session)

    def list_sessions(self, workspace_ref: str | None = None) -> list[Session]:
        return sessions.list_sessions(self._resources, workspace_ref)

    def get_session(self, session_id: str) -> Session:
        return sessions.get_session(self._resources, session_id)

    def close_session(self, session_id: str, *, expected_version: int) -> Session:
        return sessions.close_session(
            self._resources, session_id, expected_version=expected_version
        )

    def append_turn(
        self,
        turn: Turn,
        *,
        expected_version: int | None = None,
        expected_task_id: str | None = None,
    ) -> Turn:
        return sessions.append_turn(
            self._resources,
            turn,
            expected_version=expected_version,
            expected_task_id=expected_task_id,
        )

    def initial_dialogue(self, task: Task) -> tuple[list[Turn], int]:
        return sessions.initial_dialogue(self._resources, task)

    def list_turns(self, session_id: str, *, after_sequence: int = 0) -> list[Turn]:
        return sessions.list_turns(self._resources, session_id, after_sequence=after_sequence)

    def start_task(
        self,
        session_id: str,
        task: Task,
        *,
        expected_version: int,
        initial_observation: str | None = None,
    ) -> Task:
        return sessions.start_task(
            self._resources,
            session_id,
            task,
            expected_version=expected_version,
            initial_observation=initial_observation,
        )

    def prepare_task_execution(self, task: Task) -> Task:
        return sessions.prepare_task_execution(self._resources, task)

    def create_task(self, task: Task) -> Task:
        return sessions.create_task(self._resources, task)

    def update_task(
        self,
        task: Task,
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> Task:
        return sessions.update_task(
            self._resources, task, expected_version=expected_version, lease_guard=lease_guard
        )

    def claim_execution(
        self,
        execution: Execution,
        *,
        expected_version: int | None = None,
        now: datetime | None = None,
        workspace_token: str | None = None,
    ) -> Execution:
        return executions.claim_execution(
            self._resources,
            execution,
            expected_version=expected_version,
            now=now,
            workspace_token=workspace_token,
        )

    def renew_execution(
        self, lease_guard: LeaseGuard, *, now: datetime, lease_expires_at: datetime
    ) -> Execution:
        return executions.renew_execution(
            self._resources, lease_guard, now=now, lease_expires_at=lease_expires_at
        )

    def release_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> None:
        return executions.release_execution(self._resources, lease_guard, now=now)

    def assert_execution(self, lease_guard: LeaseGuard, *, now: datetime) -> Execution:
        return executions.assert_execution(self._resources, lease_guard, now=now)

    def acquire_workspace_writer(
        self, lease: WorkspaceLease, *, lease_guard: LeaseGuard, now: datetime
    ) -> WorkspaceLease:
        return executions.acquire_workspace_writer(
            self._resources, lease, lease_guard=lease_guard, now=now
        )

    def renew_workspace_writer(
        self,
        lease_guard: WorkspaceLeaseGuard,
        *,
        now: datetime,
        lease_expires_at: datetime,
    ) -> WorkspaceLease:
        return executions.renew_workspace_writer(
            self._resources, lease_guard, now=now, lease_expires_at=lease_expires_at
        )

    def release_workspace_writer(self, lease_guard: WorkspaceLeaseGuard, *, now: datetime) -> None:
        return executions.release_workspace_writer(self._resources, lease_guard, now=now)

    def assert_workspace_writer(
        self, lease_guard: WorkspaceLeaseGuard, *, now: datetime
    ) -> WorkspaceLease:
        return executions.assert_workspace_writer(self._resources, lease_guard, now=now)

    def register_managed_command(
        self, identity: ManagedCommandIdentity, *, lease_guard: LeaseGuard
    ) -> ManagedCommandIdentity:
        return executions.register_managed_command(
            self._resources, identity, lease_guard=lease_guard
        )

    def finish_managed_command(self, identity: ManagedCommandIdentity) -> ManagedCommandIdentity:
        return executions.finish_managed_command(self._resources, identity)

    def list_managed_commands(
        self, execution_id: str, *, active_only: bool = False
    ) -> list[ManagedCommandIdentity]:
        return executions.list_managed_commands(
            self._resources, execution_id, active_only=active_only
        )

    def recovery_commands_for_task(
        self, task_id: str, *, now: datetime
    ) -> list[ManagedCommandIdentity]:
        return executions.recovery_commands_for_task(self._resources, task_id, now=now)

    def recovery_commands_for_workspace(
        self, workspace_id: str, *, now: datetime
    ) -> list[ManagedCommandIdentity]:
        return executions.recovery_commands_for_workspace(self._resources, workspace_id, now=now)

    def mark_command_recovery_required(
        self, identity: ManagedCommandIdentity, *, cleanup_info: str
    ) -> str:
        return executions.mark_command_recovery_required(
            self._resources, identity, cleanup_info=cleanup_info
        )

    def get_execution(self, execution_id: str) -> Execution:
        return executions.get_execution(self._resources, execution_id)

    def list_executions(self, task_id: str) -> list[Execution]:
        return executions.list_executions(self._resources, task_id)

    def prepare_effects(
        self,
        effects: Sequence[Effect],
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
    ) -> list[Effect]:
        return effect_ops.prepare_effects(
            self._resources, effects, expected_version=expected_version, lease_guard=lease_guard
        )

    def prepare_effect_batch(
        self,
        step: AgentStep,
        effects: Sequence[Effect],
        *,
        expected_version: int,
        lease_guard: LeaseGuard | None = None,
        provider_request_id: str | None = None,
    ) -> list[Effect]:
        return effect_ops.prepare_effect_batch(
            self._resources,
            step,
            effects,
            expected_version=expected_version,
            lease_guard=lease_guard,
            provider_request_id=provider_request_id,
        )

    def project_provider_request(
        self, request_id: str, *, for_replay: bool = False
    ) -> ProviderRequest:
        return provider_requests.project_provider_request(
            self._resources, request_id, for_replay=for_replay
        )

    def begin_provider_request(
        self,
        record: ProviderRequestRecord,
        *,
        lease_guard: LeaseGuard,
        request_history: RequestHistory | None = None,
        explicit_retry: bool = False,
    ) -> ProviderRequestRecord:
        return provider_requests.begin_provider_request(
            self._resources,
            record,
            lease_guard=lease_guard,
            request_history=request_history,
            explicit_retry=explicit_retry,
        )

    def begin_provider_attempt(
        self, record: ProviderAttemptRecord, *, lease_guard: LeaseGuard
    ) -> ProviderAttemptRecord:
        return provider_requests.begin_provider_attempt(
            self._resources, record, lease_guard=lease_guard
        )

    def record_provider_usage(
        self,
        attempt_id: str,
        usage: ModelUsage | None,
        *,
        lease_guard: LeaseGuard,
        diagnostics: dict[str, str] | None = None,
    ) -> ProviderAttemptRecord:
        return provider_requests.record_provider_usage(
            self._resources, attempt_id, usage, lease_guard=lease_guard, diagnostics=diagnostics
        )

    def finish_provider_attempt(
        self,
        attempt_id: str,
        outcome: ProviderAttemptOutcome,
        *,
        lease_guard: LeaseGuard,
    ) -> ProviderAttemptRecord:
        return provider_requests.finish_provider_attempt(
            self._resources, attempt_id, outcome, lease_guard=lease_guard
        )

    def commit_provider_response(
        self,
        request_id: str,
        response: ModelResponse,
        *,
        lease_guard: LeaseGuard,
    ) -> ProviderRequestRecord:
        return provider_requests.commit_provider_response(
            self._resources, request_id, response, lease_guard=lease_guard
        )

    def record_provider_failed_response(
        self, attempt_id: str, response: ModelResponse, *, lease_guard: LeaseGuard
    ) -> None:
        return provider_requests.record_provider_failed_response(
            self._resources, attempt_id, response, lease_guard=lease_guard
        )

    def get_provider_request(self, request_id: str) -> ProviderRequestRecord:
        return provider_requests.get_provider_request(self._resources, request_id)

    def list_provider_attempts(self, request_id: str) -> list[ProviderAttemptRecord]:
        return provider_requests.list_provider_attempts(self._resources, request_id)

    def invalidate_provider_request(
        self, request_id: str, *, lease_guard: LeaseGuard
    ) -> ProviderRequestRecord:
        return provider_requests.invalidate_provider_request(
            self._resources, request_id, lease_guard=lease_guard
        )

    def get_effect(self, effect_id: str) -> Effect:
        return effect_ops.get_effect(self._resources, effect_id)

    def list_effects(self, task_id: str) -> list[Effect]:
        return effect_ops.list_effects(self._resources, task_id)

    def decide_approval(
        self, approval: Approval, *, expected_version: int | None = None
    ) -> Approval:
        return approvals.decide_approval(
            self._resources, approval, expected_version=expected_version
        )

    def request_effect_approval(
        self,
        effect_id: str,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]:
        return approvals.request_effect_approval(
            self._resources,
            effect_id,
            approval,
            expected_version=expected_version,
            lease_guard=lease_guard,
        )

    def replace_effect_approval(
        self,
        effect_id: str,
        replacement: Effect,
        approval: Approval,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Approval, Task]:
        return approvals.replace_effect_approval(
            self._resources,
            effect_id,
            replacement,
            approval,
            expected_version=expected_version,
            lease_guard=lease_guard,
        )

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
    ) -> ApprovalResolution:
        return approvals.resolve_effect_approval(
            self._resources,
            approval_id,
            approved=approved,
            source=source,
            expected_version=expected_version,
            workspace_ref=workspace_ref,
            policy_version=policy_version,
            config_version=config_version,
            scope_kind=scope_kind,
            expires_at=expires_at,
            reason=reason,
        )

    def put_policy_rule(self, rule: PolicyRule) -> PolicyRule:
        return approvals.put_policy_rule(self._resources, rule)

    def list_policy_rules(
        self, workspace_ref: str, session_id: str | None = None
    ) -> list[PolicyRule]:
        return approvals.list_policy_rules(self._resources, workspace_ref, session_id)

    def get_grant(self, grant_id: str) -> ApprovalGrant:
        return approvals.get_grant(self._resources, grant_id)

    def list_grants(self, scope_id: str) -> list[ApprovalGrant]:
        return approvals.list_grants(self._resources, scope_id)

    def consume_grant(
        self,
        grant_id: str,
        descriptor: ActionDescriptor,
        *,
        expected_version: int,
        policy_version: str,
        config_version: str,
        configured_rules: tuple[PolicyRule, ...] = (),
    ) -> ApprovalGrant:
        # Commit lazy expiry before raising a binding conflict in the consuming transaction.
        return approvals.consume_grant(
            self._resources,
            grant_id,
            descriptor,
            expected_version=expected_version,
            policy_version=policy_version,
            config_version=config_version,
            configured_rules=configured_rules,
        )

    def revoke_grant(
        self, grant_id: str, *, source: str, reason: str | None = None, expected_version: int
    ) -> ApprovalGrant:
        return approvals.revoke_grant(
            self._resources,
            grant_id,
            source=source,
            reason=reason,
            expected_version=expected_version,
        )

    def get_approval(self, approval_id: str) -> Approval:
        return approvals.get_approval(self._resources, approval_id)

    def list_approvals(self, task_id: str) -> list[Approval]:
        return approvals.list_approvals(self._resources, task_id)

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
    ) -> Effect:
        # Expiry is a lifecycle event even when the following claim is rejected.
        return effect_ops.claim_effect(
            self._resources,
            effect_id,
            expected_version=expected_version,
            lease_guard=lease_guard,
            effect_fingerprint=effect_fingerprint,
            workspace_ref=workspace_ref,
            policy_version=policy_version,
            config_version=config_version,
            policy_decision=policy_decision,
            configured_rules=configured_rules,
            current_evaluation=current_evaluation,
            expected_input_sequence=expected_input_sequence,
        )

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
    ) -> Effect:
        return effect_ops.commit_effect(
            self._resources,
            effect,
            expected_version=expected_version,
            result_ref=result_ref,
            observation_ref=observation_ref,
            lease_guard=lease_guard,
            call=call,
            result=result,
            mutation=mutation,
            history_capture=history_capture,
            workspace_change=workspace_change,
        )

    def mark_effect_unknown(
        self,
        effect_id: str,
        *,
        expected_version: int,
        evidence: dict[str, object],
        lease_guard: LeaseGuard,
    ) -> tuple[Effect, Task]:
        return recovery.mark_effect_unknown(
            self._resources,
            effect_id,
            expected_version=expected_version,
            evidence=evidence,
            lease_guard=lease_guard,
        )

    def settle_unexecuted_effect(
        self,
        effect_id: str,
        *,
        status: EffectStatus,
        expected_version: int,
        call: ToolCall,
        result: ToolResult,
        lease_guard: LeaseGuard,
    ) -> Effect:
        return effect_ops.settle_unexecuted_effect(
            self._resources,
            effect_id,
            status=status,
            expected_version=expected_version,
            call=call,
            result=result,
            lease_guard=lease_guard,
        )

    def append_event(
        self, event: SessionEvent, *, expected_sequence: int | None = None
    ) -> SessionEvent:
        return sessions.append_event(self._resources, event, expected_sequence=expected_sequence)

    def get_session_event(self, event_id: str) -> SessionEvent | None:
        return sessions.get_event(self._resources, event_id)

    def tool_change_projection(
        self, task: Task, step: int, names: list[str]
    ) -> tuple[str | None, set[str], set[str]]:
        return sessions.tool_change_projection(self._resources, task, step, names)

    def pending_step_messages(self, task_id: str, step: int) -> list[SessionEvent]:
        return sessions.pending_step_messages(self._resources, task_id, step)

    def admitted_step_sources(
        self, task_id: str, step: int
    ) -> tuple[list[Turn], list[SessionEvent]]:
        return sessions.admitted_step_sources(self._resources, task_id, step)

    def list_events(self, session_id: str, *, after_sequence: int = 0) -> list[SessionEvent]:
        return sessions.list_events(self._resources, session_id, after_sequence=after_sequence)

    def request_pause(self, request: ControlRequest, *, expected_version: int) -> ControlRequest:
        return recovery.request_pause(self._resources, request, expected_version=expected_version)

    def request_cancel(self, request: ControlRequest, *, expected_version: int) -> ControlRequest:
        saved = recovery.request_cancel(self._resources, request, expected_version=expected_version)
        return self._finish_cancel_cleanup(saved)

    def _finish_cancel_cleanup(self, request: ControlRequest) -> ControlRequest:
        from patchloop.execution.ownership import ExecutionOwnershipManager
        from patchloop.persistence_contracts import LeaseConflict, RecoveryRequired

        if request.status is ControlStatus.SETTLED:
            return request
        task = self.get_task(request.task_id)
        if (
            task.session_id is None
            or task.outcome.value != "active"
            or not recovery.needs_cancel_cleanup(self._resources, task)
        ):
            return request
        manager = ExecutionOwnershipManager(self)
        try:
            ownership = manager.acquire(
                session_id=task.session_id,
                task_id=task.id,
                owner_id="cancel-cleanup",
                repository=task.repository,
            )
        except LeaseConflict:
            return self.get_control_request(request.id)
        except RecoveryRequired as exc:
            current = self.get_control_request(request.id)
            if (
                current.status in {ControlStatus.REQUESTED, ControlStatus.ACKNOWLEDGED}
                and exc.effect_id
                and exc.task_id == task.id
            ):
                return self.settle_control(
                    current.id,
                    status=ControlStatus.CLEANUP_FAILED,
                    expected_version=current.version,
                    cleanup_info=f"managed command requires cleanup: {exc.effect_id}",
                )
            return current
        try:
            return recovery.cancel_after_cleanup(self._resources, request, ownership.lease_guard)
        finally:
            manager.release(ownership)

    def request_control(self, request: ControlRequest, *, expected_version: int) -> ControlRequest:
        return recovery.request_control(self._resources, request, expected_version=expected_version)

    def settle_control(
        self,
        request_id: str,
        *,
        status: ControlStatus,
        expected_version: int,
        cleanup_info: str | None = None,
    ) -> ControlRequest:
        return recovery.settle_control(
            self._resources,
            request_id,
            status=status,
            expected_version=expected_version,
            cleanup_info=cleanup_info,
        )

    def get_pending_control(self, task_id: str) -> ControlRequest | None:
        return recovery.get_pending_control(self._resources, task_id)

    def get_control_request(self, request_id: str) -> ControlRequest:
        return recovery.get_control_request(self._resources, request_id)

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
    ) -> Task:
        task = recovery.resolve_recovery(
            self._resources,
            disposition,
            task_id=task_id,
            expected_version=expected_version,
            confirmed_call=confirmed_call,
            confirmed_result=confirmed_result,
            retry_effect=retry_effect,
            retry_approval=retry_approval,
        )
        if disposition.kind is RecoveryDispositionKind.ABANDON and task.outcome.value == "active":
            return self.cancel_task(task_id)
        return task

    def get_recovery_disposition(self, disposition_id: str) -> RecoveryDisposition:
        return recovery.get_recovery_disposition(self._resources, disposition_id)

    def get_recovery_disposition_for_effect(self, effect_id: str) -> RecoveryDisposition | None:
        return recovery.get_recovery_disposition_for_effect(self._resources, effect_id)

    def commit_checkpoint(
        self,
        checkpoint: SessionCheckpoint,
        *,
        expected_version: int,
        lease_guard: LeaseGuard,
    ) -> SessionCheckpoint:
        return checkpoints.commit_checkpoint(
            self._resources, checkpoint, expected_version=expected_version, lease_guard=lease_guard
        )

    def get_session_checkpoint(self, task_id: str) -> SessionCheckpoint:
        return checkpoints.get_session_checkpoint(self._resources, task_id)

    def commit_tool_result(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        *,
        expected_version: int | None = None,
        lease_guard: LeaseGuard | None = None,
        mutation: PreparedTaskMutation | None = None,
        history_capture: tuple[str, bool, int] | None = None,
    ) -> ToolResult:
        return effect_ops.commit_tool_result(
            self._resources,
            task_id,
            call,
            result,
            expected_version=expected_version,
            lease_guard=lease_guard,
            mutation=mutation,
            history_capture=history_capture,
        )

    def fail_state_consistency(
        self, task_id: str, message: str, *, lease_guard: LeaseGuard | None = None
    ) -> Task:
        return recovery.fail_state_consistency(
            self._resources, task_id, message, lease_guard=lease_guard
        )
