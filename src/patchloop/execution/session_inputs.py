"""Project committed turns and next-step inbox entries at the input checkpoint."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Protocol

from patchloop.context.presentation import (
    timestamp_label,
)
from patchloop.domain import (
    Task,
    ToolResult,
)
from patchloop.events import SessionEvent
from patchloop.execution.runtime_contracts import ExecutionLease
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import (
    ExpiredObservation,
    LeaseGuard,
    LeaseLost,
    ProviderRequestRecord,
    ProviderRequestStatus,
)
from patchloop.providers.base import (
    ModelMessage,
)
from patchloop.session.models import Turn, TurnRole


class SessionInputStore(Protocol):
    def get_tool_result(self, task_id: str, call_id: str) -> ToolResult | None: ...

    def pending_step_messages(self, task_id: str, step: int) -> list[SessionEvent]: ...

    def list_turns(self, session_id: str, *, after_sequence: int = 0) -> list[Turn]: ...

    def get_provider_request(self, request_id: str) -> ProviderRequestRecord: ...

    def invalidate_provider_request(
        self, request_id: str, *, lease_guard: LeaseGuard
    ) -> ProviderRequestRecord: ...


class CheckpointSavePort(Protocol):
    def save_checkpoint(self, checkpoint: RuntimeCheckpoint) -> None: ...


class SessionInputService:
    def __init__(
        self,
        store: SessionInputStore | None,
        *,
        lease: ExecutionLease,
        events: RuntimeEvents,
        append_messages: Callable[[Task, list[ModelMessage], list[ModelMessage]], None],
        checkpoints: CheckpointSavePort,
    ) -> None:
        self.state_store = store
        self._lease = lease
        self._emit = events
        self._append_messages = append_messages
        self._checkpoints = checkpoints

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
        observations: Sequence[tuple[SessionEvent, str]] = (),
    ) -> tuple[RuntimeCheckpoint, list[ModelMessage]]:
        if self.state_store is None or task.session_id is None:
            return state, messages
        turns = self.pending(task, state.consumed_input_sequence)
        extras = self.state_store.pending_step_messages(task.id, state.next_step_index)
        if not turns and not extras and not observations:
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
        updated_messages = list(messages)
        for event in extras:
            data = event.data
            if event.type == "inbox/queued":
                receipt = self.state_store.get_tool_result(task.id, data["call_id"])
                if receipt is None:
                    raise ValueError("missing tool receipt for queued context")
                item = receipt.additional_contexts[data["ordinal"]]
                message = ModelMessage(
                    role="user", content=f"[{item.source} · {receipt.tool_name}] {item.content}"
                )
            else:
                message = ModelMessage(
                    role="assistant" if data.get("interrupted") else "developer",
                    content=data["content"],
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
        if observations:
            self._append_messages(
                task,
                updated_messages,
                [ModelMessage(role="user", content=content) for _, content in observations],
            )
        updated = state.model_copy(
            update={
                "messages": updated_messages,
                "consumed_input_sequence": turns[-1].sequence
                if turns
                else state.consumed_input_sequence,
                "admitting_event_ids": tuple(e.id for e in extras)
                + tuple(e.id for e, _ in observations),
                "pending_provider_request_id": None,
            }
        )
        try:
            self._checkpoints.save_checkpoint(updated)
        except ExpiredObservation as exc:
            remaining = [(e, body) for e, body in observations if e.id != exc.event_id]
            if len(remaining) == len(observations):
                raise
            # The transaction rolled back all admissions. Rebuild from the original
            # messages so a withdrawn advisory cannot leak into a provider request.
            return self.consume(task, state, messages, observations=remaining)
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

    def history(self, task: Task) -> tuple[list[ModelMessage], int]:
        if self.state_store is None or task.session_id is None:
            return [], 0
        turns = self.state_store.list_turns(task.session_id)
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
        return messages, (turns[-1].sequence if turns else 0)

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
