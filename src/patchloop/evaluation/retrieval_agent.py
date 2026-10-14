"""Read-only tool boundary for the P3-04 Agent exploration arms."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any, Literal, cast

from patchloop.compaction_config import TieredCompactionConfig
from patchloop.context.engine import ContextEngine
from patchloop.domain import (
    ContextFeaturesV1,
    ErrorKind,
    PromptCacheLayout,
    Task,
    TaskBudget,
    TaskExecutionConfig,
    ToolCall,
    ToolResult,
)
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers.base import (
    ModelMessage,
    ModelProvider,
    ModelResponse,
    ProviderControl,
    ProviderEventObserver,
    ProviderGateway,
    ProviderRequest,
    ToolSpec,
)
from patchloop.providers.contracts import ProviderBinding, ProviderError, ProviderErrorKind
from patchloop.runtime import AgentRuntime
from patchloop.tools.base import PermissionLevel, Tool, ToolContext
from patchloop.tools.gateway import ToolGateway, ToolPolicy
from patchloop.tools.history import ReadHistoryTool
from patchloop.tools.intelligence import (
    ExperimentSearchCodeTool,
    GetRepoMapTool,
    SharedExperimentSearchCodeTool,
)
from patchloop.tools.notes import WriteTaskNoteTool
from patchloop.tools.plan import RewriteTodoListTool, UpdateTodoStatusTool
from patchloop.tools.readonly import ListFilesTool, ReadFileTool, SearchTextTool

MAX_TOOL_CALLS = 40
MAX_TOOL_TOKENS = 4000
MAX_TOOL_CHARS = 16000


class StopOnUnknownUsageProvider:
    """Stop the next request inside a trial after any unreliable usage response."""

    def __init__(self, delegate: ProviderGateway, binding: ProviderBinding) -> None:
        self.delegate = delegate
        self.binding = binding
        self.usage_unknown = False

    @property
    def name(self) -> str:
        return getattr(self.delegate, "name", self.binding.profile_id)

    def _before_request(self) -> None:
        if self.usage_unknown:
            raise ProviderError(
                ProviderErrorKind.BUDGET_EXCEEDED,
                "prior provider response had unknown usage; retrieval trial stopped",
                usage_unknown=True,
            )

    def _observe(self, response: ModelResponse) -> ModelResponse:
        usage = response.usage
        if (
            usage.cost_status != "estimated"
            or usage.input_tokens_reported is not True
            or usage.output_tokens_reported is not True
        ):
            self.usage_unknown = True
        return response

    def complete_request(
        self,
        request: ProviderRequest,
        *,
        control: ProviderControl | None = None,
        on_event: ProviderEventObserver | None = None,
    ) -> ModelResponse:
        self._before_request()
        return self._observe(
            self.delegate.complete_request(request, control=control, on_event=on_event)
        )

    def complete(self, messages: list[ModelMessage], tools: list[ToolSpec]) -> ModelResponse:
        self._before_request()
        return self._observe(self.delegate.complete(messages, tools))


def successful_read_paths(trace: EventLogger | None, context: ToolContext) -> tuple[str, ...]:
    """Use successful read_file events, not search-result recent paths."""
    paths: list[str] = []
    if trace is None:
        return ()
    for event in reversed(trace.read()):
        if event.type != "tool.completed":
            continue
        call = event.data.get("call", {})
        result = event.data.get("result", {})
        if call.get("name") != "read_file" or result.get("success") is not True:
            continue
        raw = call.get("arguments", {}).get("path")
        if not isinstance(raw, str):
            continue
        try:
            path = context.resolve_path(raw).relative_to(context.repository).as_posix()
        except (OSError, ValueError):
            continue
        if path not in paths:
            paths.append(path)
        if len(paths) == 3:
            break
    return tuple(paths)


def _within_budget(output: str) -> bool:
    return (
        len(output) <= MAX_TOOL_CHARS
        and ContextEngine.estimate_message(ModelMessage(role="tool", content=output))
        <= MAX_TOOL_TOKENS
    )


def _limit_output(output: str) -> tuple[str, bool]:
    if _within_budget(output):
        return output, False
    suffix = "\n... truncated by retrieval experiment tool budget"
    low, high = 0, min(len(output), MAX_TOOL_CHARS)
    while low < high:
        middle = (low + high + 1) // 2
        if _within_budget(output[:middle] + suffix):
            low = middle
        else:
            high = middle - 1
    return output[:low] + suffix, True


def _limit_search_hits(output: str) -> tuple[str, bool]:
    """Preserve a valid JSON list when scored search results exceed the tool budget."""
    try:
        hits = json.loads(output)
    except ValueError:
        return _limit_output(output)
    if not isinstance(hits, list):
        return _limit_output(output)
    compact = json.dumps(hits, ensure_ascii=False, separators=(",", ":"))
    if _within_budget(compact):
        return compact, False
    visible: list[dict[str, Any]] = []
    for hit in hits:
        if not isinstance(hit, dict):
            return _limit_output(output)
        candidate = [
            *visible,
            hit,
            {"truncated": True, "omitted_hits": len(hits) - len(visible) - 1},
        ]
        encoded = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
        if not _within_budget(encoded):
            break
        visible.append(hit)
    while True:
        bounded = json.dumps(
            [*visible, {"truncated": True, "omitted_hits": len(hits) - len(visible)}],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if _within_budget(bounded) or not visible:
            break
        visible.pop()
    return bounded, True


class ExperimentToolGateway(ToolGateway):
    """Count every logical call and bound every model-visible tool response."""

    def __init__(self, context: ToolContext, tools: list[Tool], trace: EventLogger | None) -> None:
        super().__init__(
            context,
            tools,
            trace,
            ToolPolicy(frozenset({PermissionLevel.READ})),
        )
        self.logical_calls = 0
        self.logical_call_limit = MAX_TOOL_CALLS

    def execute(self, task_id: str, call: ToolCall) -> ToolResult:
        if self.context.state_store is not None:
            self.logical_calls = (
                len(
                    {
                        result.call_id
                        for result in self.context.state_store.list_tool_results(task_id)
                    }
                )
                + 1
            )
        else:
            self.logical_calls += 1
        if self.logical_calls > self.logical_call_limit:
            return self._finish(
                task_id,
                call,
                ToolResult(
                    call_id=call.id,
                    tool_name=call.name,
                    success=False,
                    error_kind=ErrorKind.BUDGET_EXCEEDED,
                    output="retrieval experiment logical tool limit reached",
                ),
                perf_counter(),
            )
        return super().execute(task_id, call)

    def _finish(
        self, task_id: str, call: ToolCall, result: ToolResult, started: float
    ) -> ToolResult:
        if self.context.layered_context:
            # Runtime stores the redacted original before bounding the unsent tool group.
            return super()._finish(task_id, call, result, started)
        output, truncated = (
            _limit_search_hits(result.output)
            if call.name == "search_code" and result.success
            else _limit_output(result.output)
        )
        if truncated:
            result = result.model_copy(update={"output": output})
            self.context.diagnostics["retrieval_output_truncated"] = True
        return super()._finish(task_id, call, result, started)


def build_gateway(
    context: ToolContext,
    trace: EventLogger | None,
    arm: str,
    cache_directory: Path,
    corpus_sha256: str,
) -> ExperimentToolGateway:
    if arm not in {"A", "B", "C", "B0", "B1"}:
        raise ValueError(f"unknown retrieval arm: {arm}")
    tools = [
        ListFilesTool(),
        SearchTextTool(),
        ReadFileTool(),
        RewriteTodoListTool(),
        UpdateTodoStatusTool(),
        WriteTaskNoteTool(),
        ReadHistoryTool(),
    ]
    if arm in {"B", "C"}:
        search = ExperimentSearchCodeTool(cache_directory, corpus_sha256)
        tools.append(search)
        if arm == "C":
            tools.append(GetRepoMapTool(search, lambda ctx: successful_read_paths(trace, ctx)))
    if arm in {"B0", "B1"}:
        tools.append(
            SharedExperimentSearchCodeTool(
                cache_directory, corpus_sha256, "evidence_v1" if arm == "B1" else "legacy_v1"
            )
        )
    return ExperimentToolGateway(context, tools, trace)


EXPLORATION_INSTRUCTIONS = """Read-only evidence exploration. Locate the files and functions
needed to answer the task, cite specific path and line ranges, explain relationships only when
supported by retrieved evidence, and state any relationship you cannot confirm. Do not edit code,
run project tests, or claim that tests passed. End with a JSON object containing findings
[{claim, evidence_refs:[{path,start_line,end_line,symbol}]}], uncertainties, and answer_status.
"""

BOUNDED_INSTRUCTIONS = """Use search_text for literal errors and read_file with bounded line
ranges for known paths. If search_code is registered, it can locate symbols or implementations.
Read large functions in sections. State unconfirmed relationships in uncertainties. Budget
reminders describe consumed calls, not missing answers. When asked to finalize, answer from
the evidence already available and explicitly identify gaps; do not call any more tools.
"""

CONTINUITY_INSTRUCTIONS = """A context checkpoint continues this same task. Use earlier
observations and their preserved findings; compaction alone does not invalidate them.
Re-read a targeted range only for an actual gap, contradiction or changed source. Follow a
truncated read's next line/offset instead of restarting the file. Keep the TODO list current
and focus on missing relationships in the question, then finish once those are supported.
"""


RELATION_INSTRUCTIONS = """For questions about execution order or data flow, locate the
caller/orchestrator and follow its call sites or assignments before expanding helper details.
A function definition establishes its local behavior, not when another function calls it.
Support each necessary cross-function edge with an observed call site or value assignment;
keep branch conditions and concrete receiver/class ownership with that edge. If a read stops
before the connecting statement, continue at its cursor or search that symbol's call sites.
Do not infer an order from the order in which files were read or findings were listed. Prioritize
the missing connecting code over enumerating unrelated validation rules or error branches.
"""


def run_agent_trial(
    provider: ModelProvider,
    *,
    arm: str,
    corpus: Path,
    cache_directory: Path,
    corpus_sha256: str,
    state_directory: Path,
    task_id: str,
    prompt: str,
    binding: ProviderBinding | None = None,
    budget: TaskBudget | None = None,
    exploration_policy: Literal["legacy_v1", "bounded_v1"] = "legacy_v1",
    exploration_completion_policy: Literal[
        "legacy_v1", "verify_once_v1", "verify_relations_v2", "verify_observations_v3"
    ] = "legacy_v1",
    compression_policy: Literal[
        "legacy_v1", "summary_repair_v1", "tiered_summary_v1"
    ] = "legacy_v1",
    tiered_compaction: TieredCompactionConfig | None = None,
    context_budget_policy: Literal["legacy_v1", "separated_v2"] = "legacy_v1",
    context_retention_policy: Literal["managed_v1", "uncompressed_v1"] = "managed_v1",
    tool_output_policy: Literal["legacy_v1", "bounded_evidence_v2"] = "legacy_v1",
    resume: bool = False,
    runtime_factory: Callable[..., AgentRuntime] = AgentRuntime,
) -> Task:
    """Run one isolated read-only trial through the production Runtime and Gateway."""
    corpus = corpus.resolve(strict=True)
    state_directory = state_directory.resolve()
    if state_directory.is_relative_to(corpus):
        raise ValueError("trial state must be outside the model-readable corpus")
    if resume and not (state_directory / "state.sqlite").is_file():
        raise ValueError("cannot resume a missing trial database")
    state_directory.mkdir(parents=True, exist_ok=resume)
    trace = EventLogger(state_directory / "trace.jsonl")
    store = SQLiteStore(state_directory / "state.sqlite")
    gateway = build_gateway(ToolContext(corpus), trace, arm, cache_directory, corpus_sha256)
    budget = budget or TaskBudget(
        max_steps=16,
        max_seconds=600,
        max_context_tokens=24000,
        max_input_tokens=250000,
        max_output_tokens=32000,
        max_tool_output_chars=MAX_TOOL_CHARS,
        max_cost_usd=1.50,
    )
    if exploration_policy == "bounded_v1" and budget.max_logical_tool_calls is None:
        budget = budget.model_copy(update={"max_logical_tool_calls": MAX_TOOL_CALLS})
    if (
        context_budget_policy == "legacy_v1"
        and budget.max_logical_tool_calls is not None
        and budget.max_logical_tool_calls > MAX_TOOL_CALLS
    ):
        raise ValueError("retrieval trial logical call cap cannot exceed 40")
    gateway.logical_call_limit = budget.max_logical_tool_calls or MAX_TOOL_CALLS
    execution = TaskExecutionConfig(
        context_budget_policy=context_budget_policy,
        context_retention_policy=context_retention_policy,
        exploration_policy=exploration_policy,
        exploration_completion_policy=exploration_completion_policy,
        tool_output_policy=tool_output_policy,
        compression_policy=compression_policy,
        tiered_compaction=tiered_compaction,
        retrieval_profile="evidence_v1" if arm == "B1" else "legacy_v1",
        prompt_cache_layout=PromptCacheLayout.APPEND_ONLY,
        append_only_optimization="layered_v1",
        context_features=ContextFeaturesV1(
            message_timestamps=True,
            tool_call_counter=True,
            todo_reminders=True,
            detailed_errors=True,
            execution_environment=True,
        ),
        tool_contract_version="recovery_v1",
        sandbox_backend="local",
        allowed_permissions=["read"],
        provider=binding,
    )
    task = Task(
        id=task_id,
        goal=f"{EXPLORATION_INSTRUCTIONS}\n"
        f"{BOUNDED_INSTRUCTIONS if exploration_policy == 'bounded_v1' else ''}"
        f"{CONTINUITY_INSTRUCTIONS if exploration_completion_policy != 'legacy_v1' else ''}"
        f"{RELATION_INSTRUCTIONS if exploration_completion_policy in
           {'verify_relations_v2', 'verify_observations_v3'} else ''}"
        f"\nTask: {prompt}",
        repository=str(corpus),
        budget=budget,
        execution=execution,
    )
    trial_provider: ModelProvider | StopOnUnknownUsageProvider = provider
    if binding is not None:
        if not callable(getattr(provider, "complete_request", None)):
            raise ValueError("a bound retrieval trial requires a ProviderGateway")
        trial_provider = StopOnUnknownUsageProvider(cast(ProviderGateway, provider), binding)
    runtime = runtime_factory(trial_provider, gateway, trace, store)
    if resume:
        saved = store.get_task(task_id)
        if (saved.goal, saved.repository, saved.budget, saved.execution) != (
            task.goal,
            task.repository,
            task.budget,
            task.execution,
        ):
            raise ValueError("retrieval resume task configuration changed")
        result = (
            runtime.resume(saved, store.get_checkpoint(task_id))
            if saved.status.value == "running"
            else saved
        )
    else:
        result = runtime.run(task)
    (state_directory / "result.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return result
