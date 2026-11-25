"""Approval decisions, policy rules and grant persistence."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as db_rows
from patchloop.domain import (
    Task,
    TaskRuntimeCondition,
)
from patchloop.execution.approvals import (
    ApprovalResolution,
    scope_approval,
    supersede_approval,
    validate_grant_consumption,
)
from patchloop.execution.models import (
    Approval,
    ApprovalStatus,
    Effect,
    EffectStatus,
    ExecutionStatus,
)
from patchloop.execution.policy import (
    ActionDescriptor,
    ApprovalGrant,
    ApprovalScopeKind,
    PolicyRule,
)
from patchloop.persistence.projects import project_for_session
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    ApprovalConflict,
    EffectIdentityConflict,
    LeaseGuard,
    LeaseLost,
    StaleVersion,
)
from patchloop.security import SecretRedactor
from patchloop.sqlite_support import (
    connect,
    connect_write,
)


def decide_approval(
    resources: StoreResources, approval: Approval, *, expected_version: int | None = None
) -> Approval:
    safe = codec.redacted_model(resources, approval, Approval)
    with connect_write(resources.path) as connection:
        db_rows.require_effect(resources, connection, safe.effect_id)
        row = connection.execute(
            "SELECT payload_json FROM approvals WHERE effect_id = ?", (safe.effect_id,)
        ).fetchone()
        if row is None:
            db_rows.insert_approval_row(resources, connection, safe)
            journal.journal_approval(resources, connection, safe, "approval.requested")
            return safe
        existing = Approval.model_validate_json(row["payload_json"])
        if existing.id != safe.id:
            raise ApprovalConflict(safe.id, existing.status.value, safe.status.value)
        if existing == safe:
            return existing
        guards.check_version(safe.id, existing.version, expected_version)
        if existing.status is not ApprovalStatus.PENDING or safe.status not in {
            ApprovalStatus.APPROVED,
            ApprovalStatus.DENIED,
            ApprovalStatus.EXPIRED,
        }:
            raise ApprovalConflict(safe.id, existing.status.value, safe.status.value)
        if safe.version != existing.version + 1:
            raise StaleVersion(safe.id, existing.version + 1, safe.version)
        connection.execute(
            """
            UPDATE approvals SET
                status = ?, decision_source = ?, decided_at = ?,
                version = ?, payload_json = ?
            WHERE id = ?
            """,
            (
                safe.status.value,
                safe.decision_source,
                None if safe.decided_at is None else safe.decided_at.isoformat(),
                safe.version,
                codec.redacted_json(resources, safe),
                safe.id,
            ),
        )
        journal.journal_approval(resources, connection, safe, "approval.decided")
        return safe


def request_effect_approval(
    resources: StoreResources,
    effect_id: str,
    approval: Approval,
    *,
    expected_version: int,
    lease_guard: LeaseGuard,
) -> tuple[Effect, Approval, Task]:
    """Atomically persist an approval request and yield Runtime ownership state."""

    safe_approval = codec.redacted_model(resources, approval, Approval)
    with connect_write(resources.path) as connection:
        return request_effect_approval_transaction(
            resources,
            connection,
            effect_id,
            safe_approval,
            expected_version=expected_version,
            lease_guard=lease_guard,
        )


def replace_effect_approval(
    resources: StoreResources,
    effect_id: str,
    replacement: Effect,
    approval: Approval,
    *,
    expected_version: int,
    lease_guard: LeaseGuard,
) -> tuple[Effect, Approval, Task]:
    from patchloop.execution.approvals import validate_replacement

    safe = codec.redacted_effect(resources, replacement)
    safe_approval = codec.redacted_model(resources, approval, Approval)
    with connect_write(resources.path) as connection:
        original = db_rows.require_effect(resources, connection, effect_id)
        guards.assert_guard(resources, connection, lease_guard, task_id=original.task_id)
        guards.check_version(original.id, original.version, expected_version)
        validate_replacement(original, safe, safe_approval)
        if db_rows.effect_by_id_or_identity(resources, connection, safe) is not None:
            raise EffectIdentityConflict(safe.id, safe.identity_key())
        journal.insert_effect_tx(resources, connection, safe)
        return request_effect_approval_transaction(
            resources,
            connection,
            safe.id,
            safe_approval,
            expected_version=safe.version,
            lease_guard=lease_guard,
        )


def request_effect_approval_transaction(
    resources: StoreResources,
    connection: sqlite3.Connection,
    effect_id: str,
    safe_approval: Approval,
    *,
    expected_version: int,
    lease_guard: LeaseGuard,
) -> tuple[Effect, Approval, Task]:
    execution = guards.assert_guard(resources, connection, lease_guard)
    current = db_rows.require_effect(resources, connection, effect_id)
    if current.task_id != execution.task_id:
        raise LeaseLost(current.task_id)
    guards.check_version(effect_id, current.version, expected_version)
    if safe_approval.effect_id != effect_id:
        raise ValueError("approval does not belong to the Effect")
    if current.status is EffectStatus.WAITING_FOR_APPROVAL:
        row = connection.execute(
            "SELECT payload_json FROM approvals WHERE id = ?",
            (current.approval_id,),
        ).fetchone()
        existing = None if row is None else Approval.model_validate_json(row["payload_json"])
        if existing is not None and existing.same_request(safe_approval):
            task = db_rows.require_task(resources, connection, current.task_id)
            now = datetime.now(UTC)
            waiting_execution = execution.model_copy(
                update={
                    "status": ExecutionStatus.WAITING_FOR_APPROVAL,
                    "version": execution.version + 1,
                    "updated_at": now,
                }
            )
            waiting_task = task.model_copy(
                update={
                    "runtime_condition": TaskRuntimeCondition.WAITING_FOR_APPROVAL,
                    "version": task.version + 1,
                    "updated_at": now,
                }
            )
            db_rows.write_execution_row(resources, connection, waiting_execution)
            db_rows.write_task_row(resources, connection, waiting_task)
            return current, existing, waiting_task
        raise ApprovalConflict(safe_approval.id, "pending", "pending")
    if current.status is not EffectStatus.PREPARED:
        raise ValueError(f"Effect cannot request approval from {current.status}")
    if safe_approval.status is not ApprovalStatus.PENDING:
        raise ValueError("new approval request must be pending")
    if connection.execute(
        "SELECT 1 FROM approvals WHERE id = ? OR effect_id = ?",
        (safe_approval.id, effect_id),
    ).fetchone():
        raise ApprovalConflict(safe_approval.id, "pending", "pending")
    task = db_rows.require_task(resources, connection, current.task_id)
    if task.runtime_condition is not TaskRuntimeCondition.RUNNING:
        raise ValueError("approval can only pause a running Task")
    if safe_approval.supersedes_approval_id is not None:
        row = connection.execute(
            "SELECT payload_json FROM approvals WHERE id = ?",
            (safe_approval.supersedes_approval_id,),
        ).fetchone()
        if row is None:
            raise KeyError("superseded approval is missing")
        previous = Approval.model_validate_json(row[0])
        original = db_rows.require_effect(resources, connection, previous.effect_id)
        expired, cancelled = supersede_approval(previous, original, current)
        db_rows.write_approval_row(resources, connection, expired)
        db_rows.write_effect_row(resources, connection, cancelled)
        if previous.grant_id is not None:
            grant = db_rows.require_grant(resources, connection, previous.grant_id)
            if grant.status == "active":
                revoked = grant.model_copy(
                    update={
                        "status": "revoked",
                        "version": grant.version + 1,
                        "revoked_at": datetime.now(UTC),
                        "revoked_by": "superseded",
                    }
                )
                db_rows.write_grant(connection, revoked)
                journal.journal_grant(resources, connection, revoked, "approval.grant_revoked")
    now = datetime.now(UTC)
    waiting_effect = current.model_copy(
        update={
            "status": EffectStatus.WAITING_FOR_APPROVAL,
            "approval_id": safe_approval.id,
            "version": current.version + 1,
            "updated_at": now,
        }
    )
    waiting_execution = execution.model_copy(
        update={
            "status": ExecutionStatus.WAITING_FOR_APPROVAL,
            "version": execution.version + 1,
            "updated_at": now,
        }
    )
    waiting_task = task.model_copy(
        update={
            "runtime_condition": TaskRuntimeCondition.WAITING_FOR_APPROVAL,
            "version": task.version + 1,
            "updated_at": now,
        }
    )
    db_rows.write_effect_row(resources, connection, waiting_effect)
    db_rows.insert_approval_row(resources, connection, safe_approval)
    db_rows.write_execution_row(resources, connection, waiting_execution)
    db_rows.write_task_row(resources, connection, waiting_task)
    journal.journal_approval(resources, connection, safe_approval, "approval.requested")
    if safe_approval.supersedes_approval_id is not None:
        journal.journal_approval(resources, connection, safe_approval, "approval.superseded")
    return waiting_effect, safe_approval, waiting_task


def resolve_effect_approval(
    resources: StoreResources,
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
    """Decide one request after atomically rechecking its exact binding."""

    get_approval(resources, approval_id)
    with connect_write(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"approval not found: {approval_id}")
        current = Approval.model_validate_json(row["payload_json"])
        effect = db_rows.require_effect(resources, connection, current.effect_id)
        task = db_rows.require_task(resources, connection, effect.task_id)
        target = ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED
        if current.status is not ApprovalStatus.PENDING:
            if current.scope_kind != scope_kind or current.expires_at != expires_at:
                raise ApprovalConflict(current.id, "scope_mismatch", target.value)
            if (
                approved
                and current.status is ApprovalStatus.CONSUMED
                and current.decision_source == source
            ):
                return ApprovalResolution(
                    current,
                    effect,
                    task,
                    None
                    if current.grant_id is None
                    else db_rows.require_grant(resources, connection, current.grant_id),
                )
            if current.status is target and current.decision_source == source:
                return ApprovalResolution(
                    current,
                    effect,
                    task,
                    None
                    if current.grant_id is None
                    else db_rows.require_grant(resources, connection, current.grant_id),
                )
            raise ApprovalConflict(current.id, current.status.value, target.value)
        guards.check_version(current.id, current.version, expected_version)
        actual_config = (
            config_version
            if task.session_id is None
            else db_rows.require_session(resources, connection, task.session_id).config_version
        )
        matches = (
            workspace_ref == task.repository
            and config_version == actual_config
            and current.matches_execution_conditions(
                effect,
                workspace_ref=workspace_ref,
                policy_version=policy_version,
                config_version=config_version,
            )
        )
        if not matches:
            decided = current.model_copy(
                update={
                    "status": ApprovalStatus.EXPIRED,
                    "decision_source": source,
                    "decided_at": datetime.now(UTC),
                    "version": current.version + 1,
                }
            )
            released_effect = effect.model_copy(
                update={
                    "status": EffectStatus.PREPARED,
                    "approval_id": None,
                    "version": effect.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            released_task = task
            if task.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL:
                released_task = task.model_copy(
                    update={
                        "runtime_condition": TaskRuntimeCondition.IDLE,
                        "version": task.version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
            db_rows.write_approval_row(resources, connection, decided)
            db_rows.write_effect_row(resources, connection, released_effect)
            if released_task is not task:
                db_rows.write_task_row(resources, connection, released_task)
            journal.journal_approval(resources, connection, decided, "approval.expired")
            return ApprovalResolution(decided, released_effect, released_task)
        scoped, grant = scope_approval(
            current,
            effect,
            task,
            scope_kind=scope_kind if approved else ApprovalScopeKind.ONCE,
            expires_at=expires_at,
            reason=reason,
        )
        decided = scoped.decide(approved, source)
        next_effect_status = EffectStatus.PREPARED if approved else EffectStatus.DENIED
        resolved_effect = effect.model_copy(
            update={
                "status": next_effect_status,
                "version": effect.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        resolved_task = task
        if task.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL:
            resolved_task = task.model_copy(
                update={
                    "runtime_condition": TaskRuntimeCondition.IDLE,
                    "version": task.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
        db_rows.write_approval_row(resources, connection, decided)
        db_rows.write_effect_row(resources, connection, resolved_effect)
        if resolved_task is not task:
            db_rows.write_task_row(resources, connection, resolved_task)
        journal.journal_approval(resources, connection, decided, "approval.decided")
        if grant is not None:
            db_rows.write_grant(connection, grant)
            journal.journal_grant(resources, connection, grant, "approval.grant_created")
        return ApprovalResolution(decided, resolved_effect, resolved_task, grant)


def put_policy_rule(resources: StoreResources, rule: PolicyRule) -> PolicyRule:
    with connect_write(resources.path) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO policy_rules VALUES (?, ?, ?, ?, ?)",
            (
                rule.id,
                rule.workspace_ref,
                rule.session_id,
                rule.policy_version,
                rule.model_dump_json(),
            ),
        )
    return rule


def effective_rules(
    connection: sqlite3.Connection, workspace_ref: str, session_id: str | None
) -> list[PolicyRule]:
    project = project_for_session(connection, session_id)
    origin = str(project.repository) if project else workspace_ref
    rows = connection.execute(
        "SELECT payload_json FROM policy_rules WHERE workspace_ref IN (?,?) ORDER BY id",
        (origin, workspace_ref),
    )
    return [
        PolicyRule.model_validate_json(row[0]).model_copy(update={"workspace_ref": workspace_ref})
        for row in rows
    ]


def list_policy_rules(
    resources: StoreResources, workspace_ref: str, session_id: str | None = None
) -> list[PolicyRule]:
    with connect(resources.path) as connection:
        return effective_rules(connection, workspace_ref, session_id)


def get_grant(resources: StoreResources, grant_id: str) -> ApprovalGrant:
    with connect_write(resources.path) as connection:
        return db_rows.require_grant(resources, connection, grant_id)


def list_grants(resources: StoreResources, scope_id: str) -> list[ApprovalGrant]:
    with connect_write(resources.path) as connection:
        rows = connection.execute(
            "SELECT id FROM approval_grants WHERE workspace_ref = ? OR session_id = ? ORDER BY id",
            (scope_id, scope_id),
        ).fetchall()
        return [db_rows.require_grant(resources, connection, row[0]) for row in rows]


def consume_grant(
    resources: StoreResources,
    grant_id: str,
    descriptor: ActionDescriptor,
    *,
    expected_version: int,
    policy_version: str,
    config_version: str,
    configured_rules: tuple[PolicyRule, ...] = (),
) -> ApprovalGrant:
    # Commit lazy expiry before raising a binding conflict in the consuming transaction.
    get_grant(resources, grant_id)
    with connect_write(resources.path) as connection:
        grant = db_rows.require_grant(resources, connection, grant_id)
        guards.check_version(grant.id, grant.version, expected_version)
        rules = effective_rules(connection, descriptor.workspace_ref, descriptor.session_id)
        validate_grant_consumption(
            grant,
            descriptor,
            rules=(*configured_rules, *rules),
            policy_version=policy_version,
            config_version=config_version,
        )
        consumed = grant.consume(
            descriptor, policy_version=policy_version, config_version=config_version
        )
        db_rows.write_grant(connection, consumed)
        journal.journal_grant(resources, connection, consumed, "approval.grant_consumed")
        return consumed


def revoke_grant(
    resources: StoreResources,
    grant_id: str,
    *,
    source: str,
    reason: str | None = None,
    expected_version: int,
) -> ApprovalGrant:
    get_grant(resources, grant_id)
    with connect_write(resources.path) as connection:
        grant = db_rows.require_grant(resources, connection, grant_id)
        guards.check_version(grant.id, grant.version, expected_version)
        if grant.status != "active":
            raise ApprovalConflict(grant.id, grant.status, "revoked")
        revoked = grant.model_copy(
            update={
                "status": "revoked",
                "revoked_at": datetime.now(UTC),
                "revoked_by": SecretRedactor().redact_text(source),
                "revoked_reason": None if reason is None else SecretRedactor().redact_text(reason),
                "version": grant.version + 1,
            }
        )
        db_rows.write_grant(connection, revoked)
        journal.journal_grant(resources, connection, revoked, "approval.grant_revoked")
        return revoked


def get_approval(resources: StoreResources, approval_id: str) -> Approval:
    with connect_write(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"approval not found: {approval_id}")
        approval = Approval.model_validate_json(row["payload_json"])
        expired = approval.expire()
        if expired != approval:
            db_rows.write_approval_row(resources, connection, expired)
            journal.journal_approval(resources, connection, expired, "approval.expired")
        return expired


def list_approvals(resources: StoreResources, task_id: str) -> list[Approval]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT approvals.payload_json FROM approvals
            JOIN effects ON effects.id = approvals.effect_id
            WHERE effects.task_id = ? ORDER BY approvals.created_at, approvals.id
            """,
            (task_id,),
        ).fetchall()
    return [
        get_approval(resources, Approval.model_validate_json(row["payload_json"]).id)
        for row in rows
    ]
