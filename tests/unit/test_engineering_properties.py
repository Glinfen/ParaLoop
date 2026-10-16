"""Bounded offline properties over real renderers and persisted plan transitions."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

import patchloop.persistence.task_mutations as task_mutations
from patchloop.context.tool_batch import bound_tool_batch
from patchloop.domain import Plan, PlanItem, Task, ToolCall
from patchloop.persistence import SQLiteStore, StateConsistencyError, connect_write
from patchloop.security import SecretRedactor
from patchloop.tools import ReadFileTool, ToolContext, ToolGateway
from patchloop.tools.plan import PlanRevisionService, TodoInputError, UpdateTodoStatusInput


@settings(max_examples=50, derandomize=True)
@given(
    suffix=st.text(alphabet="abcdefghijklmnop0123456789", min_size=8, max_size=80),
    depth=st.integers(1, 3),
    escapes=st.integers(1, 3),
)
def test_redaction_stays_stable_across_json_layers(suffix, depth, escapes):
    redactor = SecretRedactor()
    text = "code: secret=[REDACTED]" + suffix + "\\" * escapes + '", invoked=True)'
    for _ in range(depth):
        text = json.dumps({"visible_text": text}, ensure_ascii=False)
    safe = redactor.redact_text(text)
    assert suffix not in safe
    assert redactor.redact_text(safe) == safe
    for _ in range(depth):
        safe = json.loads(safe)["visible_text"]
    assert "invoked=True" in safe


# The file is deliberately overwritten and the gateway rebuilt for every example.
@settings(
    max_examples=50, derandomize=True, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    lines=st.lists(st.text(alphabet='abc 中\\"', max_size=1800), min_size=1, max_size=7),
    page_size=st.integers(50, 4000),
    allowance=st.integers(2800, 8000),
)
def test_read_pages_and_batch_trimming_preserve_contiguous_cursors(
    tmp_path, lines, page_size, allowance
):
    # A final nonempty line makes EOF unambiguous under splitlines().
    lines = [*lines, "EOF"]
    (tmp_path / "source.txt").write_text("\n".join(lines), encoding="utf-8")
    context = ToolContext(tmp_path)
    context.tool_contract_version = "recovery_v1"
    context.exploration_policy = "bounded_v1"
    context.tool_output_policy = "bounded_evidence_v2"
    gateway = ToolGateway(context, [ReadFileTool()])
    cursor = (1, 0)
    collected = [""] * len(lines)
    for page_index in range(400):
        call = ToolCall(
            id=f"page-{page_index}",
            name="read_file",
            arguments={
                "path": "source.txt",
                "start_line": cursor[0],
                "start_offset": cursor[1],
                "max_chars": page_size,
            },
        )
        result = gateway.execute("task", call)
        assert result.success, result.output
        messages = bound_tool_batch(
            "task",
            [result],
            per_tool_chars=allowance,
            fits=lambda messages: True,
            redactor=SecretRedactor(),
            exploration_policy="bounded_v1",
            tool_output_policy="bounded_evidence_v2",
            calls=[call],
        )
        shown = json.loads(messages[0].content)
        rows = shown["output"]
        assert rows, "the bounded page must make progress at this allowance"
        for row in rows:
            assert row["line"] == cursor[0]
            assert row.get("start_offset", 0) == cursor[1]
            collected[cursor[0] - 1] += row["text"]
            next_cursor = (row["next_start_line"], row["next_start_offset"])
            assert next_cursor > cursor
            cursor = next_cursor
        assert (shown["next_start_line"], shown["next_start_offset"]) == cursor
        if cursor[0] > len(lines):
            break
    else:
        pytest.fail("paging did not reach EOF")
    assert collected == lines


class TodoTransactions(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.directory = TemporaryDirectory(prefix="patchloop-todo-")
        self.root = Path(self.directory.name)
        self.store = SQLiteStore(self.root / "state.db")
        self.task = self.store.create_task(
            Task(
                goal="Inspect",
                repository=str(self.root),
                plan=Plan(items=[PlanItem(id="one", description="Inspect")]),
            )
        )
        self.pending = None
        self.expected_revision = 1

    def current(self):
        return self.store.get_task(self.task.id)

    @rule(status=st.sampled_from(["pending", "in_progress", "completed", "cancelled"]))
    def prepare(self, status):
        task = self.current()
        context = ToolContext(self.root)
        context.plan = task.plan
        before = task.model_dump_json()
        self.pending, _ = PlanRevisionService.update_status(
            context,
            UpdateTodoStatusInput(
                expected_revision=task.plan.revision,
                item_id="one",
                status=status,
                reason="new observation",
            ),
        )
        assert self.current().model_dump_json() == before

    @rule()
    def commit_or_replay(self):
        if self.pending is None:
            return
        task = self.current()
        if self.pending.expected_revision != task.plan.revision:
            with pytest.raises(StateConsistencyError), connect_write(self.store.path) as connection:
                task_mutations.apply_task_mutation_tx(
                    self.store._resources,
                    connection,
                    task,
                    ToolCall(id="commit", name="update_todo_status"),
                    self.pending,
                )
        else:
            with connect_write(self.store.path) as connection:
                task_mutations.apply_task_mutation_tx(
                    self.store._resources,
                    connection,
                    task,
                    ToolCall(id="commit", name="update_todo_status"),
                    self.pending,
                )
            self.expected_revision += 1

    @rule()
    def reject_stale_input(self):
        task = self.current()
        context = ToolContext(self.root)
        context.plan = task.plan
        with pytest.raises(TodoInputError):
            PlanRevisionService.update_status(
                context,
                UpdateTodoStatusInput(
                    expected_revision=task.plan.revision + 1, item_id="one", status="completed"
                ),
            )

    @invariant()
    def persisted_identity_and_revision(self):
        plan = self.current().plan
        assert plan.revision == self.expected_revision
        assert [item.id for item in plan.items] == ["one"]

    def teardown(self):
        self.directory.cleanup()


TestTodoTransactions = TodoTransactions.TestCase
TestTodoTransactions.settings = settings(
    max_examples=50, stateful_step_count=20, derandomize=True, deadline=None
)
