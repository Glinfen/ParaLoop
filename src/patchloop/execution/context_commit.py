"""Execution-side adapter for context-only checkpoint publication."""

from collections.abc import Callable

from patchloop.context.runtime_contracts import ContextRuntimeSnapshot
from patchloop.domain import utc_now
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.persistence import RuntimeCheckpoint


class ContextCommitAdapter:
    """Merge into the latest advance checkpoint without exposing it to context.

    Runtime supplies its existing checkpoint persistence operation, so lease and
    publication validation remain inside the same store transaction. A failed
    save never becomes the next merge base.
    """

    def __init__(
        self,
        base: RuntimeCheckpoint,
        *,
        save: Callable[[RuntimeCheckpoint], None],
        load: Callable[[], RuntimeCheckpoint],
        accounting: Callable[[], ModelAccountingState],
        has_new_input: Callable[[int], bool],
        refresh_execution: Callable[[RuntimeCheckpoint], RuntimeCheckpoint] | None = None,
    ) -> None:
        self._base = base.model_copy(deep=True)
        self._save = save
        self._load = load
        self._accounting = accounting
        self._has_new_input = has_new_input
        self._refresh_execution = refresh_execution

    def accept_committed(self, checkpoint: RuntimeCheckpoint) -> None:
        """Called by execution only after its checkpoint commit succeeds."""
        if checkpoint.task_id != self._base.task_id:
            raise ValueError("context commit cannot switch tasks")
        self._base = checkpoint.model_copy(deep=True)

    @property
    def checkpoint(self) -> RuntimeCheckpoint:
        """Execution-only view, intentionally absent from ContextCommitPort."""
        return self._base.model_copy(deep=True)

    def save_context(
        self,
        snapshot: ContextRuntimeSnapshot,
        *,
        elapsed_seconds: float,
    ) -> ContextRuntimeSnapshot:
        base = (
            self._base
            if self._refresh_execution is None
            else self._refresh_execution(self._base.model_copy(deep=True))
        )
        updated = RuntimeCheckpoint.model_validate(
            {
                **base.model_dump(),
                **ContextRuntimeSnapshot.from_checkpoint_fields(
                    snapshot.checkpoint_fields()
                ).checkpoint_fields(),
                **self._accounting().checkpoint_fields(),
                "elapsed_seconds": max(base.elapsed_seconds, elapsed_seconds),
                "updated_at": utc_now(),
            }
        )
        self._save(updated)
        self.accept_committed(updated)
        return ContextRuntimeSnapshot.from_checkpoint_fields(updated.model_dump())

    def load_context(self) -> ContextRuntimeSnapshot:
        committed = self._load()
        self.accept_committed(committed)
        return ContextRuntimeSnapshot.from_checkpoint_fields(committed.model_dump())

    def has_new_input(self, after_sequence: int) -> bool:
        return self._has_new_input(after_sequence)
