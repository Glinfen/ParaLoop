"""Offline artifact and explicitly authorized review gates for paired experiments.

Rubrics and reviews never enter Runtime or Provider inputs.
"""

from benchmarks.post_stability_common import read, ref, verified_ref
from patchloop.context.builder import context_block, parse_context_block
from patchloop.evaluation.swebench import write_json

REVISION = "compaction-fidelity-v1"
AGENT_REVISION = "compaction-fidelity-agent-v1"
AGENT_REVIEW_FIX_REVISION = "compaction-fidelity-agent-v2"
REVISIONS = frozenset({REVISION, AGENT_REVISION, AGENT_REVIEW_FIX_REVISION})
PROFILES = {"A": "tiers-1024-2048-4096-v1", "B": "tiers-1024-2048-4096-evidence-v1"}
SCHEDULE = [(1, "A"), (1, "B"), (2, "B"), (2, "A")]
CONTROL_FAILURE_POLICY = "reviewed_A_semantic_failure_allows_next_diagnostic_only"
CONTROL_PROTOCOL_FAILURES = [
    "tiered_attempts_exhausted",
    "tiered_information_insufficient",
    "tiered_selection_invalid",
    "tiered_selection_truncated",
]


def diagnostic_can_continue(row, case):
    return bool(
        row.get("usage_known")
        and (
            row.get("passed")
            or (case.get("arm") == "A" and row.get("reason_code") in CONTROL_PROTOCOL_FAILURES)
        )
    )


def verify_schedule(lock):
    cases = lock["cases"]
    if (
        [(c.get("source_number"), c.get("arm")) for c in cases] != SCHEDULE
        or lock.get("schedule") != [c["identity"] for c in cases]
        or len(set(lock["schedule"])) != 4
        or lock.get("control_failure_policy") != CONTROL_FAILURE_POLICY
        or lock.get("maximum_stage_requests") != 16
        or lock.get("allowed_control_protocol_failures") != CONTROL_PROTOCOL_FAILURES
    ):
        raise ValueError("explicit paired schedule or control failure policy changed")
    for c in cases:
        if c.get("profile") != PROFILES[c["arm"]]:
            raise ValueError("paired arm profile mismatch")
    for number in (1, 2):
        pair = [c for c in cases if c["source_number"] == number]
        if (
            pair[0]["source"]["sha256"] != pair[1]["source"]["sha256"]
            or pair[0]["facts"]["sha256"] != pair[1]["facts"]["sha256"]
        ):
            raise ValueError("paired sources and facts must be identical")


def review_type(lock):
    if lock.get("revision") not in {
        AGENT_REVISION,
        AGENT_REVIEW_FIX_REVISION,
        "context-budget-window-v2",
    }:
        return "human"
    policy = lock.get("review_policy", {})
    if (
        policy.get("reviewer_type") != "agent"
        or policy.get("context_inheritance") != "none"
        or not policy.get("authorization_basis")
    ):
        raise ValueError("independent agent review requires an explicit frozen policy")
    return "agent"


def reviewer_matches(record, expected):
    return record.get("reviewer_type") == expected and (
        expected != "agent" or record.get("context_inheritance") == "none"
    )


def verify_facts(root, case, *, reviewer_type="human"):
    facts = read(verified_ref(root, case["facts"]))
    if (
        facts.get("status") != "ready"
        or not reviewer_matches(facts, reviewer_type)
        or not facts.get("reviewer")
        or not facts.get("reviewed_at")
        or facts.get("source_sha256") != case["source"]["sha256"]
        or not facts.get("items")
    ):
        raise ValueError("confirmed canonical facts.json from the authorized reviewer required")
    seen = set()
    source = read(verified_ref(root, case["source"]))
    from patchloop.context.history import HistoryEntry
    from patchloop.context.summary_evidence import freeze_sources
    from patchloop.memory.notes import TaskNoteContentV1
    from patchloop.providers.base import ModelMessage

    if source.get("kind") == "runtime_frozen_evidence_v1":
        from patchloop.context.summary_evidence import EvidenceState, verify_state

        frozen = EvidenceState.model_validate(source["evidence_state"])
        verify_state(frozen)
        catalog = frozen.catalog
    else:
        catalog = freeze_sources(
            [ModelMessage.model_validate(m) for m in source["messages"]],
            [HistoryEntry.model_validate(e) for e in source["history"]],
            task_id=source["task"]["id"],
            next_messages=[],
            notes=[TaskNoteContentV1.model_validate(n) for n in source["notes"]],
        ).catalog
    for item in facts["items"]:
        if (
            not item.get("fact_id")
            or item["fact_id"] in seen
            or item.get("importance") not in {"critical", "useful"}
            or not item.get("source_refs")
            or not item.get("quote")
            or not item.get("allowed_locations")
            or not isinstance(item.get("must_preserve_conditions"), list)
            or not isinstance(item.get("forbidden_transformations"), list)
            or not item.get("expected_continuation")
        ):
            raise ValueError("incomplete or duplicate fact rubric")
        seen.add(item["fact_id"])
        if not any(
            item["quote"] in s.visible_text and set(item["source_refs"]) <= set(s.history_refs)
            for s in catalog
        ):
            raise ValueError("fact quote is not in the actually visible source")
    if "inspection" in case:
        inspection = read(verified_ref(root, case["inspection"]))
        if inspection.get("status") != "ready" or not reviewer_matches(inspection, reviewer_type):
            raise ValueError("inspection is a draft, not canonical fact approval")
    return facts


def export_artifacts(root, directory, case, lock_ref, checkpoint, state):
    evidence = state.evidence_state if state else None
    candidate = (
        evidence.accepted_candidate.model_dump(mode="json")
        if evidence and evidence.accepted_candidate
        else {"rendered_summary": state.accepted_summary if state else None}
    )
    if state and state.accepted_summary is None:
        candidate = {
            "status": "not_accepted",
            "raw_attempt_responses": [m.content for m in state.dialogue if m.role == "assistant"],
        }
    catalog = (
        evidence.model_dump(mode="json", include={"catalog", "catalog_hash", "projection_version"})
        if evidence
        else {"status": "not_applicable"}
    )
    validation = evidence.validation if evidence else {"evidence_validation": "not_applicable"}
    messages = checkpoint.messages
    if state and checkpoint.last_tiered_compaction and state.accepted_summary is not None:
        messages = [
            *state.layout.messages,
            context_block(
                "summary",
                state.layout.publication.epoch_id,
                1,
                {"text": state.accepted_summary},
            ),
        ]
    projection = {
        "messages": [m.model_dump(mode="json") for m in messages],
        "tools": [t.model_dump(mode="json") for t in checkpoint.tool_specifications],
        "layers": [
            {"message_index": i, "kind": (parse_context_block(m) or {}).get("kind", m.role)}
            for i, m in enumerate(messages)
        ],
        "epoch_committed": checkpoint.last_tiered_compaction is not None,
    }
    artifacts = {}
    for name, value in (
        ("candidate", candidate),
        ("source-catalog", catalog),
        ("validation", validation),
        ("next-context", projection),
    ):
        write_json(directory / f"{name}.json", value)
        artifacts[name] = ref(root, directory / f"{name}.json")
    review = {
        "status": "pending",
        "reviewer": None,
        "reviewer_type": None,
        "reviewed_at": None,
        "bindings": {
            "source": case["source"],
            "facts": case["facts"],
            "protocol_lock": lock_ref,
            **artifacts,
        },
        "items": [],
        "violations": [],
    }
    write_json(directory / "review.json", review)
    return artifacts


def export_runtime_artifacts(root, directory, lock_ref, checkpoint, result):
    intent = checkpoint.last_tiered_compaction or checkpoint.pending_context_compaction
    state = intent.tiered_state if intent else None
    source = {
        "kind": "runtime_frozen_evidence_v1",
        "source_fingerprint": intent.source_fingerprint if intent else None,
        "evidence_state": state.evidence_state.model_dump(mode="json")
        if state and state.evidence_state
        else None,
    }
    write_json(directory / "source.json", source)
    write_json(
        directory / "facts.json",
        {
            "status": "pending",
            "reviewer": None,
            "reviewer_type": None,
            "reviewed_at": None,
            "source_sha256": ref(root, directory / "source.json")["sha256"],
            "items": [],
            "instruction": "Review this Runtime source and final answer independently of D1.",
        },
    )
    write_json(directory / "task-result.json", result.model_dump(mode="json"))
    return export_artifacts(
        root,
        directory,
        {
            "source": ref(root, directory / "source.json"),
            "facts": ref(root, directory / "facts.json"),
        },
        lock_ref,
        checkpoint,
        state,
    )


def verify_review(root, path, row, case, lock_ref, *, allow_failed=False):
    review = read(path)
    reviewer_type = review_type(read(verified_ref(root, lock_ref)))
    facts = verify_facts(root, case, reviewer_type=reviewer_type)
    expected = {
        "source": case["source"],
        "facts": case["facts"],
        "protocol_lock": lock_ref,
        **row["artifacts"],
    }
    if review.get("bindings") != expected:
        raise ValueError("semantic review bindings are stale")
    for value in expected.values():
        verified_ref(root, value)
    if (
        not reviewer_matches(review, reviewer_type)
        or not review.get("reviewer")
        or not review.get("reviewed_at")
        or review.get("status") not in {"passed", "failed"}
    ):
        raise ValueError(f"{reviewer_type} semantic review has not been performed")
    if row.get("passed") is False and review["status"] != "failed":
        raise ValueError("an unpublished control has no passing next-context review")
    items = review.get("items", [])
    by_id = {i.get("fact_id"): i for i in items}
    if len(by_id) != len(items) or set(by_id) != {f["fact_id"] for f in facts["items"]}:
        raise ValueError("every necessary fact must be reviewed exactly once")
    context = read(verified_ref(root, row["artifacts"]["next-context"]))
    fact_refs = {f["fact_id"]: set(f["source_refs"]) for f in facts["items"]}
    for item in items:
        if (
            set(item) != {"fact_id", "retention", "locations", "support", "source_refs", "notes"}
            or item["retention"] not in {"kept", "partial", "missing", "deferred"}
            or item["support"] not in {"supported", "contradicted", "uncertain"}
            or not item["source_refs"]
            or not item["notes"]
            or not isinstance(item["locations"], list)
        ):
            raise ValueError("incomplete per-fact semantic review")
        if not set(item["source_refs"]) <= fact_refs[item["fact_id"]]:
            raise ValueError("review cites sources outside the frozen fact")
        if item["retention"] in {"kept", "partial"} and not item["locations"]:
            raise ValueError("retained fact needs a next-context location")
        for loc in item["locations"]:
            if (
                type(loc.get("message_index")) is not int
                or not 0 <= loc["message_index"] < len(context["messages"])
                or not loc.get("field")
            ):
                raise ValueError("invalid next-context location")
            value = context["messages"][loc["message_index"]]
            try:
                if not loc["field"].startswith("/"):
                    raise ValueError("field must be a JSON pointer")
                for key in loc["field"][1:].split("/"):
                    if isinstance(value, str):
                        import json

                        value = json.loads(value)
                    key = key.replace("~1", "/").replace("~0", "~")
                    value = value[int(key)] if isinstance(value, list) else value[key]
            except (KeyError, ValueError, TypeError, IndexError) as exc:
                raise ValueError("review field is absent from next-context") from exc
    violations = review.get("violations")
    if not isinstance(violations, list) or any(
        v.get("severity") not in {"critical", "useful"}
        or not v.get("text")
        or not v.get("source_refs")
        or not v.get("notes")
        for v in violations
    ):
        raise ValueError("violation severity, source and original text required")
    passed = all(
        by_id[f["fact_id"]]["retention"] == "kept" and by_id[f["fact_id"]]["support"] == "supported"
        for f in facts["items"]
        if f["importance"] == "critical"
    )
    passed = passed and not any(v["severity"] == "critical" for v in violations)
    # An unpublished control still contains the original history. Its retained
    # facts do not establish that a compressed next context was published.
    passed = passed and row.get("passed") is not False
    if (review["status"] == "passed") != passed or (not passed and not allow_failed):
        raise ValueError("critical semantic gate failed")
    return review


def verify_runtime_reviews(root, out, results, lock, lock_ref):
    if [r["identity"] for r in results] != lock["schedule"]:
        raise ValueError("complete paired diagnostic schedule required")
    reviewed = {}
    for row, case in zip(results, lock["cases"], strict=True):
        if not diagnostic_can_continue(row, case):
            raise ValueError("paired protocol or accounting failed")
        reviewed[(case["source_number"], case["arm"])] = verify_review(
            root,
            out / "D1" / row["identity"] / "review.json",
            row,
            case,
            lock_ref,
            allow_failed=case["arm"] == "A",
        )
    comparisons = {}
    for number in (1, 2):
        control = next(
            r
            for r, c in zip(results, lock["cases"], strict=True)
            if c["source_number"] == number and c["arm"] == "A"
        )
        if not control["passed"]:
            comparisons[str(number)] = "not_comparable; B checked against frozen rubric only"
            continue
        case = next(c for c in lock["cases"] if c["source_number"] == number)
        useful = {
            f["fact_id"]
            for f in verify_facts(root, case, reviewer_type=review_type(lock))["items"]
            if f["importance"] == "useful"
        }
        counts = {
            arm: sum(
                i["fact_id"] in useful and i["retention"] == "kept" and i["support"] == "supported"
                for i in reviewed[(number, arm)]["items"]
            )
            for arm in ("A", "B")
        }
        if counts["B"] < counts["A"]:
            raise ValueError("B useful retention is below paired A")
        comparisons[str(number)] = "B useful retention at least A"
    return {
        "semantic_review": "passed",
        "paired_quality": "case_only_not_success_rate",
        "comparisons": comparisons,
    }
