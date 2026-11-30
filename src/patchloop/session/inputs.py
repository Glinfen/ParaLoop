"""Project committed turns and next-step inbox entries at the input checkpoint."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Protocol

from patchloop.context.presentation import (
    timestamp_label,
)
from patchloop.domain import Task, ToolAdditionalContext, ToolResult, utc_now
from patchloop.events import RuntimeEvents, SessionEvent
from patchloop.execution.models import ExecutionLease
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import (
    LeaseGuard,
    LeaseLost,
    ProviderRequestRecord,
    ProviderRequestStatus,
)
from patchloop.providers.base import (
    ModelMessage,
)
from patchloop.security import UntrustedContentGuard
from patchloop.session.models import Turn, TurnRole


class SessionInputStore(Protocol):
    def get_tool_result(self, task_id: str, call_id: str) -> ToolResult | None: ...

    def pending_step_messages(self, task_id: str, step: int) -> list[SessionEvent]: ...

    def admitted_step_sources(
        self, task_id: str, step: int
    ) -> tuple[list[Turn], list[SessionEvent]]: ...

    def list_turns(self, session_id: str, *, after_sequence: int = 0) -> list[Turn]: ...

    def initial_dialogue(self, task: Task) -> tuple[list[Turn], int]: ...

    def get_provider_request(self, request_id: str) -> ProviderRequestRecord: ...

    def invalidate_provider_request(
        self, request_id: str, *, lease_guard: LeaseGuard
    ) -> ProviderRequestRecord: ...


class CheckpointSavePort(Protocol):
    def save_checkpoint(self, checkpoint: RuntimeCheckpoint) -> None: ...


def _tool_context_message(
    receipt: ToolResult, entries: list[ToolAdditionalContext], paired: ModelMessage | None
) -> ModelMessage:
    guard = UntrustedContentGuard()
    contexts = [
        {"source": entry.source, "content": guard.inspect(entry.content).safe_text}
        for entry in entries
    ]
    if paired is None:
        # Compaction may have removed the original pair. Keep the source and call
        # ID on a data block without adding a second function result.
        data = {
            "type": "untrusted_tool_context",
            "call_id": receipt.call_id,
            "tool_name": receipt.tool_name,
            "additional_contexts": contexts,
        }
        return ModelMessage(role="tool_context", content=json.dumps(data, ensure_ascii=False))
    try:
        observation = json.loads(paired.content)
    except ValueError:
        observation = None
    if not isinstance(observation, dict) or observation.get("call_id") != receipt.call_id:
        observation = {
            "tool_name": receipt.tool_name,
            "call_id": receipt.call_id,
            "output": paired.content,
        }
    observation["additional_contexts"] = contexts
    return paired.model_copy(
        update={
            "content": json.dumps(observation, ensure_ascii=False, separators=(",", ":")),
        }
    )


class SessionInputService:
    def __init__(
        self,
        store: SessionInputStore | None,
        *,
        lease: ExecutionLease,
        events: RuntimeEvents,
        append_messages: Callable[[Task, list[ModelMessage], list[ModelMessage]], None],
        checkpoints: CheckpointSavePort,
        account_interrupted: Callable[[RuntimeCheckpoint, str], RuntimeCheckpoint],
    ) -> None:
        self.state_store = store
        self._lease = lease
        self._emit = events
        self._append_messages = append_messages
        self._checkpoints = checkpoints
        self._account_interrupted = account_interrupted

    def pending(self, task: Task, after_sequence: int) -> list[Turn]:
        if self.state_store is None or task.session_id is None:
            return []
        return self.state_store.list_turns(task.session_id, after_sequence=after_sequence)

    def consume(
        self,
        task: Task,
        state: RuntimeCheckpoint,
        messages: list[ModelMessage],
        *,
        observations: Sequence[SessionEvent] = (),
    ) -> tuple[RuntimeCheckpoint, list[ModelMessage]]:
        if self.state_store is None or task.session_id is None:
            return state, messages
        turns = self.pending(task, state.consumed_input_sequence)
        extras = self.state_store.pending_step_messages(task.id, state.next_step_index)
        extras.extend(observations)
        if not turns and not extras:
            return state, messages
        pending_request_id = state.pending_provider_request_id
        if turns and pending_request_id is not None:
            try:
                request = self.state_store.get_provider_request(pending_request_id)
            except KeyError:
                # The checkpoint can commit before the request is registered.
                request = None
            if request is not None and request.response is not None:
                return state, messages
            if request is not None and request.status is ProviderRequestStatus.PENDING:
                guard = self._lease.lease_guard()
                if guard is None:
                    raise LeaseLost(task.id)
                self.state_store.invalidate_provider_request(
                    pending_request_id,
                    lease_guard=guard,
                )
            if request is not None:
                state = self._account_interrupted(state, pending_request_id)
        updated_messages = list(messages)
        # A previously submitted prefix is immutable. Ordinarily the just-completed
        # batch is in its suffix and the extra data belongs on that exact tool reply.
        prefix = state.append_only_state
        frozen_count = prefix.last_submitted_message_count if prefix else 0
        tool_positions = {
            message.tool_call_id: index
            for index, message in enumerate(messages)
            if index >= frozen_count and message.role == "tool"
        }
        self._project_inputs(task, updated_messages, turns, extras, tool_positions)
        updated = state.model_copy(
            update={
                "messages": updated_messages,
                "consumed_input_sequence": turns[-1].sequence
                if turns
                else state.consumed_input_sequence,
                "admitting_event_ids": tuple(e.id for e in extras),
                "pending_provider_request_id": None,
                "updated_at": utc_now(),
            }
        )
        self._checkpoints.save_checkpoint(updated)
        self._emit(
            "input.consumed",
            task,
            {
                "from_sequence": state.consumed_input_sequence,
                "through_sequence": updated.consumed_input_sequence,
                "turn_ids": [turn.id for turn in turns],
            },
        )
        return updated.model_copy(update={"admitting_event_ids": ()}), updated_messages

    def required_window_inputs(self, task: Task, step: int) -> list[ModelMessage]:
        if self.state_store is None or task.session_id is None:
            return []
        turns, extras = self.state_store.admitted_step_sources(task.id, step)
        messages: list[ModelMessage] = []
        self._project_inputs(task, messages, turns, extras, {})
        return messages

    def _project_inputs(
        self,
        task: Task,
        updated_messages: list[ModelMessage],
        turns: list[Turn],
        extras: list[SessionEvent],
        tool_positions: dict[str | None, int],
    ) -> None:
        assert self.state_store is not None
        ordinals: dict[str, list[int]] = {}
        for event in extras:
            if event.type == "inbox/queued":
                ordinals.setdefault(event.data["call_id"], []).append(event.data["ordinal"])
        for event in extras:
            data = event.data
            if event.type == "inbox/queued":
                call_id = data["call_id"]
                indices = ordinals.pop(call_id, None)
                if indices is None:
                    continue
                receipt = self.state_store.get_tool_result(task.id, call_id)
                if receipt is None:
                    raise ValueError("missing tool receipt for queued context")
                position = tool_positions.get(receipt.call_id)
                message = _tool_context_message(
                    receipt,
                    [receipt.additional_contexts[i] for i in indices],
                    updated_messages[position] if position is not None else None,
                )
                if position is not None:
                    updated_messages[position] = message
                    continue
            elif event.type in {"developer/message", "assistant/message"}:
                message = ModelMessage(
                    role="assistant" if data.get("interrupted") else "developer",
                    content=data["content"],
                )
            else:
                # Older checkpoints can reference structured observations with no text field.
                content = data.get("content") or json.dumps(
                    {"type": event.type, "data": data}, ensure_ascii=False
                )
                message = ModelMessage(
                    role="tool_context", content=UntrustedContentGuard().inspect(content).safe_text
                )
            self._append_messages(task, updated_messages, [message])
        self._append_messages(
            task,
            updated_messages,
            [
                ModelMessage(
                    role="user",
                    content=self.present_user_content(task, turn.content, turn.created_at),
                )
                for turn in turns
                if turn.role is TurnRole.USER and turn.task_id in {None, task.id}
            ],
        )

    def history(self, task: Task) -> tuple[list[ModelMessage], int]:
        if self.state_store is None or task.session_id is None:
            return [], 0
        turns, through_sequence = self.state_store.initial_dialogue(task)
        messages = [
            ModelMessage(
                role=turn.role.value,
                content=(
                    self.present_user_content(task, turn.content, turn.created_at)
                    if turn.role is TurnRole.USER
                    else turn.content
                ),
            )
            for turn in turns
            if turn.role in {TurnRole.USER, TurnRole.ASSISTANT}
        ]
        return messages, through_sequence

    @staticmethod
    def present_user_content(task: Task, content: str, created_at: object) -> str:
        features = task.execution.context_features
        if task.execution.append_only_optimization != "layered_v1" or (
            features is None or not features.message_timestamps
        ):
            return content

        if not isinstance(created_at, datetime):
            raise TypeError("user message timestamp must be a datetime")
        return f"{timestamp_label(created_at)}\n{content}"
