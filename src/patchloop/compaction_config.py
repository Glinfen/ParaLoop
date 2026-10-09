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
        "tiered_compaction_v1", "tiered_compaction_evidence_v1", "tiered_compaction_evidence_v2"
    ]

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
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
                self.prompt_version != "tiered_compaction_evidence_v2"
                or self.summary_language != "zh-CN"
            ):
                raise ValueError("inherit_client_v1 requires evidence_v2 and zh-CN")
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
