"""Actual protocol adapters, HTTP, Runtime, SQLite and native CNY settlement."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from patchloop.domain import Task, TaskRuntimeCondition, TaskStatus
from patchloop.evaluation.retrieval_cny import CnyTrialProvider
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers.base import ModelMessage, ProviderEventType, ProviderRequest
from patchloop.providers.chat import ChatCompletionsAdapter
from patchloop.providers.contracts import ProviderBinding, ProviderError
from patchloop.providers.gateway import ProviderGateway
from patchloop.providers.responses import ResponsesAdapter
from patchloop.providers.transport import HttpxTransport
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext, ToolGateway
from tests.support.provider_http_server import ProviderHTTPServer


def binding(server, protocol="chat_completions", streaming=False):
    return ProviderBinding(
        profile_id="stability-local",
        protocol=protocol,
        model="fixture",
        base_url=server.base_url,
        auth="none",
        capabilities={
            "tools": True,
            "multiple_tool_calls": True,
            "structured_output": True,
            "context_window_tokens": 128000,
            "max_output_tokens": 1024,
            "streaming": True,
            "usage_supported": True,
        },
        generation={"max_output_tokens": 32},
        transport={"streaming": streaming, "max_retries": 0},
        pricing={"version": "fixture", "input_per_million": 1, "output_per_million": 4},
    )


def response_body(protocol, reason, usage):
    if protocol == "chat_completions":
        body = {
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "partial"},
                    "finish_reason": reason,
                }
            ]
        }
        body["usage"] = {"prompt_tokens": 100, "completion_tokens": 10} if usage else None
    else:
        body = {
            "object": "response",
            "id": "resp-fixture",
            "status": reason,
            "output": [],
            "incomplete_details": {"reason": "max_output_tokens"},
        }
        body["usage"] = {"input_tokens": 100, "output_tokens": 10} if usage else None
    if usage in {"inconsistent", "partial"}:
        if usage == "inconsistent":
            body["usage"]["total_tokens"] = 999
        else:
            body["usage"].pop(
                "completion_tokens" if protocol == "chat_completions" else "output_tokens"
            )
    return body


@pytest.mark.parametrize(
    "protocol,reason",
    [
        ("chat_completions", "length"),
        ("chat_completions", "cancelled"),
        ("chat_completions", "incomplete"),
        ("responses", "incomplete"),
        ("responses", "cancelled"),
    ],
)
@pytest.mark.parametrize("known", [True, False, "inconsistent", "partial"])
def test_failure_usage_and_diagnostics_cross_http_runtime_sqlite_cny(
    tmp_path, protocol, reason, known
):
    repo = tmp_path / "repository"
    repo.mkdir()
    events = []
    with ProviderHTTPServer() as server:
        selected = binding(server, protocol)
        adapter = ChatCompletionsAdapter() if protocol == "chat_completions" else ResponsesAdapter()
        gateway = ProviderGateway(selected, adapter, HttpxTransport(server.base_url))
        server.enqueue_json(
            "/chat/completions" if protocol == "chat_completions" else "/responses",
            response_body(protocol, reason, known),
        )
        known = known is True
        guarded = CnyTrialProvider(
            gateway,
            selected,
            Decimal("2.75"),
            tmp_path / "receipt.json",
            clock=lambda: datetime(2026, 10, 3, 1, tzinfo=UTC),
        )
        store = SQLiteStore(tmp_path / "state.sqlite")
        task = Task(goal="answer", repository=str(repo))
        result = AgentRuntime(
            guarded,
            ToolGateway(ToolContext(repo), []),
            state_store=store,
            event_logger=EventLogger(tmp_path / "trace.jsonl"),
            provider_event_observer=events.append,
        ).run(task)
        assert result.runtime_condition is TaskRuntimeCondition.PAUSED
        assert len(server.requests) == 1
        attempts = store.list_task_provider_attempts(task.id)
        assert len(attempts) == 1
        attempt = attempts[0]
        assert store.get_provider_request(attempt.request_id).response is None
        assert attempt.status.value == "failed"
        assert attempt.finish_reason == reason
        assert attempt.usage_status.value == ("reported" if known else "unknown")
        assert bool(attempt.usage) is known
        assert result.report.unknown_usage_attempts == int(not known)
        assert result.report.input_tokens == (100 if known else 0)
        assert not any(e.type is ProviderEventType.RESPONSE_COMPLETED for e in events)
        receipt = json.loads(guarded.receipt.read_text("utf-8"))
        assert receipt["requests"][0]["state"] == ("settled" if known else "unknown")
        if known:
            assert receipt["requests"][0]["outcome"] == "failed"
            assert guarded.spent == Decimal("0.00014")
            assert result.report.reserved_cost_usd == 0


def test_json_truncation_publishes_usage_before_failure_without_completion(tmp_path: Path):
    del tmp_path
    with ProviderHTTPServer() as server:
        selected = binding(server)
        gateway = ProviderGateway(
            selected, ChatCompletionsAdapter(), HttpxTransport(server.base_url)
        )
        server.enqueue_json("/chat/completions", response_body("chat_completions", "length", True))
        events = []
        request = ProviderRequest(
            request_id="request",
            task_id="task",
            step_index=0,
            purpose="agent_step",
            messages=(ModelMessage(role="user", content="x"),),
        )
        with pytest.raises(ProviderError) as failure:
            gateway.complete_request(request, on_event=events.append)
        assert failure.value.details["finish_reason"] == "length"
        assert not failure.value.usage_unknown
        assert [e.type for e in events].count(ProviderEventType.USAGE) == 1
        assert ProviderEventType.RESPONSE_COMPLETED not in [e.type for e in events]


@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "length",
        "no_done",
        "partial_usage",
        "duplicate",
        "conflict",
        "model_conflict",
        "id_conflict",
    ],
)
def test_chat_sse_final_usage_missing_terminal_duplicates_and_conflicts(tmp_path, mode):
    repo = tmp_path / "repository"
    repo.mkdir()
    with ProviderHTTPServer() as server:
        selected = binding(server, streaming=True)
        first = {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "partial"},
                    "finish_reason": "stop" if mode == "success" else "length",
                }
            ]
        }
        final = {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
        frames = [first, final]
        if mode == "partial_usage":
            frames = [
                {
                    "choices": [
                        {"index": 0, "delta": {"content": "partial"}, "finish_reason": None}
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                }
            ]
        elif mode == "duplicate":
            frames.append(final)
        elif mode == "conflict":
            frames.append({"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 11}})
        elif mode in {"model_conflict", "id_conflict"}:
            first["id"] = "same-response"
            final["id"] = "same-response"
            frames.append(
                {**final, "model": "different-model"}
                if mode == "model_conflict"
                else {**final, "id": "different-response"}
            )
        if mode not in {"no_done", "partial_usage"}:
            frames.append("[DONE]")
        server.enqueue_sse("/chat/completions", frames)
        gateway = ProviderGateway(
            selected, ChatCompletionsAdapter(), HttpxTransport(server.base_url)
        )
        guarded = CnyTrialProvider(
            gateway,
            selected,
            Decimal("2.75"),
            tmp_path / "receipt.json",
            clock=lambda: datetime(2026, 10, 3, 1, tzinfo=UTC),
        )
        store = SQLiteStore(tmp_path / "state.sqlite")
        events = []
        task = Task(goal="answer", repository=str(repo))
        result = AgentRuntime(
            guarded,
            ToolGateway(ToolContext(repo), []),
            state_store=store,
            provider_event_observer=events.append,
        ).run(task)
        known = mode not in {"partial_usage", "conflict", "model_conflict", "id_conflict"}
        assert len(server.requests) == 1
        assert result.report.unknown_usage_attempts == int(not known)
        row = json.loads(guarded.receipt.read_text("utf-8"))["requests"][0]
        assert row["state"] == ("settled" if known else "unknown")
        assert guarded.spent == (Decimal("0.00014") if known else Decimal(0))
        if mode == "success":
            assert result.status is TaskStatus.COMPLETED
        else:
            if mode in {"conflict", "model_conflict", "id_conflict"}:
                assert result.status is TaskStatus.FAILED
            else:
                assert result.runtime_condition is TaskRuntimeCondition.PAUSED, (
                    result.error,
                    result.report.summary,
                )
            assert not any(e.type is ProviderEventType.RESPONSE_COMPLETED for e in events)
            attempt = store.list_task_provider_attempts(task.id)[0]
            assert bool(attempt.usage) == known
        if mode == "duplicate":
            assert sum(e.type is ProviderEventType.USAGE for e in events) == 1


def test_responses_sse_incomplete_retains_final_usage(tmp_path):
    with ProviderHTTPServer() as server:
        selected = binding(server, "responses", streaming=True)
        server.enqueue_sse(
            "/responses",
            [
                {
                    "type": "response.incomplete",
                    "response": response_body("responses", "incomplete", True),
                }
            ],
        )
        gateway = ProviderGateway(selected, ResponsesAdapter(), HttpxTransport(server.base_url))
        events = []
        request = ProviderRequest(
            request_id="request",
            task_id="task",
            step_index=0,
            purpose="agent_step",
            messages=(ModelMessage(role="user", content="x"),),
        )
        guarded = CnyTrialProvider(
            gateway,
            selected,
            Decimal("2.75"),
            tmp_path / "receipt.json",
            clock=lambda: datetime(2026, 10, 3, 1, tzinfo=UTC),
        )
        with pytest.raises(ProviderError) as error:
            guarded.complete_request(request, on_event=events.append)
        assert error.value.details["response_status"] == "incomplete"
        assert error.value.details["incomplete_reason"] == "max_output_tokens"
        assert not error.value.usage_unknown
        assert guarded.spent == Decimal("0.00014")
        assert sum(e.type is ProviderEventType.USAGE for e in events) == 1
        assert not any(e.type is ProviderEventType.RESPONSE_COMPLETED for e in events)


@pytest.mark.parametrize("known_failure", [True, False])
def test_real_paused_runtime_batch_stops_before_seventh_transport(
    tmp_path, monkeypatch, known_failure
):
    import io

    from benchmarks import run_retrieval_improvement_agent as runner
    from patchloop.evaluation.retrieval_corpus import repository_tree_sha256

    corpus = tmp_path / ".patchloop/retrieval_experiment/corpora/fixture"
    corpus.mkdir(parents=True)
    (corpus / "example.py").write_text("def example():\n    return 1\n", encoding="utf-8")
    digest = repository_tree_sha256(corpus)
    (tmp_path / "parent.json").write_text(
        json.dumps({"limit_cny": "25", "entries": {}}), encoding="utf-8"
    )
    trials = [
        dict(task_id=t, arm=a, stage="E1a", repeat=1)
        for t in ("first", "second", "third")
        for a in ("A", "B0", "B1")
    ]
    auth = dict(
        revision="retrieval-improvement-deepseek-cny-v2",
        stage="E1a",
        trials=trials,
        parent_ledger={"path": "parent.json", "sha256": "fixture"},
    )
    tasks = {
        t: dict(id=t, repository_id="fixture", prompt="Inspect example.py")
        for t in ("first", "second", "third")
    }
    output = tmp_path / "v2/E1a"
    output.mkdir(parents=True)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"key":"fake-local-test-key"}'))
    monkeypatch.setattr(runner, "offpeak_window", lambda *args: True)
    monkeypatch.setattr("patchloop.evaluation.retrieval_cny.offpeak_window", lambda *args: True)
    with ProviderHTTPServer() as server:
        selected = binding(server)
        success = response_body("chat_completions", "stop", True)
        success["choices"][0]["message"]["content"] = json.dumps(
            {"findings": [], "uncertainties": ["no verification claimed"], "answer_status": "done"}
        )
        for _ in range(3):
            server.enqueue_json("/chat/completions", success)
        for _ in range(3):
            server.enqueue_json(
                "/chat/completions", response_body("chat_completions", "length", known_failure)
            )
        report = runner._run_locked(
            tmp_path, output, auth, selected, None, tasks, {"fixture": {"corpus_sha256": digest}}
        )
        assert report["attempted"] == 6
        assert report["stop_reason"] == "stop_consecutive_infrastructure_failures"
        assert len(server.requests) == 6
        assert len(report["ledger"]["entries"]) == 6
        assert not report["reliability_gate"]
        assert report["reliability_gate"] == report["runtime_reliability_gate"]
        rows = json.loads((output / "results.json").read_text("utf-8"))
        assert [row["batch_failure"] for row in rows[3:]] == [
            "infrastructure" if known_failure else "unknown_usage"
        ] * 3
        assert all(row["runtime_condition"] == "paused" for row in rows[3:])
        entries = report["ledger"]["entries"]
        from benchmarks.run_retrieval_improvement_agent import receipts_complete

        for row in rows[3:]:
            state = output / row["identity"]
            assert (
                receipts_complete(state, output / "receipts" / f"{row['identity']}.json")
                is known_failure
            )
        assert all(
            entries[row["identity"]]["state"] == ("settled" if known_failure else "unknown")
            for row in rows[3:]
        )
        assert not (output / runner.trial_identity(trials[6], v2=True)).exists()
