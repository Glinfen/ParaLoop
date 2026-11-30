"""Core domain models shared by the runtime, providers, tools, and storage."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictInt, model_validator

from patchloop.compaction_config import TieredCompactionConfig
from patchloop.providers.contracts import (
    ProviderBinding,
    single_window_tokens,
    validate_context_window,
)

type AppendOnlyOptimizationVersion = Literal[
    "baseline_v1", "balanced_v1", "layered_v1", "harness_v1"
]
type ToolContractVersion = Literal["legacy_v1", "recovery_v1"]


class ContextFeaturesV1(BaseModel):
    """Frozen task-local presentation choices for the layered protocol."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    message_timestamps: bool = True
    tool_call_counter: bool = True
    todo_reminders: bool = True
    detailed_errors: bool = True
    execution_environment: bool = True


def utc_now() -> datetime:
    return datetime.now(UTC)


class TaskStatus(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class SessionStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class TaskOutcome(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskRuntimeCondition(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    RECOVERY_REQUIRED = "recovery_required"
    ENDED = "ended"


# Short aliases used by the session contract and kept provider-independent.
RuntimeCondition = TaskRuntimeCondition
TaskBusinessOutcome = TaskOutcome


class PromptCacheLayout(StrEnum):
    """Prompt assembly mode used for cache-layout experiments and rollback."""

    LEGACY = "legacy"
    STABLE = "stable"
    APPEND_ONLY = "append_only"


# Project decision (2026-09-25): adopt append_only for real evaluation while
# retaining the unmet 70% warm-cache gate and the explicit legacy rollback.
DEFAULT_PROMPT_CACHE_LAYOUT = PromptCacheLayout.APPEND_ONLY


def default_append_only_optimization(layout: PromptCacheLayout) -> AppendOnlyOptimizationVersion:
    return "harness_v1" if layout is PromptCacheLayout.APPEND_ONLY else "baseline_v1"


class StepStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PlanItem(BaseModel):
    id: str = Field(
        default_factory=lambda: str(uuid4()),
        pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$",
    )
    description: str = Field(min_length=1)
    status: StepStatus = StepStatus.PENDING
    evidence: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    cancel_reason: str | None = None
    replaced_by: str | None = None


class Plan(BaseModel):
    items: list[PlanItem] = Field(min_length=1)
    revision: int = Field(default=1, ge=1)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_active_item_count(self) -> Self:
        active_count = sum(item.status is StepStatus.RUNNING for item in self.items)
        if active_count > 1:
            raise ValueError("a plan can have at most one running item")
        return self


class ErrorKind(StrEnum):
    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENTS = "invalid_arguments"
    PATH_DENIED = "path_denied"
    EXECUTION_ERROR = "execution_error"
    BUDGET_EXCEEDED = "budget_exceeded"
    PROVIDER_ERROR = "provider_error"
    STATE_CONSISTENCY = "state_consistency"
    PERMISSION_DENIED = "permission_denied"
    TIMEOUT = "timeout"
    NO_PROGRESS = "no_progress"
    TEST_FAILURE = "test_failure"
    SYNTAX_ERROR = "syntax_error"
    COMMAND_FAILURE = "command_failure"


class ArgumentFailureDetails(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["argument"] = "argument"
    issue: Literal["empty", "missing", "wrong_type", "invalid", "range"] = "invalid"
    next_action: str | None = Field(default=None, exclude_if=lambda value: value is None)
    plan_feedback: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PolicyFailureDetails(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["policy"] = "policy"
    decision: str = "deny"


class FileFailureDetails(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["file"] = "file"
    path: str
    file_sha256: str | None = None
    observed_type: str | None = None


class EditMatchDetails(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["edit_match"] = "edit_match"
    path: str
    file_sha256: str | None
    projected_sha256: str | None = None
    expected_occurrences: int
    actual_occurrences: int
    edit_index: int = 0
    coordinate_space: Literal["original", "projected_after_edits"] = "original"
    positions: list[int] = Field(default_factory=list, max_length=3)
    excerpt: str = Field(default="", max_length=1200)


class BackendFailureDetails(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["backend"] = "backend"
    exception_type: str | None = None
    exit_code: int | None = None


type ToolFailureDetails = Annotated[
    ArgumentFailureDetails
    | PolicyFailureDetails
    | FileFailureDetails
    | EditMatchDetails
    | BackendFailureDetails,
    Field(discriminator="kind"),
]


class ToolFailureV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["1.0"] = "1.0"
    code: str
    phase: Literal["arguments", "policy", "precondition", "execution", "recovery"]
    category: Literal["input", "security", "precondition", "backend", "control"]
    message: str
    field_paths: list[str] = Field(default_factory=list)
    resource_key: str = "unknown_resource"
    backend_invoked: bool | None = None
    effect_certainty: Literal["not_started", "confirmed", "unknown"] = "not_started"
    details: ToolFailureDetails
    diagnostic_ref: str | None = None

    @model_validator(mode="after")
    def validate_details(self) -> Self:
        expected = {
            "unknown_tool": "argument",
            "invalid_arguments": "argument",
            "revision_conflict": "argument",
            "unknown_todo_id": "argument",
            "invalid_evidence_ref": "argument",
            "empty_path": "argument",
            "invalid_line_range": "argument",
            "path_outside_workspace": "policy",
            "protected_resource": "policy",
            "permission_denied": "policy",
            "approval_denied": "policy",
            "plan_required": "policy",
            "replan_required": "policy",
            "file_not_found": "file",
            "not_a_file": "file",
            "file_exists": "file",
            "file_precondition_changed": "file",
            "large_deletion": "file",
            "submodule_unavailable": "file",
            "source_not_committed": "file",
            "snapshot_unavailable": "file",
            "restore_conflict": "file",
            "unsupported_restore": "file",
            "edit_match_missing": "edit_match",
            "edit_match_ambiguous": "edit_match",
            "timeout": "backend",
            "command_failure": "backend",
            "test_failure": "backend",
            "syntax_error": "backend",
            "execution_error": "backend",
            "effect_outcome_unknown": "backend",
        }
        if self.code not in expected or self.details.kind != expected[self.code]:
            raise ValueError("failure code and details kind do not agree")
        category = (
            "input"
            if self.details.kind == "argument"
            else "control"
            if self.code in {"plan_required", "replan_required"}
            else "security"
            if self.details.kind == "policy"
            else "precondition"
            if self.details.kind in {"file", "edit_match"}
            else "backend"
        )
        if self.category != category:
            raise ValueError("failure code and category do not agree")
        return self


class ValidationRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    tool_name: str
    passed: bool
    error_kind: ErrorKind | None = None
    exit_code: int | None = None
    details: str = ""
    schema_version: int | None = Field(default=None, exclude_if=lambda v: v is None)
    call_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    requested_command: list[str] | None = Field(default=None, exclude_if=lambda v: v is None)
    effective_command: list[str] | None = Field(default=None, exclude_if=lambda v: v is None)
    effective_cwd: str | None = Field(default=None, exclude_if=lambda v: v is None)
    command_kind: str = Field(default="unknown", exclude_if=lambda v: v == "unknown")
    termination: str = Field(default="unknown", exclude_if=lambda v: v == "unknown")
    command_outcome: str = Field(default="unknown", exclude_if=lambda v: v == "unknown")
    reason_code: str = Field(default="legacy_unknown", exclude_if=lambda v: v == "legacy_unknown")
    workspace_ref: str | None = Field(default=None, exclude_if=lambda v: v is None)
    environment_ref: dict[str, Any] | None = Field(default=None, exclude_if=lambda v: v is None)
    output_ref: str | None = Field(default=None, exclude_if=lambda v: v is None)
    output_truncated: bool | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def validate_known_schema(self) -> Self:
        if self.schema_version == 1:
            allowed = {
                "command_kind": {"test", "collection", "probe", "diagnostic", "unknown"},
                "termination": {
                    "exited",
                    "timeout",
                    "cancelled",
                    "oom",
                    "backend_error",
                    "not_started",
                    "unknown",
                },
                "command_outcome": {"succeeded", "failed", "not_run", "unknown"},
                "reason_code": {
                    "legacy_unknown",
                    "unknown",
                    "no_tests",
                    "usage_error",
                    "runner_error",
                    "interrupted_or_collection_error",
                    "nonzero_exit",
                    "command_succeeded",
                    "timeout",
                    "cancelled",
                    "oom",
                    "backend_error",
                    "not_started",
                },
            }
            for name, values in allowed.items():
                if getattr(self, name) not in values:
                    raise ValueError(f"invalid validation {name}")
        return self


class TaskReport(BaseModel):
    summary: str
    capabilities: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    tool_recovery_policy: Literal["legacy_limits_v1", "feedback_v1"] = Field(
        default="legacy_limits_v1", exclude_if=lambda v: v == "legacy_limits_v1"
    )
    legacy_limits_enforced: bool = Field(default=True, exclude_if=lambda v: v is True)
    plan_revision_updates: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    termination_kind: ErrorKind | None = Field(default=None, exclude_if=lambda value: value is None)
    changed_files: list[str] = Field(default_factory=list)
    diff: str = ""
    validations: list[ValidationRecord] = Field(default_factory=list)
    verification_summary: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    tool_calls: int = Field(default=0, ge=0)
    successful_tool_calls: int = Field(default=0, ge=0)
    failed_tool_calls: int = Field(default=0, ge=0)
    tool_failure_codes: dict[str, int] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    tool_recovery: dict[str, int] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    diagnostic_presentation_tokens: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    replans: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0)
    unknown_model_usage_calls: int = Field(default=0, ge=0)
    model_usage_exact: bool = True
    provider_requests: int = Field(default=0, ge=0)
    provider_attempts: int = Field(default=0, ge=0)
    unknown_usage_attempts: int = Field(default=0, ge=0)
    cost_status: str = Field(default="legacy", pattern=r"^(estimated|unknown|legacy)$")
    reserved_cost_usd: float = Field(default=0.0, ge=0.0)
    cache_hit_tokens: int | None = Field(default=None, ge=0)
    cache_miss_tokens: int | None = Field(default=None, ge=0)
    cache_write_tokens: int | None = Field(default=None, ge=0)
    cache_hit_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    cache_usage_reported_calls: int = Field(default=0, ge=0)
    cache_usage_unreported_calls: int = Field(default=0, ge=0)
    cache_usage_inconsistent_calls: int = Field(default=0, ge=0)
    cache_write_reported_calls: int = Field(default=0, ge=0)
    context_diagnostics: dict[str, int] = Field(default_factory=dict, exclude_if=lambda v: not v)
    context_windows: int = Field(default=0, ge=0)
    context_compactions: int = Field(default=0, ge=0)
    context_reductions: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    max_context_tokens_used: int = Field(default=0, ge=0)
    truncated_tool_outputs: int = Field(default=0, ge=0)
    working_memory_updates: int = Field(default=0, ge=0)
    working_memory_evictions: int = Field(default=0, ge=0)
    memory_promotions: int = Field(default=0, ge=0)
    max_working_memory_tokens_used: int = Field(default=0, ge=0)
    episodes_created: int = Field(default=0, ge=0)
    episode_recoveries: int = Field(default=0, ge=0)
    last_verified_episode_id: str | None = None
    semantic_facts_created: int = Field(default=0, ge=0)
    semantic_facts_superseded: int = Field(default=0, ge=0)
    semantic_conflicts_rejected: int = Field(default=0, ge=0)
    semantic_duplicates_suppressed: int = Field(default=0, ge=0)
    memory_retrievals: int = Field(default=0, ge=0)
    memory_retrieval_hits: int = Field(default=0, ge=0)
    memory_retrieval_tokens: int = Field(default=0, ge=0)
    memory_events_ingested: int = Field(default=0, ge=0)
    memory_records_written: int = Field(default=0, ge=0)
    memory_compactions: int = Field(default=0, ge=0)
    memory_compression_input_tokens: int = Field(default=0, ge=0)
    memory_compression_output_tokens: int = Field(default=0, ge=0)
    memory_fallbacks: int = Field(default=0, ge=0)
    memory_records_by_kind: dict[str, int] = Field(default_factory=dict)
    memory_records_by_status: dict[str, int] = Field(default_factory=dict)
    memory_stale_hits: int = Field(default=0, ge=0)
    memory_security_filters: int = Field(default=0, ge=0)
    memory_read_duration_ms: float = Field(default=0.0, ge=0.0)
    memory_write_duration_ms: float = Field(default=0.0, ge=0.0)
    memory_compression_duration_ms: float = Field(default=0.0, ge=0.0)
    memory_compression_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    max_memory_context_tokens_used: int = Field(default=0, ge=0)
    max_memory_context_occupancy: float = Field(default=0.0, ge=0.0, le=1.0)
    generated_at: datetime = Field(default_factory=utc_now)


def parse_token_limit(value: str) -> int | None:
    if value.casefold() == "none":
        return None
    try:
        limit = int(value)
    except ValueError as exc:
        raise ValueError("token limit must be a positive integer or none") from exc
    if limit <= 0:
        raise ValueError("token limit must be a positive integer or none")
    return limit


class TaskBudget(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_steps: int = Field(default=20, ge=1, le=1_000)
    max_logical_tool_calls: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    max_seconds: float = Field(default=300.0, gt=0)
    max_repeated_actions: int = Field(default=3, ge=2, le=20)
    max_repeated_errors: int = Field(default=3, ge=2, le=20)
    max_tool_failures: int = Field(default=10, ge=0, le=1_000)
    max_replans: int = Field(default=5, ge=0, le=100)
    max_input_tokens: int | None = Field(default=500_000, ge=1)
    max_output_tokens: int | None = Field(default=100_000, ge=1)
    max_cost_usd: float | None = Field(default=5.0, gt=0)
    max_context_tokens: int = Field(default=32_000, ge=256, le=1_000_000)
    max_working_memory_tokens: int = Field(default=2_000, ge=128, le=128_000)
    max_tool_output_chars: int = Field(default=8_000, ge=128, le=1_000_000)
    context_recent_steps: int = Field(default=4, ge=1, le=100)

    @classmethod
    def for_new_task(
        cls, *, context_budget_policy: str = "harness_window_v2", **values: Any
    ) -> Self:
        if context_budget_policy == "harness_window_v2":
            values.setdefault("max_context_tokens", 128_000)
            values.setdefault("max_input_tokens", None)
            values.setdefault("max_output_tokens", None)
        return cls.model_validate(values)

    @property
    def single_window_tokens(self) -> int:
        """Derived per-request total; not an independently configurable field."""
        return single_window_tokens(self.max_context_tokens)


CAPABILITY_DEFAULTS = {
    "output_recovery_policy": "legacy_v1",
    "edit_recovery_policy": "off",
    "repair_feedback_policy": "off",
    "post_edit_diagnostics": "off",
    "command_output_presentation": "legacy_tail_v1",
    "environment_observation": "legacy_v1",
    "command_workdir_policy": "repository_root_v1",
    "tool_scheduling_policy": "serial_v1",
}


class TaskExecutionConfig(BaseModel):
    output_recovery_policy: Literal["legacy_v1", "history_hint_v1"] = Field(
        default="legacy_v1", frozen=True, exclude_if=lambda v: v == "legacy_v1"
    )
    edit_recovery_policy: Literal["off", "last_edit_v1"] = Field(
        default="off", frozen=True, exclude_if=lambda v: v == "off"
    )
    repair_feedback_policy: Literal["off", "repeat_check_v1"] = Field(
        default="off", frozen=True, exclude_if=lambda v: v == "off"
    )
    post_edit_diagnostics: Literal["off", "python_compile_v1"] = Field(
        default="off", frozen=True, exclude_if=lambda v: v == "off"
    )
    command_output_presentation: Literal["legacy_tail_v1", "head_tail_v1"] = Field(
        default="legacy_tail_v1", frozen=True, exclude_if=lambda v: v == "legacy_tail_v1"
    )
    environment_observation: Literal["legacy_v1", "workspace_v1"] = Field(
        default="legacy_v1", frozen=True, exclude_if=lambda v: v == "legacy_v1"
    )
    command_workdir_policy: Literal["repository_root_v1", "repository_relative_v1"] = Field(
        default="repository_root_v1", frozen=True, exclude_if=lambda v: v == "repository_root_v1"
    )
    tool_scheduling_policy: Literal["serial_v1", "read_parallel_v1"] = Field(
        default="serial_v1", frozen=True, exclude_if=lambda v: v == "serial_v1"
    )

    @property
    def enabled_capabilities(self) -> dict[str, str]:
        return {
            name: getattr(self, name)
            for name, default in CAPABILITY_DEFAULTS.items()
            if getattr(self, name) != default
        }

    tool_recovery_policy: Literal["legacy_limits_v1", "feedback_v1"] = Field(
        default="legacy_limits_v1", frozen=True, exclude_if=lambda v: v == "legacy_limits_v1"
    )
    repair_scope_policy: Literal["off", "scope_check_v1"] = Field(
        default="off", frozen=True, exclude_if=lambda v: v == "off"
    )
    harness_summary_tiers_units: dict[str, StrictInt] | None = Field(
        default=None, frozen=True, exclude_if=lambda v: v is None
    )
    harness_compaction_max_output_tokens: int | None = Field(
        default=None, gt=0, strict=True, frozen=True, exclude_if=lambda v: v is None
    )
    tool_result_presentation: Literal["legacy_v1", "compact_v1"] = Field(
        default="legacy_v1", frozen=True, exclude_if=lambda v: v == "legacy_v1"
    )
    command_execution_policy: Literal["restricted_v1", "sandboxed_argv_v1"] = Field(
        default="restricted_v1", frozen=True, exclude_if=lambda v: v == "restricted_v1"
    )
    task_notes_policy: Literal["legacy_v1", "on_demand_v1"] = Field(
        default="legacy_v1", frozen=True, exclude_if=lambda v: v == "legacy_v1"
    )
    todo_policy: Literal["legacy_v1", "adaptive_v1"] = Field(
        default="legacy_v1", frozen=True, exclude_if=lambda v: v == "legacy_v1"
    )
    python_navigation: Literal["disabled", "jedi_v1"] = Field(
        default="disabled",
        frozen=True,
        exclude_if=lambda value: value == "disabled",
    )
    code_understanding_profile: Literal["legacy_v1", "portable_v1"] = Field(
        default="legacy_v1", frozen=True, exclude_if=lambda value: value == "legacy_v1"
    )
    python_code_intelligence: bool = Field(
        default=True, strict=True, frozen=True, exclude_if=lambda value: value is True
    )
    multilingual_code_index: bool = Field(
        default=False, strict=True, frozen=True, exclude_if=lambda value: value is False
    )
    harness_summary_mid_units: int | None = Field(
        default=None,
        ge=128,
        le=32768,
        strict=True,
        frozen=True,
        exclude_if=lambda value: value is None,
    )
    context_retention_policy: Literal["managed_v1", "uncompressed_v1"] = Field(
        default="managed_v1", exclude_if=lambda v: v == "managed_v1", frozen=True
    )
    tool_output_policy: Literal["legacy_v1", "bounded_evidence_v2"] = Field(
        default="legacy_v1", exclude_if=lambda v: v == "legacy_v1", frozen=True
    )
    context_budget_policy: Literal["legacy_v1", "separated_v2", "harness_window_v2"] = Field(
        default="legacy_v1", exclude_if=lambda v: v == "legacy_v1", frozen=True
    )
    compression_policy: Literal[
        "legacy_v1", "summary_repair_v1", "tiered_summary_v1", "harness_v1"
    ] = Field(default="legacy_v1", exclude_if=lambda value: value == "legacy_v1", frozen=True)
    tiered_compaction: TieredCompactionConfig | None = Field(
        default=None, exclude_if=lambda value: value is None, frozen=True
    )
    retrieval_profile: Literal["legacy_v1", "evidence_v1"] = Field(
        default="legacy_v1", exclude_if=lambda value: value == "legacy_v1", frozen=True
    )
    exploration_policy: Literal["legacy_v1", "bounded_v1"] = Field(
        default="legacy_v1", exclude_if=lambda value: value == "legacy_v1", frozen=True
    )
    exploration_completion_policy: Literal[
        "legacy_v1", "verify_once_v1", "verify_relations_v2", "verify_observations_v3"
    ] = Field(default="legacy_v1", exclude_if=lambda value: value == "legacy_v1", frozen=True)
    tool_contract_version: ToolContractVersion = Field(
        default="legacy_v1", exclude_if=lambda value: value == "legacy_v1"
    )
    allowed_permissions: list[str] = Field(default_factory=lambda: ["read"])
    non_interactive: bool = True
    sandbox_backend: str = Field(default="docker", pattern=r"^(docker|local|managed)$")
    sandbox_image: str = Field(
        default="patchloop-sandbox:py313",
        pattern=r"^[A-Za-z0-9._/:@-]+$",
    )
    sandbox_workspace_limit_mb: int | None = Field(default=None, ge=64, le=16_384)
    sandbox_workspace_inode_limit: int = Field(default=65_536, ge=1024, le=10_000_000)
    prompt_cache_layout: PromptCacheLayout = DEFAULT_PROMPT_CACHE_LAYOUT
    append_only_optimization: AppendOnlyOptimizationVersion = Field(
        default_factory=lambda data: default_append_only_optimization(data["prompt_cache_layout"])
    )
    context_features: ContextFeaturesV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    project_instructions: str = ""
    cache_epoch: str = Field(default="initial", min_length=1, max_length=128)
    provider: ProviderBinding | None = None

    @classmethod
    def for_new_task(cls, **values: Any) -> Self:
        """Product defaults, deliberately separate from historical JSON defaults."""
        values = {
            key: value
            for key, value in values.items()
            if value is not None
            or key not in {"append_only_optimization", "compression_policy", "tool_recovery_policy"}
        }
        values.setdefault("tool_recovery_policy", "feedback_v1")
        values.setdefault("code_understanding_profile", "portable_v1")
        values.setdefault("python_code_intelligence", False)
        layout = PromptCacheLayout(values.get("prompt_cache_layout", DEFAULT_PROMPT_CACHE_LAYOUT))
        if layout is PromptCacheLayout.APPEND_ONLY and "append_only_optimization" not in values:
            values["append_only_optimization"] = "layered_v1"
            values.setdefault("compression_policy", "harness_v1")
        if values.get("compression_policy") == "harness_v1":
            values.setdefault("todo_policy", "adaptive_v1")
            values.setdefault("task_notes_policy", "on_demand_v1")
            values.setdefault("context_budget_policy", "harness_window_v2")
        if values.get("context_budget_policy") == "harness_window_v2":
            values.setdefault("tool_result_presentation", "compact_v1")
            values.setdefault("tool_output_policy", "bounded_evidence_v2")
        return cls.model_validate(values)

    @property
    def legacy_limits_enforced(self) -> bool:
        return self.tool_recovery_policy == "legacy_limits_v1"

    @model_validator(mode="after")
    def validate_append_only_optimization(self) -> Self:
        if (
            any(
                (
                    self.output_recovery_policy != "legacy_v1",
                    self.edit_recovery_policy != "off",
                    self.repair_feedback_policy != "off",
                )
            )
            and self.tool_output_policy != "bounded_evidence_v2"
        ):
            raise ValueError("recovery observations require bounded_evidence_v2")
        if (
            self.edit_recovery_policy == "last_edit_v1"
            and self.tool_contract_version != "recovery_v1"
        ):
            raise ValueError("last_edit_v1 requires recovery_v1")
        if (
            self.repair_feedback_policy == "repeat_check_v1"
            and self.tool_recovery_policy != "feedback_v1"
        ):
            raise ValueError("repeat_check_v1 requires feedback_v1")
        if (
            self.command_output_presentation == "head_tail_v1"
            and self.tool_output_policy != "bounded_evidence_v2"
        ):
            raise ValueError("head_tail_v1 requires bounded_evidence_v2")
        if self.environment_observation == "workspace_v1" and not (
            self.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY
            and self.append_only_optimization == "layered_v1"
        ):
            raise ValueError("workspace_v1 requires append_only/layered_v1")
        if self.command_workdir_policy == "repository_relative_v1" and not (
            self.command_execution_policy == "sandboxed_argv_v1"
            and self.sandbox_backend in {"docker", "managed"}
        ):
            raise ValueError("repository_relative_v1 requires Docker sandboxed_argv_v1")
        if self.repair_scope_policy != "off" and not (
            self.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY
            and self.append_only_optimization == "layered_v1"
            and self.compression_policy == "harness_v1"
        ):
            raise ValueError("scope_check_v1 requires append_only/layered_v1/harness_v1")
        wide = self.context_budget_policy == "harness_window_v2"
        if wide and self.compression_policy != "harness_v1":
            raise ValueError("harness_window_v2 requires append_only/layered_v1/harness_v1")
        if self.harness_summary_tiers_units is not None:
            from patchloop.prompt_cache.epoch import validate_harness_tiers

            validate_harness_tiers(self.harness_summary_tiers_units)
            if not wide or self.harness_summary_mid_units is not None:
                raise ValueError("explicit harness tiers require wide policy and exclude mid units")
        if self.harness_compaction_max_output_tokens is not None:
            if not wide:
                raise ValueError("compaction generation override requires harness_window_v2")
            if self.provider is not None and self.harness_compaction_max_output_tokens > min(
                self.provider.generation.max_output_tokens,
                self.provider.capabilities.max_output_tokens,
            ):
                raise ValueError("compaction generation exceeds client/model output allowance")
        if self.command_execution_policy == "sandboxed_argv_v1" and self.sandbox_backend not in {
            "docker",
            "managed",
        }:
            raise ValueError("sandboxed_argv_v1 requires Docker isolation")
        if self.task_notes_policy != "legacy_v1" and self.append_only_optimization != "layered_v1":
            raise ValueError("on-demand task notes require layered_v1")
        if self.todo_policy != "legacy_v1" and self.append_only_optimization != "layered_v1":
            raise ValueError("adaptive TODO policy requires layered_v1")
        if self.python_navigation != "disabled" and self.exploration_policy != "legacy_v1":
            raise ValueError("Python navigation is not supported by bounded exploration yet")
        if self.harness_summary_mid_units is not None and (
            not (
                self.append_only_optimization == "harness_v1"
                or self.compression_policy == "harness_v1"
            )
            or self.prompt_cache_layout is not PromptCacheLayout.APPEND_ONLY
        ):
            raise ValueError("harness_summary_mid_units requires append_only/harness_v1")
        if (
            self.exploration_completion_policy != "legacy_v1"
            and self.exploration_policy != "bounded_v1"
        ):
            raise ValueError("exploration completion review requires bounded_v1")
        if self.compression_policy in {"summary_repair_v1", "tiered_summary_v1", "harness_v1"} and (
            self.append_only_optimization != "layered_v1"
            or self.prompt_cache_layout is not PromptCacheLayout.APPEND_ONLY
        ):
            raise ValueError(f"{self.compression_policy} requires append_only/layered_v1")
        if (self.compression_policy == "tiered_summary_v1") != (self.tiered_compaction is not None):
            raise ValueError("tiered_compaction is required only for tiered_summary_v1")
        inherited = (
            self.tiered_compaction is not None
            and self.tiered_compaction.generation_policy == "inherit_client_v1"
        )
        if (self.context_budget_policy == "separated_v2") != inherited:
            raise ValueError("separated_v2 requires tiered_summary_v1 with inherit_client_v1")
        framework = (
            self.tiered_compaction is not None
            and self.tiered_compaction.prompt_version == "fragment_compaction_v1"
        )
        if self.context_retention_policy == "uncompressed_v1" and (
            not framework or self.context_budget_policy != "separated_v2"
        ):
            raise ValueError("uncompressed_v1 requires the separated fragment framework")
        if framework and (
            self.exploration_policy != "bounded_v1"
            or self.tool_output_policy != "bounded_evidence_v2"
        ):
            raise ValueError("fragment framework requires bounded_v1/bounded_evidence_v2")
        if self.tool_output_policy == "bounded_evidence_v2" and not (framework or wide):
            raise ValueError("bounded_evidence_v2 requires fragment framework")
        if self.tiered_compaction is not None and self.provider is not None:
            if self.provider.transport.max_retries != 0:
                raise ValueError("tiered_summary_v1 requires zero transport retries")
            limits: tuple[int, ...]
            if inherited:
                limits = (self.provider.generation.max_output_tokens,)
            else:
                assert self.tiered_compaction.selection_max_output_tokens is not None
                assert self.tiered_compaction.summary_output_token_limits is not None
                limits = (
                    self.tiered_compaction.selection_max_output_tokens,
                    *self.tiered_compaction.summary_output_token_limits,
                )
            if max(limits) > min(
                self.provider.capabilities.max_output_tokens,
                self.provider.generation.max_output_tokens,
            ):
                raise ValueError("tiered output token limits exceed frozen provider binding")
        if self.retrieval_profile == "evidence_v1" and self.exploration_policy != "bounded_v1":
            raise ValueError("evidence_v1 requires bounded_v1 to preserve evidence identity")
        if (
            self.retrieval_profile == "evidence_v1" or self.exploration_policy == "bounded_v1"
        ) and (
            self.append_only_optimization != "layered_v1"
            or self.tool_contract_version != "recovery_v1"
            or self.prompt_cache_layout is not PromptCacheLayout.APPEND_ONLY
        ):
            raise ValueError("retrieval candidates require append_only/layered_v1/recovery_v1")
        if self.exploration_policy == "bounded_v1" and set(self.allowed_permissions) != {"read"}:
            raise ValueError("bounded_v1 is restricted to read-only exploration")
        if self.sandbox_backend != "docker" and self.sandbox_workspace_limit_mb is not None:
            raise ValueError("workspace limits require the Docker sandbox")
        if (
            self.append_only_optimization in {"balanced_v1", "layered_v1", "harness_v1"}
            and self.prompt_cache_layout is not PromptCacheLayout.APPEND_ONLY
        ):
            raise ValueError(
                f"{self.append_only_optimization} optimization requires append_only prompt layout"
            )
        if self.append_only_optimization != "layered_v1" and self.context_features is not None:
            raise ValueError("context_features require layered_v1 optimization")
        if self.append_only_optimization == "layered_v1" and self.context_features is None:
            self.context_features = ContextFeaturesV1()
        return self


class Task(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    @model_validator(mode="before")
    @classmethod
    def project_legacy_status(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        raw_status = data.get("status", TaskStatus.CREATED)
        status = raw_status if isinstance(raw_status, TaskStatus) else TaskStatus(raw_status)
        if "outcome" not in data:
            data["outcome"] = {
                TaskStatus.CREATED: TaskOutcome.ACTIVE,
                TaskStatus.RUNNING: TaskOutcome.ACTIVE,
                TaskStatus.COMPLETED: TaskOutcome.COMPLETED,
                TaskStatus.FAILED: TaskOutcome.FAILED,
                TaskStatus.CANCELLED: TaskOutcome.CANCELLED,
            }[status]
        if "runtime_condition" not in data:
            data["runtime_condition"] = {
                TaskStatus.CREATED: TaskRuntimeCondition.IDLE,
                TaskStatus.RUNNING: TaskRuntimeCondition.RUNNING,
                TaskStatus.COMPLETED: TaskRuntimeCondition.ENDED,
                TaskStatus.FAILED: TaskRuntimeCondition.ENDED,
                TaskStatus.CANCELLED: TaskRuntimeCondition.ENDED,
            }[status]
        return data

    id: str = Field(
        default_factory=lambda: str(uuid4()),
        pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$",
    )
    goal: str = Field(min_length=1)
    repository: str
    session_id: str | None = Field(default=None, min_length=1)
    status: TaskStatus = TaskStatus.CREATED
    outcome: TaskOutcome = TaskOutcome.ACTIVE
    runtime_condition: TaskRuntimeCondition = TaskRuntimeCondition.IDLE
    version: int = Field(default=1, ge=1)
    budget: TaskBudget = Field(default_factory=TaskBudget)
    execution: TaskExecutionConfig = Field(default_factory=TaskExecutionConfig)
    plan: Plan | None = None
    report: TaskReport | None = None
    result: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_state_dimensions(self) -> Self:
        wide = self.execution.context_budget_policy == "harness_window_v2"
        if not wide and (
            self.budget.max_input_tokens is None or self.budget.max_output_tokens is None
        ):
            raise ValueError("disabled cumulative token limits require harness_window_v2")
        if self.execution.provider is not None:
            if wide:
                from patchloop.context.harness_compaction import compute_harness_budget

                for generation in (
                    self.execution.provider.generation.max_output_tokens,
                    self.execution.harness_compaction_max_output_tokens
                    or self.execution.provider.generation.max_output_tokens,
                ):
                    compute_harness_budget(
                        self.budget,
                        self.execution.provider,
                        generation,
                        self.execution.harness_summary_mid_units,
                        policy=self.execution.context_budget_policy,
                        tiers=self.execution.harness_summary_tiers_units,
                    )
            elif self.execution.context_budget_policy == "separated_v2":
                from patchloop.providers.context_budget import window_budget

                window_budget(
                    self.budget.max_context_tokens,
                    self.execution.provider,
                    self.execution.tiered_compaction,
                )
            else:
                validate_context_window(self.budget.max_context_tokens, self.execution.provider)
        projected_status = {
            TaskOutcome.ACTIVE: {TaskStatus.CREATED, TaskStatus.RUNNING},
            TaskOutcome.COMPLETED: {TaskStatus.COMPLETED},
            TaskOutcome.FAILED: {TaskStatus.FAILED},
            TaskOutcome.CANCELLED: {TaskStatus.CANCELLED},
        }[self.outcome]
        if self.status not in projected_status:
            raise ValueError(
                f"task status is not a valid compatibility projection for outcome {self.outcome}"
            )
        if self.outcome is not TaskOutcome.ACTIVE and self.runtime_condition not in {
            TaskRuntimeCondition.ENDED,
            TaskRuntimeCondition.RECOVERY_REQUIRED,
        }:
            raise ValueError("terminal task outcome requires ended or recovery_required condition")
        return self

    def transition(self, target: TaskStatus, *, message: str | None = None) -> None:
        allowed = {
            TaskStatus.CREATED: {TaskStatus.RUNNING, TaskStatus.CANCELLED},
            TaskStatus.RUNNING: {
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            },
            TaskStatus.COMPLETED: set(),
            TaskStatus.FAILED: set(),
            TaskStatus.CANCELLED: set(),
        }
        if target not in allowed[self.status]:
            raise ValueError(f"invalid task transition: {self.status} -> {target}")
        target_outcome = {
            TaskStatus.CREATED: TaskOutcome.ACTIVE,
            TaskStatus.RUNNING: TaskOutcome.ACTIVE,
            TaskStatus.COMPLETED: TaskOutcome.COMPLETED,
            TaskStatus.FAILED: TaskOutcome.FAILED,
            TaskStatus.CANCELLED: TaskOutcome.CANCELLED,
        }[target]
        next_condition = (
            TaskRuntimeCondition.RUNNING
            if target is TaskStatus.RUNNING
            else (
                self.runtime_condition
                if self.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
                and target is TaskStatus.CANCELLED
                else TaskRuntimeCondition.ENDED
            )
        )
        object.__setattr__(self, "status", target)
        object.__setattr__(self, "outcome", target_outcome)
        object.__setattr__(self, "runtime_condition", next_condition)
        object.__setattr__(self, "updated_at", utc_now())
        if target is TaskStatus.COMPLETED:
            object.__setattr__(self, "result", message)
        elif target is TaskStatus.FAILED:
            object.__setattr__(self, "error", message)

    def transition_runtime(self, target: TaskRuntimeCondition) -> None:
        allowed = {
            TaskRuntimeCondition.IDLE: {
                TaskRuntimeCondition.RUNNING,
                TaskRuntimeCondition.PAUSED,
                TaskRuntimeCondition.ENDED,
            },
            TaskRuntimeCondition.RUNNING: {
                TaskRuntimeCondition.PAUSING,
                TaskRuntimeCondition.WAITING_FOR_APPROVAL,
                TaskRuntimeCondition.RECOVERY_REQUIRED,
                TaskRuntimeCondition.ENDED,
            },
            TaskRuntimeCondition.PAUSING: {
                TaskRuntimeCondition.PAUSED,
                TaskRuntimeCondition.RECOVERY_REQUIRED,
            },
            TaskRuntimeCondition.PAUSED: {
                TaskRuntimeCondition.RUNNING,
                TaskRuntimeCondition.ENDED,
            },
            TaskRuntimeCondition.WAITING_FOR_APPROVAL: {
                TaskRuntimeCondition.IDLE,
                TaskRuntimeCondition.RUNNING,
                TaskRuntimeCondition.PAUSED,
                TaskRuntimeCondition.RECOVERY_REQUIRED,
                TaskRuntimeCondition.ENDED,
            },
            TaskRuntimeCondition.RECOVERY_REQUIRED: set(),
            TaskRuntimeCondition.ENDED: set(),
        }
        if target not in allowed[self.runtime_condition]:
            raise ValueError(
                f"invalid task runtime transition: {self.runtime_condition} -> {target}"
            )
        object.__setattr__(self, "runtime_condition", target)
        object.__setattr__(self, "updated_at", utc_now())

    def set_outcome(self, target: TaskOutcome, *, message: str | None = None) -> None:
        if target is TaskOutcome.ACTIVE:
            raise ValueError("active is not a terminal outcome transition")
        if self.outcome is not TaskOutcome.ACTIVE:
            raise ValueError(f"invalid task outcome transition: {self.outcome} -> {target}")
        status = {
            TaskOutcome.COMPLETED: TaskStatus.COMPLETED,
            TaskOutcome.FAILED: TaskStatus.FAILED,
            TaskOutcome.CANCELLED: TaskStatus.CANCELLED,
        }[target]
        object.__setattr__(self, "outcome", target)
        object.__setattr__(self, "status", status)
        if self.runtime_condition is not TaskRuntimeCondition.RECOVERY_REQUIRED:
            object.__setattr__(self, "runtime_condition", TaskRuntimeCondition.ENDED)
        object.__setattr__(self, "updated_at", utc_now())
        if target is TaskOutcome.COMPLETED:
            object.__setattr__(self, "result", message)
        elif target is TaskOutcome.FAILED:
            object.__setattr__(self, "error", message)


class ToolCall(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)
    arguments_error: str | None = None


class PostEditDiagnostics(BaseModel):
    model_config = ConfigDict(frozen=True)
    call_id: str
    path: str
    target_sha256: str
    checker: Literal["python_compile_v1"] = "python_compile_v1"
    checker_python: str
    status: Literal["clean", "invalid", "skipped", "unavailable"]
    reason: str | None = None
    error_type: str | None = None
    line: int | None = None
    column: int | None = None
    message: str | None = None


class EditObservation(BaseModel):
    """Committed structural facts, separate from syntax and verification results."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    call_id: str
    path: str
    before_sha256: str | None
    after_sha256: str
    before_lines: int | None = None
    after_lines: int | None = None
    added_lines: int | None = None
    deleted_lines: int | None = None
    removed_definitions: list[str] = Field(default_factory=list, max_length=8)
    removed_definition_count: int | None = None
    analysis_status: Literal["checked", "skipped", "unavailable", "not_checked"]
    definition_status: Literal["checked", "not_python", "unparseable", "not_checked"] = (
        "not_checked"
    )
    large_reduction: bool = False


class ToolAdditionalContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.:-]+$")
    content: str = Field(min_length=1)


class ToolResult(BaseModel):
    recovery_source: (
        Literal["not_executed", "read_output_unavailable", "interrupted_unknown"] | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    additional_contexts: list[ToolAdditionalContext] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    edit_observation: EditObservation | None = Field(default=None, exclude_if=lambda v: v is None)
    post_edit_diagnostics: PostEditDiagnostics | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    validation: ValidationRecord | None = Field(default=None, exclude_if=lambda v: v is None)
    _captured_stack: str | None = PrivateAttr(default=None)
    _available_tools: set[str] = PrivateAttr(default_factory=set)
    call_id: str
    tool_name: str
    success: bool
    output: str = ""
    error_kind: ErrorKind | None = None
    duration_ms: float = Field(default=0.0, ge=0)
    failure: ToolFailureV1 | None = Field(default=None, exclude_if=lambda value: value is None)
    resource_version: str | None = Field(default=None, exclude_if=lambda value: value is None)


class AgentStep(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    task_id: str
    index: int = Field(ge=0)
    status: StepStatus = StepStatus.PENDING
    decision: str | None = None
    model_response: dict[str, Any] | None = None
    effect_ids: list[str] = Field(default_factory=list)
    consumed_input_sequence: int = Field(default=0, ge=0)
    tool_results: list[ToolResult] = Field(default_factory=list)
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
