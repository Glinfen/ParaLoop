"""Export four offline production-path proofs using the shared fake-provider fixture."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from benchmarks.compaction_statistics import from_traces
from benchmarks.tiered_compaction_experiment import export_framework_review
from patchloop.domain import TaskStatus
from patchloop.runtime import AgentRuntime
from tests.support.fragment_fixtures import setup_fragment_runtime
from tests.support.runtime_hooks import RuntimeHookRuntime


class SimulatedCrash(BaseException):
    pass


class CrashSecondReceipt(RuntimeHookRuntime):
    def configure_model_calls(self, calls):
        original_commit_response = calls.commit_response

        def commit_response(request_id, value):
            result = original_commit_response(request_id, value)
            if (
                request_id.endswith("summary-1")
                and self._assembly.context_service.counters["context_compactions"] == 1
            ):
                raise SimulatedCrash()
            return result

        calls.commit_response = commit_response
        return calls


def export(output: Path, *, deepseek: bool = False) -> dict:
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    scenarios = {
        "reduction-continue": {"after_reduction": "below_trigger"},
        "direct-read-continue": {},
        "selection-repair": {"mode": "select_then_generate", "repair": True},
        "three-cycles-recovery": {"cycles": 3, "runtime_class": CrashSecondReceipt},
    }
    rows = []
    for name, options in scenarios.items():
        directory = output / name
        directory.mkdir()
        runtime, task, provider, store, counts = setup_fragment_runtime(
            directory, deepseek=deepseek, **options
        )
        recovered = False
        try:
            result = runtime.run(task)
        except SimulatedCrash:
            recovered = True
            saved = store.get_checkpoint(task.id)
            resumed = AgentRuntime(provider, runtime.gateway, state_store=store)
            resumed.provider_binding = store.get_task(task.id).execution.provider
            resumed.event_logger = runtime.event_logger
            result = resumed.resume(store.get_task(task.id), saved)
        checkpoint = store.get_checkpoint(task.id)
        assert result.status is TaskStatus.COMPLETED, result.report
        assert checkpoint.context_reductions == int(name == "reduction-continue")
        assert checkpoint.context_compactions == (
            0 if name == "reduction-continue" else 3 if recovered else 1
        )
        assert counts["history_reads"] == 1
        assert counts["summaries"] == (
            0
            if name == "reduction-continue"
            else 3
            if recovered
            else 2
            if options.get("repair")
            else 1
        )
        assert len(checkpoint.accounted_provider_request_ids) == len(
            set(checkpoint.accounted_provider_request_ids)
        )
        export_framework_review(
            store, task.id, directory / "review.json", trace_path=directory / "trace.jsonl"
        )
        statistics = from_traces([directory / "trace.jsonl"])
        (directory / "statistics.json").write_text(
            json.dumps(statistics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        rows.append(
            {
                "scenario": name,
                "status": result.status.value,
                "counts": counts,
                "context_reductions": checkpoint.context_reductions,
                "context_compactions": checkpoint.context_compactions,
                "recovered": recovered,
                "trace": f"{name}/trace.jsonl",
                "review": f"{name}/review.json",
                "statistics": f"{name}/statistics.json",
            }
        )
    manifest = {
        "schema_version": "fragment-framework-mock-proof.v1",
        "provider": "FakeProvider",
        "deepseek_wire_validation": deepseek,
        "real_provider_calls": 0,
        "semantic_review": "pending",
        "scenarios": rows,
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--deepseek", action="store_true")
    args = parser.parse_args()
    print(json.dumps(export(args.output, deepseek=args.deepseek), ensure_ascii=False, indent=2))
