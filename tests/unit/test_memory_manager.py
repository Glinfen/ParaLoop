from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError

from patchloop.domain import Task, ToolCall, ToolResult
from patchloop.memory import (
    MemoryCompressionPolicy,
    MemoryEventCursor,
    MemoryManager,
    MemoryManagerSnapshot,
    MemoryRecord,
    MemorySource,
    MemoryStoreError,
)
from patchloop.persistence import SQLiteStore


class CompressionFailingStore:
    def __init__(self) -> None:
        self.records: dict[str, MemoryRecord] = {}
        self.sources: dict[str, MemorySource] = {}

    def list_records(self, task_id: str) -> list[MemoryRecord]:
        return [record for record in self.records.values() if record.task_id == task_id]

    def list_sources(self, task_id: str) -> list[MemorySource]:
        return [source for source in self.sources.values() if source.task_id == task_id]

    def save_batch(
        self,
        *,
        sources: Sequence[MemorySource] = (),
        records: Sequence[MemoryRecord] = (),
        compactions: Sequence[object] = (),
        lease_guard: object | None = None,
    ) -> object:
        del lease_guard
        if compactions:
            raise MemoryStoreError("simulated compaction transaction failure")
        self.sources.update((source.id, source) for source in sources)
        self.records.update((record.id, record) for record in records)
        return None


def test_event_cursor_rejects_ambiguous_recovery_positions() -> None:
    with pytest.raises(ValidationError, match="index must equal processed event count"):
        MemoryEventCursor(
            next_event_index=2,
            last_event_id="tool:one",
            processed_event_ids=["tool:one"],
        )

    with pytest.raises(ValidationError, match="both processed and pending"):
        MemoryEventCursor(
            next_event_index=1,
            last_event_id="tool:one",
            processed_event_ids=["tool:one"],
            pending_event_ids=["tool:one"],
        )


@pytest.mark.parametrize("policy", ["legacy_v1", "task_local_v1"])
def test_manager_snapshot_replays_tool_event_without_duplicate_memory(
    tmp_path: Path, policy
) -> None:
    task = Task(id="manager-replay", goal="Inspect config", repository=str(tmp_path))
    runtime = SQLiteStore(tmp_path / "state.db")
    runtime.save_task(task)
    manager = MemoryManager(
        task.id,
        task.goal,
        task.repository,
        working_token_budget=512,
        store=runtime.memory,
        memory_policy=policy,
    )
    initial = manager.ingest_initial()
    call = ToolCall(id="read-once", name="read_file", arguments={"path": "config.py"})
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=True,
        output="1: MODE = 'safe'",
    )
    written = manager.ingest_tool(
        call,
        result,
        step_index=0,
        plan=None,
        changed_paths=[],
        diff="",
    )
    snapshot = MemoryManagerSnapshot.model_validate_json(manager.snapshot().model_dump_json())
    assert snapshot.memory_policy == policy
    if policy == "legacy_v1":
        assert "memory_policy" not in snapshot.model_dump()
    record_ids = {record.id for record in runtime.memory.list_records(task.id)}

    restored = MemoryManager(
        task.id,
        task.goal,
        task.repository,
        working_token_budget=512,
        store=runtime.memory,
        snapshot=snapshot,
        memory_policy="legacy_v1" if policy == "task_local_v1" else "task_local_v1",
    )
    replay = restored.ingest_tool(
        call,
        result,
        step_index=0,
        plan=None,
        changed_paths=[],
        diff="",
    )

    assert initial.event_index == 0
    assert written.event_index == 1
    assert replay.duplicate
    assert restored.memory_policy == policy
    assert replay.written_record_ids == ()
    assert restored.snapshot().cursor == snapshot.cursor
    assert {record.id for record in runtime.memory.list_records(task.id)} == record_ids


def test_task_local_keeps_constraints_and_verification_without_semantic_facts():
    manager = MemoryManager(
        "task-local",
        "Inspect config. Do not modify files.",
        "repository",
        working_token_budget=1024,
        memory_policy="task_local_v1",
    )
    assert manager.ingest_initial().semantic is None
    for index in range(3):
        call = ToolCall(id=f"read-{index}", name="read_file", arguments={"path": "audit.txt"})
        update = manager.ingest_tool(
            call,
            ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=True,
                output="\n".join(f"{j + 1}: audit-row={index}-{j}" for j in range(32)),
            ),
            step_index=index,
            plan=None,
            changed_paths=[],
            diff="",
        )
        assert update.semantic is None
    call = ToolCall(id="verify", name="run_tests", arguments={"command": ["pytest"]})
    update = manager.ingest_tool(
        call,
        ToolResult(call_id=call.id, tool_name=call.name, success=True, output="3 passed"),
        step_index=3,
        plan=None,
        changed_paths=[],
        diff="",
    )
    assert update.episode is not None
    assert update.episode.reference.outcome.value == "verified"
    assert update.promotion is not None and update.promotion.records == ()
    assert manager.snapshot().records_by_kind.get("semantic", 0) == 0
    assert manager.inactive_context_values() == []
    assert manager.semantic is None
    retrieval = manager.retrieve(
        plan=None,
        changed_paths=[],
        total_context_tokens=8000,
        retrieval_token_cap=1600,
        projection_mode="structured_v1",
    )
    assert retrieval.context is not None
    assert "Do not modify files" in str(retrieval.context.provider_payload)


def test_task_local_does_not_recall_or_invalidate_stored_semantic_history():
    store = CompressionFailingStore()
    legacy = MemoryManager(
        "existing-records", "Inspect MODE", "repository", working_token_budget=512, store=store
    )
    for index, value in enumerate(("old_mode", "new_mode")):
        call = ToolCall(id=f"read-{index}", name="read_file", arguments={"path": "config.py"})
        legacy.ingest_tool(
            call,
            ToolResult(
                call_id=call.id, tool_name=call.name, success=True, output=f"1: MODE = {value}"
            ),
            step_index=index,
            plan=None,
            changed_paths=[],
            diff="",
        )
    assert legacy.inactive_context_values()
    original_ids = set(store.records)
    manager = MemoryManager(
        "existing-records",
        "Inspect MODE",
        "repository",
        working_token_budget=512,
        store=store,
        memory_policy="task_local_v1",
    )
    retrieval = manager.retrieve(
        plan=None,
        changed_paths=[],
        total_context_tokens=8000,
        retrieval_token_cap=1600,
        projection_mode="structured_v1",
    )
    assert manager.inactive_context_values() == []
    assert retrieval.context is not None
    semantic_ids = {r.id for r in store.records.values() if r.kind.value == "semantic"}
    assert not semantic_ids.intersection(s.record_id for s in retrieval.context.selections)
    assert set(store.records) == original_ids


def test_manager_triggers_bounded_compression_at_active_watermark() -> None:
    manager = MemoryManager(
        "manager-compress",
        "Inspect repeated output",
        "repository",
        working_token_budget=512,
        compression_policy=MemoryCompressionPolicy(
            active_uncompressed_threshold=4,
            active_generation_threshold=100,
        ),
    )
    manager.ingest_initial()
    updates = []
    for index in range(4):
        call = ToolCall(
            id=f"read-{index}",
            name="read_file",
            arguments={"path": "src/service.py"},
        )
        updates.append(
            manager.ingest_tool(
                call,
                ToolResult(
                    call_id=call.id,
                    tool_name=call.name,
                    success=True,
                    output="repeated service observation",
                ),
                step_index=index,
                plan=None,
                changed_paths=[],
                diff="",
            )
        )

    compaction = updates[-1].compaction
    snapshot = manager.snapshot()
    assert compaction is not None
    assert compaction.report is not None
    assert compaction.report.generation == 1
    assert snapshot.compactions == 1
    assert snapshot.compression_output_tokens < snapshot.compression_input_tokens
    assert snapshot.records_written == 5
    assert sum(snapshot.records_by_kind.values()) == snapshot.records_written
    assert snapshot.records_by_status["active"] > 0
    assert snapshot.compression_duration_ms > 0
    assert snapshot.cursor.next_event_index == 5
    assert snapshot.cursor.pending_event_ids == []


def test_tiny_retrieval_budget_uses_legacy_context_without_disabling_memory() -> None:
    manager = MemoryManager(
        "manager-small-context",
        "Inspect config",
        "repository",
        working_token_budget=128,
    )
    manager.ingest_initial()
    call = ToolCall(id="small-read", name="read_file", arguments={"path": "config.py"})
    manager.ingest_tool(
        call,
        ToolResult(
            call_id=call.id,
            tool_name=call.name,
            success=True,
            output="1: MODE = 'safe'",
        ),
        step_index=0,
        plan=None,
        changed_paths=[],
        diff="",
    )

    retrieval = manager.retrieve(
        plan=None,
        changed_paths=[],
        total_context_tokens=256,
        retrieval_token_cap=1,
    )

    assert retrieval.context is None
    assert retrieval.fallback_reason is None
    assert not manager.fallback_active
    assert manager.snapshot().fallback_count == 0


def test_failed_compaction_preserves_active_records_and_activates_fallback() -> None:
    store = CompressionFailingStore()
    manager = MemoryManager(
        "manager-compression-failure",
        "Inspect repeated output",
        "repository",
        working_token_budget=512,
        store=store,
        compression_policy=MemoryCompressionPolicy(
            active_uncompressed_threshold=4,
            active_generation_threshold=100,
        ),
    )
    manager.ingest_initial()
    final_update = None
    for index in range(4):
        call = ToolCall(
            id=f"failed-compression-read-{index}",
            name="read_file",
            arguments={"path": "src/service.py"},
        )
        final_update = manager.ingest_tool(
            call,
            ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=True,
                output="repeated service observation",
            ),
            step_index=index,
            plan=None,
            changed_paths=[],
            diff="",
        )

    assert final_update is not None
    assert final_update.compaction is None
    assert final_update.fallback_reason is not None
    assert "compression failed" in final_update.fallback_reason
    assert manager.fallback_active
    assert all(record.status.value == "active" for record in store.records.values())
    assert manager.snapshot().cursor.pending_event_ids == []
