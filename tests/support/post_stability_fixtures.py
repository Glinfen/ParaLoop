"""Small synthetic sources for the real diagnostic adapter and Runtime templates."""

import json
from pathlib import Path

from benchmarks.post_stability_common import REVISION, output_root
from benchmarks.run_post_stability_diagnostics import make_repair
from patchloop.domain import ContextFeaturesV1, Task, TaskBudget, TaskExecutionConfig
from patchloop.evaluation.swebench import write_json
from patchloop.providers.base import ModelMessage, ModelResponse, ModelUsage, ProviderRequest


def summary(oversized=False):
    return json.dumps(
        {
            "constraints": ["read only"],
            "paths": ["source.py"],
            "decisions": [],
            "failures": ["unverified dependency"],
            "tests": ["not run"],
            "unfinished": ["x" * 7200] if oversized else ["inspect dependency"],
            "next_step": "inspect source",
        }
    )


def fixture(binding):
    usage = ModelUsage(
        input_tokens=100, output_tokens=10, input_tokens_reported=True, output_tokens_reported=True
    )
    full = ProviderRequest(
        request_id="ds3-D0-02-full",
        task_id="ds3-D0-02",
        step_index=0,
        purpose="epoch_compression",
        max_output_tokens=2048,
        messages=(ModelMessage(role="user", content="Summarize history"),),
    )
    task = Task(
        id="source",
        goal="inspect source",
        repository=str(Path.cwd()),
        budget=TaskBudget(max_context_tokens=64000, max_output_tokens=32000),
        execution=TaskExecutionConfig(
            exploration_policy="bounded_v1",
            prompt_cache_layout="append_only",
            append_only_optimization="layered_v1",
            tool_contract_version="recovery_v1",
            context_features=ContextFeaturesV1(),
        ),
    )
    data = {
        "short_request": ProviderRequest(
            request_id="ds3-D0-01-short",
            task_id="ds3-D0-01",
            step_index=0,
            purpose="agent_step",
            max_output_tokens=8192,
            messages=(ModelMessage(role="user", content="Reply with exactly PATCHLOOP_DIAG_OK"),),
        ).model_dump(mode="json"),
        "full_request": full.model_dump(mode="json"),
        "fallback_response": ModelResponse(
            content=summary(True), usage=usage, finish_reason="stop"
        ).model_dump(mode="json"),
        "intent": {
            "request_id": full.request_id,
            "source_epoch_id": "initial",
            "source_fingerprint": "1" * 64,
            "source_message_count": 2,
            "history_cursor": 2,
            "target_epoch_id": "initial-layered-1",
            "hard": True,
            "compression_policy": "summary_repair_v1",
        },
        "task": task.model_dump(mode="json"),
        "builder": {"ordinary_limit": 63000, "summary_cap": 2048, "max_output_tokens": 8192},
        "publication": {
            "epoch_id": "initial-layered-1",
            "messages": [],
            "tools": [],
            "state": {"goal_ref": "root-goal"},
            "notes": [],
            "environment": None,
        },
    }
    data["fallback_repair_request"] = make_repair(
        data, ModelResponse.model_validate(data["fallback_response"]), binding
    ).model_dump(mode="json")
    return data


def setup_batch(root, binding, *, parent_cost="8.92242164"):
    parent = root / "parent.json"
    write_json(
        parent,
        {
            "limit_cny": "25",
            "entries": {
                "parent": {"state": "settled", "cost_cny": parent_cost, "cap_cny": "25"},
            },
        },
    )
    from benchmarks.post_stability_common import ref

    lock = {"parent_ledger": ref(root, parent)}
    stage = output_root(root) / "D0"
    stage.mkdir(parents=True)
    auth = {"revision": REVISION, "protocol_lock": {"sha256": "frozen"}}
    return stage, auth, lock, fixture(binding)
