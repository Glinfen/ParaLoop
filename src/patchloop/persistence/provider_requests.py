"""Provider request, attempt, usage and replayable response transactions."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.history as history
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as db_rows
import patchloop.persistence.sessions as sessions
from patchloop.domain import AgentStep, StepStatus
from patchloop.events import (
    journal_event_id,
)
from patchloop.persistence.projection import SessionArchive, SessionDelta
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
    ProviderAttemptOutcome,
    ProviderAttemptRecord,
    ProviderAttemptStatus,
    ProviderRequestConflict,
    ProviderRequestRecord,
    ProviderRequestStatus,
    ProviderUsageStatus,
    RequestHistory,
)
from patchloop.providers.base import (
    ModelResponse,
    ModelUsage,
    ProviderRequest,
)
from patchloop.providers.continuation import (
    ContinuationCodec,
)
from patchloop.providers.contracts import termination_details
from patchloop.session.models import RequestBoundary
from patchloop.session.projection import freeze_request, input_digest, project_request
from patchloop.sqlite_support import (
    connect,
    connect_write,
)


def _provider_request_identity(record: ProviderRequestRecord) -> tuple[object, ...]:
    return (
        record.request_id,
        record.task_id,
        record.purpose,
        record.step_index,
        record.epoch_generation,
        record.input_revision,
        record.compression_part,
        record.binding_fingerprint,
        record.input_digest,
    )


def _record_failed_attempt(
    resources: StoreResources,
    connection: sqlite3.Connection,
    request: ProviderRequestRecord,
    attempt: ProviderAttemptRecord,
    interrupted_text: str | None = None,
) -> None:
    if request.purpose.value != "agent_step":
        return
    task = db_rows.require_task(resources, connection, request.task_id)
    data = {
        "request_id": request.request_id,
        "attempt_id": attempt.attempt_id,
        "step": request.step_index,
    }
    journal.append_once_tx(
        resources, connection, task, "assistant/attempt", attempt.attempt_id, data
    )
    if attempt.user_interrupted and interrupted_text:
        prefix = resources.redactor.redact_text(interrupted_text)
        if prefix.strip():
            journal.append_once_tx(
                resources,
                connection,
                task,
                "assistant/message",
                attempt.attempt_id,
                {
                    **data,
                    "interrupted": True,
                    "available_step": request.step_index + 1,
                    "content": prefix,
                },
            )


def _provider_usage_status(usage: ModelUsage) -> ProviderUsageStatus:
    if usage.input_tokens_reported is True or usage.output_tokens_reported is True:
        return ProviderUsageStatus.REPORTED
    return ProviderUsageStatus.UNKNOWN


def list_task_provider_attempts(
    resources: StoreResources, task_id: str
) -> list[ProviderAttemptRecord]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """SELECT a.payload_json FROM provider_attempts a
            JOIN provider_requests r ON r.id = a.provider_request_id
            WHERE r.task_id = ? ORDER BY a.started_at, a.id""",
            (task_id,),
        ).fetchall()
    return [ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows]


def project_provider_request(
    resources: StoreResources, request_id: str, *, for_replay: bool = False
) -> ProviderRequest:
    with connect(resources.path) as connection:
        return project_provider_request_tx(connection, request_id, for_replay=for_replay)


def project_provider_request_tx(
    connection: sqlite3.Connection, request_id: str, *, for_replay: bool = False
) -> ProviderRequest:
    row = connection.execute(
        "SELECT i.task_id,i.boundary,i.replayable,r.input_digest FROM session_request_inputs i "
        "JOIN provider_requests r ON r.id=i.request_id WHERE i.request_id=?",
        (request_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"no frozen Session input for request {request_id}")
    restored = project_request(SessionArchive(connection, row[0]), json.loads(row[1]))
    if restored.task_id != row[0] or restored.request_id != request_id:
        raise ProviderRequestConflict(request_id, "Session window belongs to another request")
    if for_replay and (not row[2] or input_digest(restored) != row[3]):
        raise ProviderRequestConflict(
            request_id, "frozen request cannot be replayed after redaction"
        )
    return restored


def begin_provider_request(
    resources: StoreResources,
    record: ProviderRequestRecord,
    *,
    lease_guard: LeaseGuard,
    request_history: RequestHistory | None = None,
    explicit_retry: bool = False,
) -> ProviderRequestRecord:
    if record.status is not ProviderRequestStatus.PENDING or record.response is not None:
        raise ValueError("new provider request must be pending and have no response")
    original = request_history.request if request_history else None

    def prepare_input(delta: SessionDelta) -> tuple[RequestBoundary, bool]:
        assert original is not None
        headers = original.model_dump(mode="json", exclude={"messages", "tools"})
        safe_headers = resources.continuation_codec.to_storage(headers)
        boundary = freeze_request(
            delta,
            safe_headers,
            messages=delta.sequence("messages", original.messages),
            tools=delta.sequence("tools", original.tools),
        )
        return (
            boundary,
            not delta.cache.first_redaction
            and headers == safe_headers
            and input_digest(original) == record.input_digest,
        )

    delta = SessionDelta(record.task_id, resources.continuation_codec, resources.request_cache)
    boundary = None
    replayable = False
    if original is not None:
        boundary, replayable = prepare_input(delta)
    with connect_write(resources.path) as connection:
        guards.assert_guard(resources, connection, lease_guard)
        if lease_guard.task_id != record.task_id:
            raise LeaseLost(record.task_id)
        task = db_rows.require_task(resources, connection, record.task_id)
        existing = db_rows.provider_request_row(resources, connection, record.request_id)
        if explicit_retry:
            if existing is None or existing.status is not ProviderRequestStatus.PENDING:
                raise ProviderRequestConflict(record.request_id, "retry requires a pending request")
            guards.check_control_and_input(connection, task, existing.input_revision)
        if existing is not None:
            if _provider_request_identity(existing) != _provider_request_identity(record):
                raise ProviderRequestConflict(record.request_id)
            if existing.status is ProviderRequestStatus.INVALIDATED:
                raise ProviderRequestConflict(record.request_id, "provider request was invalidated")
            return existing
        logical = connection.execute(
            """
            SELECT payload_json FROM provider_requests
            WHERE task_id = ? AND purpose = ? AND step_index = ?
                AND epoch_generation = ? AND input_revision = ? AND compression_part = ?
            """,
            (
                record.task_id,
                record.purpose.value,
                record.step_index,
                record.epoch_generation,
                record.input_revision,
                record.compression_part,
            ),
        ).fetchone()
        if logical is not None:
            current = ProviderRequestRecord.model_validate_json(logical["payload_json"])
            if _provider_request_identity(current) != _provider_request_identity(record):
                raise ProviderRequestConflict(
                    record.request_id,
                    "logical provider request already exists with different input",
                )
            if current.status is ProviderRequestStatus.INVALIDATED:
                raise ProviderRequestConflict(record.request_id, "provider request was invalidated")
            return current
        if task.session_id is not None:
            if (
                request_history is not None
                and record.purpose.value == "agent_step"
                and request_history.context.get("prompt_layout") is not None
            ):
                sessions.commit_request_history_tx(
                    resources, connection, task, record, lease_guard.execution_id, request_history
                )
            session = db_rows.require_session(resources, connection, task.session_id)
            record = record.model_copy(update={"session_event_sequence": session.event_sequence})
        db_rows.write_provider_request(resources, connection, record)
        if boundary is not None:
            if (
                delta.previous
                and not connection.execute(
                    "SELECT 1 FROM session_request_inputs WHERE request_id=? AND task_id=? "
                    "AND json_extract(boundary,'$.messages')=? "
                    "AND json_extract(boundary,'$.tools')=?",
                    (
                        delta.previous.anchor,
                        task.id,
                        delta.previous.head("messages"),
                        delta.previous.head("tools"),
                    ),
                ).fetchone()
            ):
                delta = SessionDelta(task.id, resources.continuation_codec, None)
                boundary, replayable = prepare_input(delta)
            delta.flush(connection)
            if record.purpose.value == "agent_step":
                checkpoint_row = connection.execute(
                    "SELECT payload_json FROM checkpoints WHERE task_id=?", (task.id,)
                ).fetchone()
                if checkpoint_row is not None:
                    cursor = json.loads(checkpoint_row[0])
                    if cursor.get("schema_version") == "2.0":
                        boundary["working"] = cursor["window"]
            connection.execute(
                "INSERT INTO session_request_inputs VALUES (?,?,?,?)",
                (record.request_id, task.id, json.dumps(boundary), replayable),
            )
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id("provider.request.started", record.request_id, 1),
                event_type="provider.request.started",
                task_id=task.id,
                data={"request_id": record.request_id, "purpose": record.purpose.value},
            )
    if boundary is not None:
        delta.cache.anchor = record.request_id
        resources.request_cache = delta.cache
    return record


def begin_provider_attempt(
    resources: StoreResources, record: ProviderAttemptRecord, *, lease_guard: LeaseGuard
) -> ProviderAttemptRecord:
    if record.status is not ProviderAttemptStatus.RUNNING:
        raise ValueError("new provider attempt must be running")
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        if record.execution_id != execution.id or record.execution_id != lease_guard.execution_id:
            raise LeaseLost(lease_guard.task_id)
        request = db_rows.provider_request_row(resources, connection, record.request_id)
        if request is None:
            raise KeyError(f"provider request not found: {record.request_id}")
        if request.task_id != execution.task_id:
            raise LeaseLost(lease_guard.task_id)
        if request.status is not ProviderRequestStatus.PENDING:
            raise ProviderRequestConflict(
                request.request_id, "provider request is not awaiting an attempt"
            )
        current = connection.execute(
            "SELECT payload_json FROM provider_attempts WHERE id = ?", (record.attempt_id,)
        ).fetchone()
        if current is not None:
            existing = ProviderAttemptRecord.model_validate_json(current["payload_json"])
            if existing == record:
                return existing
            raise ProviderRequestConflict(record.request_id, "provider attempt identity conflict")
        rows = connection.execute(
            """
            SELECT payload_json FROM provider_attempts
            WHERE provider_request_id = ? ORDER BY ordinal
            """,
            (record.request_id,),
        ).fetchall()
        existing_attempts = [
            ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows
        ]
        if record.ordinal != len(existing_attempts) + 1:
            raise ProviderRequestConflict(
                record.request_id, "provider attempt ordinal is not sequential"
            )
        now = datetime.now(UTC)
        for prior in existing_attempts:
            if prior.status is ProviderAttemptStatus.RUNNING:
                interrupted = prior.model_copy(
                    update={
                        "status": ProviderAttemptStatus.INTERRUPTED,
                        "finished_at": now,
                        "usage_status": (
                            ProviderUsageStatus.REPORTED
                            if prior.usage is not None and not prior.usage_conflict
                            else ProviderUsageStatus.UNKNOWN
                        ),
                    }
                )
                _record_failed_attempt(resources, connection, request, interrupted)
                db_rows.write_provider_attempt(resources, connection, interrupted)
                journal.journal_provider_attempt(
                    resources,
                    connection,
                    request.task_id,
                    interrupted,
                    "provider.attempt.interrupted",
                )
        db_rows.write_provider_attempt(resources, connection, record)
        journal.journal_provider_attempt(
            resources, connection, request.task_id, record, "provider.attempt.started"
        )
        return record


def record_provider_usage(
    resources: StoreResources,
    attempt_id: str,
    usage: ModelUsage | None,
    *,
    lease_guard: LeaseGuard,
    diagnostics: dict[str, str] | None = None,
) -> ProviderAttemptRecord:
    """Persist a final usage candidate before its response is accepted or failed."""
    if usage is not None and (
        usage.input_tokens_reported is not True
        or usage.output_tokens_reported is not True
        or not usage.usage_consistent
    ):
        raise ValueError("final usage requires complete consistent counts")
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        attempt = db_rows.provider_attempt_row(resources, connection, attempt_id)
        if attempt is None:
            raise KeyError(attempt_id)
        request = db_rows.provider_request_row(resources, connection, attempt.request_id)
        if (
            request is None
            or request.task_id != execution.task_id
            or attempt.execution_id != execution.id
        ):
            raise LeaseLost(lease_guard.task_id)
        if attempt.status is not ProviderAttemptStatus.RUNNING:
            raise ProviderRequestConflict(attempt.request_id, "usage requires an active attempt")
        conflict = (
            attempt.usage_conflict
            or usage is None
            or (attempt.usage is not None and attempt.usage != usage)
        )
        if conflict:
            usage = None
        if attempt.usage == usage and attempt.usage_conflict == conflict:
            return attempt
        updated = attempt.model_copy(
            update={
                **termination_details(**(diagnostics or {})),
                "usage": usage,
                "usage_conflict": conflict,
                "usage_status": ProviderUsageStatus.UNKNOWN
                if conflict
                else ProviderUsageStatus.REPORTED,
                "request_sent": True,
            }
        )
        db_rows.write_provider_attempt(resources, connection, updated)
        journal.journal_provider_attempt(
            resources,
            connection,
            request.task_id,
            updated,
            "provider.attempt.usage_conflict" if conflict else "provider.attempt.usage",
        )
        return updated


def finish_provider_attempt(
    resources: StoreResources,
    attempt_id: str,
    outcome: ProviderAttemptOutcome,
    *,
    lease_guard: LeaseGuard,
) -> ProviderAttemptRecord:
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        attempt = db_rows.provider_attempt_row(resources, connection, attempt_id)
        if attempt is None:
            raise KeyError(f"provider attempt not found: {attempt_id}")
        request = db_rows.provider_request_row(resources, connection, attempt.request_id)
        if request is None or request.task_id != execution.task_id:
            raise LeaseLost(lease_guard.task_id)
        if attempt.execution_id != execution.id:
            raise LeaseLost(lease_guard.task_id)
        if attempt.status is not ProviderAttemptStatus.RUNNING:
            if attempt.status is outcome.status:
                return attempt
            raise ProviderRequestConflict(
                attempt.request_id, "provider attempt already has another outcome"
            )
        finished = attempt.model_copy(
            update={
                "status": outcome.status,
                "user_interrupted": (
                    outcome.status is ProviderAttemptStatus.CANCELLED
                    and outcome.interrupted_text is not None
                ),
                "finished_at": datetime.now(UTC),
                "error_kind": outcome.error_kind,
                "safe_message": resources.redactor.redact_text(outcome.safe_message or "") or None,
                "usage_status": outcome.usage_status,
                "usage": outcome.usage,
                "request_sent": outcome.request_sent,
                "finish_reason": outcome.finish_reason or attempt.finish_reason,
                "response_status": outcome.response_status or attempt.response_status,
                "incomplete_reason": outcome.incomplete_reason or attempt.incomplete_reason,
                "timeout_layer": outcome.timeout_layer or attempt.timeout_layer,
            }
        )
        db_rows.write_provider_attempt(resources, connection, finished)
        journal.journal_provider_attempt(
            resources,
            connection,
            request.task_id,
            finished,
            f"provider.attempt.{finished.status.value}",
        )
        _record_failed_attempt(resources, connection, request, finished, outcome.interrupted_text)
        if finished.user_interrupted and request.purpose.value == "agent_step":
            _close_interrupted_step(resources, connection, request, finished, lease_guard)
        return finished


def _close_interrupted_step(
    resources: StoreResources,
    connection: sqlite3.Connection,
    request: ProviderRequestRecord,
    attempt: ProviderAttemptRecord,
    lease_guard: LeaseGuard,
) -> None:
    row = connection.execute(
        "SELECT s.payload_json FROM agent_steps s JOIN checkpoints c ON c.task_id=s.task_id "
        "WHERE s.task_id=? AND s.step_index=? "
        "AND json_extract(c.payload_json,'$.pending_provider_request_id')=?",
        (request.task_id, request.step_index, request.request_id),
    ).fetchone()
    if row:
        step = AgentStep.model_validate_json(row[0])
        if step.status is StepStatus.RUNNING and step.model_response is None:
            step.status = StepStatus.CANCELLED
            step.finished_at = attempt.finished_at
            sessions._record_step_tx(resources, connection, step, lease_guard=lease_guard)


def commit_provider_response(
    resources: StoreResources,
    request_id: str,
    response: ModelResponse,
    *,
    lease_guard: LeaseGuard,
) -> ProviderRequestRecord:
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        if execution.task_id != lease_guard.task_id:
            raise LeaseLost(lease_guard.task_id)
        request = db_rows.provider_request_row(resources, connection, request_id)
        if request is None:
            raise KeyError(f"provider request not found: {request_id}")
        if request.task_id != execution.task_id:
            raise LeaseLost(lease_guard.task_id)
        safe_response = resources.continuation_codec.to_storage(response)
        if request.status in {
            ProviderRequestStatus.RESPONSE_READY,
            ProviderRequestStatus.COMPLETED,
        }:
            if request.response == safe_response:
                return request
            raise ProviderRequestConflict(
                request_id, "provider response conflicts with committed response"
            )
        attempt = db_rows.active_provider_attempt(resources, connection, request_id, execution.id)
        if attempt is None:
            raise ProviderRequestConflict(request_id, "complete response has no active attempt")
        digest = resources.continuation_codec.response_digest(safe_response)
        status = (
            ProviderRequestStatus.COMPLETED
            if request.purpose.value == "epoch_compression"
            else ProviderRequestStatus.RESPONSE_READY
        )
        updated = request.model_copy(
            update={
                "status": status,
                "response": safe_response,
                "response_sha256": digest,
                "usage": safe_response.usage,
                "updated_at": datetime.now(UTC),
            }
        )
        succeeded = attempt.model_copy(
            update={
                **termination_details(
                    finish_reason=safe_response.finish_reason,
                    response_status=safe_response.response_status,
                    incomplete_reason=safe_response.incomplete_reason,
                ),
                "status": ProviderAttemptStatus.SUCCEEDED,
                "finished_at": updated.updated_at,
                "usage_status": _provider_usage_status(safe_response.usage),
                "usage": safe_response.usage,
                "request_sent": True,
            }
        )
        db_rows.write_provider_request(resources, connection, updated)
        db_rows.write_provider_attempt(resources, connection, succeeded)
        task = db_rows.require_task(resources, connection, request.task_id)
        if task.execution.append_only_optimization == "layered_v1":
            model_content = json.dumps(
                {
                    "content": safe_response.content,
                    "tool_calls": [
                        call.model_dump(mode="json") for call in safe_response.tool_calls
                    ],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            history.append_history_tx(
                resources,
                connection,
                request.task_id,
                source_key=f"provider-response:{request_id}",
                kind="model_response",
                content=model_content,
                created_at=updated.updated_at,
                request_id=request_id,
            )
        journal.journal_provider_attempt(
            resources, connection, request.task_id, succeeded, "provider.attempt.succeeded"
        )
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id(
                    "provider.response.saved", request_id, updated.updated_at.isoformat()
                ),
                event_type="provider.response.saved",
                task_id=task.id,
                data={
                    "request_id": request_id,
                    "status": status.value,
                    "response_sha256": digest,
                },
            )
        return updated


def record_provider_failed_response(
    resources: StoreResources, attempt_id: str, response: ModelResponse, *, lease_guard: LeaseGuard
) -> None:
    """Failure evidence is stored separately and can never become a committed assistant."""
    safe = resources.continuation_codec.to_storage(response)
    with connect_write(resources.path) as connection:
        attempt = db_rows.provider_attempt_row(resources, connection, attempt_id)
        if attempt is None:
            raise KeyError(attempt_id)
        request = db_rows.provider_request_row(resources, connection, attempt.request_id)
        if request is None:
            raise KeyError(attempt.request_id)
        guards.assert_legacy_write_guard(resources, connection, request.task_id, lease_guard)
        digest = ContinuationCodec.response_digest(safe)
        if attempt.failed_response_sha256 not in {None, digest}:
            raise ValueError("failed response evidence changed")
        updated = attempt.model_copy(
            update={"failed_response": safe, "failed_response_sha256": digest}
        )
        connection.execute(
            "UPDATE provider_attempts SET payload_json=? WHERE id=?",
            (codec.redacted_json(resources, updated), attempt_id),
        )


def get_provider_request(resources: StoreResources, request_id: str) -> ProviderRequestRecord:
    with connect(resources.path) as connection:
        record = db_rows.provider_request_row(resources, connection, request_id)
    if record is None:
        raise KeyError(f"provider request not found: {request_id}")
    return record


def list_provider_attempts(
    resources: StoreResources, request_id: str
) -> list[ProviderAttemptRecord]:
    with connect(resources.path) as connection:
        rows = connection.execute(
            """
            SELECT payload_json FROM provider_attempts
            WHERE provider_request_id = ? ORDER BY ordinal
            """,
            (request_id,),
        ).fetchall()
    return [ProviderAttemptRecord.model_validate_json(row["payload_json"]) for row in rows]


def invalidate_provider_request(
    resources: StoreResources, request_id: str, *, lease_guard: LeaseGuard
) -> ProviderRequestRecord:
    with connect_write(resources.path) as connection:
        execution = guards.assert_guard(resources, connection, lease_guard)
        request = db_rows.provider_request_row(resources, connection, request_id)
        if request is None:
            raise KeyError(f"provider request not found: {request_id}")
        if request.task_id != execution.task_id:
            raise LeaseLost(lease_guard.task_id)
        attempts = db_rows.provider_attempts_for_request(resources, connection, request_id)
        if attempts and attempts[-1].user_interrupted and request.purpose.value == "agent_step":
            _close_interrupted_step(resources, connection, request, attempts[-1], lease_guard)
        if request.status is ProviderRequestStatus.INVALIDATED:
            return request
        if request.response is not None:
            raise ProviderRequestConflict(
                request_id, "a persisted provider response cannot be invalidated"
            )
        now = datetime.now(UTC)
        for attempt in attempts:
            if attempt.status is ProviderAttemptStatus.RUNNING:
                interrupted = attempt.model_copy(
                    update={
                        "status": ProviderAttemptStatus.INTERRUPTED,
                        "finished_at": now,
                        "usage_status": (
                            ProviderUsageStatus.REPORTED
                            if attempt.usage is not None and not attempt.usage_conflict
                            else ProviderUsageStatus.UNKNOWN
                        ),
                    }
                )
                _record_failed_attempt(resources, connection, request, interrupted)
                db_rows.write_provider_attempt(resources, connection, interrupted)
                journal.journal_provider_attempt(
                    resources,
                    connection,
                    request.task_id,
                    interrupted,
                    "provider.attempt.interrupted",
                )
        invalidated = request.model_copy(
            update={
                "status": ProviderRequestStatus.INVALIDATED,
                "response": None,
                "response_sha256": None,
                "usage": None,
                "updated_at": now,
            }
        )
        db_rows.write_provider_request(resources, connection, invalidated)
        task = db_rows.require_task(resources, connection, request.task_id)
        if task.session_id is not None:
            journal.journal(
                resources,
                connection,
                db_rows.require_session(resources, connection, task.session_id),
                event_id=journal_event_id(
                    "provider.request.invalidated", request_id, request.input_revision
                ),
                event_type="provider.request.invalidated",
                task_id=task.id,
                data={"request_id": request_id, "input_revision": request.input_revision},
            )
        return invalidated
