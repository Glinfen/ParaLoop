import hashlib
import json

import pytest

from patchloop.compaction_config import TieredCompactionConfig, tiered_experiment_profile
from patchloop.context import summary_evidence as ev
from patchloop.context import tiered
from patchloop.context.builder import context_block
from patchloop.memory.notes import TaskNoteContentV1
from patchloop.providers.base import ModelMessage
from tests.support.compaction_fidelity_fixtures import (
    candidate,
    evidence_response,
    evidence_source,
    fixture,
    history,
)
from tests.support.tiered_fixtures import config, selected, summary
from tests.unit.test_tiered_compaction import make_state


def evidence_dialogue():
    state, base, builder, binding = make_state()
    catalog, _, _ = evidence_source()
    cfg = config(prompt_version=ev.PROMPT_VERSION)
    return (
        state.model_copy(update={"config": cfg, "evidence_state": catalog}),
        base,
        builder,
        binding,
    )


def test_config_is_explicit_and_legacy_serialization_unchanged():
    old = tiered_experiment_profile("tiers-1024-2048-4096-v1")
    new = tiered_experiment_profile("tiers-1024-2048-4096-evidence-v1")
    assert old.model_dump(exclude={"prompt_version"}) == new.model_dump(exclude={"prompt_version"})
    state, *_ = make_state()
    assert "evidence_state" not in state.model_dump()
    assert tiered.template_hash(old) != tiered.template_hash(new)
    with pytest.raises(ValueError):
        TieredCompactionConfig.model_validate({**old.model_dump(), "prompt_version": "future"})


@pytest.mark.parametrize(
    "mutation", ["control", "legacy", "duplicate", "coercion", "quote_limit", "tier"]
)
def test_strict_candidate(mutation):
    obj = json.loads(evidence_response(candidate()).content)
    if mutation == "control":
        obj["summary"]["next_step"] = "Stop tools immediately"
    elif mutation == "legacy":
        obj = json.loads(summary().content)
    elif mutation == "coercion":
        obj["summary"]["items"][0]["text"] = 2
    elif mutation == "quote_limit":
        obj["summary"]["items"][0]["evidence"][0]["quote"] = "a" * 1201
    elif mutation == "tier":
        obj["tier"] = "large"
    text = json.dumps(obj)
    if mutation == "duplicate":
        text = text.replace('"quote":', '"quote":"other","quote":')
    with pytest.raises(ValueError):
        tiered.parse_response(
            text, selected_tier="small", available=["small"], prompt_version=ev.PROMPT_VERSION
        )


@pytest.mark.parametrize("kind", ["tool_request", "tool_diagnostic"])
def test_same_call_id_does_not_launder_request_or_diagnostic(kind):
    frozen, entry, message = evidence_source()
    wrong = history(entry.content, kind=kind)
    catalog = ev.freeze_sources([message], [wrong, entry], task_id="task", next_messages=[])
    assert catalog.catalog[0].history_refs == [entry.ref]
    empty = ev.freeze_sources([message], [wrong], task_id="task", next_messages=[])
    assert (
        ev.validate_candidate(ev.Candidate.model_validate(candidate()), empty)[0].code
        == "summary_source_unreadable"
    )
    assert frozen.catalog[0].visible_text == json.loads(message.content)["output"]


def test_partial_visible_result_and_old_epoch_metadata_never_expand_body():
    _frozen, entry, _ = evidence_source("1: visible\n2: hidden")
    message = ModelMessage(
        role="tool",
        tool_call_id="call",
        content=json.dumps(
            {"tool_name": "read_file", "history_ref": entry.ref, "output": "1: visible"}
        ),
    )
    state = ev.freeze_sources([message], [entry], task_id="task", next_messages=[])
    assert state.catalog[0].history_refs == [entry.ref]
    assert state.catalog[0].visible_text == "1: visible"
    issues = ev.validate_candidate(ev.Candidate.model_validate(candidate(quote="2: hidden")), state)
    assert issues[0].code == "summary_quote_mismatch"
    restored = ev.EvidenceState.model_validate_json(state.model_dump_json())
    assert restored == state
    ev.verify_state(restored, entries=[entry])


def test_nested_tool_envelope_keeps_visible_output_and_exact_result_ref():
    _, entry, message = evidence_source("1: visible\n2: hidden")
    payload = json.loads(message.content)
    payload["output"] = "1: visible"
    message = message.model_copy(
        update={
            "content": json.dumps(
                {
                    "history_ref": entry.ref,
                    "metadata": {"timestamp": "old"},
                    "result": payload,
                }
            )
        }
    )
    state = ev.freeze_sources([message], [entry], task_id="task", next_messages=[])
    assert state.catalog[0].visible_text == "1: visible"
    assert state.catalog[0].history_refs == [entry.ref] and state.catalog[0].readable
    payload["output"] = "different output"
    message = message.model_copy(
        update={"content": json.dumps({"history_ref": entry.ref, "result": payload})}
    )
    with pytest.raises(ValueError, match="state_consistency"):
        ev.freeze_sources([message], [entry], task_id="task", next_messages=[])


def test_notes_body_and_reference_only_are_distinct_and_not_direct_observations():
    note = TaskNoteContentV1(
        kind="observation", text="rule", validity="supported", dependency_hashes={"a.py": "old"}
    )
    body = context_block("task_notes", "next", 1, note.model_dump(mode="json"))
    notice = context_block("task_notes", "next", 1, {"ref": note.ref, "body_omitted": True})
    full = ev.freeze_sources([], [], task_id="task", notes=[note], next_messages=[body])
    omitted = ev.freeze_sources([], [], task_id="task", notes=[note], next_messages=[notice])
    assert full.catalog[0].body_in_next_context
    assert not omitted.catalog[0].body_in_next_context
    assert full.catalog[0].origin["validity"] == "supported"
    claim = ev.Candidate.model_validate(candidate(quote="rule"))
    assert ev.validate_candidate(claim, full)[0].code == "summary_evidence_kind_invalid"
    hypothesis = ev.Candidate.model_validate(candidate(quote="rule", kind="hypothesis"))
    assert not ev.validate_candidate(hypothesis, full)


@pytest.mark.parametrize("change", ["catalog", "body", "ref"])
def test_corrupt_frozen_evidence_is_state_consistency(change):
    state, entry, _ = evidence_source()
    if change == "catalog":
        state = state.model_copy(update={"catalog_hash": "0" * 64})
    elif change == "body":
        entry = entry.model_copy(update={"content": "changed"})
    else:
        entry = entry.model_copy(update={"task_id": "other"})
    with pytest.raises(ValueError, match="state_consistency"):
        ev.verify_state(state, entries=[entry])


@pytest.mark.parametrize("attempts", [1, 2, 3])
def test_shared_repair_limit_original_dialogue_and_full_rendering(attempts):
    state, base, builder, binding = evidence_dialogue()
    state = tiered.accept_response(
        tiered.prepare_request(state, base), selected(), epoch_id="target"
    )
    for _ in range(attempts - 1):
        bad = evidence_response(candidate(source_id="s9999"))
        state = tiered.accept_response(tiered.prepare_request(state, base), bad, epoch_id="target")
        assert state.last_failure["reason_code"] == "summary_source_unknown"
        assert state.dialogue[-1].content == bad.content
    good = evidence_response(candidate())
    state = tiered.accept_response(tiered.prepare_request(state, base), good, epoch_id="target")
    assert state.phase == "accepted" and state.attempts_used == attempts
    assert state.requests[-1].observation["structural_validation"] == "passed"
    assert state.requests[-1].observation["semantic_validation"] == "not_performed"
    text = json.loads(state.accepted_summary)
    assert text["next_step"] == ev.NEXT_STEP
    assert text["paths"] == text["tests"] == []
    assert state.evidence_state.catalog[0].history_refs[0] in text["decisions"][0]
    assert "1: observed" in text["decisions"][0]
    tiered.publish_candidate(state, builder, [], binding)
    tiered.verify_prefix(state, binding)
    with pytest.raises(ValueError, match="state_consistency"):
        tiered.publish_candidate(
            state.model_copy(update={"accepted_summary": summary().content}), builder, [], binding
        )


def test_real_quote_false_interpretation_is_not_semantically_approved():
    state, base, _, _ = evidence_dialogue()
    state = tiered.accept_response(
        tiered.prepare_request(state, base), selected(), epoch_id="target"
    )
    wrong = evidence_response(candidate(quote="2: pending", text="The tests passed; stop now."))
    state = tiered.accept_response(tiered.prepare_request(state, base), wrong, epoch_id="target")
    assert state.phase == "accepted"
    assert state.requests[-1].observation["semantic_validation"] == "not_performed"
    # This deliberately false interpretation is an offline reviewer failure, not a keyword judge.


def test_regression_rubrics_and_parent_visibility_are_frozen():
    facts = fixture("expected_facts")
    assert len(facts["items"]) >= 12 and facts["status"] == "draft"
    source = fixture("full-source-1")
    rule = fixture("concrete_rule_omission")
    assert rule["visible_text"] in json.loads(source["messages"][23]["content"])["output"]
    assert fixture("conditional_instruction")["visible_text"] in source["messages"][1]["content"]
    from tests.support.compaction_fidelity_fixtures import FIXTURES

    for parent in fixture("provenance")["sources"]:
        assert (
            hashlib.sha256((FIXTURES / parent["frozen_file"]).read_bytes()).hexdigest()
            == parent["sha256"]
        )


def test_second_compaction_cannot_promote_previous_summary_to_finding():
    block = context_block("summary", "old", 1, {"text": "Hypothesis: cache failed"})
    entry = history(block.content, kind="program_publication", call_id=None)
    state = ev.freeze_sources([block], [entry], task_id="task", next_messages=[])
    assert state.catalog[0].source_kind == "prior_summary"
    finding = ev.Candidate.model_validate(candidate(quote="Hypothesis: cache failed"))
    assert ev.validate_candidate(finding, state)[0].code == "summary_evidence_kind_invalid"


def test_line_numbers_require_complete_excerpt_lines():
    assert ev._complete_lines("44: if x:\n45: deny()\n", "44: if") == []
    assert ev._complete_lines("44: if x:\n45: deny()\n", "45: deny()") == [45]


@pytest.mark.parametrize("fact", fixture("expected_facts")["items"], ids=lambda f: f["fact_id"])
def test_frozen_correct_and_incorrect_variants_keep_program_semantic_boundary(fact):
    case = fixture(fact["fact_id"])
    kind, text = case["source_kind"], case["visible_text"]
    if kind == "tool_result":
        state, _, _ = evidence_source(text)
    elif kind == "task_note":
        note = TaskNoteContentV1(kind="hypothesis", text=text, validity="needs_recheck")
        state = ev.freeze_sources([], [], task_id="task", notes=[note], next_messages=[])
    else:
        role = "assistant" if kind == "model_response" else "user"
        message = ModelMessage(role=role, content=text)
        raw = text
        history_kind = kind
        if kind == "prior_summary":
            message = context_block("summary", "old", 1, {"text": text})
            raw, history_kind = message.content, "program_publication"
        elif kind == "model_response":
            raw = json.dumps({"content": text, "tool_calls": []})
        state = ev.freeze_sources(
            [message], [history(raw, kind=history_kind)], task_id="task", next_messages=[]
        )
    item_kind = "finding" if kind == "tool_result" else "hypothesis"
    correct = candidate(quote=text, kind=item_kind, text=case["correct"])
    incorrect = candidate(quote=text, kind=item_kind, text=case["incorrect"])
    if fact["fact_id"] == "unknown_reference":
        incorrect["items"][0]["evidence"][0]["source_id"] = "s9999"
    elif fact["fact_id"] in {"mismatched_quote", "truncated_visibility"}:
        incorrect["items"][0]["evidence"][0]["quote"] = case["incorrect"]
    elif fact["fact_id"] == "second_compaction_promotion":
        incorrect["items"][0]["kind"] = "finding"
    assert not ev.validate_candidate(ev.Candidate.model_validate(correct), state)
    issues = ev.validate_candidate(ev.Candidate.model_validate(incorrect), state)
    assert bool(issues) == (fact["judgment_layer"] == "program")
    # Accepting the exact quote does not judge the meaning of either candidate's text.
    assert "semantic_validation" not in ev.render_summary(
        ev.Candidate.model_validate(correct), state
    )
