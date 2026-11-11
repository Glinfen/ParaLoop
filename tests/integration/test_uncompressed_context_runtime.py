"""Uncompressed controls retain history or stop; they never fabricate a model baseline."""

import pytest

from patchloop.domain import TaskExecutionConfig, TaskStatus
from patchloop.events import EventLogger
from patchloop.providers.base import ModelResponse
from patchloop.providers.contracts import ProviderBinding
from tests.support.fragment_fixtures import setup_fragment_runtime
from tests.support.runtime_hooks import WriterHookRuntime


@pytest.mark.parametrize("resume", [False, True])
def test_uncompressed_crosses_trigger_with_identical_prefix_and_resumes(tmp_path, resume):
    class InterruptOnce(WriterHookRuntime):
        armed = resume

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            if self.armed and checkpoint.next_step_index == 10:
                self.armed = False
                raise KeyboardInterrupt("saved uncompressed boundary")

    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path, runtime_class=InterruptOnce
    )
    task.execution = TaskExecutionConfig.model_validate(
        {
            **task.execution.model_dump(),
            "context_retention_policy": "uncompressed_v1",
        }
    )
    original = provider.complete

    def complete(messages, tools):
        if counts["reads"] == 16:
            provider.requests.append((list(messages), list(tools)))
            return ModelResponse(content="Done.")
        return original(messages, tools)

    provider.complete = complete
    if resume:
        with pytest.raises(KeyboardInterrupt, match="saved uncompressed"):
            runtime.run(task)
        result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    else:
        result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_compactions == checkpoint.context_reductions == 0
    assert checkpoint.last_tiered_compaction is None
    assert counts["summaries"] == counts["selects"] == 0
    for previous, current in zip(provider.requests, provider.requests[1:], strict=False):
        assert current[0][: len(previous[0])] == previous[0]
    events = EventLogger(tmp_path / "trace.jsonl").read()
    triggers = [e.data for e in events if e.type == "context.trigger"]
    assert any(t["would_trigger"] for t in triggers)
    assert all(not t["triggered"] for t in triggers)
    assert not any(e.type == "context.local_rebase" for e in events)
    # A resumed task cannot be switched to the other arm under the same identity.
    saved = store.get_task(task.id)
    saved.execution = saved.execution.model_copy(update={"context_retention_policy": "managed_v1"})
    assert (
        runtime._assembly.lifecycle.context_identity(saved, checkpoint.tool_specifications)
        != checkpoint.context_config_hash
    )


def test_uncompressed_stops_before_sending_over_capacity_without_shrinking_output(tmp_path):
    runtime, task, provider, store, counts = setup_fragment_runtime(tmp_path)
    task.execution = TaskExecutionConfig.model_validate(
        {
            **task.execution.model_dump(),
            "context_retention_policy": "uncompressed_v1",
        }
    )
    binding = runtime.provider_binding.model_dump(mode="json")
    binding["capabilities"]["context_window_tokens"] = 48000
    binding["capabilities"]["max_output_tokens"] = 8192
    binding["fingerprint"] = ""
    runtime.provider_binding = ProviderBinding.model_validate(binding)
    result = runtime.run(task)
    assert result.runtime_condition.value == "paused"
    assert result.report.summary.startswith("capacity_limited:")
    assert counts["summaries"] == counts["selects"] == 0
    events = EventLogger(tmp_path / "trace.jsonl").read()
    stopped = [e.data for e in events if e.type == "context.capacity_limited"]
    assert len(stopped) == 1 and not stopped[0]["fits"]
    admissions = [e.data for e in events if e.type == "context.admission"]
    assert admissions and all(a["fits"] for a in admissions)
    assert all(a["requested_output_tokens"] == 8192 for a in admissions)
    assert len(provider.requests) == len(admissions)
    checkpoint = store.get_checkpoint(task.id)
    assert checkpoint.context_compactions == checkpoint.context_reductions == 0
    assert checkpoint.messages[: len(provider.requests[-1][0])] == provider.requests[-1][0]


def test_uncompressed_policy_is_explicit_and_requires_the_supported_context_path():
    assert "context_retention_policy" not in TaskExecutionConfig().model_dump()
    with pytest.raises(ValueError, match="uncompressed_v1 requires"):
        TaskExecutionConfig(context_retention_policy="uncompressed_v1")
