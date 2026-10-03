"""Layered compression recovery uses the saved Provider response and epoch boundary."""

from pathlib import Path

import pytest

from patchloop.domain import (
    ContextFeaturesV1,
    Task,
    TaskBudget,
    TaskExecutionConfig,
    TaskRuntimeCondition,
    TaskStatus,
    ToolCall,
)
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.providers.base import ModelUsage, ProviderRequestPurpose
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext, ToolGateway
from patchloop.tools.readonly import ReadFileTool


class _CrashAtNewEpoch(SQLiteStore):
    crash_before_save: bool = True
    armed: bool = True

    def save_checkpoint(self, checkpoint, **kwargs):
        new_epoch = (
            checkpoint.cache_epoch_state is not None
            and checkpoint.cache_epoch_state.generation == 1
        )
        if self.armed and new_epoch:
            self.armed = False
            if self.crash_before_save:
                raise KeyboardInterrupt("before new epoch checkpoint")
            super().save_checkpoint(checkpoint, **kwargs)
            raise KeyboardInterrupt("after new epoch checkpoint")
        return super().save_checkpoint(checkpoint, **kwargs)


class _CrashAfterFirstStep(SQLiteStore):
    armed: bool = True

    def save_checkpoint(self, checkpoint, **kwargs):
        result = super().save_checkpoint(checkpoint, **kwargs)
        if self.armed and checkpoint.next_step_index == 1 and checkpoint.tool_history:
            self.armed = False
            raise KeyboardInterrupt("after layered step checkpoint")
        return result


class _CrashBeforeFirstPublication(SQLiteStore):
    armed: bool = True

    def save_checkpoint(self, checkpoint, **kwargs):
        if (
            self.armed
            and checkpoint.next_step_index == 0
            and checkpoint.context_publication_state is not None
            and checkpoint.context_publication_state.message_indices
        ):
            self.armed = False
            raise KeyboardInterrupt("before first publication checkpoint")
        return super().save_checkpoint(checkpoint, **kwargs)


class _CrashAfterToolCommit(AgentRuntime):
    armed: bool = True

    def _execute_or_replay(self, task, call, **kwargs):
        result = super()._execute_or_replay(task, call, **kwargs)
        if self.armed and call.id == "read-small":
            self.armed = False
            raise KeyboardInterrupt("after layered tool commit")
        return result


class _CrashAfterCompressionRegistration(SQLiteStore):
    armed: bool = True

    def begin_provider_request(self, request, **kwargs):
        record = super().begin_provider_request(request, **kwargs)
        if self.armed and request.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION:
            self.armed = False
            raise KeyboardInterrupt("after compression registration")
        return record


class _CrashBeforeToolResultCommit(SQLiteStore):
    armed: bool = True

    def commit_effect(self, effect, **kwargs):
        if self.armed and effect.provider_call_id == "read-small":
            self.armed = False
            raise KeyboardInterrupt("before tool result commit")
        return super().commit_effect(effect, **kwargs)


@pytest.mark.parametrize("crash_before_save", [True, False])
def test_compression_response_replays_without_duplicate_provider_call(
    tmp_path: Path, crash_before_save: bool
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "large.txt").write_text("evidence " * 900, encoding="utf-8")
    store = _CrashAtNewEpoch(tmp_path / "state.db")
    store.crash_before_save = crash_before_save
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=20,
        input_tokens_reported=True,
        output_tokens_reported=True,
    )
    summary = (
        '{"constraints":[],"paths":["large.txt"],"decisions":[],"failures":[],'
        '"tests":[],"unfinished":["review evidence"],"next_step":"respond"}'
    )
    first_provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-large",
                        name="read_file",
                        arguments={"path": "large.txt", "max_chars": 3_800},
                    )
                ],
                usage=usage,
            ),
            ModelResponse(content=summary, usage=usage),
            ModelResponse(content=summary, usage=usage),
            ModelResponse(content=summary, usage=usage),
        ]
    )
    task = Task(
        goal="Read the evidence and report the result.",
        repository=str(repository),
        budget=TaskBudget(max_steps=3, max_context_tokens=3_000),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    with pytest.raises(KeyboardInterrupt, match="new epoch checkpoint"):
        AgentRuntime(
            first_provider,
            ToolGateway(ToolContext(repository), [ReadFileTool()]),
            state_store=store,
        ).run(task)
    # Slice count is capacity-dependent. There is one ordinary read request,
    # followed by bounded compression requests, with no duplicate payload.
    assert 2 <= len(first_provider.requests) <= 6
    assert len({repr(messages) for messages, _ in first_provider.requests}) == len(
        first_provider.requests
    )

    final_provider = FakeProvider([ModelResponse(content="Done.", usage=usage)])
    result = AgentRuntime(
        final_provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=store,
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))

    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(final_provider.requests) == 1
    assert len(store.list_task_history(task.id, kind="tool_result")) == 1
    assert store.get_checkpoint(task.id).cache_epoch_state.generation == 1


@pytest.mark.parametrize("disabled_feature", list(ContextFeaturesV1.model_fields))
def test_feature_configuration_survives_tool_checkpoint_recovery(
    tmp_path: Path, disabled_feature: str
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "small.txt").write_text("evidence", encoding="utf-8")
    store = _CrashAfterFirstStep(tmp_path / "state.db")
    first_provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-small",
                        name="read_file",
                        arguments={"path": "small.txt"},
                    )
                ]
            )
        ]
    )
    features = ContextFeaturesV1.model_validate({disabled_feature: False})
    task = Task(
        goal="Read small.txt and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=2, max_context_tokens=8_000),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1", context_features=features
        ),
    )
    with pytest.raises(KeyboardInterrupt, match="layered step checkpoint"):
        AgentRuntime(
            first_provider,
            ToolGateway(ToolContext(repository), [ReadFileTool()]),
            state_store=store,
        ).run(task)
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_config_hash is not None
    assert store.get_task(task.id).execution.context_features == features

    provider = FakeProvider([ModelResponse(content="Done.")])
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=store,
    ).resume(store.get_task(task.id), checkpoint)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(provider.requests) == 1
    assert len(store.list_task_history(task.id, kind="tool_result")) == 1


def test_first_publication_candidate_rebuilds_after_uncommitted_crash(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = _CrashBeforeFirstPublication(tmp_path / "state.db")
    task = Task(
        goal="Inspect the repository.",
        repository=str(repository),
        budget=TaskBudget(max_steps=1),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    first_provider = FakeProvider([])
    with pytest.raises(KeyboardInterrupt, match="first publication checkpoint"):
        AgentRuntime(
            first_provider,
            ToolGateway(ToolContext(repository), []),
            state_store=store,
        ).run(task)
    assert first_provider.requests == []
    assert store.get_checkpoint(task.id).context_publication_state is None

    provider = FakeProvider([ModelResponse(content="Done.")])
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), []),
        state_store=store,
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(provider.requests) == 1


def test_committed_tool_result_replays_without_reexecuting_after_crash(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "small.txt").write_text("evidence", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(
        goal="Read small.txt and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=2),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    first_provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-small",
                        name="read_file",
                        arguments={"path": "small.txt"},
                    )
                ]
            )
        ]
    )
    with pytest.raises(KeyboardInterrupt, match="after layered tool commit"):
        _CrashAfterToolCommit(
            first_provider,
            ToolGateway(ToolContext(repository), [ReadFileTool()]),
            state_store=store,
        ).run(task)
    committed = store.get_tool_result(task.id, "read-small")
    assert committed is not None and committed.success

    provider = FakeProvider([ModelResponse(content="Done.")])
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=store,
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(store.list_task_history(task.id, kind="tool_result")) == 1
    assert len(provider.requests) == 1


def test_registered_compression_request_is_sent_once_after_recovery(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "large.txt").write_text("evidence " * 900, encoding="utf-8")
    store = _CrashAfterCompressionRegistration(tmp_path / "state.db")
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=20,
        input_tokens_reported=True,
        output_tokens_reported=True,
    )
    task = Task(
        goal="Read the evidence and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=3, max_context_tokens=3_000),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    first_provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-large",
                        name="read_file",
                        arguments={"path": "large.txt", "max_chars": 3_800},
                    )
                ],
                usage=usage,
            )
        ]
    )
    with pytest.raises(KeyboardInterrupt, match="compression registration"):
        AgentRuntime(
            first_provider,
            ToolGateway(ToolContext(repository), [ReadFileTool()]),
            state_store=store,
        ).run(task)
    assert len(first_provider.requests) == 1
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.pending_context_compaction is not None

    summary = (
        '{"constraints":[],"paths":["large.txt"],"decisions":[],"failures":[],'
        '"tests":[],"unfinished":["review evidence"],"next_step":"respond"}'
    )
    provider = FakeProvider(
        [
            *[ModelResponse(content=summary, usage=usage) for _ in range(3)],
            ModelResponse(content="Done.", usage=usage),
        ]
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=store,
    ).resume(store.get_task(task.id), checkpoint)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert 2 <= len(provider.requests) <= 6
    assert len({repr(messages) for messages, _ in provider.requests}) == len(provider.requests)
    assert len(store.list_task_history(task.id, kind="tool_result")) == 1


def test_captured_read_without_commit_requires_effect_reconciliation(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "small.txt").write_text("evidence", encoding="utf-8")
    store = _CrashBeforeToolResultCommit(tmp_path / "state.db")
    task = Task(
        goal="Read small.txt and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=2),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    first_provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-small",
                        name="read_file",
                        arguments={"path": "small.txt"},
                    )
                ]
            )
        ]
    )
    with pytest.raises(KeyboardInterrupt, match="before tool result commit"):
        AgentRuntime(
            first_provider,
            ToolGateway(ToolContext(repository), [ReadFileTool()]),
            state_store=store,
        ).run(task)
    assert store.get_tool_result(task.id, "read-small") is None
    assert store.list_task_history(task.id, kind="tool_result") == []

    provider = FakeProvider([])
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=store,
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.runtime_condition is TaskRuntimeCondition.RECOVERY_REQUIRED
    assert len(first_provider.requests) == 1
    assert len(provider.requests) == 0
    assert store.get_tool_result(task.id, "read-small") is None
    assert store.list_task_history(task.id, kind="tool_result") == []


@pytest.mark.parametrize(
    "point", ["prepared", "response", "committed", "accepted", "epoch_before", "epoch_after"]
)
def test_repair_crash_reuses_frozen_request_and_usage(tmp_path, point):
    import json

    class CrashStore(SQLiteStore):
        armed = True

        def commit_provider_response(self, request_id, response, **kwargs):
            result = super().commit_provider_response(request_id, response, **kwargs)
            if self.armed and point == "response" and request_id.startswith("compression-repair-"):
                self.armed = False
                raise KeyboardInterrupt(point)
            return result

        def save_checkpoint(self, checkpoint, **kwargs):
            intent = checkpoint.pending_context_compaction
            matched = intent is not None and (
                (point == "prepared" and intent.repair_state == "prepared")
                or (point == "committed" and intent.repair_state == "committed")
                or (point == "accepted" and intent.accepted_response_ref is not None)
            )
            epoch = checkpoint.cache_epoch_state
            matched = matched or (point.startswith("epoch_") and epoch and epoch.generation == 1)
            if self.armed and matched:
                self.armed = False
                if point != "epoch_before":
                    super().save_checkpoint(checkpoint, **kwargs)
                raise KeyboardInterrupt(point)
            return super().save_checkpoint(checkpoint, **kwargs)

    store = CrashStore(tmp_path / "state.db")
    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / "large.txt").write_text("evidence " * 3000)
    fixture = Path(__file__).parents[1] / "fixtures/context_builder/compression_overflow/A.json"
    overflow = ModelResponse.model_validate_json(fixture.read_bytes())
    usage = ModelUsage(
        input_tokens=100, output_tokens=20, input_tokens_reported=True, output_tokens_reported=True
    )
    short = json.dumps(
        {
            **{
                k: []
                for k in ("constraints", "paths", "decisions", "failures", "tests", "unfinished")
            },
            "next_step": "report uncertainty",
        }
    )
    first = FakeProvider(
        [
            *[
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id=f"read-{i}",
                            name="read_file",
                            arguments={"path": "large.txt", "max_chars": 15000},
                        )
                    ],
                    usage=usage,
                )
                for i in range(2)
            ],
            overflow,
            ModelResponse(content=short, usage=usage),
            *[ModelResponse(content=short, usage=usage) for _ in range(5)],
        ]
    )
    task = Task(
        goal="Read and report.",
        repository=str(repository),
        budget=TaskBudget(max_steps=4, max_context_tokens=6000, max_tool_output_chars=16000),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1", compression_policy="summary_repair_v1"
        ),
    )

    def runtime(provider):
        return AgentRuntime(
            provider, ToolGateway(ToolContext(repository), [ReadFileTool()]), state_store=store
        )

    with pytest.raises(KeyboardInterrupt, match=point):
        runtime(first).run(task)
    second = FakeProvider([ModelResponse(content=short, usage=usage) for _ in range(6)])
    result = runtime(second).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.error
    all_calls = [*first.requests, *second.requests]
    repairs = [
        m
        for messages, _ in all_calls
        for m in messages
        if "PATCHLOOP_SUMMARY_REPAIR_V1" in m.content
    ]
    assert len(repairs) == 1
    assert store.get_checkpoint(task.id).cache_epoch_state.generation == 1
    assert len(store.list_task_history(task.id, kind="tool_result")) == 2
    assert result.report.output_tokens == sum(
        (
            overflow.usage.output_tokens
            if any("PATCHLOOP_COMPRESSION_LOCAL_UNITS_V1" in m.content for m in messages)
            and not any("PATCHLOOP_SUMMARY_REPAIR_V1" in m.content for m in messages)
            else 20
        )
        for messages, _ in all_calls
    )
