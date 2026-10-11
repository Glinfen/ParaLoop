"""Offline historical before/after accounting for the continuation classification repair."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from benchmarks.post_stability_common import digest, read
from benchmarks.tiered_compaction_experiment import check_framework, prepare_framework
from patchloop.compaction_config import TieredCompactionConfig
from patchloop.context.fragments import FragmentEvidenceState, build_catalog
from patchloop.context.history import content_hash
from patchloop.context.reduction import plan_reduction, reduction_probe_report
from patchloop.evaluation.swebench import write_json
from patchloop.providers.base import ModelMessage, ProviderRequest, ToolSpec
from patchloop.providers.contracts import ProviderBinding, ProviderContinuation


def export_probe(output: Path):
    from patchloop.compaction_config import tiered_experiment_profile
    from tests.unit.test_context_reduction import reduction_fixture

    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    request, _, _, sources = reduction_fixture()
    text = (
        "fixture progress\n" * 150
        + "FAILED tests/test_a.py::test_negative - AssertionError\n"
        + "last log\n" * 150
    )
    messages = list(request.messages)
    messages[1] = messages[1].model_copy(
        update={
            "continuation": ProviderContinuation(
                deepseek_reasoning_content="retain exact reasoning"
            )
        }
    )
    for index, source in enumerate(sources):
        sources[index] = source.model_copy(
            update={
                "visible_text": text,
                "visible_sha256": content_hash(text),
                "origin": {**source.origin, "tool_name": "run_tests"},
            }
        )
        envelope = json.loads(messages[source.source_index].content)
        envelope.update(output=text, tool_name="run_tests")
        messages[source.source_index] = messages[source.source_index].model_copy(
            update={"content": json.dumps(envelope)}
        )
    request = request.model_copy(update={"messages": tuple(messages)})
    catalog, fragments = build_catalog("task", sources)
    plans = {}
    for policy in ("head_tail_v1", "structured_v1", "none"):
        config = tiered_experiment_profile("fragment-framework-v1").model_copy(
            update={"history_reduction": policy, "after_reduction": "always_summarize"}
        )
        plan = plan_reduction(request, config, catalog, fragments, sources)
        report = reduction_probe_report(plan)
        assert report["reduction_probe_gate"] == (
            "not_applicable" if policy == "none" else "passed"
        )
        assert plan.messages[1] == messages[1]
        write_json(
            output / f"{policy}.json", {"plan": plan.model_dump(mode="json"), "report": report}
        )
        plans[policy] = plan
    assert plans["head_tail_v1"].body_budget_units == plans["structured_v1"].body_budget_units
    assert plans["structured_v1"].duplicate_of or plans["structured_v1"].log_folds
    assert not plans["head_tail_v1"].duplicate_of and not plans["head_tail_v1"].log_folds
    result = {
        "catalog_hash": catalog.catalog_hash,
        "real_provider_calls": 0,
        "semantic_review": "pending",
        "reports": {key: reduction_probe_report(plan) for key, plan in plans.items()},
    }
    write_json(output / "probe.json", result)
    return {"output": str(output), "probe": "passed"}


def export(root: Path, output: Path):
    root, output = root.resolve(), output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    historical = root / ".patchloop/context-budget-window-v2"
    binding = ProviderBinding.model_validate(read(historical / "protocol-lock.json")["binding"])
    write_json(output / "historical-binding.json", binding.model_dump(mode="json"))
    rows = []
    for name in ("source-01", "source-02"):
        source_path = historical / "E2" / name / "source-projection.json"
        source = read(source_path)
        for policy in ("head_tail_v1", "structured_v1", "none"):
            configuration = f"{policy}-always_summarize-direct"
            lock = prepare_framework(source, binding, root, configuration=configuration)
            checked = check_framework(lock, source, binding, root)
            write_json(output / f"{name}-{policy}-v2-lock.json", lock)
            captured = lock["configurations"][0]["capture"]
            state = captured.get("intent", {}).get("tiered_state")
            before = None
            if state:
                evidence = FragmentEvidenceState.model_validate(state["fragment_state"])
                request = ProviderRequest(
                    request_id="offline-v1-audit",
                    task_id=evidence.catalog.task_id,
                    step_index=0,
                    purpose="agent_step",
                    messages=tuple(ModelMessage.model_validate(m) for m in source["messages"]),
                    tools=tuple(ToolSpec.model_validate(t) for t in source["tools"]),
                    max_output_tokens=binding.generation.max_output_tokens,
                )
                old = plan_reduction(
                    request,
                    TieredCompactionConfig.model_validate(state["config"]),
                    evidence.catalog,
                    evidence.fragments,
                    evidence.sources,
                    rule_version="history_reduction_v1",
                )
                before = reduction_probe_report(old)
            rows.append(
                {
                    "source": name,
                    "source_sha256": digest(source),
                    "configuration": configuration,
                    "before_v1": before,
                    "after_v2": {
                        k: v
                        for k, v in captured.items()
                        if k not in {"intent", "selection_request"}
                    },
                    "check": checked,
                }
            )
    report = {
        "real_provider_calls": 0,
        "semantic_review": "pending",
        "binding_provenance": "Historical frozen binding; current server capability unverified",
        "G": binding.generation.max_output_tokens,
        "rows": rows,
    }
    write_json(output / "comparison.json", report)
    return {"output": str(output), "rows": len(rows), "real_provider_calls": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--probe-only", action="store_true")
    args = parser.parse_args()
    print(export_probe(args.output) if args.probe_only else export(args.root, args.output))
