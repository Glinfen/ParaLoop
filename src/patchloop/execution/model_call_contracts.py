"""Data and purpose-specific ports shared by ordinary and compression calls."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from patchloop.domain import TaskBudget
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.persistence_contracts import ProviderAttemptRecord, ProviderRequestRecord
from patchloop.providers.base import ModelResponse, ProviderRequest, ProviderRequestPurpose
from patchloop.providers.contracts import ProviderBinding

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
