import json

import pytest

from benchmarks.working_result_report import report, sha
from patchloop.domain import ErrorKind, Task, TaskReport, TaskStatus


def fixture(tmp_path, *, capacity=False, unknown=False, internal=False):
    answer = json.dumps(
        {
            "findings": [{"claim": "A useful partial finding", "evidence_refs": []}],
            "uncertainties": ["Missing relation"],
            "answer_status": "partial",
        }
    )
    task = Task(
        id="sample",
        goal="Inspect",
        repository=str(tmp_path),
        status=TaskStatus.RUNNING if capacity else TaskStatus.COMPLETED,
        report=TaskReport(summary=answer),
    )
    if internal:
        task.report.termination_kind = ErrorKind.STATE_CONSISTENCY
    row = {
        "identity": task.id,
        "mode": "task_continuation",
        "passed": True,
        "task_status": task.status.value,
        "report": task.report.model_dump(mode="json"),
        "usage_known": not unknown,
        "cost_cny": "0.1",
        "api_requests": 1,
    }
    if capacity:
        row["control_outcome"] = "capacity_limited"
    directory = tmp_path / task.id
    (directory / "state").mkdir(parents=True)
    (directory / "state/trace.jsonl").write_text("", encoding="utf-8")
    (directory / "task-result.json").write_text(task.model_dump_json(), encoding="utf-8")
    (directory / "receipt.json").write_text(
        json.dumps(
            {
                "usage_unknown": unknown,
                "cost_cny": "0.1",
                "requests": [{"state": "reserved" if unknown else "settled"}],
            }
        ),
        encoding="utf-8",
    )
    path = tmp_path / "summary.json"
    path.write_text(json.dumps({"results": [row]}), encoding="utf-8")
    return path


@pytest.mark.parametrize("verdict", ["incorrect", "partial", "complete"])
def test_runtime_and_review_are_independent_and_sources_unchanged(tmp_path, verdict):
    path = fixture(tmp_path)
    before = sha(path)
    unreviewed = report([path])["rows"][0]
    assert unreviewed["semantic"]["status"] == "not_reviewed"
    assert unreviewed["engineering"]["status"] == "passed"
    assert unreviewed["references"]["status"] == "unknown"
    reviews = tmp_path / "reviews.json"
    reviews.write_text(
        json.dumps(
            [
                {
                    "identity": "sample",
                    "summary_sha256": before,
                    "status": verdict,
                    "reviewer": "fixture",
                    "method": "non_blind",
                    "reason": "Fixture rubric result",
                }
            ]
        ),
        encoding="utf-8",
    )
    result = report([path], reviews=reviews)
    assert result["rows"][0]["semantic"]["status"] == verdict
    assert result["rows"][0]["legacy_passed"] is True
    assert result["conclusions"]["engineering_delivery"]["status"] == "not_determined"
    assert sha(path) == before


@pytest.mark.parametrize("condition", ["capacity", "unknown", "internal"])
def test_stops_and_unknown_costs_are_not_semantic_verdicts(tmp_path, condition):
    path = fixture(tmp_path, **{condition: True})
    result = report([path])
    row = result["rows"][0]
    assert row["semantic"]["status"] == "not_reviewed"
    if condition == "capacity":
        assert row["stop_reason"] == "capacity_limited"
    elif condition == "unknown":
        assert row["cost_cny"] is None and result["unknown_cost_rows"] == 1
    else:
        assert row["engineering"]["status"] == "failed"


def test_duplicate_identity_and_stale_review_rejected(tmp_path):
    path = fixture(tmp_path)
    with pytest.raises(ValueError, match="duplicate"):
        report([path, path])
    reviews = tmp_path / "reviews.json"
    reviews.write_text(
        json.dumps(
            [
                {
                    "identity": "sample",
                    "summary_sha256": "0" * 64,
                    "status": "complete",
                    "reviewer": "fixture",
                    "method": "non_blind",
                    "reason": "old source",
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="different summary"):
        report([path], reviews=reviews)


def test_missing_or_unsettled_receipt_cannot_certify_runtime(tmp_path):
    path = fixture(tmp_path)
    (tmp_path / "sample/receipt.json").unlink()
    row = report([path])["rows"][0]
    assert row["engineering"]["status"] == "unknown"
    assert row["cost_cny"] is None


def test_unknown_cost_does_not_hide_a_known_runtime_failure(tmp_path):
    path = fixture(tmp_path, internal=True, unknown=True)
    row = report([path])["rows"][0]
    assert row["engineering"]["status"] == "failed"
    assert row["cost_cny"] is None
