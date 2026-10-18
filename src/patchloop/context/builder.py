"""Pure selection and publication preview for the layered context protocol."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from typing import Literal

from patchloop.context.engine import ContextEngine
from patchloop.context.models import (
    ContextBuildResult,
    ContextPublicationSnapshot,
    ExecutionStateV1,
    LayeredBudgetDecision,
    LayerTokenBill,
)
from patchloop.context.presentation import semantic_hash
from patchloop.memory.notes import TaskNoteContentV1, note_display, note_index_entry
from patchloop.providers.base import ModelMessage, ProviderRequest, ProviderRequestPurpose, ToolSpec
from patchloop.providers.context_budget import (
    WindowBudgetSnapshot,
    admit_context,
    context_safety_units,
)
from patchloop.providers.contracts import ProviderBinding

CONTEXT_PREFIX = "PATCHLOOP_CONTEXT_V1\n"


def context_block(
    kind: str, epoch_id: str, revision: int, payload: dict[str, object]
) -> ModelMessage:
    content_hash = semantic_hash(payload)
    envelope = {
        "kind": kind,
        "epoch_id": epoch_id,
        "revision": revision,
        "content_hash": content_hash,
        "payload": payload,
    }
    return ModelMessage(
        role="user",
        content=CONTEXT_PREFIX
        + json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )


def parse_context_block(message: ModelMessage) -> dict[str, object] | None:
    if message.role != "user" or not message.content.startswith(CONTEXT_PREFIX):
        return None
    try:
        value = json.loads(message.content[len(CONTEXT_PREFIX) :])
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict) or value.get("kind") not in {
        "execution_state",
        "task_notes",
        "environment",
        "summary",
    }:
        return None
    return value


class ContextBuilder:
    """Select bounded layer messages without Provider or database side effects."""

    def __init__(
        self,
        *,
        ordinary_limit: int,
        state_cap: int = 512,
        summary_cap: int = 1_024,
        stale_ratio: float = 0.20,
        provider_binding: ProviderBinding | None = None,
        max_output_tokens: int | None = None,
        reserved_guard_units: int = 0,
        window_budget: WindowBudgetSnapshot | None = None,
        todo_policy: str = "legacy_v1",
        task_notes_policy: str = "legacy_v1",
        soft_trigger: bool = True,
    ) -> None:
        if ordinary_limit <= 0 or state_cap < 128 or summary_cap < 128 or not 0 < stale_ratio < 1:
            raise ValueError("invalid layered context budget parameters")
        self.window_budget = window_budget
        self.ordinary_limit = ordinary_limit
        self.state_cap = state_cap
        self.summary_cap = summary_cap
        self.stale_ratio = stale_ratio
        self.provider_binding = provider_binding
        self.max_output_tokens = max_output_tokens
        self.reserved_guard_units = reserved_guard_units
        self.todo_policy = todo_policy
        self.task_notes_policy = task_notes_policy
        self.soft_trigger = soft_trigger

    def _fits(self, messages: Sequence[ModelMessage], tools: Sequence[ToolSpec]) -> bool:
        if self.provider_binding is None:
            return (
                ContextEngine.estimate_messages(list(messages))
                + ContextEngine.estimate_tools(list(tools))
                <= self.ordinary_limit
            )
        return admit_context(
            ProviderRequest(
                request_id="candidate",
                task_id="candidate",
                step_index=0,
                purpose=ProviderRequestPurpose.AGENT_STEP,
                messages=tuple(messages),
                tools=tuple(tools),
                max_output_tokens=self.max_output_tokens,
            ),
            self.provider_binding,
            task_input_limit=self.ordinary_limit if self.window_budget is None else None,
            request_input_limit=self.ordinary_limit if self.window_budget is not None else None,
            safety_units=context_safety_units(self.provider_binding) + self.reserved_guard_units,
        ).fits

    def build(
        self,
        *,
        epoch_id: str,
        messages: Sequence[ModelMessage],
        tools: Sequence[ToolSpec],
        state: ExecutionStateV1,
        notes: Sequence[TaskNoteContentV1] = (),
        publication: ContextPublicationSnapshot | None = None,
        environment: dict[str, object] | None = None,
        summary: str | None = None,
        omit_note_bodies: bool = False,
    ) -> ContextBuildResult:
        old = publication if publication is not None and publication.epoch_id == epoch_id else None
        base = list(messages)
        indices = [] if old is None else list(old.message_indices)
        hashes = {} if old is None else dict(old.layer_hashes)
        revisions = {} if old is None else dict(old.layer_revisions)
        exposed = {} if old is None else dict(old.exposed_note_revisions)
        selected: list[str] = []
        omitted: list[str] = []
        new_messages: list[ModelMessage] = []
        tool_tokens = ContextEngine.estimate_tools(list(tools))
        base_tokens = ContextEngine.estimate_messages(base) + tool_tokens

        state_payload = state.model_dump(mode="json")
        if self.todo_policy == "adaptive_v1":
            state_payload.pop("goal_label", None)
            state_payload.pop("goal_ref", None)
            state_payload["verification"] = {
                key: value
                for key, value in state_payload["verification"].items()
                if key in {"status", "freshness", "evidence_refs"}
            }
        state_message = context_block(
            "execution_state",
            epoch_id,
            revisions.get("execution_state", 0) + 1,
            state_payload,
        )
        if ContextEngine.estimate_message(state_message) > self.state_cap:
            state_payload["active_todos"] = [
                {**item, "description": None} for item in state_payload["active_todos"]
            ]
            state_payload["goal_label"] = None
            state_message = context_block(
                "execution_state",
                epoch_id,
                revisions.get("execution_state", 0) + 1,
                state_payload,
            )
        state_tokens = ContextEngine.estimate_message(state_message)
        state_hash = semantic_hash(state_payload)
        if state_tokens > self.state_cap:
            return self._pause(
                epoch_id, base, old, tool_tokens, base_tokens, "mandatory_state_limit_exceeded"
            )
        state_added = False
        if hashes.get("execution_state") != state_hash:
            if not (
                self.todo_policy == "adaptive_v1"
                and self._state_receipt_visible(base, old, state_payload)
            ):
                new_messages.append(state_message)
                state_added = True
            hashes["execution_state"] = state_hash
            revisions["execution_state"] = revisions.get("execution_state", 0) + 1

        optional_budget = max(
            0, self.ordinary_limit - base_tokens - ContextEngine.estimate_messages(new_messages)
        )
        note_budget = min(2_048, math.floor(self.ordinary_limit * 0.10), optional_budget)
        on_demand = self.task_notes_policy == "on_demand_v1"
        if on_demand:
            read_revisions = self._read_note_revisions(base)
            for note in notes:
                revision = read_revisions.get(note.note_id, 0)
                if exposed.get(note.note_id, 0) < revision <= note.revision:
                    exposed[note.note_id] = revision
                    if revision == note.revision:
                        hashes[f"note:{note.note_id}"] = semantic_hash(note_display(note))
                        revisions[f"note:{note.note_id}"] = revision
        catalog_hash = semantic_hash([note_index_entry(note) for note in notes])
        catalog_changed = hashes.get("note_catalog") != catalog_hash
        note_tokens = 0
        ordered_notes = sorted(
            notes,
            key=lambda note: (
                0
                if on_demand and note.note_id in exposed and exposed[note.note_id] != note.revision
                else 1,
                0
                if note.related_todo_ids
                and any(todo.id in note.related_todo_ids for todo in state.active_todos)
                else 1,
                -note.revision,
                -note.created_at.timestamp() if on_demand else 0,
                note.note_id,
            ),
        )
        for note in ordered_notes:
            old_revision = exposed.get(note.note_id)
            if note.archived and old_revision is None:
                continue
            if old_revision == note.revision:
                continue
            payload = note_display(note) if on_demand else note.model_dump(mode="json")
            if self._note_revision_visible(base, note):
                exposed[note.note_id] = note.revision
                hashes[f"note:{note.note_id}"] = semantic_hash(payload)
                revisions[f"note:{note.note_id}"] = note.revision
                selected.append(note.ref)
                continue
            if on_demand and old_revision is None and not catalog_changed:
                omitted.append(note.ref)
                continue
            message = context_block("task_notes", epoch_id, note.revision, payload)
            cost = ContextEngine.estimate_message(message)
            if (
                not note.archived
                and not omit_note_bodies
                and (not on_demand or (old is None and old_revision is None and cost <= 360))
                and note_tokens + cost <= note_budget
                and self._fits([*base, *new_messages, message], tools)
            ):
                new_messages.append(message)
                note_tokens += cost
                selected.append(note.ref)
                exposed[note.note_id] = note.revision
                hashes[f"note:{note.note_id}"] = semantic_hash(payload)
                revisions[f"note:{note.note_id}"] = note.revision
            elif old_revision is not None or omit_note_bodies or on_demand:
                notice_payload: dict[str, object] = {
                    "note_id": note.note_id,
                    "revision": note.revision,
                    "validity": note.validity,
                    "archived": note.archived,
                    "ref": note.ref,
                    "body_omitted": True,
                }
                if on_demand:
                    notice_payload.update(note_index_entry(note))
                notice = context_block("task_notes", epoch_id, note.revision, notice_payload)
                notice_cost = ContextEngine.estimate_message(notice)
                if (
                    on_demand
                    and old_revision is None
                    and (
                        note_tokens + notice_cost + 160 > note_budget
                        or not self._fits([*base, *new_messages, notice], tools)
                    )
                ):
                    omitted.append(note.ref)
                    continue
                if note_tokens + notice_cost > optional_budget:
                    stopped = self._pause(
                        epoch_id,
                        base,
                        old,
                        tool_tokens,
                        base_tokens,
                        "note_invalidation_limit_exceeded",
                    )
                    if on_demand and old is not None:
                        return stopped.model_copy(
                            update={
                                "decision": stopped.decision.model_copy(update={"action": "rebase"})
                            }
                        )
                    return stopped
                new_messages.append(notice)
                note_tokens += notice_cost
                exposed[note.note_id] = note.revision
                hashes[f"note:{note.note_id}"] = semantic_hash(notice_payload)
                revisions[f"note:{note.note_id}"] = note.revision
                omitted.append(note.ref)
            else:
                omitted.append(note.ref)

        if on_demand and catalog_changed:
            hidden_count = sum(
                not n.archived and exposed.get(n.note_id) != n.revision for n in notes
            )
            if hidden_count:
                catalog_payload: dict[str, object] = {
                    "ref": "notes:current",
                    "omitted_count": hidden_count,
                    "body_omitted": True,
                    "instruction": "read_history for the current paginated note index",
                }
                catalog = context_block(
                    "task_notes", epoch_id, revisions.get("note_catalog", 0) + 1, catalog_payload
                )
                cost = ContextEngine.estimate_message(catalog)
                if note_tokens + cost <= note_budget and self._fits(
                    [*base, *new_messages, catalog], tools
                ):
                    new_messages.append(catalog)
                    note_tokens += cost
                    hashes["note_catalog_message"] = semantic_hash(catalog_payload)
                    revisions["note_catalog"] = revisions.get("note_catalog", 0) + 1
            hashes["note_catalog"] = catalog_hash

        environment_tokens = 0
        if environment is not None:
            env_hash = semantic_hash(environment)
            if hashes.get("environment") != env_hash:
                candidate = context_block(
                    "environment",
                    epoch_id,
                    revisions.get("environment", 0) + 1,
                    environment,
                )
                environment_tokens = ContextEngine.estimate_message(candidate)
                if (
                    environment_tokens <= 256
                    and self._fits([*base, *new_messages, candidate], tools)
                    and (
                        base_tokens
                        + ContextEngine.estimate_messages(new_messages)
                        + environment_tokens
                        <= self.ordinary_limit
                    )
                ):
                    new_messages.insert(0, candidate)
                    hashes["environment"] = env_hash
                    revisions["environment"] = revisions.get("environment", 0) + 1
                else:
                    environment_tokens = 0
                    omitted.append("environment")

        summary_tokens = 0
        if summary is not None:
            summary_hash = semantic_hash({"text": summary})
            if hashes.get("summary") != summary_hash:
                candidate = context_block(
                    "summary",
                    epoch_id,
                    revisions.get("summary", 0) + 1,
                    {"text": summary},
                )
                summary_tokens = ContextEngine.estimate_message(candidate)
                if (
                    summary_tokens > self.summary_cap
                    or not self._fits([*base, *new_messages, candidate], tools)
                    or (
                        base_tokens + ContextEngine.estimate_messages(new_messages) + summary_tokens
                        > self.ordinary_limit
                    )
                ):
                    return self._pause(
                        epoch_id, base, old, tool_tokens, base_tokens, "summary_space_unavailable"
                    )
                new_messages.insert(0, candidate)
                hashes["summary"] = summary_hash
                revisions["summary"] = revisions.get("summary", 0) + 1

        new_messages.sort(
            key=lambda message: (
                1 if (parse_context_block(message) or {}).get("kind") == "execution_state" else 0
            )
        )
        candidate_messages = [*base, *new_messages]
        candidate_tokens = ContextEngine.estimate_messages(candidate_messages) + tool_tokens
        stale_tokens = self._stale_tokens(base, old, hashes)
        stale_limit = min(4_096, math.floor(self.ordinary_limit * self.stale_ratio))
        action: Literal["continue", "rebase", "compact", "pause"] = "continue"
        reason = "within_budget"
        if not self._fits(candidate_messages, tools):
            if old is not None and old.message_indices:
                action, reason = "rebase", "ordinary_input_limit_exceeded"
            elif len(base) > 2:
                action, reason = "compact", "ordinary_input_limit_exceeded"
            else:
                action, reason = "pause", "mandatory_context_limit_exceeded"
        elif stale_tokens >= stale_limit and stale_limit > 0:
            action, reason = "rebase", "stale_publication_maintenance_limit"
        elif self.soft_trigger and candidate_tokens >= math.floor(self.ordinary_limit * 0.95):
            action, reason = "compact", "soft_context_limit"
        next_indices = [*indices, *range(len(base), len(candidate_messages))]
        snapshot = ContextPublicationSnapshot(
            epoch_id=epoch_id,
            message_indices=next_indices,
            layer_hashes=hashes,
            layer_revisions=revisions,
            exposed_note_revisions=exposed,
            compaction_cursor=0 if old is None else old.compaction_cursor,
            selected_tier=None if old is None else old.selected_tier,
            summary_limit_local_units=None if old is None else old.summary_limit_local_units,
            accepted_response_ref=None if old is None else old.accepted_response_ref,
        )
        return ContextBuildResult(
            messages=candidate_messages,
            token_bill=LayerTokenBill(
                mandatory=base_tokens,
                execution_state=state_tokens if state_added else 0,
                task_notes=note_tokens,
                environment=environment_tokens,
                summary=summary_tokens,
                stale_publications=stale_tokens,
                tool_specs=tool_tokens,
            ),
            publication=snapshot,
            selected_refs=selected,
            omitted_refs=omitted,
            decision=LayeredBudgetDecision(
                action=action,
                reason=reason,
                candidate_input_tokens=candidate_tokens,
                ordinary_limit=self.ordinary_limit,
            ),
        )

    @staticmethod
    def _state_receipt_visible(
        messages: list[ModelMessage],
        publication: ContextPublicationSnapshot | None,
        payload: dict[str, object],
    ) -> bool:
        if publication is None:
            return False
        prior = next(
            (
                parse_context_block(messages[i])
                for i in reversed(publication.message_indices)
                if (parse_context_block(messages[i]) or {}).get("kind") == "execution_state"
            ),
            None,
        )
        prior_payload = None if prior is None else prior.get("payload")
        if not isinstance(prior_payload, dict):
            return False
        plan_fields = {
            "active_todos",
            "omitted_todo_count",
            "plan_ref",
            "plan_revision",
            "current_step",
        }
        if {k: v for k, v in prior_payload.items() if k not in plan_fields} != {
            k: v for k, v in payload.items() if k not in plan_fields
        }:
            return False
        calls = {
            c.id
            for m in messages
            for c in m.tool_calls
            if c.name in {"rewrite_todo_list", "update_todo_status"}
        }
        for message in reversed(messages):
            if message.role != "tool" or message.tool_call_id not in calls:
                continue
            try:
                result = json.loads(message.content)
                result = result.get("result", result)
                if result.get("success") is False:
                    continue
                result = result.get("output") if result.get("output") is not None else result
                if isinstance(result, str):
                    result = json.loads(result)
                if result.get("revision") == payload.get("plan_revision") and result.get(
                    "plan_ref"
                ) == payload.get("plan_ref"):
                    return True
            except (ValueError, TypeError, AttributeError):
                continue
        return False

    def build_checkpoint(
        self,
        *,
        epoch_id: str,
        root: Sequence[ModelMessage],
        user_messages: Sequence[ModelMessage],
        recent: Sequence[ModelMessage],
        suffix: Sequence[ModelMessage],
        tools: Sequence[ToolSpec],
        state: ExecutionStateV1,
        notes: Sequence[TaskNoteContentV1],
        environment: dict[str, object] | None,
        summary: str,
        omit_note_bodies: bool = False,
    ) -> ContextBuildResult:
        """Build with the usual selection rules, then place the identified summary."""
        base = [*root, *user_messages, *recent, *suffix]
        result = self.build(
            epoch_id=epoch_id,
            messages=base,
            tools=tools,
            state=state,
            notes=notes,
            environment=environment,
            summary=summary,
            omit_note_bodies=omit_note_bodies,
        )
        indices = result.publication.message_indices
        summary_index = next(
            (
                i
                for i in indices
                if (parse_context_block(result.messages[i]) or {}).get("kind") == "summary"
            ),
            None,
        )
        if summary_index is None:
            return result
        order = list(range(len(result.messages)))
        order.remove(summary_index)
        order.insert(len(root) + len(user_messages), summary_index)
        positions = {old: new for new, old in enumerate(order)}
        messages = [result.messages[i] for i in order]
        ContextEngine._validate_tool_groups(messages)
        return result.model_copy(
            update={
                "messages": messages,
                "publication": result.publication.model_copy(
                    update={
                        "message_indices": sorted(positions[i] for i in indices),
                    }
                ),
                "token_bill": result.token_bill.model_copy(
                    update={
                        "recent_history": ContextEngine.estimate_messages(list(recent)),
                    }
                ),
            }
        )

    @staticmethod
    def _read_note_revisions(messages: list[ModelMessage]) -> dict[str, int]:
        """Nonempty visible pages create notification obligations, not proof of a full read."""
        calls = {
            call.id: call
            for message in messages
            if message.role == "assistant"
            for call in message.tool_calls
            if call.name == "read_history"
        }
        revisions: dict[str, int] = {}
        for message in messages:
            if message.role != "tool" or message.tool_call_id not in calls:
                continue
            ref = calls[message.tool_call_id].arguments.get("ref")
            match = (
                re.fullmatch(r"note:([A-Za-z0-9-]+):([0-9]+)", ref)
                if isinstance(ref, str)
                else None
            )
            if match is None:
                continue
            try:
                envelope = json.loads(message.content)
                result = envelope.get("result", envelope)
                if (
                    not isinstance(result, dict)
                    or result.get("success") is not True
                    or result.get("output_truncated") is True
                ):
                    continue
                page = result.get("output")
                if isinstance(page, str):
                    page = json.loads(page)
            except (ValueError, TypeError, AttributeError):
                continue
            if (
                not isinstance(page, dict)
                or page.get("ref") != ref
                or page.get("kind") != "note_revision"
                or not isinstance(page.get("content"), str)
                or not page["content"]
            ):
                continue
            note_id, revision_text = match.groups()
            revision = int(revision_text)
            revisions[note_id] = max(revisions.get(note_id, 0), revision)
        return revisions

    @staticmethod
    def _note_revision_visible(messages: list[ModelMessage], note: TaskNoteContentV1) -> bool:
        calls = {
            call.id: call
            for message in messages
            if message.role == "assistant"
            for call in message.tool_calls
            if call.name == "write_task_note"
        }
        for message in messages:
            if message.role != "tool" or message.tool_call_id not in calls:
                continue
            arguments = calls[message.tool_call_id].arguments
            if (
                arguments.get("text") != note.text
                or arguments.get("kind", "observation") != note.kind
                or bool(arguments.get("archive", False)) != note.archived
            ):
                continue
            try:
                envelope = json.loads(message.content)
                result = envelope.get("result", envelope)
                if isinstance(result, dict) and isinstance(result.get("output"), dict):
                    result = result["output"]
                if isinstance(result, dict) and isinstance(result.get("output"), str):
                    result = json.loads(result["output"])
                if isinstance(result, str):
                    result = json.loads(result)
            except (ValueError, TypeError, AttributeError):
                continue
            if isinstance(result, dict) and (
                result.get("note_id") == note.note_id and result.get("revision") == note.revision
            ):
                return True
        return False

    @staticmethod
    def _stale_tokens(
        messages: list[ModelMessage],
        publication: ContextPublicationSnapshot | None,
        current_hashes: dict[str, str],
    ) -> int:
        if publication is None:
            return 0
        total = 0
        for index in publication.message_indices:
            if index >= len(messages):
                continue
            block = parse_context_block(messages[index])
            if block is None:
                continue
            payload = block.get("payload")
            layer = str(block["kind"])
            if layer == "task_notes" and isinstance(payload, dict):
                layer = (
                    "note_catalog_message"
                    if payload.get("ref") == "notes:current"
                    else f"note:{payload.get('note_id')}"
                )
            if current_hashes.get(layer) != block.get("content_hash"):
                total += ContextEngine.estimate_message(messages[index])
        return total

    def _pause(
        self,
        epoch_id: str,
        messages: list[ModelMessage],
        publication: ContextPublicationSnapshot | None,
        tool_tokens: int,
        candidate_tokens: int,
        reason: str,
    ) -> ContextBuildResult:
        return ContextBuildResult(
            messages=messages,
            token_bill=LayerTokenBill(mandatory=candidate_tokens, tool_specs=tool_tokens),
            publication=publication or ContextPublicationSnapshot(epoch_id=epoch_id),
            decision=LayeredBudgetDecision(
                action="pause",
                reason=reason,
                candidate_input_tokens=candidate_tokens,
                ordinary_limit=self.ordinary_limit,
            ),
        )
