"""PGW-08 Runtime integration with durable provider request lifecycles."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from uuid import uuid4

import pytest

from patchloop.domain import TaskBudget, TaskExecutionConfig, TaskRuntimeCondition, TaskStatus
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import ProviderAttemptStatus, ProviderRequestStatus
from patchloop.providers.base import (
    ModelMessage,
    ModelResponse,
    ModelUsage,
    ProviderEvent,
    ProviderEventObserver,
    ProviderEventType,
    ProviderRequest,
    ToolSpec,
)
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import (
    ChatDialect,
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorKind,
    ProviderGeneration,
    ProviderPricing,
    ProviderProtocol,
    ProviderTransportConfig,
    ReasoningTransport,
)
from patchloop.providers.transport import TransportControlError
from patchloop.runtime import AgentRuntime
from patchloop.session import SessionService
from patchloop.tools import ToolContext, ToolGateway


def _binding(protocol: ProviderProtocol) -> ProviderBinding:
    return ProviderBinding(
        profile_id=f"runtime-{protocol.value}",
        protocol=protocol,
        dialect=ChatDialect.STANDARD,
        model=f"{protocol.value}-model",
        base_url="https://provider.example/v1",
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(
            tools=True,
            multiple_tool_calls=True,
            streaming=True,
            reasoning_transport=(
                ReasoningTransport.RESPONSES_ITEMS
                if protocol is ProviderProtocol.RESPONSES
                else ReasoningTransport.NONE
            ),
            context_window_tokens=160_000,
            max_output_tokens=4_096,
            usage_supported=True,
        ),
        generation=ProviderGeneration(max_output_tokens=1_024),
        transport=ProviderTransportConfig(streaming=True, max_retries=0),
        pricing=ProviderPricing(
            version="test-local-zero",
            input_per_million=0,
            output_per_million=0,
        ),
    )


def _without_pricing(binding: ProviderBinding) -> ProviderBinding:
    payload = binding.model_dump(mode="json", exclude={"fingerprint", "pricing"})
    return ProviderBinding.model_validate(payload)


def _billable(binding: ProviderBinding) -> ProviderBinding:
    payload = binding.model_dump(mode="json", exclude={"fingerprint"})
    payload["pricing"] = {
        "version": "test-billable",
        "input_per_million": 1.0,
        "output_per_million": 2.0,
    }
    return ProviderBinding.model_validate(payload)


class _ScriptedGateway:
    def __init__(
        self,
        binding: ProviderBinding,
        responses: Iterable[ModelResponse],
        *,
        failure: ProviderError | None = None,
    ) -> None:
        self.binding = binding
        self.responses = iter(responses)
        self.failure = failure
        self.requests: list[ProviderRequest] = []

    def complete_request(
        self,
        request: ProviderRequest,
        *,
        control=None,
        on_event: ProviderEventObserver | None = None,
    ) -> ModelResponse:
        del control
        self.requests.append(request)
        attempt_id = str(uuid4())
        if on_event is not None:
            on_event(
                ProviderEvent(
                    type=ProviderEventType.REQUEST_STARTED,
                    request_id=request.request_id,
                    sequence=0,
                )
            )
            on_event(
                ProviderEvent(
                    type=ProviderEventType.ATTEMPT_STARTED,
                    request_id=request.request_id,
                    attempt_id=attempt_id,
                    sequence=1,
                )
            )
        if self.failure is not None:
            if on_event is not None:
                on_event(
                    ProviderEvent(
                        type=ProviderEventType.TEXT_DELTA,
                        request_id=request.request_id,
                        attempt_id=attempt_id,
                        sequence=2,
                        delta="incomplete",
                    )
                )
            raise self.failure
        response = next(self.responses).model_copy(update={"request_id": request.request_id})
        if on_event is not None:
            on_event(
                ProviderEvent(
                    type=ProviderEventType.RESPONSE_COMPLETED,
                    request_id=request.request_id,
                    attempt_id=attempt_id,
                    sequence=2,
                    response=response,
                )
            )
        return response

    def complete(self, messages: list[ModelMessage], tools: list[ToolSpec]) -> ModelResponse:
        del messages, tools
        raise AssertionError("Runtime must use complete_request")


class _RetryGateway:
    def __init__(self, binding: ProviderBinding, *, first_request_sent: bool) -> None:
        self.binding = binding
        self.first_request_sent = first_request_sent

    def complete_request(self, request: ProviderRequest, *, control=None, on_event=None):
        del control
        assert on_event is not None
        on_event(
            ProviderEvent(
                type=ProviderEventType.ATTEMPT_STARTED,
                request_id=request.request_id,
                attempt_id="attempt-1",
                sequence=0,
            )
        )
        on_event(
            ProviderEvent(
                type=ProviderEventType.ATTEMPT_FAILED,
                request_id=request.request_id,
                attempt_id="attempt-1",
                sequence=1,
                error_kind=ProviderErrorKind.CONNECTION.value,
                safe_message="first attempt failed",
                request_sent=self.first_request_sent,
                usage_unknown=self.first_request_sent,
            )
        )
        on_event(
            ProviderEvent(
                type=ProviderEventType.ATTEMPT_STARTED,
                request_id=request.request_id,
                attempt_id="attempt-2",
                sequence=2,
            )
        )
        response = ModelResponse(
            content="done",
            request_id=request.request_id,
            usage=ModelUsage(
                input_tokens=10,
                output_tokens=1,
                input_tokens_reported=True,
                output_tokens_reported=True,
                cost_status="estimated",
                pricing_version="test-billable",
                cost_usd=0.000012,
            ),
        )
        on_event(
            ProviderEvent(
                type=ProviderEventType.RESPONSE_COMPLETED,
                request_id=request.request_id,
                attempt_id="attempt-2",
                sequence=3,
                response=response,
            )
        )
        return response


def test_runtime_pauses_before_network_when_pricing_is_missing(tmp_path: Path) -> None:
    repository = tmp_path / "unpriced"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "unpriced.sqlite")
    binding = _without_pricing(_binding(ProviderProtocol.RESPONSES))
    provider = _ScriptedGateway(binding, [ModelResponse(content="must not run")])
    service = SessionService(
        store,
        AgentRuntime(provider, ToolGateway(ToolContext(repository), []), state_store=store),
    )
    session = service.create(str(repository), session_id="session-unpriced")
    service.start_task(session.id, "answer", task_id="task-unpriced")

    result = service.resume(session.id)

    assert result.runtime_condition is TaskRuntimeCondition.PAUSED
    assert result.report is not None
    assert result.report.summary == "provider pricing is required when a task has a dollar budget"
    assert provider.requests == []


@pytest.mark.parametrize("first_request_sent", [False, True])
def test_retry_reservation_releases_only_a_confirmed_unsent_attempt(
    tmp_path: Path, first_request_sent: bool
) -> None:
    repository = tmp_path / f"retry-{first_request_sent}"
    repository.mkdir()
    store = SQLiteStore(tmp_path / f"retry-{first_request_sent}.sqlite")
    binding = _billable(_binding(ProviderProtocol.CHAT_COMPLETIONS))
    service = SessionService(
        store,
        AgentRuntime(
            _RetryGateway(binding, first_request_sent=first_request_sent),
            ToolGateway(ToolContext(repository), []),
            state_store=store,
        ),
    )
    session = service.create(str(repository), session_id=f"session-retry-{first_request_sent}")
    service.start_task(
        session.id,
        "answer",
        task_id=f"task-retry-{first_request_sent}",
        # This original test covers the legacy monetary reservation contract;
        # layered cumulative-budget admission has its own cases below.
        execution=TaskExecutionConfig(append_only_optimization="baseline_v1"),
        budget=TaskBudget(max_context_tokens=10000),
    )

    result = service.resume(session.id)

    assert result.status is TaskStatus.COMPLETED
    assert result.report is not None
    assert result.report.provider_requests == 1
    assert result.report.provider_attempts == 2
    assert result.report.unknown_usage_attempts == int(first_request_sent)
    assert (result.report.reserved_cost_usd > 0) is first_request_sent


@pytest.mark.parametrize("limit", [None, "input", "output", "cost"])
def test_layered_retry_keeps_unknown_usage_without_inventing_an_unlimited_budget_gate(
    tmp_path, limit
):
    repository = tmp_path / "repo"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "task.sqlite")
    binding = _billable(_binding(ProviderProtocol.CHAT_COMPLETIONS))
    service = SessionService(
        store,
        AgentRuntime(
            _RetryGateway(binding, first_request_sent=True),
            ToolGateway(ToolContext(repository), []),
            state_store=store,
        ),
    )
    session = service.create(str(repository))
    task = service.start_task(
        session.id,
        "Answer the question",
        budget=TaskBudget.for_new_task(
            max_context_tokens=10000,
            max_cost_usd=10 if limit == "cost" else None,
            max_input_tokens=100000 if limit == "input" else None,
            max_output_tokens=100000 if limit == "output" else None,
        ),
        execution=TaskExecutionConfig.for_new_task(
            append_only_optimization="layered_v1",
            compression_policy="harness_v1",
            context_budget_policy="harness_window_v2",
        ),
    )
    result = service.resume(session.id)
    assert result.report.unknown_usage_attempts == 1
    assert not result.report.model_usage_exact
    attempts = store.list_task_provider_attempts(task.id)
    assert attempts[0].usage_status.value == "unknown"
    if limit is None:
        assert result.status is TaskStatus.COMPLETED, result.error
        assert len(attempts) == 2
    else:
        assert result.runtime_condition is TaskRuntimeCondition.PAUSED
        assert "usage is unknown" in result.report.summary
        assert len(attempts) == 1


@pytest.mark.parametrize(
    "protocol",
    [ProviderProtocol.CHAT_COMPLETIONS, ProviderProtocol.RESPONSES],
)
def test_runtime_journals_and_completes_both_protocol_families(
    tmp_path: Path,
    protocol: ProviderProtocol,
) -> None:
    repository = tmp_path / protocol.value
    repository.mkdir()
    store = SQLiteStore(tmp_path / f"{protocol.value}.sqlite")
    binding = _binding(protocol)
    provider = _ScriptedGateway(binding, [ModelResponse(content="done")])
    runtime = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), []),
        state_store=store,
    )
    service = SessionService(store, runtime)
    protocol_id = protocol.value.replace("_", "-")
    session = service.create(str(repository), session_id=f"session-{protocol_id}")
    task = service.start_task(session.id, "answer", task_id=f"task-{protocol_id}")

    assert task.execution.provider == binding
    result = service.resume(session.id)

    assert result.status is TaskStatus.COMPLETED
    request_id = provider.requests[0].request_id
    request = store.get_provider_request(request_id)
    assert request.status is ProviderRequestStatus.COMPLETED
    assert request.binding_fingerprint == binding.fingerprint
    attempts = store.list_provider_attempts(request_id)
    assert [attempt.status for attempt in attempts] == [ProviderAttemptStatus.SUCCEEDED]
    assert store.get_checkpoint(result.id).accounted_provider_request_ids == [request_id]


class _CrashBeforeEffectBatchStore(SQLiteStore):
    crashed = False

    def prepare_effect_batch(self, step, effects, **kwargs):
        if not self.crashed:
            self.crashed = True
            raise KeyboardInterrupt("before Effect batch")
        return super().prepare_effect_batch(step, effects, **kwargs)


def test_response_ready_is_reused_without_another_provider_call(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = _CrashBeforeEffectBatchStore(tmp_path / "state.sqlite")
    binding = _binding(ProviderProtocol.CHAT_COMPLETIONS)
    first = _ScriptedGateway(binding, [ModelResponse(content="persisted")])
    runtime = AgentRuntime(
        first,
        ToolGateway(ToolContext(repository), []),
        state_store=store,
    )
    service = SessionService(store, runtime)
    session = service.create(str(repository), session_id="session-recovery")
    task = service.start_task(session.id, "answer", task_id="task-recovery")

    with pytest.raises(KeyboardInterrupt, match="before Effect batch"):
        service.resume(session.id)

    request_id = first.requests[0].request_id
    frozen_request = first.requests[0]
    receipt = store.get_provider_request(request_id)
    assert receipt.status is ProviderRequestStatus.RESPONSE_READY
    assert receipt.binding_fingerprint == binding.fingerprint
    assert receipt.input_digest == ContinuationCodec.input_digest(
        frozen_request.model_dump(mode="json", exclude={"request_id", "total_timeout_seconds"})
    )
    assert frozen_request.purpose.value == "agent_step"
    assert frozen_request.tools == ()
    assert store.get_checkpoint(task.id).pending_provider_request_id == request_id
    replay = _ScriptedGateway(binding, [])
    resumed = AgentRuntime(
        replay,
        ToolGateway(ToolContext(repository), []),
        state_store=store,
    ).resume(store.get_task(task.id), store.get_checkpoint(task.id))

    assert resumed.status is TaskStatus.COMPLETED
    assert resumed.result == "persisted"
    assert replay.requests == []
    assert store.get_provider_request(request_id).status is ProviderRequestStatus.COMPLETED
    assert store.get_provider_request(request_id).input_digest == receipt.input_digest
    assert len(store.list_provider_attempts(request_id)) == 1
    assert store.get_checkpoint(task.id).accounted_provider_request_ids == [request_id]


def test_partial_provider_output_pauses_without_persisting_effects(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    store = SQLiteStore(tmp_path / "state.sqlite")
    binding = _binding(ProviderProtocol.RESPONSES)
    provider = _ScriptedGateway(
        binding,
        [],
        failure=ProviderError(
            ProviderErrorKind.TRUNCATED,
            "provider stream was incomplete",
            request_sent=True,
            partial_output=True,
            usage_unknown=True,
        ),
    )
    runtime = AgentRuntime(
        provider,
        ToolGateway(ToolContext(repository), []),
        state_store=store,
    )
    service = SessionService(store, runtime)
    session = service.create(str(repository), session_id="session-partial")
    task = service.start_task(session.id, "answer", task_id="task-partial")

    result = service.resume(session.id)

    assert result.status is TaskStatus.RUNNING
    assert result.runtime_condition is TaskRuntimeCondition.PAUSED
    assert store.list_effects(task.id) == []
    assert store.list_steps(task.id)[0].model_response is None
    request_id = provider.requests[0].request_id
    assert store.get_provider_request(request_id).status is ProviderRequestStatus.PENDING
    assert store.list_provider_attempts(request_id)[0].status is ProviderAttemptStatus.FAILED
    assert len([e for e in store.list_events(session.id) if e.type == "assistant/attempt"]) == 1
    assert not any(e.type == "assistant/message" for e in store.list_events(session.id))


@pytest.mark.parametrize(
    "kind, tries", [(ProviderErrorKind.CONNECTION, 3), (ProviderErrorKind.AUTHENTICATION, 1)]
)
def test_failed_attempts_return_one_step_to_the_user(tmp_path, kind, tries):
    store = SQLiteStore(tmp_path / "failures.db")
    binding = _binding(ProviderProtocol.CHAT_COMPLETIONS)

    class Failures(_ScriptedGateway):
        def complete_request(self, request, *, control, on_event):
            self.requests.append(request)
            for n in range(tries):
                attempt = str(uuid4())
                on_event(
                    ProviderEvent(
                        type=ProviderEventType.ATTEMPT_STARTED,
                        request_id=request.request_id,
                        attempt_id=attempt,
                        sequence=n * 2,
                    )
                )
                on_event(
                    ProviderEvent(
                        type=ProviderEventType.ATTEMPT_FAILED,
                        request_id=request.request_id,
                        attempt_id=attempt,
                        sequence=n * 2 + 1,
                        error_kind=kind.value,
                        request_sent=False,
                    )
                )
            raise ProviderError(kind, "scripted request failure", request_sent=False)

    model = Failures(binding, [])
    service = SessionService(
        store, AgentRuntime(model, ToolGateway(ToolContext(tmp_path), []), state_store=store)
    )
    session = service.create(str(tmp_path))
    task = service.start_task(session.id, "answer")
    paused = service.resume(session.id)
    assert paused.runtime_condition is TaskRuntimeCondition.PAUSED
    assert len(model.requests) == 1 and len(store.list_steps(task.id)) == 1
    logical = model.requests[0].request_id
    assert store.get_checkpoint(task.id).pending_provider_request_id == logical
    assert len(store.list_provider_attempts(logical)) == tries
    attempts = [e for e in store.list_events(session.id) if e.type == "assistant/attempt"]
    assert len(attempts) == tries and all(e.data["request_id"] == logical for e in attempts)
    assert not any(e.type == "assistant/message" for e in store.list_events(session.id))
    if kind is ProviderErrorKind.AUTHENTICATION:
        assert "configuration" in paused.report.summary


@pytest.mark.parametrize("with_text", [True, False])
def test_user_pause_delivers_only_the_visible_prefix_of_that_attempt(tmp_path, with_text):
    store = SQLiteStore(tmp_path / "stream.db")
    binding = _binding(ProviderProtocol.RESPONSES)
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"

    class InterruptStream(_ScriptedGateway):
        def complete_request(self, request, *, control, on_event):
            self.requests.append(request)
            events = [(ProviderEventType.ATTEMPT_STARTED, None)]
            if with_text:
                events.extend(
                    [
                        (ProviderEventType.TEXT_DELTA, "Partial answer sk-proj-"),
                        (ProviderEventType.TEXT_DELTA, "abcdefghijklmnopqrstuvwxyz123456"),
                    ]
                )
            events.extend(
                [
                    (ProviderEventType.REASONING_DELTA, "unpublished reasoning"),
                    (ProviderEventType.TOOL_CALL_DELTA, "unfinished arguments"),
                ]
            )
            for n, (kind, delta) in enumerate(events):
                on_event(
                    ProviderEvent(
                        type=kind,
                        request_id=request.request_id,
                        attempt_id="stopped-stream",
                        sequence=n,
                        delta=delta,
                    )
                )
            service.request_pause(session.id)
            assert control() == "pause"
            on_event(
                ProviderEvent(
                    type=ProviderEventType.ATTEMPT_FAILED,
                    request_id=request.request_id,
                    attempt_id="stopped-stream",
                    sequence=len(events),
                    error_kind="cancelled",
                    request_sent=True,
                    usage_unknown=True,
                )
            )
            raise TransportControlError("pause")

    first = InterruptStream(binding, [])
    service = SessionService(
        store, AgentRuntime(first, ToolGateway(ToolContext(tmp_path), []), state_store=store)
    )
    session = service.create(str(tmp_path))
    task = service.start_task(
        session.id, "answer", budget=TaskBudget.for_new_task(max_cost_usd=None)
    )
    assert service.resume(session.id).runtime_condition is TaskRuntimeCondition.PAUSED
    (record,) = store.list_provider_attempts(first.requests[0].request_id)
    assert record.user_interrupted and record.usage_status.value == "unknown"
    assert store.get_checkpoint(task.id).unknown_usage_attempts == 1
    events = store.list_events(session.id)
    assert len([e for e in events if e.type == "assistant/attempt"]) == 1
    prefix = [e for e in events if e.type == "assistant/message"]
    assert [e.data["content"] for e in prefix] == (
        ["Partial answer [REDACTED]"] if with_text else []
    )
    assert all(e.data["interrupted"] for e in prefix)
    assert not store.list_effects(task.id) and not store.list_turns(session.id)

    store = SQLiteStore(store.path)
    next_model = _ScriptedGateway(binding, [ModelResponse(content="complete")])
    resumed = SessionService(
        store, AgentRuntime(next_model, ToolGateway(ToolContext(tmp_path), []), state_store=store)
    )
    result = resumed.resume_task(task.id)
    assert result.status is TaskStatus.COMPLETED, result.report
    (request,) = next_model.requests
    assert request.step_index == 1
    messages = request.messages
    assert sum(
        m.role == "assistant" and m.content == "Partial answer [REDACTED]" for m in messages
    ) == int(with_text)
    assert not any(
        value in m.content
        for m in messages
        for value in (secret, "unpublished reasoning", "unfinished arguments")
    )
    assert store.get_checkpoint(task.id).unknown_usage_attempts == 1


@pytest.mark.parametrize("entry", ["session", "task"])
def test_cli_retries_only_the_named_ambiguous_request(tmp_path, monkeypatch, entry):
    from typer.testing import CliRunner

    import patchloop.cli as cli

    store = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db")
    binding = _binding(ProviderProtocol.CHAT_COMPLETIONS)
    first = _ScriptedGateway(
        binding,
        [],
        failure=ProviderError(
            ProviderErrorKind.TRUNCATED,
            "incomplete stream",
            request_sent=True,
            usage_unknown=True,
        ),
    )
    service = SessionService(
        store, AgentRuntime(first, ToolGateway(ToolContext(tmp_path), []), state_store=store)
    )
    session = service.create(str(tmp_path))
    task = service.start_task(
        session.id, "answer", budget=TaskBudget.for_new_task(max_cost_usd=None)
    )
    assert service.resume(session.id).runtime_condition is TaskRuntimeCondition.PAUSED
    (original,) = first.requests
    record = store.get_provider_request(original.request_id)
    next_model = _ScriptedGateway(binding, [ModelResponse(content="done")])
    services = cli._workspace_services(tmp_path)
    instructions = cli._next_commands(services, session.id, store.get_task(task.id), [], [])
    hints = [cmd for cmd in instructions if "--retry-provider-request-id" in cmd]
    assert len(hints) == 2 and all(cmd.endswith(original.request_id) for cmd in hints)

    def new_service(services, task, **kwargs):
        return SessionService(
            store,
            AgentRuntime(next_model, ToolGateway(ToolContext(tmp_path), []), state_store=store),
        )

    monkeypatch.setattr(cli, "_session_runtime_service", new_service)
    cmd = (
        ["session", "--repo", str(tmp_path), "resume", session.id]
        if entry == "session"
        else ["resume", task.id, "--repo", str(tmp_path)]
    )
    runner = CliRunner()
    ordinary = runner.invoke(cli.app, cmd)
    assert ordinary.exit_code != 0
    assert next_model.requests == []
    assert store.get_provider_request(record.request_id) == record
    wrong = runner.invoke(cli.app, [*cmd, "--retry-provider-request-id", "other-request"])
    assert wrong.exit_code != 0 and next_model.requests == []
    result = runner.invoke(cli.app, [*cmd, "--retry-provider-request-id", original.request_id])
    assert result.exit_code == 0, result.output
    assert next_model.requests[-1].messages == original.messages
    assert len(next_model.requests) == 1
    assert (
        store.get_provider_request(record.request_id).session_event_sequence
        == record.session_event_sequence
    )
    attempts = store.list_provider_attempts(record.request_id)
    assert [attempt.status for attempt in attempts] == [
        ProviderAttemptStatus.FAILED,
        ProviderAttemptStatus.SUCCEEDED,
    ]
    assert attempts[0].usage_status.value == "unknown"
