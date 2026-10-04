"""Shared admission in estimated tokens; estimates are not tokenizer measurements."""

from __future__ import annotations

import json
import math

from pydantic import BaseModel, ConfigDict

from patchloop.providers.base import ProviderRequest
from patchloop.providers.continuation import estimate_continuation_tokens
from patchloop.providers.contracts import ProviderBinding

ESTIMATOR_VERSION = "request_projection_v2"


class ContextAdmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    estimator_version: str = ESTIMATOR_VERSION
    estimated_input_tokens: int
    guard_input_units: int
    requested_output_tokens: int
    task_input_limit: int | None
    model_window_limit: int
    single_window_limit: int | None = None
    safety_units: int = 0
    fits: bool
    limiting_constraint: str | None


def projection_units(request: ProviderRequest) -> tuple[int, int]:
    projection = {
        "messages": [message.model_dump(mode="json") for message in request.messages],
        "tools": [tool.model_dump(mode="json") for tool in request.tools],
        "output_schema": request.output_schema,
    }
    estimated = 0
    for message in request.messages:
        bill = {
            "role": message.role,
            "content": message.content,
            "tool_call_id": message.tool_call_id,
            "tool_calls": [call.model_dump(mode="json") for call in message.tool_calls],
        }
        estimated += (
            math.ceil(len(json.dumps(bill, ensure_ascii=False).encode()) / 3)
            + 4
            + estimate_continuation_tokens(message)
        )
    estimated += math.ceil(len(json.dumps(projection["tools"], ensure_ascii=False).encode()) / 3)
    estimated += 16 * len(request.tools)
    if request.output_schema is not None:
        estimated += math.ceil(
            len(json.dumps(request.output_schema, ensure_ascii=False).encode()) / 3
        )
    # Compatibility field: guard_input_units now uses the same token estimate.
    return estimated, estimated


def admit_context(
    request: ProviderRequest,
    binding: ProviderBinding,
    *,
    task_input_limit: int | None = None,
    safety_units: int = 0,
    single_window_limit: int | None = None,
) -> ContextAdmission:
    """Compare input, output and safety in a single estimated-token unit."""
    estimated, guard = projection_units(request)
    output = (
        binding.generation.max_output_tokens
        if request.max_output_tokens is None
        else request.max_output_tokens
    )
    limiting = None
    if task_input_limit is not None and estimated > task_input_limit:
        limiting = "task_input_limit"
    elif (
        single_window_limit is not None and estimated + output + safety_units > single_window_limit
    ):
        limiting = "single_window_limit"
    elif guard + output + safety_units > binding.capabilities.context_window_tokens:
        limiting = "model_window_limit"
    return ContextAdmission(
        estimated_input_tokens=estimated,
        guard_input_units=guard,
        requested_output_tokens=output,
        task_input_limit=task_input_limit,
        model_window_limit=binding.capabilities.context_window_tokens,
        single_window_limit=single_window_limit,
        safety_units=safety_units,
        fits=limiting is None,
        limiting_constraint=limiting,
    )


def context_safety_units(binding: ProviderBinding) -> int:
    return min(2048, max(256, math.ceil(binding.capabilities.context_window_tokens * 0.01)))
