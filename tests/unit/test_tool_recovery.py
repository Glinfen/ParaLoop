"""Committed-result recovery accounting stays stable across irrelevant changes."""

from __future__ import annotations

from patchloop.domain import (
    ArgumentFailureDetails,
    EditMatchDetails,
    ErrorKind,
    ToolCall,
    ToolFailureV1,
    ToolResult,
)
from patchloop.execution.tool_recovery import (
    RecoveryEvidenceV1,
    ToolRecoveryStateV1,
    observe_committed_result,
)


def failed(call: ToolCall, failure: ToolFailureV1, kind: ErrorKind) -> ToolResult:
    return ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=False,
        error_kind=kind,
        output=failure.message,
        failure=failure,
    )


def test_empty_path_ignores_search_query_and_replay() -> None:
    state = ToolRecoveryStateV1()
    first = ToolCall(id="one", name="search_text", arguments={"query": "a", "path": ""})
    second = ToolCall(id="two", name="search_text", arguments={"query": "b", "path": ""})
    failure = ToolFailureV1(
        code="empty_path",
        phase="arguments",
        category="input",
        message="Use '.'",
        field_paths=["path"],
        resource_key="empty-path",
        backend_invoked=False,
        details=ArgumentFailureDetails(issue="empty"),
    )
    state, first_events = observe_committed_result(
        state,
        first,
        failed(first, failure, ErrorKind.INVALID_ARGUMENTS),
        RecoveryEvidenceV1(),
        max_repeated_errors=2,
    )
    replayed, events = observe_committed_result(
        state,
        first,
        failed(first, failure, ErrorKind.INVALID_ARGUMENTS),
        RecoveryEvidenceV1(),
        max_repeated_errors=2,
    )
    assert replayed == state and events == []
    state, second_events = observe_committed_result(
        state,
        second,
        failed(second, failure, ErrorKind.INVALID_ARGUMENTS),
        RecoveryEvidenceV1(),
        max_repeated_errors=2,
    )
    assert len(state.groups) == 1
    assert state.cursor == 2
    assert [event.kind for event in first_events] == ["failure_observed"]
    assert [event.kind for event in second_events] == [
        "failure_observed",
        "retry_limit_reached",
    ]


def test_edit_mismatch_groups_old_text_and_requires_actual_change() -> None:
    state = ToolRecoveryStateV1()
    for index, text in enumerate(("foo", "bar"), start=1):
        call = ToolCall(
            id=str(index), name="replace_text", arguments={"path": "a.txt", "old_text": text}
        )
        failure = ToolFailureV1(
            code="edit_match_missing",
            phase="precondition",
            category="precondition",
            message="missing",
            resource_key="a.txt",
            backend_invoked=False,
            details=EditMatchDetails(
                path="a.txt",
                file_sha256="a" * 64,
                expected_occurrences=1,
                actual_occurrences=0,
            ),
        )
        state, _ = observe_committed_result(
            state,
            call,
            failed(call, failure, ErrorKind.EXECUTION_ERROR),
            RecoveryEvidenceV1(resource_version="a" * 64),
            max_repeated_errors=3,
        )
    assert len(state.groups) == 1
    assert next(iter(state.groups.values())).failure_count == 2
    for index, changed in ((3, False), (4, True)):
        call = ToolCall(id=str(index), name="apply_patch", arguments={"path": "a.txt"})
        result = ToolResult(call_id=call.id, tool_name=call.name, success=True)
        state, events = observe_committed_result(
            state,
            call,
            result,
            RecoveryEvidenceV1(file_changed=changed),
            max_repeated_errors=3,
        )
        assert ("issue_resolved" in [event.kind for event in events]) is changed


def test_reading_and_plan_updates_do_not_reset_failure_count() -> None:
    state = ToolRecoveryStateV1()
    bad = ToolCall(id="bad", name="replace_text", arguments={"path": "a.txt"})
    failure = ToolFailureV1(
        code="edit_match_ambiguous",
        phase="precondition",
        category="precondition",
        message="ambiguous",
        resource_key="a.txt",
        backend_invoked=False,
        details=EditMatchDetails(
            path="a.txt", file_sha256="a" * 64, expected_occurrences=1, actual_occurrences=2
        ),
    )
    state, _ = observe_committed_result(
        state,
        bad,
        failed(bad, failure, ErrorKind.EXECUTION_ERROR),
        RecoveryEvidenceV1(),
        max_repeated_errors=3,
    )
    for name in ("read_file", "update_plan"):
        call = ToolCall(id=name, name=name, arguments={"path": "a.txt"})
        state, _ = observe_committed_result(
            state,
            call,
            ToolResult(call_id=call.id, tool_name=name, success=True),
            RecoveryEvidenceV1(result_ref=f"history:{name}"),
            max_repeated_errors=3,
        )
    group = next(iter(state.groups.values()))
    assert group.failure_count == 1
    assert group.resolved_by_call_id is None
    assert len(group.evidence_refs) == 2
