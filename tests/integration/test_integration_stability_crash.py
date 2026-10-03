"""Kill at durable provider/CNY boundaries and resume without transport replay."""

import multiprocessing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from patchloop.domain import Task, TaskRuntimeCondition
from patchloop.evaluation.retrieval_cny import CnyTrialProvider
from patchloop.events import EventLogger
from patchloop.execution.ownership import ExecutionOwnershipManager
from patchloop.persistence import SQLiteStore
from patchloop.providers.base import ProviderEventType
from patchloop.providers.chat import ChatCompletionsAdapter
from patchloop.providers.gateway import ProviderGateway
from patchloop.providers.transport import HttpxTransport
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext, ToolGateway
from tests.integration.test_integration_stability_provider import binding, response_body
from tests.support.provider_http_server import ProviderHTTPServer


def _crash_worker(directory, endpoint, point, reached, release):
    root = Path(directory)
    selected = binding(endpoint)

    def barrier():
        reached.set()
        if not release.wait(30):
            raise TimeoutError("parent did not terminate worker at barrier")

    class BarrierCny(CnyTrialProvider):
        def save(self):
            super().save()
            if point == "cny" and any(row["state"] == "settled" for row in self.requests):
                barrier()

    def observe(event):
        if (point == "usage" and event.type is ProviderEventType.USAGE and event.usage_final) or (
            point == "failed" and event.type is ProviderEventType.ATTEMPT_FAILED
        ):
            barrier()

    guarded = BarrierCny(
        ProviderGateway(selected, ChatCompletionsAdapter(), HttpxTransport(endpoint.base_url)),
        selected,
        Decimal("2.75"),
        root / "receipt.json",
        clock=lambda: datetime(2026, 10, 3, 1, tzinfo=UTC),
    )
    AgentRuntime(
        guarded,
        ToolGateway(ToolContext(root / "repository"), []),
        state_store=SQLiteStore(root / "state.sqlite"),
        event_logger=EventLogger(root / "trace.jsonl"),
        provider_event_observer=observe,
    ).run(Task(id="crash-task", goal="answer", repository=str(root / "repository")))


@pytest.mark.parametrize("point", ["usage", "failed", "cny"])
def test_final_usage_crash_reconciles_once_without_resend(tmp_path, point):
    from types import SimpleNamespace

    (tmp_path / "repository").mkdir()
    spawn = multiprocessing.get_context("spawn")
    reached, release = spawn.Event(), spawn.Event()
    with ProviderHTTPServer() as server:
        selected = binding(server)
        server.enqueue_json("/chat/completions", response_body("chat_completions", "length", True))
        process = spawn.Process(
            target=_crash_worker,
            args=(
                str(tmp_path),
                SimpleNamespace(base_url=server.base_url),
                point,
                reached,
                release,
            ),
        )
        process.start()
        try:
            assert reached.wait(30), f"worker exited {process.exitcode} before {point} barrier"
        finally:
            process.terminate()
            process.join(10)
        assert not process.is_alive()
        assert len(server.requests) == 1
        store = SQLiteStore(tmp_path / "state.sqlite")
        attempt = store.list_task_provider_attempts("crash-task")[0]
        record = store.get_provider_request(attempt.request_id)
        assert record.response is None
        assert attempt.usage is not None and attempt.usage.input_tokens == 100
        assert attempt.usage_status.value == "reported"
        assert attempt.finish_reason == "length"
        frozen_digest = record.input_digest
        guarded = CnyTrialProvider(
            ProviderGateway(selected, ChatCompletionsAdapter(), HttpxTransport(server.base_url)),
            selected,
            Decimal("2.75"),
            tmp_path / "receipt.json",
            clock=lambda: datetime(2026, 10, 3, 1, tzinfo=UTC),
        )
        guarded.reconcile(record, [attempt])
        guarded.reconcile(record, [attempt])
        assert guarded.spent == Decimal("0.00014") and not guarded.unknown
        for bad_record, bad_attempts in [
            (record.model_copy(update={"input_digest": "wrong"}), [attempt]),
            (record.model_copy(update={"binding_fingerprint": "wrong"}), [attempt]),
            (record, [attempt.model_copy(update={"usage_conflict": True})]),
            (record, []),
            (record, [attempt, attempt]),
            (
                record,
                [
                    attempt.model_copy(
                        update={"usage": attempt.usage.model_copy(update={"output_tokens": 11})}
                    )
                ],
            ),
        ]:
            with pytest.raises(ValueError):
                guarded.reconcile(bad_record, bad_attempts)
        digest = guarded.requests[0].pop("input_digest")
        with pytest.raises(ValueError, match="frozen input"):
            guarded.reconcile(record, [attempt])
        guarded.requests[0]["input_digest"] = digest
        assert guarded.spent == Decimal("0.00014")
        manager = ExecutionOwnershipManager(
            store, clock=lambda: datetime.now(UTC) + timedelta(minutes=5)
        )
        for _ in range(2):
            task = store.get_task("crash-task")
            result = AgentRuntime(
                guarded,
                ToolGateway(ToolContext(tmp_path / "repository"), []),
                state_store=store,
                ownership_manager=manager,
                event_logger=EventLogger(tmp_path / "trace.jsonl"),
            ).resume(task, store.get_checkpoint(task.id))
            assert result.runtime_condition is TaskRuntimeCondition.PAUSED
            assert result.report.input_tokens == 100
            assert result.report.unknown_usage_attempts == 0
            assert result.report.cost_usd == pytest.approx(0.00014)
            assert store.get_provider_request(attempt.request_id).input_digest == frozen_digest
            assert store.get_provider_request(attempt.request_id).response is None
            assert guarded.spent == Decimal("0.00014")
            assert len(server.requests) == 1


def test_sent_request_crash_without_usage_pauses_before_transport_replay(tmp_path):
    from types import SimpleNamespace

    class GateServer(ProviderHTTPServer):
        def take_response(self, path):
            self.headers_started.set()
            if not self.release_headers.wait(30):
                raise TimeoutError("parent did not terminate request before response")
            return super().take_response(path)

    (tmp_path / "repository").mkdir()
    spawn = multiprocessing.get_context("spawn")
    # Keep parent references alive until the spawned child rebuilds the semaphores.
    reached, release = spawn.Event(), spawn.Event()
    with GateServer() as server:
        selected = binding(server)
        server.enqueue_json("/chat/completions", response_body("chat_completions", "stop", True))
        process = spawn.Process(
            target=_crash_worker,
            args=(
                str(tmp_path),
                SimpleNamespace(base_url=server.base_url),
                "sent_unknown",
                reached,
                release,
            ),
        )
        process.start()
        try:
            assert server.headers_started.wait(30), (
                "HTTP request never reached the response barrier"
            )
        finally:
            process.terminate()
            process.join(10)
        assert not process.is_alive()
        server.release_headers.set()
        assert len(server.requests) == 1
        store = SQLiteStore(tmp_path / "state.sqlite")
        attempt = store.list_task_provider_attempts("crash-task")[0]
        record = store.get_provider_request(attempt.request_id)
        assert record.response is None
        assert attempt.usage is None and attempt.request_sent is None
        guarded = CnyTrialProvider(
            ProviderGateway(selected, ChatCompletionsAdapter(), HttpxTransport(server.base_url)),
            selected,
            Decimal("2.75"),
            tmp_path / "receipt.json",
            clock=lambda: datetime(2026, 10, 3, 1, tzinfo=UTC),
        )
        with pytest.raises(ValueError, match="trustworthy final usage"):
            guarded.reconcile(record, [attempt])
        assert guarded.spent == 0 and guarded.unknown
        manager = ExecutionOwnershipManager(
            store, clock=lambda: datetime.now(UTC) + timedelta(minutes=5)
        )
        for _ in range(2):
            task = store.get_task("crash-task")
            # Use the actual Gateway directly: CNY's own unknown-receipt admission
            # must not conceal a Runtime replay defect.
            result = AgentRuntime(
                SimpleNamespace(
                    name=guarded.name,
                    binding=selected,
                    complete_request=guarded.delegate.complete_request,
                ),
                ToolGateway(ToolContext(tmp_path / "repository"), []),
                state_store=store,
                ownership_manager=manager,
                event_logger=EventLogger(tmp_path / "trace.jsonl"),
            ).resume(task, store.get_checkpoint(task.id))
            assert result.runtime_condition is TaskRuntimeCondition.PAUSED
            assert result.report.input_tokens == 0
            assert result.report.unknown_usage_attempts == 1
            assert result.report.reserved_cost_usd > 0
            assert result.report.cost_status == "unknown"
            assert len(store.list_task_provider_attempts(task.id)) == 1
            assert store.get_provider_request(record.request_id).input_digest == record.input_digest
            assert store.get_provider_request(record.request_id).response is None
            assert len(server.requests) == 1
