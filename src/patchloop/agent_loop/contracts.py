"""Advance-local values, with no services, I/O or persistent schema of their own.

RunReady preserves the Task returned by reconciliation. AdvanceFrame shares the
working checkpoint, StepProgress and clock origin across phases. ModelPhaseResult
carries a complete response and the window needed for step-end compression.
"""

from dataclasses import dataclass

from patchloop.context import ContextWindow
from patchloop.domain import Task
from patchloop.execution.runtime_contracts import PreparedStep, StepProgress
from patchloop.persistence.checkpoint_models import RuntimeCheckpoint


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
