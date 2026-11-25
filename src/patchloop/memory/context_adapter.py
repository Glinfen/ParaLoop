"""Read/observation adapter; memory ingest remains with the execution owner."""

from collections.abc import Callable
from typing import Literal

from patchloop.domain import Plan
from patchloop.memory.manager import ManagedMemoryRetrieval, MemoryManager
from patchloop.memory.retrieval import LayeredMemoryContext


class ContextMemoryAdapter:
    def __init__(
        self,
        manager: MemoryManager | None,
        *,
        plan: Callable[[], Plan | None],
        changed_paths: Callable[[], list[str]],
        observe: Callable[[int, LayeredMemoryContext, float], None],
        fallback: Callable[[str, str], None],
    ) -> None:
        self._manager = manager
        self._plan = plan
        self._changed_paths = changed_paths
        self._observe = observe
        self._fallback = fallback

    def retrieve(
        self,
        total_context_tokens: int,
        retrieval_token_cap: int | None = None,
        *,
        projection_mode: Literal["legacy", "structured_v1"] = "legacy",
    ) -> ManagedMemoryRetrieval:
        if self._manager is None:
            raise RuntimeError("memory manager is not initialized")
        return self._manager.retrieve(
            plan=self._plan(),
            changed_paths=self._changed_paths(),
            total_context_tokens=total_context_tokens,
            retrieval_token_cap=retrieval_token_cap,
            projection_mode=projection_mode,
        )

    def inactive_values(self) -> list[str]:
        return [] if self._manager is None else self._manager.inactive_context_values()

    def observe(
        self,
        step_index: int,
        memory: LayeredMemoryContext,
        *,
        read_duration_ms: float,
    ) -> None:
        self._observe(step_index, memory, read_duration_ms)

    def fallback(self, reason: str, *, phase: str) -> None:
        self._fallback(reason, phase)
