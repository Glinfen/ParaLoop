"""Layered compression recovery uses the saved Provider response and epoch boundary."""

from pathlib import Path

import pytest

import patchloop.persistence.task_mutations as task_mutations
from patchloop.domain import (
    ContextFeaturesV1,
    Task,
    TaskBudget,
    TaskExecutionConfig,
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        execute = self._assembly.tools.execute_or_replay

        def observe(task, call, **kwargs):
            receipt = execute(task, call, **kwargs)
            if self.armed and call.id == "read-small":
                self.armed = False
                raise KeyboardInterrupt("after layered tool commit")
            return receipt

        self._assembly.tools.execute_or_replay = observe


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


@pytest.mark.parametrize(
    "point,wide,scope",
    [
        (point, wide, "off")
        for point in ("intent", "registered", "response", "accepted", "epoch_before", "epoch_after")
        for wide in (False, True)
    ]
    + [
        ("response", False, "scope_check_v1"),
        ("registered", False, "scope_check_v1"),
    ],
)
def test_layered_harness_recovery_boundaries(tmp_path, point, wide, scope):
    from tests.integration.test_layered_harness_runtime import CheckpointProvider, setup_runtime

    class CrashStore(_CrashAfterCompressionRegistration):
        def begin_provider_request(self, request, **kwargs):
            if point == "registered":
                return super().begin_provider_request(request, **kwargs)
            return SQLiteStore.begin_provider_request(self, request, **kwargs)

        def commit_provider_response(self, request_id, response, **kwargs):
            saved = super().commit_provider_response(request_id, response, **kwargs)
            if (
                self.armed
                and point == "response"
                and self.get_provider_request(request_id).purpose
                is ProviderRequestPurpose.EPOCH_COMPRESSION
            ):
                self.armed = False
                raise KeyboardInterrupt(point)
            return saved

        def save_checkpoint(self, checkpoint, **kwargs):
            intent = checkpoint.pending_context_compaction
            matches = intent is not None and (
                point == "intent" or (point == "accepted" and intent.accepted_response_ref)
            )
            matches = matches or (
                point.startswith("epoch_") and checkpoint.last_harness_compaction is not None
            )
            if self.armed and matches:
                self.armed = False
                if point != "epoch_before":
                    super().save_checkpoint(checkpoint, **kwargs)
                raise KeyboardInterrupt(point)
            return super().save_checkpoint(checkpoint, **kwargs)

    runtime, task, first, store = setup_runtime(tmp_path, store_class=CrashStore)
    task.execution = task.execution.model_copy(update={"repair_scope_policy": scope})
    if wide:
        from patchloop.prompt_cache.epoch import WIDE_HARNESS_TIERS

        task.execution = TaskExecutionConfig.for_new_task(
            harness_summary_tiers_units=WIDE_HARNESS_TIERS
        )
        task.budget = TaskBudget.for_new_task(
            max_context_tokens=5000, max_steps=4, max_cost_usd=None
        )

    with pytest.raises(KeyboardInterrupt):
        runtime.run(task)
    saved = store.get_checkpoint(task.id)
    if point == "epoch_before":
        assert saved.cache_epoch_state.generation == 0
        assert runtime._assembly.context_service.epoch_generation == 0
        assert runtime._assembly.bridge.commit.checkpoint.cache_epoch_state.generation == 0
    second = CheckpointProvider()
    second.steps = 2
    resumed = AgentRuntime(
        second, ToolGateway(ToolContext(Path(task.repository)), [ReadFileTool()]), state_store=store
    )
    result = resumed.resume(store.get_task(task.id), saved)
    assert result.status is TaskStatus.COMPLETED, result.report or result.error
    assert len(first.requests) + len(second.requests) == 4
    final = store.get_checkpoint(task.id)
    assert final.input_tokens == 400
    assert final.output_tokens == 80
    assert final.cache_epoch_state.generation == 1
    assert final.pending_context_compaction is None
    assert len(store.list_task_history(task.id, kind="tool_result")) == 2
    if scope != "off":
        from patchloop.context.prompts import REPAIR_SCOPE_CHECK_V1

        for messages, _ in [*first.requests, *second.requests]:
            assert messages[0].content.count(REPAIR_SCOPE_CHECK_V1) == 1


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
    events = store.list_events(result.session_id)
    assistant = [e for e in events if e.type == "assistant/message"]
    expected_requests = {
        e.data["request_id"]
        for e in events
        if e.type == "provider.request.started" and e.data["purpose"] == "agent_step"
    }
    assert {e.data["request_id"] for e in assistant} == expected_requests
    assert len(assistant) == 2
    headers = [e for e in events if e.type == "request/header"]
    assert {e.data["epoch"] for e in headers} == {0, 1}
    assert all([t["name"] for t in e.data["value"]["tools"]] == ["read_file"] for e in headers)
    assert not any(e.type == "developer/message" for e in events)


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


def test_on_demand_note_restore_rechecks_dependencies_without_rewriting_tool(tmp_path):
    from patchloop.tools import WriteTaskNoteTool
    from tests.support.layered_harness_fixtures import bound_fake

    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / "api.txt").write_text("before")
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(
        goal="Keep the API",
        repository=str(repository),
        budget=TaskBudget(max_steps=3),
        execution=TaskExecutionConfig.for_new_task(),
    )
    first = bound_fake(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-small",
                        name="write_task_note",
                        arguments={"text": "Keep the interface", "dependency_paths": ["api.txt"]},
                    )
                ]
            )
        ]
    )
    with pytest.raises(KeyboardInterrupt, match="after layered tool commit"):
        _CrashAfterToolCommit(
            first, ToolGateway(ToolContext(repository), [WriteTaskNoteTool()]), state_store=store
        ).run(task)
    note = store.list_task_notes(task.id)[0]
    (repository / "api.txt").write_text("after")
    provider = bound_fake([ModelResponse(content="The file changed; the note needs rechecking.")])
    result = AgentRuntime(
        provider, ToolGateway(ToolContext(repository), [WriteTaskNoteTool()]), state_store=store
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(store.list_task_history(task.id, kind="tool_result")) == 1
    current = store.get_task_note(task.id, note.note_id)
    assert current.revision == 2 and current.validity == "needs_recheck"
    assert "Keep the interface" in store.read_history(task.id, note.ref).content
    assert any("needs_recheck" in m.content for m in provider.requests[0][0])
    assert store.get_task(task.id).execution.task_notes_policy == "on_demand_v1"


@pytest.mark.parametrize("after_commit", [False, True])
def test_on_demand_read_exposure_recovers_with_mandatory_invalidation(tmp_path, after_commit):
    import json

    from patchloop.context.builder import parse_context_block
    from patchloop.context.mutations import PreparedTaskMutation
    from patchloop.memory.notes import TaskNoteContentV1, file_hash, note_display
    from patchloop.persistence import connect_write
    from patchloop.tools import ReadHistoryTool
    from tests.support.layered_harness_fixtures import bound_fake

    class CrashAtReadExposure(SQLiteStore):
        armed = True

        def save_checkpoint(self, checkpoint, **kwargs):
            publication = checkpoint.context_publication_state
            if self.armed and publication and publication.exposed_note_revisions.get("target") == 1:
                self.armed = False
                if after_commit:
                    super().save_checkpoint(checkpoint, **kwargs)
                raise KeyboardInterrupt("note exposure publication")
            return super().save_checkpoint(checkpoint, **kwargs)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "api.txt").write_text("before")
    store = CrashAtReadExposure(tmp_path / "state.db")
    task = store.create_task(
        Task(
            goal="Read the stored decision and report",
            repository=str(repo),
            budget=TaskBudget(max_steps=3, max_context_tokens=10000, max_cost_usd=None),
            execution=TaskExecutionConfig.for_new_task(),
        )
    )
    # Seed existing task-local notes without making their write calls visible in this epoch.
    target = TaskNoteContentV1(
        note_id="target",
        kind="decision",
        text="Keep the interface. " * 80,
        dependency_hashes={"api.txt": file_hash(b"before")},
    )
    with connect_write(store.path) as connection:
        for i in range(11):
            previous = None
            for revision in range(1, 2 if i == 10 else 4):
                note = (
                    target
                    if i == 10
                    else TaskNoteContentV1(
                        note_id=f"optional-{i}",
                        revision=revision,
                        kind="decision",
                        text="detail " * 200,
                    )
                )
                task_mutations.apply_note_mutation_tx(
                    store._resources,
                    connection,
                    task,
                    ToolCall(id=f"seed-{i}-{revision}", name="write_task_note"),
                    PreparedTaskMutation(
                        kind="note",
                        expected_revision=revision - 1,
                        next_note=note,
                        history_content="null" if previous is None else previous.model_dump_json(),
                    ),
                )
                previous = note
    offset = json.dumps(note_display(target), ensure_ascii=False, sort_keys=True).index(target.text)
    first = bound_fake(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="read-page",
                        name="read_history",
                        arguments={"ref": target.ref, "offset": offset, "limit": 80},
                    )
                ]
            )
        ]
    )
    runtime = AgentRuntime(
        first,
        ToolGateway(ToolContext(repo), [ReadHistoryTool()]),
        state_store=store,
    )
    with pytest.raises(KeyboardInterrupt, match="note exposure publication"):
        runtime.run(task)
    saved = store.get_checkpoint(task.id)
    assert saved.context_publication_state.exposed_note_revisions.get("target") == (
        1 if after_commit else None
    )
    assert any(m.tool_call_id == "read-page" for m in saved.messages)
    (repo / "api.txt").write_text("after")
    second = bound_fake([ModelResponse(content="The decision needs rechecking.")])
    resumed = AgentRuntime(
        second,
        ToolGateway(ToolContext(repo), [ReadHistoryTool()]),
        state_store=store,
    ).resume(store.get_task(task.id), saved)
    assert resumed.status is TaskStatus.COMPLETED, resumed.error
    current = store.get_task_note(task.id, "target")
    assert current.revision == 2 and current.validity == "needs_recheck"
    notices = [
        b["payload"]
        for m in second.requests[0][0]
        if (b := parse_context_block(m))
        and b["kind"] == "task_notes"
        and b["payload"].get("ref") == current.ref
    ]
    assert len(notices) == 1
    assert notices[0]["body_omitted"] and notices[0]["validity"] == "needs_recheck"
    assert len(first.requests) + len(second.requests) == 2
    assert [r.call_id for r in store.list_tool_results(task.id)] == ["read-page"]
    assert (
        store.get_checkpoint(task.id).context_publication_state.exposed_note_revisions["target"]
        == 2
    )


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


def test_captured_builtin_read_without_commit_reports_missing_output(tmp_path: Path) -> None:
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

    provider = FakeProvider([ModelResponse(content="The earlier read output is unavailable.")])
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), [ReadFileTool()]),
        state_store=store,
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.report
    assert len(first_provider.requests) == 1
    ((messages, _),) = provider.requests
    (reply,) = [m for m in messages if m.tool_call_id == "read-small"]
    receipt = store.get_tool_result(task.id, "read-small")
    assert not receipt.success and "unavailable" in receipt.output
    assert "unavailable" in reply.content and "evidence" not in receipt.output
    assert len(store.list_effects(task.id)) == 1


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
    # Keep complete lines available under the existing tool-batch presentation cap.
    (repository / "large.txt").write_text("evidence\n" * 3000, encoding="utf-8")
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
                            arguments={"path": "large.txt", "max_chars": 6000},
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
    # Only the third scripted response has overflow usage. Later requests can
    # retain the instruction in their prefix, which does not make them overflows.
    assert len(first.requests) >= 3
    assert result.report.output_tokens == overflow.usage.output_tokens + 20 * (len(all_calls) - 1)
