"""Session dialogue and input-watermark adapter.

history/pending read committed turns. consume invalidates an unfinished request,
appends presented input, saves the new watermark, then emits the event. The
coordinator chooses when consumption is allowed. Completion turns keep their
idempotent submission ID. Store writes keep their own transactions; lease and
commit errors propagate without announcing successful consumption.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from patchloop.context.presentation import (
    timestamp_label,
)
from patchloop.domain import (
    Task,
)
from patchloop.execution.runtime_contracts import ExecutionLease
from patchloop.execution.runtime_events import RuntimeEvents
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
from patchloop.session.models import Turn, TurnRole


class SessionInputStore(Protocol):
    def list_turns(self, session_id: str, *, after_sequence: int = 0) -> list[Turn]: ...

    def get_provider_request(self, request_id: str) -> ProviderRequestRecord: ...

    def invalidate_provider_request(
        self, request_id: str, *, lease_guard: LeaseGuard
    ) -> ProviderRequestRecord: ...

    def append_turn(self, turn: Turn, *, expected_version: int | None = None) -> Turn: ...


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
    ) -> tuple[RuntimeCheckpoint, list[ModelMessage]]:
        turns = self.pending(task, state.consumed_input_sequence)
        if not turns:
            return state, messages
        pending_request_id = state.pending_provider_request_id
        if self.state_store is not None and pending_request_id is not None:
            request = self.state_store.get_provider_request(pending_request_id)
            if request.status is not ProviderRequestStatus.COMPLETED:
                guard = self._lease.lease_guard()
                if guard is None:
                    raise LeaseLost(task.id)
                self.state_store.invalidate_provider_request(
                    pending_request_id,
                    lease_guard=guard,
                )
        updated_messages = list(messages)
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
        updated = state.model_copy(
            update={
                "messages": updated_messages,
                "consumed_input_sequence": turns[-1].sequence,
                "pending_provider_request_id": None,
            }
        )
        self._checkpoints.save_checkpoint(updated)
        self._emit(
            "input.consumed",
            task,
            {
                "from_sequence": state.consumed_input_sequence,
                "through_sequence": turns[-1].sequence,
                "turn_ids": [turn.id for turn in turns],
            },
        )
        return updated, updated_messages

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

    def append_completion_turn(self, task: Task, content: str) -> None:
        if self.state_store is None or task.session_id is None or not content.strip():
            return
        self.state_store.append_turn(
            Turn(
                session_id=task.session_id,
                task_id=task.id,
                role=TurnRole.ASSISTANT,
                content=content,
                client_submission_id=f"task-completion:{task.id}",
            )
        )
