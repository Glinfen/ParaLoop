"""Task-local memory integration and metrics.

Initialize/restore establish the sole manager and counters for a run. Observation
entries ingest committed tool/checkpoint facts, with MemoryManager owning its
store transactions and replay cursor. MemoryStoreError and budget errors
propagate to the coordinator. Snapshots detach all mutable manager data.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from patchloop.domain import Plan, Task, ToolCall, ToolResult
from patchloop.execution.context_memory import ContextMemoryAdapter
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.memory.episodic import EpisodeWrite
from patchloop.memory.manager import (
    MemoryManager,
    MemoryManagerSnapshot,
    MemoryManagerStore,
    MemoryManagerUpdate,
)
from patchloop.memory.models import MemoryStatus
from patchloop.memory.retrieval import LayeredMemoryContext
from patchloop.memory.semantic import SemanticResolutionBatch
from patchloop.persistence import RuntimeCheckpoint
from patchloop.persistence_contracts import LeaseGuard


@dataclass(frozen=True)
class MemoryRuntimeSnapshot:
    manager: MemoryManagerSnapshot | None = None
    semantic_facts_created: int = 0
    semantic_facts_superseded: int = 0
    semantic_conflicts_rejected: int = 0
    semantic_duplicates_suppressed: int = 0
    memory_retrievals: int = 0
    memory_retrieval_hits: int = 0
    memory_retrieval_tokens: int = 0
    memory_stale_hits: int = 0
    memory_security_filters: int = 0
    max_memory_context_tokens_used: int = 0
    max_memory_context_occupancy: float = 0.0

    def checkpoint_fields(self) -> dict[str, object]:
        return {
            "memory_manager": self.manager,
            "working_memory": None if self.manager is None else self.manager.working_memory,
            "episodic_memory": None if self.manager is None else self.manager.episodic_memory,
            "semantic_facts_created": self.semantic_facts_created,
            "semantic_facts_superseded": self.semantic_facts_superseded,
            "semantic_conflicts_rejected": self.semantic_conflicts_rejected,
            "semantic_duplicates_suppressed": self.semantic_duplicates_suppressed,
            "memory_retrievals": self.memory_retrievals,
            "memory_retrieval_hits": self.memory_retrieval_hits,
            "memory_retrieval_tokens": self.memory_retrieval_tokens,
            "memory_stale_hits": self.memory_stale_hits,
            "memory_security_filters": self.memory_security_filters,
            "max_memory_context_tokens_used": self.max_memory_context_tokens_used,
            "max_memory_context_occupancy": self.max_memory_context_occupancy,
        }


class RuntimeMemoryAdapter:
    def __init__(
        self,
        *,
        store: MemoryManagerStore | None,
        lease_guard: Callable[[], LeaseGuard | None],
        events: RuntimeEvents,
    ) -> None:
        self._store = store
        self._lease_guard = lease_guard
        self._emit = events
        self._manager: MemoryManager | None = None
        self._semantic_facts_created = 0
        self._semantic_facts_superseded = 0
        self._semantic_conflicts_rejected = 0
        self._semantic_duplicates_suppressed = 0
        self._memory_retrievals = 0
        self._memory_retrieval_hits = 0
        self._memory_retrieval_tokens = 0
        self._memory_stale_hits = 0
        self._memory_security_filters = 0
        self._max_memory_context_tokens_used = 0
        self._max_memory_context_occupancy = 0.0

    @property
    def initialized(self) -> bool:
        return self._manager is not None

    def initialize(self, task: Task) -> None:
        self._manager = None
        self._semantic_facts_created = 0
        self._semantic_facts_superseded = 0
        self._semantic_conflicts_rejected = 0
        self._semantic_duplicates_suppressed = 0
        self._memory_retrievals = 0
        self._memory_retrieval_hits = 0
        self._memory_retrieval_tokens = 0
        self._memory_stale_hits = 0
        self._memory_security_filters = 0
        self._max_memory_context_tokens_used = 0
        self._max_memory_context_occupancy = 0.0
        if task.execution.append_only_optimization != "layered_v1":
            self._manager = MemoryManager(
                task.id,
                task.goal,
                task.repository,
                working_token_budget=self.working_memory_budget(task),
                memory_policy=(
                    "task_local_v1"
                    if task.execution.append_only_optimization == "harness_v1"
                    else "legacy_v1"
                ),
                plan=task.plan,
                store=self._store,
                lease_guard=self._lease_guard(),
            )

    def restore(self, task: Task, checkpoint: RuntimeCheckpoint) -> None:
        self._semantic_facts_created = checkpoint.semantic_facts_created
        self._semantic_facts_superseded = checkpoint.semantic_facts_superseded
        self._semantic_conflicts_rejected = checkpoint.semantic_conflicts_rejected
        self._semantic_duplicates_suppressed = checkpoint.semantic_duplicates_suppressed
        self._memory_retrievals = checkpoint.memory_retrievals
        self._memory_retrieval_hits = checkpoint.memory_retrieval_hits
        self._memory_retrieval_tokens = checkpoint.memory_retrieval_tokens
        self._memory_stale_hits = checkpoint.memory_stale_hits
        self._memory_security_filters = checkpoint.memory_security_filters
        self._max_memory_context_tokens_used = checkpoint.max_memory_context_tokens_used
        self._max_memory_context_occupancy = checkpoint.max_memory_context_occupancy
        self._manager = (
            None
            if task.execution.append_only_optimization == "layered_v1"
            else MemoryManager(
                task.id,
                task.goal,
                task.repository,
                working_token_budget=self.working_memory_budget(task),
                plan=checkpoint.plan,
                step_index=checkpoint.next_step_index,
                store=self._store,
                lease_guard=self._lease_guard(),
                snapshot=checkpoint.memory_manager,
                legacy_working=checkpoint.working_memory,
                legacy_episodic=checkpoint.episodic_memory,
            )
        )
        if self._manager is not None:
            self.emit_pending_fallback(task, phase="restore")

    def ingest_initial(self, task: Task) -> None:
        if self._manager is not None:
            self.apply_update(task, self._manager.ingest_initial())

    def snapshot(self) -> MemoryRuntimeSnapshot:
        return MemoryRuntimeSnapshot(
            manager=None
            if self._manager is None
            else self._manager.snapshot().model_copy(deep=True),
            semantic_facts_created=self._semantic_facts_created,
            semantic_facts_superseded=self._semantic_facts_superseded,
            semantic_conflicts_rejected=self._semantic_conflicts_rejected,
            semantic_duplicates_suppressed=self._semantic_duplicates_suppressed,
            memory_retrievals=self._memory_retrievals,
            memory_retrieval_hits=self._memory_retrieval_hits,
            memory_retrieval_tokens=self._memory_retrieval_tokens,
            memory_stale_hits=self._memory_stale_hits,
            memory_security_filters=self._memory_security_filters,
            max_memory_context_tokens_used=self._max_memory_context_tokens_used,
            max_memory_context_occupancy=self._max_memory_context_occupancy,
        )

    def checkpoint_fields(self) -> dict[str, object]:
        return self.snapshot().checkpoint_fields()

    def report_facts(self) -> MemoryRuntimeSnapshot:
        return self.snapshot()

    def is_known_failed_action(self, call: ToolCall) -> bool:
        return self._manager is not None and self._manager.episodic.is_known_failed_action(call)

    def has_read_call(self, call: ToolCall) -> bool:
        return self._manager is not None and self._manager.working.has_read_call(call)

    def action_fingerprint(self, call: ToolCall) -> str:
        if self._manager is None:
            raise RuntimeError("episodic memory is unavailable")
        return self._manager.episodic.action_fingerprint(call)

    def last_verified_episode_id(self) -> str | None:
        if self._manager is None:
            return None
        return self._manager.episodic.snapshot().last_verified_episode_id

    def context_memory(
        self, task: Task, *, plan: Callable[[], Plan | None], changed_paths: Callable[[], list[str]]
    ) -> ContextMemoryAdapter:
        return ContextMemoryAdapter(
            self._manager,
            plan=plan,
            changed_paths=changed_paths,
            observe=lambda step, memory, duration: self.observe_retrieval(
                task, step, memory, read_duration_ms=duration
            ),
            fallback=lambda reason, phase: self.emit_fallback(task, reason, phase=phase),
        )

    @staticmethod
    def working_memory_budget(task: Task) -> int:
        context_share = max(128, task.budget.max_context_tokens // 5)
        return min(task.budget.max_working_memory_tokens, context_share)

    def observe_retrieval(
        self,
        task: Task,
        step_index: int,
        memory: LayeredMemoryContext,
        *,
        read_duration_ms: float,
    ) -> None:
        self._memory_retrievals += 1
        self._memory_retrieval_hits += len(memory.record_selections)
        self._memory_retrieval_tokens += memory.estimated_tokens
        stale_hits = sum(
            selection.status is not None and selection.status is not MemoryStatus.ACTIVE
            for selection in memory.record_selections
        )
        self._memory_stale_hits += stale_hits
        self._max_memory_context_tokens_used = max(
            self._max_memory_context_tokens_used,
            memory.estimated_tokens,
        )
        occupancy = (
            memory.estimated_tokens / memory.allocation.retrieval_tokens
            if memory.allocation.retrieval_tokens
            else 0.0
        )
        self._max_memory_context_occupancy = max(
            self._max_memory_context_occupancy,
            occupancy,
        )
        security_selections = [
            {
                "id": selection.id,
                "record_id": selection.record_id,
                "findings": [finding.value for finding in selection.security_findings],
            }
            for selection in memory.selections
            if selection.security_findings
        ]
        if security_selections:
            self._memory_security_filters += sum(
                len(selection.security_findings)
                for selection in memory.selections
                if selection.security_findings
            )
            self._emit(
                "memory.security_filtered",
                task,
                {"step": step_index, "selections": security_selections},
            )
        self._emit(
            "memory.retrieved",
            task,
            {
                "step": step_index,
                "query": memory.query.text,
                "allocation": memory.allocation.model_dump(mode="json"),
                "estimated_tokens": memory.estimated_tokens,
                "context_occupancy": occupancy,
                "read_duration_ms": read_duration_ms,
                "stale_hits": stale_hits,
                "selected": [
                    {
                        "id": selection.id,
                        "record_id": selection.record_id,
                        "layer": selection.layer.value,
                        "score": selection.score,
                        "reason": selection.reason,
                        "status": (
                            selection.status.value if selection.status is not None else None
                        ),
                        "source_ids": selection.source_ids,
                        "score_components": selection.score_components,
                        "security_findings": [
                            finding.value for finding in selection.security_findings
                        ],
                    }
                    for selection in memory.selections
                ],
                "omitted_ids": memory.omitted_ids,
            },
        )

    @staticmethod
    def layered_memory_data(memory: LayeredMemoryContext | None) -> dict[str, object] | None:
        if memory is None:
            return None
        return {
            "query": memory.query.model_dump(mode="json"),
            "allocation": memory.allocation.model_dump(mode="json"),
            "estimated_tokens": memory.estimated_tokens,
            "used_tokens": {layer.value: tokens for layer, tokens in memory.used_tokens.items()},
            "selections": [
                selection.model_dump(mode="json", exclude={"text"})
                for selection in memory.selections
            ],
            "omitted_ids": memory.omitted_ids,
            "provider_projection": memory.provider_projection,
        }

    def inventory_data(self) -> dict[str, dict[str, int]]:
        if self._manager is None:
            return {"by_kind": {}, "by_status": {}}
        snapshot = self._manager.snapshot()
        return {
            "by_kind": snapshot.records_by_kind,
            "by_status": snapshot.records_by_status,
        }

    def apply_update(
        self,
        task: Task,
        update: MemoryManagerUpdate,
        *,
        step_index: int = 0,
    ) -> None:
        if update.duplicate:
            self._emit(
                "memory.replayed",
                task,
                {
                    "step": step_index,
                    "event_id": update.event_id,
                    "event_index": update.event_index,
                    "decision": "event_already_processed",
                    "writes_suppressed": True,
                },
            )
            return
        self._emit(
            "memory.ingested",
            task,
            {"event_id": update.event_id, "event_index": update.event_index},
        )
        if update.written_record_ids:
            self._emit(
                "memory.written",
                task,
                {
                    "event_id": update.event_id,
                    "event_index": update.event_index,
                    "record_ids": list(update.written_record_ids),
                    "write_duration_ms": update.write_duration_ms,
                    "inventory": self.inventory_data(),
                },
            )
        if update.promotion is not None and update.promotion.records:
            self._emit(
                "memory.promoted",
                task,
                {
                    "sources": len(update.promotion.sources),
                    "records": len(update.promotion.records),
                    "record_ids": [record.id for record in update.promotion.records],
                },
            )
        if update.episode is not None:
            self.emit_episode(task, update.episode)
        if update.semantic is not None:
            self.record_semantic_batch(task, update.semantic, persist=False)
            superseded = [
                record
                for record in update.semantic.records
                if record.status is MemoryStatus.SUPERSEDED
            ]
            if superseded:
                self._emit(
                    "memory.superseded",
                    task,
                    {
                        "step": step_index,
                        "event_id": update.event_id,
                        "records": [
                            {
                                "record_id": record.id,
                                "superseded_by_id": record.superseded_by_id,
                            }
                            for record in superseded
                        ],
                    },
                )
        if update.compaction is not None and update.compaction.report is not None:
            report = update.compaction.report
            self._emit(
                "memory.compacted",
                task,
                {
                    "event_id": update.event_id,
                    "report_id": report.id,
                    "generation": report.generation,
                    "input_records": len(report.input_record_ids),
                    "output_records": len(report.output_record_ids),
                    "written_record_ids": [
                        record.id for record in update.compaction.summary_records
                    ],
                    "input_tokens": report.input_tokens,
                    "output_tokens": report.output_tokens,
                    "compression_ratio": report.compression_ratio,
                    "duration_ms": update.compression_duration_ms,
                    "inventory": self.inventory_data(),
                },
            )
        if update.fallback_reason is not None:
            self.emit_fallback(task, update.fallback_reason, phase="ingestion")
        if self._manager is not None and update.promotion is not None:
            snapshot = self._manager.working.snapshot()
            self._emit(
                "working_memory.updated",
                task,
                {
                    "step": step_index,
                    "revision": snapshot.revision,
                    "estimated_tokens": snapshot.estimated_tokens,
                    "token_budget": snapshot.token_budget,
                    "evicted_count": snapshot.evicted_count,
                    "items": len(snapshot.items),
                    "phase_events": len(snapshot.phase_events),
                },
            )

    def emit_pending_fallback(self, task: Task, *, phase: str) -> None:
        if self._manager is None:
            return
        reason = self._manager.take_fallback_transition()
        if reason is not None:
            self.emit_fallback(task, reason, phase=phase)

    def emit_fallback(self, task: Task, reason: str, *, phase: str) -> None:
        self._emit(
            "memory.fallback",
            task,
            {"phase": phase, "reason": reason, "strategy": "task_memory_v1"},
        )

    def observe_tool(
        self,
        task: Task,
        call: ToolCall,
        result: ToolResult,
        step_index: int,
        *,
        plan: Plan | None,
        changed_paths: list[str],
        diff: str,
    ) -> None:
        if self._manager is None:
            return
        update = self._manager.ingest_tool(
            call,
            result,
            step_index=step_index,
            plan=plan,
            changed_paths=changed_paths,
            diff=diff,
        )
        self.apply_update(task, update, step_index=step_index)

    def record_semantic_batch(
        self,
        task: Task,
        batch: SemanticResolutionBatch,
        *,
        persist: bool = True,
    ) -> None:
        if persist and batch.records and self._store is not None:
            self._store.save_batch(
                sources=batch.sources,
                records=batch.records,
                lease_guard=self._lease_guard(),
            )
        self._semantic_facts_created += batch.created_count
        self._semantic_facts_superseded += batch.superseded_count
        self._semantic_conflicts_rejected += batch.rejected_conflict_count
        self._semantic_duplicates_suppressed += batch.suppressed_duplicate_count
        if batch.records:
            self._emit(
                "semantic.facts_resolved",
                task,
                {
                    "created": batch.created_count,
                    "superseded": batch.superseded_count,
                    "conflicts_rejected": batch.rejected_conflict_count,
                    "duplicates_suppressed": batch.suppressed_duplicate_count,
                    "record_ids": [record.id for record in batch.records],
                },
            )

    def observe_checkpoint(
        self, task: Task, step_index: int, *, plan: Plan | None, changed_paths: list[str]
    ) -> None:
        if self._manager is None:
            return
        update = self._manager.ingest_checkpoint(
            step_index=step_index,
            plan=plan,
            changed_paths=changed_paths,
        )
        self.apply_update(task, update, step_index=step_index)

    def emit_episode(self, task: Task, episode: EpisodeWrite) -> None:
        reference = episode.reference
        self._emit(
            "episode.created",
            task,
            {
                "episode_id": reference.id,
                "step": reference.step_index,
                "plan_phase": reference.plan_phase,
                "tool_name": reference.tool_name,
                "outcome": reference.outcome.value,
                "paths": reference.paths,
                "error_kind": (
                    reference.error_kind.value if reference.error_kind is not None else None
                ),
                "recovers_episode_ids": reference.recovers_episode_ids,
            },
        )

    def working_snapshot_data(self) -> dict[str, object] | None:
        if self._manager is None:
            return None
        return self._manager.working.snapshot().model_dump(mode="json")

    def episodic_snapshot_data(self) -> dict[str, object] | None:
        if self._manager is None:
            return None
        return self._manager.episodic.snapshot().model_dump(mode="json")
