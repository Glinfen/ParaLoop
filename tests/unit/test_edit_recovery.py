import json

import pytest

from patchloop.context.engine import ContextEngine
from patchloop.context.history import history_id
from patchloop.context.tool_batch import bound_tool_batch, rebound_tool_batch
from patchloop.domain import TaskExecutionConfig, ToolCall, ToolResult, ValidationRecord
from patchloop.providers.base import ModelMessage
from patchloop.security import SecretRedactor
from patchloop.tools import (
    PermissionLevel,
    RunCommandTool,
    RunTestsTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
)
from patchloop.tools.edit_observation import edit_display, observe_edit
from patchloop.verification import repeat_check_feedback


def test_multiline_replace_preserves_each_matched_line_ending(tmp_path):
    from patchloop.tools.write import ReplaceTextInput, ReplaceTextTool

    path = tmp_path / "mixed.txt"
    path.write_bytes(b"one\r\ntwo\r\none\ntwo\n")
    edit = ReplaceTextInput(
        path="mixed.txt", old_text="one\ntwo", new_text="three\nfour", expected_occurrences=2
    )
    gateway = ToolGateway(
        ToolContext(tmp_path),
        [ReplaceTextTool()],
        policy=ToolPolicy(
            frozenset({PermissionLevel.WRITE}),
            require_plan_for_mutations=False,
            approval_threshold=None,
        ),
    )
    result = gateway.execute("edit", ToolCall(name="replace_text", arguments=edit.model_dump()))
    assert result.success, result.output
    assert path.read_bytes() == b"three\r\nfour\r\nthree\nfour\n"


@pytest.mark.parametrize(
    "field,value",
    [
        ("output_recovery_policy", "history_hint_v1"),
        ("edit_recovery_policy", "last_edit_v1"),
        ("repair_feedback_policy", "repeat_check_v1"),
    ],
    ids=["output", "edit", "feedback"],
)
def test_recovery_config_opt_in_frozen(field, value):
    assert field not in TaskExecutionConfig().model_dump()
    assert field not in TaskExecutionConfig.for_new_task().model_dump()
    config = TaskExecutionConfig.for_new_task(**{field: value}, tool_contract_version="recovery_v1")
    assert config.enabled_capabilities == {field: value}
    assert TaskExecutionConfig.model_validate_json(config.model_dump_json()) == config
    with pytest.raises(ValueError):
        setattr(config, field, "off")
    with pytest.raises(ValueError):
        TaskExecutionConfig(**{field: value})


@pytest.mark.parametrize(
    "changes,match",
    [
        ({"edit_recovery_policy": "last_edit_v1"}, "recovery_v1"),
        (
            {
                "repair_feedback_policy": "repeat_check_v1",
                "tool_recovery_policy": "legacy_limits_v1",
            },
            "feedback_v1",
        ),
    ],
)
def test_recovery_config_rejects_missing_contract(changes, match):
    with pytest.raises(ValueError, match=match):
        TaskExecutionConfig.for_new_task(**changes)


@pytest.mark.parametrize("tool", [RunTestsTool, RunCommandTool])
@pytest.mark.parametrize("enabled", [True, False])
def test_history_hint_schema_and_validation_prevent_backend_call(tmp_path, tool, enabled):
    class Sandbox:
        name = "local"
        calls = 0

        def execute(self, *args, **kwargs):
            from patchloop.sandbox import SandboxResult

            self.calls += 1
            return SandboxResult(exit_code=0, output="ok", backend="local")

    sandbox = Sandbox()
    context = ToolContext(tmp_path, sandbox)
    context.tool_contract_version = "recovery_v1"
    context.tool_output_policy = "bounded_evidence_v2"
    context.output_recovery_policy = "history_hint_v1" if enabled else "legacy_v1"
    gateway = ToolGateway(
        context,
        [tool()],
        policy=ToolPolicy(frozenset({PermissionLevel.EXECUTE}), require_plan_for_mutations=False),
    )
    schema = gateway.specifications()[0].parameters["properties"]["max_output_chars"]
    assert schema["maximum"] == (8000 if enabled else 200000 if tool is RunTestsTool else 100000)
    command = ["python", "-m", "pytest"] if tool is RunTestsTool else ["git", "status"]
    result = gateway.execute(
        "t", ToolCall(name=tool.name, arguments={"command": command, "max_output_chars": 30000})
    )
    assert sandbox.calls == (0 if enabled else 1)
    assert result.success is not enabled
    if enabled:
        assert result.failure.code == "invalid_arguments"
        assert "8000" in result.failure.message and "read_history" in result.failure.message
        assert result.validation.termination == "not_started"


@pytest.mark.parametrize(
    "before,after,path,status,removed",
    [
        ("def a(): pass\n", "def b(): pass\n", "a.py", "checked", 1),
        ("class A:\n    def run(self): pass\n", "pass\n", "a.py", "checked", 2),
        ("def a(): pass\n", "x=(", "a.py", "checked", None),
        ("old\n", "new\n", "a.txt", "checked", None),
        ("x\n" * 4001, "pass\n", "a.py", "skipped", None),
        ("#" + "x" * (256 * 1024), "pass", "a.py", "skipped", None),
        ("pass\n", "pass\n", "a.py", "checked", 0),
    ],
    ids=["rename", "class", "syntax", "text", "lines", "bytes", "unchanged"],
)
def test_edit_observation_structural_semantics(before, after, path, status, removed):
    result = observe_edit("edit", path, before, after)
    assert result.analysis_status == status
    assert result.removed_definition_count == removed
    assert result.before_lines == len(before.splitlines())
    assert result.after_lines == len(after.splitlines())
    assert (
        ContextEngine.estimate_message(
            ModelMessage(role="tool", content=json.dumps(edit_display(result), ensure_ascii=False))
        )
        <= 256
    )


def test_edit_observation_big_deletion_can_be_syntax_clean():
    before = "\n".join(f"def item_{i}(): return {i}" for i in range(100))
    result = observe_edit("edit", "a.py", before, "pass\n")
    compile("pass\n", "a.py", "exec")
    assert result.large_reduction and result.deleted_lines == 100
    assert result.removed_definition_count == 100
    assert len(result.removed_definitions) == 8


@pytest.mark.parametrize(
    "readable,missing,status",
    [(True, {}, "complete"), (True, {"check": 200}, "partial"), (False, {}, "unavailable")],
)
def test_output_access_survives_budget_reallocation(readable, missing, status):
    streams = {
        "stdout": "FIRST\n" + "x" * 10000 + "\nLAST",
        "stderr": "ERROR\n" + "坏" * 6000 + "\nEND",
    }
    result = ToolResult(
        call_id="check",
        tool_name="run_tests",
        success=False,
        output=json.dumps(
            {
                "output": streams,
                "output_presentation": "head_tail_v1",
                "output_truncated": True,
                "output_access": {
                    "requested_chars": 8000,
                    "effective_display_cap_chars": 8000,
                    "capture_status": "complete",
                },
            }
        ),
    )
    original = result.model_dump_json()
    messages = bound_tool_batch(
        "task",
        [result],
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_output_policy="bounded_evidence_v2",
        tool_result_presentation="compact_v1",
        output_recovery_policy="history_hint_v1",
        recoverable_calls={"check"} if readable else set(),
        capture_missing=missing,
    )
    reduced = rebound_tool_batch(
        messages, per_tool_chars=1700, fits=lambda batch: sum(len(m.content) for m in batch) < 1700
    )
    for message in (*messages, *reduced):
        value = json.loads(message.content)
        access = value["output_access"]
        assert access["visible_body_chars"] == sum(len(text) for text in value["output"].values())
        assert access["display_omitted"] and access["capture_status"] == status
        assert access["history_readable"] is readable
        if readable:
            assert access["next_read"] == {"ref": value["history_ref"], "offset": 0, "limit": 4000}
        else:
            assert "next_read" not in access
        assert value["output"]["stdout"].startswith("FIRST") and value["output"]["stdout"].endswith(
            "LAST"
        )
    assert original == result.model_dump_json()


@pytest.mark.parametrize("per_tool_chars", [450, 8000])
def test_edit_observation_optional_metadata_cannot_overflow_minimum(per_tool_chars):
    result = ToolResult(
        call_id="edit",
        tool_name="write_file",
        success=True,
        edit_observation=observe_edit(
            "edit", "long/" * 500 + "a.py", "def a(): pass\n" * 100, "pass"
        ),
    )
    messages = bound_tool_batch(
        "t",
        [result],
        per_tool_chars=per_tool_chars,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        edit_restore_access={
            "edit": {"arguments": {"path": "x" * 10000, "source_call_id": "edit"}}
        },
    )
    assert len(messages[0].content) <= per_tool_chars
    assert "restore_access" not in json.loads(messages[0].content)


def check_result(
    call_id, *, outcome="failed", reason="nonzero_exit", command=None, cwd=None, environment=None
):
    return ToolResult(
        call_id=call_id,
        tool_name="run_tests",
        success=outcome == "succeeded",
        validation=ValidationRecord(
            schema_version=1,
            call_id=call_id,
            tool_name="run_tests",
            passed=outcome == "succeeded",
            command_kind="test",
            termination="exited",
            command_outcome=outcome,
            reason_code=reason,
            effective_command=command or ["python", "-m", "pytest", "test_a.py"],
            effective_cwd=cwd,
            workspace_ref="repo",
            environment_ref=environment or {"backend": "local"},
            output_ref=f"tool-result:{call_id}",
        ),
    )


def test_repeat_check_uses_prefix_dedup_and_success_segments():
    records = [
        check_result("a"),
        check_result("b"),
        ToolResult(call_id="edit", tool_name="write_file", success=True),
        check_result("c"),
        check_result("d"),
    ]
    refs = {call_id: f"history:{history_id('t', f'tool-result:{call_id}')}" for call_id in "abcd"}
    assert not repeat_check_feedback("t", records[:3], readable_refs=refs)
    hints = repeat_check_feedback("t", records, readable_refs=refs)
    assert set(hints) == {"c"}
    assert hints["c"]["evidence_refs"] == [refs["b"], refs["c"]]
    assert repeat_check_feedback("t", records + records, readable_refs=refs) == hints
    records += [check_result("ok", outcome="succeeded", reason="command_succeeded")]
    records += [check_result(f"new{i}") for i in range(3)]
    records += [check_result("ok2", outcome="succeeded", reason="command_succeeded")]
    records += [check_result(f"last{i}") for i in range(3)]
    assert set(repeat_check_feedback("t", records, readable_refs=refs)) == {"c", "new2"}


@pytest.mark.parametrize("available", [(), ("a", "b")], ids=["none", "recent-partial"])
def test_repeat_check_omits_unreadable_refs_without_changing_trigger(available):
    refs = {
        call_id: f"history:{history_id('t', f'tool-result:{call_id}')}" for call_id in available
    }
    hints = repeat_check_feedback(
        "t", [check_result(call_id) for call_id in "abc"], readable_refs=refs
    )
    assert set(hints) == {"c"}
    assert hints["c"]["failure_count"] == 3
    assert hints["c"]["evidence_refs"] == ([refs["b"]] if "b" in refs else [])


@pytest.mark.parametrize(
    "change",
    [
        {"cwd": "other"},
        {"environment": {"backend": "docker", "image_id": "other"}},
        {"command": ["python", "-m", "pytest", "test_b.py"]},
        {"reason": "no_tests"},
    ],
)
def test_repeat_check_does_not_merge_different_checks(change):
    assert not repeat_check_feedback(
        "t", [check_result("a"), check_result("b"), check_result("c", **change)], readable_refs={}
    )


def test_repeat_check_shown_once_and_optional_under_budget():
    records = [check_result(str(i)) for i in range(3)]
    refs = {r.call_id: f"history:{history_id('t', f'tool-result:{r.call_id}')}" for r in records}
    hints = repeat_check_feedback("t", records, readable_refs=refs)
    messages = bound_tool_batch(
        "t",
        records,
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        repair_feedback=hints,
    )
    assert ["repair_feedback" in json.loads(m.content) for m in messages] == [False, False, True]
    reduced = rebound_tool_batch(messages, per_tool_chars=300, fits=lambda _: True)
    assert all("repair_feedback" not in json.loads(m.content) for m in reduced)


@pytest.mark.parametrize("timeout", [False, True])
def test_output_access_partial_capture_independent_of_head_tail(tmp_path, timeout):
    from patchloop.sandbox import SandboxResult, SandboxTimeoutError
    from patchloop.sandbox_output import CapturedOutput

    class Sandbox:
        name = "local"

        def execute(self, *args, **kwargs):
            if timeout:
                error = SandboxTimeoutError("timeout")
                error.captured = CapturedOutput(stdout_history="saved part")
                raise error
            return SandboxResult(
                exit_code=1,
                output="saved part",
                backend="local",
                history_stdout="saved part",
                history_capture_incomplete=True,
                history_missing_bytes=30,
            )

    context = ToolContext(tmp_path, Sandbox())
    context.tool_contract_version = "recovery_v1"
    context.tool_output_policy = "bounded_evidence_v2"
    context.output_recovery_policy = "history_hint_v1"
    gateway = ToolGateway(
        context,
        [RunTestsTool()],
        policy=ToolPolicy(frozenset(PermissionLevel), require_plan_for_mutations=False),
    )
    result = gateway.execute("t", ToolCall(id="check", name="run_tests", arguments={}))
    value = json.loads(result.output)
    assert value["output_access"]["capture_status"] == "partial"
    assert context.raw_history_capture[1]


def test_edit_observation_write_failure_is_not_reported_as_completed(tmp_path, monkeypatch):
    from patchloop.tools import WriteFileTool, write

    (tmp_path / "a.py").write_text("pass", encoding="utf-8")
    context = ToolContext(tmp_path)
    context.edit_recovery_policy = "last_edit_v1"
    context.tool_contract_version = "recovery_v1"

    def reject(*args, **kwargs):
        raise OSError("write failed")

    monkeypatch.setattr(write, "_atomic_write", reject)
    gateway = ToolGateway(
        context,
        [WriteFileTool()],
        policy=ToolPolicy(frozenset(PermissionLevel), require_plan_for_mutations=False),
    )
    result = gateway.execute(
        "t", ToolCall(name="write_file", arguments={"path": "a.py", "content": "x=1"})
    )
    assert not result.success and result.edit_observation is None
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "pass"


def test_restore_file_refuses_symlink_before_loading_snapshot(tmp_path, monkeypatch):
    from pathlib import Path

    from patchloop.tools.contracts import ToolContractError
    from patchloop.tools.write import RestoreFileInput, restore_source

    context = ToolContext(tmp_path)
    context.edit_recovery_policy = "last_edit_v1"
    actual = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path.name == "linked.py" or actual(path))
    with pytest.raises(ToolContractError) as failure:
        restore_source(RestoreFileInput(path="linked.py", source_call_id="edit"), context)
    assert failure.value.failure.code == "restore_conflict"
    assert not (tmp_path / "linked.py").exists()


def test_restore_file_write_path_requires_live_lease(tmp_path):
    from patchloop.tools.write import _write_with_ownership

    source = tmp_path / "a.py"
    source.write_text("user text", encoding="utf-8")

    class Ledger:
        def assert_owned(self):
            raise RuntimeError("lease lost")

    context = ToolContext(tmp_path, ledger=Ledger())
    with pytest.raises(RuntimeError, match="lease lost"):
        _write_with_ownership(context, source, "restore target", original_content="user text")
    assert source.read_text(encoding="utf-8") == "user text"
