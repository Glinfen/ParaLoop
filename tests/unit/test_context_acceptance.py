"""The offline P3-02 evidence is generated from fixed, replayable inputs."""

import json
from pathlib import Path

import pytest

from benchmarks.report_layered_context import build_report


@pytest.mark.full_evaluation
def test_offline_context_evidence_is_reproducible() -> None:
    expected = json.loads(
        Path("tests/fixtures/context_builder/offline_acceptance.json").read_text(encoding="utf-8")
    )
    report = build_report()
    assert report == expected
    assert report["provider_calls"] == 0
    assert report["real_cache_hit"] is None
    assert report["real_cost_usd"] is None
    assert report["scenarios"]["unchanged_state_100"]["result"]["append_count"] == 1
    assert report["scenarios"]["oversized_note"]["omitted"] is True
    for budget in ("2400", "8000", "24000"):
        assert report["budgets"][budget]["old_protocol_pause"] is True
        assert report["budgets"][budget]["initial_action"] == "continue"
        default = report["parameter_matrix"][budget]["state512_stale20"]
        assert all(value["correctness"] for value in default.values())
        assert all(value["continued_steps"] == 100 for value in default.values())
