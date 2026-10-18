"""Structured context-window, memory, and debug models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from patchloop.compaction_config import Tier, TieredCompactionConfig
from patchloop.context.fragments import FragmentEvidenceState
from patchloop.context.reduction import ContextReductionState, ReductionPlan
from patchloop.context.summary_evidence import EvidenceState
from patchloop.providers.base import ModelMessage, ProviderRequest
from patchloop.providers.context_budget import WindowBudgetSnapshot
from patchloop.providers.contracts import ProviderBinding


class ExecutionTodoV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    description: str | None = None
    status: Literal["pending", "in_progress", "completed", "cancelled"]


class VerificationProjectionV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["not_run", "observed", "needs_recheck"] = "not_run"
    evidence_refs: list[str] = Field(default_factory=list)
    assertion_status: str = "not_classified"
    freshness: str | None = Field(default=None, exclude_if=lambda v: v is None)
    limitation: str = Field(default="", exclude_if=lambda v: not v)


class ExecutionStateV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    goal_ref: str
    goal_label: str | None = None
    active_todos: list[ExecutionTodoV1] = Field(default_factory=list, max_length=3)
    omitted_todo_count: int = Field(default=0, ge=0)
    plan_ref: str | None = None
    current_step: str | None = None
    verification: VerificationProjectionV1 = Field(default_factory=VerificationProjectionV1)
    blocker: dict[str, str] | None = None
    plan_revision: int | None = Field(default=None, ge=1)


class ContextPublicationSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    epoch_id: str = Field(min_length=1, max_length=128)
    message_indices: list[int] = Field(default_factory=list)
    layer_hashes: dict[str, str] = Field(default_factory=dict)
    layer_revisions: dict[str, int] = Field(default_factory=dict)
    exposed_note_revisions: dict[str, int] = Field(default_factory=dict)
    compaction_cursor: int = Field(default=0, ge=0)
    selected_tier: Tier | None = Field(default=None, exclude_if=lambda v: v is None)
    summary_limit_local_units: int | None = Field(default=None, exclude_if=lambda v: v is None)
    accepted_response_ref: str | None = Field(default=None, exclude_if=lambda v: v is None)
    publication_kind: Literal["model_summary", "history_reduction"] = Field(
        default="model_summary", exclude_if=lambda v: v == "model_summary"
    )


class HarnessBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy: str = Field(default="legacy_v1", exclude_if=lambda v: v == "legacy_v1")
    instruction_reserve: int = Field(default=0, exclude_if=lambda v: v == 0)
    recovery_target: int = Field(default=0, exclude_if=lambda v: v == 0)
    ordinary_output_limit: int | None = Field(default=None, exclude_if=lambda v: v is None)
    tiers: dict[str, int] | None = Field(default=None, exclude_if=lambda v: v is None)

    input_limit: int = Field(gt=0)
    ordinary_limit: int = Field(gt=0)
    soft_limit: int = Field(gt=0)
    summary_limit: int = Field(ge=128)
    output_limit: int = Field(gt=0)
    safety_units: int = Field(ge=0)
    single_window_limit: int = Field(gt=0)
    instruction: str


class HarnessCompactionState(BaseModel):
    """Serializable inputs for rebuilding a checkpoint from the paid receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request: ProviderRequest
    request_hash: str
    source_request_id: str
    source_message_count: int = Field(ge=2)
    messages: tuple[ModelMessage, ...]
    root_count: int = Field(ge=2)
    publication: ContextPublicationSnapshot | None
    user_refs: dict[int, str]
    recent_indices: list[int]
    execution_state: ExecutionStateV1
    notes: list[dict[str, Any]]
    environment: dict[str, object] | None
    plan_hash: str
    facts_hash: str
    config_hash: str
    task_budget_hash: str
    template_hash: str
    authority_hash: str
    binding: ProviderBinding
    budget: HarnessBudget
    omit_note_bodies: bool = False
    todo_policy: Literal["legacy_v1", "adaptive_v1"] = Field(
        default="legacy_v1", exclude_if=lambda v: v == "legacy_v1"
    )
    task_notes_policy: Literal["legacy_v1", "on_demand_v1"] = Field(
        default="legacy_v1", exclude_if=lambda v: v == "legacy_v1"
    )
    normalized_summary: str | None = None
    observation: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_partition(self) -> HarnessCompactionState:
        if not self.root_count <= self.source_message_count <= len(self.messages):
            raise ValueError("invalid harness source/suffix boundary")
        if len(self.request.messages) != self.source_message_count + 1:
            raise ValueError("harness request must contain the source and one instruction")
        if self.recent_indices != sorted(set(self.recent_indices)) or any(
            not self.root_count <= i < self.source_message_count
            for i in [*self.recent_indices, *self.user_refs]
        ):
            raise ValueError("invalid harness retained indices")
        if len(set(self.user_refs.values())) != len(self.user_refs):
            raise ValueError("harness user references must preserve source identity")
        return self


class ContextCompactionIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    source_epoch_id: str
    source_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_message_count: int = Field(ge=2)
    history_cursor: int = Field(ge=0)
    selected_refs: list[str] = Field(default_factory=list)
    target_epoch_id: str
    hard: bool
    mode: Literal[
        "full_source_v1", "bounded_history_v1", "tiered_dialogue_v1", "harness_checkpoint_v1"
    ] = "full_source_v1"
    segment_requests: list[ProviderRequest] = Field(default_factory=list, max_length=4)
    segment_fingerprints: list[str] = Field(default_factory=list)
    segment_source_ranges: list[tuple[int, int]] = Field(default_factory=list)
    response_refs: list[str] = Field(default_factory=list)
    merge_request: ProviderRequest | None = None
    compression_policy: Literal[
        "legacy_v1", "summary_repair_v1", "tiered_summary_v1", "harness_v1"
    ] = Field(default="legacy_v1", exclude_if=lambda value: value == "legacy_v1")
    repair_state: Literal["unused", "prepared", "committed", "failed"] = Field(
        default="unused", exclude_if=lambda value: value == "unused"
    )
    repair_request: ProviderRequest | None = Field(default=None, exclude_if=lambda v: v is None)
    repair_original_ref: str | None = Field(default=None, exclude_if=lambda v: v is None)
    repair_input_fingerprint: str | None = Field(default=None, exclude_if=lambda v: v is None)
    repair_measurement: dict[str, Any] | None = Field(default=None, exclude_if=lambda v: v is None)
    repair_stage: str | None = Field(default=None, exclude_if=lambda v: v is None)
    accepted_response_ref: str | None = Field(default=None, exclude_if=lambda v: v is None)
    tiered_state: TieredCompactionState | None = Field(default=None, exclude_if=lambda v: v is None)
    harness_state: HarnessCompactionState | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def validate_tiered(self) -> ContextCompactionIntent:
        if (self.compression_policy == "harness_v1") != (self.harness_state is not None):
            raise ValueError("harness intent requires its independent state")
        if (self.mode == "harness_checkpoint_v1") != (self.harness_state is not None):
            raise ValueError("harness intent requires checkpoint mode")
        if self.harness_state is not None and (
            self.tiered_state is not None
            or self.repair_state != "unused"
            or self.repair_request is not None
            or self.repair_original_ref is not None
            or self.repair_input_fingerprint is not None
            or self.repair_measurement is not None
            or self.repair_stage is not None
            or self.segment_requests
            or self.segment_fingerprints
            or self.segment_source_ranges
            or self.response_refs
            or self.merge_request is not None
        ):
            raise ValueError("harness intent cannot contain tiered/repair/segment state")
        if (self.compression_policy == "tiered_summary_v1") != (self.tiered_state is not None):
            raise ValueError("tiered intent requires its independent state")
        if self.tiered_state is not None and (
            self.mode != "tiered_dialogue_v1" or self.repair_request or self.segment_requests
        ):
            raise ValueError("tiered intent cannot contain legacy repair/segment state")
        return self


class LayerTokenBill(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mandatory: int = Field(default=0, ge=0)
    summary: int = Field(default=0, ge=0)
    execution_state: int = Field(default=0, ge=0)
    task_notes: int = Field(default=0, ge=0)
    environment: int = Field(default=0, ge=0)
    recent_history: int = Field(default=0, ge=0)
    stale_publications: int = Field(default=0, ge=0)
    tool_specs: int = Field(default=0, ge=0)


class LayeredBudgetDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["continue", "rebase", "compact", "pause"]
    reason: str
    candidate_input_tokens: int = Field(ge=0)
    ordinary_limit: int = Field(ge=1)


class ContextBuildResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    messages: list[ModelMessage]
    token_bill: LayerTokenBill
    publication: ContextPublicationSnapshot
    selected_refs: list[str] = Field(default_factory=list)
    omitted_refs: list[str] = Field(default_factory=list)
    decision: LayeredBudgetDecision


class TieredRequestState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request: ProviderRequest
    input_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_ref: str | None = None
    failure_receipt_refs: list[str] = Field(default_factory=list)
    settled: bool = False
    finish_reason: str | None = None
    usage_trusted: bool = False
    observation: dict[str, Any] = Field(default_factory=dict)


class TieredCompactionState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    publication_kind: Literal["model_summary", "history_reduction"] = Field(
        default="model_summary", exclude_if=lambda v: v == "model_summary"
    )

    publication_limit_units: int | None = Field(default=None, gt=0, exclude_if=lambda v: v is None)
    reduction_plan_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda v: v is None
    )
    evidence_catalog_ref: str | None = Field(default=None, exclude_if=lambda v: v is None)
    reduction_state: ContextReductionState | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    reduction_plan: ReductionPlan | None = Field(default=None, exclude_if=lambda v: v is None)
    fragment_state: FragmentEvidenceState | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    window_budget: WindowBudgetSnapshot | None = Field(default=None, exclude_if=lambda v: v is None)
    partition: dict[str, Any] | None = Field(default=None, exclude_if=lambda v: v is None)
    partition_hash: str | None = Field(default=None, exclude_if=lambda v: v is None)
    config: TieredCompactionConfig
    config_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    template_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    layout_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    capacity_hash: str | None = None
    binding_fingerprint: str | None = None
    snapshot_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    notes_snapshot_hash: str | None = None
    layout: ContextBuildResult
    available_tiers: list[Tier]
    capacity: dict[str, Any]
    selected_tier: Tier | None = None
    phase: Literal["select", "summary", "accepted", "terminal"] = "select"
    requests: list[TieredRequestState] = Field(default_factory=list, max_length=4)
    dialogue: tuple[ModelMessage, ...] = ()
    attempts_used: int = Field(default=0, ge=0, le=3)
    selection_response_ref: str | None = None
    accepted_response_ref: str | None = None
    accepted_summary: str | None = None
    terminal_reason: str | None = None
    last_failure: dict[str, Any] = Field(default_factory=dict)
    evidence_state: EvidenceState | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def validate_framework_capacity(self) -> TieredCompactionState:
        if self.publication_kind == "history_reduction":
            if (
                self.config.prompt_version != "fragment_compaction_v1"
                or self.reduction_state is None
                or self.reduction_plan is None
                or self.fragment_state is None
                or self.requests
                or self.accepted_response_ref
                or self.accepted_summary
                or self.selected_tier
                or self.selection_response_ref
            ):
                raise ValueError("history reduction requires frozen plan and no Provider receipt")
            return self
        if self.config.prompt_version != "fragment_compaction_v1":
            if any(
                value is not None
                for value in (
                    self.publication_limit_units,
                    self.reduction_plan_hash,
                    self.evidence_catalog_ref,
                    self.reduction_state,
                    self.fragment_state,
                    self.reduction_plan,
                )
            ):
                raise ValueError("legacy intent cannot contain framework state")
            return self
        if self.phase == "terminal" and self.last_failure.get("stage") == "preparation":
            if (
                self.requests
                or self.accepted_response_ref
                or self.accepted_summary
                or self.selected_tier
                or self.selection_response_ref
                or self.publication_limit_units is not None
                or self.terminal_reason
                not in {
                    "compaction_layout_unfit",
                    "evidence_storage_unavailable",
                    "state_consistency",
                }
            ):
                raise ValueError("preparation failure cannot contain a Provider publication")
            return self
        if not self.available_tiers or any(
            tier not in self.capacity.get("available_tiers", []) for tier in self.available_tiers
        ):
            raise ValueError("compaction_layout_unfit")
        if self.config.generation_mode == "direct":
            expected = max(self.config.tier_limits_local_units[t] for t in self.available_tiers)
            if (
                self.selected_tier is not None
                or self.phase == "select"
                or self.publication_limit_units != expected
                or self.selection_response_ref is not None
            ):
                raise ValueError(
                    "direct requires summary phase and maximum available publication limit"
                )
        elif self.selected_tier is not None and (
            self.selected_tier not in self.available_tiers
            or self.publication_limit_units
            != self.config.tier_limits_local_units[self.selected_tier]
        ):
            raise ValueError("selection requires its frozen publication limit")
        return self


ContextCompactionIntent.model_rebuild()


class MemoryEvidence(BaseModel):
    step_index: int = Field(ge=0)
    source: str
    success: bool
    summary: str
    paths: list[str] = Field(default_factory=list)


class TaskMemory(BaseModel):
    omitted_step_count: int = Field(default=0, ge=0)
    omitted_step_indices: list[int] = Field(default_factory=list)
    unfinished_items: list[str] = Field(default_factory=list)
    key_evidence: list[MemoryEvidence] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)


class ContextSelection(BaseModel):
    step_index: int = Field(ge=0)
    estimated_tokens: int = Field(ge=0)
    relevance: float = Field(ge=0, le=1)
    reason: str


class ContextDebug(BaseModel):
    budget_tokens: int = Field(ge=1)
    estimated_tokens: int = Field(ge=0)
    message_tokens: int = Field(ge=0)
    tool_spec_tokens: int = Field(ge=0)
    original_message_tokens: int = Field(ge=0)
    selected_steps: list[ContextSelection] = Field(default_factory=list)
    dropped_steps: list[int] = Field(default_factory=list)
    memory_budget_tokens: int = Field(ge=0)
    memory_tokens: int = Field(ge=0)
    truncated_messages: int = Field(ge=0)
    history_budget_tokens: int = Field(default=0, ge=0)
    history_tokens: int = Field(default=0, ge=0)

    def render(self, width: int = 24) -> str:
        used = min(self.estimated_tokens, self.budget_tokens)
        filled = round(width * used / self.budget_tokens)
        bar = "#" * filled + "-" * (width - filled)
        return (
            f"context [{bar}] {self.estimated_tokens}/{self.budget_tokens} tokens | "
            f"selected={len(self.selected_steps)} dropped={len(self.dropped_steps)} "
            f"memory={self.memory_tokens}"
        )


class ContextWindow(BaseModel):
    messages: list[ModelMessage]
    memory: TaskMemory | None = None
    debug: ContextDebug
