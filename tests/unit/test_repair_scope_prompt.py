import hashlib

import pytest

from patchloop.context.prompts import (
    LAYERED_NOTES_V2,
    LAYERED_SYSTEM_PROMPT,
    LAYERED_TODO_V2,
    REPAIR_SCOPE_CHECK_V1,
    layered_system_prompt,
)


@pytest.mark.parametrize("todo", ["legacy_v1", "adaptive_v1"])
@pytest.mark.parametrize("notes", ["legacy_v1", "on_demand_v1"])
def test_scope_prompt_preserves_legacy_bytes_and_appends_frozen_block(todo, notes):
    old = LAYERED_TODO_V2 if todo == "adaptive_v1" else LAYERED_SYSTEM_PROMPT
    if notes == "on_demand_v1":
        old += "\n" + LAYERED_NOTES_V2
    assert layered_system_prompt(todo, notes) == old
    assert layered_system_prompt(todo, notes, "off") == old
    assert (
        layered_system_prompt(todo, notes, "scope_check_v1") == old + "\n\n" + REPAIR_SCOPE_CHECK_V1
    )
    assert hashlib.sha256(REPAIR_SCOPE_CHECK_V1.encode()).hexdigest() == (
        "20a401eab3df5b3b9d6d674cf19f23651cafa125d33976a3bc241279dc2188a1"
    )


def test_unknown_scope_prompt_rejected():
    with pytest.raises(ValueError):
        layered_system_prompt(repair_scope_policy="scope_check_v2")


@pytest.mark.parametrize("todo", ["legacy_v1", "adaptive_v1"])
def test_feedback_prompt_replaces_mandatory_todo_rules_and_preserves_scope_block(todo):
    from patchloop.context.prompts import SYSTEM_PROMPT, system_prompt

    prompt = layered_system_prompt(todo, "on_demand_v1", "off", "feedback_v1")
    scoped = layered_system_prompt(todo, "on_demand_v1", "scope_check_v1", "feedback_v1")
    assert scoped == prompt + "\n\n" + REPAIR_SCOPE_CHECK_V1
    assert "prerequisite for editing or testing" in prompt
    assert "before retrying" not in prompt
    assert "Replan when verification fails" not in prompt
    assert "rewrite_todo_list" in prompt and "update_plan" not in prompt
    assert system_prompt("legacy_limits_v1") == SYSTEM_PROMPT
    basic = system_prompt("feedback_v1")
    assert "update_plan" in basic and "rewrite_todo_list" not in basic
    assert "before any write" not in basic
