"""One-shot attribution probes over frozen inputs; never execute model tool calls.

The caller must freeze the phase authorization, aggregate cap and prior fees before
running these probes. This reuses production transport, admission and CNY receipts;
it is not an Agent loop or an end-to-end acceptance runner.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from benchmarks.framework_execution import DeferredClient
from benchmarks.post_stability_common import digest, read, ref, sha
from patchloop.context.presentation import semantic_hash
from patchloop.evaluation.retrieval_cny import CnyTrialProvider
from patchloop.evaluation.swebench import write_json
from patchloop.providers.base import ModelMessage, ModelResponse, ProviderRequest, ToolSpec
from patchloop.providers.context_budget import admit_context, context_safety_units
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import ProviderBinding

PROMPT = (
    "Checkpoint diagnostic. Answer the original user task now using only the evidence "
    "already present in this conversation. Do not call tools or obtain new evidence. "
    "State supported findings and preserve their conditions; identify missing links "
    "as uncertainties instead of inferring them. Follow the original answer format. "
    "An incomplete investigation may legitimately produce a partial answer."
)


def freeze_probes(root, source_path, directory, name, binding, *, cap_cny="1.5"):
    source = read(source_path)
    publication_path = source_path.with_name("publication.json")
    published = read(publication_path)
    if published["source_sha256"] != sha(source_path):
        raise ValueError("publication source identity mismatch")
    source_hash = semantic_hash(
        {
            "epoch": source["epoch_id"],
            "messages": source["messages"],
            "tools": source["tools"],
        }
    )
    if (
        source_hash != source["source_fingerprint"]
        or source_hash != published["intent"]["source_fingerprint"]
    ):
        raise ValueError("capture source fingerprint mismatch")
    state = published["intent"].get("tiered_state") or {}
    reduction = state.get("reduction_plan")
    if not reduction:
        raise ValueError("three-arm probe requires the actual saved reduction plan")
    variants = {
        "raw": source["messages"],
        "reduced": reduction["messages"],
        "published": published["messages"],
    }
    manifests = []
    for arm, messages in variants.items():
        identity = (
            "pair-"
            + digest(
                {
                    "name": name,
                    "arm": arm,
                    "source": sha(source_path),
                    "publication": sha(publication_path),
                    "prompt": PROMPT,
                    "binding": binding.fingerprint,
                }
            )[:48]
        )
        request = ProviderRequest(
            request_id=identity,
            task_id=identity,
            step_index=0,
            purpose="agent_step",
            messages=tuple(
                [ModelMessage.model_validate(m) for m in messages]
                + [ModelMessage(role="user", content=PROMPT)]
            ),
            tools=tuple(ToolSpec.model_validate(t) for t in source["tools"]),
            max_output_tokens=binding.generation.max_output_tokens,
            input_estimator_version="request_projection_v3",
        )
        safety = context_safety_units(binding)
        admission = admit_context(
            request,
            binding,
            safety_units=safety,
            request_input_limit=binding.capabilities.context_window_tokens
            - binding.generation.max_output_tokens
            - safety,
        )
        if not admission.fits:
            raise ValueError(f"paired input does not fit: {name}/{arm}")
        manifest = {
            "revision": "frozen-context-pair-v1",
            "name": name,
            "arm": arm,
            "identity": identity,
            "source": ref(root, source_path),
            "publication": ref(root, publication_path),
            "prior_compactions": source["prior_compactions"],
            "binding": binding.model_dump(mode="json"),
            "cap_cny": cap_cny,
            "request": request.model_dump(mode="json"),
            "admission": admission.model_dump(mode="json"),
            "scope": "same-history one-shot diagnosis; no tool execution; not task acceptance",
        }
        path = directory / f"{name}-{arm}.json"
        if path.exists() and read(path) != manifest:
            raise ValueError("frozen probe already differs")
        write_json(path, manifest)
        manifests.append(path)
    return manifests


def run_probe(root, manifest, output, *, provider=None, clock=lambda: datetime.now(UTC)):
    """Resume a saved response without sending; ambiguous receipts always stop."""
    for key in ("source", "publication"):
        if sha(root / manifest[key]["path"]) != manifest[key]["sha256"]:
            raise ValueError("frozen probe evidence changed")
    binding = ProviderBinding.model_validate(manifest["binding"])
    request = ProviderRequest.model_validate(manifest["request"])
    if request.request_id != manifest["identity"]:
        raise ValueError("probe identity mismatch")
    safety = context_safety_units(binding)
    admission = admit_context(
        request,
        binding,
        safety_units=safety,
        request_input_limit=binding.capabilities.context_window_tokens
        - binding.generation.max_output_tokens
        - safety,
    )
    if not admission.fits or admission.model_dump(mode="json") != manifest["admission"]:
        raise ValueError("frozen probe admission changed")
    output.mkdir(parents=True, exist_ok=True)
    lock = output / "manifest.json"
    if lock.exists() and read(lock) != manifest:
        raise ValueError("output belongs to another probe")
    write_json(lock, manifest)
    response_path = output / "response.json"
    input_digest = ContinuationCodec.input_digest(
        request.model_dump(
            mode="json",
            exclude={"request_id", "total_timeout_seconds"},
        )
    )

    class SaveResponse:
        name = "frozen-pair-response-capture"

        def complete_request(self, value, *, control=None, on_event=None):
            client = provider if provider is not None else DeferredClient(root, binding)

            def observe(event):
                with (output / "events.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(event.model_dump_json() + "\n")
                if on_event is not None:
                    on_event(event)

            response = client.complete_request(value, control=control, on_event=observe)
            write_json(
                response_path,
                {
                    "input_digest": input_digest,
                    "response_sha256": ContinuationCodec.response_digest(response),
                    "response": response.model_dump(mode="json"),
                },
            )
            return response

    metered = CnyTrialProvider(
        SaveResponse(),
        binding,
        Decimal(manifest["cap_cny"]),
        output / "receipt.json",
        clock=clock,
        peak_upper_bound=True,
        input_ceiling=binding.capabilities.context_window_tokens,
    )
    if metered.requests:
        if metered.unknown or not response_path.exists() or len(metered.requests) != 1:
            raise ValueError("existing probe needs receipt audit; never resend")
        saved = read(response_path)
        response = ModelResponse.model_validate(saved["response"])
        receipt = metered.requests[0]
        if (
            saved["input_digest"] != input_digest
            or receipt["input_digest"] != input_digest
            or receipt["request_id"] != request.request_id
            or receipt["state"] != "settled"
            or receipt["outcome"] != "succeeded"
            or saved["response_sha256"] != ContinuationCodec.response_digest(response)
            or receipt["usage"] != response.usage.model_dump(mode="json")
        ):
            raise ValueError("saved probe response differs from receipt")
    else:
        if response_path.exists():
            raise ValueError("response without receipt; audit required")
        response = metered.complete_request(request)
    if metered.unknown:
        raise ValueError("probe usage unknown")
    result = {
        "identity": request.request_id,
        "mode": "frozen_context_probe",
        "task_status": "diagnostic_completed",
        "configuration": manifest["arm"],
        "passed": not response.tool_calls,
        "cost_cny": str(metered.spent),
        "usage_known": True,
        "api_requests": len(metered.requests),
        "semantic_review": "pending",
        "tool_calls_not_executed": len(response.tool_calls),
        "report": {"summary": response.content},
        "manifest_sha256": digest(manifest),
        "response_sha256": sha(response_path),
        "receipt_sha256": sha(output / "receipt.json"),
    }
    summary = {"stop_reason": None, "results": [result]}
    if (output / "summary.json").exists() and read(output / "summary.json") != summary:
        raise ValueError("saved probe outcome changed")
    write_json(output / "summary.json", summary)
    return result
