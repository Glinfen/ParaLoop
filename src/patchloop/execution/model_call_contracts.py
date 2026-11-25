"""Data and purpose-specific ports shared by ordinary and compression calls."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, Field

from patchloop.domain import TaskBudget
from patchloop.execution.models import PolicyFacts
from patchloop.persistence_contracts import ProviderAttemptRecord, ProviderRequestRecord
from patchloop.providers.base import (
    ModelResponse,
    ModelUsage,
    ProviderRequest,
    ProviderRequestPurpose,
)
from patchloop.providers.contracts import ProviderBinding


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


ModelCallEvents = Callable[[str, dict[str, object]], None]


@dataclass(frozen=True)
class RequestAdmissionPolicy:
    task_input_limit: int | None = None
    single_window_limit: int | None = None
    request_input_limit: int | None = None
    safety_units: int = 0


@dataclass(frozen=True)
class ModelCallPolicy:
    task_id: str
    budget: TaskBudget
    task_binding: ProviderBinding | None
    append_only_optimization: str
    context_budget_policy: str
    exploration_policy: str
    deadline_monotonic: float | None
    finalization_pending: bool = False
    compression_policy: str = "legacy_v1"
    harness_compaction_max_output_tokens: int | None = None
    prompt_cache_layout: str | None = None


class ModelCallPort(Protocol):
    def execute(
        self,
        policy: ModelCallPolicy,
        request: ProviderRequest,
        admission_policy: RequestAdmissionPolicy | None,
        *,
        emit: ModelCallEvents,
    ) -> ModelResponse: ...

    def commit_response(self, request_id: str, response: ModelResponse) -> ModelResponse: ...

    def account_response(
        self,
        request_id: str,
        response: ModelResponse,
        *,
        step_index: int | None = None,
        ordinary: bool = False,
    ) -> bool: ...

    def account_attempts(self, request_id: str) -> None: ...

    def request_exists(self, request_id: str) -> bool: ...

    def get_request(self, request_id: str) -> ProviderRequestRecord: ...

    def list_attempts(self, request_id: str) -> list[ProviderAttemptRecord]: ...

    def snapshot(self) -> ModelAccountingState: ...

    def ordinary_output_limit(self, policy: ModelCallPolicy) -> int | None: ...

    def generation_limit(
        self,
        policy: ModelCallPolicy,
        configured: int | None = None,
        *,
        reserved_output: int = 0,
    ) -> int: ...

    def final_output_reserve(self, policy: ModelCallPolicy) -> int: ...

    @staticmethod
    def request_id(
        task_id: str,
        *,
        purpose: ProviderRequestPurpose,
        step_index: int,
        epoch_generation: int,
        input_revision: int,
    ) -> str: ...


@dataclass(frozen=True)
class BudgetDecision:
    error: str | None
    event: dict[str, object] | None


def model_budget_decision(task: PolicyFacts, accounting: ModelAccountingState) -> BudgetDecision:
    checks = (
        (
            "input_tokens",
            accounting.input_tokens,
            task.budget.max_input_tokens,
            f"input token budget exceeded ({task.budget.max_input_tokens})",
        ),
        (
            "output_tokens",
            accounting.output_tokens,
            task.budget.max_output_tokens,
            f"output token budget exceeded ({task.budget.max_output_tokens})",
        ),
        (
            "cost_usd",
            accounting.cost_usd + accounting.reserved_cost_usd,
            task.budget.max_cost_usd,
            f"cost budget exceeded (${task.budget.max_cost_usd:.4f})"
            if task.budget.max_cost_usd is not None
            else "cost limit disabled",
        ),
    )
    for resource, consumed, limit, message in checks:
        if limit is not None and consumed > limit:
            return BudgetDecision(
                message,
                {
                    "resource": resource,
                    "consumed": consumed,
                    "limit": limit,
                    "overage": consumed - limit,
                    "check_phase": "after_model_usage_accounting",
                    "measurement": "accounted_usage" if resource != "cost_usd" else "estimated",
                },
            )
    return BudgetDecision(None, None)
