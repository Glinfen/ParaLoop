"""Offline production-path fragment runtime fixture; no semantic correctness claim."""

from patchloop.compaction_config import tiered_experiment_profile
from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, ToolCall
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider
from patchloop.runtime import AgentRuntime
from patchloop.tools import ReadFileTool, ToolContext, ToolGateway
from patchloop.tools.history import ReadHistoryTool
from tests.support.tiered_fixtures import response as fixture_response
from tests.unit.test_context_window_policy import wide_binding


def deepseek_binding():
    from patchloop.providers.contracts import ProviderBinding

    data = wide_binding(g=8192).model_dump(mode="json")
    data.update(protocol="chat_completions", dialect="deepseek", fingerprint="")
    data["capabilities"]["reasoning_transport"] = "deepseek_text"
    data["generation"]["reasoning_enabled"] = True
    return ProviderBinding.model_validate(data)


def setup_fragment_runtime(
    tmp_path,
    *,
    mode="direct",
    runtime_class=AgentRuntime,
    repair=False,
    after_reduction="always_summarize",
    cycles=1,
    deepseek=False,
    publication_policy="strict_v1",
    evidence_count=1,
    continuation_policy="preserve_v1",
    reference_index_policy="metadata_v1",
):
    repo = tmp_path / "repo"
    repo.mkdir()
    for index in range(80):
        (repo / f"file{index}.txt").write_text("历史观察内容" * 400, encoding="utf-8")
    store = SQLiteStore(tmp_path / "state.sqlite")
    config = tiered_experiment_profile("fragment-framework-v1").model_copy(
        update={
            "generation_mode": mode,
            "after_reduction": after_reduction,
            "publication_policy": publication_policy,
            "compression_continuation_policy": continuation_policy,
            "reference_index_policy": reference_index_policy,
        }
    )
    task = Task(
        goal="Read repository observations, preserve facts and report.",
        repository=str(repo),
        budget=TaskBudget(max_steps=100, max_context_tokens=12000, max_input_tokens=2000000),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            compression_policy="tiered_summary_v1",
            context_budget_policy="separated_v2",
            tiered_compaction=config,
            exploration_policy="bounded_v1",
            tool_output_policy="bounded_evidence_v2",
            tool_contract_version="recovery_v1",
        ),
    )
    provider = FakeProvider([])
    counts = {"reads": 0, "summaries": 0, "selects": 0, "history_reads": 0}
    oldest_ref = None
    binding = deepseek_binding() if deepseek else wide_binding(g=8192)

    def response(value, **kwargs):
        from patchloop.providers.contracts import ProviderContinuation

        if deepseek:
            kwargs["continuation"] = ProviderContinuation(
                deepseek_reasoning_content="Replayable fixture reasoning; retain this exact text."
            )
        return fixture_response(value, **kwargs)

    def complete(messages, tools):
        nonlocal oldest_ref
        if deepseek:
            from patchloop.providers.base import ProviderRequest
            from patchloop.providers.chat import ChatCompletionsAdapter

            ChatCompletionsAdapter("deepseek").encode(
                ProviderRequest(
                    request_id="fixture-encode",
                    task_id=task.id,
                    step_index=0,
                    purpose="agent_step",
                    messages=tuple(messages),
                    tools=tuple(tools),
                ),
                binding,
            )
        provider.requests.append((list(messages), list(tools)))
        try:
            checkpoint = store.get_checkpoint(task.id)
        except Exception:
            checkpoint = None
        if messages[0].content.startswith("PATCHLOOP_FRAGMENT_COMPACTION_V1"):
            frozen = checkpoint.pending_context_compaction.tiered_state
            if frozen.phase == "select":
                counts["selects"] += 1
                return response(
                    {
                        "status": "selected",
                        "tier": frozen.available_tiers[0],
                        "reason": "available fixture tier",
                    }
                )
            counts["summaries"] += 1
            if repair and counts["summaries"] == 1:
                alias = "E999999"
            else:
                alias = frozen.fragment_state.allowed_evidence_ids[0]
            return response(
                {
                    "status": "summary",
                    "items": [
                        {
                            "kind": "finding",
                            "text": "记录了历史观察。适用性未复核。",
                            "evidence_ids": (
                                [alias] if repair and counts["summaries"] == 1
                                else frozen.fragment_state.allowed_evidence_ids[:evidence_count]
                            ),
                        }
                    ],
                    "open_questions": [],
                }
            )
        completed = (
            (checkpoint.last_tiered_compaction or checkpoint.last_context_reduction)
            if checkpoint
            else None
        )
        if completed and oldest_ref is None:
            frozen = completed.tiered_state.fragment_state
            oldest_ref = next(
                e.history_ref
                for e in frozen.catalog.entries
                if e.alias in frozen.allowed_evidence_ids
            )
        if completed and checkpoint.context_compactions + checkpoint.context_reductions >= cycles:
            if counts["history_reads"] == 0:
                counts["history_reads"] += 1
                return response(
                    "",
                    tool_calls=[
                        ToolCall(
                            id="history-read",
                            name="read_history",
                            arguments={"ref": oldest_ref},
                        )
                    ],
                )
            return response("Done.")
        index = counts["reads"]
        counts["reads"] += 1
        return response(
            "",
            tool_calls=[
                ToolCall(
                    id=f"read-{index}", name="read_file", arguments={"path": f"file{index}.txt"}
                )
            ],
        )

    provider.complete = complete
    gateway = ToolGateway(ToolContext(repo), [ReadFileTool(), ReadHistoryTool()])
    runtime = runtime_class(provider, gateway, state_store=store)
    runtime.provider_binding = binding
    runtime.event_logger = EventLogger(tmp_path / "trace.jsonl")
    return runtime, task, provider, store, counts
