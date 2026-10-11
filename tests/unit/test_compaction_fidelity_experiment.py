"""Human labels below are synthetic test data, never real experiment approval."""

import copy
from pathlib import Path

import pytest

from benchmarks import compaction_fidelity_review as review
from benchmarks.post_stability_common import read, ref
from benchmarks.tiered_compaction_experiment import capture_source
from patchloop.compaction_config import tiered_experiment_profile
from patchloop.evaluation.swebench import write_json
from patchloop.providers.config import ProfileResolver
from tests.support.compaction_fidelity_fixtures import fixture


def test_window_v2_diagnostic_preflight_inherits_generation_and_has_reader(tmp_path):
    from patchloop.providers.contracts import ProviderBinding

    source = copy.deepcopy(fixture("full-source-1"))
    source["task"]["budget"].update(
        max_context_tokens=32000, max_output_tokens=262144, max_input_tokens=500000
    )
    data = (
        ProfileResolver()
        .resolve("deepseek", config_path=Path("providers.toml"))
        .model_dump(mode="json")
    )
    data["capabilities"]["max_output_tokens"] = 65536
    data["generation"]["max_output_tokens"] = 65536
    data["fingerprint"] = ""
    result = capture_source(
        source,
        ProviderBinding.model_validate(data),
        tiered_experiment_profile("tiers-1024-2048-4096-evidence-window-v2"),
        "window-preflight",
        tmp_path,
    )
    assert result["passed"]
    assert result["maximum_compaction_output_tokens"] == 262144
    assert result["selection_request"]["max_output_tokens"] == 65536


def setup_review(root):
    source = fixture("full-source-1")
    write_json(root / "source.json", source)
    finding = fixture("concrete_rule_omission")
    source_ref = fixture("expected_facts")["items"][2]["source_refs"]
    facts = {
        "status": "ready",
        "reviewer_type": "human",
        "reviewer": "synthetic test only",
        "reviewed_at": "synthetic",
        "source_sha256": ref(root, root / "source.json")["sha256"],
        "items": [
            {
                "fact_id": "denial",
                "importance": "critical",
                "source_refs": source_ref,
                "quote": finding["visible_text"],
                "must_preserve_conditions": ["DENY precedes grant"],
                "forbidden_transformations": ["grant overrides deny"],
                "expected_continuation": "inspect evidence",
                "allowed_locations": ["summary"],
            }
        ],
    }
    write_json(root / "facts.json", facts)
    case = {"source": ref(root, root / "source.json"), "facts": ref(root, root / "facts.json")}
    write_json(root / "lock.json", {"protocol": "synthetic"})
    lock_ref = ref(root, root / "lock.json")
    artifacts = {}
    for name in ["candidate", "source-catalog", "validation", "next-context"]:
        write_json(
            root / f"{name}.json", {"messages": [{"role": "user", "content": "denial rule"}]}
        )
        artifacts[name] = ref(root, root / f"{name}.json")
    row = {"artifacts": artifacts}
    value = {
        "status": "passed",
        "reviewer_type": "human",
        "reviewer": "synthetic test only",
        "reviewed_at": "synthetic",
        "bindings": {**case, "protocol_lock": lock_ref, **artifacts},
        "items": [
            {
                "fact_id": "denial",
                "retention": "kept",
                "support": "supported",
                "locations": [{"message_index": 0, "field": "/content"}],
                "source_refs": source_ref,
                "notes": "synthetic check",
            }
        ],
        "violations": [],
    }
    write_json(root / "review.json", value)
    return case, row, lock_ref, value


@pytest.mark.parametrize(
    "fault",
    [
        "draft",
        "missing_facts",
        "model_reviewer",
        "missing_item",
        "hash",
        "location",
        "critical_missing",
        "unsupported",
        "protocol_only",
    ],
)
def test_review_gate_rejects_incomplete_or_untrusted_approval(tmp_path, fault):
    case, row, lock_ref, value = setup_review(tmp_path)
    if fault in {"draft", "missing_facts"}:
        facts = read(tmp_path / "facts.json")
        facts["status"] = "draft"
        if fault == "missing_facts":
            facts["items"] = []
        write_json(tmp_path / "facts.json", facts)
        case["facts"] = ref(tmp_path, tmp_path / "facts.json")
        value["bindings"]["facts"] = case["facts"]
    elif fault == "model_reviewer":
        value["reviewer_type"] = "model"
    elif fault == "missing_item":
        value["items"] = []
    elif fault == "hash":
        write_json(tmp_path / "candidate.json", {"changed": True})
    elif fault == "location":
        value["items"][0]["locations"][0]["message_index"] = 99
    elif fault == "critical_missing":
        value["items"][0]["retention"] = "deferred"
    elif fault == "unsupported":
        value["violations"] = [
            {
                "severity": "critical",
                "text": "stop all tools",
                "source_refs": ["user"],
                "notes": "condition dropped",
            }
        ]
    else:
        value = {"protocol_passed": True}
    write_json(tmp_path / "review.json", value)
    with pytest.raises(ValueError):
        review.verify_review(tmp_path, tmp_path / "review.json", row, case, lock_ref)


def test_review_failure_exception_only_explicit_control_and_never_runtime_B(tmp_path):
    case, row, lock_ref, value = setup_review(tmp_path)
    review.verify_review(tmp_path, tmp_path / "review.json", row, case, lock_ref)
    value["status"] = "failed"
    value["items"][0]["retention"] = "missing"
    write_json(tmp_path / "review.json", value)
    assert (
        review.verify_review(
            tmp_path, tmp_path / "review.json", row, case, lock_ref, allow_failed=True
        )["status"]
        == "failed"
    )
    with pytest.raises(ValueError, match="critical"):
        review.verify_review(tmp_path, tmp_path / "review.json", row, case, lock_ref)


@pytest.mark.parametrize("fault", [None, "old_revision", "missing_authorization", "inherited"])
def test_agent_review_requires_explicit_policy_and_fresh_context(tmp_path, fault):
    case, row, _, value = setup_review(tmp_path)
    facts = read(tmp_path / "facts.json")
    for record in (facts, value):
        record.update(reviewer_type="agent", context_inheritance="none")
    if fault == "inherited":
        value["context_inheritance"] = "all"
    write_json(tmp_path / "facts.json", facts)
    case["facts"] = ref(tmp_path, tmp_path / "facts.json")
    lock = {
        "revision": review.AGENT_REVISION,
        "review_policy": {
            "reviewer_type": "agent",
            "context_inheritance": "none",
            "authorization_basis": "synthetic explicit user instruction",
        },
    }
    if fault == "old_revision":
        lock["revision"] = review.REVISION
    elif fault == "missing_authorization":
        lock["review_policy"].pop("authorization_basis")
    write_json(tmp_path / "lock.json", lock)
    lock_ref = ref(tmp_path, tmp_path / "lock.json")
    value["bindings"].update(facts=case["facts"], protocol_lock=lock_ref)
    write_json(tmp_path / "review.json", value)
    if fault:
        with pytest.raises(ValueError):
            review.verify_review(tmp_path, tmp_path / "review.json", row, case, lock_ref)
    else:
        result = review.verify_review(tmp_path, tmp_path / "review.json", row, case, lock_ref)
        assert result["reviewer_type"] == "agent"


def test_canonical_facts_reject_unseen_raw_history_quote(tmp_path):
    case, *_ = setup_review(tmp_path)
    facts = read(tmp_path / "facts.json")
    facts["items"][0]["quote"] = "This quote was never shown."
    write_json(tmp_path / "facts.json", facts)
    case["facts"] = ref(tmp_path, tmp_path / "facts.json")
    with pytest.raises(ValueError, match="visible"):
        review.verify_facts(tmp_path, case)


def test_unpublished_control_with_intact_history_remains_failed_not_semantic_loss(tmp_path):
    case, row, lock_ref, value = setup_review(tmp_path)
    row["passed"] = False
    value["status"] = "failed"
    write_json(tmp_path / "review.json", value)
    result = review.verify_review(
        tmp_path, tmp_path / "review.json", row, case, lock_ref, allow_failed=True
    )
    assert result["items"][0]["retention"] == "kept"
    assert result["violations"] == []
    with pytest.raises(ValueError, match="critical semantic gate"):
        review.verify_review(tmp_path, tmp_path / "review.json", row, case, lock_ref)


def test_explicit_schedule_rejects_reordering_or_profile_switch():
    cases = [
        {
            "identity": f"{n}-{arm}",
            "source_number": n,
            "arm": arm,
            "profile": review.PROFILES[arm],
            "source": {"sha256": str(n)},
            "facts": {"sha256": str(n)},
        }
        for n, arm in review.SCHEDULE
    ]
    lock = {
        "cases": cases,
        "schedule": [c["identity"] for c in cases],
        "control_failure_policy": review.CONTROL_FAILURE_POLICY,
        "maximum_stage_requests": 16,
        "allowed_control_protocol_failures": review.CONTROL_PROTOCOL_FAILURES,
    }
    review.verify_schedule(lock)
    wrong = copy.deepcopy(lock)
    wrong["cases"].reverse()
    with pytest.raises(ValueError):
        review.verify_schedule(wrong)


@pytest.mark.parametrize("number,arm", review.SCHEDULE)
def test_complete_frozen_sources_preflight_without_provider(number, arm):
    binding = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
    result = capture_source(
        fixture(f"full-source-{number}"),
        binding,
        tiered_experiment_profile(review.PROFILES[arm]),
        f"offline-{number}-{arm}",
        Path.cwd(),
    )
    assert result["paid_calls"] == 0 and result["passed"]
    assert result["available_tiers"] == ["small", "medium", "large"]
    wire = str(result["selection_request"])
    assert "expected_continuation" not in wire and "forbidden_transformations" not in wire


def test_diagnostic_import_preserves_refs_and_note_revisions_in_own_task(tmp_path):
    from benchmarks.tiered_compaction_experiment import install_diagnostic_evidence
    from patchloop.domain import Task
    from patchloop.memory.notes import TaskNoteContentV1
    from patchloop.persistence import SQLiteStore

    source = fixture("full-source-1")
    note = TaskNoteContentV1(
        kind="hypothesis", text="historical hypothesis", revision=3, validity="needs_recheck"
    )
    source["notes"] = [note.model_dump(mode="json")]
    store = SQLiteStore(tmp_path / "diagnostic.sqlite")
    task = store.create_task(Task(goal="private diagnostic", repository=str(tmp_path)))
    install_diagnostic_evidence(store, task, source)
    before = store.list_task_history(task.id)
    install_diagnostic_evidence(store, task, source)
    assert before == store.list_task_history(task.id)
    assert store.read_history(task.id, note.ref).content
    assert store.get_task_note(task.id, note.note_id).validity == "needs_recheck"
    assert store.read_history(task.id, before[0].ref).content == before[0].content


@pytest.mark.parametrize(
    "reason",
    [
        "state_consistency",
        "tiered_budget_unavailable",
        "compression_usage_unknown",
        "tiered_dialogue_overflow",
    ],
)
def test_control_exception_never_relaxes_accounting_or_state_stop(reason):
    row = {"passed": False, "usage_known": True, "reason_code": reason}
    assert not review.diagnostic_can_continue(row, {"arm": "A"})
    row["reason_code"] = "tiered_information_insufficient"
    assert review.diagnostic_can_continue(row, {"arm": "A"})
    assert not review.diagnostic_can_continue(row, {"arm": "B"})
    row["usage_known"] = False
    assert not review.diagnostic_can_continue(row, {"arm": "A"})


def test_missing_control_summary_is_reported_incomparable_not_zero(tmp_path, monkeypatch):
    cases = [
        {"identity": f"{n}-{arm}", "source_number": n, "arm": arm} for n, arm in review.SCHEDULE
    ]
    results = [
        {
            "identity": c["identity"],
            "passed": c["arm"] == "B",
            "usage_known": True,
            "reason_code": "tiered_information_insufficient",
        }
        for c in cases
    ]
    lock = {"cases": cases, "schedule": [c["identity"] for c in cases]}
    monkeypatch.setattr(review, "verify_review", lambda *args, **kwargs: {"items": []})
    result = review.verify_runtime_reviews(tmp_path, tmp_path, results, lock, {})
    assert all("not_comparable" in s for s in result["comparisons"].values())


def test_window_profile_preparation_requires_explicit_endpoint_capability():
    from benchmarks.tiered_compaction_experiment import prepare_window_configuration
    from tests.unit.test_context_window_policy import binding, wide_binding

    with pytest.raises(ValueError, match="G=65536"):
        prepare_window_configuration(binding())
    source = wide_binding(g=8192)
    prepared = prepare_window_configuration(source)
    assert source.generation.max_output_tokens == 8192
    assert prepared["enabled"] is False
    assert prepared["window_budget"]["G"] == 65536
    assert prepared["window_budget"]["W"] == 60480
    assert prepared["status"] == "pending_endpoint_acceptance"


@pytest.mark.parametrize("mode", ["direct", "select_then_generate"])
def test_framework_preflight_is_offline_and_reproducible(tmp_path, monkeypatch, mode):
    from benchmarks.tiered_compaction_experiment import (
        check_framework,
        framework_configurations,
        prepare_framework,
    )
    from patchloop.providers.factory import ProviderFactory
    from tests.unit.test_context_window_policy import wide_binding

    def forbidden(*args, **kwargs):
        raise AssertionError("offline preflight must not construct a real client")

    monkeypatch.setattr(ProviderFactory, "create", forbidden)
    configs = framework_configurations()
    assert len(configs) == 14
    source = copy.deepcopy(fixture("full-source-1"))
    source["task"]["budget"].update(
        max_context_tokens=32000, max_output_tokens=262144, max_input_tokens=500000
    )
    binding = wide_binding(g=8192)
    lock = prepare_framework(
        source, binding, tmp_path, configuration="none-always_summarize-" + mode
    )
    result = check_framework(lock, source, binding, tmp_path)
    assert result["passed"], lock
    assert result["paid_calls"] == 0
    assert lock["semantic_review"] == "pending"
    assert lock["schema_version"] == "fragment-framework-preflight.v2"
    assert lock["reduction_version"] == "history_reduction_v2"
    assert lock["binding_contract"]["G"] == 8192
    window = lock["configurations"][0]["window_budget"]
    assert window["W"] == window["C"] + window["H"] + window["D"] + window["P"]
    assert window["L"] == window["C"] - window["H"]
    schemas = {tool["name"]: tool for tool in lock["entry_tool_schemas"]}
    assert "start_offset" in schemas["read_file"]["parameters"]["properties"]
    state = lock["configurations"][0]["capture"]["intent"]["tiered_state"]
    assert state["phase"] == ("summary" if mode == "direct" else "select")
    assert state["selected_tier"] is None
    assert state["requests"][0]["request"]["max_output_tokens"] == 8192
    changed = copy.deepcopy(source)
    changed["messages"][0]["content"] += "changed"
    with pytest.raises(ValueError, match="source changed"):
        check_framework(lock, changed, binding, tmp_path)
    from benchmarks.tiered_compaction_experiment import digest

    stale = {**lock, "segmenter_version": "stale-version"}
    stale["lock_sha256"] = digest(
        {key: value for key, value in stale.items() if key != "lock_sha256"}
    )
    with pytest.raises(ValueError, match="policy, schema, capacity or layout changed"):
        check_framework(stale, source, binding, tmp_path)
    with pytest.raises(ValueError, match="audit-only"):
        check_framework(
            {**lock, "schema_version": "fragment-framework-preflight.v1"}, source, binding, tmp_path
        )
    altered = binding.model_dump(mode="json")
    altered["generation"]["max_output_tokens"] = 4096
    altered["fingerprint"] = ""
    from patchloop.providers.contracts import ProviderBinding

    with pytest.raises(ValueError, match="binding changed"):
        check_framework(lock, source, ProviderBinding.model_validate(altered), tmp_path)
    if mode == "direct":
        for field, value in (("protocol", "responses"), ("model", "another-model")):
            changed_binding = binding.model_dump(mode="json")
            changed_binding.update({field: value, "fingerprint": ""})
            with pytest.raises(ValueError, match="binding changed"):
                check_framework(
                    lock, source, ProviderBinding.model_validate(changed_binding), tmp_path
                )
        for field in ("context_window_tokens", "max_output_tokens"):
            changed_binding = binding.model_dump(mode="json")
            changed_binding["capabilities"][field] += 1024
            changed_binding["fingerprint"] = ""
            with pytest.raises(ValueError, match="binding changed"):
                check_framework(
                    lock, source, ProviderBinding.model_validate(changed_binding), tmp_path
                )
        for mutation in ("rule", "capacity", "layout", "window"):
            altered_lock = copy.deepcopy(lock)
            row = altered_lock["configurations"][0]
            if mutation == "rule":
                altered_lock["reduction_version"] = "history_reduction_v1"
            elif mutation == "capacity":
                row["capture"]["capacity"]["available_tiers"] = []
            elif mutation == "layout":
                row["capture"]["intent"]["tiered_state"]["layout_hash"] = "0" * 64
            else:
                row["window_budget"]["W"] += 1
            altered_lock["lock_sha256"] = digest(
                {k: v for k, v in altered_lock.items() if k != "lock_sha256"}
            )
            with pytest.raises(ValueError, match="policy, schema, capacity or layout changed"):
                check_framework(altered_lock, source, binding, tmp_path)


def test_framework_preflight_reports_infeasible_mandatory_layout(tmp_path):
    from benchmarks.tiered_compaction_experiment import check_framework, prepare_framework
    from tests.unit.test_context_window_policy import wide_binding

    source = copy.deepcopy(fixture("full-source-1"))
    source["task"]["budget"].update(
        max_context_tokens=32000, max_output_tokens=262144, max_input_tokens=500000
    )
    source["messages"][0]["content"] += "mandatory root content\n" * 12000
    binding = wide_binding(g=8192)
    name = "none-always_summarize-direct"
    lock = prepare_framework(source, binding, tmp_path, configuration=name)
    capture = lock["configurations"][0]["capture"]
    assert not capture["passed"]
    assert capture["paid_calls"] == 0
    assert capture["reason_code"] == "compaction_layout_unfit"
    assert check_framework(lock, source, binding, tmp_path)["infeasible_configurations"] == [name]


def test_framework_cli_prepares_and_checks_all_configurations_offline(
    tmp_path, monkeypatch, capsys
):
    import json
    import runpy
    import socket
    import sys

    from patchloop.providers.factory import ProviderFactory
    from tests.unit.test_context_window_policy import wide_binding

    def forbidden(*args, **kwargs):
        raise AssertionError("offline CLI attempted network or real Provider construction")

    monkeypatch.setattr(ProviderFactory, "create", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    source = copy.deepcopy(fixture("full-source-1"))
    source["task"]["budget"].update(
        max_context_tokens=32000, max_output_tokens=262144, max_input_tokens=500000
    )
    source_path, binding_path, lock_path = [
        tmp_path / name for name in ("source.json", "binding.json", "lock.json")
    ]
    write_json(source_path, source)
    write_json(binding_path, wide_binding(g=8192).model_dump(mode="json"))
    options = [
        "--root",
        str(tmp_path),
        "--framework-profile",
        "fragment-framework-v1",
        "--framework-source",
        str(source_path),
        "--framework-binding",
        str(binding_path),
        "--framework-lock",
        str(lock_path),
    ]
    monkeypatch.setattr(sys, "argv", ["prepare", *options])
    runpy.run_module("benchmarks.prepare_post_stability_experiment", run_name="__main__")
    report = json.loads(capsys.readouterr().out)
    assert report["prepared"] and report["configuration_count"] == 14
    assert report["paid_calls"] == 0
    monkeypatch.setattr(sys, "argv", ["diagnostics", *options, "--check-only"])
    runpy.run_module("benchmarks.run_post_stability_diagnostics", run_name="__main__")
    checked = json.loads(capsys.readouterr().out)
    assert checked["passed"] and checked["paid_calls"] == 0
    assert checked["infeasible_configurations"] == []
