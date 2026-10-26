import pytest
from pydantic import ValidationError

from patchloop.domain import (
    Plan,
    PlanItem,
    PromptCacheLayout,
    StepStatus,
    Task,
    TaskExecutionConfig,
    TaskStatus,
)


def test_repair_scope_config_compatibility_roundtrip_and_frozen():
    old = TaskExecutionConfig.model_validate_json("{}")
    assert old.repair_scope_policy == "off"
    assert "repair_scope_policy" not in old.model_dump()
    assert TaskExecutionConfig.for_new_task().repair_scope_policy == "off"
    enabled = TaskExecutionConfig.for_new_task(repair_scope_policy="scope_check_v1")
    assert TaskExecutionConfig.model_validate_json(enabled.model_dump_json()) == enabled
    with pytest.raises(ValidationError, match="frozen"):
        enabled.repair_scope_policy = "off"


@pytest.mark.parametrize(
    "values",
    [
        {"repair_scope_policy": "invalid"},
        {"repair_scope_policy": "scope_check_v1"},
        {"repair_scope_policy": "scope_check_v1", "append_only_optimization": "layered_v1"},
        {"repair_scope_policy": "scope_check_v1", "prompt_cache_layout": "legacy"},
    ],
)
def test_repair_scope_rejects_invalid_config(values):
    with pytest.raises(ValidationError):
        TaskExecutionConfig(**values)


def test_task_allows_valid_lifecycle(tmp_path: object) -> None:
    task = Task(goal="Fix pagination", repository=str(tmp_path))

    task.transition(TaskStatus.RUNNING)
    task.transition(TaskStatus.COMPLETED, message="Fixed and verified")

    assert task.status is TaskStatus.COMPLETED
    assert task.result == "Fixed and verified"


def test_task_rejects_invalid_transition(tmp_path: object) -> None:
    task = Task(goal="Fix pagination", repository=str(tmp_path))

    with pytest.raises(ValueError, match="invalid task transition"):
        task.transition(TaskStatus.COMPLETED)


def test_plan_rejects_multiple_running_items() -> None:
    with pytest.raises(ValidationError, match="at most one running item"):
        Plan(
            items=[
                PlanItem(description="First", status=StepStatus.RUNNING),
                PlanItem(description="Second", status=StepStatus.RUNNING),
            ]
        )


def test_balanced_append_only_optimization_requires_append_only_layout() -> None:
    with pytest.raises(ValidationError, match="requires append_only prompt layout"):
        TaskExecutionConfig(
            prompt_cache_layout=PromptCacheLayout.LEGACY,
            append_only_optimization="balanced_v1",
        )

    execution = TaskExecutionConfig(
        prompt_cache_layout=PromptCacheLayout.APPEND_ONLY,
        append_only_optimization="balanced_v1",
    )
    assert execution.append_only_optimization == "balanced_v1"


def test_new_tasks_default_to_optimized_append_only() -> None:
    execution = Task(goal="Inspect", repository="repo").execution
    assert execution.prompt_cache_layout is PromptCacheLayout.APPEND_ONLY
    assert execution.append_only_optimization == "harness_v1"


def test_harness_soft_mid_is_opt_in_frozen_and_persisted():
    default = TaskExecutionConfig()
    assert default.harness_summary_mid_units is None
    assert "harness_summary_mid_units" not in default.model_dump()
    configured = TaskExecutionConfig(harness_summary_mid_units=1024)
    assert TaskExecutionConfig.model_validate_json(configured.model_dump_json()) == configured
    with pytest.raises(ValidationError, match="frozen"):
        configured.harness_summary_mid_units = 2048


@pytest.mark.parametrize("value", [0, 127, 32769, True, 128.5, "1024"])
def test_harness_soft_mid_rejects_invalid_units(value):
    with pytest.raises(ValidationError):
        TaskExecutionConfig(harness_summary_mid_units=value)


@pytest.mark.parametrize("optimization", ["baseline_v1", "balanced_v1", "layered_v1"])
def test_harness_soft_mid_requires_harness(optimization):
    with pytest.raises(ValidationError, match="requires append_only/harness_v1"):
        TaskExecutionConfig(
            append_only_optimization=optimization,
            harness_summary_mid_units=1024,
        )


def test_task_execution_workspace_limits_round_trip_and_default_compatibility() -> None:
    legacy = TaskExecutionConfig.model_validate(
        {"sandbox_backend": "docker", "sandbox_image": "image:tag"}
    )
    configured = TaskExecutionConfig(
        sandbox_workspace_limit_mb=256,
        sandbox_workspace_inode_limit=8192,
    )

    assert legacy.sandbox_workspace_limit_mb is None
    assert legacy.sandbox_workspace_inode_limit == 65_536
    assert TaskExecutionConfig.model_validate_json(configured.model_dump_json()) == configured


def test_tool_recovery_policy_defaults_roundtrip_and_frozen():
    from patchloop.domain import TaskReport

    old = TaskExecutionConfig.model_validate_json("{}")
    assert old.legacy_limits_enforced
    assert "tool_recovery_policy" not in old.model_dump()
    assert TaskExecutionConfig.model_validate_json(old.model_dump_json()) == old
    new = TaskExecutionConfig.for_new_task()
    assert new.tool_recovery_policy == "feedback_v1"
    assert not new.legacy_limits_enforced
    assert TaskExecutionConfig.model_validate_json(new.model_dump_json()) == new
    assert TaskExecutionConfig.for_new_task(
        tool_recovery_policy="legacy_limits_v1"
    ).legacy_limits_enforced
    with pytest.raises(ValidationError):
        TaskExecutionConfig(tool_recovery_policy="invalid")
    with pytest.raises(ValidationError, match="frozen"):
        new.tool_recovery_policy = "legacy_limits_v1"
    report = TaskReport(summary="old")
    assert (
        not {"tool_recovery_policy", "legacy_limits_enforced", "plan_revision_updates"}
        & report.model_dump().keys()
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("post_edit_diagnostics", "python_compile_v1"),
        ("command_output_presentation", "head_tail_v1"),
        ("environment_observation", "workspace_v1"),
        ("command_workdir_policy", "repository_relative_v1"),
        ("tool_scheduling_policy", "read_parallel_v1"),
    ],
)
def test_capabilities_are_opt_in_frozen_and_round_trip(field, value):
    from patchloop.domain import CAPABILITY_DEFAULTS, TaskExecutionConfig

    assert not (CAPABILITY_DEFAULTS.keys() & TaskExecutionConfig().model_dump().keys())
    assert not TaskExecutionConfig.for_new_task().enabled_capabilities
    config = TaskExecutionConfig.for_new_task(
        **{field: value}, command_execution_policy="sandboxed_argv_v1"
    )
    assert config.enabled_capabilities == {field: value}
    assert TaskExecutionConfig.model_validate_json(config.model_dump_json()) == config
    with pytest.raises(ValueError):
        setattr(config, field, CAPABILITY_DEFAULTS[field])


@pytest.mark.parametrize(
    "options",
    [
        {"command_output_presentation": "head_tail_v1"},
        {"environment_observation": "workspace_v1"},
        {"command_workdir_policy": "repository_relative_v1"},
        {"tool_scheduling_policy": "unbounded"},
    ],
)
def test_capabilities_reject_unsupported_configuration(options):
    from patchloop.domain import TaskExecutionConfig

    with pytest.raises(ValueError):
        TaskExecutionConfig(**options)
