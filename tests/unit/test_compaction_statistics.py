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


def test_fragment_protocol_separate_direct_capacity_and_replay():
    events = [
        *observed("old-tier-select", selected_tier="small"),
        *observed(
            "new-summary-1",
            prompt_version="fragment_compaction_v1",
            generation_mode="direct",
            published_estimated_units=900,
            allowed_estimated_units=4096,
        ),
        event(
            "context.layered_compression.completed",
            "new",
            compression_policy="tiered_summary_v1",
            prompt_version="fragment_compaction_v1",
        ),
    ]
    result = summarize(events)
    assert result == summarize(events + events)
    assert "totals" not in result
    new = result["by_protocol"]["fragment_compaction_v1"]
    assert new["totals"]["selection_requests_started"] == 0
    assert new["totals"]["summary_requests_started"] == 1
    assert new["totals"]["compactions_published"] == 1
    assert new["cycles"][0]["capacity_result"] == "no_overflow_observed"
    assert result["by_protocol"]["legacy_or_unattributed"]["totals"]["selections_completed"] == 1
    from benchmarks.compaction_statistics import protocol_totals

    assert protocol_totals(result)["fragment_compaction_v1"]["summary_requests_started"] == 1


def test_framework_reduction_recovery_and_read_counts_are_logical():
    version = {"prompt_version": "fragment_compaction_v1"}
    events = [
        event("context.trigger", "i", triggered=True, **version),
        event(
            "context.framework.prepared",
            "i",
            policy="structured_v1",
            original_units=200,
            reduced_units=120,
            original_body_units=100,
            retained_body_units=50,
            omitted_ids=["E000001"],
            reduction_version="history_reduction_v2",
            reduction_probe_gate="passed",
            changed_tool_message_count=1,
            continuation_accounting={"deepseek_reasoning_content": {"eligible_body_units": 100}},
            **version,
        ),
        event("context.history_reduction.completed", "i", **version),
        event("context.framework.recovered", "i", recovery_identity="frozen", **version),
        event(
            "tool.completed",
            "",
            call={"name": "read_history", "id": "read1"},
            result={"success": True, "output": json.dumps({"content": "中文", "offset": 0})},
            **version,
        ),
    ]
    result = summarize(events)
    assert result == summarize(events + events)
    metrics = result["framework_diagnostics"]
    assert metrics["triggers"] == metrics["reduction_attempts"] == metrics["reduction_commits"] == 1
    assert metrics["recoveries"] == metrics["read_history_calls"] == 1
    assert metrics["read_history_characters"] == 2
    assert metrics["omitted_body_units"] == 50
    row = metrics["reduction_lengths"][0]
    assert row["reduction_probe_gate"] == "passed"
    assert row["changed_tool_message_count"] == 1
    assert (
        row["continuation_accounting"]["deepseek_reasoning_content"]["eligible_body_units"] == 100
    )
    assert metrics["read_history"][0]["utf8_bytes"] == 6
    assert (
        result["by_protocol"]["fragment_compaction_v1"]["totals"]["summary_requests_started"] == 0
    )


def test_framework_post_publication_counts_real_steps_and_nullable_usage():
    from benchmarks.compaction_statistics import framework_continuation

    events = [
        event("context.history_reduction.completed", "epoch1", candidate_units=100, step_index=4),
        event(
            "model.completed",
            "ordinary1",
            step=4,
            usage={
                "input_tokens": 110,
                "input_tokens_reported": True,
                "output_tokens": 5,
                "output_tokens_reported": True,
                "cache_hit_tokens": 40,
                "cache_hit_tokens_source": "reported",
                "cost_usd": 0.01,
                "cost_status": "estimated",
            },
        ),
        event(
            "context.trigger", "epoch2", triggered=True, trigger_reason="C_threshold", step_index=5
        ),
        event(
            "context.layered_compression.completed",
            "epoch2",
            published_input_units=80,
            step_index=5,
        ),
        event("model.completed", "ordinary2", step=5, usage={}),
    ]
    events[0]["timestamp"] = "2026-10-11T00:00:00Z"
    events[2]["timestamp"] = "2026-10-11T00:00:09Z"
    rows = framework_continuation(events)
    assert rows == framework_continuation(events + events)
    assert rows[0]["ordinary_steps_completed"] == rows[1]["ordinary_steps_completed"] == 1
    assert rows[0]["next_trigger"]["elapsed_seconds"] == 9
    assert rows[1]["next_trigger"] is None
    usage = rows[0]["ordinary_requests"][0]
    assert usage["input_tokens"] == 110 and usage["cache_hit_tokens"] == 40
    assert usage["cost_usd"] == 0.01 and usage["reasoning_tokens"] is None
    assert rows[1]["ordinary_requests"][0]["input_tokens"] is None
    assert rows[1]["ordinary_requests"][0]["cost_usd"] is None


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
