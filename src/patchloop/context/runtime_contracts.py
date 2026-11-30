"""Detached inputs and results crossing the execution/context boundary."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from patchloop.context.history import HistoryEntry, HistoryKind
from patchloop.context.models import (
    ContextCompactionIntent,
    ContextPublicationSnapshot,
    ContextWindow,
)
from patchloop.context.presentation import ToolDiagnosticV1
from patchloop.domain import (
    Plan,
    TaskBudget,
    TaskExecutionConfig,
    TaskRuntimeCondition,
    ToolResult,
)
from patchloop.memory.manager import ManagedMemoryRetrieval
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.memory.retrieval import LayeredMemoryContext
from patchloop.persistence_contracts import LeaseGuard
from patchloop.prompt_cache.coordinator import AppendOnlyPromptState
from patchloop.prompt_cache.diagnostics import CacheDiagnosticsSnapshot
from patchloop.prompt_cache.epoch import CacheEpochSnapshot
from patchloop.prompt_cache.publication import MemoryPublicationSnapshot
from patchloop.providers.base import ModelMessage, ToolSpec
from patchloop.providers.continuation import ContinuationCodec


class ContextTurnInput(BaseModel):
    """Read-only task/configuration projection, with no task transition capability."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    goal: str
    repository: str
    created_at: datetime
    budget: TaskBudget
    execution: TaskExecutionConfig
    plan: Plan | None = None
    runtime_condition: TaskRuntimeCondition
    step_index: int = 0
    input_revision: int = 0
    replay: bool = False
    tools: list[ToolSpec] = Field(default_factory=list)
    control_messages: list[ModelMessage] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def detach_projection(cls, values: Any) -> Any:
        return deepcopy(values)


class ToolPresentationInput(BaseModel):
    """Captured execution facts; building a view cannot mutate their source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    repository: str
    budget: TaskBudget
    execution: TaskExecutionConfig
    result: ToolResult
    ordinal: int | None = None
    event_time: datetime | None = None
    diagnostic: ToolDiagnosticV1 | None = None
    capture_status: str = "unknown"
    arguments: dict[str, Any] = Field(default_factory=dict)
    verification_observations: list[dict[str, Any]] = Field(default_factory=list)
    changed_diff: str = ""

    @model_validator(mode="before")
    @classmethod
    def detach_sources(cls, values: Any) -> Any:
        return deepcopy(values)


class ToolPresentationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    content: str
    diagnostic_tokens: int = 0
    presentation_event: dict[str, object] | None = None


class ContextRuntimeSnapshot(BaseModel):
    """Detached context fields mapped to the unchanged flat checkpoint schema.

    This is a publication candidate, not a second mutable coordinator or ledger.
    Execution progress, input consumption and effects cannot be updated through it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def detach_state(cls, values: Any) -> Any:
        return deepcopy(values)

    messages: list[ModelMessage]
    tool_specifications: list[ToolSpec] | None = None
    prompt_prefix_message_count: int = Field(default=2, ge=2)
    cache_epoch_state: CacheEpochSnapshot | None = None
    memory_publication_state: MemoryPublicationSnapshot | None = None
    append_only_state: AppendOnlyPromptState | None = None
    context_publication_state: ContextPublicationSnapshot | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    context_history_cursor: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    pending_context_compaction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    last_tiered_compaction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    last_harness_compaction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    context_config_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )
    diagnostic_presentation_tokens: int = Field(
        default=0, ge=0, exclude_if=lambda value: value == 0
    )
    diagnostic_presented_call_ids: list[str] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    cache_hit_tokens: int = Field(default=0, ge=0)
    cache_miss_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    cache_usage_reported_calls: int = Field(default=0, ge=0)
    cache_usage_unreported_calls: int = Field(default=0, ge=0)
    cache_usage_inconsistent_calls: int = Field(default=0, ge=0)
    cache_write_reported_calls: int = Field(default=0, ge=0)
    cache_diagnostics: CacheDiagnosticsSnapshot | None = None
    context_windows: int = Field(default=0, ge=0)
    context_compactions: int = Field(default=0, ge=0)
    context_reductions: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    last_context_reduction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    max_context_tokens_used: int = Field(default=0, ge=0)
    truncated_tool_outputs: int = Field(default=0, ge=0)

    @classmethod
    def from_checkpoint_fields(cls, fields: dict[str, object]) -> Self:
        return cls.model_validate(
            deepcopy({name: fields[name] for name in cls.model_fields if name in fields})
        )

    def checkpoint_fields(self) -> dict[str, object]:
        # Preserve explicit None/defaults when clearing an intent or publication;
        # RuntimeCheckpoint still owns serialization and exclude_if decisions.
        return deepcopy({name: getattr(self, name) for name in type(self).model_fields})


class ContextCommitPort(Protocol):
    def save_context(
        self,
        snapshot: ContextRuntimeSnapshot,
        *,
        elapsed_seconds: float,
    ) -> ContextRuntimeSnapshot: ...

    def load_context(self) -> ContextRuntimeSnapshot: ...

    def has_new_input(self, after_sequence: int) -> bool: ...


class ContextPreparationState(ContextRuntimeSnapshot):
    """Context candidate plus read-only execution coordinates for this preparation.

    Only ContextRuntimeSnapshot fields are accepted by ContextCommitPort.
    """

    next_step_index: int
    consumed_input_sequence: int = 0
    elapsed_seconds: float = 0.0
    pending_effect_ids: list[str] = Field(default_factory=list)
    pending_provider_request_id: str | None = None
    tool_history: list[ToolResult] = Field(default_factory=list)
    exploration_state: dict[str, Any] = Field(default_factory=dict)


class ContextExecutionFacts(BaseModel):
    committed_results: list[ToolResult] = Field(default_factory=list)
    edit_restore_access: dict[str, dict[str, Any]] = Field(default_factory=dict)
    environment: dict[str, object] | None = None
    model_config = ConfigDict(frozen=True, extra="forbid")

    plan: Plan | None
    tool_results: list[ToolResult]
    restored_call_ids: set[str]
    workspace: dict[str, str] | None
    requires_replan: bool
    changed_paths: list[str]


class ContextAuthoritySnapshot(TypedDict):
    policy: str
    rules: list[dict[str, object]]
    tools: list[ToolSpec]


@dataclass(frozen=True)
class ContextFactsPort:
    """Live read projections used to recheck publication authority."""

    execution: Callable[[], ContextExecutionFacts]
    verification: Callable[[], list[dict[str, Any]]]
    authority: Callable[[], ContextAuthoritySnapshot]
    dependency_matches: Callable[[str, str], bool]


class ContextHistoryPort(Protocol):
    @property
    def continuation_codec(self) -> ContinuationCodec: ...

    def get_history_cursor(self, task_id: str) -> int: ...

    def list_task_history(
        self,
        task_id: str,
        *,
        kind: HistoryKind | None = None,
    ) -> list[HistoryEntry]: ...

    def store_evidence_catalog(
        self,
        task_id: str,
        catalog: Any,
        fragments: Any,
        sources: Any,
        *,
        lease_guard: LeaseGuard | None = None,
    ) -> str: ...


class ContextNotesPort(Protocol):
    def list_task_notes(
        self,
        task_id: str,
        *,
        include_archived: bool = False,
    ) -> list[TaskNoteContentV1]: ...

    def invalidate_task_note(
        self,
        task_id: str,
        note_id: str,
        *,
        expected_revision: int,
        lease_guard: LeaseGuard,
    ) -> TaskNoteContentV1: ...


class ContextMemoryPort(Protocol):
    def retrieve(
        self,
        total_context_tokens: int,
        retrieval_token_cap: int | None = None,
        *,
        projection_mode: Literal["legacy", "structured_v1"] = "legacy",
    ) -> ManagedMemoryRetrieval: ...

    def inactive_values(self) -> list[str]: ...

    def observe(
        self,
        step_index: int,
        memory: LayeredMemoryContext,
        *,
        read_duration_ms: float,
    ) -> None: ...

    def fallback(self, reason: str, *, phase: str) -> None: ...


@dataclass(frozen=True)
class ContextInputBoundary:
    """Yield to execution to consume inputs at an existing post-publication boundary."""

    state: ContextPreparationState


@dataclass(frozen=True)
class PreparedContext:
    state: ContextPreparationState
    window: ContextWindow


@dataclass(frozen=True)
class ExplorationEvidence:
    read_paths: tuple[object, ...] = ()
    references: tuple[str, ...] = ()
    recent_identities: tuple[str, ...] = ()
