"""Reproducible, Provider-free P3-02 context and parameter acceptance report."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from datetime import UTC, datetime
from pathlib import Path

from paraloop.context.builder import ContextBuilder, parse_context_block
from paraloop.context.engine import ContextEngine
from paraloop.context.models import ExecutionStateV1
from paraloop.context.prompts import LAYERED_SYSTEM_PROMPT
from paraloop.domain import ToolCall
from paraloop.memory.notes import TaskNoteContentV1
from paraloop.providers.base import ModelMessage, ToolSpec

SEED = 30202
FIXED_TIME = datetime(2026, 1, 1, tzinfo=UTC)
GOAL_REF = "history:h-" + "a" * 64
FIXTURE = Path("tests/fixtures/failure_evidence/smoke_snapshot.json")


def _tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name=name,
            description=description,
            parameters={"type": "object", "properties": {"ref": {"type": "string"}}},
        )
        for name, description in (
            ("read_history", "Read a bounded historical evidence page."),
            ("rewrite_todo_list", "Revise the single task TODO list."),
            ("update_todo_status", "Change one TODO status."),
            ("write_task_note", "Write an explicit task note revision."),
        )
    ]


def _root() -> list[ModelMessage]:
    return [
        ModelMessage(role="system", content=LAYERED_SYSTEM_PROMPT),
        ModelMessage(role="user", content="Original user requirement: preserve all constraints."),
    ]


def _state(revision: int = 0) -> ExecutionStateV1:
    return ExecutionStateV1(
        goal_ref=GOAL_REF,
        current_step=f"inspect revision {revision}",
    )


def _note(index: int) -> TaskNoteContentV1:
    marker = random.Random(SEED + index).randrange(1_000_000)
    return TaskNoteContentV1(
        note_id=f"note-{index:03d}",
        kind="hypothesis",
        text=f"Hypothesis {index:03d} marker {marker}: inspect referenced evidence.",
        created_at=FIXED_TIME,
    )


def _fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _simulate(
    ordinary_limit: int,
    *,
    state_cap: int,
    stale_ratio: float,
    soft_compaction: bool,
    workload: str,
) -> dict[str, object]:
    builder = ContextBuilder(
        ordinary_limit=ordinary_limit, state_cap=state_cap, stale_ratio=stale_ratio
    )
    tools = _tools()
    messages = _root()
    publication = None
    epoch_number = 0
    additions = 0
    rebases = 0
    reprocessed_tokens = 0
    total_input = 0
    max_occupancy = 0
    pause_reason = None
    notes: list[TaskNoteContentV1] = []
    for revision in range(100):
        if workload == "notes":
            notes.append(_note(revision))
        state = _state(revision if workload == "state_revisions" else 0)
        result = builder.build(
            epoch_id=f"offline-{epoch_number}",
            messages=messages,
            tools=tools,
            state=state,
            notes=notes,
            publication=publication,
        )
        if result.decision.action == "pause":
            pause_reason = result.decision.reason
            break
        should_rebase = (
            result.decision.action == "rebase"
            and (soft_compaction or result.decision.candidate_input_tokens > ordinary_limit)
        ) or (soft_compaction and result.decision.action == "compact")
        if should_rebase:
            old_indices = set() if publication is None else set(publication.message_indices)
            retained = [
                message for index, message in enumerate(messages) if index not in old_indices
            ]
            epoch_number += 1
            rebases += 1
            reprocessed_tokens += ContextEngine.estimate_messages(retained)
            result = builder.build(
                epoch_id=f"offline-{epoch_number}",
                messages=retained,
                tools=tools,
                state=state,
                notes=notes,
            )
            if result.decision.action in {"pause", "rebase"}:
                pause_reason = result.decision.reason
                break
        if result.decision.candidate_input_tokens > ordinary_limit:
            pause_reason = "ordinary_input_limit_exceeded"
            break
        additions += len(result.publication.message_indices) - (
            0 if should_rebase or publication is None else len(publication.message_indices)
        )
        messages = result.messages
        publication = result.publication
        total_input += result.decision.candidate_input_tokens
        max_occupancy = max(max_occupancy, result.decision.candidate_input_tokens)
        for message in messages:
            if message.content.startswith("PATCHLOOP_CONTEXT_V1"):
                assert parse_context_block(message) is not None
    return {
        "continued_steps": revision + 1 if pause_reason is None else revision,
        "paused": pause_reason is not None,
        "pause_reason": pause_reason,
        "correctness": pause_reason is None and max_occupancy <= ordinary_limit,
        "append_count": additions,
        "rebase_count": rebases,
        "reprocessed_estimated_tokens": reprocessed_tokens,
        "total_estimated_input_tokens": total_input,
        "max_estimated_input_tokens": max_occupancy,
        "provider_cache_hit_tokens": None,
        "provider_cost_usd": None,
    }


def build_report(fixture_path: Path = FIXTURE) -> dict[str, object]:
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    expected = fixture["expected"]
    tools = _tools()
    root = _root()
    state = _state()
    sample_notes = [_note(index) for index in range(100)]
    parallel_messages = [
        *_root(),
        ModelMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="call-a", name="read_history", arguments={"ref": "history:a"}),
                ToolCall(id="call-b", name="read_history", arguments={"ref": "history:b"}),
            ],
        ),
        ModelMessage(role="tool", content="evidence a", tool_call_id="call-a"),
        ModelMessage(role="tool", content="evidence b", tool_call_id="call-b"),
    ]
    ContextEngine(max_tokens=24_000, max_tool_output_chars=8_000, recent_steps=4).build_append_only(
        parallel_messages, tools, max_input_tokens=24_000
    )
    long_note = TaskNoteContentV1(
        note_id="long-note", kind="hypothesis", text="x" * 2_000, created_at=FIXED_TIME
    )
    long_note_result = ContextBuilder(ordinary_limit=2_400).build(
        epoch_id="offline-0", messages=root, tools=tools, state=state, notes=[long_note]
    )
    scenarios = {
        "unchanged_state_100": {
            "revisions": 100,
            "state_hash": _fingerprint(state.model_dump(mode="json")),
            "result": _simulate(
                2_400,
                state_cap=512,
                stale_ratio=0.20,
                soft_compaction=True,
                workload="unchanged",
            ),
        },
        "state_revisions_100": {
            "revisions": 100,
            "last_hash": _fingerprint(_state(99).model_dump(mode="json")),
        },
        "notes_100": {
            "count": len(sample_notes),
            "content_hash": _fingerprint([note.model_dump(mode="json") for note in sample_notes]),
        },
        "user_correction": {
            "message": "Correction: do not change the public API.",
            "role": "user_input",
            "content_hash": _fingerprint("Correction: do not change the public API."),
        },
        "oversized_note": {
            "chars": 2_000,
            "content_hash": _fingerprint("x" * 2_000),
            "omitted": long_note.ref in long_note_result.omitted_refs,
        },
        "parallel_tools": {
            "call_ids": ["call-a", "call-b"],
            "paired_result_count": 2,
            "estimated_input_tokens": ContextEngine.estimate_messages(parallel_messages)
            + ContextEngine.estimate_tools(tools),
            "messages_hash": _fingerprint(
                [message.model_dump(mode="json") for message in parallel_messages]
            ),
        },
    }
    budgets: dict[str, object] = {}
    matrix: dict[str, object] = {}
    for ordinary_limit in (2_400, 8_000, 24_000):
        initial = ContextBuilder(ordinary_limit=ordinary_limit).build(
            epoch_id="offline-0", messages=root, tools=tools, state=state
        )
        mandatory = ContextEngine.estimate_messages(root) + ContextEngine.estimate_tools(tools)
        budgets[str(ordinary_limit)] = {
            "mandatory_root_and_tools_tokens": mandatory,
            "state_tokens": initial.token_bill.execution_state,
            "initial_candidate_tokens": initial.decision.candidate_input_tokens,
            "initial_action": initial.decision.action,
            "old_protocol_snapshot_tokens": expected["snapshot_tokens"],
            "old_protocol_message_limit": expected["memory_message_limit"],
            "old_protocol_pause": expected["snapshot_tokens"] > expected["memory_message_limit"],
        }
        variants = {}
        for state_cap in (256, 512):
            for stale_ratio in (0.10, 0.20):
                key = f"state{state_cap}_stale{int(stale_ratio * 100)}"
                variants[key] = {
                    workload: _simulate(
                        ordinary_limit,
                        state_cap=state_cap,
                        stale_ratio=stale_ratio,
                        soft_compaction=True,
                        workload=workload,
                    )
                    for workload in ("state_revisions", "notes")
                }
        variants["no_soft_compaction"] = {
            workload: _simulate(
                ordinary_limit,
                state_cap=512,
                stale_ratio=0.20,
                soft_compaction=False,
                workload=workload,
            )
            for workload in ("state_revisions", "notes")
        }
        matrix[str(ordinary_limit)] = variants
    return {
        "schema_version": "patchloop.layered-context-acceptance.v1",
        "seed": SEED,
        "estimator": "ContextEngine.estimate_messages+estimate_tools",
        "provider_calls": 0,
        "source_fixture_sha256": hashlib.sha256(fixture_path.read_bytes()).hexdigest(),
        "tool_spec_hash": _fingerprint([tool.model_dump(mode="json") for tool in tools]),
        "scenarios": scenarios,
        "budgets": budgets,
        "parameter_matrix": matrix,
        "real_cache_hit": None,
        "real_cost_usd": None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    report = build_report(arguments.fixture)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
