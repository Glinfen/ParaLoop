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
