import json

import pytest

from patchloop.compaction_config import tiered_experiment_profile
from patchloop.context.reduction import (
    can_commit_reduction,
    needs_framework_compaction,
    visible_text_units,
)


@pytest.mark.parametrize("text", ["", "中文", 'a\n"\\', "😀" * 17])
def test_visible_units_follow_unicode_json_projection(text):
    raw = json.dumps(text, ensure_ascii=False).encode("utf-8")
    assert visible_text_units(text) == (len(raw) + 2) // 3


@pytest.mark.parametrize(
    "units,admitted,maintenance,expected",
    [
        (99, True, False, False),
        (100, True, False, True),
        (99, False, False, True),
        (100, True, True, False),
    ],
)
def test_framework_trigger_boundaries(units, admitted, maintenance, expected):
    assert (
        needs_framework_compaction(
            input_units=units,
            trigger_units=100,
            admission_fits=admitted,
            maintenance_only=maintenance,
        )
        is expected
    )


@pytest.mark.parametrize(
    "policy,units,expected",
    [
        ("below_trigger", 99, True),
        ("below_trigger", 100, False),
        ("below_recovery", 75, True),
        ("below_recovery", 76, False),
        ("always_summarize", 50, False),
    ],
)
def test_framework_recovery_boundaries_and_hard_gates(policy, units, expected):
    cfg = tiered_experiment_profile("fragment-framework-v1").model_copy(
        update={"after_reduction": policy}
    )
    args = dict(
        original_units=110,
        candidate_units=units,
        trigger_units=100,
        admission_fits=True,
        integrity_valid=True,
    )
    assert can_commit_reduction(cfg, **args) is expected
    for update in (
        {"admission_fits": False},
        {"integrity_valid": False},
        {"original_units": units},
    ):
        assert not can_commit_reduction(cfg, **{**args, **update})


def reduction_fixture(*, versions=("v1", "v1")):
    from patchloop.context.fragments import build_catalog
    from patchloop.context.history import content_hash
    from patchloop.context.summary_evidence import Source
    from patchloop.domain import ToolCall
    from patchloop.providers.base import ModelMessage, ProviderRequest

    calls = [
        ToolCall(id=f"call-{index}", name="read_file", arguments={"path": "a.py"})
        for index in range(len(versions))
    ]
    messages = [
        ModelMessage(role="user", content="keep original instruction"),
        ModelMessage(role="assistant", content="", tool_calls=calls),
    ]
    sources = []
    for index, version in enumerate(versions):
        text = "\n".join(f"line {row}: " + "中" * 180 for row in range(12))
        envelope = {
            "tool_name": "read_file",
            "call_id": calls[index].id,
            "success": False,
            "source": {"path": "a.py"},
            "output": text,
        }
        messages.append(
            ModelMessage(
                role="tool",
                tool_call_id=calls[index].id,
                content=json.dumps(envelope, ensure_ascii=False),
            )
        )
        sources.append(
            Source(
                source_id=f"s{index:04d}",
                source_index=index + 2,
                source_kind="tool_result",
                visible_text=text,
                visible_sha256=content_hash(text),
                history_refs=["history:h-" + "a" * 64],
                ref_hashes={"history:h-" + "a" * 64: "b" * 64},
                origin={"path": "a.py", "version": version, "start_line": 1, "tool_success": False},
                capture_incomplete=False,
                readable=True,
                body_in_next_context=False,
            )
        )
    request = ProviderRequest(
        request_id="r", task_id="task", step_index=0, purpose="agent_step", messages=tuple(messages)
    )
    catalog, fragments = build_catalog("task", sources)
    return request, catalog, fragments, sources


def test_bounded_read_page_is_not_reduced_a_second_time():
    from patchloop.context.fragments import build_catalog
    from patchloop.context.reduction import plan_reduction

    request, _, _, sources = reduction_fixture(versions=("v1", "v2"))
    sources[0] = sources[0].model_copy(update={"origin": {
        **sources[0].origin, "kind": "read_file", "tool_name": "read_file",
    }})
    catalog, fragments = build_catalog("task", sources)
    old = plan_reduction(request, tiered_experiment_profile("fragment-framework-practical-v4"),
                         catalog, fragments, sources)
    new = plan_reduction(request, tiered_experiment_profile("fragment-framework-practical-v5"),
                         catalog, fragments, sources)
    read_ids = {e.alias for e in catalog.entries if e.source_index == 2}
    assert read_ids.intersection(old.omitted_ids)
    assert read_ids <= set(new.kept_ids)
    assert all(new.reasons[alias] == "bounded_read_preserved" for alias in read_ids)
    assert new.messages[2] == request.messages[2]
    assert new.omitted_ids  # Other eligible observations still use the existing reducer.
    assert new.retained_body_units <= new.body_budget_units


def test_log_folding_is_contiguous_and_does_not_guess_status():
    from patchloop.context.reduction import fold_log_lines

    line = "same diagnostic observation, no status inferred\n"
    original = line * 8 + "different\n" + line * 8
    rendered, folds = fold_log_lines(original)
    assert [item["count"] for item in folds] == [8, 8]
    assert rendered.count(line.rstrip()) == 2
    assert "different\n" in rendered
    progress = "".join(f"download: {index}%\r" for index in range(20))
    shown, changes = fold_log_lines(progress)
    assert changes[0]["kind"] == "progress_refreshes"
    assert changes[0]["count"] == 20 and "download: 19%" in shown
    uncertain = "failed maybe\npassed maybe\nprogress almost done\nfailed maybe\n"
    assert fold_log_lines(uncertain) == (uncertain, [])
    assert fold_log_lines("job: 50%\rjob: 30%\r")[1] == []


def test_structured_log_budget_uses_folded_body_and_records_provenance():
    from patchloop.context.fragments import build_catalog
    from patchloop.context.history import content_hash
    from patchloop.context.reduction import plan_reduction

    request, _, _, sources = reduction_fixture(versions=("v1",))
    text = "repeated diagnostic observation without status inference\n" * 60
    original = sources[0]
    sources = [
        original.model_copy(
            update={
                "visible_text": text,
                "visible_sha256": content_hash(text),
                "origin": {**original.origin, "tool_name": "run_tests"},
            }
        )
    ]
    envelope = json.loads(request.messages[2].content)
    envelope.update(tool_name="run_tests", output=text, exit_code=1)
    messages = [
        *request.messages[:2],
        request.messages[2].model_copy(update={"content": json.dumps(envelope)}),
    ]
    request = request.model_copy(update={"messages": tuple(messages)})
    catalog, fragments = build_catalog("task", sources)
    config = tiered_experiment_profile("fragment-framework-v1")
    structured = plan_reduction(request, config, catalog, fragments, sources)
    baseline = plan_reduction(
        request,
        config.model_copy(update={"history_reduction": "head_tail_v1"}),
        catalog,
        fragments,
        sources,
    )
    assert structured.body_budget_units == baseline.body_budget_units
    assert structured.rendered_bodies and structured.log_folds
    assert not baseline.rendered_bodies
    assert structured.retained_body_units <= structured.body_budget_units
    output = json.loads(structured.messages[2].content)
    assert output["exit_code"] == 1
    for piece in output["output"]["fragments"]:
        if "text" in piece and piece["id"] in structured.log_folds:
            assert piece["log_folds"] == structured.log_folds[piece["id"]]
            assert piece["text"] == structured.rendered_bodies[piece["id"]]


@pytest.mark.parametrize("same_version", [True, False])
def test_search_overlap_merges_only_verified_same_version_lines(tmp_path, same_version):
    from patchloop.context.fragments import build_catalog, freeze_fragment_sources
    from patchloop.context.history import content_hash
    from patchloop.context.reduction import plan_reduction
    from patchloop.domain import Task, ToolCall
    from patchloop.persistence import SQLiteStore
    from patchloop.providers.base import ModelMessage, ProviderRequest

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="search overlap", repository=str(tmp_path)))
    lines = [f"line {index} " + "x" * 100 for index in range(4)]
    calls = [ToolCall(id=f"search-{i}", name="search_code", arguments={}) for i in range(2)]
    messages = [ModelMessage(role="assistant", content="", tool_calls=calls)]
    for index, call in enumerate(calls):
        text = "\n".join(lines[index : index + 3])
        body = {
            "schema_version": "patchloop.search-evidence.v1",
            "status": "ok",
            "coverage": {"complete_python_parse": False},
            "hits": [
                {
                    "symbol_id": "symbol",
                    "path": "a.py",
                    "source_digest": "v1" if same_version or index == 0 else "v2",
                    "snippets": [
                        {
                            "text": text,
                            "start_line": index + 1,
                            "end_line": index + 3,
                            "content_sha256": content_hash(text),
                            "last_line_complete": True,
                        }
                    ],
                }
            ],
        }
        saved = {
            "call_id": call.id,
            "tool_name": call.name,
            "success": True,
            "output": json.dumps(body),
        }
        entry = store.append_history(
            task.id,
            source_key=call.id,
            kind="tool_result",
            call_id=call.id,
            content=json.dumps(saved),
        )
        messages.append(
            ModelMessage(
                role="tool",
                tool_call_id=call.id,
                content=json.dumps(
                    {
                        **saved,
                        "output": body,
                        "history_ref": entry.ref,
                    }
                ),
            )
        )
    sources = freeze_fragment_sources(messages, store.list_task_history(task.id), task_id=task.id)
    assert all(not item.capture_incomplete for item in sources if item.source_kind == "tool_result")
    catalog, fragments = build_catalog(task.id, sources)
    request = ProviderRequest(
        request_id="r",
        task_id=task.id,
        step_index=0,
        purpose="agent_step",
        messages=tuple(messages),
    )
    plan = plan_reduction(
        request, tiered_experiment_profile("fragment-framework-v1"), catalog, fragments, sources
    )
    assert len(plan.duplicate_of) == (2 if same_version else 0)
    changed = json.loads(messages[1].content)
    changed["output"]["hits"][0]["snippets"][0]["text"] += "forged"
    tampered = [
        messages[0],
        messages[1].model_copy(update={"content": json.dumps(changed)}),
        messages[2],
    ]
    with pytest.raises(ValueError, match="snippet changed"):
        freeze_fragment_sources(tampered, store.list_task_history(task.id), task_id=task.id)
    for index, message in enumerate(plan.messages[1:], start=1):
        if message == messages[index]:
            continue
        body = json.loads(message.content)["output"]
        assert body["status"] == "ok"
        assert body["coverage"] == {"complete_python_parse": False}
        assert body["hit_metadata"][0]["symbol_id"] == "symbol"


def test_reduction_keeps_nested_command_metadata():
    from patchloop.context.reduction import plan_reduction

    request, catalog, fragments, sources = reduction_fixture()
    messages = list(request.messages)
    protected = {
        "command": ["python", "-m", "pytest"],
        "exit_code": 1,
        "termination": "exited",
        "stdout_bytes": 16000,
        "stderr_bytes": 99,
    }
    for index in (2, 3):
        envelope = json.loads(messages[index].content)
        envelope["tool_name"] = "run_tests"
        envelope["output"] = {**protected, "output": envelope["output"]}
        messages[index] = messages[index].model_copy(update={"content": json.dumps(envelope)})
    request = request.model_copy(update={"messages": tuple(messages)})
    plan = plan_reduction(
        request, tiered_experiment_profile("fragment-framework-v1"), catalog, fragments, sources
    )
    assert plan.first_changed_message is not None
    for index, message in enumerate(plan.messages[2:], start=2):
        output = json.loads(message.content)["output"]
        assert {key: output[key] for key in protected} == protected
        if message != request.messages[index]:
            assert "fragments" in output["output"]


def test_reducers_share_budget_pool_and_preserve_envelopes():
    from patchloop.context.reduction import plan_reduction

    request, catalog, fragments, sources = reduction_fixture()
    config = tiered_experiment_profile("fragment-framework-v1")
    plans = []
    for policy in ("head_tail_v1", "structured_v1", "none"):
        cfg = config.model_copy(update={"history_reduction": policy})
        plan = plan_reduction(request, cfg, catalog, fragments, sources)
        assert plan == plan_reduction(request, cfg, catalog, fragments, sources)
        plans.append(plan)
        assert plan.messages[:2] == list(request.messages[:2])
        for old, new in zip(request.messages[2:], plan.messages[2:], strict=True):
            before, after = json.loads(old.content), json.loads(new.content)
            assert new.tool_call_id == old.tool_call_id
            for key in ("source", "call_id", "tool_name", "success"):
                assert before[key] == after[key]
            if old.content != new.content:
                assert after["output"]["noncontiguous"]
        if policy != "none":
            assert plan.retained_body_units <= plan.body_budget_units
            assert plan.omitted_ids
        else:
            assert plan.messages == list(request.messages)
            assert plan.first_changed_message is None
    assert len({plan.body_budget_units for plan in plans}) == 1
    assert len({plan.catalog_hash for plan in plans}) == 1
    assert plans[1].duplicate_of


def test_structured_reducer_does_not_deduplicate_other_versions():
    from patchloop.context.reduction import plan_reduction

    request, catalog, fragments, sources = reduction_fixture(versions=("v1", "v2"))
    plan = plan_reduction(
        request, tiered_experiment_profile("fragment-framework-v1"), catalog, fragments, sources
    )
    assert not plan.duplicate_of
    assert "omitted_failure_body" in plan.reasons.values()


def test_unknown_log_prose_is_not_parsed_as_a_test_result():
    from patchloop.context.reduction import _parsed_failure_or_summary

    assert not _parsed_failure_or_summary("Probably FAILED but maybe all tests passed")
    assert _parsed_failure_or_summary("FAILED tests/test_a.py::test_negative - AssertionError")
    assert _parsed_failure_or_summary(
        "================ 2 failed, 3 passed in 0.3s ================"
    )


def test_native_continuation_preserves_whole_tool_group():
    from patchloop.context.reduction import plan_reduction
    from patchloop.providers.contracts import ProviderContinuation

    request, catalog, fragments, sources = reduction_fixture()
    messages = list(request.messages)
    messages[1] = messages[1].model_copy(
        update={
            "continuation": ProviderContinuation(
                responses_items=(
                    {
                        "type": "reasoning",
                        "item": {
                            "type": "reasoning",
                            "encrypted_content": "opaque-fixture",
                            "id": "rs-fixture",
                            "summary": [],
                        },
                    },
                )
            )
        }
    )
    request = request.model_copy(update={"messages": tuple(messages)})
    plan = plan_reduction(
        request, tiered_experiment_profile("fragment-framework-v1"), catalog, fragments, sources
    )
    assert plan.messages == messages
    assert plan.first_changed_message is None
    assert set(plan.reasons.values()) == {"opaque_interaction_preserved"}


@pytest.mark.parametrize("policy", ["head_tail_v1", "structured_v1"])
def test_deepseek_text_allows_tool_reduction_and_preserves_wire_history(policy):
    from patchloop.context.reduction import plan_reduction
    from patchloop.providers.chat import ChatCompletionsAdapter
    from patchloop.providers.contracts import ProviderContinuation
    from tests.support.fragment_fixtures import deepseek_binding

    request, catalog, fragments, sources = reduction_fixture()
    original = list(request.messages)
    original[1] = original[1].model_copy(
        update={
            "continuation": ProviderContinuation(
                deepseek_reasoning_content="Original complete reasoning text. " * 100,
            )
        }
    )
    request = request.model_copy(update={"messages": tuple(original)})
    config = tiered_experiment_profile("fragment-framework-v1").model_copy(
        update={"history_reduction": policy}
    )
    plan = plan_reduction(request, config, catalog, fragments, sources)
    assert plan.original_body_units > 0 and plan.omitted_ids
    assert plan.candidate_units < plan.original_units
    assert plan.messages[:2] == original[:2]
    adapter = ChatCompletionsAdapter("deepseek")
    before = adapter.encode(request, deepseek_binding()).body["messages"]
    after = adapter.encode(
        request.model_copy(update={"messages": tuple(plan.messages)}), deepseek_binding()
    ).body["messages"]
    assert before[:2] == after[:2]
    assert [m.get("tool_call_id") for m in before] == [m.get("tool_call_id") for m in after]
    legacy = plan_reduction(
        request, config, catalog, fragments, sources, rule_version="history_reduction_v1"
    )
    assert legacy.messages == original and legacy.original_body_units == 0


def test_non_replayable_and_mixed_continuation_stay_invalid():
    from pydantic import ValidationError

    from patchloop.context.reduction import continuation_protection, plan_reduction
    from patchloop.providers.chat import ChatCompletionsAdapter
    from patchloop.providers.contracts import ProviderContinuation, ProviderError
    from tests.support.fragment_fixtures import deepseek_binding

    request, catalog, fragments, sources = reduction_fixture()
    messages = list(request.messages)
    messages[1] = messages[1].model_copy(
        update={
            "continuation": ProviderContinuation(
                deepseek_reasoning_content="redacted",
                replayable=False,
            )
        }
    )
    request = request.model_copy(update={"messages": tuple(messages)})
    plan = plan_reduction(
        request, tiered_experiment_profile("fragment-framework-v1"), catalog, fragments, sources
    )
    assert plan.messages == messages
    assert set(plan.reasons.values()) == {"non_replayable_interaction_preserved"}
    native = ProviderContinuation(
        replayable=False,
        responses_items=(
            {
                "type": "reasoning",
                "item": {"id": "rs-redacted", "type": "reasoning", "encrypted_content": "opaque"},
            },
        ),
    )
    assert (
        continuation_protection([messages[1].model_copy(update={"continuation": native})])[1]
        == "non_replayable_interaction_preserved"
    )
    with pytest.raises(ProviderError):
        ChatCompletionsAdapter("deepseek").encode(
            request.model_copy(update={"messages": tuple(plan.messages)}), deepseek_binding()
        )
    with pytest.raises(ValidationError, match="cannot mix"):
        ProviderContinuation(
            deepseek_reasoning_content="text",
            responses_items=(
                {
                    "type": "reasoning",
                    "item": {
                        "type": "reasoning",
                        "id": "rs-fixture",
                        "encrypted_content": "opaque",
                    },
                },
            ),
        )


def test_native_group_does_not_block_separate_text_group():
    from patchloop.context.fragments import build_catalog
    from patchloop.context.reduction import plan_reduction
    from patchloop.providers.contracts import ProviderContinuation

    request, _, _, sources = reduction_fixture()
    user, assistant, first, second = request.messages
    text = assistant.model_copy(
        update={
            "tool_calls": [assistant.tool_calls[0]],
            "continuation": ProviderContinuation(deepseek_reasoning_content="keep exact thought"),
        }
    )
    native = assistant.model_copy(
        update={
            "tool_calls": [assistant.tool_calls[1]],
            "continuation": ProviderContinuation(
                responses_items=(
                    {
                        "type": "reasoning",
                        "item": {
                            "type": "reasoning",
                            "id": "rs-mixed",
                            "encrypted_content": "opaque",
                        },
                    },
                )
            ),
        }
    )
    messages = [user, text, first, native, second]
    sources[1] = sources[1].model_copy(update={"source_index": 4})
    catalog, fragments = build_catalog("task", sources)
    plan = plan_reduction(
        request.model_copy(update={"messages": tuple(messages)}),
        tiered_experiment_profile("fragment-framework-v1"),
        catalog,
        fragments,
        sources,
    )
    assert plan.messages[2] != first
    assert plan.messages[3:] == [native, second]
    assert plan.messages[1] == text
    assert plan.original_body_units > 0
    assert "opaque_interaction_preserved" in plan.reasons.values()


def test_missing_deepseek_reasoning_is_not_repaired_by_reduction():
    from patchloop.context.reduction import plan_reduction
    from patchloop.providers.chat import ChatCompletionsAdapter
    from patchloop.providers.contracts import ProviderError
    from tests.support.fragment_fixtures import deepseek_binding

    request, catalog, fragments, sources = reduction_fixture()
    plan = plan_reduction(
        request, tiered_experiment_profile("fragment-framework-v1"), catalog, fragments, sources
    )
    assert plan.messages[1] == request.messages[1]
    with pytest.raises(ProviderError, match="missing required DeepSeek"):
        ChatCompletionsAdapter("deepseek").encode(
            request.model_copy(update={"messages": tuple(plan.messages)}), deepseek_binding()
        )


def test_probe_reports_effect_separately_from_body_eligibility():
    from patchloop.context.reduction import plan_reduction, reduction_probe_report

    request, catalog, fragments, sources = reduction_fixture()
    config = tiered_experiment_profile("fragment-framework-v1")
    plan = plan_reduction(request, config, catalog, fragments, sources)
    report = reduction_probe_report(plan)
    assert report["reduction_probe_gate"] == "passed"
    assert report["changed_tool_message_count"] == 1
    assert report["continuation_accounting"]["none"]["eligible_groups"] == 1
    assert report["continuation_accounting"]["none"]["eligible_tool_messages"] == 2
    assert report["eligible_body_units"] == plan.original_body_units
    failed = reduction_probe_report(
        plan.model_copy(update={"candidate_units": plan.original_units})
    )
    assert failed["reduction_probe_gate"] == "failed"
    assert failed["probe_reasons"] == ["candidate_not_shorter"]
    short = reduction_probe_report(plan.model_copy(update={"original_body_units": 20}))
    assert short["reduction_probe_gate"] == "not_applicable"
    none = plan_reduction(
        request,
        config.model_copy(
            update={"history_reduction": "none", "after_reduction": "always_summarize"}
        ),
        catalog,
        fragments,
        sources,
    )
    assert reduction_probe_report(none)["reduction_probe_gate"] == "not_applicable"
    assert none.omitted_ids == [] and none.changed_tool_message_count == 0


def test_zero_tail_layout_moves_the_last_complete_large_group():
    from patchloop.context.compaction import partition_history

    request, _, _, _ = reduction_fixture()
    partition = partition_history(
        request.messages, root_count=1, required_indices=set(), target=4096, tail_group_limit=0
    )
    assert partition["tail_groups"] == []
    assert partition["root"] == [0]
    assert partition["summarized"] == [1, 2, 3]
    with pytest.raises(ValueError, match="incomplete tool"):
        partition_history(
            request.messages[:-1],
            root_count=1,
            required_indices=set(),
            target=4096,
            tail_group_limit=0,
        )
