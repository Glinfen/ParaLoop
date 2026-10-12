import json

import pytest

from benchmarks.tier_choice_experiment import (
    build_request,
    call_once,
    evaluate,
    publication_units,
    tiers,
    validate_review,
)
from benchmarks.tier_choice_fixtures import synthetic_sources
from patchloop.providers.base import ModelResponse
from patchloop.providers.contracts import ProviderBinding


def binding():
    return ProviderBinding.model_validate(
        {
            "profile_id": "fixture",
            "protocol": "chat_completions",
            "dialect": "standard",
            "model": "fixture",
            "base_url": "https://fixture.invalid/v1",
            "auth": "none",
            "capabilities": {"context_window_tokens": 128000, "max_output_tokens": 8192},
            "generation": {"max_output_tokens": 8192},
            "transport": {"max_retries": 0},
        }
    )


def summary():
    return {
        "constraints": ["保留配置 " * 100],
        "paths": [],
        "decisions": [],
        "failures": [],
        "tests": [],
        "unfinished": [],
        "next_step": "继续验证",
    }


def test_five_tiers_share_publication_measure_and_do_not_truncate():
    value = summary()
    units = publication_units(value)
    capacities = tiers(units)
    assert capacities["mid"] == units
    assert list(capacities.values()) == sorted(set(capacities.values()))
    a = evaluate(ModelResponse(content=json.dumps(value)), "A", capacities)
    b = evaluate(
        ModelResponse(content=json.dumps({"tier": "low", "summary": value})), "B", capacities
    )
    assert a["summary"] == b["summary"] == value
    assert a["publication_units"] == b["publication_units"] == units
    assert b["over_selected"] == units - capacities["low"] > 0
    assert b["valid"]  # Semantic/length acceptance is separate from schema validity.
    assert (
        evaluate(ModelResponse(content='{"status":"insufficient_capacity"}'), "B", capacities)[
            "status"
        ]
        == "insufficient_capacity"
    )


def test_ab_share_history_and_no_rubric_leak():
    source = synthetic_sources()[0]
    source["rubric"] = [{"fact": "SECRET_GRADING_MARKER"}]
    a = build_request(source, binding(), "a")
    b = build_request(source, binding(), "b", "B", tiers(1000))
    assert a.messages[:-1] == b.messages[:-1]
    assert a.tools == b.tools and a.max_output_tokens == b.max_output_tokens
    assert "SECRET_GRADING_MARKER" not in a.model_dump_json() + b.model_dump_json()
    assert "mid_low" in b.messages[-1].content


def test_saved_response_reused_and_changed_input_rejected(tmp_path):
    class Fake:
        calls = 0

        def complete_request(self, request, **kwargs):
            self.calls += 1
            return ModelResponse(content=json.dumps(summary()))

    provider = Fake()
    request = build_request(synthetic_sources()[0], binding(), "one")
    first = call_once(tmp_path, request, binding(), provider)
    assert call_once(tmp_path, request, binding(), provider) == first
    assert provider.calls == 1
    with pytest.raises(ValueError, match="frozen artifact changed"):
        call_once(
            tmp_path, request.model_copy(update={"max_output_tokens": 4096}), binding(), provider
        )
    assert provider.calls == 1


def test_ambiguous_interruption_never_resends(tmp_path):
    class Interrupt:
        calls = 0

        def complete_request(self, request, **kwargs):
            self.calls += 1
            raise KeyboardInterrupt()

    provider = Interrupt()
    request = build_request(synthetic_sources()[0], binding(), "one")
    with pytest.raises(KeyboardInterrupt):
        call_once(tmp_path, request, binding(), provider)
    with pytest.raises(ValueError, match="never resend"):
        call_once(tmp_path, request, binding(), provider)
    assert provider.calls == 1


def test_review_requires_every_candidate_and_fact_exactly_once():
    value = {
        "reviews": [
            {
                "candidate": "c1",
                "facts": [{"id": "f1", "status": "missing", "evidence": "未提及"}],
                "unsupported": [],
            }
        ]
    }
    assert validate_review(value, ["c1"], ["f1"]) == value
    with pytest.raises(ValueError, match="candidates mismatch"):
        validate_review(value, ["c1", "c2"], ["f1"])
    with pytest.raises(ValueError, match="facts mismatch"):
        validate_review(value, ["c1"], ["f1", "f2"])
