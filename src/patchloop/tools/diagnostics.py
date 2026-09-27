"""Bounded, deterministic next-step suggestions for tool failures."""

from __future__ import annotations

from patchloop.domain import ToolFailureV1


def suggestions_for(failure: ToolFailureV1, available_tools: set[str]) -> list[str]:
    code = failure.code
    if code == "unknown_tool":
        return ["Choose a tool from the current tool list."]
    if code == "empty_path":
        return ["Use '.' for the repository root, or provide a repository-relative path."]
    if code in {"invalid_arguments", "invalid_line_range"}:
        return ["Correct the indicated argument fields and submit a new call."]
    if code in {
        "path_outside_workspace",
        "protected_resource",
        "permission_denied",
        "approval_denied",
    }:
        return ["Stop accessing this target and follow the authorized scope."]
    if code in {"plan_required", "replan_required"}:
        plans = [
            name
            for name in ("update_todo_status", "rewrite_todo_list", "update_plan")
            if name in available_tools
        ]
        return (
            [f"Update the plan with {', '.join(plans)} before retrying."]
            if plans
            else ["Update the plan through an available planning tool before retrying."]
        )
    if code in {"file_not_found", "not_a_file", "file_exists"}:
        return ["Check the repository-relative path and current file type."]
    if code == "file_precondition_changed":
        return ["Discard the old candidate, reobserve the file, and submit a new call."]
    if code in {"edit_match_missing", "edit_match_ambiguous"}:
        actions: list[str] = []
        if "read_file" in available_tools:
            actions.append("Read the target file again to obtain current text.")
        elif "search_text" in available_tools:
            actions.append("Search the allowed target for a current exact fragment.")
        actions.append("Use a narrower exact match in a new edit call.")
        return actions
    if code == "effect_outcome_unknown":
        return ["Confirm the existing recovery outcome before any new write."]
    return ["Inspect the recorded execution evidence before choosing a new action."]
