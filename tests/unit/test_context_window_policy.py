import pytest
from pydantic import ValidationError

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig
from patchloop.providers.base import ModelMessage, ProviderRequest
from patchloop.providers.context_budget import admit_context
from patchloop.providers.contracts import ProviderBinding, validate_context_window
from patchloop.runtime import AgentRuntime


def binding(capacity=128000):
    data = AgentRuntime._binding_for_provider(None, None).model_dump(mode="json")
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
