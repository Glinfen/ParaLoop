import shutil
from pathlib import Path

from patchloop.domain import ErrorKind, Task, TaskStatus, ToolCall
from patchloop.events import EventLogger
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.sandbox import LocalProcessSandbox
from patchloop.tools import (
    ApplyPatchTool,
    PermissionLevel,
    ReadFileTool,
    RunTestsTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    UpdatePlanTool,
)


def test_agent_replans_and_recovers_from_failed_patch(tmp_path: Path) -> None:
    source = Path(__file__).parents[2] / "benchmarks" / "fixtures" / "calculator_bug"
    repository = tmp_path / "calculator_bug"
    shutil.copytree(source, repository)
    trace = EventLogger(tmp_path / "trace.jsonl")
    gateway = ToolGateway(
        ToolContext(repository, LocalProcessSandbox()),
        [ReadFileTool(), UpdatePlanTool(), ApplyPatchTool(), RunTestsTool()],
        trace,
        ToolPolicy(
            frozenset({PermissionLevel.READ, PermissionLevel.WRITE, PermissionLevel.EXECUTE})
        ),
    )
    test_arguments = {"command": ["python", "-m", "pytest", "-q", "test_calculator.py"]}
    correct_patch_arguments = {
        "path": "calculator.py",
        "edits": [
            {
                "old_text": "return dividend + divisor",
                "new_text": "return dividend / divisor",
            }
        ],
    }
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall(name="read_file", arguments={"path": "calculator.py"})]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        name="update_plan",
                        arguments={
                            "items": [
                                {"description": "Attempt repair", "status": "running"},
                                {"description": "Verify", "status": "pending"},
                            ]
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        name="apply_patch",
                        arguments={
                            "path": "calculator.py",
                            "edits": [
                                {
                                    "old_text": "return dividend // divisor",
                                    "new_text": "return dividend + divisor",
                                }
                            ],
                        },
                    )
                ]
            ),
            ModelResponse(tool_calls=[ToolCall(name="run_tests", arguments=test_arguments)]),
            # This premature write must be denied until the failed test is reflected in a plan.
            ModelResponse(
                tool_calls=[ToolCall(name="apply_patch", arguments=correct_patch_arguments)]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        name="update_plan",
                        arguments={
                            "items": [
                                {
                                    "description": "Correct failed repair",
                                    "status": "running",
                                    "evidence": ["pytest expected 2.5 but received 7"],
                                },
                                {"description": "Verify again", "status": "pending"},
                            ]
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[ToolCall(name="apply_patch", arguments=correct_patch_arguments)]
            ),
            ModelResponse(tool_calls=[ToolCall(name="run_tests", arguments=test_arguments)]),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        name="update_plan",
                        arguments={
                            "items": [
                                {
                                    "description": "Correct failed repair",
                                    "status": "completed",
                                    "evidence": ["calculator.py uses true division"],
                                },
                                {
                                    "description": "Verify again",
                                    "status": "completed",
                                    "evidence": ["1 passed"],
                                },
                            ]
                        },
                    )
                ]
            ),
            ModelResponse(content="Recovered from the failed attempt and verified the fix."),
        ]
    )

    result = AgentRuntime(provider, gateway, trace).run(
        Task(goal="Repair divide with recovery", repository=str(repository))
    )

    assert result.status is TaskStatus.COMPLETED
    assert result.plan is not None and result.plan.revision == 3
    assert result.report is not None
    assert result.report.replans == 1
    assert [record.passed for record in result.report.validations] == [False, True]
    assert result.report.validations[0].error_kind is ErrorKind.TEST_FAILURE
    assert "return dividend / divisor" in (repository / "calculator.py").read_text(encoding="utf-8")
    events = trace.read()
    failures = [
        event
        for event in events
        if event.type == "tool.completed" and event.data["result"]["error_kind"] == "test_failure"
    ]
    assert len(failures) == 1


def test_adaptive_todo_corrects_locally_then_replans_after_failed_verification(
    tmp_path: Path,
) -> None:
    from patchloop.domain import TaskBudget, TaskExecutionConfig
    from patchloop.persistence import SQLiteStore
    from patchloop.tools import RewriteTodoListTool, WriteFileTool
    from tests.support.layered_harness_fixtures import bound_fake

    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / "test_value.py").write_text("def test_value():\n    assert False\n")
    commands = ["python", "-m", "pytest", "-q", "test_value.py", "-p", "no:cacheprovider"]
    call_ids = []

    def call(name, **arguments):
        tool_call = ToolCall(name=name, arguments=arguments)
        call_ids.append(tool_call.id)
        return ModelResponse(tool_calls=[tool_call])

    provider = bound_fake(
        [
            call("write_file", path="missing.py", content="unused"),
            call(
                "write_file", path="test_value.py", content="def test_value():\n    assert False\n"
            ),
            call("run_tests", command=commands),
            call(
                "write_file", path="test_value.py", content="def test_value():\n    assert True\n"
            ),
            call(
                "rewrite_todo_list",
                expected_revision=0,
                items=[{"description": "Fix the failing assertion", "status": "in_progress"}],
            ),
            call(
                "write_file", path="test_value.py", content="def test_value():\n    assert True\n"
            ),
            call("run_tests", command=commands),
            ModelResponse(content="Fixed test_value.py; the targeted test passed."),
        ]
    )
    store = SQLiteStore(tmp_path / "state.db")
    gateway = ToolGateway(
        ToolContext(repository, LocalProcessSandbox()),
        [WriteFileTool(), RunTestsTool(), RewriteTodoListTool()],
        policy=ToolPolicy(
            frozenset({PermissionLevel.READ, PermissionLevel.WRITE, PermissionLevel.EXECUTE})
        ),
    )
    task = Task(
        goal="Correct test_value.py",
        repository=str(repository),
        budget=TaskBudget(max_steps=9, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(),
    )
    result = AgentRuntime(provider, gateway, state_store=store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert result.plan.revision == 1
    assert [record.passed for record in result.report.validations] == [False, True]
    results = [store.get_tool_result(task.id, call_id) for call_id in call_ids]
    assert results[0].failure.code == "file_not_found"
    assert results[1].success
    assert results[3].failure.code == "replan_required"
    assert results[5].success
    assert "PATCHLOOP_LAYERED_TODO_V2" in provider.requests[0][0][0].content
