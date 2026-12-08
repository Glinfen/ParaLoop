"""Explicit experiment configuration; local publication units are not API tokens."""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

Tier = Literal["small", "medium", "large"]
TIERS: tuple[Tier, ...] = ("small", "medium", "large")


class TieredCompactionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tier_limits_local_units: dict[Tier, StrictInt]
    generation_policy: Literal["phase_limits_v1", "inherit_client_v1"] = Field(
        default="phase_limits_v1", exclude_if=lambda v: v == "phase_limits_v1"
    )
    selection_max_output_tokens: StrictInt | None = Field(
        default=None, gt=0, exclude_if=lambda v: v is None
    )
    summary_output_token_limits: tuple[StrictInt, StrictInt, StrictInt] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    compression_instruction_reserve_units: StrictInt | None = Field(
        default=None, gt=0, exclude_if=lambda v: v is None
    )
    dialogue_reserve_local_units: StrictInt = Field(gt=0)
    summary_language: str = Field(min_length=1, max_length=64)
    prompt_version: Literal[
        "tiered_compaction_v1",
        "tiered_compaction_evidence_v1",
        "tiered_compaction_evidence_v2",
        "fragment_compaction_v1",
    ]
    history_reduction: Literal["none", "head_tail_v1", "structured_v1"] = Field(
        default="none", exclude_if=lambda v: v == "none"
    )
    reduction_read_policy: Literal["all_v1", "preserve_bounded_reads_v1"] = Field(
        default="all_v1", exclude_if=lambda v: v == "all_v1"
    )
    reference_index_policy: Literal["metadata_v1", "lookup_v1", "lookup_paths_v2"] = Field(
        default="metadata_v1", exclude_if=lambda v: v == "metadata_v1"
    )
    after_reduction: Literal["below_trigger", "below_recovery", "always_summarize"] = Field(
        default="always_summarize", exclude_if=lambda v: v == "always_summarize"
    )
    generation_mode: Literal["select_then_generate", "direct"] = Field(
        default="select_then_generate", exclude_if=lambda v: v == "select_then_generate"
    )
    publication_policy: Literal["strict_v1", "task_digest_v2", "task_digest_v3"] = Field(
        default="strict_v1", exclude_if=lambda v: v == "strict_v1"
    )
    compression_continuation_policy: Literal["preserve_v1", "deepseek_answer_only_v1"] = Field(
        default="preserve_v1", exclude_if=lambda v: v == "preserve_v1"
    )
    recovery_ratio: Literal[0.75] = Field(default=0.75, exclude_if=lambda v: v == 0.75)
    reduction_body_ratio: Literal[0.50] = Field(default=0.50, exclude_if=lambda v: v == 0.50)
    direct_max_publication_units: Literal[12288] = Field(
        default=12288, exclude_if=lambda v: v == 12288
    )
    fragment_target_units: Literal[256] = Field(default=256, exclude_if=lambda v: v == 256)
    fragment_max_units: Literal[512] = Field(default=512, exclude_if=lambda v: v == 512)
    max_summary_attempts: Literal[3] = Field(default=3, exclude_if=lambda v: v == 3)
    repair_policy: Literal["append_only_v1"] = Field(
        default="append_only_v1", exclude_if=lambda v: v == "append_only_v1"
    )

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        framework = self.prompt_version == "fragment_compaction_v1"
        if self.publication_policy != "strict_v1" and not framework:
            raise ValueError("task digest publication requires fragment framework")
        if self.reduction_read_policy != "all_v1" and not framework:
            raise ValueError("bounded read preservation requires fragment framework")
        if self.reference_index_policy != "metadata_v1" and not framework:
            raise ValueError("reference lookup publication requires fragment framework")
        if not framework and (
            self.history_reduction != "none"
            or self.after_reduction != "always_summarize"
            or self.generation_mode != "select_then_generate"
        ):
            raise ValueError("framework strategies require fragment_compaction_v1")
        if self.history_reduction == "none" and self.after_reduction != "always_summarize":
            raise ValueError("none requires always_summarize")
        if framework and (
            self.generation_policy != "inherit_client_v1"
            or self.tier_limits_local_units != {"small": 4096, "medium": 8192, "large": 12288}
        ):
            raise ValueError("fragment framework requires inherited generation and frozen tiers")
        limits = self.tier_limits_local_units
        if set(limits) != {"small", "medium", "large"}:
            raise ValueError("exactly small/medium/large limits are required")
        if not 128 <= limits["small"] < limits["medium"] < limits["large"]:
            raise ValueError("tier limits must be strictly increasing and at least 128")
        if self.generation_policy == "inherit_client_v1":
            if {
                "selection_max_output_tokens",
                "summary_output_token_limits",
            } & self.model_fields_set:
                raise ValueError("inherit_client_v1 forbids phase output limits")
            if self.compression_instruction_reserve_units is None:
                raise ValueError("inherit_client_v1 requires instruction reserve")
            if (
                self.prompt_version
                not in {"tiered_compaction_evidence_v2", "fragment_compaction_v1"}
                or self.summary_language != "zh-CN"
            ):
                raise ValueError("inherit_client_v1 requires evidence_v2 or fragment and zh-CN")
            return self
        if self.selection_max_output_tokens is None or self.summary_output_token_limits is None:
            raise ValueError("legacy generation requires phase output limits")
        if self.compression_instruction_reserve_units is not None:
            raise ValueError("instruction reserve requires inherit_client_v1")
        first, second, third = self.summary_output_token_limits
        if not 0 < first <= second <= third:
            raise ValueError("three positive nondecreasing output token limits are required")
        return self


def tiered_experiment_profile(name: str) -> TieredCompactionConfig:
    if name == "fragment-framework-practical-v7":
        return tiered_experiment_profile("fragment-framework-practical-v6").model_copy(
            update={"reference_index_policy": "lookup_paths_v2"}
        )
    if name == "fragment-framework-practical-v6":
        return tiered_experiment_profile("fragment-framework-practical-v5").model_copy(
            update={"reference_index_policy": "lookup_v1"}
        )
    if name == "fragment-framework-practical-v5":
        return tiered_experiment_profile("fragment-framework-practical-v4").model_copy(
            update={"reduction_read_policy": "preserve_bounded_reads_v1"}
        )
    if name == "fragment-framework-practical-v4":
        return tiered_experiment_profile("fragment-framework-practical-v3").model_copy(
            update={"publication_policy": "task_digest_v3"}
        )
    if name == "fragment-framework-practical-v3":
        return tiered_experiment_profile("fragment-framework-practical-v2").model_copy(
            update={"compression_continuation_policy": "deepseek_answer_only_v1"}
        )
    if name == "fragment-framework-practical-v2":
        return tiered_experiment_profile("fragment-framework-v1").model_copy(
            update={"publication_policy": "task_digest_v2"}
        )
    if name == "fragment-framework-v1":
        return TieredCompactionConfig(
            tier_limits_local_units={"small": 4096, "medium": 8192, "large": 12288},
            generation_policy="inherit_client_v1",
            dialogue_reserve_local_units=16384,
            compression_instruction_reserve_units=4096,
            summary_language="zh-CN",
            prompt_version="fragment_compaction_v1",
            history_reduction="structured_v1",
            after_reduction="below_recovery",
            generation_mode="direct",
        )
    if name == "tiers-1024-2048-4096-evidence-window-v2":
        return TieredCompactionConfig(
            tier_limits_local_units={"small": 1024, "medium": 2048, "large": 4096},
            generation_policy="inherit_client_v1",
            dialogue_reserve_local_units=16384,
            compression_instruction_reserve_units=4096,
            summary_language="zh-CN",
            prompt_version="tiered_compaction_evidence_v2",
        )
    if name not in {"tiers-1024-2048-4096-v1", "tiers-1024-2048-4096-evidence-v1"}:
        raise ValueError(f"unknown tiered compaction profile: {name}")
    return TieredCompactionConfig(
        tier_limits_local_units={"small": 1024, "medium": 2048, "large": 4096},
        selection_max_output_tokens=2048,
        summary_output_token_limits=(4096, 8192, 8192),
        dialogue_reserve_local_units=16384,
        summary_language="zh-CN",
        prompt_version=(
            "tiered_compaction_evidence_v1"
            if name == "tiers-1024-2048-4096-evidence-v1"
            else "tiered_compaction_v1"
        ),
    )
