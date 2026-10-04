import pytest

from patchloop.context.compaction import history_records, slice_history
from patchloop.context.engine import ContextEngine
from patchloop.domain import ToolCall
from patchloop.providers.base import ModelMessage, ProviderRequest, ToolSpec
from patchloop.providers.context_budget import admit_context
from patchloop.providers.contracts import (
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderContinuation,
    ProviderGeneration,
    ProviderProtocol,
)


@pytest.mark.parametrize(
    "content", ["plain ASCII " * 70, "中文路径 " * 70, '\\"quoted JSON\\"' * 70]
)
def test_projection_uses_same_token_unit_with_continuation_and_schemas(content):
    binding = ProviderBinding(
        profile_id="fixture",
        model="fixture",
        base_url="https://fixture.invalid",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(context_window_tokens=100000, max_output_tokens=8192),
        generation=ProviderGeneration(max_output_tokens=8192),
    )
    message = ModelMessage(
        role="assistant",
        content=content,
        continuation=ProviderContinuation(deepseek_reasoning_content="opaque" * 150),
    )
    tools = (
        ToolSpec(
            name="test",
            description="schema " * 20,
            parameters={"type": "object", "properties": {"路径": {"type": "string"}}},
        ),
    )
    request = ProviderRequest(
        request_id="fixture",
        task_id="fixture",
        step_index=0,
        purpose="agent_step",
        messages=(message,),
        tools=tools,
        max_output_tokens=128,
    )
    admission = admit_context(request, binding)
    assert admission.requested_output_tokens == 128
    assert admission.guard_input_units == admission.estimated_input_tokens
    assert admission.estimated_input_tokens == (
        ContextEngine.estimate_messages([message]) + ContextEngine.estimate_tools(list(tools))
    )
    ordinary = admit_context(request.model_copy(update={"max_output_tokens": 8192}), binding)
    assert ordinary.guard_input_units == admission.guard_input_units
    with_schema = admit_context(
        request.model_copy(update={"output_schema": {"description": content}}), binding
    )
    assert with_schema.guard_input_units > admission.guard_input_units
    assert with_schema.estimated_input_tokens > admission.estimated_input_tokens
    without = admit_context(
        request.model_copy(
            update={"messages": (message.model_copy(update={"continuation": None}),)}
        ),
        binding,
    )
    assert without.guard_input_units < admission.guard_input_units
    assert admit_context(request, binding, task_input_limit=admission.estimated_input_tokens).fits
    assert not admit_context(
        request, binding, task_input_limit=admission.estimated_input_tokens - 1
    ).fits


def test_history_slicing_prefers_whole_tool_groups_and_covers_oversized_text():
    messages = [
        ModelMessage(role="user", content="constraint"),
        ModelMessage(
            role="assistant",
            content="decision",
            tool_calls=[ToolCall(id="call", name="read_file", arguments={"path": "fixture"})],
        ),
        ModelMessage(role="tool", content="result", tool_call_id="call"),
    ]
    records = history_records(messages, [])
    assert len(records) == 2
    assert '"role":"assistant"' in records[1] and '"role":"tool"' in records[1]
    pieces = slice_history(records, lambda text: len(text) <= len(records[1]) + 1)
    assert pieces[1] == records[1] + "\n"
    source = ["large record " * 50]
    pieces = slice_history(source, lambda text: len(text) <= 200)
    assert len(pieces) <= 4
    assert "".join(pieces) == source[0] + "\n"
