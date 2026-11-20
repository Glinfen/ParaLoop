"""Advance-local values, with no services, I/O or persistent schema of their own.

RunReady preserves the Task returned by reconciliation. AdvanceFrame shares the
working checkpoint, StepProgress and clock origin across phases. ModelPhaseResult
carries a complete response and the window needed for step-end compression.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from patchloop.context import ContextWindow
from patchloop.domain import ErrorKind, Task
from patchloop.execution.models import PreparedStep
from patchloop.persistence.checkpoint_models import RuntimeCheckpoint
from patchloop.providers.base import ModelMessage, ToolSpec


@dataclass(frozen=True)
class RunReady:
    task: Task
    checkpoint: RuntimeCheckpoint
    restored_batch: bool


@dataclass
class AdvanceFrame:
    checkpoint: RuntimeCheckpoint
    progress: StepProgress
    started_monotonic: float


@dataclass(frozen=True)
class ModelPhaseResult:
    prepared: PreparedStep
    window: ContextWindow
    finalizing: bool


class PhaseFailure(Exception):
    """A step policy rejected further progress with a task-level failure reason."""

    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class ToolBatchInterrupted(RuntimeError):
    """The batch stopped before it could deliver another durable receipt."""


@dataclass
class StepProgress:
    """Advance-local progress; all persisted names retain their original meaning."""

    next_step_index: int
    messages: list[ModelMessage]
    tool_specifications: list[ToolSpec] | None = None
    previous_fingerprint: str | None = None
    repeated_actions: int = 0
    repeated_errors: dict[str, int] = field(default_factory=dict)
    tool_failures: int = 0
    elapsed_seconds: float = 0.0
    consumed_input_sequence: int = 0
    pending_effect_ids: list[str] = field(default_factory=list)
    pending_model_request_step: int | None = None
    pending_provider_request_id: str | None = None
