"""Read verification evidence, then project detached facts into TaskReport.

collect_verification reads history references without refreshing evidence;
missing archives retain bounded/unknown semantics. build_report is pure and
does not update counters or decide completion. Store transactions remain with
the caller; unexpected archive read failures propagate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from patchloop.context.history import HistoryPage, history_id
from patchloop.context.runtime_contracts import ContextExecutionFacts
from patchloop.domain import TaskReport, ValidationRecord
from patchloop.execution.memory_runtime import MemoryRuntimeSnapshot
from patchloop.execution.model_accounting import ModelAccountingState
from patchloop.execution.tool_recovery import ToolRecoveryStateV1
from patchloop.prompt_cache.usage import CacheUsageReportFields
from patchloop.tools.gateway import ToolGateway
from patchloop.verification import verification_summary, workspace_observation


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
        replans=inputs.replan_count,
        input_tokens=inputs.accounting.input_tokens,
        output_tokens=inputs.accounting.output_tokens,
        cost_usd=inputs.accounting.cost_usd,
        unknown_model_usage_calls=len(inputs.accounting.unknown_model_usage_steps),
        model_usage_exact=not inputs.accounting.unknown_model_usage_steps,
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
