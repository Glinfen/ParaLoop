"""Verify the new live runner's interruption/recovery and mechanical verdict without network."""

import json
from pathlib import Path

import pytest

from benchmarks.harness_baseline_smoke import run, scenario_files
from patchloop.domain import ToolCall
from patchloop.execution.model_calls import binding_for_provider
from patchloop.providers import FakeProvider, ModelResponse, ModelUsage
from patchloop.providers.contracts import ProviderBinding
from patchloop.runtime import AgentRuntime
from tests.support.runtime_hooks import intercept_model_calls


@pytest.mark.parametrize(
    ("scenario", "soft_mid"), [("baseline", None), ("task_local", None), ("task_local", 128)]
)
def test_live_runner_requires_compaction_and_reuses_durable_summary(
    tmp_path, monkeypatch, scenario, soft_mid
):
    files = scenario_files(scenario)

    class FixtureProvider(FakeProvider):
        def __init__(self):
            super().__init__([])
            self.index = 0
            self.summaries = 0

        def complete(self, messages, tools):
            usage = ModelUsage(
                input_tokens=100,
                output_tokens=20,
                input_tokens_reported=True,
                output_tokens_reported=True,
            )
            if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
                self.summaries += 1
                summary = {
                    "constraints": [],
                    "paths": files[: self.index],
                    "decisions": [],
                    "failures": [],
                    "tests": [],
                    "unfinished": files[self.index :],
                    "next_step": "Continue reading the next unread file.",
                }
                if soft_mid is not None:
                    summary = {"tier": "low", "summary": summary}
                return ModelResponse(
                    content=json.dumps(summary),
                    usage=usage,
                )
            if self.index < len(files):
                path = files[self.index]
                self.index += 1
                return ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id=f"read-{self.index}",
                            name="read_file",
                            arguments={"path": path},
                        )
                    ],
                    usage=usage,
                )
            return ModelResponse(
                content=json.dumps(
                    {
                        "owner": "northgate",
                        "ttl_seconds": 211,
                        "final_marker": "BASELINE-END-7429",
                    }
                ),
                usage=usage,
            )

    provider = FixtureProvider()
    monkeypatch.setattr(
        "benchmarks.harness_baseline_smoke.ProviderFactory.create", lambda *args: provider
    )
    config = binding_for_provider(None, None).model_dump(mode="json")
    config["generation"]["max_output_tokens"] = 8192
    config["capabilities"]["max_output_tokens"] = 8192
    config["capabilities"]["context_window_tokens"] = 128000
    config["fingerprint"] = ""
    binding = ProviderBinding.model_validate(config)
    provider.binding = binding
    output = tmp_path / "run"
    run(binding, Path("unused.env"), output, scenario, soft_mid)
    report = json.loads((output / "engineering-checks.json").read_text())
    assert report["passed"], report["failed_checks"]
    assert report["compactions"] == provider.summaries >= 2
    assert report["fixture_answer_matches"]


@pytest.mark.parametrize("soft_mid", [None, 128])
@pytest.mark.parametrize("interrupt", [None, "published", "committed", "reduced"])
def test_eight_reads_rebudget_and_resume_without_reexecution(
    tmp_path, monkeypatch, soft_mid, interrupt
):
    from patchloop.context.engine import ContextEngine
    from patchloop.domain import (
        PromptCacheLayout,
        Task,
        TaskBudget,
        TaskExecutionConfig,
        TaskStatus,
    )
    from patchloop.events import EventLogger
    from patchloop.persistence import SQLiteStore
    from patchloop.prompt_cache.coordinator import compute_prefix_budget
    from patchloop.tools import ReadFileTool, ToolContext, ToolGateway
    from patchloop.tools.history import ReadHistoryTool

    text = "".join(f"line {i:04}: " + "evidence " * 12 + "\n" for i in range(300))
    for i in range(8):
        (tmp_path / f"large-{i}.txt").write_text(text)
    store = SQLiteStore(tmp_path / "state.db")
    trace = EventLogger(tmp_path / "trace.jsonl")
    calls = [
        ToolCall(id=f"read-{i}", name="read_file", arguments={"path": f"large-{i}.txt"})
        for i in range(8)
    ]
    provider = FakeProvider([ModelResponse(tool_calls=calls), ModelResponse(content="Observed.")])
    gateway = ToolGateway(ToolContext(tmp_path), [ReadFileTool(), ReadHistoryTool()], trace)
    runtime = AgentRuntime(provider, gateway, trace, store)
    task = Task(
        goal="Inspect the evidence. " + "constraint " * 3400,
        repository=str(tmp_path),
        budget=TaskBudget(max_context_tokens=24000),
        execution=TaskExecutionConfig(
            prompt_cache_layout=PromptCacheLayout.APPEND_ONLY,
            append_only_optimization="harness_v1",
            tool_contract_version="recovery_v1",
            harness_summary_mid_units=soft_mid,
        ),
    )
    executions = []
    execute = gateway.execute

    def counted(*args, **kwargs):
        executions.append(args[1].id)
        return execute(*args, **kwargs)

    monkeypatch.setattr(gateway, "execute", counted)
    if interrupt == "committed":
        import patchloop.context.service as module

        bound = module.bound_tool_batch

        def stop(*args, **kwargs):
            raise KeyboardInterrupt("committed, before publication")

        monkeypatch.setattr(module, "bound_tool_batch", stop)
    if interrupt == "reduced":
        persist = runtime._assembly.writer.save_checkpoint

        def stop_after_reduction(checkpoint):
            persist(checkpoint)
            if trace.read()[-1].type == "context.tool_batch":
                raise KeyboardInterrupt("reduced, before request preparation")

        monkeypatch.setattr(runtime._assembly.writer, "save_checkpoint", stop_after_reduction)
    if interrupt == "published":

        def stop(execute, policy, candidate, *args, **kwargs):
            if candidate.step_index == 1:
                raise KeyboardInterrupt("reduction checkpoint persisted")
            return execute(policy, candidate, *args, **kwargs)

        restore_requests = intercept_model_calls(runtime, stop)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            runtime.run(task)
        if interrupt == "committed":
            monkeypatch.setattr(module, "bound_tool_batch", bound)
        if interrupt == "published":
            restore_requests()
        if interrupt == "reduced":
            monkeypatch.setattr(runtime._assembly.writer, "save_checkpoint", persist)
        checkpoint = store.get_checkpoint(task.id)
        saved = checkpoint.model_dump_json()
        result = runtime.resume(store.get_task(task.id), checkpoint)
        assert checkpoint.model_dump_json() == saved
        if interrupt in {"published", "reduced"}:
            assert [m for m in checkpoint.messages if m.role == "tool"] == [
                m for m in provider.requests[-1][0] if m.role == "tool"
            ]
    else:
        result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.result
    assert executions == [call.id for call in calls]
    assert result.result == "Observed."
    events = [e for e in trace.read() if e.type == "context.tool_batch"]
    assert any(e.data["strategy"] == "unsent_reallocation" for e in events)
    messages, specs = provider.requests[-1]
    bounded = [m for m in messages if m.role == "tool"]
    assert [m.tool_call_id for m in bounded] == [call.id for call in calls]
    assert ContextEngine.estimate_messages(bounded) <= 4000
    budget = compute_prefix_budget(
        task.budget,
        runtime.provider_binding,
        specs,
        policy=runtime._assembly.context_service.optimization_policy,
        harness_summary_mid_units=soft_mid,
    )
    for request_messages, request_tools in provider.requests:
        assert (
            ContextEngine.estimate_messages(request_messages)
            + ContextEngine.estimate_tools(request_tools)
        ) <= budget.ordinary_limit
    assert messages[: len(provider.requests[0][0])] == provider.requests[0][0]
    for message in bounded:
        envelope = json.loads(message.content)
        assert envelope["success"]
        assert envelope["output_truncated"]
        page = store.read_history(task.id, envelope["history_ref"], limit=8000)
        assert "line 0000" in page.content
    completed = [e for e in trace.read() if e.type == "task.completed"]
    assert len(completed) == 1 and completed[0].data["completion_reason"] == "provider_final"


@pytest.mark.parametrize(
    "root_repeats,action_text,reason",
    [
        (5000, "", "fixed_root_schema_publication"),
        (3400, "reasoning " * 1800, "tool_arguments_or_non_tool_tail"),
        (3800, "", "minimum_tool_receipts"),
    ],
)
def test_irreducible_batch_pauses_without_summary_request(
    tmp_path, root_repeats, action_text, reason
):
    from patchloop.domain import (
        PromptCacheLayout,
        Task,
        TaskBudget,
        TaskExecutionConfig,
        TaskStatus,
    )
    from patchloop.events import EventLogger
    from patchloop.persistence import SQLiteStore
    from patchloop.tools import ReadFileTool, ToolContext, ToolGateway
    from patchloop.tools.history import ReadHistoryTool

    for i in range(8):
        (tmp_path / f"large-{i}.txt").write_text("evidence " * 12 + "\n" + "line\n" * 900)
    calls = [
        ToolCall(id=f"read-{i}", name="read_file", arguments={"path": f"large-{i}.txt"})
        for i in range(8)
    ]
    provider = FakeProvider([ModelResponse(content=action_text, tool_calls=calls)])
    trace = EventLogger(tmp_path / "trace.jsonl")
    runtime = AgentRuntime(
        provider,
        ToolGateway(ToolContext(tmp_path), [ReadFileTool(), ReadHistoryTool()], trace),
        trace,
        SQLiteStore(tmp_path / "state.db"),
    )
    task = Task(
        goal="constraint " * root_repeats,
        repository=str(tmp_path),
        budget=TaskBudget(max_context_tokens=24000),
        execution=TaskExecutionConfig(
            prompt_cache_layout=PromptCacheLayout.APPEND_ONLY,
            append_only_optimization="harness_v1",
            tool_contract_version="recovery_v1",
        ),
    )
    result = runtime.run(task)
    assert result.status is not TaskStatus.COMPLETED
    failures = [e for e in trace.read() if e.type == "context.budget_exceeded"]
    if root_repeats == 5000:
        assert reason in result.report.summary
        assert not provider.requests
    else:
        assert failures and reason in failures[-1].data["reason"]
        assert len(provider.requests) == 1
    assert not any(e.type == "cache.compression.requested" for e in trace.read())
