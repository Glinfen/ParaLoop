"""Synthetic source evidence, explicitly distinct from v3's missing response body."""

import json
from pathlib import Path

from patchloop.compaction_config import TieredCompactionConfig
from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider
from patchloop.providers.base import ModelResponse, ModelUsage
from patchloop.tools import ToolContext, ToolGateway
from patchloop.tools.readonly import ReadFileTool

USAGE = ModelUsage(
    input_tokens=100, output_tokens=20, input_tokens_reported=True, output_tokens_reported=True
)
SUMMARY = {
    "constraints": ["preserve source evidence"],
    "paths": ["large.txt"],
    "decisions": [],
    "failures": [],
    "tests": ["not run"],
    "unfinished": ["review evidence"],
    "next_step": "report findings",
}


def config(**updates):
    return TieredCompactionConfig(
        **{
            "tier_limits_local_units": {"small": 1024, "medium": 2048, "large": 4096},
            "selection_max_output_tokens": 512,
            "summary_output_token_limits": (512, 1024, 2048),
            "dialogue_reserve_local_units": 9000,
            "summary_language": "zh-CN",
            "prompt_version": "tiered_compaction_v1",
            **updates,
        }
    )


def response(value, **kwargs):
    return ModelResponse(
        content=json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value,
        usage=USAGE,
        **kwargs,
    )


def selected(tier="small"):
    return response({"status": "selected", "tier": tier, "reason": "必要事实较少"})


def summary(text=None, tier="small"):
    value = dict(SUMMARY)
    if text is not None:
        value["unfinished"] = [text]
    return response({"status": "summary", "tier": tier, "summary": value})


def setup_runtime(tmp_path: Path, candidates, *, runtime_class=None, tier_config=None):
    from patchloop.runtime import AgentRuntime

    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    # Whole-line presentation must retain enough evidence to reach the trigger.
    # A single 24 KB line is omitted by the existing static tool-batch limit.
    (repo / "large.txt").write_text("source evidence\n" * 1500, encoding="utf-8")
    read = ModelResponse(
        tool_calls=[
            ToolCall(
                id="read-large",
                name="read_file",
                arguments={"path": "large.txt", "max_chars": 16000},
            )
        ],
        usage=USAGE,
    )
    provider = FakeProvider([read, *candidates, response("Done.")])
    store = SQLiteStore(tmp_path / "state.sqlite")
    gateway = ToolGateway(ToolContext(repo), [ReadFileTool()])
    task = Task(
        goal="Read evidence and report; preserve source facts.",
        repository=str(repo),
        budget=TaskBudget(max_steps=3, max_context_tokens=12000, max_tool_output_chars=20000),
        execution=TaskExecutionConfig(
            append_only_optimization="layered_v1",
            compression_policy="tiered_summary_v1",
            tiered_compaction=tier_config or config(),
        ),
    )
    runtime = (runtime_class or AgentRuntime)(provider, gateway, state_store=store)
    return runtime, task, provider, store
