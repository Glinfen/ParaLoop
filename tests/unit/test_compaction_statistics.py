import json

from benchmarks.compaction_statistics import from_traces, summarize


def event(kind, request, **data):
    return {"type": kind, "task_id": "task", "data": {"request_id": request, **data}}


def observed(request, **data):
    return [
        event("provider.attempt.started", request),
        event("context.compression.tiered_attempt", request, **data),
    ]


def test_counts_cycles_separately_from_repairs_and_unknown_capacity():
    events = [
        *observed("a-tier-select", selected_tier="medium"),
        *observed("a-summary-1", finish_reason="length"),
        *observed("a-summary-2", published_estimated_units=2682, allowed_estimated_units=2048),
        *observed("a-summary-3", published_estimated_units=2432, allowed_estimated_units=2048),
        *observed("b-tier-select", selected_tier="medium"),
        *observed("b-summary-1", finish_reason="length"),
        *observed("b-summary-2", finish_reason="length"),
        *observed("b-summary-3", failure={"reason_code": "tiered_protocol_invalid"}),
    ]
    result = summarize(events)
    assert result["totals"] == {
        "compaction_cycles_started": 2,
        "selection_requests_started": 2,
        "selections_completed": 2,
        "cycles_with_publication_overflow": 1,
        "selected_cycles_without_measurement": 1,
        "summary_requests_started": 6,
        "summary_attempts_measured": 2,
        "summary_attempts_over_limit": 2,
        "generation_truncations": 3,
        "compactions_published": 0,
    }
    assert result["cycles"][1]["capacity_result"] == "not_measured"
    # Restart/replay, transport retry and carried-forward logs cannot double count.
    assert summarize(events + events) == result


def test_multiple_epochs_in_one_task_and_success_after_overflow():
    events = [
        *observed("first-tier-select", selected_tier="small"),
        *observed("first-summary-1", published_estimated_units=1500, allowed_estimated_units=1024),
        *observed("first-summary-2", published_estimated_units=900, allowed_estimated_units=1024),
        event(
            "context.layered_compression.completed", "first", compression_policy="tiered_summary_v1"
        ),
        *observed("second-tier-select", selected_tier="large"),
        *observed("second-summary-1", published_estimated_units=4096, allowed_estimated_units=4096),
        event(
            "context.layered_compression.completed",
            "second",
            compression_policy="tiered_summary_v1",
        ),
    ]
    result = summarize(events)
    assert result["totals"]["selections_completed"] == 2
    assert result["totals"]["cycles_with_publication_overflow"] == 1
    assert result["totals"]["compactions_published"] == 2
    assert result["cycles"][1]["capacity_result"] == "no_overflow_observed"


def test_selection_failure_and_unrelated_requests_are_not_successful_selections():
    result = summarize(
        [
            *observed("bad-tier-select", finish_reason="length"),
            event("provider.attempt.started", "ordinary-agent-step"),
        ]
    )
    assert result["totals"]["selection_requests_started"] == 1
    assert result["totals"]["selections_completed"] == 0
    assert result["totals"]["summary_requests_started"] == 0


def test_same_trace_path_is_not_counted_twice(tmp_path):
    path = tmp_path / "trace.jsonl"
    path.write_text(json.dumps(event("provider.attempt.started", "one-tier-select")) + "\n")
    assert from_traces([path, path])["totals"]["selection_requests_started"] == 1


def test_window_statistics_unsent_and_unknown_usage_remain_distinct():
    events = [
        *observed(
            "v2-tier-select",
            selected_tier="small",
            max_output_tokens=65536,
            admission={"estimated_input_tokens": 10000, "continuation_estimated_units": 2000},
            usage={"output_tokens": 0, "output_tokens_reported": False},
        ),
        event(
            "context.compression.failed",
            "v2",
            reason_code="tiered_dialogue_overflow",
            last_failure={
                "rejected_request_id": "v2-summary-1",
                "admission": {
                    "estimated_input_tokens": 70000,
                    "failed_constraints": ["request_input_limit"],
                },
            },
        ),
    ]
    result = summarize(events)
    assert summarize(events + events) == result
    assert result["totals"]["summary_requests_started"] == 0
    diagnostic = result["window_diagnostics"]
    assert diagnostic["requests_rejected_by_W_or_M"] == 1
    request = diagnostic["requests"][0]
    assert request["requested_G"] == 65536
    assert request["output_tokens"] is None and request["reasoning_tokens"] is None
    assert request["published_summary_units"] is None


def test_first_post_publication_request_failure_is_not_unknown():
    events = [
        event(
            "context.layered_compression.completed",
            "v2",
            compression_policy="tiered_summary_v1",
            window_budget={"B": 40000, "W": 60480, "G": 65536},
        ),
        event("context.admission", "next", purpose="agent_step", fits=True),
        event("provider.attempt.failed", "next"),
    ]
    report = summarize(events)
    assert (
        report["window_diagnostics"]["publications"][0]["first_ordinary_request_succeeded"] is False
    )
    assert summarize(events + events) == report
