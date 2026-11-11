"""Tiered revision: capture and diagnose through the production Runtime, never a second loop."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path
from time import monotonic

from benchmarks import compaction_fidelity_review as fidelity
from benchmarks.compaction_statistics import write_experiment_statistics
from benchmarks.post_stability_common import (
    REVISION,
    TIERED_ADMISSION_REVISION,
    TIERED_REVISION,
    TIERED_REVISIONS,
    TIERED_SELECTION_REVISION,
    TIERED_WINDOW_REVISION,
    account,
    digest,
    inventory,
    output_root,
    read,
    ref,
    sha,
    verified_ref,
)
from patchloop.compaction_config import tiered_experiment_profile
from patchloop.context import tiered
from patchloop.context.builder import ContextBuilder
from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.history import HistoryEntry
from patchloop.context.models import ContextPublicationSnapshot, ExecutionStateV1
from patchloop.context.presentation import semantic_hash
from patchloop.context.runtime_contracts import ContextPreparationState, ContextRuntimeSnapshot
from patchloop.context.service import ContextService
from patchloop.domain import Task, TaskExecutionConfig, TaskRuntimeCondition
from patchloop.evaluation.swebench import write_json
from patchloop.events import EventLogger
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.persistence import SQLiteStore
from patchloop.prompt_cache import PromptCacheCoordinator, compute_prefix_budget
from patchloop.providers.base import ModelMessage, ToolSpec
from patchloop.providers.contracts import ProviderBinding
from patchloop.runtime import AgentRuntime
from patchloop.tools import ToolContext, ToolGateway


class Captured(BaseException):
    pass


class RecordingProvider:
    def __init__(self, binding):
        self.binding = binding

    def complete_request(self, *args, **kwargs):
        raise AssertionError("offline preparation cannot send")


class DiagnosticContextService(ContextService):
    def __init__(self, *args, source, **kwargs):
        super().__init__(*args, **kwargs)
        self.source = source

    def _tiered_source_history(self, task):
        if task.execution.tiered_compaction.prompt_version in {
            "fragment_compaction_v1",
            "tiered_compaction_evidence_v1",
            "tiered_compaction_evidence_v2",
        }:
            return [
                e
                for e in self._history.list_task_history(task.id)
                if e.source_key.startswith("diagnostic-source:")
            ]
        return [HistoryEntry.model_validate(e) for e in self.source["history"]]

    def _tiered_history_task_id(self, task):
        if task.execution.tiered_compaction.prompt_version in {
            "fragment_compaction_v1",
            "tiered_compaction_evidence_v1",
            "tiered_compaction_evidence_v2",
        }:
            return task.id
        return self.source["task"]["id"]

    def _tiered_current_snapshot(self, task, environment):
        return semantic_hash(
            {
                "state": ExecutionStateV1.model_validate(self.source["state"]).model_dump(
                    mode="json"
                ),
                "notes": [
                    TaskNoteContentV1.model_validate(n).model_dump(mode="json")
                    for n in self.source["notes"]
                ],
                "environment": environment,
            }
        )


class DiagnosticRuntime(AgentRuntime):
    """Run the same compaction once with frozen source projections, without an Agent step.

    The frozen state/notes are independent diagnostic data, not mutations to live task state.
    An accepted candidate commits a diagnostic epoch; this does not prove Agent continuation.
    """

    def __init__(self, *args, source, capture=False, **kwargs):
        self.source = source
        self.capture = capture
        super().__init__(*args, **kwargs)
        new_calls = self._assembly.new_model_calls
        self._assembly.new_model_calls = lambda *a, **kw: self._capture_calls(new_calls(*a, **kw))
        self._assembly.new_context_service = self._diagnostic_context

    def _diagnostic_context(self):
        self._assembly.context_service = DiagnosticContextService(
            binding=self.provider_binding,
            provider_name=self._assembly.provider_name,
            history=self.state_store,
            notes=self.state_store,
            clock=monotonic,
            source=self.source,
        )
        return self._assembly.context_service

    def _capture_calls(self, calls):
        original = calls.execute

        def execute(policy, request, admission_policy, *, emit):
            if self.capture:
                raise Captured()
            return original(policy, request, admission_policy, emit=emit)

        calls.execute = execute
        return calls

    def _drive(self, ready):
        if isinstance(ready, Task):
            return ready
        task, state = ready.task, ready.checkpoint
        if state.last_tiered_compaction is not None or state.last_context_reduction is not None:
            return task
        if task.execution.tiered_compaction.prompt_version in {
            "fragment_compaction_v1",
            "tiered_compaction_evidence_v1",
            "tiered_compaction_evidence_v2",
        }:
            install_diagnostic_evidence(self.state_store, task, self.source)
        messages = [ModelMessage.model_validate(m) for m in self.source["messages"]]
        tools = [ToolSpec.model_validate(t) for t in self.source["tools"]]
        cache = PromptCacheCoordinator.bootstrap(
            messages,
            tools,
            layout=task.execution.prompt_cache_layout,
            epoch_id=self.source["epoch_id"],
            prefix_message_count=self.source["root_count"],
            optimization_version="layered_v1",
        )
        publication = (
            ContextPublicationSnapshot.model_validate(self.source["publication"])
            if self.source.get("publication")
            else None
        )
        state = state.model_copy(
            update={
                "messages": messages,
                "tool_specifications": tools,
                **cache.checkpoint_fields(),
                "context_config_hash": self._assembly.lifecycle.context_identity(task, tools),
                "context_publication_state": publication,
            }
        )
        self._assembly.context_service.restore(
            self._assembly.bridge.turn_input(task),
            ContextRuntimeSnapshot.from_checkpoint_fields(state.model_dump()),
            tools,
        )
        self._assembly.writer.save_checkpoint(state)
        self._assembly.bind_context_preparation(task, state)
        budget = compute_prefix_budget(
            task.budget,
            self.provider_binding,
            tools,
            max_output_tokens=self._assembly.model_calls.ordinary_output_limit(self._assembly.model_call_policy(task)),
            tiered_compaction=task.execution.tiered_compaction,
        )
        builder = ContextBuilder(
            window_budget=budget.window_budget,
            ordinary_limit=budget.ordinary_limit,
            summary_cap=budget.summary_limit,
            provider_binding=self.provider_binding,
            max_output_tokens=self._assembly.model_calls.ordinary_output_limit(self._assembly.model_call_policy(task)),
        )
        try:
            self._assembly.context_service._compact_tiered_window(
                self._assembly.bridge.turn_input(task),
                ContextPreparationState.from_checkpoint_fields(state.model_dump()),
                messages,
                tools,
                ContextEngine(
                    max_tokens=task.budget.max_context_tokens,
                    max_tool_output_chars=task.budget.max_tool_output_chars,
                    recent_steps=task.budget.context_recent_steps,
                ),
                budget,
                builder,
                ExecutionStateV1.model_validate(self.source["state"]),
                [TaskNoteContentV1.model_validate(n) for n in self.source["notes"]],
                self.source["environment"],
                hard=True,
            )
        except ContextBudgetError as exc:
            task.report = self._assembly.lifecycle.build_report(str(exc))
            task.transition_runtime(TaskRuntimeCondition.PAUSING)
            task.transition_runtime(TaskRuntimeCondition.PAUSED)
            self._assembly.writer.persist_task(task)
        return task


def diagnostic_task(source, binding, config, identity, repository):
    task = Task.model_validate(source["task"])
    execution = TaskExecutionConfig.model_validate(
        {
            **task.execution.model_dump(mode="json"),
            "provider": binding.model_dump(mode="json"),
            "compression_policy": "tiered_summary_v1",
            "tiered_compaction": config.model_dump(mode="json"),
            **(
                {"exploration_policy": "bounded_v1", "tool_output_policy": "bounded_evidence_v2"}
                if config.prompt_version == "fragment_compaction_v1"
                else {}
            ),
            **(
                {"context_budget_policy": "separated_v2"}
                if config.generation_policy == "inherit_client_v1"
                else {}
            ),
            "sandbox_backend": "local",
            "sandbox_workspace_limit_mb": None,
        }
    )
    return Task(
        id=identity,
        goal=task.goal,
        repository=str(repository),
        budget=task.budget,
        execution=execution,
        plan=task.plan,
        created_at=task.created_at,
    )


def capture_source(source, binding, config, identity, repository):
    captured = _capture_source(source, binding, config, identity, repository)
    if config.prompt_version != "fragment_compaction_v1":
        return captured
    from patchloop.context.reduction import ReductionPlan, reduction_probe_report

    state = captured.get("intent", {}).get("tiered_state", {})
    plan = state.get("reduction_plan")
    report = (
        reduction_probe_report(ReductionPlan.model_validate(plan))
        if plan
        else {
            "reduction_probe_gate": "not_applicable",
            "probe_reasons": ["no_reduction_plan"],
        }
    )
    return {**captured, "capacity_gate": "passed" if captured["passed"] else "failed", **report}


def _capture_source(source, binding, config, identity, repository):
    """Freeze the production Q0 and its intent without constructing a transport."""
    with tempfile.TemporaryDirectory(prefix="tiered-preflight-") as tmp:
        store = SQLiteStore(Path(tmp) / "state.sqlite")
        runtime = DiagnosticRuntime(
            RecordingProvider(binding),
            diagnostic_gateway(repository, config),
            state_store=store,
            source=source,
            capture=True,
        )
        task = diagnostic_task(source, binding, config, identity, repository)
        with suppress(Captured):
            runtime.run(task)
        checkpoint = store.get_checkpoint(task.id)
        task = store.get_task(task.id)
        intent = checkpoint.pending_context_compaction or checkpoint.last_context_reduction
        if intent is None or intent.tiered_state is None:
            if config.prompt_version == "fragment_compaction_v1" and task.report is not None:
                return {
                    "passed": False,
                    "reason_code": "compaction_layout_unfit"
                    if "compaction_layout_unfit" in task.report.summary
                    else "preflight_not_frozen",
                    "detail": task.report.summary,
                    "capacity": {"available_tiers": []},
                    "paid_calls": 0,
                }
            raise ValueError("Runtime did not freeze a tiered intent")
        value = intent.tiered_state
        if value.publication_kind == "history_reduction":
            return {
                "passed": True,
                "paid_calls": 0,
                "intent": intent.model_dump(mode="json"),
                "branch": "history_reduction",
                "capacity": value.capacity,
                "estimator_version": "request_projection_v3",
            }
        if value.phase == "terminal":
            return {
                "passed": False,
                "reason_code": value.terminal_reason,
                "detail": value.last_failure,
                "capacity": value.capacity,
                "paid_calls": 0,
            }
        request = value.requests[0].request
        tiered.verify_prefix(value, binding)
        output_total = (
            binding.generation.max_output_tokens * (3 if config.generation_mode == "direct" else 4)
            if config.generation_policy == "inherit_client_v1"
            else config.selection_max_output_tokens + sum(config.summary_output_token_limits)
        )
        reserve = (
            runtime._assembly.model_calls.final_output_reserve(
                runtime._assembly.model_call_policy(task)
            )
            if task.execution.exploration_policy == "bounded_v1"
            and config.generation_policy != "inherit_client_v1"
            else 0
        )
        if output_total + reserve > task.budget.max_output_tokens:
            raise ValueError("task output budget cannot cover the frozen four-request sequence")
        return {
            "passed": True,
            "paid_calls": 0,
            "intent": intent.model_dump(mode="json"),
            "selection_request": request.model_dump(mode="json"),
            "encoded_selection_sha256": digest(tiered.encoded_prefix(request, binding)),
            "available_tiers": value.available_tiers,
            "capacity": value.capacity,
            "context_tokens": task.budget.max_context_tokens,
            "single_window_tokens": task.budget.single_window_tokens,
            "estimator_version": (
                "request_projection_v3"
                if config.prompt_version == "fragment_compaction_v1"
                else "request_projection_v2"
            ),
            "maximum_compaction_output_tokens": output_total,
            "final_output_reserve": reserve,
        }


def historical_source(
    database, *, task_id=None, full_request=None, state=None, notes=None, environment=None
):
    """Read old DBs exclusively in SQLite read-only mode; never migrate paid evidence."""
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT task_id,payload_json FROM checkpoints").fetchall()
        row = next(r for r in rows if task_id is None or r["task_id"] == task_id)
        checkpoint = json.loads(row["payload_json"])
        task_row = db.execute(
            "SELECT payload_json FROM tasks WHERE id=?", (row["task_id"],)
        ).fetchone()
        task = json.loads(task_row[0])
        history = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM task_history WHERE task_id=? ORDER BY sequence", (row["task_id"],)
            )
        ]
        if notes is None:
            notes = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT n.payload_json FROM task_note_revisions n JOIN "
                    "(SELECT note_id,MAX(revision) revision FROM task_note_revisions "
                    "WHERE task_id=? GROUP BY note_id) l "
                    "ON n.note_id=l.note_id AND n.revision=l.revision "
                    "WHERE n.task_id=? ORDER BY n.note_id",
                    (row["task_id"], row["task_id"]),
                )
            ]
    if state is None:
        from patchloop.context.presentation import project_execution_state
        from patchloop.domain import ToolResult

        state = project_execution_state(
            Task.model_validate(task),
            tool_results=[ToolResult.model_validate(r) for r in checkpoint.get("tool_history", [])],
            requires_replan=checkpoint.get("requires_replan", False),
        ).model_dump(mode="json")
    messages = full_request["messages"][:-1] if full_request else checkpoint["messages"]
    tools = full_request["tools"] if full_request else checkpoint["tool_specifications"]
    prefix = checkpoint["append_only_state"]
    return {
        "task": task,
        "messages": messages,
        "tools": tools,
        "history": history,
        "state": state,
        "notes": notes,
        "environment": environment,
        "root_count": prefix["root_prefix_message_count"],
        "epoch_id": checkpoint["cache_epoch_state"]["epoch_id"],
        "publication": checkpoint.get("context_publication_state"),
        "evidence_origin": "historical_source_only; candidate responses must be newly received",
    }


def diagnostic_gateway(repository, config):
    from patchloop.tools.history import ReadHistoryTool

    return ToolGateway(
        ToolContext(repository),
        [ReadHistoryTool()]
        if config.prompt_version
        in {
            "tiered_compaction_evidence_v1",
            "tiered_compaction_evidence_v2",
            "fragment_compaction_v1",
        }
        else [],
    )


def install_diagnostic_evidence(store, task, source):
    """Copy a frozen capture into the private diagnostic task, retaining opaque refs.

    The historical database is never opened for writing. No source is fetched or expanded;
    this only makes the diagnostic's selected refs readable in its own task scope.
    """
    from patchloop.memory.models import (
        MemoryKind,
        MemoryRecord,
        MemoryScope,
        MemorySource,
        MemorySourceKind,
    )
    from patchloop.persistence import connect_write

    with connect_write(store.path) as connection:
        offset = connection.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM task_history WHERE task_id=?",
            (task.id,),
        ).fetchone()[0]
        for entry_data in source["history"]:
            entry = HistoryEntry.model_validate(entry_data)
            if entry.task_id != source["task"]["id"]:
                raise ValueError("frozen diagnostic history contains a different task")
            key = "diagnostic-source:" + entry.source_key
            existing = connection.execute(
                "SELECT content_sha256,content FROM task_history WHERE task_id=? AND history_id=?",
                (task.id, entry.history_id),
            ).fetchone()
            if existing:
                if tuple(existing) != (entry.content_sha256, entry.content):
                    raise ValueError("diagnostic source changed after import")
                continue
            connection.execute(
                "INSERT INTO task_history (task_id,history_id,sequence,source_key,kind,created_at,"
                "content_sha256,content,readable,capture_incomplete,missing_bytes,"
                "request_id,call_id,event_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task.id,
                    entry.history_id,
                    offset + entry.sequence,
                    key,
                    entry.kind,
                    entry.created_at.isoformat(),
                    entry.content_sha256,
                    entry.content,
                    entry.readable,
                    entry.capture_incomplete,
                    entry.missing_bytes,
                    entry.request_id,
                    entry.call_id,
                    entry.event_id,
                ),
            )
        for data in source["notes"]:
            note = TaskNoteContentV1.model_validate(data)
            existing = connection.execute(
                "SELECT payload_json FROM task_note_revisions "
                "WHERE task_id=? AND note_id=? AND revision=?",
                (task.id, note.note_id, note.revision),
            ).fetchone()
            if existing:
                if TaskNoteContentV1.model_validate_json(existing[0]) != note:
                    raise ValueError("diagnostic note changed after import")
                continue
            origin = MemorySource(
                id="diagnostic-source-" + digest({"task": task.id, "ref": note.ref}),
                task_id=task.id,
                kind=MemorySourceKind.EVENT,
                evidence_hash=digest(note.model_dump(mode="json")),
                event_id="frozen-note-import",
            )
            record = MemoryRecord(
                id="diagnostic-" + digest({"task": task.id, "ref": note.ref}),
                task_id=task.id,
                kind=MemoryKind.TASK_NOTE,
                scope=MemoryScope.TASK,
                scope_id=task.id,
                content=note.model_dump(mode="json"),
                retrieval_text=note.text,
                source_ids=[origin.id],
            )
            store.memory.save_batch_in_transaction(connection, sources=[origin], records=[record])
            connection.execute(
                "INSERT INTO task_note_revisions "
                "(task_id,note_id,revision,record_id,payload_json,archived) "
                "VALUES (?,?,?,?,?,?)",
                (
                    task.id,
                    note.note_id,
                    note.revision,
                    record.id,
                    note.model_dump_json(),
                    note.archived,
                ),
            )


def framework_configurations(*, include_practical=False):
    """The fixed 12 policy combinations and two unreduced controls."""
    base = tiered_experiment_profile("fragment-framework-v1")
    configurations = {}
    for policy in ("head_tail_v1", "structured_v1", "none"):
        gates = (
            ("always_summarize",)
            if policy == "none"
            else ("below_trigger", "below_recovery", "always_summarize")
        )
        for gate in gates:
            for mode in ("direct", "select_then_generate"):
                key = f"{policy}-{gate}-{mode}"
                configurations[key] = type(base).model_validate(
                    {
                        **base.model_dump(mode="json"),
                        "history_reduction": policy,
                        "after_reduction": gate,
                        "generation_mode": mode,
                    }
                )
    if include_practical:
        configurations["structured_v1-below_recovery-practical_direct"] = tiered_experiment_profile(
            "fragment-framework-practical-v2"
        )
        configurations["structured_v1-below_recovery-practical_answer_only"] = (
            tiered_experiment_profile("fragment-framework-practical-v3")
        )
        configurations["structured_v1-below_recovery-practical_review"] = tiered_experiment_profile(
            "fragment-framework-practical-v4"
        )
        configurations["structured_v1-below_recovery-practical_reads"] = tiered_experiment_profile(
            "fragment-framework-practical-v5"
        )
        configurations["structured_v1-below_recovery-practical_lookup"] = tiered_experiment_profile(
            "fragment-framework-practical-v6"
        )
        configurations["structured_v1-below_recovery-practical_relations"] = (
            tiered_experiment_profile("fragment-framework-practical-v6")
        )
        configurations["structured_v1-below_recovery-practical_paths"] = tiered_experiment_profile(
            "fragment-framework-practical-v7"
        )
        configurations["structured_v1-below_recovery-practical_observations"] = (
            tiered_experiment_profile("fragment-framework-practical-v7")
        )
        configurations["structured_v1-below_recovery-practical_uncompressed"] = (
            tiered_experiment_profile("fragment-framework-practical-v7")
        )
    return configurations


def framework_retention_policy(configuration):
    return (
        "uncompressed_v1"
        if configuration == "structured_v1-below_recovery-practical_uncompressed"
        else "managed_v1"
    )


def framework_completion_policy(configuration):
    if configuration in {
        "structured_v1-below_recovery-practical_observations",
        "structured_v1-below_recovery-practical_uncompressed",
    }:
        return "verify_observations_v3"
    if configuration in {
        "structured_v1-below_recovery-practical_relations",
        "structured_v1-below_recovery-practical_paths",
    }:
        return "verify_relations_v2"
    return (
        "verify_once_v1"
        if configuration
        in {
            "structured_v1-below_recovery-practical_review",
            "structured_v1-below_recovery-practical_reads",
            "structured_v1-below_recovery-practical_lookup",
        }
        else "legacy_v1"
    )


def prepare_framework(source, binding, repository, *, configuration=None):
    """Offline lock material from the production Runtime; no transport or credentials."""
    from patchloop.context.fragments import SEGMENTER_VERSION
    from patchloop.context.reduction import FRAMEWORK_PREFLIGHT_VERSION, REDUCTION_VERSION
    from patchloop.providers.context_budget import window_budget
    from patchloop.tools import (
        ListFilesTool,
        ReadFileTool,
        ReadHistoryTool,
        RunCommandTool,
        RunTestsTool,
        SearchTextTool,
    )

    entry_context = ToolContext(repository)
    entry_context.tool_contract_version = "recovery_v1"
    entry_context.tool_output_policy = "bounded_evidence_v2"
    entry_context.exploration_policy = "bounded_v1"
    entry_schemas = [
        tool.specification(context=entry_context).model_dump(mode="json")
        for tool in (
            ReadFileTool(),
            SearchTextTool(),
            ListFilesTool(),
            RunCommandTool(),
            RunTestsTool(),
            ReadHistoryTool(),
        )
    ]

    configurations = framework_configurations(include_practical=configuration is not None)
    if configuration is not None:
        configurations = {configuration: configurations[configuration]}
    rows = []
    for key, config in configurations.items():
        if framework_retention_policy(key) == "uncompressed_v1":
            from patchloop.providers.base import ProviderRequest
            from patchloop.providers.context_budget import admit_context

            budget = window_budget(source["task"]["budget"]["max_context_tokens"], binding, config)
            probe = ProviderRequest(
                request_id="uncompressed-source-probe",
                task_id="uncompressed-source-probe",
                step_index=0,
                purpose="agent_step",
                input_estimator_version="request_projection_v3",
                messages=tuple(ModelMessage.model_validate(m) for m in source["messages"]),
                tools=tuple(ToolSpec.model_validate(t) for t in source["tools"]),
                max_output_tokens=budget.G,
            )
            captured = {
                "passed": True,
                "paid_calls": 0,
                "branch": "uncompressed_control",
                "capacity_gate": "not_applicable",
                "reduction_probe_gate": "not_applicable",
                "capacity_basis": "initial task and every request checked by Runtime",
                "effective_input_limit": budget.M - budget.G - budget.S,
                "historical_source_admission": admit_context(
                    probe,
                    binding,
                    request_input_limit=budget.M - budget.G - budget.S,
                    safety_units=budget.S,
                ).model_dump(mode="json"),
                "omitted_fragment_count": 0,
            }
        else:
            captured = capture_source(
                source, binding, config, "framework-" + digest(key)[:24], repository
            )
        rows.append(
            {
                "configuration": key,
                **(
                    {"context_retention_policy": "uncompressed_v1"}
                    if framework_retention_policy(key) == "uncompressed_v1"
                    else {}
                ),
                **(
                    {"exploration_completion_policy": framework_completion_policy(key)}
                    if framework_completion_policy(key) != "legacy_v1"
                    else {}
                ),
                "policy": config.model_dump(mode="json"),
                "policy_sha256": digest(config.model_dump(mode="json")),
                "window_budget": window_budget(
                    source["task"]["budget"]["max_context_tokens"], binding, config
                ).model_dump(mode="json"),
                "capture": captured,
                "capture_sha256": digest(captured),
            }
        )
    material = {
        "schema_version": FRAMEWORK_PREFLIGHT_VERSION,
        "prompt_version": "fragment_compaction_v1",
        "segmenter_version": SEGMENTER_VERSION,
        "reduction_version": REDUCTION_VERSION,
        "estimator_version": "request_projection_v3",
        "binding": binding.model_dump(mode="json"),
        "binding_sha256": digest(binding.model_dump(mode="json")),
        "binding_contract": {
            "protocol": binding.protocol.value,
            "dialect": binding.dialect.value,
            "reasoning_transport": binding.capabilities.reasoning_transport.value,
            "model": binding.model,
            "M": binding.capabilities.context_window_tokens,
            "output_capability": binding.capabilities.max_output_tokens,
            "G": binding.generation.max_output_tokens,
        },
        "source_sha256": digest(source),
        "tools": source["tools"],
        "tools_sha256": digest(source["tools"]),
        "entry_tool_schemas": entry_schemas,
        "entry_tool_schemas_sha256": digest(entry_schemas),
        "configurations": rows,
        "paid_calls": 0,
        "semantic_review": "pending",
        "real_experiment_ready": False,
    }
    return {**material, "lock_sha256": digest(material)}


def check_framework(lock, source, binding, repository):
    """Recompute a preflight without constructing a real Provider or accessing the network."""
    from patchloop.context.reduction import FRAMEWORK_PREFLIGHT_VERSION

    if lock.get("schema_version") != FRAMEWORK_PREFLIGHT_VERSION:
        raise ValueError("framework lock version is audit-only; prepare a new v2 lock")
    material = {key: value for key, value in lock.items() if key != "lock_sha256"}
    if digest(material) != lock.get("lock_sha256"):
        raise ValueError("framework preflight lock changed")
    if digest(source) != lock["source_sha256"]:
        raise ValueError("framework frozen source changed")
    if digest(binding.model_dump(mode="json")) != lock["binding_sha256"]:
        raise ValueError("framework binding changed")
    names = [row["configuration"] for row in lock["configurations"]]
    if (
        not names
        or len(set(names)) != len(names)
        or not set(names) <= framework_configurations(include_practical=True).keys()
    ):
        raise ValueError("framework lock has invalid configuration selection")
    for row in lock["configurations"]:
        fresh = prepare_framework(source, binding, repository, configuration=row["configuration"])
        common = {
            key: value
            for key, value in fresh.items()
            if key not in {"configurations", "lock_sha256"}
        }
        if (
            any(material.get(key) != value for key, value in common.items())
            or fresh["configurations"][0] != row
        ):
            raise ValueError("framework policy, schema, capacity or layout changed")
    return {
        "passed": all(row["capture"]["passed"] for row in lock["configurations"]),
        "capacity_gate": (
            "not_applicable"
            if all(
                row["capture"]["capacity_gate"] == "not_applicable"
                for row in lock["configurations"]
            )
            else "passed"
            if all(row["capture"]["capacity_gate"] == "passed" for row in lock["configurations"])
            else "mixed"
            if all(row["capture"]["passed"] for row in lock["configurations"])
            else "failed"
        ),
        "reduction_probe_gates": {
            row["configuration"]: row["capture"]["reduction_probe_gate"]
            for row in lock["configurations"]
        },
        "paid_calls": 0,
        "infeasible_configurations": [
            row["configuration"] for row in lock["configurations"] if not row["capture"]["passed"]
        ],
        "semantic_review": "pending",
    }


def export_framework_review(store, task_id, output, *, trace_path=None):
    """Export durable observations for later independent review, never model input."""
    checkpoint = store.get_checkpoint(task_id)
    intents = {
        intent.request_id: intent
        for intent in (
            checkpoint.pending_context_compaction,
            checkpoint.last_tiered_compaction,
            checkpoint.last_context_reduction,
        )
        if intent is not None
        and intent.tiered_state is not None
        and intent.tiered_state.config.prompt_version == "fragment_compaction_v1"
    }
    cycles = []
    for intent in intents.values():
        state = intent.tiered_state
        evidence = state.fragment_state
        cycles.append(
            {
                "intent_id": intent.request_id,
                "phase": state.phase,
                "publication_kind": state.publication_kind,
                "original_frozen_observations": [
                    item.model_dump(mode="json") for item in evidence.sources
                ]
                if evidence
                else [],
                "reduction": state.reduction_plan.model_dump(mode="json")
                if state.reduction_plan
                else None,
                "visible_fragment_catalog": evidence.model_dump(mode="json") if evidence else None,
                "requests_and_candidates": [
                    item.model_dump(mode="json") for item in state.requests
                ],
                "published_summary": state.accepted_summary,
                "publication_committed": intent is checkpoint.last_tiered_compaction,
                "reference_mapping": [
                    entry.model_dump(mode="json") for entry in evidence.catalog.entries
                ]
                if evidence
                else [],
            }
        )
    trace = (
        [
            json.loads(line)
            for line in Path(trace_path).read_text(encoding="utf-8").splitlines()
            if line
        ]
        if trace_path is not None
        else []
    )
    material = {
        "schema_version": "fragment-framework-review.v1",
        "task_id": task_id,
        "semantic_review": "pending",
        "semantic_validation": "not_performed",
        "cycles": cycles,
        "immutable_history": [
            entry.model_dump(mode="json") for entry in store.list_task_history(task_id)
        ],
        "continuation_trajectory": [
            step.model_dump(mode="json") for step in store.list_steps(task_id)
        ],
        "trace": [event for event in trace if event.get("task_id") == task_id],
        "task_result": store.get_task(task_id).model_dump(mode="json"),
        "scope": "Checkpoint-retained intents plus complete immutable task history and trajectory. "
        "No semantic score is inferred from structural acceptance or an unpublished candidate.",
    }
    write_json(Path(output), material)
    return material


def prepare_window_configuration(binding, *, context_tokens=32000):
    """Prepare an explicit pending configuration; never infer endpoint capability."""
    from patchloop.providers.context_budget import window_budget

    config = tiered_experiment_profile("tiers-1024-2048-4096-evidence-window-v2")
    if binding.capabilities.max_output_tokens < 65536:
        raise ValueError(
            "context_budget_configuration_invalid: endpoint capability below requested G=65536"
        )
    data = binding.model_dump(mode="json")
    data["generation"]["max_output_tokens"] = 65536
    data["fingerprint"] = ""
    target = ProviderBinding.model_validate(data)
    snapshot = window_budget(context_tokens, target, config)
    return {
        "status": "pending_endpoint_acceptance",
        "enabled": False,
        "context_budget_policy": "separated_v2",
        "binding": target.model_dump(mode="json"),
        "window_budget": snapshot.model_dump(mode="json"),
        "requested_G": 65536,
        "tiered_compaction": config.model_dump(mode="json"),
        "retention_version": "complete_tail_v1",
        "template_hash": tiered.template_hash(config),
        "estimator_hash": sha(
            Path(__file__).parents[1] / "src/patchloop/providers/context_budget.py"
        ),
        "summary_guard_version": "publication_q_plus_128_v1",
    }


def prepare(root, *, profile, revision=TIERED_REVISION):
    from patchloop.providers.config import ProfileResolver

    if profile is None:
        raise ValueError("tiered revision requires an explicit --profile")
    cfg = tiered_experiment_profile(profile)
    from benchmarks.post_stability_common import SEPARATED_WINDOW_REVISION

    if cfg.generation_policy == "inherit_client_v1" or revision == SEPARATED_WINDOW_REVISION:
        if cfg.generation_policy != "inherit_client_v1" or revision != SEPARATED_WINDOW_REVISION:
            raise ValueError("window v2 requires its own explicit revision and profile")
        if (output_root(root, revision) / "providers.toml").exists():
            from benchmarks.window_v2_experiment import prepare as prepare_window

            return prepare_window(root, profile=profile)
        binding = ProfileResolver().resolve("deepseek", config_path=root / "providers.toml")
        out = output_root(root, revision)
        try:
            report = prepare_window_configuration(binding)
        except ValueError as exc:
            write_json(
                out / "preparation-report.json",
                {"status": "blocked", "enabled": False, "requested_G": 65536, "reason": str(exc)},
            )
            raise
        write_json(out / "pending-configuration.json", report)
        write_json(out / "preparation-report.json", report)
        return report
    if revision not in TIERED_REVISIONS:
        raise ValueError("unsupported tiered revision")
    if revision in fidelity.REVISIONS and profile != fidelity.PROFILES["B"]:
        raise ValueError("fidelity revision requires explicit evidence profile")
    out = output_root(root, revision)
    if (out / "ledger-cny.json").exists():
        raise ValueError("execution has started; create a new revision for configuration changes")
    v3 = output_root(root, REVISION)
    old_lock = read(v3 / "protocol-lock.json")
    binding = ProviderBinding.model_validate(old_lock["binding"])
    if ProfileResolver().resolve("deepseek", config_path=root / "providers.toml") != binding:
        raise ValueError("current binding differs from frozen v3 binding")
    if revision in fidelity.REVISIONS:
        # Exact complete sources from the prior diagnostics, never trimmed fixtures.
        sources = [
            read(
                output_root(root, TIERED_ADMISSION_REVISION)
                / "D1"
                / f"{TIERED_ADMISSION_REVISION}-D1-{number:02}"
                / "source.json"
            )
            for number in (1, 2)
        ]
    else:
        fixture = read(v3 / "D0/fixture.json")
        db_path = verified_ref(root, fixture["source"]["database"])
        sources = [
            historical_source(
                db_path,
                full_request=fixture["full_request"],
                state=fixture["publication"]["state"],
                notes=fixture["publication"]["notes"],
                environment=fixture["publication"]["environment"],
            )
        ]
        b0 = (
            root
            / ".patchloop/retrieval-improvement-deepseek-cny-v1/E1a"
            / "ds-cny-agent-p01-B0/state.sqlite"
        )
        sources.append(historical_source(b0))
    cases = []
    schedule = fidelity.SCHEDULE if revision in fidelity.REVISIONS else [(1, None), (2, None)]
    for number, arm in schedule:
        source = sources[number - 1]
        identity = (
            f"tiered-D1-{number:02}"
            if revision == TIERED_REVISION
            else f"{revision}-D1-{number:02}"
        )
        if arm:
            identity += f"-{arm}"
        case_cfg = tiered_experiment_profile(fidelity.PROFILES[arm]) if arm else cfg
        captured = capture_source(source, binding, case_cfg, identity, root)
        source_path = out / "D1" / identity / "source.json"
        write_json(source_path, source)
        write_json(source_path.with_name("preflight.json"), captured)
        # This checklist is review material, kept outside all model inputs.
        checklist = {
            "status": "pending",
            "source_sha256": sha(source_path),
            "items": [],
            "required_categories": [
                "constraints",
                "unfinished",
                "useful_findings",
                "failures",
                "verification",
            ],
            "instruction": "Before real calls, record necessary facts with source refs; "
            "after calls review complete next context.",
        }
        write_json(source_path.with_name("facts.json"), checklist)
        cases.append(
            {
                "identity": identity,
                "source": ref(root, source_path),
                "preflight": ref(root, source_path.with_name("preflight.json")),
                "facts": ref(root, source_path.with_name("facts.json")),
                **(
                    {"arm": arm, "source_number": number, "profile": fidelity.PROFILES[arm]}
                    if arm
                    else {}
                ),
            }
        )
    diff = subprocess.run(
        ["git", "diff", "--binary"], cwd=root, capture_output=True, check=True
    ).stdout
    diff_path = out / "source.diff"
    diff_path.parent.mkdir(parents=True, exist_ok=True)
    diff_path.write_bytes(diff)
    files = inventory(root)
    write_json(out / "source-inventory.json", files)
    lock = {
        "revision": revision,
        "profile": profile,
        "config": cfg.model_dump(mode="json"),
        "template_hash": tiered.template_hash(cfg),
        "system_template": tiered.system_instruction(cfg),
        "source_sha256": files["source_sha256"],
        "binding": binding.model_dump(mode="json"),
        "serialization_protocol": "request_projection_v2/tiered_compaction_v1",
        "window_policy": "context_plus_32768_estimated_tokens_v1",
        "parent_ledger": ref(
            root,
            (
                v3
                if revision == TIERED_REVISION
                else output_root(
                    root,
                    fidelity.AGENT_REVISION
                    if revision == fidelity.AGENT_REVIEW_FIX_REVISION
                    else TIERED_ADMISSION_REVISION
                    if revision in fidelity.REVISIONS
                    else TIERED_WINDOW_REVISION
                    if revision == TIERED_ADMISSION_REVISION
                    else TIERED_SELECTION_REVISION
                    if revision == TIERED_WINDOW_REVISION
                    else TIERED_REVISION,
                )
            )
            / "ledger-cny.json",
        ),
        "cases": cases,
        "source_diff": ref(root, diff_path),
        "prices": old_lock.get("rates_per_million"),
        "price_hash": digest(old_lock.get("rates_per_million")),
        "pricing_verified_utc": None,
        "verification": {"p0_gate": False, "linux_gate": False},
        "maximum_stage_requests": 16 if revision in fidelity.REVISIONS else 8,
        "per_case_cap_cny": "2.75",
        "batch_cap_cny": "25",
    }
    if revision in fidelity.REVISIONS:
        lock.update(
            schedule=[c["identity"] for c in cases],
            control_failure_policy=fidelity.CONTROL_FAILURE_POLICY,
            allowed_control_protocol_failures=fidelity.CONTROL_PROTOCOL_FAILURES,
        )
    write_json(out / "protocol-lock.json", lock)
    auth = {
        "revision": revision,
        "stage": "D1",
        "authorization": "not_granted",
        "protocol_lock": ref(root, out / "protocol-lock.json"),
        "source_sha256": files["source_sha256"],
        "profile": profile,
        "config": lock["config"],
        "binding": lock["binding"],
        "cases": cases,
        "concurrency": 1,
        "batch_cap_cny": "25",
        "per_case_cap_cny": "2.75",
    }
    write_json(out / "D1/authorization.json", auth)
    _, remaining = account(root, lock["parent_ledger"], revision)
    report = {
        "revision": revision,
        "paid_calls": 0,
        "prepared": True,
        "preflight_passed": all(read(verified_ref(root, c["preflight"]))["passed"] for c in cases),
        "remaining_cny": str(remaining),
        "facts_review": "pending",
        "protocol_lock": ref(root, out / "protocol-lock.json"),
    }
    write_json(out / "preparation-report.json", report)
    return report


def verify(root, authorization, *, check_only):
    if authorization.get("revision") == "context-budget-window-v2":
        from benchmarks.window_v2_experiment import verify as verify_window

        return verify_window(root, authorization, check_only=check_only)
    from patchloop.evaluation.retrieval_cny import CNY_RATES
    from patchloop.providers.config import ProfileResolver

    auth = authorization
    lock = read(verified_ref(root, auth["protocol_lock"]))
    revision = auth.get("revision")
    if revision not in TIERED_REVISIONS or lock.get("revision") != revision:
        raise ValueError("unsupported tiered revision")
    if auth.get("stage") not in {"D1", "runtime-single"}:
        raise ValueError("tiered exploration supports only D1 or one runtime-single")
    if auth.get("authorization") != "approved" and not (
        check_only and auth.get("authorization") == "not_granted"
    ):
        raise ValueError("tiered calls require new explicit authorization")
    if auth.get("concurrency") != 1 or any(
        auth.get(k) != lock.get(k)
        for k in (
            "profile",
            "config",
            "binding",
            "source_sha256",
            "cases",
            "batch_cap_cny",
            "per_case_cap_cny",
        )
    ):
        raise ValueError("tiered authorization changed frozen configuration")
    if auth["source_sha256"] != inventory(root)["source_sha256"]:
        raise ValueError("tiered execution source changed")
    verified_ref(root, lock["source_diff"])
    config = tiered_experiment_profile(lock["profile"])
    if (
        config.model_dump(mode="json") != lock["config"]
        or tiered.template_hash(config) != lock["template_hash"]
    ):
        raise ValueError("tiered config or templates changed")
    binding = ProviderBinding.model_validate(lock["binding"])
    if ProfileResolver().resolve("deepseek", config_path=root / "providers.toml") != binding:
        raise ValueError("frozen tiered binding changed")
    if revision in fidelity.REVISIONS:
        fidelity.verify_schedule(lock)
    elif len(lock["cases"]) != 2 or len({c["identity"] for c in lock["cases"]}) != 2:
        raise ValueError("two explicitly frozen D1 cases required")
    for case in lock["cases"]:
        source = read(verified_ref(root, case["source"]))
        frozen = read(verified_ref(root, case["preflight"]))
        case_config = (
            tiered_experiment_profile(case["profile"]) if revision in fidelity.REVISIONS else config
        )
        current = capture_source(source, binding, case_config, case["identity"], root)
        if current != frozen:
            raise ValueError("production frozen request or admission changed")
    _, remaining = account(root, lock["parent_ledger"], revision)
    if remaining < 2.75:
        raise ValueError("continuous budget cannot reserve next case")
    if not check_only:
        if not auth.get("authorization_basis"):
            raise ValueError("explicit authorization basis is missing")
        evidence = lock.get("verification", {})
        if not evidence.get("p0_gate") or not evidence.get("linux_gate"):
            raise ValueError("offline verification evidence is not complete")
        for record in evidence.get("evidence", {}).values():
            verified_ref(root, record)
        if lock.get("prices") != CNY_RATES or not lock.get("pricing_verified_utc"):
            raise ValueError("current pricing has not been verified and frozen")
        for case in lock["cases"]:
            if revision in fidelity.REVISIONS:
                fidelity.verify_facts(root, case, reviewer_type=fidelity.review_type(lock))
                continue
            facts = read(verified_ref(root, case["facts"]))
            if (
                facts.get("status") != "ready"
                or not facts.get("items")
                or (facts.get("source_sha256") != case["source"]["sha256"])
            ):
                raise ValueError("source facts checklist required before real calls")
    return lock, binding, config, remaining


def verify_source_review(path, row):
    review = read(path)
    if review.get("status") != "passed" or review.get("result_sha256") != digest(row):
        raise ValueError("previous source semantic review missing or stale")
    requirements = (
        "constraints_preserved",
        "unfinished_preserved",
        "uncertainty_preserved",
        "no_false_test_success",
        "evidence_relationships_preserved",
    )
    if not review.get("items") or any(
        not all(item.get(k) is True for k in requirements)
        or not all(item.get(k) for k in ("reviewer", "source_refs", "notes"))
        for item in review["items"]
    ):
        raise ValueError("complete source semantic review required")
    return review


def run(root, authorization_path, *, check_only=False, provider=None):
    from decimal import Decimal

    from patchloop.evaluation.retrieval_cny import CnyTrialProvider
    from patchloop.evaluation.swebench import EvaluationBudgetLedger

    auth = read(authorization_path)
    if auth.get("revision") == "context-budget-window-v2":
        from benchmarks.window_v2_experiment import run as run_window

        return run_window(root, auth, check_only=check_only, provider=provider)
    lock, binding, cfg, remaining = verify(root, auth, check_only=check_only)
    if check_only:
        rows = [read(verified_ref(root, c["preflight"])) for c in lock["cases"]]
        return {
            "verified": True,
            "paid_calls": 0,
            "remaining_cny": str(remaining),
            "preflight_passed": all(r["passed"] for r in rows),
            "cases": [
                {
                    "identity": c["identity"],
                    "passed": r["passed"],
                    "reason_code": r.get("reason_code"),
                    "available_tiers": r.get(
                        "available_tiers", r.get("capacity", {}).get("available_tiers")
                    ),
                }
                for c, r in zip(lock["cases"], rows, strict=True)
            ],
        }
    if auth["stage"] != "D1":
        return run_runtime_single(root, auth, lock, binding, cfg, provider)
    out = output_root(root, auth["revision"])
    process_lock = out / "batch.lock"
    process_lock.open("x").close()
    try:
        verify(root, auth, check_only=False)
        ledger_path = out / "ledger-cny.json"
        if not ledger_path.exists():
            write_json(
                ledger_path,
                {
                    **read(verified_ref(root, lock["parent_ledger"])),
                    "imported_parent": lock["parent_ledger"],
                },
            )
        ledger = EvaluationBudgetLedger(ledger_path, 25, currency="CNY", allow_unknown=True)
        results_path = out / "D1/results.json"
        results = read(results_path) if results_path.exists() else []
        entries, _ = account(root, lock["parent_ledger"], auth["revision"])
        case_ids = {c["identity"] for c in lock["cases"]}
        if set(entries["entries"]) & case_ids != {r["identity"] for r in results}:
            raise ValueError("unfinished case requires zero-call receipt audit")
        failed = (
            any(
                not fidelity.diagnostic_can_continue(r, c)
                for r, c in zip(results, lock["cases"], strict=False)
            )
            if auth["revision"] in fidelity.REVISIONS
            else any(not r["passed"] or not r["usage_known"] for r in results)
        )
        if failed or len(results) == len(lock["cases"]):
            return {
                "results": results,
                "paid_calls_added": 0,
                "stage_gate": False,
                "compaction_statistics": write_experiment_statistics(root, out, results),
                "stop_reason": "terminal_failure"
                if len(results) < len(lock["cases"])
                else "semantic_review_required",
            }
        number = len(results)
        if number:
            previous = results[-1]
            review_path = out / "D1" / previous["identity"] / "review.json"
            if not review_path.exists():
                raise ValueError("previous source semantic review required before next case")
            if auth["revision"] in fidelity.REVISIONS:
                prior_case = lock["cases"][number - 1]
                fidelity.verify_review(
                    root,
                    review_path,
                    previous,
                    prior_case,
                    auth["protocol_lock"],
                    allow_failed=prior_case["arm"] == "A",
                )
            else:
                verify_source_review(review_path, previous)
        case = lock["cases"][number]
        if auth["revision"] in fidelity.REVISIONS:
            cfg = tiered_experiment_profile(case["profile"])
        preflight = read(verified_ref(root, case["preflight"]))
        if not preflight["passed"]:
            return {
                "results": results,
                "paid_calls_added": 0,
                "stage_gate": False,
                "stop_reason": preflight["reason_code"],
                "preflight_failure": preflight,
            }
        source = read(verified_ref(root, case["source"]))
        directory = out / "D1" / case["identity"]
        ledger.reserve(case["identity"], 2.75)
        if provider is None:
            from patchloop.providers.config import CredentialResolver
            from patchloop.providers.factory import ProviderFactory
            from patchloop.providers.transport import HttpxTransport

            credential = CredentialResolver().resolve(binding, env_file=root / ".env")
            provider = ProviderFactory().create(
                binding,
                HttpxTransport(binding.base_url, credential=credential, config=binding.transport),
            )
        metered = CnyTrialProvider(provider, binding, Decimal("2.75"), directory / "receipt.json")
        store = SQLiteStore(directory / "state.sqlite")
        runtime = DiagnosticRuntime(
            metered,
            diagnostic_gateway(root, cfg),
            event_logger=EventLogger(directory / "trace.jsonl"),
            state_store=store,
            source=source,
        )
        task = diagnostic_task(source, binding, cfg, case["identity"], root)
        result = runtime.run(task)
        metered.save()
        checkpoint = store.get_checkpoint(task.id)
        intent = checkpoint.pending_context_compaction or checkpoint.last_tiered_compaction
        tier_state = intent.tiered_state if intent else None
        accepted = bool(
            tier_state and tier_state.phase == "accepted" and checkpoint.last_tiered_compaction
        )
        ledger.settle(case["identity"], metered.spent, usage_known=not metered.unknown)
        if tier_state is not None:
            write_json(directory / "tiered-state.json", tier_state.model_dump(mode="json"))
        row = {
            "identity": case["identity"],
            "passed": accepted,
            "cost_cny": str(metered.spent),
            "usage_known": not metered.unknown,
            "api_requests": len(metered.requests),
            "runtime_epoch_committed": accepted,
            "agent_continued": False,
            "semantic_review": "pending" if accepted else "not_eligible",
            "reason_code": tier_state.terminal_reason if tier_state else "missing_intent",
            "tiered_state_ref": ref(root, directory / "tiered-state.json") if tier_state else None,
            "selected_tier": tier_state.selected_tier if tier_state else None,
            "available_tiers": tier_state.available_tiers if tier_state else [],
            "attempts_used": tier_state.attempts_used if tier_state else 0,
            "capacity": tier_state.capacity if tier_state else None,
            "requests": [
                {
                    "request_id": r.request.request_id,
                    "compression_part": r.request.compression_part,
                    "input_fingerprint": r.input_fingerprint,
                    "response_ref": r.response_ref,
                    "failure_receipt_refs": r.failure_receipt_refs,
                    "finish_reason": r.finish_reason,
                    "usage_trusted": r.usage_trusted,
                    "max_output_tokens": r.request.max_output_tokens,
                    **r.observation,
                }
                for r in tier_state.requests
            ]
            if tier_state
            else [],
            "task_ref": ref(root, directory / "state.sqlite"),
            "scope": "independent Runtime compression diagnostic",
        }
        if auth["revision"] in fidelity.REVISIONS:
            row.update(
                arm=case["arm"],
                protocol_passed=accepted,
                evidence_validation=(
                    tier_state.evidence_state.validation
                    if tier_state and tier_state.evidence_state
                    else "not_applicable"
                ),
                task_result="not_performed",
                artifacts=fidelity.export_artifacts(
                    root, directory, case, auth["protocol_lock"], checkpoint, tier_state
                ),
            )
        write_json(directory / "result.json", row)
        write_json(directory / "task-result.json", result.model_dump(mode="json"))
        results.append(row)
        write_json(results_path, results)
        return {
            "results": results,
            "paid_calls_added": len(metered.requests),
            "stage_gate": False,
            "compaction_statistics": write_experiment_statistics(root, out, results),
            "stop_reason": "semantic_review_required" if accepted else row["reason_code"],
        }
    finally:
        process_lock.unlink()


def run_runtime_single(root, auth, lock, binding, cfg, provider):
    """Only one explicitly authorized agent-p01/A after the frozen review gates."""
    from decimal import Decimal

    from patchloop.evaluation.manifest import repository_tree_sha256
    from patchloop.evaluation.retrieval_agent import run_agent_trial
    from patchloop.evaluation.retrieval_cny import CnyTrialProvider
    from patchloop.evaluation.swebench import EvaluationBudgetLedger
    from patchloop.providers.factory import ProviderFactory

    out = output_root(root, auth["revision"])
    results = read(out / "D1/results.json")
    diagnostic_review = None
    if auth["revision"] in fidelity.REVISIONS:
        diagnostic_review = fidelity.verify_runtime_reviews(
            root, out, results, lock, auth["protocol_lock"]
        )
    elif len(results) != 2 or any(not r["passed"] for r in results):
        raise ValueError("both D1 cases must pass before the single Runtime trial")
    if auth["revision"] not in fidelity.REVISIONS:
        for row in results:
            verify_source_review(out / "D1" / row["identity"] / "review.json", row)
    identity = (
        "tiered-runtime-agent-p01-A"
        if auth["revision"] == TIERED_REVISION
        else f"{auth['revision']}-runtime-agent-p01-A"
    )
    result_path = out / "runtime-single/result.json"
    if result_path.exists():
        return read(result_path)
    process_lock = out / "batch.lock"
    process_lock.open("x").close()
    try:
        current, _ = account(root, lock["parent_ledger"], auth["revision"])
        if identity in current["entries"]:
            raise ValueError("unfinished Runtime trial requires zero-call audit")
        corpus = root / ".patchloop/retrieval_experiment/corpora/patchloop"
        task_rows = read(root / "benchmarks/retrieval_experiment/agent_tasks.json")
        task_row = next(t for t in task_rows if t["id"] == "agent-p01")
        if auth.get("runtime_source") != {
            "task_sha256": digest(task_row),
            "corpus_sha256": repository_tree_sha256(corpus),
        }:
            raise ValueError("runtime-single must explicitly freeze old task and corpus")
        ledger = EvaluationBudgetLedger(
            out / "ledger-cny.json", 25, currency="CNY", allow_unknown=True
        )
        ledger.reserve(identity, 2.75)
        metered = CnyTrialProvider(
            provider or ProviderFactory().create(binding),
            binding,
            Decimal("2.75"),
            out / "runtime-single/receipt.json",
        )
        from patchloop.domain import TaskBudget

        budget = TaskBudget.model_validate(
            read(verified_ref(root, lock["cases"][0]["source"]))["task"]["budget"]
        )
        result = run_agent_trial(
            metered,
            arm="A",
            corpus=corpus,
            cache_directory=out / "runtime-single/index",
            corpus_sha256=auth["runtime_source"]["corpus_sha256"],
            state_directory=out / "runtime-single/state",
            task_id=identity,
            prompt=task_row["prompt"],
            binding=binding,
            budget=budget,
            exploration_policy="bounded_v1",
            compression_policy="tiered_summary_v1",
            tiered_compaction=cfg,
        )
        metered.save()
        ledger.settle(identity, metered.spent, usage_known=not metered.unknown)
        checkpoint = SQLiteStore(out / "runtime-single/state/state.sqlite").get_checkpoint(identity)
        accepted = checkpoint.last_tiered_compaction
        continued = bool(
            accepted
            and accepted.tiered_state
            and any(
                r["request_id"]
                not in {s.request.request_id for s in accepted.tiered_state.requests}
                for r in metered.requests[-1:]
            )
        )
        report = {
            "identity": identity,
            "task_status": result.status.value,
            "runtime_epoch_committed": bool(accepted),
            "agent_continued": continued,
            "compaction_gate": bool(accepted) and continued,
            "retrieval_quality": "requires separate scoring",
            "usage_known": not metered.unknown,
            "cost_cny": str(metered.spent),
            "api_requests": len(metered.requests),
            **(
                {
                    "protocol_passed": bool(accepted),
                    "semantic_review": "not_performed",
                    "evidence_validation": (
                        accepted.tiered_state.evidence_state.validation
                        if accepted and accepted.tiered_state.evidence_state
                        else "not_performed"
                    ),
                    "task_result": "requires_evidence_scoring_and_human_review",
                    "diagnostic_review": diagnostic_review,
                }
                if auth["revision"] in fidelity.REVISIONS
                else {}
            ),
        }
        if auth["revision"] in fidelity.REVISIONS:
            report["artifacts"] = fidelity.export_runtime_artifacts(
                root,
                out / "runtime-single",
                auth["protocol_lock"],
                checkpoint,
                result,
            )
        report["compaction_statistics"] = write_experiment_statistics(root, out, results)
        write_json(result_path, report)
        return report
    finally:
        process_lock.unlink()
