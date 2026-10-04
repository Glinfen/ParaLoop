"""Explicit experiment configuration; local publication units are not API tokens."""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

Tier = Literal["small", "medium", "large"]
TIERS: tuple[Tier, ...] = ("small", "medium", "large")


class TieredCompactionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tier_limits_local_units: dict[Tier, StrictInt]
    selection_max_output_tokens: StrictInt = Field(gt=0)
    summary_output_token_limits: tuple[StrictInt, StrictInt, StrictInt]
    dialogue_reserve_local_units: StrictInt = Field(gt=0)
    summary_language: str = Field(min_length=1, max_length=64)
    prompt_version: Literal["tiered_compaction_v1"]

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        limits = self.tier_limits_local_units
        if set(limits) != {"small", "medium", "large"}:
            raise ValueError("exactly small/medium/large limits are required")
        if not 128 <= limits["small"] < limits["medium"] < limits["large"]:
            raise ValueError("tier limits must be strictly increasing and at least 128")
        first, second, third = self.summary_output_token_limits
        if not 0 < first <= second <= third:
            raise ValueError("three positive nondecreasing output token limits are required")
        return self


def tiered_experiment_profile(name: str) -> TieredCompactionConfig:
    if name != "tiers-1024-2048-4096-v1":
        raise ValueError(f"unknown tiered compaction profile: {name}")
    return TieredCompactionConfig(
        tier_limits_local_units={"small": 1024, "medium": 2048, "large": 4096},
        selection_max_output_tokens=2048,
        summary_output_token_limits=(4096, 8192, 8192),
        dialogue_reserve_local_units=16384,
        summary_language="zh-CN",
        prompt_version="tiered_compaction_v1",
    )
