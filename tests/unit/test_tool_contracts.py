"""Versioned argument and failure contracts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from patchloop.cli import app
from patchloop.domain import ErrorKind, TaskExecutionConfig, ToolCall, ToolResult
from patchloop.execution.models import Effect
from patchloop.tools import ListFilesTool, ReadFileTool, SearchTextTool, ToolContext, ToolGateway
from patchloop.tools.contracts import ERROR_KINDS


def gateway(repository: Path) -> ToolGateway:
    context = ToolContext(repository)
    context.tool_contract_version = "recovery_v1"
    return ToolGateway(context, [ListFilesTool(), ReadFileTool(), SearchTextTool()])


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_path_is_argument_failure_in_prepare_and_execute(
    tmp_path: Path,
    value: str,
) -> None:
    tool_gateway = gateway(tmp_path)
    call = ToolCall(name="search_text", arguments={"query": "x", "path": value})
    prepared = tool_gateway.prepare_call("task", call)
    result = tool_gateway.execute("task", call)
    assert prepared.failure is not None
    assert prepared.failure.code == "empty_path"
    assert prepared.failure.category == "input"
    assert result.error_kind is ErrorKind.INVALID_ARGUMENTS
    assert result.failure is not None
    assert result.failure.code == prepared.failure.code
    assert result.failure.backend_invoked is False
    assert "'.'" in result.output


def test_legacy_result_and_config_omit_new_defaults() -> None:
    result = ToolResult(call_id="x", tool_name="read_file", success=True)
    assert "failure" not in result.model_dump(mode="json")
    assert "tool_contract_version" not in TaskExecutionConfig().model_dump(mode="json")
    assert TaskExecutionConfig.model_validate({}).tool_contract_version == "legacy_v1"
    with pytest.raises(ValidationError):
        TaskExecutionConfig(tool_contract_version="future_v1")  # type: ignore[arg-type]


def test_recovery_read_file_line_range_is_schema_failure(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    tool_gateway = gateway(tmp_path)
    call = ToolCall(name="read_file", arguments={"path": "a.txt", "start_line": 2, "end_line": 1})
    result = tool_gateway.execute("task", call)
    assert result.failure is not None
    assert result.failure.code == "invalid_line_range"
    assert result.failure.backend_invoked is False


def test_recovery_path_separators_share_policy_and_access(tmp_path: Path) -> None:
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "a.txt").write_text("one", encoding="utf-8")
    tool_gateway = gateway(tmp_path)
    result = tool_gateway.execute(
        "task",
        ToolCall(
            name="read_file",
            arguments={"path": "folder\\a.txt"},
        ),
    )
    assert result.success
    assert "one" in result.output


def test_protected_resource_is_not_read(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("secret", encoding="utf-8")
    result = gateway(tmp_path).execute(
        "task",
        ToolCall(
            name="read_file",
            arguments={"path": ".env"},
        ),
    )
    assert not result.success
    assert result.error_kind is ErrorKind.PATH_DENIED
    assert result.failure is not None
    assert result.failure.code == "protected_resource"
    assert "secret" not in result.output


def test_path_outside_workspace_is_denied_before_backend(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (tmp_path / "outside.txt").write_text("private", encoding="utf-8")
    tool_gateway = gateway(repository)
    call = ToolCall(name="read_file", arguments={"path": "../outside.txt"})
    prepared = tool_gateway.prepare_call("task", call)
    result = tool_gateway.execute("task", call)
    assert prepared.failure is not None
    assert prepared.failure.code == "path_outside_workspace"
    assert result.failure is not None
    assert result.failure.code == prepared.failure.code
    assert result.failure.backend_invoked is False
    assert result.error_kind is ErrorKind.PATH_DENIED
    assert "private" not in result.output


def test_failure_matrix_freezes_codes_and_safety_categories() -> None:
    path = Path(__file__).parents[1] / "fixtures" / "failure_evidence" / "tool_contract_matrix.json"
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    assert len(cases) >= 14
    for case in cases:
        assert ERROR_KINDS[case["code"]].value == case["error_kind"]
        if case["category"] == "security":
            assert not case["correctable"]


def test_cli_lists_recovery_history_tool_only_when_selected() -> None:
    runner = CliRunner()
    legacy = runner.invoke(app, ["tools"])
    recovery = runner.invoke(app, ["tools", "--tool-contract-version", "recovery_v1"])
    assert legacy.exit_code == recovery.exit_code == 0
    assert "read_history" not in {tool["name"] for tool in json.loads(legacy.output)}
    assert "read_history" in {tool["name"] for tool in json.loads(recovery.output)}


def test_legacy_effect_fingerprint_ignores_absent_recovery_fields() -> None:
    effect = Effect(
        id="effect",
        task_id="task",
        step_id="step",
        batch_position=0,
        provider_call_id="call",
        tool_name="read_file",
    )
    baseline = effect.content_fingerprint()
    stored = effect.model_dump(mode="json")
    assert "preparation_failure" not in stored
    assert "tool_contract_version" not in stored
    assert Effect.model_validate(stored).content_fingerprint() == baseline
    upgraded = effect.model_copy(update={"tool_contract_version": "recovery_v1"})
    assert upgraded.content_fingerprint() != baseline
