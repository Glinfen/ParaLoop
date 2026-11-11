"""Deterministic regressions for the runtime-repair protocol (no model network)."""

import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.runtime import AgentRuntime
from patchloop.tools import RewriteTodoListTool, ToolContext, ToolGateway
from patchloop.tools.plan import UpdateTodoStatusTool
from patchloop.tools.readonly import ReadFileTool
from tests.support.runtime_hooks import WriterHookRuntime

SUMMARY = (
    '{"constraints":[],"paths":["sample.txt"],"decisions":[],"failures":[], '
    '"tests":[],"unfinished":[],"next_step":"respond"}'
)


def reliability_gateway(
    agent_responses, *, window=32000, compression_summary=SUMMARY, generation_output_limit=512
):
    from patchloop.providers.base import EncodedRequest, ModelUsage
    from patchloop.providers.contracts import (
        ProviderAuth,
        ProviderBinding,
        ProviderCapabilities,
        ProviderGeneration,
        ProviderPricing,
        ProviderProtocol,
        ProviderTransportConfig,
    )
    from patchloop.providers.gateway import ProviderGateway

    usage = ModelUsage(
        input_tokens=100, output_tokens=20, input_tokens_reported=True, output_tokens_reported=True
    )

    class Response:
        status_code = 200

        def __init__(self, response):
            self.headers = {"content-type": "application/json"}
            self.response = response.model_copy(update={"usage": usage})

        async def aiter_bytes(self):
            yield self.response.model_dump_json().encode()

        async def aclose(self):
            pass

    class Transport:
        def __init__(self):
            self.requests = []
            self.open_count = 0
            self.agents = iter(agent_responses)

        @asynccontextmanager
        async def client_scope(self):
            yield

        @asynccontextmanager
        async def open(self, encoded, timeouts, *, control=None):
            from patchloop.providers.base import ProviderRequest
            from patchloop.providers.context_budget import admit_context

            request = ProviderRequest.model_validate(encoded.body)
            assert admit_context(request, binding).fits
            self.requests.append(request)
            self.open_count += 1
            response = (
                ModelResponse(
                    content=compression_summary(request)
                    if callable(compression_summary)
                    else compression_summary
                )
                if request.purpose.value == "epoch_compression"
                else next(self.agents)
            )
            yield Response(response)

    class Adapter:
        def encode(self, request, binding):
            return EncodedRequest(path="/test", body=request.model_dump(mode="json"), stream=False)

        def parse_json(self, body, binding):
            return ModelResponse.model_validate(body)

        def new_reducer(self, binding):
            raise AssertionError("fixture never streams")

    binding = ProviderBinding(
        profile_id="runtime-reliability",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        model="scripted-fixture",
        base_url="https://fixture.invalid",
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(
            tools=True,
            multiple_tool_calls=True,
            context_window_tokens=window + 32768,
            max_output_tokens=2048,
            usage_supported=True,
        ),
        generation=ProviderGeneration(max_output_tokens=generation_output_limit),
        pricing=ProviderPricing(version="fixture-v1", input_per_million=0, output_per_million=0),
        transport=ProviderTransportConfig(streaming=False),
    )
    transport = Transport()
    return ProviderGateway(binding, Adapter(), transport), transport, binding


def test_r1_committed_plan_survives_read_and_legal_update(tmp_path: Path) -> None:
    (tmp_path / "sample.txt").write_text("public evidence", encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.sqlite")
    gateway = ToolGateway(
        ToolContext(tmp_path),
        [RewriteTodoListTool(), UpdateTodoStatusTool(), ReadFileTool()],
    )
    snapshots = []

    class ObserveRuntime(WriterHookRuntime):
        def _persist_task(self, task):
            # Observe *before* the ordinary snapshot can overwrite committed state.
            if gateway.context.plan is not None:
                checkpoint = store.get_checkpoint(task.id)
                plans = [
                    task.plan,
                    gateway.context.plan,
                    store.get_task(task.id).plan,
                    checkpoint.plan,
                ]
                assert all(plan == plans[0] for plan in plans), plans
                snapshots.append(plans[0].revision)
            return super()._persist_task(task)

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            execute = self._assembly.tools.execute_or_replay

            def observe(task, call, **kwargs):
                receipt = execute(task, call, **kwargs)
                result = receipt.result
                if call.id == "create" and result.success:
                    payload = json.loads(result.output)
                    update_call.arguments.update(
                        item_id=payload["items"][0]["id"], expected_revision=payload["revision"]
                    )
                return receipt

            self._assembly.tools.execute_or_replay = observe

    update_call = ToolCall(
        id="update",
        name="update_todo_status",
        arguments={"expected_revision": 1, "item_id": "filled-from-receipt", "status": "completed"},
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="create",
                        name="rewrite_todo_list",
                        arguments={"expected_revision": 0, "items": [{"description": "Inspect"}]},
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "sample.txt"})]
            ),
            ModelResponse(tool_calls=[update_call]),
            ModelResponse(content="Done."),
        ]
    )
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=5),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    result = ObserveRuntime(provider, gateway, state_store=store).run(task)
    assert result.error is None, result.error
    assert snapshots[:3] == [1, 1, 2]
    assert store.get_task(task.id).plan.revision == 2


@pytest.mark.parametrize("method", ["save_task", "update_task"])
@pytest.mark.parametrize("same_revision", [False, True])
def test_layered_snapshot_cannot_replace_committed_plan(tmp_path, method, same_revision):
    from patchloop.domain import Plan, PlanItem

    store = SQLiteStore(tmp_path / "state.sqlite")
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        plan=Plan(revision=2, items=[PlanItem(id="stable", description="Committed")]),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    store.save_task(task)
    stale = task.model_copy(
        update={
            "plan": Plan(
                revision=2 if same_revision else 1,
                items=[PlanItem(id="stable", description="Stale")],
            )
        }
    )
    with pytest.raises(Exception, match=r"plan.*consisten"):
        if method == "save_task":
            store.save_task(stale)
        else:
            store.update_task(stale, expected_version=task.version)
    assert store.get_task(task.id).plan == task.plan


def test_consecutive_rewrites_sequential_conflict_and_noop_keep_one_committed_plan(tmp_path):
    from patchloop.domain import TaskStatus

    store = SQLiteStore(tmp_path / "state.sqlite")
    gateway = ToolGateway(
        ToolContext(tmp_path), [RewriteTodoListTool(), UpdateTodoStatusTool(), ReadFileTool()]
    )
    (tmp_path / "sample.txt").write_text("evidence")

    class Script(FakeProvider):
        def complete(self, messages, tools):
            index = len(self.requests)
            self.requests.append((list(messages), list(tools)))
            if index == 0:
                return ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="create",
                            name="rewrite_todo_list",
                            arguments={
                                "expected_revision": 0,
                                "items": [{"description": "Inspect"}],
                            },
                        )
                    ]
                )
            item_id = json.loads(gateway.history[0].output)["items"][0]["id"]
            if index == 1:
                return ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="rewrite",
                            name="rewrite_todo_list",
                            arguments={
                                "expected_revision": 1,
                                "items": [{"id": item_id, "description": "Inspect source"}],
                            },
                        )
                    ]
                )
            if index == 2:
                return ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="update",
                            name="update_todo_status",
                            arguments={
                                "expected_revision": 2,
                                "item_id": item_id,
                                "status": "in_progress",
                            },
                        ),
                        ToolCall(
                            id="old-revision",
                            name="update_todo_status",
                            arguments={
                                "expected_revision": 2,
                                "item_id": item_id,
                                "status": "completed",
                            },
                        ),
                    ]
                )
            if index == 3:
                assert gateway.history[-1].failure.code == "revision_conflict"
                return ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="noop",
                            name="update_todo_status",
                            arguments={
                                "expected_revision": 3,
                                "item_id": item_id,
                                "status": "in_progress",
                            },
                        )
                    ]
                )
            if index == 4:
                return ModelResponse(
                    tool_calls=[
                        ToolCall(id="read", name="read_file", arguments={"path": "sample.txt"})
                    ]
                )
            return ModelResponse(content="Done.")

    snapshots = []

    class Audit(WriterHookRuntime):
        def _persist_task(self, task):
            if task.plan is not None:
                assert (
                    task.plan
                    == gateway.context.plan
                    == store.get_task(task.id).plan
                    == store.get_checkpoint(task.id).plan
                )
                snapshots.append(task.plan.revision)
            return super()._persist_task(task)

    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=8),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    result = Audit(Script([]), gateway, state_store=store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert snapshots[:5] == [1, 2, 3, 3, 3]
    assert len(store.list_task_history(task.id, kind="plan_revision")) == 3


def test_legacy_plan_without_store_syncs_at_the_ordinary_step_boundary(tmp_path):
    from patchloop.tools.plan import UpdatePlanTool

    gateway = ToolGateway(ToolContext(tmp_path), [UpdatePlanTool()])

    class Audit(WriterHookRuntime):
        def _persist_task(self, task):
            assert task.plan == gateway.context.plan
            return super()._persist_task(task)

    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="plan",
                        name="update_plan",
                        arguments={"items": [{"description": "Inspect"}]},
                    )
                ]
            ),
            ModelResponse(content="Done."),
        ]
    )
    result = Audit(provider, gateway).run(Task(goal="Inspect", repository=str(tmp_path)))
    assert result.plan is not None


@pytest.mark.parametrize("window", [14000, 24000])
def test_r2_r3_batch_and_local_capacity_recover_with_real_gateway(tmp_path, window):
    from patchloop.context.engine import ContextEngine
    from patchloop.domain import TaskStatus
    from patchloop.events import EventLogger
    from patchloop.providers.context_budget import admit_context

    calls = []
    for index in range(3):
        name = f"sample-{index}.txt"
        (tmp_path / name).write_text(('中文 \\" JSON long/path/' * 1000), encoding="utf-8")
        calls.append(
            ToolCall(
                id=f"read-{index}", name="read_file", arguments={"path": name, "max_chars": 12000}
            )
        )
    provider, transport, binding = reliability_gateway(
        [
            ModelResponse(content="quoted evidence " * 850, tool_calls=calls),
            ModelResponse(content="Done."),
        ],
        window=window,
    )
    store = SQLiteStore(tmp_path / "state.sqlite")
    trace = EventLogger(tmp_path / "trace.jsonl")
    task = Task(
        goal="Read and report",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=4, max_context_tokens=10000),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1", provider=binding),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [ReadFileTool()], trace),
        state_store=store,
        event_logger=trace,
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert store.get_checkpoint(task.id).cache_epoch_state.generation >= 1
    assert len(store.list_task_history(task.id, kind="tool_result")) == 3
    events = list(trace.read())
    assert any(event.type == "context.layered_compression.completed" for event in events)
    assert not any(event.type == "provider.paused" for event in events)
    for request in transport.requests:
        assert admit_context(request, binding, task_input_limit=10000).fits
        if request.purpose.value == "agent_step":
            ContextEngine._validate_tool_groups(list(request.messages))
            for message in request.messages:
                if message.role == "tool":
                    assert json.loads(message.content)["history_ref"].startswith("history:")
    assert transport.open_count == len(transport.requests)


def test_layered_compression_accepts_summary_above_target_when_epoch_fits(tmp_path):
    from patchloop.context.engine import ContextEngine
    from patchloop.domain import TaskStatus
    from patchloop.events import EventLogger
    from patchloop.providers.base import ModelMessage

    summary = json.dumps(
        {
            "constraints": [],
            "paths": ["evidence/" * 330],
            "decisions": [],
            "failures": [],
            "tests": [],
            "unfinished": [],
            "next_step": "report",
        }
    )
    estimated = ContextEngine.estimate_message(ModelMessage(role="assistant", content=summary))
    assert 1024 < estimated <= 1170
    calls = []
    for index in range(3):
        name = f"sample-{index}.txt"
        (tmp_path / name).write_text("quoted evidence " * 1300, encoding="utf-8")
        calls.append(
            ToolCall(
                id=f"read-{index}", name="read_file", arguments={"path": name, "max_chars": 12000}
            )
        )
    provider, transport, binding = reliability_gateway(
        [
            ModelResponse(content="evidence " * 3000, tool_calls=calls),
            ModelResponse(content="Done."),
        ],
        window=24000,
        compression_summary=summary,
        generation_output_limit=2048,
    )
    store = SQLiteStore(tmp_path / "state.sqlite")
    trace = EventLogger(tmp_path / "trace.jsonl")
    task = Task(
        goal="Read and report",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=4, max_context_tokens=10000),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1", provider=binding),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [ReadFileTool()], trace),
        state_store=store,
        event_logger=trace,
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert any(event.type == "context.layered_compression.completed" for event in trace.read())
    assert any(request.purpose.value == "epoch_compression" for request in transport.requests)
    assert result.report.reserved_cost_usd == 0


def test_shared_admission_exact_boundary_and_zero_transport_on_reject(tmp_path):
    from patchloop.providers.base import ModelMessage, ProviderRequest, ProviderRequestPurpose
    from patchloop.providers.context_budget import admit_context
    from patchloop.providers.contracts import ProviderError, ProviderErrorKind

    provider, transport, binding = reliability_gateway([])
    request = ProviderRequest(
        request_id="boundary",
        task_id="boundary",
        step_index=0,
        purpose=ProviderRequestPurpose.AGENT_STEP,
        messages=(ModelMessage(role="user", content='中文 \\" /path/' * 80),),
    )
    admission = admit_context(request, binding)
    limit = admission.guard_input_units + admission.requested_output_tokens
    provider.binding = binding.model_copy(
        update={
            "capabilities": binding.capabilities.model_copy(update={"context_window_tokens": limit})
        }
    )
    provider._validate_request(request)
    provider.binding = provider.binding.model_copy(
        update={
            "capabilities": provider.binding.capabilities.model_copy(
                update={"context_window_tokens": limit - 1}
            )
        }
    )
    with pytest.raises(ProviderError) as caught:
        provider.complete_request(request)
    assert caught.value.kind is ProviderErrorKind.CONTEXT_LIMIT
    assert caught.value.request_sent is False
    assert caught.value.details["limiting_constraint"] == "model_window_limit"
    assert transport.open_count == 0


def test_large_backend_failure_preserves_readable_diagnostic_and_valid_batch(tmp_path):
    from patchloop.domain import TaskStatus
    from patchloop.tools.base import Tool, ToolInputModel

    class Explode(Tool):
        name = "explode"
        description = "Produce a deterministic large diagnostic"
        input_model = ToolInputModel

        def run(self, arguments, context):
            raise OSError("large traceback " * 1500)

    provider, transport, binding = reliability_gateway(
        [
            ModelResponse(tool_calls=[ToolCall(id="failure", name="explode", arguments={})]),
            ModelResponse(content="Recovered."),
        ],
        window=24000,
    )
    store = SQLiteStore(tmp_path / "state.sqlite")
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget(max_context_tokens=10000),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            tool_contract_version="recovery_v1",
            provider=binding,
        ),
    )
    result = AgentRuntime(
        provider, ToolGateway(ToolContext(tmp_path), [Explode()]), state_store=store
    ).run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    envelopes = [
        json.loads(message.content)
        for request in transport.requests
        for message in request.messages
        if message.role == "tool"
    ]
    assert envelopes
    diagnostic = envelopes[-1]["result"]["diagnostic"]
    assert diagnostic["message_truncated"]
    assert store.read_history(task.id, diagnostic["diagnostic_ref"]).content


def test_r3_shared_token_units_and_invalid_configuration_reject_before_transport(tmp_path):
    from patchloop.context.engine import ContextEngine
    from patchloop.providers.base import ModelMessage, ProviderRequest, ProviderRequestPurpose
    from patchloop.providers.context_budget import admit_context

    _provider, transport, binding = reliability_gateway([], window=8000)
    goal = '中文路径 /very/long/path/ \\" ' * 230
    request = ProviderRequest(
        request_id="r3",
        task_id="r3",
        step_index=0,
        purpose=ProviderRequestPurpose.AGENT_STEP,
        messages=(ModelMessage(role="user", content=goal),),
    )
    assert ContextEngine.estimate_messages(list(request.messages)) < 10000
    assert admit_context(request, binding, task_input_limit=10000).fits
    with pytest.raises(ValueError, match="unreasonable max_context_tokens=10000"):
        Task(
            goal=goal,
            repository=str(tmp_path),
            budget=TaskBudget(max_context_tokens=10000),
            execution=TaskExecutionConfig(append_only_optimization="layered_v1", provider=binding),
        )
    assert transport.open_count == 0


def test_v10_provider_receipts_and_attempts_survive_compression_identity_migration(tmp_path):
    import sqlite3

    from patchloop.persistence.schema import _RUNTIME_MIGRATION_V5, RUNTIME_SCHEMA_VERSION

    provider, transport, binding = reliability_gateway(
        [ModelResponse(content="Done.")], window=24000
    )
    path = tmp_path / "state.sqlite"
    store = SQLiteStore(path)
    task = Task(
        budget=TaskBudget(max_context_tokens=10000),
        goal="Inspect",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1", provider=binding),
    )
    AgentRuntime(provider, ToolGateway(ToolContext(tmp_path), []), state_store=store).run(task)
    request_id = transport.requests[0].request_id
    before = store.get_provider_request(request_id)
    attempts = store.list_provider_attempts(request_id)
    assert attempts
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            _RUNTIME_MIGRATION_V5[0].replace("provider_requests", "provider_requests_v10")
        )
        connection.execute(
            _RUNTIME_MIGRATION_V5[1]
            .replace("provider_attempts", "provider_attempts_v10")
            .replace("REFERENCES provider_requests(id)", "REFERENCES provider_requests_v10(id)")
        )
        columns = ",".join(
            row[1]
            for row in connection.execute("PRAGMA table_info(provider_requests)")
            if row[1] != "compression_part"
        )
        connection.execute(
            f"INSERT INTO provider_requests_v10 ({columns}) SELECT {columns} FROM provider_requests"
        )
        connection.execute("INSERT INTO provider_attempts_v10 SELECT * FROM provider_attempts")
        connection.execute("DROP TABLE provider_attempts")
        connection.execute("DROP TABLE provider_requests")
        connection.execute("ALTER TABLE provider_requests_v10 RENAME TO provider_requests")
        connection.execute("ALTER TABLE provider_attempts_v10 RENAME TO provider_attempts")
        connection.execute(
            "UPDATE patchloop_schema_migrations SET version=10 WHERE component='runtime'"
        )
    migrated = SQLiteStore(path)
    assert migrated.get_provider_request(request_id) == before
    assert migrated.list_provider_attempts(request_id) == attempts
    with sqlite3.connect(path) as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        assert (
            connection.execute(
                "SELECT version FROM patchloop_schema_migrations WHERE component='runtime'"
            ).fetchone()[0]
            == RUNTIME_SCHEMA_VERSION
        )


@pytest.mark.parametrize("reason", ["mandatory", "segments", "tokens", "fees"])
def test_unrecoverable_capacity_and_budget_pause_with_bounded_attempts(tmp_path, reason):
    from patchloop.domain import TaskRuntimeCondition
    from patchloop.events import EventLogger

    content = "quoted evidence " * 18000 if reason == "segments" else ""
    (tmp_path / "sample.txt").write_text("evidence", encoding="utf-8")
    provider, transport, binding = reliability_gateway(
        [
            ModelResponse(
                content=content,
                tool_calls=[
                    ToolCall(id="read", name="read_file", arguments={"path": "sample.txt"})
                ],
            ),
            ModelResponse(content="Should not run"),
        ],
        window=16000,
    )
    if reason == "fees":
        binding = binding.model_copy(
            update={
                "pricing": binding.pricing.model_copy(
                    update={"input_per_million": 100, "output_per_million": 100}
                ),
                "fingerprint": "",
            }
        )
        binding = type(binding).model_validate(binding.model_dump(mode="json"))
        provider.binding = binding
    trace = EventLogger(tmp_path / "trace.jsonl")
    task = Task(
        goal="mandatory " * 10000 if reason == "mandatory" else "Inspect",
        repository=str(tmp_path),
        budget=TaskBudget(
            max_steps=4,
            max_context_tokens=10000,
            max_input_tokens=1 if reason == "tokens" else 1100000,
            max_tool_output_chars=160000 if reason == "segments" else 8000,
            max_cost_usd=0.001 if reason == "fees" else 5,
        ),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1", provider=binding),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [ReadFileTool()], trace),
        state_store=SQLiteStore(tmp_path / "state.sqlite"),
        event_logger=trace,
    ).run(task)
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
    assert transport.open_count <= (1 if reason == "segments" else 0)
    assert result.report is not None
    if reason == "segments":
        assert "more than 4 segments" in result.report.summary
    import os

    if target := os.environ.get("PATCHLOOP_RUNTIME_AUDIT_DIR"):
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"controlled-pause-{reason}.json").write_text(
            json.dumps(
                {
                    "reason": reason,
                    "runtime_condition": result.runtime_condition.value,
                    "diagnostic": result.report.summary,
                    "network_attempts": transport.open_count,
                    "reserved_cost_usd": result.report.reserved_cost_usd,
                }
            ),
            encoding="utf-8",
        )


@pytest.mark.parametrize("boundary", ["before_commit", "after_commit", "checkpoint"])
@pytest.mark.parametrize("recovery_policy", ["legacy_limits_v1", "feedback_v1"])
def test_plan_transaction_crash_keeps_authoritative_revision_and_replays_once(
    tmp_path, boundary, recovery_policy
):
    from patchloop.domain import TaskStatus

    class CrashStore(SQLiteStore):
        armed = True

        def commit_effect(self, effect, **kwargs):
            if self.armed and kwargs.get("mutation") is not None:
                if boundary == "before_commit":
                    self.armed = False
                    raise KeyboardInterrupt("before plan transaction")
                result = super().commit_effect(effect, **kwargs)
                if boundary == "after_commit":
                    self.armed = False
                    raise KeyboardInterrupt("after plan transaction")
                return result
            return super().commit_effect(effect, **kwargs)

        def save_checkpoint(self, checkpoint, **kwargs):
            if self.armed and boundary == "checkpoint" and checkpoint.plan is not None:
                self.armed = False
                raise KeyboardInterrupt("before plan checkpoint")
            return super().save_checkpoint(checkpoint, **kwargs)

    store = CrashStore(tmp_path / "state.sqlite")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="create",
                        name="rewrite_todo_list",
                        arguments={"expected_revision": 0, "items": [{"description": "Inspect"}]},
                    )
                ]
            )
        ]
    )
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget(max_steps=3),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1", tool_recovery_policy=recovery_policy
        ),
    )
    with pytest.raises(KeyboardInterrupt):
        AgentRuntime(
            provider, ToolGateway(ToolContext(tmp_path), [RewriteTodoListTool()]), state_store=store
        ).run(task)
    persisted = store.get_task(task.id)
    checkpoint = store.get_checkpoint(task.id)
    expected_revision = 0 if boundary == "before_commit" else 1
    assert (0 if persisted.plan is None else persisted.plan.revision) == expected_revision
    assert checkpoint.plan == persisted.plan
    if boundary == "before_commit":
        # A prepared effect interrupted before its result has the existing recovery gate.
        assert store.get_tool_result(task.id, "create") is None
        return
    provider = FakeProvider([ModelResponse(content="Done.")])
    gateway = ToolGateway(ToolContext(tmp_path), [RewriteTodoListTool()])
    result = AgentRuntime(provider, gateway, state_store=store).resume(persisted, checkpoint)
    assert result.status is TaskStatus.COMPLETED, result.report
    assert result.plan.revision == 1
    assert store.get_checkpoint(task.id).plan == gateway.context.plan == result.plan
    assert len(store.list_task_history(task.id, kind="plan_revision")) == 1
    assert len(provider.requests) == 1
    assert not gateway.context.requires_replan
    assert result.report.plan_revision_updates == 0


def test_internal_plan_conflict_preserves_checkpoint_and_reports_state_error(tmp_path, monkeypatch):
    from patchloop.domain import ErrorKind
    from patchloop.events import EventLogger
    from patchloop.persistence import task_mutations
    from patchloop.persistence_contracts import StateConsistencyError

    original = task_mutations.apply_task_mutation_tx

    def reject_mutation(resources, connection, task, call, mutation):
        if mutation is not None:
            raise StateConsistencyError("injected plan state consistency conflict")
        return original(resources, connection, task, call, mutation)

    monkeypatch.setattr(task_mutations, "apply_task_mutation_tx", reject_mutation)
    store = SQLiteStore(tmp_path / "state.sqlite")
    trace = EventLogger(tmp_path / "trace.jsonl")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="create",
                        name="rewrite_todo_list",
                        arguments={"expected_revision": 0, "items": [{"description": "Inspect"}]},
                    )
                ]
            )
        ]
    )
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [RewriteTodoListTool()], trace),
        state_store=store,
        event_logger=trace,
    ).run(task)
    assert result.report.termination_kind is ErrorKind.STATE_CONSISTENCY
    assert result.plan is None and store.get_task(task.id).plan is None
    assert store.get_checkpoint(task.id).plan is None
    assert store.get_tool_result(task.id, "create") is None
    assert not any(event.type == "tool.completed" for event in trace.read())
    assert any(event.type == "tool.prepared" for event in trace.read())


@pytest.mark.parametrize("crash_part", ["segment-0", "merge", "epoch"])
def test_thirty_step_script_recovers_compression_receipt_without_repaying(tmp_path, crash_part):
    import os

    from patchloop.domain import TaskStatus
    from patchloop.events import EventLogger
    from patchloop.providers.context_budget import admit_context
    from patchloop.tools.notes import WriteTaskNoteTool

    class CrashStore(SQLiteStore):
        armed = True

        def commit_provider_response(self, request_id, response, **kwargs):
            result = super().commit_provider_response(request_id, response, **kwargs)
            if self.armed and self.get_provider_request(request_id).compression_part == crash_part:
                self.armed = False
                raise KeyboardInterrupt(f"after {crash_part} receipt")
            return result

        def save_checkpoint(self, checkpoint, **kwargs):
            if (
                self.armed
                and crash_part == "epoch"
                and checkpoint.pending_context_compaction is None
                and checkpoint.cache_epoch_state is not None
                and checkpoint.cache_epoch_state.generation > 0
            ):
                previous = self.get_checkpoint(checkpoint.task_id)
                if previous.pending_context_compaction is not None:
                    self.armed = False
                    raise KeyboardInterrupt("before epoch receipt publication")
            return super().save_checkpoint(checkpoint, **kwargs)

    store = CrashStore(tmp_path / "state.sqlite")
    trace = EventLogger(tmp_path / "trace.jsonl")
    (tmp_path / "sample.txt").write_text("evidence " * 1500, encoding="utf-8")
    task_id = None

    def scripted_steps():
        yield ModelResponse(
            tool_calls=[
                ToolCall(
                    id="create",
                    name="rewrite_todo_list",
                    arguments={"expected_revision": 0, "items": [{"description": "Inspect"}]},
                )
            ]
        )
        for index in range(1, 30):
            plan = store.get_task(task_id).plan
            if index % 3 == 0:
                call = ToolCall(
                    id=f"update-{index}",
                    name="update_todo_status",
                    arguments={
                        "expected_revision": plan.revision,
                        "item_id": plan.items[0].id,
                        "status": "in_progress" if index % 2 else "pending",
                    },
                )
            elif index % 3 == 1:
                call = ToolCall(
                    id=f"read-{index}",
                    name="read_file",
                    arguments={"path": "sample.txt", "start_line": 1, "max_chars": 7000 - index},
                )
            else:
                call = ToolCall(
                    id=f"note-{index}",
                    name="write_task_note",
                    arguments={"kind": "hypothesis", "text": f"Inspect evidence at step {index}."},
                )
            # Alternate modest growth and an oversized incoming model response.
            content = "quoted evidence " * (1100 if index % 5 == 0 else 120)
            yield ModelResponse(content=content, tool_calls=[call])
        yield ModelResponse(content="Done.")

    provider, transport, binding = reliability_gateway(scripted_steps(), window=24000)

    class AuditRuntime(WriterHookRuntime):
        def _persist_task(self, task):
            if self.gateway.context.plan is not None:
                plans = [
                    task.plan,
                    self.gateway.context.plan,
                    store.get_task(task.id).plan,
                    store.get_checkpoint(task.id).plan,
                ]
                assert all(plan == plans[0] for plan in plans)
            return super()._persist_task(task)

    def runtime():
        return AuditRuntime(
            provider,
            ToolGateway(
                ToolContext(tmp_path),
                [
                    RewriteTodoListTool(),
                    UpdateTodoStatusTool(),
                    ReadFileTool(),
                    WriteTaskNoteTool(),
                ],
                trace,
            ),
            state_store=store,
            event_logger=trace,
        )

    task = Task(
        goal="Inspect evidence using 30 scripted steps.",
        repository=str(tmp_path),
        budget=TaskBudget(
            max_steps=40,
            max_context_tokens=10000,
            max_seconds=600,
            max_input_tokens=1100000,
            max_output_tokens=32000,
        ),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1", provider=binding),
    )
    task_id = task.id
    with pytest.raises(KeyboardInterrupt, match="receipt"):
        runtime().run(task)
    recovered = runtime()
    result = recovered.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.cache_epoch_state.generation >= 2
    assert store.get_task(task.id).plan.revision == 10
    assert len(store.list_task_history(task.id, kind="tool_result")) == 30
    ids = [request.request_id for request in transport.requests]
    assert len(ids) == len(set(ids)), "recovered receipt must never reach transport again"
    events = list(trace.read())
    modes = [
        event.data["mode"]
        for event in events
        if event.type == "context.layered_compression.requested"
    ]
    assert "bounded_history_v1" in modes
    for request in transport.requests:
        assert admit_context(request, binding, task_input_limit=10000).fits
    assert result.report.reserved_cost_usd == 0
    target = os.environ.get("PATCHLOOP_RUNTIME_AUDIT_DIR")
    if target:
        report = {
            "schema_version": "runtime-repair-fixture.v1",
            "fixture": "30-steps",
            "crash_part": crash_part,
            "steps": 30,
            "process_recoveries": 1,
            "plan_revisions": [
                result.plan.revision,
                checkpoint.plan.revision,
                store.get_task(task.id).plan.revision,
                recovered.gateway.context.plan.revision,
            ],
            "network_attempts": transport.open_count,
            "admission_checks": sum(event.type == "context.admission" for event in events),
            "compaction_modes": modes,
            "epochs": checkpoint.cache_epoch_state.generation,
            "duplicate_submissions": len(ids) - len(set(ids)),
            "capture_incomplete": sum(
                entry.capture_incomplete for entry in store.list_task_history(task.id)
            ),
            "reserved_cost_usd": result.report.reserved_cost_usd,
            "settled_cost_usd": result.report.cost_usd,
            "receipt_metadata": [
                {
                    "request_id": request.request_id,
                    "purpose": request.purpose.value,
                    "compression_part": request.compression_part,
                    "input_digest": store.get_provider_request(request.request_id).input_digest,
                    "response_sha256": store.get_provider_request(
                        request.request_id
                    ).response_sha256,
                    "usage": store.get_provider_request(request.request_id).usage.model_dump(
                        mode="json"
                    ),
                }
                for request in transport.requests
            ],
            "bounded_source_coverage": [
                event.data for event in events if event.type == "context.bounded_history.frozen"
            ],
            "compression_usage": [
                event.data for event in events if event.type == "context.compression.usage"
            ],
            "real_provider_verified": False,
        }
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"thirty-step-{crash_part}.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )


@pytest.mark.parametrize("merge_overflow", [False, True])
def test_bounded_segments_share_one_repair_allowance(tmp_path, merge_overflow):
    from patchloop.domain import TaskRuntimeCondition, TaskStatus
    from patchloop.events import EventLogger

    fixture = Path(__file__).parents[1] / "fixtures/context_builder/compression_overflow/A.json"
    overflow = json.loads(fixture.read_text(encoding="utf-8"))["content"]

    def summary(request):
        if request.compression_part == "segment-0" or (
            merge_overflow and request.compression_part == "merge"
        ):
            return overflow
        return SUMMARY

    (tmp_path / "sample.txt").write_text("evidence")
    provider, transport, binding = reliability_gateway(
        [
            ModelResponse(
                content="quoted evidence " * 2400,
                tool_calls=[
                    ToolCall(id="read", name="read_file", arguments={"path": "sample.txt"})
                ],
            ),
            ModelResponse(content="Done."),
        ],
        window=16000,
        compression_summary=summary,
        generation_output_limit=2048,
    )
    trace = EventLogger(tmp_path / "trace.jsonl")
    task = Task(
        goal="Inspect",
        repository=str(tmp_path),
        budget=TaskBudget(
            max_steps=4,
            max_context_tokens=10000,
            max_output_tokens=32000,
            max_tool_output_chars=60000,
        ),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            compression_policy="summary_repair_v1",
            provider=binding,
        ),
    )
    result = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [ReadFileTool()]),
        state_store=SQLiteStore(tmp_path / "state.db"),
        event_logger=trace,
    ).run(task)
    parts = [
        r.compression_part for r in transport.requests if r.purpose.value == "epoch_compression"
    ]
    assert "segment-1" in parts, parts
    assert parts.count("repair") == 1, parts
    assert "merge" in parts and len(parts) <= 6
    if merge_overflow:
        assert result.runtime_condition is TaskRuntimeCondition.PAUSED
        assert any(e.data.get("reason_code") == "summary_repair_exhausted" for e in trace.read())
    else:
        assert result.status is TaskStatus.COMPLETED, result.report
    repaired = next(r for r in transport.requests if r.compression_part == "repair")
    assert repaired.tools == ()
    merged = next(r for r in transport.requests if r.compression_part == "merge")
    assert overflow not in merged.messages[-1].content
