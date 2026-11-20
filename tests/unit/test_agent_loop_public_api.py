"""Compatibility of the synchronous entry point, independent of internal hooks."""

import subprocess
import sys
from inspect import Parameter, signature

import pytest

from patchloop.agent_loop import AgentRuntime
from patchloop.context.prompts import SYSTEM_PROMPT
from patchloop.domain import PromptCacheLayout, Task, TaskExecutionConfig, TaskStatus
from patchloop.persistence import RuntimeCheckpoint, SQLiteStore
from patchloop.providers import FakeProvider, ModelMessage, ModelResponse
from patchloop.runtime import SYSTEM_PROMPT as OLD_SYSTEM_PROMPT
from patchloop.runtime import AgentRuntime as OldRuntime
from patchloop.tools import ToolContext, ToolGateway


@pytest.mark.parametrize("first", ["session.recovery", "execution.recovery", "execution"])
def test_recovery_import_in_a_fresh_interpreter(first):
    script = (
        f"import patchloop.{first}\n"
        "from patchloop.session.recovery import RecoveryService\n"
        "from patchloop.execution import RecoveryService as legacy\n"
        "assert RecoveryService is legacy"
    )
    subprocess.run([sys.executable, "-c", script], check=True)


def test_entry_points_export_the_same_class_and_prompt():
    assert OldRuntime is AgentRuntime
    assert OLD_SYSTEM_PROMPT is SYSTEM_PROMPT
    parameters = signature(OldRuntime).parameters
    assert list(parameters) == [
        "provider",
        "gateway",
        "event_logger",
        "state_store",
        "context_engine",
        "ownership_manager",
        "owner_id",
        "provider_event_observer",
    ]
    assert all(p.kind is Parameter.POSITIONAL_OR_KEYWORD for p in parameters.values())
    assert all(p.default is None for p in list(parameters.values())[2:])
    retry = signature(OldRuntime.resume).parameters["retry_provider_request_id"]
    assert retry.kind is Parameter.KEYWORD_ONLY and retry.default is None


@pytest.mark.parametrize("entry", [OldRuntime, AgentRuntime])
def test_run_and_resume_without_store_keep_their_call_forms(tmp_path, entry):
    provider = FakeProvider([ModelResponse(content="done"), ModelResponse(content="resumed")])
    runtime = entry(
        provider, ToolGateway(ToolContext(tmp_path), []), None, None, None, None, "test-owner", None
    )
    result = runtime.run(task=Task(goal="finish", repository=str(tmp_path)))
    assert result.status is TaskStatus.COMPLETED and result.result == "done"

    task = Task(
        goal="resume",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(prompt_cache_layout=PromptCacheLayout.LEGACY),
    )
    task.transition(TaskStatus.RUNNING)
    checkpoint = RuntimeCheckpoint(
        task_id=task.id,
        next_step_index=0,
        messages=[
            ModelMessage(role="system", content=SYSTEM_PROMPT),
            ModelMessage(role="user", content=task.goal),
        ],
    )
    result = runtime.resume(task, checkpoint, retry_provider_request_id=None)
    assert result.status is TaskStatus.COMPLETED and result.result == "resumed"


def test_resume_imports_a_checkpoint_into_a_store_without_a_snapshot(tmp_path):
    store = SQLiteStore(tmp_path / "import.db")
    task = Task(
        goal="finish",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(prompt_cache_layout=PromptCacheLayout.LEGACY),
    )
    task.transition(TaskStatus.RUNNING)
    checkpoint = RuntimeCheckpoint(
        task_id=task.id,
        next_step_index=0,
        messages=[
            ModelMessage(role="system", content=SYSTEM_PROMPT),
            ModelMessage(role="user", content=task.goal),
        ],
    )
    runtime = AgentRuntime(
        FakeProvider([ModelResponse(content="imported")]),
        ToolGateway(ToolContext(tmp_path), []),
        state_store=store,
    )
    assert runtime.resume(task, checkpoint).result == "imported"
    assert store.get_task(task.id).status is TaskStatus.COMPLETED
