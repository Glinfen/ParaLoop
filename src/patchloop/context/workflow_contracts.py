"""Shared declarations for workflows running on the single ContextService owner.

This base allocates no state and performs no IO. ContextService initializes the
members; the workflow mixins and service supply the abstract operations.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Generator
from typing import Any

from patchloop.context.builder import ContextBuilder
from patchloop.context.engine import ContextEngine
from patchloop.context.models import (
    ContextCompactionIntent,
    ContextPublicationSnapshot,
    ContextWindow,
    ExecutionStateV1,
)
from patchloop.context.runtime_contracts import (
    ContextCommitPort,
    ContextFactsPort,
    ContextHistoryPort,
    ContextInputBoundary,
    ContextMemoryPort,
    ContextNotesPort,
    ContextPreparationState,
    ContextRuntimeSnapshot,
    ContextTurnInput,
)
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.model_call_contracts import ModelCallPolicy, ModelCallPort
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence_contracts import LeaseGuard
from patchloop.prompt_cache.coordinator import PrefixBudget, PromptCacheCoordinator
from patchloop.providers.base import (
    ModelMessage,
    ModelResponse,
    ProviderRequest,
    ProviderRequestPurpose,
    ToolSpec,
)
from patchloop.providers.context_budget import ContextAdmission
from patchloop.providers.contracts import ProviderBinding


class ContextWorkflowHost(ABC):
    provider_binding: ProviderBinding
    _provider_name: str
    _clock: Callable[[], float]
    _commits: ContextCommitPort
    _facts: ContextFactsPort
    _history: ContextHistoryPort | None
    _notes: ContextNotesPort | None
    _notes_need_recheck: bool
    _notes_checked_result_count: int
    _memory: ContextMemoryPort
    _model_calls: ModelCallPort
    _policy: ModelCallPolicy
    _lease_guard: Callable[[], LeaseGuard | None]
    _prompt_cache: PromptCacheCoordinator | None
    _context_publication: ContextPublicationSnapshot | None
    _pending_context_compaction: ContextCompactionIntent | None
    _last_tiered_compaction: ContextCompactionIntent | None
    _last_harness_compaction: ContextCompactionIntent | None
    _last_context_reduction: ContextCompactionIntent | None
    _context_compactions: int
    _context_reductions: int
    _truncated_tool_outputs: int

    @abstractmethod
    def _admit_request(
        self, task: ContextTurnInput, request: ProviderRequest
    ) -> ContextAdmission: ...

    @abstractmethod
    def _candidate(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        *,
        elapsed_seconds: float,
        tool_specifications: list[ToolSpec],
    ) -> ContextPreparationState: ...

    @abstractmethod
    def _commit_provider_response(
        self, request_id: str, response: ModelResponse
    ) -> ModelResponse: ...

    @abstractmethod
    def _compact_tiered_window(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        budget: PrefixBudget,
        builder: ContextBuilder,
        execution_state: ExecutionStateV1,
        notes: list[TaskNoteContentV1],
        environment: dict[str, object] | None,
        *,
        hard: bool,
    ) -> tuple[ContextPreparationState, ContextWindow]: ...

    @abstractmethod
    def _emit(self, name: str, task: ContextTurnInput, data: dict[str, object]) -> None: ...

    @abstractmethod
    def _emit_compaction_usage(
        self, task: ContextTurnInput, request: ProviderRequest, response: ModelResponse, mode: str
    ) -> None: ...

    @abstractmethod
    def _final_output_reserve(self, task: ContextTurnInput) -> int: ...

    @abstractmethod
    def _model_budget_error(self, task: ContextTurnInput) -> str | None: ...

    @abstractmethod
    def _soft_pressure(
        self, task: ContextTurnInput, messages: list[ModelMessage], specifications: list[ToolSpec]
    ) -> dict[str, Any]: ...

    @abstractmethod
    def _ordinary_output_limit(self, task: ContextTurnInput) -> int | None: ...

    @abstractmethod
    def _persist_checkpoint(self, candidate: ContextRuntimeSnapshot) -> None: ...

    @abstractmethod
    def _prepare_layered_window(
        self,
        task: ContextTurnInput,
        state: ContextPreparationState,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        *,
        replay: bool,
    ) -> Generator[
        ContextInputBoundary, ContextPreparationState, tuple[ContextPreparationState, ContextWindow]
    ]: ...

    @staticmethod
    @abstractmethod
    def _present_user_content(task: ContextTurnInput, content: str, created_at: object) -> str: ...

    @staticmethod
    @abstractmethod
    def _provider_epoch_generation(cache: PromptCacheCoordinator) -> int: ...

    @abstractmethod
    def _provider_model(self) -> str: ...

    @abstractmethod
    def _provider_request_exists(self, request_id: str) -> bool: ...

    @abstractmethod
    def _provider_request_id(
        self,
        task: ContextTurnInput,
        *,
        purpose: ProviderRequestPurpose,
        step_index: int,
        epoch_generation: int,
        input_revision: int,
    ) -> str: ...

    @abstractmethod
    def _provider_thinking(self) -> dict[str, object] | None: ...

    @abstractmethod
    def _request_model(self, task: ContextTurnInput, request: ProviderRequest) -> ModelResponse: ...

    @property
    @abstractmethod
    def model_accounting(self) -> ModelAccountingState: ...

    @abstractmethod
    def restore_coordinator(
        self,
        task: ContextTurnInput,
        checkpoint: ContextRuntimeSnapshot,
        fallback_tools: list[ToolSpec],
    ) -> PromptCacheCoordinator: ...
