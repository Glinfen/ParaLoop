"""Read verification evidence, then project detached facts into TaskReport.

collect_verification reads history references without refreshing evidence;
missing archives retain bounded/unknown semantics. build_report is pure and
does not update counters or decide completion. Store transactions remain with
the caller; unexpected archive read failures propagate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from patchloop.context.history import HistoryPage, history_id
from patchloop.context.runtime_contracts import ContextExecutionFacts
from patchloop.domain import TaskBudget, TaskExecutionConfig, TaskReport, ValidationRecord
from patchloop.events import Event
from patchloop.execution.memory_runtime import MemoryRuntimeSnapshot
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.tool_recovery import ToolRecoveryStateV1
from patchloop.prompt_cache.usage import CacheUsageReportFields
from patchloop.tools.gateway import ToolGateway
from patchloop.verification import verification_summary, workspace_observation


def capacity_configuration(budget: TaskBudget, execution: TaskExecutionConfig) -> dict[str, Any]:
    """Non-secret launch/archive facts; configured and actual G are separate."""
    binding = execution.provider
    result: dict[str, Any] = {
        "policy": execution.context_budget_policy,
        "C": budget.max_context_tokens,
        "cumulative": {
            name: {"enabled": value is not None, "limit": value}
            for name, value in (
                ("input", budget.max_input_tokens),
                ("output", budget.max_output_tokens),
                ("cost", budget.max_cost_usd),
            )
        },
        "task_seconds": budget.max_seconds,
        "max_steps": budget.max_steps,
        "summary_tiers": execution.harness_summary_tiers_units,
        "summary_mid_units": execution.harness_summary_mid_units,
        "tool_result_presentation": execution.tool_result_presentation,
        "command_execution_policy": execution.command_execution_policy,
        "possible_stops": [
            "mandatory_context_overflow",
            "cumulative_budget_exhausted",
            "time_or_step_budget_exhausted",
        ],
    }
    if execution.enabled_capabilities:
        result["capabilities"] = execution.enabled_capabilities
    if not execution.legacy_limits_enforced:
        result["tool_recovery_policy"] = execution.tool_recovery_policy
        result["legacy_limits_enforced"] = False
        result["inactive_legacy_limits"] = {
            name: getattr(budget, name)
            for name in (
                "max_repeated_actions",
                "max_repeated_errors",
                "max_tool_failures",
                "max_replans",
            )
        }
    if binding is not None:
        transport = binding.transport
        result.update(
            {
                "model": binding.model,
                "binding_fingerprint": binding.fingerprint,
                "M": binding.capabilities.context_window_tokens,
                "output_capability": binding.capabilities.max_output_tokens,
                "ordinary_configured_G": binding.generation.max_output_tokens,
                "compaction_configured_G": execution.harness_compaction_max_output_tokens
                or binding.generation.max_output_tokens,
                "actual_G": "recorded per frozen request",
                "transport": transport.model_dump(mode="json"),
                "effective_request_seconds": min(
                    budget.max_seconds, transport.total_timeout_seconds
                ),
                "retry_window_may_be_short": min(
                    budget.max_seconds, transport.total_timeout_seconds
                )
                < (transport.max_retries + 1)
                * (transport.attempt_timeout_seconds or transport.total_timeout_seconds)
                + transport.max_retries * (transport.retry_delay_seconds or 0),
            }
        )
        if execution.context_budget_policy == "harness_window_v2":
            from patchloop.context.harness_compaction import compute_harness_budget

            frozen = compute_harness_budget(
                budget,
                binding,
                result["compaction_configured_G"],
                execution.harness_summary_mid_units,
                policy=execution.context_budget_policy,
                tiers=execution.harness_summary_tiers_units,
            )
            result.update(
                P=frozen.instruction_reserve,
                S=frozen.safety_units,
                W=frozen.single_window_limit,
                soft_limit=frozen.soft_limit,
                recovery_target=frozen.recovery_target,
                summary_hard_limit="derived from minimum complete candidate at compaction",
            )
    return result


def context_event_counts(events: list[Event], task_id: str) -> dict[str, int]:
    """Count trace identities, so receipt recovery does not count a logical request twice."""
    seen: dict[str, set[str]] = {
        key: set()
        for key in (
            "soft_triggers",
            "hard_triggers",
            "successful_compactions",
            "generation_truncations",
            "structure_or_capacity_rejections",
            "minimum_envelope_overflows",
            "mandatory_suffix_overflows",
            "suppressed_duplicate_requests",
        )
    }
    for event in events:
        if event.task_id != task_id:
            continue
        data, key = event.data, None
        identity = data.get("request_id") or data.get("source_fingerprint")
        if event.type == "context.trigger" and data.get("triggered"):
            key = "hard_triggers" if data.get("hard") else "soft_triggers"
            identity = json.dumps(
                [
                    data.get("epoch"),
                    data.get("source_request_id"),
                    data.get("raw_input_units"),
                    data.get("soft_pressure_units"),
                ]
            )
        elif event.type == "context.layered_harness.completed":
            key = "successful_compactions"
        elif event.type == "context.compression.suppressed":
            key = "suppressed_duplicate_requests"
        elif event.type == "context.tool_batch.rejected":
            key = "minimum_envelope_overflows"
            identity = json.dumps(data.get("call_ids"))
        elif event.type in {"context.compression.failed", "context.compression.rejected"}:
            reason = data.get("reason_code", "")
            key = (
                "generation_truncations"
                if reason in {"generation_limit", "truncated"}
                else "mandatory_suffix_overflows"
                if reason == "harness_unsent_suffix_overflow"
                else "structure_or_capacity_rejections"
            )
        if key is not None:
            seen[key].add(str(identity or event.id))
    return {key: len(values) for key, values in seen.items()}


class VerificationStore(Protocol):
    def read_history(
        self, task_id: str, ref: str, *, offset: int = 0, limit: int = 4_000
    ) -> HistoryPage: ...


def empty_cache_usage() -> CacheUsageReportFields:
    return {
        "cache_hit_tokens": None,
        "cache_miss_tokens": None,
        "cache_write_tokens": None,
        "cache_hit_rate": None,
        "cache_usage_reported_calls": 0,
        "cache_usage_unreported_calls": 0,
        "cache_usage_inconsistent_calls": 0,
        "cache_write_reported_calls": 0,
    }


@dataclass(frozen=True)
class ReportInputs:
    summary: str
    facts: ContextExecutionFacts
    diff: str
    replan_count: int
    verification: dict[str, Any]
    memory: MemoryRuntimeSnapshot
    accounting: ModelAccountingState
    context_counters: dict[str, int]
    cache_usage: CacheUsageReportFields
    recovery: ToolRecoveryStateV1
    recovery_enabled: bool
    tool_recovery_policy: Literal["legacy_limits_v1", "feedback_v1"] = "legacy_limits_v1"
    capabilities: dict[str, str] = field(default_factory=dict)
    context_diagnostics: dict[str, int] = field(default_factory=dict)


def collect_verification(gateway: ToolGateway, store: VerificationStore | None) -> dict[str, Any]:
    summary = verification_summary(
        gateway.history,
        restored_call_ids=gateway.context.restored_validation_call_ids,
        current_workspace=workspace_observation(gateway.context),
    )
    if store is not None:
        for entry in summary["observations"]:
            source_key = "tool-result:" + entry["call_id"]
            ref = f"history:{history_id(gateway.context.task_id, source_key)}"
            try:
                page = store.read_history(gateway.context.task_id, ref, limit=1)
            except (KeyError, ValueError):
                entry["output_scope"] = "bounded_output"
            else:
                entry["result_ref"] = entry["output_ref"]
                entry["output_ref"] = page.ref
                entry["capture_incomplete"] = page.capture_incomplete
                entry["output_scope"] = "archived_result_or_capture"
    return summary


def build_report(inputs: ReportInputs) -> TaskReport:
    validations: list[ValidationRecord] = []
    for result in inputs.facts.tool_results:
        if result.tool_name not in {"run_tests", "run_command"}:
            continue
        if result.validation is not None:
            validations.append(result.validation)
            continue
        exit_code: int | None = None
        details = result.output[-5_000:]
        try:
            payload = json.loads(result.output)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            raw_exit_code = payload.get("exit_code")
            if isinstance(raw_exit_code, int):
                exit_code = raw_exit_code
            raw_details = payload.get("output")
            if isinstance(raw_details, str):
                details = raw_details[-5_000:]
        validations.append(
            ValidationRecord(
                tool_name=result.tool_name,
                passed=result.success and exit_code == 0,
                error_kind=result.error_kind,
                exit_code=exit_code,
                details=details,
            )
        )
    successful_calls = sum(result.success for result in inputs.facts.tool_results)
    memory_snapshot = inputs.memory.manager
    working_snapshot = None if memory_snapshot is None else memory_snapshot.working_memory
    episodic_snapshot = None if memory_snapshot is None else memory_snapshot.episodic_memory
    cache_usage = inputs.cache_usage
    recovery_enabled = inputs.recovery_enabled
    failure_codes = {
        code: sum(
            result.failure is not None and result.failure.code == code
            for result in inputs.facts.tool_results
        )
        for code in sorted(
            {
                result.failure.code
                for result in inputs.facts.tool_results
                if result.failure is not None
            }
        )
    }
    recovery_counts = {
        kind: sum(event.kind == kind for event in inputs.recovery.events)
        for kind in (
            "failure_observed",
            "evidence_acquired",
            "resource_changed",
            "issue_resolved",
            "retry_limit_reached",
        )
    }
    return TaskReport(
        summary=inputs.summary,
        changed_files=inputs.facts.changed_paths,
        diff=inputs.diff,
        validations=validations,
        verification_summary=inputs.verification,
        tool_calls=len(inputs.facts.tool_results),
        successful_tool_calls=successful_calls,
        failed_tool_calls=len(inputs.facts.tool_results) - successful_calls,
        tool_failure_codes=failure_codes if recovery_enabled else None,
        tool_recovery=recovery_counts if recovery_enabled else None,
        diagnostic_presentation_tokens=(
            inputs.context_counters["diagnostic_presentation_tokens"] if recovery_enabled else None
        ),
        capabilities=inputs.capabilities,
        tool_recovery_policy=inputs.tool_recovery_policy,
        legacy_limits_enforced=inputs.tool_recovery_policy == "legacy_limits_v1",
        plan_revision_updates=max(0, inputs.facts.plan.revision - 1) if inputs.facts.plan else 0,
        replans=inputs.replan_count if inputs.tool_recovery_policy == "legacy_limits_v1" else 0,
        input_tokens=inputs.accounting.input_tokens,
        output_tokens=inputs.accounting.output_tokens,
        cost_usd=inputs.accounting.cost_usd,
        unknown_model_usage_calls=len(inputs.accounting.unknown_model_usage_steps),
        model_usage_exact=not (
            inputs.accounting.unknown_model_usage_steps or inputs.accounting.unknown_usage_attempts
        ),
        provider_requests=inputs.accounting.provider_requests,
        provider_attempts=inputs.accounting.provider_attempts,
        unknown_usage_attempts=inputs.accounting.unknown_usage_attempts,
        cost_status=inputs.accounting.cost_status,
        reserved_cost_usd=inputs.accounting.reserved_cost_usd,
        cache_hit_tokens=cache_usage["cache_hit_tokens"],
        cache_miss_tokens=cache_usage["cache_miss_tokens"],
        cache_write_tokens=cache_usage["cache_write_tokens"],
        cache_hit_rate=cache_usage["cache_hit_rate"],
        cache_usage_reported_calls=cache_usage["cache_usage_reported_calls"],
        cache_usage_unreported_calls=cache_usage["cache_usage_unreported_calls"],
        cache_usage_inconsistent_calls=cache_usage["cache_usage_inconsistent_calls"],
        cache_write_reported_calls=cache_usage["cache_write_reported_calls"],
        context_diagnostics=inputs.context_diagnostics,
        context_windows=inputs.context_counters["context_windows"],
        context_compactions=inputs.context_counters["context_compactions"],
        context_reductions=inputs.context_counters["context_reductions"],
        max_context_tokens_used=inputs.context_counters["max_context_tokens_used"],
        truncated_tool_outputs=inputs.context_counters["truncated_tool_outputs"],
        working_memory_updates=(
            len(inputs.facts.tool_results) if working_snapshot is not None else 0
        ),
        working_memory_evictions=(
            working_snapshot.evicted_count if working_snapshot is not None else 0
        ),
        memory_promotions=(working_snapshot.promoted_count if working_snapshot is not None else 0),
        max_working_memory_tokens_used=(
            working_snapshot.max_estimated_tokens if working_snapshot is not None else 0
        ),
        episodes_created=(episodic_snapshot.episode_count if episodic_snapshot is not None else 0),
        episode_recoveries=(
            episodic_snapshot.recovery_count if episodic_snapshot is not None else 0
        ),
        last_verified_episode_id=(
            episodic_snapshot.last_verified_episode_id if episodic_snapshot is not None else None
        ),
        semantic_facts_created=inputs.memory.semantic_facts_created,
        semantic_facts_superseded=inputs.memory.semantic_facts_superseded,
        semantic_conflicts_rejected=inputs.memory.semantic_conflicts_rejected,
        semantic_duplicates_suppressed=inputs.memory.semantic_duplicates_suppressed,
        memory_retrievals=inputs.memory.memory_retrievals,
        memory_retrieval_hits=inputs.memory.memory_retrieval_hits,
        memory_retrieval_tokens=inputs.memory.memory_retrieval_tokens,
        memory_events_ingested=(
            memory_snapshot.cursor.next_event_index if memory_snapshot is not None else 0
        ),
        memory_records_written=(
            memory_snapshot.records_written if memory_snapshot is not None else 0
        ),
        memory_compactions=(memory_snapshot.compactions if memory_snapshot is not None else 0),
        memory_compression_input_tokens=(
            memory_snapshot.compression_input_tokens if memory_snapshot is not None else 0
        ),
        memory_compression_output_tokens=(
            memory_snapshot.compression_output_tokens if memory_snapshot is not None else 0
        ),
        memory_fallbacks=(memory_snapshot.fallback_count if memory_snapshot is not None else 0),
        memory_records_by_kind=(
            memory_snapshot.records_by_kind if memory_snapshot is not None else {}
        ),
        memory_records_by_status=(
            memory_snapshot.records_by_status if memory_snapshot is not None else {}
        ),
        memory_stale_hits=inputs.memory.memory_stale_hits,
        memory_security_filters=inputs.memory.memory_security_filters,
        memory_read_duration_ms=(
            memory_snapshot.read_duration_ms if memory_snapshot is not None else 0.0
        ),
        memory_write_duration_ms=(
            memory_snapshot.write_duration_ms if memory_snapshot is not None else 0.0
        ),
        memory_compression_duration_ms=(
            memory_snapshot.compression_duration_ms if memory_snapshot is not None else 0.0
        ),
        memory_compression_ratio=(
            memory_snapshot.compression_output_tokens / memory_snapshot.compression_input_tokens
            if memory_snapshot is not None and memory_snapshot.compression_input_tokens
            else 0.0
        ),
        max_memory_context_tokens_used=inputs.memory.max_memory_context_tokens_used,
        max_memory_context_occupancy=inputs.memory.max_memory_context_occupancy,
    )
