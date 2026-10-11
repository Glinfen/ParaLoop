"""Deterministic framework decisions; all lengths are local units, not API usage."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from patchloop.compaction_config import TieredCompactionConfig
from patchloop.providers.base import ModelMessage, ProviderRequest
from patchloop.providers.context_budget import projection_units

if TYPE_CHECKING:
    from patchloop.context.fragments import EvidenceFragment, FragmentCatalog
    from patchloop.context.summary_evidence import Source


REDUCTION_VERSION = "history_reduction_v2"
FRAMEWORK_PREFLIGHT_VERSION = "fragment-framework-preflight.v2"


def continuation_protection(messages: Sequence[ModelMessage]) -> tuple[str, str | None]:
    """Classify one interaction; replayable text does not own independent tool bodies."""
    continuations = [
        message.continuation for message in messages if message.continuation is not None
    ]
    if any(not value.replayable for value in continuations):
        return "non_replayable", "non_replayable_interaction_preserved"
    if any(value.responses_items for value in continuations):
        return "responses_items", "opaque_interaction_preserved"
    if any(value.deepseek_reasoning_content is None for value in continuations):
        return "unknown", "unreconstructable_continuation_preserved"
    return ("deepseek_reasoning_content" if continuations else "none"), None


def visible_text_units(text: str) -> int:
    """Measure a Unicode JSON string with the request_projection_v3 encoding."""
    return (len(json.dumps(text, ensure_ascii=False).encode("utf-8")) + 2) // 3


def needs_framework_compaction(
    *, input_units: int, trigger_units: int, admission_fits: bool, maintenance_only: bool = False
) -> bool:
    """A stale status publication alone is not a compression event."""
    if maintenance_only:
        return False
    return input_units >= trigger_units or not admission_fits


def can_commit_reduction(
    config: TieredCompactionConfig,
    *,
    original_units: int,
    candidate_units: int,
    trigger_units: int,
    admission_fits: bool,
    integrity_valid: bool,
) -> bool:
    """Decide once after complete-request remeasurement, never by body estimates."""
    if (
        config.history_reduction == "none"
        or not admission_fits
        or not integrity_valid
        or candidate_units >= original_units
    ):
        return False
    if config.after_reduction == "below_trigger":
        return candidate_units < trigger_units
    if config.after_reduction == "below_recovery":
        return candidate_units <= (3 * trigger_units) // 4
    return False


class ContextReductionState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: Literal["prepared", "committed"] = "prepared"
    source_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy: Literal["none", "head_tail_v1", "structured_v1"]
    source_epoch_id: str
    target_epoch_id: str
    original_units: int = Field(ge=0)
    candidate_units: int = Field(ge=0)
    first_changed_message: int | None = Field(default=None, ge=0)


class ReductionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["history_reduction_v1", "history_reduction_v2"] = "history_reduction_v1"
    source_fingerprint: str
    catalog_hash: str
    policy: Literal["none", "head_tail_v1", "structured_v1"]
    body_budget_units: int = Field(ge=0)
    original_body_units: int = Field(ge=0)
    retained_body_units: int = Field(ge=0)
    kept_ids: list[str]
    omitted_ids: list[str]
    duplicate_of: dict[str, str]
    rendered_bodies: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    log_folds: dict[str, list[dict[str, Any]]] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    continuation_accounting: dict[str, dict[str, int]] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    changed_tool_message_count: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    reasons: dict[str, str]
    messages: list[ModelMessage]
    original_units: int = Field(ge=0)
    candidate_units: int = Field(ge=0)
    first_changed_message: int | None
    plan_hash: str


def reduction_probe_report(plan: ReductionPlan) -> dict[str, Any]:
    """Keep body eligibility, full-request capacity and observed effect distinct."""
    reasons = []
    if plan.policy == "none":
        if plan.omitted_ids or plan.candidate_units != plan.original_units:
            raise ValueError("none reduction modified its source")
        gate = "not_applicable"
        reasons.append("none_baseline")
    elif plan.original_body_units <= 512:
        gate = "not_applicable"
        reasons.append("insufficient_eligible_body")
    else:
        if not (plan.omitted_ids or plan.duplicate_of or plan.log_folds):
            reasons.append("no_body_reduction")
        if plan.candidate_units >= plan.original_units:
            reasons.append("candidate_not_shorter")
        gate = "failed" if reasons else "passed"
    blocked = {}
    for reason in plan.reasons.values():
        if reason.endswith("preserved"):
            blocked[reason] = blocked.get(reason, 0) + 1
    return {
        "reduction_probe_gate": gate,
        "probe_reasons": reasons,
        "eligible_body_units": plan.original_body_units,
        "body_budget": plan.body_budget_units,
        "omitted_fragment_count": len(plan.omitted_ids),
        "changed_tool_message_count": plan.changed_tool_message_count,
        "input_units_before": plan.original_units,
        "input_units_after": plan.candidate_units,
        "blocked_reasons": blocked,
        "continuation_accounting": plan.continuation_accounting,
    }


def fold_log_lines(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Lossless references to exact runs; uncertain status/progress prose stays untouched."""
    lines = text.splitlines(keepends=True)
    rendered, folds = [], []
    index, offset = 0, 0
    while index < len(lines):
        end = index + 1
        while end < len(lines) and lines[end] == lines[index]:
            end += 1
        kind = "identical_lines"
        if end == index + 1 and lines[index].endswith("\r"):
            first = re.fullmatch(r"([A-Za-z][A-Za-z0-9 _.-]*): (\d{1,3})%\r", lines[index])
            if first and int(first[2]) <= 100:
                previous = int(first[2])
                while end < len(lines):
                    match = re.fullmatch(
                        r"([A-Za-z][A-Za-z0-9 _.-]*): (\d{1,3})%[\r\n]", lines[end]
                    )
                    if not match or match[1] != first[1] or not previous <= int(match[2]) <= 100:
                        break
                    previous = int(match[2])
                    end += 1
                kind = "progress_refreshes"
        original = "".join(lines[index:end])
        count = end - index
        kept = lines[index] if kind == "identical_lines" else lines[end - 1]
        replacement = kept.rstrip("\r\n") + f"\n[folded {count} {kind}]\n"
        if count > 1 and visible_text_units(replacement) < visible_text_units(original):
            rendered.append(replacement)
            folds.append(
                {"kind": kind, "start": offset, "end": offset + len(original), "count": count}
            )
        else:
            rendered.append(original)
        offset += len(original)
        index = end
    return "".join(rendered), folds


def _parsed_failure(text: str) -> bool:
    patterns = (
        r"(?:FAILED|ERROR) \S+::\S+(?: - .+)?",
        r"FAILED \((?:failures|errors)=\d+(?:, (?:failures|errors)=\d+)*\)",
    )
    return any(re.fullmatch(pattern, line) for line in text.splitlines() for pattern in patterns)


def _parsed_failure_or_summary(text: str) -> bool:
    """Only explicit test-runner records qualify; unknown prose gets no inferred status."""
    patterns = (
        r"(?:FAILED|ERROR) \S+::\S+(?: - .+)?",
        r"={2,} (?:\d+ (?:failed|passed|error|errors|skipped|warnings?)(?:, )?)+ in .+ ={2,}",
        r"Ran \d+ tests? in [0-9.]+s",
        r"FAILED \((?:failures|errors)=\d+(?:, (?:failures|errors)=\d+)*\)",
    )
    return any(re.fullmatch(pattern, line) for line in text.splitlines() for pattern in patterns)


def plan_reduction(
    request: ProviderRequest,
    config: TieredCompactionConfig,
    catalog: FragmentCatalog,
    fragments: Sequence[EvidenceFragment],
    sources: Sequence[Source],
    *,
    rule_version: Literal["history_reduction_v1", "history_reduction_v2"] = REDUCTION_VERSION,
) -> ReductionPlan:
    """Choose whole fragments once, then remeasure the complete candidate request."""
    from patchloop.context.engine import ContextEngine
    from patchloop.context.fragments import verify_catalog
    from patchloop.context.summary_evidence import digest

    verify_catalog(catalog, fragments)
    messages = list(request.messages)
    ContextEngine._validate_tool_groups(messages)
    mapping = {fragment.identity: fragment for fragment in fragments}
    source_map = {source.source_id: source for source in sources}
    by_alias = {entry.alias: entry for entry in catalog.entries}
    reasons: dict[str, str] = {}
    blocked: dict[int, str] = {}
    groups: list[tuple[list[int], str]] = []

    def protect_group(indices: list[int]) -> None:
        grouped = [messages[i] for i in indices]
        representation, reason = continuation_protection(grouped)
        if indices:
            groups.append((list(indices), representation))
        if rule_version == "history_reduction_v1":
            reason = (
                "opaque_interaction_preserved"
                if any(message.continuation is not None for message in grouped)
                else None
            )
        if reason is not None:
            blocked.update({index: reason for index in indices})

    group = []
    for index, message in enumerate(messages):
        if message.role != "tool":
            protect_group(group)
            group = []
        group.append(index)
    protect_group(group)
    eligible = []
    envelopes: dict[int, dict[str, Any]] = {}
    for entry in catalog.entries:
        source = source_map[entry.source_id]
        index = entry.source_index
        if source.source_kind != "tool_result" or messages[index].role != "tool":
            continue
        if index in blocked:
            reasons[entry.alias] = blocked[index]
            continue
        if (
            config.reduction_read_policy == "preserve_bounded_reads_v1"
            and source.origin.get("kind") == "read_file"
            and source.origin.get("tool_name") == "read_file"
        ):
            # The tool and batch already bound this displayed page. A second
            # head/failure heuristic can erase the assignment connecting two
            # retained code blocks, even when the model deliberately read it.
            reasons[entry.alias] = "bounded_read_preserved"
            continue
        try:
            envelope = json.loads(messages[index].content)
        except ValueError:
            envelope = None
        if (
            not isinstance(envelope, dict)
            or "output" not in envelope
            or not source.readable
            or not source.history_refs
        ):
            reasons[entry.alias] = "unreconstructable_tool_preserved"
            continue
        envelopes[index] = envelope
        eligible.append(entry.alias)
    units = {
        alias: visible_text_units(mapping[by_alias[alias].identity].visible_text)
        for alias in eligible
    }
    original_body = sum(units.values())
    accounting: dict[str, dict[str, int]] = {}
    if rule_version == REDUCTION_VERSION:
        for indices, representation in groups:
            tool_indices = {index for index in indices if messages[index].role == "tool"}
            if not tool_indices:
                continue
            eligible_indices = tool_indices.intersection(envelopes)
            row = accounting.setdefault(
                representation,
                dict(
                    eligible_groups=0,
                    blocked_groups=0,
                    eligible_tool_messages=0,
                    blocked_tool_messages=0,
                    eligible_body_units=0,
                    blocked_body_units=0,
                ),
            )
            row["eligible_groups"] += bool(eligible_indices)
            row["blocked_groups"] += bool(tool_indices - eligible_indices)
            row["eligible_tool_messages"] += len(eligible_indices)
            row["blocked_tool_messages"] += len(tool_indices - eligible_indices)
            for entry in catalog.entries:
                if entry.source_index in tool_indices:
                    key = "eligible_body_units" if entry.alias in eligible else "blocked_body_units"
                    row[key] += visible_text_units(mapping[entry.identity].visible_text)
    budget = (original_body + 1) // 2
    rendered_bodies, log_folds = {}, {}
    if config.history_reduction == "structured_v1":
        for alias in eligible:
            source = source_map[by_alias[alias].source_id]
            if source.origin.get("tool_name") not in {"run_tests", "run_command"}:
                continue
            text, folds = fold_log_lines(mapping[by_alias[alias].identity].visible_text)
            if folds:
                rendered_bodies[alias] = text
                log_folds[alias] = folds
                units[alias] = visible_text_units(text)
    duplicate_of = {}
    chosen: set[str] = set()
    spent = 0

    def rounds(aliases: list[str], *, newest: bool = False, reverse: bool = False):
        groups: dict[int, list[str]] = {}
        for alias in aliases:
            groups.setdefault(by_alias[alias].source_index, []).append(alias)
        if reverse:
            groups = {index: list(reversed(values)) for index, values in groups.items()}
        for position in range(max((len(values) for values in groups.values()), default=0)):
            for index in sorted(groups, reverse=newest):
                if position < len(groups[index]):
                    yield groups[index][position]

    def fill(ordered, ceiling: int):
        nonlocal spent
        for alias in ordered:
            if alias in chosen or alias in duplicate_of or spent + units[alias] > ceiling:
                continue
            chosen.add(alias)
            spent += units[alias]

    if config.history_reduction == "none":
        chosen.update(eligible)
        spent = original_body
    elif config.history_reduction == "head_tail_v1":
        fill(rounds(eligible), budget * 4 // 5)
        fill(rounds(eligible, reverse=True), budget)
        fill(eligible, budget)
    else:
        seen = {}
        # Equal observations only: never replace old-version text with current-version text.
        for alias in reversed(eligible):
            fragment = mapping[by_alias[alias].identity]
            source = source_map[by_alias[alias].source_id]
            if fragment.version is None or fragment.path is None:
                continue
            key = (
                fragment.path,
                fragment.version,
                fragment.line_start,
                fragment.line_end,
                source.origin.get("start_offset"),
                fragment.start,
                fragment.end,
                fragment.visible_sha256,
            )
            if key in seen:
                duplicate_of[alias] = seen[key]
            else:
                seen[key] = alias
        first_by_source = {}
        for alias in eligible:
            first_by_source.setdefault(by_alias[alias].source_id, alias)
        priorities: dict[int, list[str]] = {0: [], 1: [], 2: []}
        for alias in eligible:
            fragment = mapping[by_alias[alias].identity]
            priority = (
                0
                if _parsed_failure_or_summary(fragment.visible_text)
                else 1
                if first_by_source[by_alias[alias].source_id] == alias
                else 2
            )
            priorities[priority].append(alias)
        for group_aliases in priorities.values():
            fill(rounds(group_aliases, newest=True), budget)
    for alias in eligible:
        source = source_map[by_alias[alias].source_id]
        reasons[alias] = (
            "retained"
            if alias in chosen
            else "duplicate_observation"
            if alias in duplicate_of
            else "omitted_failure_body"
            if source.origin.get("tool_success") is False
            or _parsed_failure(mapping[by_alias[alias].identity].visible_text)
            else "body_budget"
        )
    candidate = list(messages)
    for index, envelope in envelopes.items():
        aliases = [alias for alias in eligible if by_alias[alias].source_index == index]
        if all(alias in chosen and alias not in rendered_bodies for alias in aliases):
            continue
        pieces = []
        for alias in aliases:
            entry = by_alias[alias]
            fragment = mapping[entry.identity]
            piece = {
                "id": alias,
                "ref": entry.history_ref,
                "range": [fragment.start, fragment.end],
                "source_id": entry.source_id,
            }
            if alias in chosen:
                piece["text"] = rendered_bodies.get(alias, fragment.visible_text)
                if alias in log_folds:
                    piece["log_folds"] = log_folds[alias]
            else:
                piece["omitted"] = True
                piece["reason"] = reasons[alias]
                if alias in duplicate_of:
                    piece["duplicate_of"] = duplicate_of[alias]
            pieces.append(piece)
        reduced_output = {"fragments": pieces, "noncontiguous": True}
        # Older persisted command observations may still nest their protected shell.
        # Keep all metadata, replacing only the stream body, just as the batch path does.
        original_output = envelope["output"]
        if (
            envelope.get("tool_name") in {"run_tests", "run_command"}
            and isinstance(original_output, dict)
            and "output" in original_output
        ):
            reduced_output = {**original_output, "output": reduced_output}
        elif (
            isinstance(original_output, dict)
            and original_output.get("schema_version") == "patchloop.search-evidence.v1"
        ):
            reduced_output = {
                **{key: value for key, value in original_output.items() if key != "hits"},
                "hit_metadata": [
                    {key: value for key, value in hit.items() if key != "snippets"}
                    for hit in original_output.get("hits", [])
                ],
                **reduced_output,
            }
        candidate[index] = messages[index].model_copy(
            update={
                "content": json.dumps(
                    {
                        **envelope,
                        "output": reduced_output,
                        "history_reduced": True,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            }
        )
    ContextEngine._validate_tool_groups(candidate)
    original_units = projection_units(request, version="request_projection_v3")[0]
    candidate_units = projection_units(
        request.model_copy(update={"messages": tuple(candidate)}), version="request_projection_v3"
    )[0]
    kept = [
        entry.alias
        for entry in catalog.entries
        if entry.alias not in eligible or entry.alias in chosen
    ]
    data = dict(
        schema_version=rule_version,
        source_fingerprint=digest([m.model_dump(mode="json") for m in messages]),
        catalog_hash=catalog.catalog_hash,
        policy=config.history_reduction,
        body_budget_units=budget,
        original_body_units=original_body,
        retained_body_units=spent,
        kept_ids=kept,
        omitted_ids=[alias for alias in eligible if alias not in chosen],
        duplicate_of=duplicate_of,
        rendered_bodies=rendered_bodies,
        log_folds=log_folds,
        continuation_accounting=accounting,
        changed_tool_message_count=(
            sum(
                candidate[i] != message
                for i, message in enumerate(messages)
                if message.role == "tool"
            )
            if rule_version == REDUCTION_VERSION
            else 0
        ),
        reasons=reasons,
        messages=candidate,
        original_units=original_units,
        candidate_units=candidate_units,
        first_changed_message=next((i for i, m in enumerate(candidate) if m != messages[i]), None),
    )
    plan = ReductionPlan(**data, plan_hash="")
    return plan.model_copy(
        update={"plan_hash": digest(plan.model_dump(mode="json", exclude={"plan_hash"}))}
    )
