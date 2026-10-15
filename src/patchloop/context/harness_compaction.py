"""Pure harness checkpoint planning and deterministic publication for layered tasks."""

from __future__ import annotations

import hashlib
import json
import math

from patchloop.context.builder import ContextBuilder, context_block
from patchloop.context.engine import ContextBudgetError, ContextEngine
from patchloop.context.history import HistoryEntry
from patchloop.context.models import (
    ContextBuildResult,
    ContextCompactionIntent,
    HarnessBudget,
    HarnessCompactionState,
)
from patchloop.context.presentation import semantic_hash, timestamp_label
from patchloop.domain import TaskBudget
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.prompt_cache.coordinator import PrefixBudget, retained_compression_tail
from patchloop.prompt_cache.epoch import (
    SOFT_TIERS_MARKER,
    harness_compression_instruction,
    harness_soft_tier_instruction,
    unwrap_harness_soft_summary,
    validate_compression_summary,
)
from patchloop.providers.base import ModelMessage, ModelResponse, ProviderRequest
from patchloop.providers.context_budget import ContextAdmission, admit_context, context_safety_units
from patchloop.providers.contracts import ProviderBinding

MINIMUM_SUMMARY = json.dumps(
    {
        **{k: [] for k in ("constraints", "paths", "decisions", "failures", "tests", "unfinished")},
        "next_step": "",
    },
    sort_keys=True,
    separators=(",", ":"),
)


def instruction_for(mid: int | None) -> str:
    return harness_compression_instruction() if mid is None else harness_soft_tier_instruction(mid)


def template_hash(mid: int | None) -> str:
    return hashlib.sha256(instruction_for(mid).encode()).hexdigest()


def compute_harness_budget(
    task: TaskBudget,
    binding: ProviderBinding,
    output_limit: int,
    mid: int | None,
) -> HarnessBudget:
    """Reserve the actual generation allowance once; do not clamp it for accounting."""
    if (
        not 0
        < output_limit
        <= min(binding.generation.max_output_tokens, binding.capabilities.max_output_tokens)
    ):
        raise ContextBudgetError("context_budget_configuration_invalid: generation allowance")
    safety = context_safety_units(binding)
    limit = min(
        task.max_context_tokens,
        task.single_window_tokens - output_limit - safety,
        binding.capabilities.context_window_tokens - output_limit - safety,
    )
    instruction = instruction_for(mid)
    reserve = ContextEngine.estimate_message(ModelMessage(role="user", content=instruction)) + 64
    ordinary = limit - reserve
    if ordinary < 640:
        raise ContextBudgetError("context_budget_configuration_invalid: no checkpoint headroom")
    return HarnessBudget(
        input_limit=limit,
        ordinary_limit=ordinary,
        soft_limit=math.floor(ordinary * 0.8),
        summary_limit=min(8192, max(128, ordinary // 4)),
        output_limit=output_limit,
        safety_units=safety,
        single_window_limit=task.single_window_tokens,
        instruction=instruction,
    )


def prefix_budget(budget: HarnessBudget) -> PrefixBudget:
    return PrefixBudget(
        input_limit=budget.input_limit,
        ordinary_limit=budget.ordinary_limit,
        soft_limit=budget.soft_limit,
        summary_limit=budget.summary_limit,
        memory_message_limit=max(64, min(2048, budget.ordinary_limit // 10)),
        compression_instruction=budget.instruction,
    )


def admission(
    request: ProviderRequest, state: HarnessCompactionState, *, ordinary: bool
) -> ContextAdmission:
    budget = state.budget
    return admit_context(
        request,
        state.binding,
        task_input_limit=budget.ordinary_limit if ordinary else budget.input_limit,
        single_window_limit=budget.single_window_limit,
        safety_units=budget.safety_units,
    )


def source_hash(epoch: str, messages: list[ModelMessage], request: ProviderRequest) -> str:
    return semantic_hash(
        {
            "epoch": epoch,
            "messages": [m.model_dump(mode="json") for m in messages],
            "tools": [t.model_dump(mode="json") for t in request.tools],
        }
    )


def recent_indices(state: HarnessCompactionState) -> list[int]:
    publications = set(state.publication.message_indices if state.publication else ())
    indices = [
        i for i in range(state.root_count, state.source_message_count) if i not in publications
    ]
    tail = retained_compression_tail(
        [state.messages[i] for i in indices], state.budget.ordinary_limit
    )
    return indices[len(indices) - len(tail) :] if tail else []


def user_message_refs(
    messages: list[ModelMessage],
    entries: list[HistoryEntry],
    *,
    root_count: int,
    source_count: int,
    publication_indices: set[int],
    timestamps: bool,
) -> dict[int, str]:
    """Associate original occurrences with archive identities; never deduplicate text."""
    available = [
        e
        for e in entries
        if e.kind == "user_input" and e.source_key != "root-goal" and e.content is not None
    ]
    refs = {}
    for index in range(root_count, source_count):
        message = messages[index]
        if index in publication_indices or message.role != "user":
            continue
        for entry in available:
            content = (
                f"{timestamp_label(entry.created_at)}\n{entry.content}"
                if timestamps
                else entry.content
            )
            if content == message.content:
                refs[index] = entry.ref
                available.remove(entry)
                break
    return refs


def build_candidate(intent: ContextCompactionIntent, summary: str) -> ContextBuildResult:
    state = intent.harness_state
    if state is None:
        raise ValueError("harness checkpoint state missing")
    publications = set(state.publication.message_indices if state.publication else ())
    users = set(state.user_refs)
    recent = [i for i in state.recent_indices if i not in users]
    suffix = [
        i for i in range(state.source_message_count, len(state.messages)) if i not in publications
    ]
    builder = ContextBuilder(
        todo_policy=state.todo_policy,
        task_notes_policy=state.task_notes_policy,
        ordinary_limit=state.budget.ordinary_limit,
        summary_cap=state.budget.summary_limit,
        provider_binding=state.binding,
        max_output_tokens=state.budget.output_limit,
    )
    result = builder.build_checkpoint(
        epoch_id=intent.target_epoch_id,
        root=state.messages[: state.root_count],
        user_messages=[state.messages[i] for i in sorted(users)],
        recent=[state.messages[i] for i in recent],
        suffix=[state.messages[i] for i in suffix],
        tools=state.request.tools,
        state=state.execution_state,
        notes=[TaskNoteContentV1.model_validate(n) for n in state.notes],
        environment=state.environment,
        summary=summary,
        omit_note_bodies=state.omit_note_bodies,
    )
    return result.model_copy(
        update={
            "publication": result.publication.model_copy(
                update={
                    "compaction_cursor": intent.history_cursor,
                    "accepted_response_ref": intent.accepted_response_ref,
                    "summary_limit_local_units": state.budget.summary_limit,
                }
            )
        }
    )


def candidate_admission(
    result: ContextBuildResult, state: HarnessCompactionState
) -> ContextAdmission:
    return admission(
        state.request.model_copy(
            update={
                "purpose": "agent_step",
                "messages": tuple(result.messages),
            }
        ),
        state,
        ordinary=True,
    )


def prepare_candidate(intent: ContextCompactionIntent) -> ContextCompactionIntent:
    """Drop optional recent groups/bodies before requesting an impossible summary."""
    state = intent.harness_state
    assert state is not None
    state = state.model_copy(update={"recent_indices": recent_indices(state)})
    while True:
        candidate_intent = intent.model_copy(update={"harness_state": state})
        result = build_candidate(candidate_intent, MINIMUM_SUMMARY)
        check = candidate_admission(result, state)
        if result.decision.action != "pause" and check.fits:
            summary_units = ContextEngine.estimate_message(
                context_block("summary", intent.target_epoch_id, 1, {"text": MINIMUM_SUMMARY})
            )
            available = state.budget.ordinary_limit - check.estimated_input_tokens + summary_units
            if available >= 128:
                state = state.model_copy(
                    update={
                        "budget": state.budget.model_copy(
                            update={
                                "summary_limit": min(state.budget.summary_limit, available),
                            }
                        )
                    }
                )
                return intent.model_copy(update={"harness_state": state})
        if state.recent_indices:
            # Remove a whole oldest assistant/tool group, never a single tool result.
            indices = state.recent_indices[1:]
            while indices and state.messages[indices[0]].role == "tool":
                indices = indices[1:]
            state = state.model_copy(update={"recent_indices": indices})
        elif not state.omit_note_bodies:
            state = state.model_copy(update={"omit_note_bodies": True})
        else:
            raise ContextBudgetError("harness_mandatory_context_overflow")


def accept_response(
    intent: ContextCompactionIntent, response: ModelResponse
) -> tuple[ContextCompactionIntent, ContextBuildResult]:
    state = intent.harness_state
    assert state is not None
    if (
        response.tool_calls
        or response.finish_reason not in {None, "stop", "end_turn", "completed"}
        or response.response_status not in {None, "completed"}
        or response.incomplete_reason
    ):
        raise ValueError("harness_summary_incomplete")
    summary, tier, target = response.content, None, None
    if SOFT_TIERS_MARKER in state.budget.instruction:
        summary, tier, target = unwrap_harness_soft_summary(summary, state.budget.instruction)
    summary = validate_compression_summary(summary)
    units = ContextEngine.estimate_message(
        context_block("summary", intent.target_epoch_id, 1, {"text": summary})
    )
    if units > state.budget.summary_limit:
        raise ValueError("harness_summary_hard_limit")
    observation = {
        "information_mode": "layered_v1",
        "compression_policy": "harness_v1",
        "generation_mode": "direct" if tier is None else "soft_tier_once",
        "selected_tier": tier,
        "selected_target_units": target,
        "selected_target_exceeded": target is not None and units > target,
        "summary_units": units,
        "summary_hard_limit": state.budget.summary_limit,
        "source_request_id": state.source_request_id,
        "source_message_count": state.source_message_count,
        "unsent_message_count": len(state.messages) - state.source_message_count,
        "recent_indices": state.recent_indices,
        "user_refs": state.user_refs,
        "budget": state.budget.model_dump(mode="json"),
    }
    accepted = intent.model_copy(
        update={
            "accepted_response_ref": f"provider-response:{state.request.request_id}",
            "harness_state": state.model_copy(
                update={
                    "normalized_summary": summary,
                    "observation": observation,
                }
            ),
        }
    )
    result = build_candidate(accepted, summary)
    checked = candidate_admission(result, state)
    before = candidate_admission(
        result.model_copy(update={"messages": list(state.messages)}), state
    )
    if result.decision.action == "pause" or not checked.fits:
        raise ValueError("harness_publication_admission_failed")
    if checked.estimated_input_tokens >= before.estimated_input_tokens:
        raise ValueError("harness_no_compression_gain")
    return accepted, result
