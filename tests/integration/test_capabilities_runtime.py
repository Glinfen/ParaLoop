"""Opt-in observations survive the same receipts and request boundaries."""

import json

import pytest

from patchloop.context.builder import parse_context_block
from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.evaluation.swebench import SWEBenchSandbox
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.sandbox import DockerSandbox, DockerSandboxConfig
from patchloop.tools import PermissionLevel, ToolContext, ToolGateway, ToolPolicy, WriteFileTool
from tests.support.layered_harness_fixtures import fixture_binding


@pytest.mark.parametrize("tool_name", ["run_command", "run_tests"])
def test_head_tail_reaches_next_model_request(tmp_path, tool_name):
    from patchloop.context.engine import ContextEngine
    from patchloop.sandbox import SandboxResult
    from patchloop.sandbox_output import CapturedOutput
    from patchloop.tools import RunCommandTool, RunTestsTool

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            return SandboxResult(
                exit_code=0,
                output="legacy tail",
                backend="local",
                captured=CapturedOutput(
                    stdout_head="FIRST_ERROR\n" + "detail\n" * 2000,
                    stdout_tail="detail\n" * 2000 + "FINAL_SUMMARY",
                    stdout_chars=100_000,
                    stdout_bytes=100_000,
                ),
            )

    command = ["git", "status"] if tool_name == "run_command" else ["python", "-m", "pytest"]
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="check", name=tool_name, arguments={"command": command})]
            ),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    task = Task(
        goal="Inspect command output",
        repository=str(tmp_path),
        budget=TaskBudget.for_new_task(max_context_tokens=12000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(
            allowed_permissions=["execute"],
            command_output_presentation="head_tail_v1",
            sandbox_backend="local",
        ),
    )
    gateway = ToolGateway(
        ToolContext(tmp_path, Sandbox()),
        [RunCommandTool(), RunTestsTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.EXECUTE}), require_plan_for_mutations=False),
    )
    result = AgentRuntime(provider, gateway, state_store=SQLiteStore(tmp_path / "state.db")).run(
        task
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    message = next(msg for msg in provider.requests[1][0] if msg.tool_call_id == "check")
    shown = json.loads(message.content)
    assert "FIRST_ERROR" in shown["output"]["stdout"]
    assert "FINAL_SUMMARY" in shown["output"]["stdout"]
    assert ContextEngine.estimate_message(message) <= 2500
    assert shown["history_capture_incomplete"] is False


@pytest.mark.parametrize("crash", [False, "after", "before"])
def test_edit_diagnostic_delivered_and_replayed_without_rechecking(tmp_path, monkeypatch, crash):
    from patchloop.tools import syntax

    class Store(SQLiteStore):
        interrupted = False

        def commit_effect(self, effect, **kwargs):
            if crash == "before" and not self.interrupted:
                self.interrupted = True
                raise KeyboardInterrupt("before receipt")
            result = super().commit_effect(effect, **kwargs)
            if crash and not self.interrupted:
                self.interrupted = True
                raise KeyboardInterrupt("after receipt")
            return result

    source = tmp_path / "a.py"
    source.write_text("pass")
    checked = []
    check = syntax.check_python_edit

    def record(*args, **kwargs):
        checked.append(args[0])
        return check(*args, **kwargs)

    monkeypatch.setattr(syntax, "check_python_edit", record)
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="bad", name="write_file", arguments={"path": "a.py", "content": "x = ("}
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="fix", name="write_file", arguments={"path": "a.py", "content": "x = 1"}
                    )
                ]
            ),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    store = Store(tmp_path / "state.db")
    task = Task(
        goal="Edit Python",
        repository=str(tmp_path),
        budget=TaskBudget.for_new_task(max_context_tokens=8000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(
            allowed_permissions=["write"],
            post_edit_diagnostics="python_compile_v1",
        ),
    )

    def runtime():
        gateway = ToolGateway(
            ToolContext(tmp_path),
            [WriteFileTool()],
            policy=ToolPolicy(frozenset({PermissionLevel.WRITE})),
        )
        return AgentRuntime(provider, gateway, state_store=store)

    if crash:
        with pytest.raises(KeyboardInterrupt, match="receipt"):
            runtime().run(task)
        checkpoint = store.get_checkpoint(task.id)
        result = runtime().resume(store.get_task(task.id), checkpoint)
    else:
        result = runtime().run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert checked == ["bad", "fix"]
    bad = store.get_tool_result(task.id, "bad")
    assert bad.success == (crash != "before")
    if crash == "before":
        assert bad.post_edit_diagnostics is None and bad.recovery_source == "interrupted_unknown"
    else:
        assert store.get_tool_result(task.id, "bad").post_edit_diagnostics.status == "invalid"
    assert store.get_tool_result(task.id, "fix").post_edit_diagnostics.status == "clean"
    receipt_message = next(msg for msg in provider.requests[1][0] if msg.tool_call_id == "bad")
    if crash == "before":
        assert "may already have taken effect" in receipt_message.content
    else:
        assert (
            "post_edit_diagnostics" in receipt_message.content
            and "invalid" in receipt_message.content
        )
    assert result.report.failed_tool_calls == 0 and not result.report.validations


@pytest.mark.parametrize("backend", [DockerSandbox, SWEBenchSandbox])
@pytest.mark.parametrize("preflight_succeeded", [False, True])
def test_environment_cwd_matches_default_execution_directory(
    tmp_path, monkeypatch, backend, preflight_succeeded
):
    from patchloop.tools import ReadFileTool
    from patchloop.workspace.git import GitAdapter
    from patchloop.workspace.observation import WorkspaceObserver

    sandbox = backend(DockerSandboxConfig(user="1000:1000"))

    def observe(self, repository):
        # Simulate evidence from an earlier preflight in the current execution;
        # runtime binding clears the cache before its first request.
        if preflight_succeeded:
            sandbox._preflight_cache.add((str(repository),))
        return {
            "head": "a" * 40,
            "branch": "main",
            "staged": 0,
            "unstaged": 0,
            "conflicts": 0,
            "untracked": False,
            "availability": "available",
        }

    def unexpected(*args, **kwargs):
        pytest.fail("environment observation must not launch a container or preflight")

    monkeypatch.setattr(GitAdapter, "observe_workspace", observe)
    monkeypatch.setattr(sandbox, "execute", unexpected)
    monkeypatch.setattr(sandbox, "_ensure_preflight", unexpected)
    gateway = ToolGateway(ToolContext(tmp_path, sandbox), [ReadFileTool()])
    task = Task(
        goal="Inspect environment",
        repository=str(tmp_path),
        budget=TaskBudget.for_new_task(max_context_tokens=12000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(environment_observation="workspace_v1"),
    )
    observer = WorkspaceObserver()
    observer.prepare(task, gateway, 0, 0)
    expected_cwd = sandbox.effective_cwd(tmp_path)
    assert observer.current["cwd"] == expected_cwd
    assert observer.current["container_workspace"] == (
        "/workspace" if preflight_succeeded else "unknown"
    )
    assert str(tmp_path).startswith(observer.current["workspace_ref"].removesuffix("…"))
    assert observer.current["workspace_ref"] != expected_cwd

    provider = FakeProvider([ModelResponse(content="Done")])
    provider.binding = fixture_binding()
    result = AgentRuntime(provider, gateway, state_store=SQLiteStore(tmp_path / "state.db")).run(
        task
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    blocks = [parse_context_block(message) for message in provider.requests[0][0]]
    envs = [block["payload"] for block in blocks if block and block["kind"] == "environment"]
    assert len(envs) == 1
    assert envs[0]["cwd"] == expected_cwd
    assert envs[0]["workspace_ref"] == observer.current["workspace_ref"]
    if preflight_succeeded:
        assert envs[0]["container_workspace"] == "/workspace"
    else:
        assert "container_workspace" not in envs[0]


def test_workspace_observation_refreshes_once_after_write_and_preserves_prefix(
    tmp_path, monkeypatch
):
    from patchloop.tools import ReadFileTool
    from patchloop.workspace import observation as environment

    (tmp_path / "a.txt").write_text("before")
    samples = []

    def observe(self, repository):
        samples.append(repository)
        return {
            "head": "a" * 40,
            "branch": "main",
            "staged": 0,
            "unstaged": int((repository / "a.txt").read_text() == "after"),
            "conflicts": 0,
            "untracked": False,
            "availability": "available",
        }

    monkeypatch.setattr(environment.GitAdapter, "observe_workspace", observe)
    monkeypatch.setattr(environment, "monotonic", lambda: 1.0)
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "a.txt"})]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="write",
                        name="write_file",
                        arguments={"path": "a.txt", "content": "after"},
                    )
                ]
            ),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()
    gateway = ToolGateway(
        ToolContext(tmp_path),
        [ReadFileTool(), WriteFileTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.READ, PermissionLevel.WRITE})),
    )
    task = Task(
        goal="Observe",
        repository=str(tmp_path),
        budget=TaskBudget.for_new_task(max_context_tokens=12000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(
            allowed_permissions=["read", "write"], environment_observation="workspace_v1"
        ),
    )
    result = AgentRuntime(provider, gateway, state_store=SQLiteStore(tmp_path / "state.db")).run(
        task
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(samples) == 2
    blocks = [[parse_context_block(msg) for msg in request[0]] for request in provider.requests]
    envs = [
        [block for block in group if block and block["kind"] == "environment"] for group in blocks
    ]
    assert list(map(len, envs)) == [1, 1, 2]
    assert envs[0][0] == envs[2][0]
    assert '"unstaged": 1' in json.dumps(envs[2][-1])


@pytest.mark.parametrize(
    "field,value",
    [
        ("post_edit_diagnostics", "python_compile_v1"),
        ("command_output_presentation", "head_tail_v1"),
        ("environment_observation", "workspace_v1"),
        ("command_workdir_policy", "repository_relative_v1"),
        ("tool_scheduling_policy", "read_parallel_v1"),
        ("output_recovery_policy", "history_hint_v1"),
        ("edit_recovery_policy", "last_edit_v1"),
        ("repair_feedback_policy", "repeat_check_v1"),
    ],
)
def test_checkpoint_capability_mismatch_rejected_before_provider(tmp_path, field, value):
    from patchloop.persistence import CheckpointSchemaError
    from patchloop.tools import ReadFileTool
    from tests.integration.test_context_recovery import _CrashAfterFirstStep

    (tmp_path / "a.txt").write_text("data")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(name="read_file", arguments={"path": "a.txt"}),
                ]
            )
        ]
    )
    provider.binding = fixture_binding()
    store = _CrashAfterFirstStep(tmp_path / "state.db")
    gateway = ToolGateway(ToolContext(tmp_path), [ReadFileTool()])
    runtime = AgentRuntime(provider, gateway, state_store=store)
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget.for_new_task(max_context_tokens=12000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(),
    )
    with pytest.raises(KeyboardInterrupt):
        runtime.run(task)
    checkpoint = store.get_checkpoint(task.id).model_copy(update={"capabilities": {field: value}})
    with pytest.raises(CheckpointSchemaError, match="capability configuration mismatch"):
        runtime.resume(store.get_task(task.id), checkpoint)
    assert len(provider.requests) == 1


def test_pending_request_keeps_environment_until_next_new_request(tmp_path, monkeypatch):
    from patchloop.tools import ReadFileTool
    from patchloop.workspace import observation as environment

    class Store(SQLiteStore):
        armed = True
        frozen = None

        def begin_provider_request(self, request, **kwargs):
            result = super().begin_provider_request(request, **kwargs)
            if self.armed:
                self.armed = False
                self.frozen = request
                raise KeyboardInterrupt("request frozen")
            return result

    (tmp_path / "a.txt").write_text("data")
    samples = []

    def observe(self, repository):
        samples.append(repository)
        return {
            "head": str(len(samples)) * 40,
            "branch": "main",
            "staged": 0,
            "unstaged": 0,
            "conflicts": 0,
            "untracked": False,
            "availability": "available",
        }

    monkeypatch.setattr(environment.GitAdapter, "observe_workspace", observe)
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget.for_new_task(max_context_tokens=12000, max_cost_usd=None),
        execution=TaskExecutionConfig.for_new_task(environment_observation="workspace_v1"),
    )
    store = Store(tmp_path / "state.db")
    provider = FakeProvider(
        [
            ModelResponse(tool_calls=[ToolCall(name="read_file", arguments={"path": "a.txt"})]),
            ModelResponse(content="Done"),
        ]
    )
    provider.binding = fixture_binding()

    def runtime():
        return AgentRuntime(
            provider, ToolGateway(ToolContext(tmp_path), [ReadFileTool()]), state_store=store
        )

    with pytest.raises(KeyboardInterrupt, match="request frozen"):
        runtime().run(task)
    assert len(samples) == 1 and not provider.requests
    checkpoint = store.get_checkpoint(task.id)
    frozen_messages = list(checkpoint.messages)
    result = runtime().resume(store.get_task(task.id), checkpoint)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(samples) == 2
    assert provider.requests[0][0] == frozen_messages
    assert any(
        "2222222222222222222222222222222222222222" in message.content
        for message in provider.requests[1][0]
    )
