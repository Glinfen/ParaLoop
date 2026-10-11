import json

from patchloop.evaluation.retrieval_scoring import draft_reference_feedback


def observation_events(*, committed=True):
    source = {"path": "src/store.py", "code_scopes": [
        {"symbol": "store.RealStore", "start_line": 1, "end_line": 10},
        {"symbol": "store.RealStore.save", "start_line": 3, "end_line": 6},
    ]}
    return [
        {"type": "tool.completed", "task_id": "task", "data": {
            "call": {"id": "read", "name": "read_file"},
            "result": {"success": True, "output": "RAW CONTENT MUST NOT BE USED"},
        }},
        {"type": "retrieval.request_projection", "data": {
            "request_id": "request", "input_fingerprint": "digest",
            "presentations": [{"tool_call_id": "read", "content": json.dumps({
                "source": source, "output": [
                    {"line": 2, "text": "    FLAG = True"},
                    {"line": 3, "text": "    def save(self):"},
                    {"line": 4, "text": "        return self.FLAG"},
                ],
            })}],
        }},
        {"type": "retrieval.response_committed", "data": {
            "request_id": "request", "input_fingerprint": "digest" if committed else "other",
        }},
    ]


def answer(symbol="RealStore.save", path="src/store.py", line=3):
    return json.dumps({"findings": [{"claim": "This claim is deliberately not checked.",
        "evidence_refs": [{"path": path, "start_line": line, "end_line": line,
                           "symbol": symbol}]}], "uncertainties": [], "answer_status": "answered"})


def test_reference_feedback_uses_committed_visible_scope_without_opening_files(monkeypatch):
    from pathlib import Path

    def forbidden(*args, **kwargs):
        raise AssertionError("reference feedback must not read files")

    monkeypatch.setattr(Path, "read_text", forbidden)
    report = draft_reference_feedback(answer("InventedStore.save"), observation_events())
    assert report["issue_count"] == 1
    assert report["issues"][0]["code"] == "symbol_not_in_observed_scope"
    assert "store.RealStore.save" in report["issues"][0]["observed_scopes"]
    assert report["semantic_validation"] == "not_performed"
    assert draft_reference_feedback(answer(), observation_events())["issue_count"] == 0
    assert draft_reference_feedback(answer("RealStore.FLAG", line=2), observation_events())[
        "issue_count"
    ] == 0


def test_unknown_observation_is_not_a_missing_file_verdict_and_not_raw_history():
    report = draft_reference_feedback(answer(), observation_events(committed=False))
    assert report["issues"][0]["code"] == "path_not_in_observed_reads"
    assert draft_reference_feedback(answer(line=7), observation_events())["issues"][0][
        "code"
    ] == "range_not_in_observed_reads"
    assert draft_reference_feedback("not the answer JSON", observation_events())["issues"][0][
        "code"
    ] == "answer_format"


def test_feedback_bounds_diagnostics_and_keeps_the_actual_issue_count():
    value = json.loads(answer(path="unknown.py"))
    value["findings"] *= 12
    report = draft_reference_feedback(json.dumps(value), observation_events())
    assert report["issue_count"] == 12
    assert len(report["issues"]) == 8
    assert report["issues_omitted"] == 4
