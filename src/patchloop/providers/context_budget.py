"""Shared admission in estimated tokens; estimates are not tokenizer measurements."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from pydantic import BaseModel, ConfigDict

from patchloop.compaction_config import TieredCompactionConfig
from patchloop.providers.base import ModelMessage, ProviderRequest
from patchloop.providers.continuation import estimate_continuation_tokens
from patchloop.providers.contracts import ProviderBinding

ESTIMATOR_VERSION = "request_projection_v2"
SEPARATED_ESTIMATOR_VERSION = "request_projection_v3"


class WindowBudgetSnapshot(BaseModel):
    """Frozen v2 planning units; output allowance is independent of input ceilings."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    policy: str = "separated_v2"
    estimator_version: str = SEPARATED_ESTIMATOR_VERSION
    M: int
    G: int
    C: int
    H: int
    B: int
    D: int
    P: int
    W: int
    S: int
    L: int
    binding_fingerprint: str
    tier_config_hash: str


def window_budget(
    context_tokens: int, binding: ProviderBinding, config: TieredCompactionConfig | None
) -> WindowBudgetSnapshot:
    if config is None or config.compression_instruction_reserve_units is None:
        raise ValueError("context_budget_configuration_invalid: separated configuration required")
    c, g, d, p = (
        context_tokens,
        binding.generation.max_output_tokens,
        config.dialogue_reserve_local_units,
        config.compression_instruction_reserve_units,
    )
    if any(type(v) is not int or v <= 0 for v in (c, g, d, p)):
        raise ValueError("context_budget_configuration_invalid: positive integer budgets required")
    h = math.ceil(c / 4)
    b, w, target = c + h, c + h + d + p, c - h
    m, s = binding.capabilities.context_window_tokens, context_safety_units(binding)
    if target <= 0 or g > binding.capabilities.max_output_tokens or w + g + s > m:
        raise ValueError(
            f"context_budget_configuration_invalid: W={w}, G={g}, S={s}, M={m}, L={target}"
        )
    return WindowBudgetSnapshot(
        M=m,
        G=g,
        C=c,
        H=h,
        B=b,
        D=d,
        P=p,
        W=w,
        S=s,
        L=target,
        binding_fingerprint=binding.fingerprint,
        tier_config_hash=hashlib.sha256(
            json.dumps(
                config.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest(),
    )


class ContextAdmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    estimator_version: str = ESTIMATOR_VERSION
    estimated_input_tokens: int
    guard_input_units: int
    requested_output_tokens: int
    task_input_limit: int | None
    model_window_limit: int
    single_window_limit: int | None = None
    request_input_limit: int | None = None
    failed_constraints: tuple[str, ...] = ()
    safety_units: int = 0
    continuation_estimated_units: int = 0
    continuation_increment_units: int = 0
    fits: bool
    limiting_constraint: str | None


def projection_units(request: ProviderRequest, *, version: str | None = None) -> tuple[int, int]:
    version = version or request.input_estimator_version
    projection = {
        "messages": [message.model_dump(mode="json") for message in request.messages],
        "tools": [tool.model_dump(mode="json") for tool in request.tools],
        "output_schema": request.output_schema,
    }
    estimated = 0
    for message in request.messages:
        # Responses replays native items instead of visible content/tool_calls.
        if (
            version == SEPARATED_ESTIMATOR_VERSION
            and message.continuation is not None
            and message.continuation.responses_items
        ):
            estimated += 4 + estimate_continuation_tokens(message)
            continue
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
    request_input_limit: int | None = None,
) -> ContextAdmission:
    """Compare input, output and safety in a single estimated-token unit."""
    if request_input_limit is not None and single_window_limit is not None:
        raise ValueError("request_input_limit and single_window_limit are mutually exclusive")
    version = (
        SEPARATED_ESTIMATOR_VERSION
        if request_input_limit is not None
        else request.input_estimator_version
    )
    estimated, guard = projection_units(request, version=version)
    output = (
        binding.generation.max_output_tokens
        if request.max_output_tokens is None
        else request.max_output_tokens
    )
    failures = []
    if task_input_limit is not None and estimated > task_input_limit:
        failures.append("task_input_limit")
    if request_input_limit is not None and estimated > request_input_limit:
        failures.append("request_input_limit")
    if single_window_limit is not None and estimated + output + safety_units > single_window_limit:
        failures.append("single_window_limit")
    if guard + output + safety_units > binding.capabilities.context_window_tokens:
        failures.append("model_window_limit")
    limiting = failures[0] if failures else None
    return ContextAdmission(
        estimator_version=version,
        continuation_estimated_units=sum(estimate_continuation_tokens(m) for m in request.messages),
        continuation_increment_units=estimated
        - projection_units(
            request.model_copy(
                update={
                    "messages": tuple(
                        m.model_copy(update={"continuation": None}) for m in request.messages
                    )
                }
            ),
            version=version,
        )[0],
        estimated_input_tokens=estimated,
        guard_input_units=guard,
        requested_output_tokens=output,
        task_input_limit=task_input_limit,
        model_window_limit=binding.capabilities.context_window_tokens,
        single_window_limit=single_window_limit,
        request_input_limit=request_input_limit,
        failed_constraints=tuple(failures),
        safety_units=safety_units,
        fits=limiting is None,
        limiting_constraint=limiting,
    )


def context_safety_units(binding: ProviderBinding) -> int:
    return min(2048, max(256, math.ceil(binding.capabilities.context_window_tokens * 0.01)))


def soft_context_pressure(
    request: ProviderRequest, *, anchor: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Use a durable ordinary receipt only for append-only soft pressure."""
    raw = projection_units(request)[0]
    result = {
        "raw_input_units": raw,
        "soft_pressure_units": raw,
        "measurement_source": "local",
        "estimator_version": request.input_estimator_version,
        "safety_margin": 1.1,
    }
    if anchor is None:
        return result
    count = anchor["message_count"]
    prefix = request.messages[:count]
    if (
        count > len(request.messages)
        or anchor["epoch"] != request.epoch_generation
        or anchor["task_id"] != request.task_id
        or anchor["schema_fingerprint"] != input_schema_fingerprint(request)
        or anchor["prefix_fingerprints"] != [message_fingerprint(m) for m in prefix]
        or any(m.continuation is not None for m in request.messages)
        or anchor["reported_input"] <= 0
    ):
        return result
    delta = projection_units(
        request.model_copy(
            update={"messages": request.messages[count:], "tools": (), "output_schema": None}
        )
    )[0]
    # The empty tools projection belongs to the anchored input, not the suffix.
    delta -= math.ceil(len(b"[]") / 3)
    return {
        **result,
        "soft_pressure_units": math.ceil((anchor["reported_input"] + delta) * 1.1),
        "measurement_source": "reported_usage_anchor",
        "anchor": anchor,
    }


def message_fingerprint(message: ModelMessage) -> str:
    return hashlib.sha256(
        json.dumps(
            message.model_dump(mode="json"),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def input_schema_fingerprint(request: ProviderRequest) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "tools": [t.model_dump(mode="json") for t in request.tools],
                "schema": request.output_schema,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def input_fingerprint(request: ProviderRequest) -> str:
    """Identity shared by trigger and send checks, independent of receipt metadata."""
    return hashlib.sha256(
        json.dumps(
            {
                "messages": [m.model_dump(mode="json") for m in request.messages],
                "tools": [t.model_dump(mode="json") for t in request.tools],
                "output_schema": request.output_schema,
                "max_output_tokens": request.max_output_tokens,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
