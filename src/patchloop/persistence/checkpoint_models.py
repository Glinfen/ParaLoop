"""The runtime checkpoint wire model, shared by the facade and transaction code."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, model_validator

from patchloop.context.models import ContextCompactionIntent, ContextPublicationSnapshot
from patchloop.domain import (
    AgentStep,
    Plan,
    ToolContractVersion,
    ToolResult,
)
from patchloop.execution.tool_feedback import ToolRecoveryStateV1
from patchloop.memory.episodic import EpisodicMemorySnapshot
from patchloop.memory.manager import MemoryManagerSnapshot
from patchloop.memory.working import WorkingMemorySnapshot
from patchloop.prompt_cache import (
    AppendOnlyPromptState,
    CacheDiagnosticsSnapshot,
    CacheEpochSnapshot,
    MemoryPublicationSnapshot,
)
from patchloop.providers.base import (
    ModelMessage,
    ToolSpec,
)


class RuntimeCheckpoint(BaseModel):
    # Transaction inputs only. Their durable identities live in the Session journal.
    repair_tail: bool = Field(default=False, exclude=True)
    closing_step: AgentStep | None = Field(default=None, exclude=True)
    admitting_event_ids: tuple[str, ...] = Field(default=(), exclude=True)
    capabilities: dict[str, str] = Field(
        default_factory=dict, frozen=True, exclude_if=lambda v: not v
    )
    tool_recovery_policy: Literal["legacy_limits_v1", "feedback_v1"] = Field(
        default="legacy_limits_v1", frozen=True, exclude_if=lambda v: v == "legacy_limits_v1"
    )
    exploration_state: dict[str, Any] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    schema_version: str = Field(default="1.0", pattern=r"^1\.0$")
    task_id: str
    session_id: str | None = None
    tool_contract_version: ToolContractVersion = Field(
        default="legacy_v1", exclude_if=lambda value: value == "legacy_v1"
    )
    turn_id: str | None = None
    consumed_input_sequence: int = Field(default=0, ge=0)
    event_sequence: int = Field(default=0, ge=0)
    pending_effect_ids: list[str] = Field(default_factory=list)
    pending_model_request_step: int | None = Field(default=None, ge=0)
    pending_provider_request_id: str | None = Field(default=None, min_length=1, max_length=256)
    accounted_model_response_steps: list[int] = Field(default_factory=list)
    accounted_provider_request_ids: list[str] = Field(default_factory=list)
    accounted_provider_attempt_ids: list[str] = Field(default_factory=list)
    unknown_model_usage_steps: list[int] = Field(default_factory=list)
    provider_requests: int = Field(default=0, ge=0)
    provider_attempts: int = Field(default=0, ge=0)
    unknown_usage_attempts: int = Field(default=0, ge=0)
    cost_status: str = Field(default="legacy", pattern=r"^(estimated|unknown|legacy)$")
    reserved_cost_usd: float = Field(default=0.0, ge=0.0)
    next_step_index: int = Field(ge=0)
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
    plan: Plan | None = None
    requires_replan: bool = False
    replan_count: int = Field(default=0, ge=0)
    change_snapshot: dict[str, str | None] = Field(default_factory=dict)
    tool_history: list[ToolResult] = Field(default_factory=list)
    previous_fingerprint: str | None = None
    repeated_actions: int = Field(default=0, ge=0)
    repeated_errors: dict[str, int] = Field(default_factory=dict)
    tool_recovery_state: ToolRecoveryStateV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    diagnostic_presentation_tokens: int = Field(
        default=0, ge=0, exclude_if=lambda value: value == 0
    )
    diagnostic_presented_call_ids: list[str] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    tool_failures: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0)
    cache_hit_tokens: int = Field(default=0, ge=0)
    cache_miss_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    cache_usage_reported_calls: int = Field(default=0, ge=0)
    cache_usage_unreported_calls: int = Field(default=0, ge=0)
    cache_usage_inconsistent_calls: int = Field(default=0, ge=0)
    cache_write_reported_calls: int = Field(default=0, ge=0)
    cache_diagnostics: CacheDiagnosticsSnapshot | None = None
    elapsed_seconds: float = Field(default=0.0, ge=0)
    context_windows: int = Field(default=0, ge=0)
    context_compactions: int = Field(default=0, ge=0)
    context_reductions: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    last_context_reduction: ContextCompactionIntent | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    max_context_tokens_used: int = Field(default=0, ge=0)
    truncated_tool_outputs: int = Field(default=0, ge=0)
    working_memory: WorkingMemorySnapshot | None = None
    episodic_memory: EpisodicMemorySnapshot | None = None
    semantic_facts_created: int = Field(default=0, ge=0)
    semantic_facts_superseded: int = Field(default=0, ge=0)
    semantic_conflicts_rejected: int = Field(default=0, ge=0)
    semantic_duplicates_suppressed: int = Field(default=0, ge=0)
    memory_retrievals: int = Field(default=0, ge=0)
    memory_retrieval_hits: int = Field(default=0, ge=0)
    memory_retrieval_tokens: int = Field(default=0, ge=0)
    memory_stale_hits: int = Field(default=0, ge=0)
    memory_security_filters: int = Field(default=0, ge=0)
    max_memory_context_tokens_used: int = Field(default=0, ge=0)
    max_memory_context_occupancy: float = Field(default=0.0, ge=0.0, le=1.0)
    memory_manager: MemoryManagerSnapshot | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def validate_append_only_transcript(self) -> Self:
        if self.append_only_state is not None:
            self.append_only_state.validate_message_boundaries(len(self.messages))
        if len(self.accounted_provider_request_ids) != len(
            set(self.accounted_provider_request_ids)
        ):
            raise ValueError("accounted provider request IDs must be unique")
        if len(self.accounted_provider_attempt_ids) != len(
            set(self.accounted_provider_attempt_ids)
        ):
            raise ValueError("accounted provider attempt IDs must be unique")
        return self
