"""Verify the new live runner's interruption/recovery and mechanical verdict without network."""

import json
from pathlib import Path

import pytest

from benchmarks.harness_baseline_smoke import run, scenario_files
from patchloop.domain import ToolCall
from patchloop.providers import FakeProvider, ModelResponse, ModelUsage
from patchloop.providers.contracts import ProviderBinding
from patchloop.runtime import AgentRuntime


@pytest.mark.parametrize(
    ("scenario", "soft_mid"), [("baseline", None), ("task_local", None), ("task_local", 128)]
)
def test_live_runner_requires_compaction_and_reuses_durable_summary(
    tmp_path, monkeypatch, scenario, soft_mid
):
    files = scenario_files(scenario)

    class FixtureProvider(FakeProvider):
        def __init__(self):
            super().__init__([])
            self.index = 0
            self.summaries = 0

        def complete(self, messages, tools):
            usage = ModelUsage(
                input_tokens=100,
                output_tokens=20,
                input_tokens_reported=True,
                output_tokens_reported=True,
            )
            if "PATCHLOOP_CHECKPOINT_HARNESS_V1" in messages[-1].content:
                self.summaries += 1
                summary = {
                    "constraints": [],
                    "paths": files[: self.index],
                    "decisions": [],
                    "failures": [],
                    "tests": [],
                    "unfinished": files[self.index :],
                    "next_step": "Continue reading the next unread file.",
                }
                if soft_mid is not None:
                    summary = {"tier": "low", "summary": summary}
                return ModelResponse(
                    content=json.dumps(summary),
                    usage=usage,
                )
            if self.index < len(files):
                path = files[self.index]
                self.index += 1
                return ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id=f"read-{self.index}",
                            name="read_file",
                            arguments={"path": path},
                        )
                    ],
                    usage=usage,
                )
            return ModelResponse(
                content=json.dumps(
                    {
                        "owner": "northgate",
                        "ttl_seconds": 211,
                        "final_marker": "BASELINE-END-7429",
                    }
                ),
                usage=usage,
            )

    provider = FixtureProvider()
    monkeypatch.setattr(
        "benchmarks.harness_baseline_smoke.ProviderFactory.create", lambda *args: provider
    )
    config = AgentRuntime._binding_for_provider(None, None).model_dump(mode="json")
    config["generation"]["max_output_tokens"] = 8192
    config["capabilities"]["max_output_tokens"] = 8192
    config["capabilities"]["context_window_tokens"] = 128000
    config["fingerprint"] = ""
    binding = ProviderBinding.model_validate(config)
    provider.binding = binding
    output = tmp_path / "run"
    run(binding, Path("unused.env"), output, scenario, soft_mid)
    report = json.loads((output / "engineering-checks.json").read_text())
    assert report["passed"], report["failed_checks"]
    assert report["compactions"] == provider.summaries >= 2
    assert report["fixture_answer_matches"]
