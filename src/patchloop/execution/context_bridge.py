"""Adapt execution facts to ContextService without owning context algorithms.

facts/present_tool read gateway projections and registered observations.
bind_preparation connects the existing generator to committed input consumption
and Writer. accept_committed updates the context merge base/messages only after
the Writer succeeds. Context/budget, lease, archive and store failures propagate.
The commit adapter is scoped to one run/resume; no separate checkpoint cache is
introduced. Publication transactions remain with Store and ContextService.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from patchloop.context import (
    ContextEngine,
    ContextWindow,
)
from patchloop.context.history import HistoryEntry, HistoryKind
from patchloop.context.observation import verification_observation
from patchloop.context.presentation import (
    ToolDiagnosticV1,
)
from patchloop.context.runtime_contracts import (
    ContextAuthoritySnapshot,
    ContextExecutionFacts,
    ContextFactsPort,
    ContextPreparationState,
    ContextRuntimeSnapshot,
    ContextTurnInput,
    ToolPresentationInput,
)
from patchloop.context.service import ContextService
from patchloop.domain import (
    PromptCacheLayout,
    Task,
    ToolCall,
    ToolResult,
)
from patchloop.execution.checkpointing import ExecutionStateWriter
from patchloop.execution.context_commit import ContextCommitAdapter
from patchloop.execution.context_memory import ContextMemoryAdapter
from patchloop.execution.environment import WorkspaceObserver
from patchloop.execution.memory_runtime import MemoryRuntimeSnapshot
from patchloop.execution.model_call_contracts import ModelCallPolicy
from patchloop.execution.model_calls import ModelCallService
from patchloop.execution.reporting import (
    VerificationStore,
    collect_verification,
)
from patchloop.execution.run_policies import ExplorationEvidence, PolicyFacts, model_budget_decision
from patchloop.execution.runtime_contracts import ExecutionFacts, ExecutionLease
from patchloop.execution.runtime_events import RuntimeEvents
from patchloop.execution.session_inputs import SessionInputService
from patchloop.execution.tool_recovery import ToolRecoveryStateV1
from patchloop.memory.notes import file_hash
from patchloop.persistence import RuntimeCheckpoint
from patchloop.providers.base import (
    ModelMessage,
    ToolSpec,
)
from patchloop.tools.gateway import ToolGateway
from patchloop.verification import WRITE_TOOLS, verification_summary, workspace_observation


class ContextBridgeStore(VerificationStore, Protocol):
    def list_committed_tool_calls(self, task_id: str) -> list[tuple[ToolCall, ToolResult]]: ...
    def list_task_history(
        self, task_id: str, *, kind: HistoryKind | None = None
    ) -> list[HistoryEntry]: ...

    def get_checkpoint(self, task_id: str) -> RuntimeCheckpoint: ...

    def get_tool_call_sequence(self, task_id: str, call_id: str) -> tuple[int, datetime]: ...

    def get_tool_diagnostic(
        self,
        task_id: str,
        call_id: str,
    ) -> tuple[ToolDiagnosticV1 | None, str]: ...

    def get_registered_tool_call(self, task_id: str, call_id: str) -> ToolCall: ...


class ExecutionContextBridge:
    def __init__(
        self,
        service: ContextService,
        gateway: ToolGateway,
        store: ContextBridgeStore | None,
        *,
        engine: ContextEngine | None,
        events: RuntimeEvents,
    ) -> None:
        self.service = service
        self.gateway = gateway
        self.state_store = store
        self.engine = engine
        self._emit = events
        self.commit: ContextCommitAdapter | None = None
        self.environment = WorkspaceObserver()

    def reset(self, service: ContextService) -> None:
        self.service = service
        self.commit = None
        self.environment = WorkspaceObserver()

    def accept_committed(self, checkpoint: RuntimeCheckpoint) -> None:
        if self.commit is not None:
            self.commit.accept_committed(checkpoint)
        self.service.accept_messages(checkpoint.messages)

    def execution_facts(self) -> ExecutionFacts:
        return ExecutionFacts(
            plan=None
            if self.gateway.context.plan is None
            else self.gateway.context.plan.model_copy(deep=True),
            requires_replan=self.gateway.context.legacy_limits_enforced
            and self.gateway.context.requires_replan,
            replan_count=self.gateway.context.replan_count,
            change_snapshot=dict(self.gateway.context.changes.snapshot()),
            tool_history=[r.model_copy(deep=True) for r in self.gateway.history],
        )

    def bind_preparation(
        self,
        task: Task,
        state: RuntimeCheckpoint,
        *,
        calls: ModelCallService,
        policy: ModelCallPolicy,
        inputs: SessionInputService,
        writer: ExecutionStateWriter,
        memory: ContextMemoryAdapter,
        memory_snapshot: Callable[[], MemoryRuntimeSnapshot],
        recovery_snapshot: Callable[[], ToolRecoveryStateV1],
        exploration: Callable[[], dict[str, object]],
        lease: ExecutionLease,
    ) -> ContextCommitAdapter:
        def load() -> RuntimeCheckpoint:
            if self.state_store is None:
                return adapter.checkpoint
            return self.state_store.get_checkpoint(task.id)

        def refresh(current: RuntimeCheckpoint) -> RuntimeCheckpoint:
            if not self.service.initialized:
                raise RuntimeError("prompt-cache coordinator was not initialized")
            # Exact execution-observation whitelist: context intent, request IDs,
            # input watermark and pending effects remain the adapter's authority.
            return current.model_copy(
                update=writer.execution_fields(
                    task,
                    self.execution_facts(),
                    memory_snapshot(),
                    recovery_snapshot(),
                    exploration(),
                    writer.current_event_sequence(task),
                )
            )

        def check_budget() -> str | None:
            decision = model_budget_decision(PolicyFacts.from_task(task), calls.snapshot())
            if decision.event is not None:
                self._emit("budget.exceeded", task, decision.event)
            return decision.error

        adapter = ContextCommitAdapter(
            state,
            save=writer.save_checkpoint,
            load=load,
            accounting=calls.snapshot,
            has_new_input=lambda sequence: bool(inputs.pending(task, sequence)),
            refresh_execution=refresh,
        )
        self.commit = adapter
        self.service.bind_preparation(
            calls=calls,
            policy=policy,
            commits=adapter,
            facts=ContextFactsPort(
                execution=self.facts,
                verification=lambda: self.verification_facts()["observations"],
                authority=self.authority,
                dependency_matches=self.dependency_matches,
            ),
            memory=memory,
            events=lambda name, data: self._emit(name, task, data),
            check_budget=check_budget,
            lease_guard=lease.lease_guard,
        )
        return adapter

    @staticmethod
    def turn_input(task: Task) -> ContextTurnInput:
        return ContextTurnInput(
            id=task.id,
            goal=task.goal,
            repository=task.repository,
            created_at=task.created_at,
            budget=task.budget,
            execution=task.execution,
            plan=task.plan,
            runtime_condition=task.runtime_condition,
        )

    def facts(self) -> ContextExecutionFacts:
        committed = []
        if (
            self.gateway.context.repair_feedback_policy == "repeat_check_v1"
            and self.state_store is not None
        ):
            committed = [
                result
                for _, result in self.state_store.list_committed_tool_calls(
                    self.gateway.context.task_id
                )
            ]
        restore_access: dict[str, dict[str, Any]] = {}
        if self.gateway.context.edit_recovery_policy == "last_edit_v1":
            from patchloop.tools.contracts import ToolContractError
            from patchloop.tools.write import RestoreFileInput, restore_source

            available = any(spec.name == "restore_file" for spec in self.gateway.specifications())
            for result in self.gateway.history:
                if not result.success or result.edit_observation is None:
                    continue
                if not available:
                    restore_access[result.call_id] = {"unavailable": "tool_unavailable"}
                    continue
                request = RestoreFileInput(
                    path=result.edit_observation.path, source_call_id=result.call_id
                )
                try:
                    restore_source(request, self.gateway.context)
                except ToolContractError as exc:
                    restore_access[result.call_id] = {"unavailable": exc.failure.code}
                else:
                    restore_access[result.call_id] = {"arguments": request.model_dump(mode="json")}
        return ContextExecutionFacts(
            committed_results=committed,
            edit_restore_access=restore_access,
            plan=self.gateway.context.plan,
            tool_results=self.gateway.history,
            restored_call_ids=self.gateway.context.restored_validation_call_ids,
            workspace=workspace_observation(self.gateway.context),
            requires_replan=self.gateway.context.legacy_limits_enforced
            and self.gateway.context.requires_replan,
            changed_paths=self.gateway.context.changes.changed_paths(),
            environment=self.environment.current,
        ).model_copy(deep=True)

    def authority(self) -> ContextAuthoritySnapshot:
        return {
            "policy": self.gateway.policy.version,
            "rules": [r.model_dump(mode="json") for r in self.gateway.policy.rules],
            "tools": self.gateway.specifications(),
        }

    def dependency_matches(self, path_text: str, recorded_hash: str) -> bool:
        path = self.gateway.context.resolve_path(path_text, must_exist=False)
        return path.is_file() and file_hash(path.read_bytes()) == recorded_hash

    def verification_facts(self) -> dict[str, Any]:
        return collect_verification(self.gateway, self.state_store)

    def append_messages(
        self,
        task: Task,
        messages: list[ModelMessage],
        incoming: list[ModelMessage],
    ) -> None:
        messages.extend(
            self.service.normalize_incoming(
                self.turn_input(task),
                incoming,
                self.engine,
            )
        )

    def present_tool(self, task: Task, result: ToolResult) -> str:
        return self.verification_observation(task, result, self.present_tool_body(task, result))

    def verification_observation(self, task: Task, result: ToolResult, rendered: str) -> str:
        if (
            task.execution.post_edit_diagnostics == "python_compile_v1"
            and result.tool_name in WRITE_TOOLS
            and result.success
            and result.post_edit_diagnostics is None
        ):
            rendered = json.dumps(
                {
                    "output": rendered,
                    "post_edit_diagnostics": {
                        "status": "skipped",
                        "reason": "not_checked",
                        "tests_run": False,
                    },
                },
                ensure_ascii=False,
            )
        summary = None
        if (
            result.validation is not None
            or result.tool_name in WRITE_TOOLS
            or self.gateway.context.restored_validation_call_ids
        ):
            summary = verification_summary(
                self.gateway.history,
                restored_call_ids=self.gateway.context.restored_validation_call_ids,
                current_workspace=workspace_observation(self.gateway.context),
            )
        return verification_observation(
            result,
            rendered,
            summary,
            optimization=task.execution.append_only_optimization,
            max_chars=task.budget.max_tool_output_chars,
        )

    def present_tool_body(self, task: Task, result: ToolResult) -> str:
        if task.execution.tool_contract_version == "recovery_v1" and result.failure:
            return self.recovery_tool_observation(task, result)
        if task.execution.prompt_cache_layout is not PromptCacheLayout.APPEND_ONLY:
            return result.output
        engine = self.engine or ContextEngine(
            max_tokens=task.budget.max_context_tokens,
            max_tool_output_chars=task.budget.max_tool_output_chars,
            recent_steps=task.budget.context_recent_steps,
        )
        compacted = engine.compact_tool_result(result)[0]
        if task.execution.append_only_optimization == "layered_v1":
            return self.layered_tool_observation(task, result, compacted)
        return compacted

    def recovery_tool_observation(self, task: Task, result: ToolResult) -> str:
        if self.state_store is None:
            raise RuntimeError("recovery diagnostic requires persisted state")
        ordinal, event_time = self.state_store.get_tool_call_sequence(task.id, result.call_id)
        diagnostic, status = self.state_store.get_tool_diagnostic(task.id, result.call_id)
        presented = self.service.present_recovery(
            ToolPresentationInput(
                id=task.id,
                repository=task.repository,
                budget=task.budget,
                execution=task.execution,
                result=result,
                ordinal=ordinal,
                event_time=event_time,
                diagnostic=diagnostic,
                capture_status=status,
            )
        )
        self.service.observe_diagnostic(result.call_id, presented.diagnostic_tokens)
        return presented.content

    def layered_tool_observation(self, task: Task, result: ToolResult, compacted: str) -> str:
        if self.state_store is None or task.execution.context_features is None:
            raise RuntimeError("layered tool observation requires persisted configuration")
        ordinal, event_time = self.state_store.get_tool_call_sequence(task.id, result.call_id)
        call = self.state_store.get_registered_tool_call(task.id, result.call_id)
        validated = result.validation is not None and result.validation.schema_version == 1
        unvalidated_command = result.validation is None and result.tool_name in {
            "run_tests",
            "run_command",
        }
        presented = self.service.present_layered(
            ToolPresentationInput(
                id=task.id,
                repository=task.repository,
                budget=task.budget,
                execution=task.execution,
                result=result,
                ordinal=ordinal,
                event_time=event_time,
                arguments=call.arguments,
                verification_observations=self.verification_facts()["observations"]
                if validated
                else [],
                changed_diff=self.gateway.context.changes.diff() if unvalidated_command else "",
            ),
            compacted,
        )
        if presented.presentation_event is not None:
            self._emit("context.presentation", task, presented.presentation_event)
        return presented.content

    def snapshot(
        self,
        task: Task,
        messages: list[ModelMessage],
        tool_specifications: list[ToolSpec] | None,
    ) -> ContextRuntimeSnapshot:
        return self.service.snapshot(
            self.turn_input(task),
            messages,
            tool_specifications,
        )

    def prepare_window(
        self,
        task: Task,
        state: RuntimeCheckpoint,
        messages: list[ModelMessage],
        specifications: list[ToolSpec],
        engine: ContextEngine,
        *,
        replay: bool,
        inputs: SessionInputService,
    ) -> tuple[RuntimeCheckpoint, ContextWindow]:
        adapter = self.commit
        if adapter is None:
            raise RuntimeError("context preparation is not bound")
        preparation = self.service.prepare(
            self.turn_input(task),
            ContextPreparationState.from_checkpoint_fields(state.model_dump()),
            messages,
            specifications,
            engine,
            replay=replay,
        )
        try:
            boundary = next(preparation)
            while True:
                consumed, _ = inputs.consume(
                    task,
                    adapter.checkpoint,
                    boundary.state.messages,
                )
                boundary = preparation.send(
                    ContextPreparationState.from_checkpoint_fields(consumed.model_dump())
                )
        except StopIteration as completed:
            return adapter.checkpoint, completed.value.window

    def exploration_evidence(self, task: Task, results: list[ToolResult]) -> ExplorationEvidence:
        assert self.state_store is not None
        read_ids = {r.call_id for r in results if r.success and r.tool_name == "read_file"}
        read_entries = [
            e
            for e in self.state_store.list_task_history(task.id, kind="tool_result")
            if e.call_id in read_ids
        ]
        refs = tuple(entry.ref for entry in read_entries[-5:])
        read_paths: list[object] = []
        if self._emit.logger is not None:
            for event in self._emit.logger.read():
                call = event.data.get("call", {})
                if (
                    event.task_id == task.id
                    and event.type == "tool.completed"
                    and call.get("name") == "read_file"
                    and event.data.get("result", {}).get("success") is True
                ):
                    path = call.get("arguments", {}).get("path")
                    if path is not None and path not in read_paths:
                        read_paths.append(path)
        identities = []
        if self._emit.logger is not None:
            events = [
                e
                for e in self._emit.logger.read()
                if e.task_id == task.id and e.type == "tool.completed"
            ]
            for event in events[-3:]:
                call = event.data.get("call", {})
                result = event.data.get("result", {})
                if not result.get("success") or call.get("name") not in {
                    "read_file",
                    "search_text",
                    "search_code",
                    "list_files",
                }:
                    continue
                arguments = self.gateway.normalize_observed_arguments(
                    ToolCall(
                        id=call.get("id", "observed"),
                        name=call["name"],
                        arguments=call.get("arguments", {}),
                    )
                )
                if arguments is None:
                    continue
                identities.append(
                    json.dumps(
                        [
                            call.get("name"),
                            arguments,
                            result.get("output"),
                            event.data.get("diagnostics", {}).get("resource_version"),
                        ],
                        sort_keys=True,
                    )
                )
        return ExplorationEvidence(tuple(read_paths), refs, tuple(identities))

    def reference_events(self, task: Task) -> list[dict[str, Any]]:
        return (
            [e.model_dump(mode="json") for e in self._emit.logger.read() if e.task_id == task.id]
            if self._emit.logger is not None
            else []
        )

    def emit_built(
        self,
        task: Task,
        window: ContextWindow,
        step_index: int,
        *,
        working_memory: object,
        episodic_memory: object,
        layered_memory: object,
        memory_fallback: bool | None,
    ) -> None:
        self._emit(
            "context.built",
            task,
            {
                "step": step_index,
                "debug": window.debug.model_dump(mode="json"),
                "memory": (
                    window.memory.model_dump(mode="json") if window.memory is not None else None
                ),
                "working_memory": working_memory,
                "episodic_memory": episodic_memory,
                "layered_memory": layered_memory,
                "memory_publication": (
                    {
                        "snapshot_fingerprint": (
                            self.service.publication_snapshot.snapshot_fingerprint
                        ),
                        "current_fingerprint": (
                            self.service.publication_snapshot.current_fingerprint
                        ),
                        "message_count": len(self.service.publication_messages),
                        "delta_count": self.service.publication_snapshot.delta_count,
                    }
                    if self.service.publication_snapshot is not None
                    else None
                ),
                "memory_fallback": memory_fallback,
            },
        )
