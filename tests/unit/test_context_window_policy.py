import pytest
from pydantic import ValidationError

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig
from patchloop.execution.model_calls import binding_for_provider
from patchloop.providers.base import ModelMessage, ProviderRequest
from patchloop.providers.context_budget import admit_context
from patchloop.providers.contracts import ProviderBinding, validate_context_window


def binding(capacity=128000):
    data = binding_for_provider(None, None).model_dump(mode="json")
    data["capabilities"]["context_window_tokens"] = capacity
    data["capabilities"]["max_output_tokens"] = 8192
    data["generation"]["max_output_tokens"] = 8192
    data["fingerprint"] = ""
    return ProviderBinding.model_validate(data)


def test_window_is_derived_and_preserves_serialization():
    budget = TaskBudget(max_context_tokens=64000)
    assert budget.single_window_tokens == 96768
    assert "single_window_tokens" not in budget.model_dump()
    assert TaskBudget.model_validate_json(budget.model_dump_json()) == budget
    assert validate_context_window(64000, binding(96768)) == 96768


def test_invalid_context_is_rejected_when_provider_is_bound():
    with pytest.raises(ValidationError, match="unreasonable max_context_tokens=64000"):
        Task(
            goal="invalid context",
            repository=".",
            budget=TaskBudget(max_context_tokens=64000),
            execution=TaskExecutionConfig(provider=binding(96767)),
        )


@pytest.mark.parametrize(
    "text", ["x" * 200000, "中" * 70000, '\\"' * 60000], ids=["ascii", "chinese", "escaped"]
)
def test_compaction_can_exceed_history_limit_in_shared_token_units(text):
    request = ProviderRequest(
        request_id="q1",
        task_id="task",
        step_index=0,
        purpose="epoch_compression",
        messages=(ModelMessage(role="user", content=text),),
        max_output_tokens=4096,
    )
    budget = TaskBudget(max_context_tokens=64000)
    admission = admit_context(request, binding(), single_window_limit=budget.single_window_tokens)
    assert admission.estimated_input_tokens > budget.max_context_tokens
    assert admission.guard_input_units == admission.estimated_input_tokens
    assert admission.fits
    total = admission.estimated_input_tokens + admission.requested_output_tokens
    assert admit_context(request, binding(), single_window_limit=total).fits
    rejected = admit_context(request, binding(), single_window_limit=total - 1)
    assert rejected.limiting_constraint == "single_window_limit"


def v2_config():
    from patchloop.compaction_config import tiered_experiment_profile

    return tiered_experiment_profile("tiers-1024-2048-4096-evidence-window-v2")


def wide_binding(g=65536, capacity=128000):
    data = binding(capacity).model_dump(mode="json")
    data["capabilities"]["max_output_tokens"] = 65536
    data["generation"]["max_output_tokens"] = g
    data["fingerprint"] = ""
    return ProviderBinding.model_validate(data)


def test_v2_request_input_and_model_limits_are_independent():
    from patchloop.prompt_cache.coordinator import compute_prefix_budget
    from patchloop.providers.context_budget import window_budget

    config = v2_config()
    snapshot = window_budget(32000, wide_binding(), config)
    assert (snapshot.B, snapshot.W, snapshot.L) == (40000, 60480, 24000)
    assert window_budget(32000, wide_binding(8192), config).W == snapshot.W
    request = ProviderRequest(
        request_id="v2",
        task_id="v2",
        step_index=0,
        purpose="agent_step",
        messages=(ModelMessage(role="user", content='中文\\"' * 100),),
    )
    measured = admit_context(request, wide_binding())
    assert admit_context(
        request, wide_binding(), request_input_limit=measured.estimated_input_tokens
    ).fits
    limited = admit_context(
        request, wide_binding(), request_input_limit=measured.estimated_input_tokens - 1
    )
    assert limited.failed_constraints == ("request_input_limit",)
    capacity = measured.estimated_input_tokens + 65536 + 256
    assert admit_context(request, wide_binding(capacity=capacity), safety_units=256).fits
    rejected = admit_context(
        request,
        wide_binding(capacity=capacity - 1),
        safety_units=256,
        request_input_limit=measured.estimated_input_tokens - 1,
    )
    assert rejected.failed_constraints == ("request_input_limit", "model_window_limit")
    with pytest.raises(ValueError, match="mutually exclusive"):
        admit_context(request, wide_binding(), request_input_limit=40000, single_window_limit=60480)
    with pytest.raises(ValueError, match="context_budget_configuration_invalid"):
        window_budget(32000, wide_binding(capacity=127000), config)
    prefix = compute_prefix_budget(TaskBudget(), wide_binding(), [], tiered_compaction=config)
    assert prefix.soft_limit == 32000 and prefix.ordinary_limit == 40000
    assert prefix.window_budget.G == 65536


def test_v2_configuration_roundtrip_and_legacy_omission():
    cfg = v2_config()
    assert "context_budget_policy" not in TaskExecutionConfig().model_dump()
    assert "selection_max_output_tokens" not in cfg.model_dump()
    with pytest.raises(ValueError, match="forbids"):
        type(cfg).model_validate({**cfg.model_dump(), "selection_max_output_tokens": 2048})
    with pytest.raises(ValueError, match="separated_v2"):
        TaskExecutionConfig(
            append_only_optimization="layered_v1",
            compression_policy="tiered_summary_v1",
            tiered_compaction=cfg,
        )
    task = Task(
        goal="test",
        repository=".",
        execution=TaskExecutionConfig(
            context_budget_policy="separated_v2",
            append_only_optimization="layered_v1",
            compression_policy="tiered_summary_v1",
            tiered_compaction=cfg,
            provider=wide_binding(),
        ),
    )
    assert Task.model_validate_json(task.model_dump_json()) == task


def test_v2_partition_preserves_parallel_tools_and_latest_correction():
    from patchloop.context.compaction import partition_history
    from patchloop.domain import ToolCall as ModelToolCall

    messages = [
        ModelMessage(role="system", content="root"),
        ModelMessage(role="assistant", content="old" * 1000),
        ModelMessage(
            role="assistant",
            content="",
            tool_calls=[
                ModelToolCall(id="a", name="read", arguments={}),
                ModelToolCall(id="b", name="read", arguments={}),
            ],
        ),
        ModelMessage(role="tool", tool_call_id="a", content="甲" * 9000),
        ModelMessage(role="tool", tool_call_id="b", content="乙"),
        ModelMessage(role="user", content="correction"),
    ]
    partition = partition_history(messages, root_count=1, required_indices={5}, target=24000)
    assert partition["retained_verbatim"] == [2, 3, 4, 5]
    reduced = partition_history(
        messages, root_count=1, required_indices={5}, target=24000, tail_group_limit=1
    )
    assert reduced["summarized"] == [1, 2, 3, 4]
    assert sorted(
        reduced["root"]
        + reduced["summarized"]
        + reduced["retained_verbatim"]
        + reduced["independent_layer"]
    ) == list(range(6))
