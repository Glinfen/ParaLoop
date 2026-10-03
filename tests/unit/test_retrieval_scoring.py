"""Agent evidence must be both cited and visible in a successful tool result."""

from __future__ import annotations

import hashlib
import json

import pytest

from benchmarks.score_retrieval_agent import _digest, finalize, score_report
from patchloop.evaluation.retrieval_experiment import AgentGold, AgentTask
from patchloop.evaluation.retrieval_scoring import automatically_check, parse_answer
from patchloop.events import Event, EventLogger


def test_agent_evidence_requires_visible_source_and_safe_path(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    source = corpus / "feature.py"
    source.write_text("def feature():\n    return 1\n", encoding="utf-8")
    task = AgentTask(
        id="agent-1",
        repository_id="patchloop",
        revision="fixed",
        family_id="family",
        split="development",
        category="feature",
        language="en",
        prompt="Locate feature",
    )
    alternative = {
        "path": "feature.py",
        "start_line": 1,
        "end_line": 1,
        "text": "def feature():",
        "content_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }
    gold = AgentGold(
        id=task.id,
        required_evidence_groups=[{"alternatives": [alternative]}, {"alternatives": [alternative]}],
        claim_rubric="Explain the feature",
        review_record="fixture",
    )
    trace = tmp_path / "trace.jsonl"
    EventLogger(trace).emit(
        Event(
            type="tool.completed",
            task_id=task.id,
            data={
                "call": {"id": "read", "name": "read_file", "arguments": {"path": "feature.py"}},
                "result": {"success": True, "output": "1: def feature():\n2:     return 1"},
            },
        )
    )
    answer = parse_answer(
        '{"findings":[{"claim":"found","evidence_refs":'
        '[{"path":"feature.py","start_line":1,"end_line":1}]}],'
        '"uncertainties":[],"answer_status":"done"}'
    )
    assert answer is not None
    checked = automatically_check(task, gold, corpus, answer, trace)
    assert checked["all_groups_visible_and_cited"] is True
    assert checked["invalid_refs"] == []
    EventLogger(trace).emit(
        Event(
            type="tool.completed",
            task_id=task.id,
            data={
                "call": {"name": "read_file", "arguments": {"path": "feature.py"}},
                "result": {"success": False, "error_kind": "budget_exceeded", "output": "limit"},
            },
        )
    )
    assert automatically_check(task, gold, corpus, answer, trace)["tool_budget_exceeded"]

    bad = parse_answer(
        '{"findings":[{"claim":"found","evidence_refs":'
        '[{"path":"../private-gold.json","start_line":1,"end_line":1}]}],'
        '"uncertainties":[],"answer_status":"done"}'
    )
    checked = automatically_check(task, gold, corpus, bad, trace)
    assert checked["all_groups_visible_and_cited"] is False
    assert len(checked["invalid_refs"]) == 1
    EventLogger(trace).emit(
        Event(
            type="context.tool_batch",
            task_id=task.id,
            data={
                "presentations": [
                    {
                        "tool_call_id": "read",
                        "content": json.dumps(
                            {"history_ref": "history:h-" + "a" * 64, "output_truncated": True}
                        ),
                    }
                ]
            },
        )
    )
    assert not automatically_check(task, gold, corpus, answer, trace)[
        "all_groups_visible_and_cited"
    ]


def test_malformed_or_unseen_answer_cannot_pass(tmp_path):
    assert parse_answer("not JSON") is None


def test_answer_parser_accepts_only_schema_valid_json_at_the_end():
    answer = (
        '{"findings":[{"claim":"found","evidence_refs":'
        '[{"path":"feature.py","start_line":1,"end_line":1}]}],'
        '"uncertainties":[],"answer_status":"done"}'
    )
    assert parse_answer("Analysis of inspected source.\n" + answer) == parse_answer(answer)
    assert parse_answer("Analysis of inspected source.\n" + answer + "\nMore prose") is None
    assert parse_answer('Analysis.\n{"answer_status":"done"}') is None


def test_answer_parser_accepts_final_schema_valid_json_fence():
    answer = (
        '{"findings":[{"claim":"found","evidence_refs":'
        '[{"path":"feature.py","start_line":1,"end_line":1}]}],'
        '"uncertainties":[],"answer_status":"done"}'
    )
    fenced = "Analysis of inspected source.\n```json\n" + answer + "\n```"
    assert parse_answer(fenced) == parse_answer(answer)
    assert parse_answer(fenced + "\nMore prose") is None
    assert parse_answer('Analysis.\n```json\n{"answer_status":"done"}\n```') is None


def test_blind_review_requires_complete_agent_judgment(tmp_path):
    immutable = {
        "blind_id": "case-001",
        "required_evidence_groups": [{"alternatives": []}, {"alternatives": []}],
        "automatic_check": {"all_groups_visible_and_cited": True},
    }
    case = {
        **immutable,
        "review": {
            "group_satisfied": [None, None],
            "claims_supported": None,
            "false_certain_claim": None,
            "comments": "",
        },
    }
    mapping = {
        "protocol": "patchloop.retrieval-blind-review.v1",
        "cases": {
            "case-001": {
                "task_id": "agent-1",
                "repository_id": "patchloop",
                "repeat": 1,
                "arm": "A",
                "status": "completed",
                "usage_known": True,
                "cost_usd": 0.1,
                "state_directory": "fixture",
                "immutable_sha256": _digest(immutable),
            }
        },
    }
    packet_path = tmp_path / "blind-review.json"
    key_path = tmp_path / "blind-key.json"
    packet_path.write_text(
        json.dumps({"protocol": mapping["protocol"], "cases": [case]}), encoding="utf-8"
    )
    mapping["source_packet_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
    key_path.write_text(json.dumps(mapping), encoding="utf-8")
    provenance_path = tmp_path / "blind-review-provenance.json"
    provenance = {
        "protocol": "patchloop.retrieval-agent-blind-review.v1",
        "status": "agent_reviewed",
        "reviewer": "agent:judge",
        "reviewer_session": "fresh-judge",
        "reviewed_at": "2026-09-27",
        "key_access": False,
        "access_audit": "self_reported",
        "source_packet_sha256": mapping["source_packet_sha256"],
        "reviewed_packet_sha256": hashlib.sha256(packet_path.read_bytes()).hexdigest(),
        "unresolved_cases": [],
    }
    provenance_path.write_text(json.dumps(provenance), encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete"):
        finalize(tmp_path)
    case["review"].update(
        group_satisfied=[True, True],
        claims_supported=True,
        false_certain_claim=False,
        comments="Both cited groups and the conclusion match the visible evidence.",
    )
    packet_path.write_text(
        json.dumps({"protocol": mapping["protocol"], "cases": [case]}), encoding="utf-8"
    )
    provenance["reviewed_packet_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
    provenance_path.write_text(json.dumps(provenance), encoding="utf-8")
    scores = finalize(tmp_path)
    assert json.loads(scores.read_text(encoding="utf-8"))["success"] is True


def test_development_selection_uses_complete_pairs(tmp_path):
    schedule = [{"task_id": f"task-{number}", "arms": ["A", "B"]} for number in range(6)]
    (tmp_path / "configuration.json").write_text(
        json.dumps({"stage": "development", "schedule": schedule}), encoding="utf-8"
    )
    rows = [
        {
            "task_id": f"task-{number}",
            "repository_id": "patchloop",
            "repeat": 1,
            "arm": arm,
            "success": arm == "B" and number == 0,
            "false_certain_claim": False,
            "usage_known": True,
            "cost_usd": 0.1,
            "input_tokens": 100,
            "elapsed_ms": 100,
        }
        for number in range(6)
        for arm in ("A", "B")
    ]
    (tmp_path / "scores.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows), encoding="utf-8"
    )
    result = json.loads(score_report(tmp_path).read_text(encoding="utf-8"))
    assert result["batch_status"] == "complete"
    assert result["selected_contrast"] == "A_B"


def test_holdout_bootstraps_by_twelve_tasks(tmp_path):
    schedule = [
        {"task_id": f"task-{number}", "repeat": repeat, "arms": ["A", "B"]}
        for number in range(12)
        for repeat in (1, 2)
    ]
    (tmp_path / "configuration.json").write_text(
        json.dumps({"stage": "holdout", "schedule": schedule}), encoding="utf-8"
    )
    rows = [
        {
            "task_id": f"task-{number}",
            "repository_id": ("patchloop", "requests", "django")[number % 3],
            "repeat": repeat,
            "arm": arm,
            "success": True,
            "false_certain_claim": False,
            "usage_known": True,
            "cost_usd": 0.1,
            "input_tokens": 100,
            "elapsed_ms": 100,
        }
        for number in range(12)
        for repeat in (1, 2)
        for arm in ("A", "B")
    ]
    (tmp_path / "scores.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows), encoding="utf-8"
    )
    result = json.loads(score_report(tmp_path).read_text(encoding="utf-8"))
    assert result["independent_tasks"] == 12
    assert result["paired_attempts"] == 24
    assert result["paired_success_difference_ci95"] == [0.0, 0.0]
    assert result["decision"] == "targeted_followup_or_defer"


@pytest.mark.parametrize(
    "reason,category,reliable,stop",
    [
        ("summary_repair_exhausted", "internal", False, True),
        ("summary_schema_invalid", "internal", False, True),
        ("repair_budget_unavailable", "resource", True, False),
        ("mandatory_context_overflow", "unknown", None, False),
        ("compression_usage_unknown", "unknown_usage", None, False),
    ],
)
def test_shared_assessment_does_not_confuse_scorable_and_reliable(
    tmp_path, reason, category, reliable, stop
):
    from patchloop.domain import Task
    from patchloop.evaluation.retrieval_scoring import assess_trial, stage_assessment
    from patchloop.events import Event, EventLogger

    trace = tmp_path / "trace.jsonl"
    EventLogger(trace).emit(
        Event(
            type="context.compression.failed",
            task_id="fixture",
            data={"reason_code": reason, "source_fingerprint": "source"},
        )
    )
    result = Task(goal="fixture", repository=str(tmp_path))
    a = assess_trial(result, trace)
    assert (a.failure_category, a.runtime_reliability_ok, a.stop_batch) == (
        category,
        reliable,
        stop,
    )
    row = {"identity": "one", "arm": "A", "assessment": a.model_dump()}
    assert not stage_assessment([row], ["one", "two"])["stage_gate"]
    assert not stage_assessment([row, row], ["one"])["schedule_complete"]
    assert assess_trial(result, trace, receipts_complete=False).runtime_reliability_ok is None


@pytest.mark.parametrize("cost_status,attempts", [("unknown", 0), ("estimated", 1)])
def test_unknown_usage_takes_precedence_over_missing_receipts(tmp_path, cost_status, attempts):
    from patchloop.domain import Task, TaskReport
    from patchloop.evaluation.retrieval_scoring import assess_trial

    task = Task(
        goal="fixture",
        repository=str(tmp_path),
        status="running",
        runtime_condition="paused",
        report=TaskReport(
            summary="truncated", cost_status=cost_status, unknown_usage_attempts=attempts
        ),
    )
    assessment = assess_trial(task, tmp_path / "missing.jsonl", receipts_complete=False)
    assert assessment.failure_category == "unknown_usage"
    assert assessment.runtime_reliability_ok is None


def test_repaired_validation_requires_matching_publication(tmp_path):
    from patchloop.domain import Task
    from patchloop.evaluation.retrieval_scoring import assess_trial
    from patchloop.events import Event, EventLogger

    trace = tmp_path / "trace.jsonl"
    logger = EventLogger(trace)
    result = Task(goal="fixture", repository=str(tmp_path))
    logger.emit(
        Event(
            type="context.compression.validation",
            task_id=result.id,
            data={"reason_code": "summary_capacity_exceeded", "source_fingerprint": "original"},
        )
    )
    assert assess_trial(result, trace).reason_code == "unresolved_compression"
    logger.emit(
        Event(
            type="context.layered_compression.completed",
            task_id=result.id,
            data={"source_fingerprint": "different"},
        )
    )
    assert assess_trial(result, trace).reason_code == "unresolved_compression"
