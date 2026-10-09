from pathlib import Path

from patchloop.evaluation import (
    MemoryBenchmarkMode,
    MemoryBenchmarkRunner,
    MemoryBenchmarkVariant,
    load_memory_manifest,
)


def test_lcm00_task_memory_baseline_is_reproducible() -> None:
    root = Path(__file__).parents[2]
    manifest = load_memory_manifest(root / "benchmarks" / "memory_tasks.json")

    report = MemoryBenchmarkRunner().run(
        manifest,
        variant=MemoryBenchmarkVariant.TASK_MEMORY_V1,
        mode=MemoryBenchmarkMode.DETERMINISTIC,
    )

    assert report.total_runs == 8
    assert report.successful_runs == 7
    assert report.success_rate == 0.875
    assert report.critical_fact_recall == 1.0
    assert report.stale_fact_rate == 1.0
    assert report.repeated_failure_risk_rate == 0.0
    assert report.context_overflows == 0
    assert report.max_context_tokens_used <= 4_000
    assert report.stable_outcomes_across_repeats
