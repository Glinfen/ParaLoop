from patchloop.providers.base import ModelMessage, ProviderRequest
from patchloop.providers.context_budget import (
    input_schema_fingerprint,
    message_fingerprint,
    soft_context_pressure,
)


def test_usage_anchor_append_and_cold_fallbacks():
    source = ModelMessage(role="user", content="x" * 3000)
    request = ProviderRequest(
        request_id="next",
        task_id="task",
        step_index=1,
        purpose="agent_step",
        epoch_generation=2,
        messages=(source, ModelMessage(role="user", content="new")),
    )
    anchor = {
        "request_id": "paid",
        "task_id": "task",
        "epoch": 2,
        "reported_input": 100,
        "message_count": 1,
        "schema_fingerprint": input_schema_fingerprint(request),
        "prefix_fingerprints": [message_fingerprint(source)],
    }
    measured = soft_context_pressure(request, anchor=anchor)
    assert measured["soft_pressure_units"] < measured["raw_input_units"]
    assert measured == soft_context_pressure(request, anchor=anchor)
    for updates in (
        {"epoch": 3},
        {"task_id": "other"},
        {"reported_input": 0},
        {"schema_fingerprint": "changed"},
        {"prefix_fingerprints": ["changed"]},
    ):
        cold = soft_context_pressure(request, anchor={**anchor, **updates})
        assert cold["soft_pressure_units"] == cold["raw_input_units"]
