"""The model-call ledger and its existing flat checkpoint representation."""

from pydantic import BaseModel, Field

from patchloop.providers.base import ModelUsage


class ModelAccountingState(BaseModel):
    """Owned by ModelCallService; callers receive detached snapshots only."""

    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    accounted_model_response_steps: list[int] = Field(default_factory=list)
    accounted_provider_request_ids: list[str] = Field(default_factory=list)
    accounted_provider_attempt_ids: list[str] = Field(default_factory=list)
    unknown_model_usage_steps: list[int] = Field(default_factory=list)
    provider_requests: int = 0
    provider_attempts: int = 0
    unknown_usage_attempts: int = 0
    cost_status: str = "legacy"
    reserved_cost_usd: float = 0.0
    attempt_reservations: dict[str, float] = Field(default_factory=dict, exclude=True)
    attempt_usages: dict[str, ModelUsage] = Field(default_factory=dict, exclude=True)

    def checkpoint_fields(self) -> dict[str, object]:
        return self.model_dump()

    def record_usage(self, usage: ModelUsage) -> None:
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self.cost_usd += usage.cost_usd
        if usage.cost_status == "unknown":
            self.cost_status = "unknown"
        elif self.cost_status != "unknown" and usage.cost_status == "estimated":
            self.cost_status = "estimated"
