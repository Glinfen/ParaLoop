"""Regression for the small-window/repeated-assignment memory rebase dead end."""

import hashlib
import json

from patchloop.domain import Task, TaskBudget, ToolCall
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse, ModelUsage
from patchloop.runtime import AgentRuntime
from patchloop.tools import ReadFileTool, ToolContext, ToolGateway


def test_default_small_window_compacts_repeated_assignment_logs(tmp_path):
    paths = [f"record-{i:02d}.txt" for i in range(1, 13)]
    for number, path in enumerate(paths, 1):
        rows = [f"Record {number}"]
        for j in range(32):
            digest = hashlib.sha256(f"baseline:{number}:{j}".encode()).hexdigest()[:20]
            rows.append(
                f"audit-row={j:02d} sample={digest} operation=read status=ok latency_ms={j + 3}"
            )
        (tmp_path / path).write_text("\n".join(rows), encoding="utf-8")

    class Provider(FakeProvider):
        summaries = 0

        def complete(self, messages, tools):
            if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
                self.summaries += 1
                return ModelResponse(
                    content=json.dumps(
                        {
                            "constraints": ["Read only"],
                            "paths": [],
                            "decisions": [],
                            "failures": [],
                            "tests": [],
                            "unfinished": ["Read remaining records"],
                            "next_step": "Continue with the next unread file.",
                        }
                    ),
                    usage=ModelUsage(input_tokens=100, output_tokens=20),
                )
            return super().complete(messages, tools)

    provider = Provider(
        [
            *[
                ModelResponse(
                    tool_calls=[
                        ToolCall(id=f"read-{i}", name="read_file", arguments={"path": path})
                    ]
                )
                for i, path in enumerate(paths)
            ],
            ModelResponse(content="done"),
        ]
    )
    store = SQLiteStore(tmp_path / "state.sqlite")
    trace = EventLogger(tmp_path / "trace.jsonl")
    task = Task(
        id="task-local-regression",
        goal="Read the record files in order. Do not modify files.",
        repository=str(tmp_path),
        budget=TaskBudget(max_context_tokens=8000, max_steps=16),
    )
    runtime = AgentRuntime(
        provider, ToolGateway(ToolContext(tmp_path), [ReadFileTool()]), trace, store
    )
    result = runtime.run(task)
    assert result.status.value == "completed", result.report.summary
    assert result.report.context_compactions == provider.summaries > 0
    assert result.report.tool_calls == len(paths)
    assert result.report.semantic_facts_created == result.report.semantic_facts_superseded == 0
    assert not any(r.kind.value == "semantic" for r in store.memory.list_records(task.id))
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.memory_manager.memory_policy == "task_local_v1"
    assert checkpoint.memory_publication_state.invalidated_values == []
    decisions = [e.data for e in trace.read() if e.type == "cache.compression.decision"]
    assert decisions
    assert not any(
        "memory_snapshot_limit_exceeded" in d["rebase_observation"]["constraints"]
        for d in decisions
    )
