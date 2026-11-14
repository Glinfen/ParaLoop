"""In-memory execution boundary values; never a replacement checkpoint schema.

Receipts identify results returned after commit/replay (or the existing no-store
path). The lease port supplies only fencing capabilities; state remains in its
owner. No transactions, I/O or task transitions are performed here.
"""

from dataclasses import dataclass, field
from typing import Protocol

from patchloop.domain import AgentStep, ErrorKind, Plan, ToolResult
from patchloop.execution.models import Effect
from patchloop.persistence_contracts import LeaseGuard
from patchloop.providers.base import ModelMessage, ModelResponse, ToolSpec


class PhaseFailure(Exception):
    """A step policy rejected further progress with a task-level failure reason."""

    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class ToolBatchInterrupted(RuntimeError):
    """The batch stopped before it could deliver another durable receipt."""


class ExecutionLease(Protocol):
    def lease_guard(self) -> LeaseGuard | None: ...
    def assert_owned(self) -> None: ...


@dataclass(frozen=True)
class ToolExecutionReceipt:
    result: ToolResult
    call_id: str
    effect_id: str | None
    replayed: bool = False


@dataclass(frozen=True)
class PreparedStep:
    """Ordered persisted batch, read before deciding whether to request a model."""

    step: AgentStep
    response: ModelResponse | None
    effects: tuple[Effect, ...]

    @property
    def replayed(self) -> bool:
        return self.response is not None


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


@dataclass(frozen=True)
class ExecutionFacts:
    """Detached tool/task projection read at an explicit checkpoint boundary."""

    plan: Plan | None
    requires_replan: bool
    replan_count: int
    change_snapshot: dict[str, str | None]
    tool_history: list[ToolResult]
