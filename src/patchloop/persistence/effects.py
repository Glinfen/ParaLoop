"""Effect preparation, claims and atomic tool result commits."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime

import patchloop.persistence.approvals as approvals
import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.history as history
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as db_rows
import patchloop.persistence.sessions as sessions
import patchloop.persistence.task_mutations as task_mutations
from patchloop.context.mutations import PreparedTaskMutation
from patchloop.domain import (
    AgentStep,
    ToolCall,
    ToolResult,
)
from patchloop.events import (
    SessionEvent,
    effect_commit_event_id,
    journal_event_id,
)
from patchloop.execution.approvals import (
    evaluate_claim_policy,
)
from patchloop.execution.models import (
    Approval,
    ApprovalStatus,
    Effect,
    EffectStatus,
)
from patchloop.execution.policy import (
    ApprovalGrant,
    PolicyEvaluation,
    PolicyRule,
)
from patchloop.persistence.project_delivery import reserve_publication
from patchloop.persistence.projects import guard_task_start
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    ApprovalConflict,
    EffectIdentityConflict,
    LeaseConflict,
    LeaseGuard,
    LeaseLost,
    ProviderRequestConflict,
    ProviderRequestStatus,
)
from patchloop.sqlite_support import (
    connect,
    connect_write,
)
from patchloop.workspace.models import ChangeRecord


def record_tool_call(
    resources: StoreResources,
    task_id: str,
    call: ToolCall,
    result: ToolResult,
    *,
    lease_guard: LeaseGuard | None = None,
) -> None:
    with connect_write(resources.path) as connection:
        guards.assert_legacy_write_guard(resources, connection, task_id, lease_guard)
        db_rows.insert_tool_result_tx(
            resources, connection, task_id, call, result, ignore_existing=True
        )


def get_tool_result(resources: StoreResources, task_id: str, call_id: str) -> ToolResult | None:
    with connect(resources.path) as connection:
        row = connection.execute(
            """
            SELECT result_json FROM tool_calls
            WHERE task_id = ? AND call_id = ?
            """,
            (task_id, call_id),
        ).fetchone()
    return None if row is None else ToolResult.model_validate_json(row["result_json"])


def count_tool_results(resources: StoreResources, task_id: str) -> int:
    with connect(resources.path) as connection:
        return int(
            connection.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE task_id=?", (task_id,)
            ).fetchone()[0]
        )


def effects_for_call(resources: StoreResources, task_id: str, call_id: str) -> list[Effect]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            "SELECT payload_json FROM effects WHERE task_id=? AND provider_call_id=? "
            "ORDER BY rowid DESC",
            (task_id, call_id),
        ).fetchall()
    return [Effect.model_validate_json(row[0]) for row in rows]


def committed_edit_for_restore(
    resources: StoreResources, task_id: str, call_id: str, path: str
) -> tuple[Effect, bool] | None:
    """Read the source receipt and check only later edits in registration order."""
    with connect(resources.path) as connection:
        row = connection.execute(
            """SELECT e.payload_json, EXISTS (
                 SELECT 1 FROM task_tool_sequences later
                 JOIN effects n ON n.task_id=later.task_id AND n.provider_call_id=later.call_id
                 JOIN tool_calls r ON r.task_id=later.task_id AND r.call_id=later.call_id
                 WHERE later.task_id=s.task_id AND later.sequence>s.sequence
                   AND n.status='succeeded' AND json_extract(r.result_json,'$.success')=1
                   AND (json_extract(n.payload_json,'$.edit_snapshot.path')=:path
                        OR EXISTS (SELECT 1 FROM json_each(n.payload_json,
                            '$.reconciliation_evidence.native_writes.files') f
                            WHERE json_extract(f.value,'$.path')=:path)
                        OR (json_extract(n.payload_json,'$.edit_snapshot') IS NULL AND EXISTS (
                          SELECT 1 FROM json_each(n.payload_json,'$.file_preconditions') p
                          WHERE json_extract(p.value,'$.path')=:path
                        )))
               ) AS superseded
               FROM task_tool_sequences s
               JOIN tool_calls c ON c.task_id=s.task_id AND c.call_id=s.call_id
               JOIN effects e ON e.task_id=s.task_id AND e.provider_call_id=s.call_id
               WHERE s.task_id=:task AND s.call_id=:call AND e.status='succeeded'
                 AND json_extract(c.result_json,'$.success')=1
               ORDER BY e.rowid DESC LIMIT 1""",
            {"task": task_id, "call": call_id, "path": path},
        ).fetchone()
    return None if row is None else (Effect.model_validate_json(row[0]), bool(row[1]))


def step_effects(resources: StoreResources, task_id: str, step_id: str) -> list[Effect]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """WITH RECURSIVE batch(id,payload_json) AS (
                 SELECT id,payload_json FROM effects WHERE task_id=? AND step_id=?
                 UNION SELECT e.id,e.payload_json FROM effects e JOIN batch b
                   ON e.task_id=? AND json_extract(e.payload_json,'$.supersedes_effect_id')=b.id
               ) SELECT payload_json FROM batch
                 ORDER BY json_extract(payload_json,'$.batch_position')""",
            (task_id, step_id, task_id),
        ).fetchall()
    return [Effect.model_validate_json(row[0]) for row in rows]


def list_tool_results(resources: StoreResources, task_id: str) -> list[ToolResult]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT result_json FROM tool_calls
            WHERE task_id = ? ORDER BY completed_at, call_id
            """,
            (task_id,),
        ).fetchall()
    return [ToolResult.model_validate_json(row["result_json"]) for row in rows]


def list_committed_tool_calls(
    resources: StoreResources, task_id: str
) -> list[tuple[ToolCall, ToolResult]]:
    """Return committed calls in registration order for recovery cursor replay."""

    with connect(resources.path) as connection:
        rows = connection.execute(
            """SELECT c.call_json, c.result_json FROM tool_calls AS c
               JOIN task_tool_sequences AS s
                 ON s.task_id = c.task_id AND s.call_id = c.call_id
               WHERE c.task_id = ? ORDER BY s.sequence""",
            (task_id,),
        ).fetchall()
    return [
        (
            ToolCall.model_validate_json(row["call_json"]),
            ToolResult.model_validate_json(row["result_json"]),
        )
        for row in rows
    ]


def prepare_effects(
    resources: StoreResources,
    effects: Sequence[Effect],
    *,
    expected_version: int,
    lease_guard: LeaseGuard | None = None,
) -> list[Effect]:
    if not effects:
        return []
    safe_effects = [codec.redacted_effect(resources, effect) for effect in effects]
    task_ids = {effect.task_id for effect in safe_effects}
    if len(task_ids) != 1:
        raise ValueError("one prepare batch must belong to one task")
    task_id = next(iter(task_ids))
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
        if task.session_id is not None:
            if lease_guard is None:
                raise LeaseLost(task_id)
            guards.assert_guard(resources, connection, lease_guard, task_id=task_id)
        prepared: list[Effect] = []
        new_effects: list[Effect] = []
        for effect in safe_effects:
            existing = db_rows.effect_by_id_or_identity(resources, connection, effect)
            if existing is not None:
                existing.assert_identity_compatible(effect)
                prepared.append(existing)
                continue
            pending = next(
                (
                    candidate
                    for candidate in new_effects
                    if candidate.id == effect.id
                    or candidate.identity_key() == effect.identity_key()
                ),
                None,
            )
            if pending is not None:
                pending.assert_identity_compatible(effect)
                prepared.append(pending)
                continue
            new_effects.append(effect)
            prepared.append(effect)
        if new_effects:
            guards.check_version(task_id, task.version, expected_version)
            for effect in new_effects:
                journal.insert_effect_tx(resources, connection, effect)
            if task.session_id is not None:
                effect_ids = [effect.id for effect in new_effects]
                journal.journal(
                    resources,
                    connection,
                    db_rows.require_session(resources, connection, task.session_id),
                    event_id=journal_event_id("effects.prepared", task.id, ",".join(effect_ids)),
                    event_type="effects.prepared",
                    task_id=task.id,
                    data={"effect_ids": effect_ids},
                )
        return prepared


def prepare_effect_batch(
    resources: StoreResources,
    step: AgentStep,
    effects: Sequence[Effect],
    *,
    expected_version: int,
    lease_guard: LeaseGuard | None = None,
    provider_request_id: str | None = None,
) -> list[Effect]:
    """Atomically persist one provider response and its ordered Effect identities."""

    if step.model_response is None:
        raise ValueError("an Effect batch requires a persisted model response")
    if step.effect_ids != [effect.id for effect in effects]:
        raise ValueError("step Effect IDs must preserve batch order")
    if any(
        effect.task_id != step.task_id
        or effect.step_id != step.id
        or effect.batch_position != position
        for position, effect in enumerate(effects)
    ):
        raise ValueError("Effect batch does not match its Step")
    safe_step = codec.redacted_model(resources, step, AgentStep)
    safe_effects = [codec.redacted_effect(resources, effect) for effect in effects]
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, step.task_id)
        guards.assert_legacy_write_guard(resources, connection, step.task_id, lease_guard)
        guards.check_version(task.id, task.version, expected_version)
        provider_request = None
        if provider_request_id is not None:
            if lease_guard is None or lease_guard.task_id != step.task_id:
                raise LeaseLost(step.task_id)
            guards.assert_guard(resources, connection, lease_guard)
            provider_request = db_rows.provider_request_row(
                resources, connection, provider_request_id
            )
            if provider_request is None:
                raise KeyError(f"provider request not found: {provider_request_id}")
            if provider_request.task_id != step.task_id:
                raise ProviderRequestConflict(
                    provider_request_id, "provider request belongs to another task"
                )
            if provider_request.status not in {
                ProviderRequestStatus.RESPONSE_READY,
                ProviderRequestStatus.COMPLETED,
            }:
                raise ProviderRequestConflict(
                    provider_request_id, "provider response is not complete"
                )
            if provider_request.response is None or codec.canonical_payload(
                provider_request.response.model_dump(mode="json")
            ) != codec.canonical_payload(safe_step.model_response):
                raise ProviderRequestConflict(
                    provider_request_id, "Step response differs from provider response"
                )
        existing_step_row = connection.execute(
            "SELECT payload_json FROM agent_steps WHERE task_id = ? AND step_index = ?",
            (step.task_id, step.index),
        ).fetchone()
        if existing_step_row is not None:
            existing_step = AgentStep.model_validate_json(existing_step_row["payload_json"])
            if (
                existing_step.id != safe_step.id
                or (
                    existing_step.model_response is not None
                    and existing_step.model_response != safe_step.model_response
                )
                or (existing_step.effect_ids and existing_step.effect_ids != safe_step.effect_ids)
            ):
                from patchloop.persistence_contracts import EffectIdentityConflict

                raise EffectIdentityConflict(
                    safe_step.id, (safe_step.task_id, safe_step.id, safe_step.index)
                )
        prepared: list[Effect] = []
        new_effects: list[Effect] = []
        for effect in safe_effects:
            existing = db_rows.effect_by_id_or_identity(resources, connection, effect)
            if existing is not None:
                existing.assert_identity_compatible(effect)
                prepared.append(existing)
            else:
                new_effects.append(effect)
                prepared.append(effect)
        connection.execute(
            """
            INSERT INTO agent_steps (task_id, step_index, payload_json)
            VALUES (?, ?, ?)
            ON CONFLICT(task_id, step_index) DO UPDATE SET
                payload_json = excluded.payload_json
            """,
            (safe_step.task_id, safe_step.index, codec.redacted_json(resources, safe_step)),
        )
        if provider_request is not None and provider_request.purpose.value == "agent_step":
            assert provider_request.response is not None
            journal.append_once_tx(
                resources,
                connection,
                task,
                "assistant/message",
                provider_request.request_id,
                {
                    "request_id": provider_request.request_id,
                    "step": safe_step.index,
                    "call_ids": [call.id for call in provider_request.response.tool_calls],
                },
            )
        for effect in new_effects:
            journal.insert_effect_tx(resources, connection, effect)
        if new_effects and task.session_id is not None:
            effect_ids = [effect.id for effect in new_effects]
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("effects.prepared", task.id, ",".join(effect_ids)),
                event_type="effects.prepared",
                task_id=task.id,
                data={"effect_ids": effect_ids, "step_id": safe_step.id},
            )
        if (
            provider_request is not None
            and provider_request.status is ProviderRequestStatus.RESPONSE_READY
        ):
            assert provider_request_id is not None
            completed = provider_request.model_copy(
                update={
                    "status": ProviderRequestStatus.COMPLETED,
                    "updated_at": datetime.now(UTC),
                }
            )
            db_rows.write_provider_request(resources, connection, completed)
            if task.session_id is not None:
                journal.journal(
                    resources,
                    connection,
                    db_rows.require_session(resources, connection, task.session_id),
                    event_id=journal_event_id(
                        "provider.request.completed",
                        provider_request_id,
                        completed.updated_at.isoformat(),
                    ),
                    event_type="provider.request.completed",
                    task_id=task.id,
                    data={"request_id": provider_request_id},
                )
        return prepared


def get_effect(resources: StoreResources, effect_id: str) -> Effect:
    with connect(resources.path) as connection:
        effect = db_rows.effect_row(connection, effect_id)
    if effect is None:
        raise KeyError(f"effect not found: {effect_id}")
    return effect


def list_effects(resources: StoreResources, task_id: str) -> list[Effect]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT payload_json FROM effects
            WHERE task_id = ? ORDER BY step_id, batch_position
            """,
            (task_id,),
        ).fetchall()
    return [Effect.model_validate_json(row["payload_json"]) for row in rows]


def claim_effect(
    resources: StoreResources,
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
    observed = get_effect(resources, effect_id)
    if lease_guard.task_id != observed.task_id:
        raise LeaseLost(observed.task_id)
    if observed.approval_id is not None:
        approvals.get_approval(resources, observed.approval_id)
    approvals.list_grants(resources, sessions.get_task(resources, observed.task_id).repository)
    with connect_write(resources.path) as connection:
        current = db_rows.require_effect(resources, connection, effect_id)
        guards.assert_guard(resources, connection, lease_guard, task_id=current.task_id)
        guards.check_version(effect_id, current.version, expected_version)
        if current.status is not EffectStatus.PREPARED:
            raise LeaseConflict(effect_id)
        task = db_rows.require_task(resources, connection, current.task_id)
        if task.session_id and task.session_id.startswith(
            ("project-worker-", "project-check-", "project-candidate-")
        ):
            # Cancellation can be committed before the separate Session control request arrives.
            guard_task_start(connection, task.session_id, task.id, existing_effect=True)
        guards.check_control_and_input(connection, task, expected_input_sequence)
        if task.outcome.value != "active":
            raise LeaseLost(task.id)
        actual_workspace = task.repository
        if task.execution.tool_contract_version != current.tool_contract_version:
            raise LeaseConflict(effect_id)
        actual_config = (
            config_version
            if task.session_id is None
            else db_rows.require_session(resources, connection, task.session_id).config_version
        ) or "1"
        if effect_fingerprint is not None and current.content_fingerprint() != effect_fingerprint:
            raise EffectIdentityConflict(current.id, current.identity_key())
        if workspace_ref is not None and workspace_ref != actual_workspace:
            raise LeaseConflict(effect_id)
        if config_version is not None and config_version != actual_config:
            raise LeaseConflict(effect_id)
        persisted_decision = str(current.policy_result.get("decision", "allow"))
        if (
            current.preparation_error is not None
            or current.preparation_failure is not None
            or persisted_decision == "deny"
        ):
            raise ValueError(f"Effect is not executable: {effect_id}")
        if policy_decision is not None and policy_decision != persisted_decision:
            raise ValueError(f"Effect policy changed before execution: {effect_id}")
        rules = approvals.effective_rules(connection, actual_workspace, task.session_id)
        grants = tuple(
            ApprovalGrant.model_validate_json(row[0])
            for row in connection.execute(
                "SELECT payload_json FROM approval_grants WHERE workspace_ref = ?",
                (actual_workspace,),
            ).fetchall()
        )
        policy_effect = current
        if current.action_descriptor is None and current_evaluation is not None:
            policy_effect = current.model_copy(
                update={"action_descriptor": current_evaluation.descriptor}
            )
        claim_evaluation = evaluate_claim_policy(
            policy_effect,
            task,
            rules=(*configured_rules, *rules),
            grants=grants if current.action_descriptor is not None else (),
            policy_version=policy_version or "",
            config_version=config_version or actual_config,
        )
        matched_grant = next(
            (
                grant
                for grant in grants
                if claim_evaluation is not None and grant.id == claim_evaluation.matched_grant_id
            ),
            None,
        )
        consumed_grant = None
        consumed_approval = None
        if current.approval_id is not None:
            row = connection.execute(
                "SELECT payload_json FROM approvals WHERE id = ?",
                (current.approval_id,),
            ).fetchone()
            if row is None:
                raise ApprovalConflict(current.approval_id, "missing", "consumed")
            approval = Approval.model_validate_json(row["payload_json"])
            if approval.grant_id is not None:
                bound_grant = next(
                    (grant for grant in grants if grant.id == approval.grant_id), None
                )
                if (
                    bound_grant is None
                    or current.action_descriptor is None
                    or not bound_grant.matches(
                        current.action_descriptor,
                        policy_version or approval.policy_version,
                        config_version or actual_config,
                    )
                ):
                    raise ApprovalConflict(approval.id, "grant_invalid", "consumed")
                matched_grant = bound_grant
            consumed_approval = approval.consume(
                current,
                workspace_ref=workspace_ref or actual_workspace,
                policy_version=policy_version or approval.policy_version,
                config_version=config_version or actual_config,
            )
        elif persisted_decision == "require_approval" and matched_grant is None:
            raise ApprovalConflict(effect_id, "missing", "consumed")
        if matched_grant is not None and current.action_descriptor is not None:
            consumed_grant = matched_grant.consume(
                current.action_descriptor,
                policy_version=policy_version or "",
                config_version=config_version or actual_config,
            )
        claimed = current.model_copy(
            update={
                "status": EffectStatus.EXECUTING,
                "action_descriptor": policy_effect.action_descriptor,
                "policy_evaluation": current.policy_evaluation or current_evaluation,
                "approval_id": None,
                "approval_consumed": consumed_approval is not None or consumed_grant is not None,
                "consumed_grant_id": None if consumed_grant is None else consumed_grant.id,
                "version": current.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        if current.tool_name == "workspace.publish_project":
            if consumed_approval is None:
                raise ApprovalConflict(effect_id, "missing", "consumed")
            reserve_publication(connection, current)
        db_rows.write_effect_row(resources, connection, claimed)
        if consumed_grant is not None:
            db_rows.write_grant(connection, consumed_grant)
            journal.journal_grant(resources, connection, consumed_grant, "approval.grant_consumed")
        if consumed_approval is not None:
            db_rows.write_approval_row(resources, connection, consumed_approval)
            journal.journal_approval(resources, connection, consumed_approval, "approval.consumed")
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("effect.claimed", claimed.id, claimed.version),
                event_type="effect.claimed",
                task_id=task.id,
                trace_id=claimed.provider_call_id,
                data={"effect_id": claimed.id},
            )
        if claim_evaluation is not None:
            journal.journal_policy(
                resources, connection, claimed, claim_evaluation.model_dump(mode="json"), "claimed"
            )
        return claimed


def _confirmed_receipt(resources: StoreResources, effect: Effect) -> Effect:
    if effect.reconciliation_evidence.get("native_writes"):
        from patchloop.persistence.native_writes import clear_installed

        clear_installed(resources.path, effect)
    return effect


def commit_effect(
    resources: StoreResources,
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
    """Atomically persist an Effect result, replay cursor, and journal event."""

    safe = codec.redacted_model(resources, effect, Effect)
    with connect_write(resources.path) as connection:
        current = db_rows.require_effect(resources, connection, safe.id)
        guards.assert_guard(resources, connection, lease_guard, task_id=current.task_id)
        current.assert_identity_compatible(safe)
        if safe.status not in {
            EffectStatus.SUCCEEDED,
            EffectStatus.FAILED,
            EffectStatus.UNKNOWN,
        }:
            raise ValueError(f"effect commit requires a terminal status: {safe.id}")
        if (call is None) is not (result is None):
            raise ValueError("Effect commit requires both call and result")
        safe_call = (
            None if call is None else history.redacted_tool_call(resources, safe.task_id, call)
        )
        if result is not None:
            history.ensure_diagnostic_ref(safe.task_id, result)
        safe_result = (
            None if result is None else codec.redacted_model(resources, result, ToolResult)
        )
        if safe_call is not None and safe_result is not None:
            if safe_call.id != current.provider_call_id or safe_result.call_id != safe_call.id:
                raise ValueError("tool observation does not belong to the Effect")
            existing = connection.execute(
                """
                SELECT call_json, result_json FROM tool_calls
                WHERE task_id = ? AND call_id = ?
                """,
                (safe.task_id, safe_call.id),
            ).fetchone()
            if existing is not None and (
                ToolCall.model_validate_json(existing["call_json"]) != safe_call
                or ToolResult.model_validate_json(existing["result_json"]) != safe_result
            ):
                raise ValueError(
                    f"tool call already committed with different content: {safe_call.id}"
                )
            if (
                existing is not None
                and current.status is safe.status
                and (
                    current.result_ref == result_ref
                    and current.observation_ref == observation_ref
                    and current.edit_snapshot == safe.edit_snapshot
                )
            ):
                return _confirmed_receipt(resources, current)
        guards.check_version(safe.id, current.version, expected_version)
        missing_read = (
            current.status is EffectStatus.UNKNOWN
            and current.is_builtin_file_read
            and safe.reconciliation_evidence.get("source") == "read_output_unavailable"
            and safe.status is EffectStatus.FAILED
        )
        if current.status is not EffectStatus.EXECUTING and not missing_read:
            raise ValueError(f"effect is not executing: {safe.id}")
        committed = safe.model_copy(
            update={
                "result_ref": result_ref,
                "observation_ref": observation_ref,
                "version": current.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        db_rows.write_effect_row(resources, connection, committed)
        if safe_call is not None and safe_result is not None:
            task = db_rows.require_task(resources, connection, safe.task_id)
            if safe.status is EffectStatus.SUCCEEDED and safe_result.success and safe.edit_snapshot:
                from patchloop.persistence.edit_sizes import record

                snap = safe.edit_snapshot
                if snap.existed and snap.original_content is not None:
                    reviews = (
                        current.action_descriptor.large_deletions
                        if current.action_descriptor
                        else ()
                    )
                    approved = None
                    if reviews:
                        (review,) = reviews
                        if not (
                            current.consumed_exact_approval
                            and review.path == snap.path
                            and review.before_hash == snap.original_sha256
                            and review.after_hash == snap.target_sha256
                        ):
                            raise ValueError(
                                "edit snapshot differs from its exact large-deletion approval"
                            )
                        approved = review.after_lines
                    first = snap.first_edit_lines
                    if first is None:
                        first = len(snap.original_content.splitlines())
                    record(connection, task.id, snap.path, first, approved)
            if (
                safe.tool_name in {"run_command", "accept_command_changes"}
                and safe.status is EffectStatus.SUCCEEDED
                and safe_result.success
            ):
                from patchloop.persistence.native_writes import install_selected

                evidence = install_selected(
                    resources,
                    connection,
                    lease_guard,
                    task,
                    current,
                    safe_call,
                    safe_result,
                    result_ref,
                    observation_ref,
                    history_capture,
                )
                if evidence is not None:
                    committed.reconciliation_evidence = {
                        **committed.reconciliation_evidence,
                        "native_writes": evidence,
                    }
                    db_rows.write_effect_row(resources, connection, committed)
            if task.execution.append_only_optimization == "layered_v1":
                task_mutations.apply_task_mutation_tx(
                    resources, connection, task, safe_call, mutation
                )
            db_rows.insert_tool_result_tx(
                resources, connection, safe.task_id, safe_call, safe_result, ignore_existing=True
            )
            if workspace_change is not None:
                from patchloop.workspace.store import save_change_tx

                change = workspace_change
                workspace = connection.execute(
                    "SELECT session_id FROM workspaces WHERE id=?", (change.workspace_id,)
                ).fetchone()
                if (
                    not safe_result.success
                    or safe.status is not EffectStatus.SUCCEEDED
                    or not change.effect_ids
                    or change.effect_ids[-1] != safe.id
                    or safe.edit_snapshot is None
                    or safe.edit_snapshot.path != change.path
                    or workspace is None
                    or workspace[0] != task.session_id
                ):
                    raise ValueError("workspace change requires its successful effect receipt")
                save_change_tx(connection, change)
            task = db_rows.require_task(resources, connection, safe.task_id)
            if (
                task.execution.append_only_optimization == "layered_v1"
                or task.execution.tool_contract_version == "recovery_v1"
            ):
                display_ref = history.append_tool_display_tx(
                    resources, connection, safe.task_id, safe_call, safe_result, history_capture
                )
                history.append_history_tx(
                    resources,
                    connection,
                    safe.task_id,
                    source_key=f"tool-result:{safe_call.id}",
                    kind="tool_result",
                    content=history.tool_history_content(
                        resources, safe_result, history_capture, display_ref
                    ),
                    capture_incomplete=(False if history_capture is None else history_capture[1]),
                    missing_bytes=0 if history_capture is None else history_capture[2],
                    call_id=safe_call.id,
                )
                if result is not None:
                    history.append_tool_diagnostic_tx(
                        resources,
                        connection,
                        safe.task_id,
                        safe_call,
                        safe_result,
                        stack=result._captured_stack,
                        available_tools=result._available_tools,
                    )
        task = db_rows.require_task(resources, connection, committed.task_id)
        if task.session_id is None:
            raise ValueError("effect task is not bound to a session")
        session = db_rows.require_session(resources, connection, task.session_id)
        sequence = session.event_sequence + 1
        event = SessionEvent(
            id=effect_commit_event_id(committed.id, committed.version),
            session_id=session.id,
            task_id=task.id,
            trace_id=committed.provider_call_id,
            sequence=sequence,
            type="effect.committed",
            data={
                "effect_id": committed.id,
                "status": committed.status.value,
                "result_ref": result_ref,
                "observation_ref": observation_ref,
            },
        )
        journal.insert_event_row(resources, connection, event)
        advanced_session = session.model_copy(
            update={"event_sequence": sequence, "updated_at": datetime.now(UTC)}
        )
        db_rows.write_session_row(resources, connection, advanced_session)
        journal.advance_checkpoint_event_cursor(
            resources,
            connection,
            task.id,
            sequence,
            completed_effect_id=committed.id,
        )
    return _confirmed_receipt(resources, committed)


def settle_unexecuted_effect(
    resources: StoreResources,
    effect_id: str,
    *,
    status: EffectStatus,
    expected_version: int,
    call: ToolCall,
    result: ToolResult,
    lease_guard: LeaseGuard,
) -> Effect:
    """Atomically pair a denied or cancelled Effect with its observation."""

    if status not in {EffectStatus.DENIED, EffectStatus.CANCELLED}:
        raise ValueError("unexecuted Effect must be denied or cancelled")
    safe_call = history.redacted_tool_call(
        resources, get_effect(resources, effect_id).task_id, call
    )
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        current = db_rows.require_effect(resources, connection, effect_id)
        history.ensure_diagnostic_ref(current.task_id, result)
        safe_result = codec.redacted_model(resources, result, ToolResult)
        if current.task_id != execution.task_id:
            raise LeaseLost(current.task_id)
        return settle_unexecuted_tx(
            resources,
            connection,
            current,
            safe_call,
            safe_result,
            status=status,
            expected_version=expected_version,
            result=result,
        )


def settle_unexecuted_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    current: Effect,
    safe_call: ToolCall,
    safe_result: ToolResult,
    *,
    status: EffectStatus,
    expected_version: int,
    result: ToolResult,
) -> Effect:
    effect_id = current.id
    guards.check_version(effect_id, current.version, expected_version)
    if current.status not in {
        EffectStatus.PREPARED,
        EffectStatus.WAITING_FOR_APPROVAL,
        status,
    }:
        raise ValueError(f"Effect cannot be settled from {current.status}")
    if safe_call.id != current.provider_call_id or safe_result.call_id != safe_call.id:
        raise ValueError("tool observation does not belong to the Effect")
    existing = connection.execute(
        """
        SELECT call_json, result_json FROM tool_calls
        WHERE task_id = ? AND call_id = ?
        """,
        (current.task_id, safe_call.id),
    ).fetchone()
    if existing is not None:
        if (
            ToolCall.model_validate_json(existing["call_json"]) != safe_call
            or ToolResult.model_validate_json(existing["result_json"]) != safe_result
            or current.status is not status
        ):
            raise ValueError(f"tool call already committed with different content: {safe_call.id}")
        return current
    reference = f"tool-result:{current.task_id}:{safe_call.id}"
    settled = current.model_copy(
        update={
            "status": status,
            "reconciliation_evidence": {"source": "not_executed"}
            if status is EffectStatus.CANCELLED
            else current.reconciliation_evidence,
            "result_ref": reference,
            "observation_ref": reference,
            "version": current.version + 1,
            "updated_at": datetime.now(UTC),
        }
    )
    settled = codec.redacted_model(resources, settled, Effect)
    db_rows.write_effect_row(resources, connection, settled)
    if current.approval_id is not None:
        row = connection.execute(
            "SELECT payload_json FROM approvals WHERE id = ?",
            (current.approval_id,),
        ).fetchone()
        if row is not None:
            approval = Approval.model_validate_json(row["payload_json"])
            if approval.status in {ApprovalStatus.PENDING, ApprovalStatus.APPROVED}:
                db_rows.write_approval_row(
                    resources,
                    connection,
                    approval.model_copy(
                        update={
                            "status": ApprovalStatus.EXPIRED,
                            "decision_source": "effect_settled",
                            "decided_at": datetime.now(UTC),
                            "version": approval.version + 1,
                        }
                    ),
                )
    db_rows.insert_tool_result_tx(resources, connection, current.task_id, safe_call, safe_result)
    task = db_rows.require_task(resources, connection, current.task_id)
    if (
        task.execution.append_only_optimization == "layered_v1"
        or task.execution.tool_contract_version == "recovery_v1"
    ):
        history.append_history_tx(
            resources,
            connection,
            current.task_id,
            source_key=f"tool-result:{safe_call.id}",
            kind="tool_result",
            content=codec.redacted_json(resources, safe_result),
            call_id=safe_call.id,
        )
        history.append_tool_diagnostic_tx(
            resources,
            connection,
            current.task_id,
            safe_call,
            safe_result,
            stack=result._captured_stack,
            available_tools=result._available_tools,
        )
    if task.session_id is not None:
        event, _ = journal.journal(
            resources,
            connection,
            db_rows.require_session(resources, connection, task.session_id),
            event_id=journal_event_id("effect.settled", settled.id, settled.version),
            event_type="effect.settled",
            task_id=task.id,
            trace_id=settled.provider_call_id,
            data={"effect_id": settled.id, "status": settled.status.value},
        )
        journal.advance_checkpoint_event_cursor(
            resources,
            connection,
            task.id,
            event.sequence,
            completed_effect_id=settled.id,
        )
    return settled


def commit_tool_result(
    resources: StoreResources,
    task_id: str,
    call: ToolCall,
    result: ToolResult,
    *,
    expected_version: int | None = None,
    lease_guard: LeaseGuard | None = None,
    mutation: PreparedTaskMutation | None = None,
    history_capture: tuple[str, bool, int] | None = None,
) -> ToolResult:
    """Persist a replayable legacy tool observation with conflict checks."""

    history.ensure_diagnostic_ref(task_id, result)
    safe_call = history.redacted_tool_call(resources, task_id, call)
    safe_result = codec.redacted_model(resources, result, ToolResult)
    if safe_result.call_id != safe_call.id:
        raise ValueError("tool result does not belong to the call")
    with connect_write(resources.path) as connection:
        task = db_rows.require_task(resources, connection, task_id)
        if task.session_id is not None:
            if lease_guard is None:
                raise LeaseLost(task_id)
            guards.assert_guard(resources, connection, lease_guard, task_id=task_id)
        row = connection.execute(
            """
            SELECT call_json, result_json FROM tool_calls
            WHERE task_id = ? AND call_id = ?
            """,
            (task_id, safe_call.id),
        ).fetchone()
        if row is not None:
            persisted_call = ToolCall.model_validate_json(row["call_json"])
            persisted_result = ToolResult.model_validate_json(row["result_json"])
            if persisted_call != safe_call or persisted_result != safe_result:
                raise ValueError(
                    f"tool call already committed with different content: {safe_call.id}"
                )
            return persisted_result
        guards.check_version(task_id, task.version, expected_version)
        if task.execution.append_only_optimization == "layered_v1":
            task_mutations.apply_task_mutation_tx(resources, connection, task, safe_call, mutation)
        db_rows.insert_tool_result_tx(resources, connection, task_id, safe_call, safe_result)
        if (
            task.execution.append_only_optimization == "layered_v1"
            or task.execution.tool_contract_version == "recovery_v1"
        ):
            display_ref = history.append_tool_display_tx(
                resources, connection, task_id, safe_call, safe_result, history_capture
            )
            history.append_history_tx(
                resources,
                connection,
                task_id,
                source_key=f"tool-result:{safe_call.id}",
                kind="tool_result",
                content=history.tool_history_content(
                    resources, safe_result, history_capture, display_ref
                ),
                capture_incomplete=(False if history_capture is None else history_capture[1]),
                missing_bytes=0 if history_capture is None else history_capture[2],
                call_id=safe_call.id,
            )
            history.append_tool_diagnostic_tx(
                resources,
                connection,
                task_id,
                safe_call,
                safe_result,
                stack=result._captured_stack,
                available_tools=result._available_tools,
            )
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("tool_result.committed", safe_call.id, task_id),
                event_type="tool_result.committed",
                task_id=task_id,
                trace_id=safe_call.id,
                data={
                    "call_id": safe_call.id,
                    "tool_name": safe_call.name,
                    "success": safe_result.success,
                },
            )
        return safe_result
