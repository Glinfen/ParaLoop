"""P3-04 arms use the same production Runtime and a read-only Gateway."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from patchloop.domain import ErrorKind, TaskBudget, TaskStatus, ToolCall
from patchloop.evaluation.retrieval_agent import (
    ExperimentToolGateway,
    StopOnUnknownUsageProvider,
    _within_budget,
    run_agent_trial,
    successful_read_paths,
)
from patchloop.events import EventLogger
from patchloop.providers.base import (
    ModelResponse,
    ModelUsage,
    ProviderEvent,
    ProviderEventType,
    ProviderRequest,
    ProviderRequestPurpose,
)
from patchloop.providers.contracts import (
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderError,
    ProviderGeneration,
    ProviderPricing,
    ProviderProtocol,
)
from patchloop.providers.fake import FakeProvider
from patchloop.tools.base import Tool, ToolContext, ToolInputModel
from patchloop.tools.readonly import ListFilesTool


def test_agent_trial_uses_supplied_budget_in_the_production_runtime(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("def feature():\n    return True\n")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "feature.py"})]
            ),
            ModelResponse(content='{"findings":[],"uncertainties":[],"answer_status":"done"}'),
        ]
    )
    result = run_agent_trial(
        provider,
        arm="A",
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256="fixture",
        state_directory=tmp_path / "state",
        task_id="budgeted",
        prompt="Locate feature",
        budget=TaskBudget(max_steps=1, max_context_tokens=64000, max_input_tokens=1100000),
    )
    assert len(provider.requests) == 1
    assert result.status is not TaskStatus.COMPLETED


def test_window_v2_trial_transmits_policy_and_larger_tool_budget(tmp_path):
    from patchloop.compaction_config import tiered_experiment_profile
    from patchloop.providers.config import ProfileResolver

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    base = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
    data = base.model_dump(mode="json")
    data["capabilities"]["max_output_tokens"] = 65536
    data["generation"]["max_output_tokens"] = 65536
    data["fingerprint"] = ""
    binding = ProviderBinding.model_validate(data)
    responses = FakeProvider(
        [
            ModelResponse(
                content="done",
                usage=ModelUsage(
                    input_tokens=100,
                    output_tokens=10,
                    input_tokens_reported=True,
                    output_tokens_reported=True,
                ),
            )
        ]
    )

    class Gateway:
        name = "mock-gateway"

        def __init__(self):
            self.requests = []

        def complete_request(self, request, **kwargs):
            self.requests.append(request)
            return responses.complete(list(request.messages), list(request.tools))

    provider = Gateway()
    result = run_agent_trial(
        provider,
        arm="A",
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256="fixture",
        state_directory=tmp_path / "state",
        task_id="pressure-p02",
        prompt="Find the policy",
        binding=binding,
        budget=TaskBudget(
            max_steps=1,
            max_context_tokens=9000,
            max_output_tokens=1048576,
            max_input_tokens=4000000,
            max_logical_tool_calls=80,
        ),
        compression_policy="tiered_summary_v1",
        context_budget_policy="separated_v2",
        tiered_compaction=tiered_experiment_profile("tiers-1024-2048-4096-evidence-window-v2"),
    )
    assert result.execution.context_budget_policy == "separated_v2"
    assert result.budget.max_logical_tool_calls == 80
    assert provider.requests[0].max_output_tokens == 65536


def test_agent_arms_have_only_the_planned_tools_and_isolated_state(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("def feature():\n    return True\n", encoding="utf-8")
    for arm in ("A", "B", "C"):
        responses = [
            ModelResponse(
                tool_calls=[
                    ToolCall(id=f"read-{arm}", name="read_file", arguments={"path": "feature.py"})
                ]
            )
        ]
        if arm == "C":
            responses.append(
                ModelResponse(
                    tool_calls=[
                        ToolCall(id="map-C", name="get_repo_map", arguments={"query": "feature"})
                    ]
                )
            )
        responses.append(
            ModelResponse(content='{"findings":[],"uncertainties":[],"answer_status":"done"}')
        )
        provider = FakeProvider(responses)
        state = tmp_path / f"state-{arm}"
        result = run_agent_trial(
            provider,
            arm=arm,
            corpus=corpus,
            cache_directory=tmp_path / "private-index",
            corpus_sha256="fixture-corpus",
            state_directory=state,
            task_id=f"trial-{arm}",
            prompt="Locate feature and cite its line.",
        )
        assert result.status is TaskStatus.COMPLETED, result.error
        assert (state / "state.sqlite").is_file()
        assert (state / "trace.jsonl").is_file()
        names = {spec.name for spec in provider.requests[0][1]}
        assert {"list_files", "search_text", "read_file"} <= names
        assert ("search_code" in names) == (arm in {"B", "C"})
        assert ("get_repo_map" in names) == (arm == "C")
        assert "run_command" not in names
        assert "write_file" not in names


def test_agent_gateway_counts_failed_and_successful_calls(tmp_path: Path) -> None:
    (tmp_path / "feature.py").write_text("def feature():\n    pass\n", encoding="utf-8")
    trace = EventLogger(tmp_path / "trace.jsonl")
    gateway = ExperimentToolGateway(ToolContext(tmp_path), [ListFilesTool()], trace)
    for number in range(40):
        result = gateway.execute(
            "fixture", ToolCall(id=f"list-{number}", name="list_files", arguments={})
        )
        assert result.success
    exceeded = gateway.execute("fixture", ToolCall(id="list-40", name="list_files", arguments={}))
    assert not exceeded.success
    assert exceeded.error_kind is ErrorKind.BUDGET_EXCEEDED
    assert gateway.logical_calls == 41
    assert successful_read_paths(trace, gateway.context) == ()


@pytest.mark.parametrize("refuses", [False, True])
def test_bounded_finalization_keeps_schema_and_never_executes_extra_tools(tmp_path, refuses):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("def feature():\n    pass\n")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "feature.py"})]
            ),
            ModelResponse(
                tool_calls=[
                    ToolCall(id="extra", name="read_file", arguments={"path": "feature.py"})
                ]
            )
            if refuses
            else ModelResponse(content='{"findings":[],"uncertainties":[],"answer_status":"done"}'),
        ]
    )
    state = tmp_path / "state"
    result = run_agent_trial(
        provider,
        arm="A",
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256="fixture",
        state_directory=state,
        task_id="bounded",
        prompt="Locate feature",
        budget=TaskBudget(max_steps=2, max_context_tokens=64000, max_logical_tool_calls=1),
        exploration_policy="bounded_v1",
    )
    assert len(provider.requests) == 2, result.error
    assert provider.requests[0][1] == provider.requests[1][1]
    assert any("Finalization required" in m.content for m in provider.requests[1][0])
    events = EventLogger(state / "trace.jsonl").read()
    assert sum(e.type == "tool.completed" and e.data["result"]["success"] for e in events) == 1
    assert (result.status is TaskStatus.COMPLETED) is not refuses


def test_bounded_batch_crossing_limit_records_rejections_and_finalizes(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("x = 1\n")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(id=f"read-{i}", name="read_file", arguments={"path": "feature.py"})
                    for i in range(4)
                ]
            ),
            ModelResponse(
                content='{"findings":[],"uncertainties":["limited"],"answer_status":"done"}'
            ),
        ]
    )
    state = tmp_path / "state"
    result = run_agent_trial(
        provider,
        arm="A",
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256="fixture",
        state_directory=state,
        task_id="batch-boundary",
        prompt="Locate feature",
        budget=TaskBudget(max_steps=3, max_context_tokens=64000, max_logical_tool_calls=2),
        exploration_policy="bounded_v1",
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    completed = [e for e in EventLogger(state / "trace.jsonl").read() if e.type == "tool.completed"]
    assert len(completed) == 4
    assert sum(e.data["result"]["success"] for e in completed) == 2
    assert len(provider.requests) == 2


@pytest.mark.parametrize("arm", ["B0", "B1"])
def test_new_arms_use_frozen_corpus_and_profile_specific_schema(tmp_path, arm):
    from patchloop.evaluation.manifest import repository_tree_sha256

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("def unique_feature():\n    return 1\n")
    arguments = {"query": "unique_feature"}
    if arm == "B1":
        arguments.update(path="feature.py", query_kind="symbol")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="search", name="search_code", arguments=arguments)]
            ),
            ModelResponse(content="Located the feature"),
        ]
    )
    state = tmp_path / "state"
    result = run_agent_trial(
        provider,
        arm=arm,
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256=repository_tree_sha256(corpus),
        state_directory=state,
        task_id="profile",
        prompt="Locate feature",
        budget=TaskBudget(max_steps=3, max_context_tokens=64000),
        exploration_policy="bounded_v1",
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    completed = next(
        e for e in EventLogger(state / "trace.jsonl").read() if e.type == "tool.completed"
    )
    assert completed.data["result"]["success"]
    output = json.loads(completed.data["result"]["output"])
    assert isinstance(output, dict if arm == "B1" else list)
    schema = next(spec for spec in provider.requests[0][1] if spec.name == "search_code")
    assert ("query_kind" in schema.parameters["properties"]) is (arm == "B1")


def test_bounded_recovery_counts_durable_results_without_replaying_tools(tmp_path, monkeypatch):
    from patchloop.evaluation import retrieval_agent
    from patchloop.evaluation.retrieval_agent import build_gateway
    from patchloop.persistence import SQLiteStore
    from patchloop.runtime import AgentRuntime

    class Crash(SQLiteStore):
        armed = True

        def save_checkpoint(self, checkpoint, **kwargs):
            result = super().save_checkpoint(checkpoint, **kwargs)
            if self.armed and checkpoint.next_step_index == 1:
                self.armed = False
                raise KeyboardInterrupt("bounded checkpoint")
            return result

    monkeypatch.setattr(retrieval_agent, "SQLiteStore", Crash)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("x = 1\n")
    state = tmp_path / "state"
    with pytest.raises(KeyboardInterrupt, match="bounded checkpoint"):
        run_agent_trial(
            FakeProvider(
                [
                    ModelResponse(
                        tool_calls=[
                            ToolCall(id="read", name="read_file", arguments={"path": "feature.py"})
                        ]
                    )
                ]
            ),
            arm="A",
            corpus=corpus,
            cache_directory=tmp_path / "index",
            corpus_sha256="fixture",
            state_directory=state,
            task_id="resume-bounded",
            prompt="Locate feature",
            budget=TaskBudget(max_steps=3, max_context_tokens=64000, max_logical_tool_calls=1),
            exploration_policy="bounded_v1",
        )
    store = SQLiteStore(state / "state.sqlite")
    trace = EventLogger(state / "trace.jsonl")
    provider = FakeProvider([ModelResponse(content="Finished with limited evidence")])
    gateway = build_gateway(ToolContext(corpus), trace, "A", tmp_path / "index", "fixture")
    result = AgentRuntime(provider, gateway, trace, store).resume(
        store.get_task("resume-bounded"), store.get_checkpoint("resume-bounded")
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(provider.requests) == 1
    assert sum(e.type == "tool.completed" for e in trace.read()) == 1
    assert any("Finalization required" in m.content for m in provider.requests[0][0])


@pytest.mark.parametrize("policy", [
    "verify_once_v1", "verify_relations_v2", "verify_observations_v3",
])
@pytest.mark.parametrize("crash", [False, True])
def test_completion_review_continues_with_tools_once_and_survives_resume(
    tmp_path, monkeypatch, crash, policy
):
    from patchloop.evaluation import retrieval_agent
    from patchloop.persistence import SQLiteStore

    class Crash(SQLiteStore):
        armed = crash

        def save_checkpoint(self, checkpoint, **kwargs):
            saved = super().save_checkpoint(checkpoint, **kwargs)
            if self.armed and checkpoint.exploration_state.get("completion_review_done"):
                self.armed = False
                raise KeyboardInterrupt("completion review checkpoint")
            return saved

    monkeypatch.setattr(retrieval_agent, "SQLiteStore", Crash)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("def feature(): return True\n")
    final_text = (json.dumps({"findings": [], "uncertainties": [], "answer_status": "done"})
                  if policy == "verify_observations_v3" else
                  "Final answer from the additional observation.")
    provider = FakeProvider([
        ModelResponse(content="Draft: the caller relationship is unconfirmed."),
        ModelResponse(tool_calls=[ToolCall(
            id="follow-up", name="read_file", arguments={"path": "feature.py"},
        )]),
        ModelResponse(content=final_text),
    ])
    options = dict(
        arm="A", corpus=corpus, cache_directory=tmp_path / "index", corpus_sha256="fixture",
        state_directory=tmp_path / "state", task_id="review", prompt="Locate feature",
        budget=TaskBudget(max_steps=6, max_context_tokens=64000, max_logical_tool_calls=40),
        exploration_policy="bounded_v1", exploration_completion_policy=policy,
    )
    if crash:
        with pytest.raises(KeyboardInterrupt, match="completion review checkpoint"):
            run_agent_trial(provider, **options)
        from patchloop.evaluation.retrieval_agent import build_gateway
        from patchloop.runtime import AgentRuntime

        store = SQLiteStore(tmp_path / "state" / "state.sqlite")
        trace = EventLogger(tmp_path / "state" / "trace.jsonl")
        gateway = build_gateway(ToolContext(corpus), trace, "A", tmp_path / "index", "fixture")
        result = AgentRuntime(provider, gateway, trace, store).resume(
            store.get_task("review"), store.get_checkpoint("review")
        )
    else:
        result = run_agent_trial(provider, **options)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert result.report.summary == final_text
    assert len(provider.requests) == 3
    second_messages, second_tools = provider.requests[1]
    assert second_tools
    assert any("Completion review (" in m.content for m in second_messages)
    assert any(m.content.startswith("Draft:") for m in second_messages)
    assert any("Try to falsify" in m.content for m in second_messages) == (
        policy == "verify_relations_v2"
    )
    assert any("locate the\ncaller/orchestrator" in m.content
               for m in provider.requests[0][0]) == (policy != "verify_once_v1")
    trace = EventLogger(tmp_path / "state" / "trace.jsonl").read()
    assert sum(e.type == "retrieval.completion_review" for e in trace) == 1
    assert sum(e.type == "tool.completed" for e in trace) == 1


@pytest.mark.parametrize(
    "limit,batches,reminders", [(80, [6] * 5 + [2], 0), (80, [6] * 12 + [8], 2)]
)
@pytest.mark.parametrize("policy", [
    "verify_once_v1", "verify_relations_v2", "verify_observations_v3",
])
def test_review_policy_scales_reminders_and_does_not_review_forced_finalization(
    tmp_path, limit, batches, reminders, policy
):
    from patchloop.domain import Task, TaskExecutionConfig
    from patchloop.evaluation.retrieval_agent import build_gateway
    from patchloop.persistence import SQLiteStore
    from patchloop.runtime import AgentRuntime

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("x = 1\n")
    provider = FakeProvider([
        *(ModelResponse(tool_calls=[ToolCall(
            id=f"r-{step}-{i}", name="read_file", arguments={"path": "feature.py"},
        ) for i in range(size)]) for step, size in enumerate(batches)),
        ModelResponse(content="Final answer at the step limit."),
    ])
    trace = EventLogger(tmp_path / "trace.jsonl")
    store = SQLiteStore(tmp_path / "state.sqlite")
    gateway = build_gateway(ToolContext(corpus), trace, "A", tmp_path / "index", "fixture")
    gateway.logical_call_limit = limit
    task = Task(
        goal="Locate feature", repository=str(corpus),
        budget=TaskBudget(max_steps=len(batches) + 1, max_context_tokens=100000,
                          max_input_tokens=1000000, max_logical_tool_calls=limit),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1", tool_contract_version="recovery_v1",
            exploration_policy="bounded_v1", exploration_completion_policy=policy,
        ),
    )
    result = AgentRuntime(provider, gateway, trace, store).run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    messages = provider.requests[-1][0]
    assert sum("Exploration budget reminder:" in m.content for m in messages) == reminders
    assert not any("Completion review (one review" in m.content for m in messages)


@pytest.mark.parametrize("batch_sizes,expected_calls", [([6] * 6 + [4], 40), ([1] * 15, 15)])
def test_bounded_frozen_limits_and_reminder_cursors(tmp_path, batch_sizes, expected_calls):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("x = 1\n")
    responses = [
        ModelResponse(
            tool_calls=[
                ToolCall(id=f"read-{step}-{i}", name="read_file", arguments={"path": "feature.py"})
                for i in range(size)
            ]
        )
        for step, size in enumerate(batch_sizes)
    ]
    provider = FakeProvider([*responses, ModelResponse(content="Answer with limited evidence")])
    state = tmp_path / "state"
    result = run_agent_trial(
        provider,
        arm="A",
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256="fixture",
        state_directory=state,
        task_id="limits",
        prompt="Locate feature",
        budget=TaskBudget(max_steps=16, max_context_tokens=64000, max_logical_tool_calls=40),
        exploration_policy="bounded_v1",
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(provider.requests) == len(batch_sizes) + 1 <= 16
    events = EventLogger(state / "trace.jsonl").read()
    assert sum(e.type == "tool.completed" for e in events) == expected_calls
    final_messages = provider.requests[-1][0]
    assert sum("Exploration budget reminder:" in m.content for m in final_messages) == (
        2 if expected_calls == 40 else 0
    )
    assert sum("Three discovery calls returned" in m.content for m in final_messages) == 1
    assert sum("Finalization required" in m.content for m in final_messages) == 1


def test_bounded_cost_reserve_uses_last_affordable_request_to_finalize(tmp_path, monkeypatch):
    from patchloop.runtime import AgentRuntime

    monkeypatch.setattr(AgentRuntime, "_provider_reservation", lambda *_: 1.0)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    provider = FakeProvider([ModelResponse(content="Insufficient evidence; no more budget")])
    result = run_agent_trial(
        provider,
        arm="A",
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256="fixture",
        state_directory=tmp_path / "state",
        task_id="cost-boundary",
        prompt="Locate feature",
        budget=TaskBudget(max_steps=16, max_context_tokens=64000, max_cost_usd=1.5),
        exploration_policy="bounded_v1",
    )
    assert result.status is TaskStatus.COMPLETED, result.error
    assert len(provider.requests) == 1
    assert any("preserve the cost budget" in m.content for m in provider.requests[0][0])


def test_search_code_budget_keeps_valid_json_and_complete_hits(tmp_path: Path) -> None:
    class LargeSearchTool(Tool):
        name = "search_code"
        description = "fixture search"
        input_model = ToolInputModel

        def run(self, arguments: BaseModel, context: ToolContext) -> str:
            return json.dumps(
                [
                    {
                        "path": f"file-{number}.py",
                        "start_line": 1,
                        "end_line": 1,
                        "snippet": "x" * 2000,
                        "score": 1.0,
                    }
                    for number in range(50)
                ]
            )

    gateway = ExperimentToolGateway(
        ToolContext(tmp_path), [LargeSearchTool()], EventLogger(tmp_path / "trace.jsonl")
    )
    result = gateway.execute("fixture", ToolCall(id="large", name="search_code", arguments={}))
    assert result.success
    assert _within_budget(result.output)
    hits = json.loads(result.output)
    assert hits[-1]["truncated"] is True
    assert hits[-1]["omitted_hits"] > 0
    assert all(hit["snippet"] == "x" * 2000 for hit in hits[:-1])


def test_unknown_usage_stops_next_provider_request_inside_trial() -> None:
    class CountingGateway:
        calls = 0

        def complete_request(self, *_args, **_kwargs):
            self.calls += 1
            return ModelResponse(
                usage=ModelUsage(
                    input_tokens=10,
                    output_tokens=1,
                    cost_status="unknown",
                    input_tokens_reported=False,
                    output_tokens_reported=True,
                )
            )

    delegate = CountingGateway()
    guarded = StopOnUnknownUsageProvider(delegate, SimpleNamespace(profile_id="fixture"))
    request = ProviderRequest(
        request_id="fixture-request",
        task_id="fixture-task",
        step_index=0,
        purpose=ProviderRequestPurpose.AGENT_STEP,
        messages=(),
    )
    guarded.complete_request(request)
    with pytest.raises(ProviderError, match="unknown usage"):
        guarded.complete_request(request)
    assert delegate.calls == 1


def test_runtime_does_not_send_second_request_after_unknown_usage(tmp_path: Path) -> None:
    binding = ProviderBinding(
        profile_id="retrieval-test",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        model="test-model",
        base_url="https://provider.invalid/v1",
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(
            tools=True,
            multiple_tool_calls=True,
            streaming=False,
            context_window_tokens=128_000,
            max_output_tokens=8_192,
            usage_supported=True,
        ),
        generation=ProviderGeneration(max_output_tokens=1_024),
        pricing=ProviderPricing(version="test", input_per_million=1, output_per_million=1),
    )

    class CountingGateway:
        name = "retrieval-test"

        def __init__(self) -> None:
            self.binding = binding
            self.calls = 0

        def complete_request(self, request, *, control=None, on_event=None):
            del control
            self.calls += 1
            if self.calls > 1:
                raise AssertionError("a second model request was sent after unknown usage")
            response = ModelResponse(
                request_id=request.request_id,
                tool_calls=[ToolCall(id="read-unknown", name="list_files", arguments={})],
                usage=ModelUsage(
                    input_tokens=10,
                    output_tokens=1,
                    cost_status="unknown",
                    input_tokens_reported=False,
                    output_tokens_reported=True,
                ),
            )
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
                        attempt_id="attempt-1",
                        sequence=1,
                    )
                )
                on_event(
                    ProviderEvent(
                        type=ProviderEventType.RESPONSE_COMPLETED,
                        request_id=request.request_id,
                        attempt_id="attempt-1",
                        sequence=2,
                        response=response,
                    )
                )
            return response

        def complete(self, *_args, **_kwargs):
            raise AssertionError("Runtime must use complete_request")

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "feature.py").write_text("def feature():\n    return True\n", encoding="utf-8")
    delegate = CountingGateway()
    result = run_agent_trial(
        delegate,
        arm="A",
        corpus=corpus,
        cache_directory=tmp_path / "index",
        corpus_sha256="fixture",
        state_directory=tmp_path / "state",
        task_id="unknown-usage",
        prompt="Locate feature",
        binding=binding,
    )
    assert delegate.calls == 1
    assert result.status is not TaskStatus.COMPLETED


@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("valid_final", [False, True])
def test_observation_review_repairs_twice_at_most_and_resume_keeps_count(
    tmp_path, monkeypatch, crash, valid_final
):
    from patchloop.evaluation import retrieval_agent
    from patchloop.persistence import SQLiteStore

    class Crash(SQLiteStore):
        armed = crash

        def save_checkpoint(self, checkpoint, **kwargs):
            saved = super().save_checkpoint(checkpoint, **kwargs)
            if self.armed and checkpoint.exploration_state.get("evidence_review_count") == 2:
                self.armed = False
                raise KeyboardInterrupt("second evidence review saved")
            return saved

    monkeypatch.setattr(retrieval_agent, "SQLiteStore", Crash)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    final = (json.dumps({"findings": [], "uncertainties": [], "answer_status": "done"})
             if valid_final else "Still invalid after both feedbacks")
    provider = FakeProvider([ModelResponse(content=x) for x in ("draft", "still invalid", final)])
    options = dict(
        arm="A", corpus=corpus, cache_directory=tmp_path / "index", corpus_sha256="fixture",
        state_directory=tmp_path / "state", task_id="review", prompt="Locate feature",
        budget=TaskBudget(max_steps=8, max_context_tokens=64000, max_logical_tool_calls=40),
        exploration_policy="bounded_v1", exploration_completion_policy="verify_observations_v3",
    )
    if crash:
        with pytest.raises(KeyboardInterrupt, match="second evidence review saved"):
            run_agent_trial(provider, **options)
        from patchloop.runtime import AgentRuntime

        store = SQLiteStore(tmp_path / "state" / "state.sqlite")
        trace = EventLogger(tmp_path / "state" / "trace.jsonl")
        gateway = retrieval_agent.build_gateway(
            ToolContext(corpus), trace, "A", tmp_path / "index", "fixture"
        )
        result = AgentRuntime(provider, gateway, trace, store).resume(
            store.get_task("review"), store.get_checkpoint("review")
        )
    else:
        result = run_agent_trial(provider, **options)
    assert result.status is TaskStatus.COMPLETED, result.error
    assert result.report.summary == final
    assert len(provider.requests) == 3
    trace = EventLogger(tmp_path / "state" / "trace.jsonl").read()
    assert sum(e.type == "retrieval.completion_review" for e in trace) == 2
    checks = [e.data for e in trace if e.type == "retrieval.answer_reference_check"]
    assert len(checks) == 3 and checks[-1]["issue_count"] == (0 if valid_final else 1)
    assert all(c["semantic_validation"] == "not_performed" for c in checks)
