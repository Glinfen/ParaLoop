"""Checkpoint reads and atomic publication with final consistency checks."""

from __future__ import annotations

import json
import sqlite3

import patchloop.persistence.checkpoint_models as checkpoint_models
import patchloop.persistence.codec as codec
import patchloop.persistence.guards as guards
import patchloop.persistence.history as history
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as db_rows
import patchloop.persistence.sessions as sessions
from patchloop.context.builder import parse_context_block
from patchloop.context.history import (
    HistoryEntry,
    content_hash,
)
from patchloop.context.presentation import semantic_hash
from patchloop.domain import (
    Task,
)
from patchloop.events import (
    journal_event_id,
)
from patchloop.execution.models import (
    ControlStatus,
)
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence.projection import (
    SessionArchive,
    SessionDelta,
    compact_checkpoint,
    cursor_anchor,
    expand_checkpoint,
    prepare_checkpoint,
    write_cursor,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    CheckpointSchemaError,
    ControlRequested,
    LeaseGuard,
    ProviderRequestStatus,
    StateConsistencyError,
    has_accounted_interruption,
)
from patchloop.providers.base import (
    ModelMessage,
    ProviderRequestPurpose,
)
from patchloop.providers.continuation import (
    ContinuationCodec,
)
from patchloop.session.models import Session, SessionCheckpoint, Turn
from patchloop.sqlite_support import (
    connect,
    connect_write,
)
from patchloop.storage import TaskNotFoundError


def verify_reduction_publication_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    checkpoint: checkpoint_models.RuntimeCheckpoint,
    current: Task,
) -> None:
    from patchloop.context.fragments import verify_fragment_state
    from patchloop.context.reduction import can_commit_reduction, plan_reduction
    from patchloop.persistence_contracts import TieredPublicationConflict
    from patchloop.providers.base import ProviderRequest
    from patchloop.providers.context_budget import admit_context, window_budget

    completed = checkpoint.last_context_reduction
    if completed is None:
        return
    row = connection.execute(
        "SELECT payload_json FROM checkpoints WHERE task_id=?", (checkpoint.task_id,)
    ).fetchone()
    old = (
        checkpoint_models.RuntimeCheckpoint.model_validate_json(
            expand_checkpoint(connection, row[0])
        )
        if row
        else None
    )
    if old is not None and old.last_context_reduction == completed:
        return
    try:
        frozen = completed.tiered_state
        if (
            old is None
            or frozen is None
            or frozen.reduction_state is None
            or frozen.fragment_state is None
            or frozen.reduction_plan is None
            or frozen.publication_kind != "history_reduction"
            or frozen.phase != "accepted"
            or frozen.reduction_state.phase != "committed"
            or frozen.requests
            or frozen.accepted_response_ref is not None
        ):
            raise ValueError("invalid reduction publication")
        prepared = completed.model_copy(
            update={
                "tiered_state": frozen.model_copy(
                    update={
                        "reduction_state": frozen.reduction_state.model_copy(
                            update={"phase": "prepared"}
                        ),
                    }
                )
            }
        )
        if old.pending_context_compaction != prepared:
            raise ValueError("reduction intent CAS mismatch")
        if (
            old.cache_epoch_state is None
            or checkpoint.cache_epoch_state is None
            or old.cache_epoch_state.epoch_id != completed.source_epoch_id
            or checkpoint.cache_epoch_state.epoch_id != completed.target_epoch_id
            or checkpoint.cache_epoch_state.generation != old.cache_epoch_state.generation + 1
            or frozen.layout.publication.epoch_id != completed.target_epoch_id
            or frozen.layout.publication.publication_kind != "history_reduction"
        ):
            raise ValueError("reduction epoch changed")
        if (
            current.session_id is not None
            and connection.execute(
                "SELECT 1 FROM turns WHERE session_id=? "
                "AND json_extract(payload_json,'$.role')='user' "
                "AND sequence>? LIMIT 1",
                (current.session_id, checkpoint.consumed_input_sequence),
            ).fetchone()
        ):
            raise TieredPublicationConflict("tiered_input_changed", current.id)
        if (
            checkpoint.consumed_input_sequence != old.consumed_input_sequence
            or frozen.config != current.execution.tiered_compaction
            or frozen.config_hash != semantic_hash(frozen.config.model_dump(mode="json"))
            or (frozen.partition or {}).get("execution_hash") != semantic_hash(current.execution)
            or checkpoint.context_compactions != old.context_compactions
            or checkpoint.context_reductions != old.context_reductions + 1
            or checkpoint.last_tiered_compaction != old.last_tiered_compaction
            or checkpoint.tool_specifications != old.tool_specifications
        ):
            raise ValueError("reduction authority/accounting changed")
        source_hash = semantic_hash(
            {
                "epoch": completed.source_epoch_id,
                "messages": [m.model_dump(mode="json") for m in old.messages],
                "tools": [t.model_dump(mode="json") for t in old.tool_specifications or ()],
            }
        )
        if (
            source_hash != completed.source_fingerprint
            or source_hash != frozen.reduction_state.source_hash
            or len(old.messages) != completed.source_message_count
        ):
            raise ValueError("reduction source changed")
        notes = connection.execute(
            "SELECT n.payload_json FROM task_note_revisions n JOIN "
            "(SELECT note_id,MAX(revision) revision FROM task_note_revisions WHERE task_id=? "
            "GROUP BY note_id) l ON n.note_id=l.note_id AND n.revision=l.revision "
            "WHERE n.task_id=? ORDER BY n.note_id",
            (current.id, current.id),
        ).fetchall()
        if frozen.notes_snapshot_hash != semantic_hash(
            {
                "notes": [
                    TaskNoteContentV1.model_validate_json(note[0]).model_dump(mode="json")
                    for note in notes
                ]
            }
        ):
            raise ValueError("reduction notes changed")
        manifest = frozen.fragment_state
        verify_fragment_state(manifest)
        if manifest.catalog.task_id != current.id:
            raise ValueError("reduction catalog task mismatch")
        records = [(manifest.catalog.history_ref, content_hash(manifest.catalog.model_dump_json()))]
        fragments = {fragment.identity: fragment for fragment in manifest.fragments}
        records.extend(
            (entry.history_ref, content_hash(fragments[entry.identity].model_dump_json()))
            for entry in manifest.catalog.entries
        )
        records.extend(pair for source in manifest.sources for pair in source.ref_hashes.items())
        for ref, expected in records:
            row = connection.execute(
                "SELECT content, content_sha256, readable FROM task_history "
                "WHERE task_id=? AND history_id=?",
                (current.id, ref[8:]),
            ).fetchone()
            if (
                row is None
                or not row["readable"]
                or row["content"] is None
                or row["content_sha256"] != expected
                or content_hash(row["content"]) != expected
            ):
                raise ValueError("reduction evidence unavailable")
        binding = current.execution.provider
        if binding is None or frozen.window_budget != window_budget(
            current.budget.max_context_tokens, binding, frozen.config
        ):
            raise ValueError("reduction budget changed")
        request = ProviderRequest(
            request_id="verify-reduction",
            task_id=current.id,
            step_index=old.next_step_index,
            purpose=ProviderRequestPurpose.AGENT_STEP,
            messages=tuple(old.messages),
            tools=tuple(old.tool_specifications or ()),
            max_output_tokens=frozen.window_budget.G,
        )
        expected_plan = plan_reduction(
            request,
            frozen.config,
            manifest.catalog,
            manifest.fragments,
            manifest.sources,
            rule_version=frozen.reduction_plan.schema_version,
        )
        admission = admit_context(
            request.model_copy(update={"messages": tuple(checkpoint.messages)}),
            binding,
            request_input_limit=frozen.window_budget.B,
        )
        if (
            expected_plan != frozen.reduction_plan
            or checkpoint.messages != expected_plan.messages
            or checkpoint.context_publication_state != frozen.layout.publication
            or semantic_hash([m.model_dump(mode="json") for m in checkpoint.messages])
            != frozen.reduction_state.candidate_hash
            or frozen.layout_hash != semantic_hash(frozen.layout.model_dump(mode="json"))
            or not can_commit_reduction(
                frozen.config,
                original_units=expected_plan.original_units,
                candidate_units=admission.estimated_input_tokens,
                trigger_units=frozen.window_budget.C,
                admission_fits=admission.fits,
                integrity_valid=True,
            )
        ):
            raise ValueError("reduction candidate changed or does not fit")
    except (ValueError, KeyError) as exc:
        raise TieredPublicationConflict("state_consistency", checkpoint.task_id) from exc


def verify_harness_checkpoint_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    checkpoint: checkpoint_models.RuntimeCheckpoint,
    current: Task,
) -> None:
    """Validate both freeze and publication inside the existing checkpoint transaction."""
    from patchloop.context import harness_compaction as harness
    from patchloop.context.presentation import semantic_hash

    row = connection.execute(
        "SELECT payload_json FROM checkpoints WHERE task_id=?", (current.id,)
    ).fetchone()
    if checkpoint.pending_context_compaction is None and checkpoint.last_harness_compaction is None:
        old_data = json.loads(row[0]) if row else {}
        if not old_data.get("has_harness_publication") and not old_data.get(
            "last_harness_compaction"
        ):
            return
    old = (
        checkpoint_models.RuntimeCheckpoint.model_validate_json(
            expand_checkpoint(connection, row[0])
        )
        if row
        else None
    )
    completed = checkpoint.last_harness_compaction
    publishing = completed is not None and (old is None or old.last_harness_compaction != completed)
    intent = completed if publishing else checkpoint.pending_context_compaction
    if intent is None or intent.harness_state is None:
        if old is not None and old.last_harness_compaction != completed:
            raise StateConsistencyError(
                "harness publication journal changed",
                task_id=current.id,
                phase="publish",
                field="last_harness_compaction",
            )
        return

    if publishing:
        phase = "publish"
    elif intent.accepted_response_ref is not None:
        phase = "accept"
    else:
        phase = "freeze"

    def conflict(field: str, **details: str) -> StateConsistencyError:
        return StateConsistencyError(
            "harness publication consistency conflict",
            task_id=current.id,
            request_id=intent.request_id,
            source_epoch_id=intent.source_epoch_id,
            phase=phase,
            field=field,
            **details,
        )

    try:
        frozen = intent.harness_state
        if old is None or old.append_only_state is None or old.cache_epoch_state is None:
            raise conflict("source_checkpoint")
        prefix = old.append_only_state
        request = frozen.request
        budget = harness.compute_harness_budget(
            current.budget,
            frozen.binding,
            frozen.budget.output_limit,
            current.execution.harness_summary_mid_units,
            policy=current.execution.context_budget_policy,
            tiers=current.execution.harness_summary_tiers_units,
            ordinary_output_limit=frozen.budget.ordinary_output_limit,
        )
        if (
            current.execution.compression_policy != "harness_v1"
            or frozen.todo_policy != current.execution.todo_policy
            or frozen.task_notes_policy != current.execution.task_notes_policy
            or current.execution.provider != frozen.binding
            or frozen.config_hash != semantic_hash(current.execution)
        ):
            raise conflict("configuration")
        if frozen.task_budget_hash != semantic_hash(current.budget):
            raise conflict("task_budget_hash")
        if frozen.template_hash != harness.template_hash(
            current.execution.harness_summary_mid_units,
            current.execution.harness_summary_tiers_units,
        ):
            raise conflict("template_hash")
        if (
            frozen.request_hash != semantic_hash(request)
            or request.request_id != intent.request_id
            or request.task_id != current.id
            or request.purpose is not ProviderRequestPurpose.EPOCH_COMPRESSION
            or request.input_revision != old.consumed_input_sequence
            or request.epoch_generation != old.cache_epoch_state.generation
        ):
            raise conflict("request_identity")
        if frozen.messages != tuple(old.messages):
            raise conflict("source_messages")
        if (
            request.tools != tuple(old.tool_specifications or ())
            or checkpoint.tool_specifications != old.tool_specifications
        ):
            raise conflict("tool_specifications")
        if (
            intent.source_epoch_id != old.cache_epoch_state.epoch_id
            or intent.source_message_count != frozen.source_message_count
            or frozen.source_message_count != prefix.last_submitted_message_count
            or frozen.source_request_id != prefix.last_submitted_request_id
            or frozen.root_count != prefix.root_prefix_message_count
        ):
            raise conflict("source_boundary")
        if intent.source_fingerprint != harness.source_hash(
            intent.source_epoch_id,
            old.messages,
            request,
            frozen_identity=(
                {
                    "source_request_id": prefix.last_submitted_request_id,
                    "budget": semantic_hash(current.budget),
                    "config": semantic_hash(current.execution),
                    "G": request.max_output_tokens,
                    "binding": frozen.binding.fingerprint,
                }
                if current.execution.context_budget_policy == "harness_window_v2"
                else None
            ),
        ):
            raise conflict("source_fingerprint")
        if frozen.publication != old.context_publication_state:
            raise conflict("context_publication_state")
        if request.messages != (
            *frozen.messages[: frozen.source_message_count],
            ModelMessage(role="user", content=frozen.budget.instruction),
        ):
            raise conflict("request_messages")
        if (
            request.max_output_tokens != budget.output_limit
            or not harness.admission(request, frozen, ordinary=False).fits
        ):
            raise conflict("admission")
        if frozen.plan_hash != semantic_hash(
            {"plan": None if current.plan is None else current.plan.model_dump(mode="json")}
        ):
            raise conflict("plan_hash")
        committed_facts_hash = harness.tool_facts_hash(old.tool_history)
        if frozen.facts_hash != committed_facts_hash:
            raise conflict("facts_hash", committed_facts_hash=committed_facts_hash)
        source = db_rows.provider_request_row(resources, connection, frozen.source_request_id)
        if (
            source is None
            or source.task_id != current.id
            or source.purpose is not ProviderRequestPurpose.AGENT_STEP
            or source.response is None
            or source.binding_fingerprint != frozen.binding.fingerprint
        ):
            raise conflict("source_request")
        if [
            semantic_hash(m) for m in request.messages[:-1]
        ] != prefix.last_submitted_message_fingerprints:
            raise conflict("submitted_prefix")
        note_rows = connection.execute(
            "SELECT n.payload_json FROM task_note_revisions n JOIN "
            "(SELECT note_id,MAX(revision) revision FROM task_note_revisions WHERE task_id=? "
            "GROUP BY note_id) l ON n.note_id=l.note_id AND n.revision=l.revision "
            "WHERE n.task_id=? ORDER BY n.note_id",
            (current.id, current.id),
        ).fetchall()
        if frozen.notes != [
            TaskNoteContentV1.model_validate_json(n[0]).model_dump(mode="json") for n in note_rows
        ]:
            raise conflict("note_revisions")
        user_rows = connection.execute(
            "SELECT * FROM task_history WHERE task_id=? AND kind='user_input' AND sequence<=? "
            "ORDER BY sequence",
            (current.id, intent.history_cursor),
        ).fetchall()
        if frozen.user_refs != harness.user_message_refs(
            old.messages,
            [HistoryEntry.model_validate(dict(r)) for r in user_rows],
            root_count=frozen.root_count,
            source_count=frozen.source_message_count,
            publication_indices=set(
                frozen.publication.message_indices if frozen.publication else ()
            ),
            timestamps=bool(
                current.execution.context_features
                and current.execution.context_features.message_timestamps
            ),
        ):
            raise conflict("user_refs")
        initial = intent.model_copy(
            update={
                "accepted_response_ref": None,
                "harness_state": frozen.model_copy(
                    update={
                        "budget": budget,
                        "normalized_summary": None,
                        "observation": {},
                        "recent_indices": [],
                        "omit_note_bodies": False,
                    }
                ),
            }
        )
        prepared = harness.prepare_candidate(initial)
        if (
            old.pending_context_compaction is not None
            and old.pending_context_compaction.accepted_response_ref is None
        ):
            prior = old.pending_context_compaction
            if prior.harness_state is None:
                raise conflict("pending_intent")
            if (
                prior.model_copy(
                    update={
                        "accepted_response_ref": None,
                        "harness_state": prior.harness_state.model_copy(
                            update={"normalized_summary": None, "observation": {}}
                        ),
                    }
                )
                != prepared
            ):
                raise conflict("pending_intent")
        expected = prepared
        result = None
        if intent.accepted_response_ref is not None:
            receipt = db_rows.provider_request_row(resources, connection, intent.request_id)
            if (
                receipt is None
                or receipt.task_id != current.id
                or receipt.response is None
                or receipt.binding_fingerprint != frozen.binding.fingerprint
                or receipt.input_digest
                != ContinuationCodec.input_digest(
                    request.model_dump(mode="json", exclude={"request_id", "total_timeout_seconds"})
                )
                or receipt.request_id not in checkpoint.accounted_provider_request_ids
                or receipt.response.usage.input_tokens_reported is not True
                or receipt.response.usage.output_tokens_reported is not True
            ):
                raise conflict("provider_receipt")
            expected, result = harness.accept_response(prepared, receipt.response)
            if intent.accepted_response_ref != expected.accepted_response_ref:
                raise conflict("accepted_response_ref")
        if expected != intent:
            raise conflict("candidate")
        if publishing:
            control = connection.execute(
                "SELECT id FROM control_requests WHERE task_id=? AND status IN (?,?) LIMIT 1",
                (current.id, ControlStatus.REQUESTED.value, ControlStatus.ACKNOWLEDGED.value),
            ).fetchone()
            if control is not None:
                raise ControlRequested(current.id, control["id"])
            if (
                old.pending_context_compaction != completed
                or result is None
                or checkpoint.pending_context_compaction is not None
                or checkpoint.messages != result.messages
                or checkpoint.context_publication_state != result.publication
                or checkpoint.cache_epoch_state is None
                or checkpoint.cache_epoch_state.epoch_id != intent.target_epoch_id
                or checkpoint.cache_epoch_state.generation != old.cache_epoch_state.generation + 1
                or checkpoint.consumed_input_sequence != old.consumed_input_sequence
                or checkpoint.context_compactions != old.context_compactions + 1
            ):
                raise conflict("publication_cas")
    except (ValueError, KeyError) as exc:
        raise conflict("checkpoint_validation") from exc


def _admit_inputs_tx(
    resources: StoreResources,
    connection: sqlite3.Connection,
    task: Task,
    checkpoint: checkpoint_models.RuntimeCheckpoint,
) -> None:
    if task.session_id is None:
        return
    for event_id in checkpoint.admitting_event_ids:
        journal.append_once_tx(
            resources,
            connection,
            task,
            "input/admitted",
            event_id,
            {"step": checkpoint.next_step_index, "event_id": event_id},
        )
    prior = connection.execute(
        "SELECT json_extract(payload_json, '$.consumed_input_sequence') "
        "FROM checkpoints WHERE task_id=?",
        (task.id,),
    ).fetchone()
    after = int(prior[0] or 0) if prior else 0
    if prior is not None and checkpoint.consumed_input_sequence <= after:
        return
    if prior is None and checkpoint.next_step_index == 0:
        history, _ = sessions.initial_dialogue_tx(
            connection, task, through_sequence=checkpoint.consumed_input_sequence
        )
        turns = [t for t in history if t.role.value in {"user", "assistant"}]
        history_count = len(turns)
        for position, message in enumerate(
            checkpoint.messages[: len(checkpoint.messages) - history_count]
        ):
            source = f"initial:{position}"
            data = {"step": 0, "source": source, "role": message.role}
            if position == len(checkpoint.messages) - history_count - 1 and message.role == "user":
                data["task_goal"] = task.id
            else:
                data["content"] = message.content
            journal.append_once_tx(resources, connection, task, "input/admitted", source, data)
    else:
        turns = [
            Turn.model_validate_json(row[0])
            for row in connection.execute(
                "SELECT payload_json FROM turns WHERE session_id=? AND sequence>? AND sequence<=? "
                "AND (task_id IS NULL OR task_id=?) AND json_extract(payload_json,'$.role')='user' "
                "ORDER BY sequence",
                (task.session_id, after, checkpoint.consumed_input_sequence, task.id),
            )
        ]
    for turn in turns:
        source = f"turn:{turn.id}"
        journal.append_once_tx(
            resources,
            connection,
            task,
            "input/admitted",
            source,
            {
                "step": checkpoint.next_step_index,
                "source": source,
                "turn_id": turn.id,
                "role": turn.role.value,
                "turn_sequence": turn.sequence,
            },
        )


def save_checkpoint(
    resources: StoreResources,
    checkpoint: checkpoint_models.RuntimeCheckpoint,
    *,
    lease_guard: LeaseGuard | None = None,
    starting_task: Task | None = None,
) -> Task | None:
    delta = SessionDelta(
        checkpoint.task_id, resources.continuation_codec, resources.checkpoint_cache
    )
    cursor = prepare_checkpoint(checkpoint, delta)
    with connect_write(resources.path) as connection:
        guards.assert_legacy_write_guard(resources, connection, checkpoint.task_id, lease_guard)
        current = db_rows.require_task(resources, connection, checkpoint.task_id)
        if starting_task is not None:
            if starting_task.id != current.id or checkpoint.next_step_index != 0:
                raise ValueError("initial checkpoint does not belong to starting task")
            current = sessions.update_task_tx(
                resources,
                connection,
                codec.redacted_task(resources, starting_task),
                expected_version=starting_task.version,
                lease_guard=lease_guard,
            )
        old_row = connection.execute(
            "SELECT payload_json FROM checkpoints WHERE task_id=?", (current.id,)
        ).fetchone()
        old_cursor = json.loads(old_row[0]) if old_row else {}
        if delta.previous and delta.previous.anchor != cursor_anchor(old_cursor):
            delta = SessionDelta(checkpoint.task_id, resources.continuation_codec, None)
            cursor = prepare_checkpoint(checkpoint, delta)
        old_fields = {}
        if old_cursor.get("schema_version") == "2.0" and (
            checkpoint.last_harness_compaction
            or checkpoint.last_context_reduction
            or checkpoint.last_tiered_compaction
        ):
            old_fields = SessionArchive(connection, current.id).load(old_cursor["state"])

        def already_published(name: str) -> bool:
            prior = delta.previous.fields.get(name) if delta.previous else None
            return (
                prior is not None
                and prior[0] == getattr(checkpoint, name)
                and prior[1] == old_fields.get(name)
            )

        if checkpoint.pending_context_compaction is not None or not already_published(
            "last_harness_compaction"
        ):
            verify_harness_checkpoint_tx(resources, connection, checkpoint, current)
        if not already_published("last_context_reduction"):
            verify_reduction_publication_tx(resources, connection, checkpoint, current)
        completed = checkpoint.last_tiered_compaction
        if completed is not None and not already_published("last_tiered_compaction"):
            from patchloop.persistence_contracts import TieredPublicationConflict

            old = (
                checkpoint_models.RuntimeCheckpoint.model_validate_json(
                    expand_checkpoint(connection, old_row[0])
                )
                if old_row
                else None
            )
            if old is None or old.last_tiered_compaction != completed:
                frozen = completed.tiered_state
                if (
                    old is None
                    or frozen is None
                    or frozen.phase != "accepted"
                    or old.pending_context_compaction != completed
                ):
                    raise TieredPublicationConflict("state_consistency", checkpoint.task_id)
                if current.session_id is not None:
                    pending = connection.execute(
                        "SELECT 1 FROM turns WHERE session_id=? "
                        "AND json_extract(payload_json,'$.role')='user' "
                        "AND sequence>? LIMIT 1",
                        (current.session_id, checkpoint.consumed_input_sequence),
                    ).fetchone()
                    if pending:
                        raise TieredPublicationConflict("tiered_input_changed", checkpoint.task_id)
                note_rows = connection.execute(
                    "SELECT n.payload_json FROM task_note_revisions n JOIN "
                    "(SELECT note_id,MAX(revision) revision FROM task_note_revisions "
                    "WHERE task_id=? GROUP BY note_id) l "
                    "ON n.note_id=l.note_id AND n.revision=l.revision "
                    "WHERE n.task_id=? ORDER BY n.note_id",
                    (current.id, current.id),
                ).fetchall()
                note_hash = semantic_hash(
                    {
                        "notes": [
                            TaskNoteContentV1.model_validate_json(r[0]).model_dump(mode="json")
                            for r in note_rows
                        ]
                    }
                )
                if frozen.notes_snapshot_hash != note_hash:
                    raise TieredPublicationConflict("state_consistency", checkpoint.task_id)
                from patchloop.context.tiered import verify_evidence_publication

                try:
                    verify_evidence_publication(frozen)
                    if frozen.fragment_state is not None:
                        from patchloop.context.tiered import parse_response

                        manifest = frozen.fragment_state
                        if manifest.catalog.task_id != checkpoint.task_id:
                            raise ValueError("fragment catalog belongs to a different task")
                        records = [
                            (manifest.catalog.history_ref, manifest.catalog.model_dump_json())
                        ]
                        fragment_map = {f.identity: f for f in manifest.fragments}
                        records.extend(
                            (entry.history_ref, fragment_map[entry.identity].model_dump_json())
                            for entry in manifest.catalog.entries
                        )
                        for ref, expected_body in records:
                            row = connection.execute(
                                "SELECT content, content_sha256, readable FROM task_history "
                                "WHERE task_id=? AND history_id=?",
                                (checkpoint.task_id, ref[8:]),
                            ).fetchone()
                            if (
                                row is None
                                or not row["readable"]
                                or row["content"] != expected_body
                                or row["content_sha256"] != content_hash(expected_body)
                            ):
                                raise ValueError("frozen evidence record is unreadable or changed")
                        for source in manifest.sources:
                            for ref, expected_hash in source.ref_hashes.items():
                                row = connection.execute(
                                    "SELECT content, content_sha256, readable "
                                    "FROM task_history "
                                    "WHERE task_id=? AND history_id=?",
                                    (checkpoint.task_id, ref[8:]),
                                ).fetchone()
                                if (
                                    row is None
                                    or not row["readable"]
                                    or row["content"] is None
                                    or content_hash(row["content"]) != expected_hash
                                    or row["content_sha256"] != expected_hash
                                ):
                                    raise ValueError("frozen fragment source changed")
                        accepted = next(
                            (
                                record
                                for record in frozen.requests
                                if record.response_ref == frozen.accepted_response_ref
                            ),
                            None,
                        )
                        if accepted is None or not accepted.settled:
                            raise ValueError("fragment publication requires accepted receipt")
                        receipt = db_rows.provider_request_row(
                            resources, connection, accepted.request.request_id
                        )
                        if (
                            receipt is None
                            or receipt.task_id != checkpoint.task_id
                            or receipt.response is None
                            or receipt.request_id not in checkpoint.accounted_provider_request_ids
                            or parse_response(
                                receipt.response.content,
                                selected_tier=frozen.selected_tier,
                                available=frozen.available_tiers,
                                phase="summary",
                                prompt_version=frozen.config.prompt_version,
                                publication_policy=frozen.config.publication_policy,
                            )
                            != manifest.accepted_candidate
                        ):
                            raise ValueError("accepted fragment receipt changed")
                    if frozen.window_budget is not None:
                        from patchloop.context.builder import ContextBuilder
                        from patchloop.context.tiered import publish_candidate
                        from patchloop.providers.context_budget import window_budget

                        binding = current.execution.provider
                        if binding is None or frozen.partition is None:
                            raise ValueError("missing frozen budget binding/partition")
                        if (
                            frozen.partition_hash != semantic_hash(frozen.partition)
                            or frozen.partition["execution_hash"]
                            != semantic_hash(current.execution)
                            or frozen.partition["message_digests"]
                            != [semantic_hash(m) for m in old.messages]
                            or frozen.window_budget
                            != window_budget(
                                current.budget.max_context_tokens, binding, frozen.config
                            )
                        ):
                            raise ValueError("frozen budget/source/authority changed")
                        builder = ContextBuilder(
                            ordinary_limit=frozen.window_budget.B,
                            provider_binding=binding,
                            max_output_tokens=frozen.window_budget.G,
                            summary_cap=frozen.config.tier_limits_local_units["large"],
                            window_budget=frozen.window_budget,
                        )
                        if checkpoint.tool_specifications is None:
                            raise ValueError("publication omitted frozen tools")
                        published = publish_candidate(
                            frozen, builder, checkpoint.tool_specifications, binding
                        )
                        expected = published.publication.model_copy(
                            update={"compaction_cursor": completed.history_cursor}
                        )
                        if (
                            checkpoint.messages != published.messages
                            or checkpoint.context_publication_state != expected
                        ):
                            raise ValueError("publication differs from frozen admitted layout")
                    if frozen.evidence_state is not None:
                        from patchloop.context.summary_evidence import verify_state

                        if frozen.evidence_state.task_id != checkpoint.task_id:
                            raise ValueError("evidence belongs to a different task")
                        history_rows = connection.execute(
                            "SELECT * FROM task_history WHERE task_id=? ORDER BY sequence",
                            (checkpoint.task_id,),
                        ).fetchall()
                        verify_state(
                            frozen.evidence_state,
                            entries=[HistoryEntry.model_validate(dict(r)) for r in history_rows],
                            notes=[TaskNoteContentV1.model_validate_json(r[0]) for r in note_rows],
                        )
                except ValueError as exc:
                    raise TieredPublicationConflict(
                        "state_consistency", checkpoint.task_id
                    ) from exc
        if (
            current.execution.append_only_optimization == "layered_v1"
            and checkpoint.plan != current.plan
        ):
            raise StateConsistencyError(
                "checkpoint plan state consistency conflict", task_id=current.id
            )
        if checkpoint.closing_step is not None:
            step = checkpoint.closing_step
            if step.task_id != current.id or step.index + 1 != checkpoint.next_step_index:
                raise ValueError("closed step does not match checkpoint")
            if checkpoint.repair_tail:
                from patchloop.persistence.recovery import close_tool_tail_tx

                close_tool_tail_tx(resources, connection, current, step)
            sessions._record_step_tx(resources, connection, step, lease_guard=lease_guard)
        _admit_inputs_tx(resources, connection, current, checkpoint)
        if current.session_id is not None and checkpoint.closing_step is not None:
            sequence = db_rows.require_session(
                resources, connection, current.session_id
            ).event_sequence
            cursor["event_sequence"] = sequence
        connection.execute(
            """
            INSERT INTO checkpoints (task_id, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                checkpoint.task_id,
                write_cursor(connection, delta, cursor),
                checkpoint.updated_at.isoformat(),
            ),
        )
        publication = checkpoint.context_publication_state
        if publication is not None:
            prior_publication = (
                delta.previous.fields.get("context_publication_state") if delta.previous else None
            )
            prior_messages = delta.previous.windows["messages"] if delta.previous else []
            unchanged_indices = (
                set(prior_publication[0].message_indices)
                if prior_publication
                and prior_publication[0].epoch_id == publication.epoch_id
                and old_cursor.get("session_id") == current.session_id
                else set()
            )
            for index in publication.message_indices:
                if index >= len(checkpoint.messages):
                    raise ValueError("context publication index exceeds checkpoint transcript")
                message = checkpoint.messages[index]
                if (
                    index in unchanged_indices
                    and index < len(prior_messages)
                    and message == prior_messages[index].value
                ):
                    continue
                if parse_context_block(message) is None:
                    raise ValueError("context publication index is not a program block")
                entry = history.append_history_tx(
                    resources,
                    connection,
                    checkpoint.task_id,
                    source_key=f"publication:{publication.epoch_id}:{index}",
                    kind="program_publication",
                    content=message.content,
                    created_at=checkpoint.updated_at,
                )
                # The checkpoint already holds the block. Admit its history reference once
                # and preserve the originating step across later saves of the same epoch.
                if (
                    current.session_id
                    and not connection.execute(
                        "SELECT 1 FROM session_events WHERE id=?",
                        (journal_event_id("input/admitted", current.id, entry.history_id),),
                    ).fetchone()
                ):
                    journal.append_once_tx(
                        resources,
                        connection,
                        current,
                        "input/admitted",
                        entry.history_id,
                        {
                            "step": checkpoint.next_step_index,
                            "history_id": entry.history_id,
                            "source": "program_publication",
                            "role": message.role,
                        },
                    )
    delta.cache.anchor = cursor_anchor(cursor)
    resources.checkpoint_cache = delta.cache
    return current if starting_task is not None else None


def get_checkpoint(
    resources: StoreResources,
    task_id: str,
    *,
    for_resume: bool = False,
    lease_guard: LeaseGuard | None = None,
) -> checkpoint_models.RuntimeCheckpoint:
    opener = connect_write if lease_guard is not None else connect
    with opener(resources.path) as connection:
        if lease_guard is not None:
            guards.assert_guard(resources, connection, lease_guard, task_id=task_id)
        row = connection.execute(
            "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise TaskNotFoundError(f"checkpoint:{task_id}")
        checkpoint = codec._adapt_checkpoint_json(
            expand_checkpoint(connection, row["payload_json"], for_resume=for_resume),
            checkpoint_models.RuntimeCheckpoint,
        )
        # Earlier initial checkpoints omitted both policies. A bare step-start row
        # can already exist, even though no request or tool execution has occurred.
        if (
            checkpoint.next_step_index == 0
            and checkpoint.messages
            and checkpoint.pending_model_request_step is None
            and checkpoint.pending_provider_request_id is None
            and not checkpoint.pending_effect_ids
            and {"tool_recovery_policy", "tool_contract_version"}.isdisjoint(
                checkpoint.model_fields_set
            )
        ):
            original = connection.execute(
                "SELECT payload_json FROM tasks WHERE id = ? "
                "AND NOT EXISTS (SELECT 1 FROM agent_steps WHERE task_id = tasks.id AND "
                "(step_index != 0 OR json_extract(payload_json,'$.status') != 'running' "
                "OR json_extract(payload_json,'$.model_response') IS NOT NULL)) "
                "AND NOT EXISTS (SELECT 1 FROM effects WHERE task_id = tasks.id) "
                "AND NOT EXISTS (SELECT 1 FROM provider_requests WHERE task_id = tasks.id)",
                (task_id,),
            ).fetchone()
            if original is not None:
                execution = codec._decode_task_payload(original["payload_json"]).execution
                checkpoint = checkpoint.model_copy(
                    update={
                        "tool_recovery_policy": execution.tool_recovery_policy,
                        "tool_contract_version": execution.tool_contract_version,
                    }
                )
        if checkpoint.task_id != task_id:
            raise CheckpointSchemaError("checkpoint does not belong to its Task")
        if (
            lease_guard is not None
            and json.loads(row["payload_json"]).get("schema_version", "1.0") == "1.0"
        ):
            baseline = resources.continuation_codec.to_storage(checkpoint.model_dump(mode="json"))
            connection.execute(
                "UPDATE checkpoints SET payload_json=? WHERE task_id=?",
                (compact_checkpoint(connection, baseline), task_id),
            )
        return checkpoint


def commit_checkpoint(
    resources: StoreResources,
    checkpoint: SessionCheckpoint,
    *,
    expected_version: int,
    lease_guard: LeaseGuard,
) -> SessionCheckpoint:
    safe = codec.redacted_model(resources, checkpoint, SessionCheckpoint)
    with connect_write(resources.path) as connection:
        guards.assert_guard(resources, connection, lease_guard, task_id=safe.task_id)
        task = db_rows.require_task(resources, connection, safe.task_id)
        guards.check_version(task.id, task.version, expected_version)
        if task.session_id != safe.session_id:
            raise ValueError("checkpoint session does not own its task")
        session = db_rows.require_session(resources, connection, safe.session_id)
        previous = connection.execute(
            "SELECT payload_json FROM checkpoints WHERE task_id=?", (safe.task_id,)
        ).fetchone()
        payload = safe.model_dump(mode="json")
        if previous is not None:
            prior = json.loads(expand_checkpoint(connection, previous[0]))
            specified = checkpoint.model_fields_set | {"updated_at"}
            for name in specified:
                prior.pop(name, None)
            prior.update({name: value for name, value in payload.items() if name in specified})
            payload = prior
            safe = SessionCheckpoint.model_validate(
                {
                    key: value
                    for key, value in payload.items()
                    if key in SessionCheckpoint.model_fields
                }
            )
        validate_checkpoint_references(resources, connection, safe, session)
        connection.execute(
            """
            INSERT INTO checkpoints (task_id, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (safe.task_id, compact_checkpoint(connection, payload), safe.updated_at.isoformat()),
        )
        journal.journal(
            resources,
            connection,
            session,
            event_id=journal_event_id(
                "checkpoint.committed", safe.task_id, safe.updated_at.isoformat()
            ),
            event_type="checkpoint.committed",
            task_id=safe.task_id,
            data={"consumed_input_sequence": safe.consumed_input_sequence},
        )
        return safe


def get_session_checkpoint(resources: StoreResources, task_id: str) -> SessionCheckpoint:
    with connect(resources.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM checkpoints WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise TaskNotFoundError(f"checkpoint:{task_id}")
        expanded = json.loads(expand_checkpoint(connection, row["payload_json"]))
        runtime_only = (
            checkpoint_models.RuntimeCheckpoint.model_fields.keys()
            - SessionCheckpoint.model_fields.keys()
        )
        return codec._adapt_checkpoint_json(
            json.dumps({k: v for k, v in expanded.items() if k not in runtime_only}),
            SessionCheckpoint,
        )


def validate_checkpoint_references(
    resources: StoreResources,
    connection: sqlite3.Connection,
    checkpoint: SessionCheckpoint,
    session: Session,
) -> None:
    if checkpoint.event_sequence > session.event_sequence:
        raise ValueError("checkpoint event cursor is ahead of the session journal")
    max_turn_sequence = int(
        connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM turns WHERE session_id = ?",
            (session.id,),
        ).fetchone()[0]
    )
    if checkpoint.consumed_input_sequence > max_turn_sequence:
        raise ValueError("checkpoint input cursor is ahead of persisted turns")
    if checkpoint.turn_id is not None:
        turn = connection.execute(
            "SELECT session_id, task_id FROM turns WHERE id = ?", (checkpoint.turn_id,)
        ).fetchone()
        if (
            turn is None
            or turn["session_id"] != session.id
            or turn["task_id"] not in {None, checkpoint.task_id}
        ):
            raise ValueError("checkpoint turn is not part of its session/task")
    if len(checkpoint.pending_effect_ids) != len(set(checkpoint.pending_effect_ids)):
        raise ValueError("checkpoint pending Effect IDs must be unique")
    for effect_id in checkpoint.pending_effect_ids:
        row = connection.execute(
            "SELECT task_id FROM effects WHERE id = ?", (effect_id,)
        ).fetchone()
        if row is None or row["task_id"] != checkpoint.task_id:
            raise ValueError("checkpoint references an Effect outside its task")
    referenced_requests = set(checkpoint.accounted_provider_request_ids)
    if checkpoint.pending_provider_request_id is not None:
        referenced_requests.add(checkpoint.pending_provider_request_id)
    for request_id in referenced_requests:
        row = connection.execute(
            "SELECT task_id, status, response_json FROM provider_requests WHERE id = ?",
            (request_id,),
        ).fetchone()
        if row is None or row["task_id"] != checkpoint.task_id:
            raise ValueError("checkpoint references a provider request outside its task")
        if (
            request_id in checkpoint.accounted_provider_request_ids
            and row["response_json"] is None
            and not has_accounted_interruption(
                ProviderRequestStatus(row["status"]),
                db_rows.provider_attempts_for_request(resources, connection, request_id),
                checkpoint,
            )
        ):
            raise ValueError("checkpoint accounts for a provider request without a response")
        if (
            request_id == checkpoint.pending_provider_request_id
            and row["status"] == ProviderRequestStatus.INVALIDATED.value
        ):
            raise ValueError("checkpoint references an invalidated provider request")
    for attempt_id in checkpoint.accounted_provider_attempt_ids:
        row = connection.execute(
            """
            SELECT requests.task_id FROM provider_attempts AS attempts
            JOIN provider_requests AS requests ON requests.id = attempts.provider_request_id
            WHERE attempts.id = ?
            """,
            (attempt_id,),
        ).fetchone()
        if row is None or row["task_id"] != checkpoint.task_id:
            raise ValueError("checkpoint references a provider attempt outside its task")
