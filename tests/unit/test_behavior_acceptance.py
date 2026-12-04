from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchloop.agent_loop.run_policies import review_final
from patchloop.domain import Task, TaskReport, ToolCall, ToolResult, ValidationRecord
from patchloop.execution.models import PolicyFacts
from patchloop.persistence import SQLiteStore
from patchloop.project.behavior import (
    DeclareBehaviorTool,
    _local_evidence,
    check_behavior_record,
    declarations,
    frozen_handoff,
    handoff_gap,
    result_status,
    run_feedback,
)
from patchloop.project.behavior import test_kind as classify_test
from patchloop.project.behavior_models import (
    BehaviorExample,
    BehaviorObservation,
    BehaviorSource,
    DeclareBehavior,
    missing_joint,
)
from patchloop.project.behavior_models import test_digest as content_digest
from patchloop.project.behavior_replay import verification_view
from patchloop.project.checks import CheckFailure
from patchloop.project.models import ArtifactManifest
from patchloop.project.worker_tests import collect_worker_tests
from patchloop.tools.base import ToolContext
from patchloop.tools.gateway import ToolGateway
from patchloop.workspace.git import GitAdapter
from patchloop.workspace.models import VerificationRecord
from patchloop.workspace.ownership import VerificationChangedWorkspace


def test_advisory_handoff_includes_shell_and_yarn_receipts_without_replay(tmp_path):
    store = SQLiteStore(tmp_path / "state.db")
    task = Task(repository=str(tmp_path), goal="Read the avatar label")
    store.create_task(task)
    runs = []
    for argv, code, archived in (
        (["sh", "-c", "yarn test tests/wrapped.test.js"], 1, True),
        (["yarn", "test", "avatar.test.js"], 0, True),
        (["yarn", "test", "--token", "private-example-value"], 1, False),
        (["git", "diff", "--", "tests/avatar.test.js"], 0, True),
    ):
        call = ToolCall(name="run_command", arguments={"command": argv, "workdir": "ui"})
        if archived:
            store.append_history(
                task.id,
                source_key=f"tool-request:{call.id}",
                kind="tool_request",
                call_id=call.id,
                content=call.model_dump_json(),
            )
        runs.append(
            ValidationRecord(
                tool_name=call.name,
                call_id=call.id,
                passed=code == 0,
                exit_code=code,
                command_outcome="failed" if code else "succeeded",
                termination="exited",
                command_kind="diagnostic",
                schema_version=1,
                effective_command=argv,
                details="private command output",
            )
        )
    task.report = TaskReport(
        summary="Opening the avatar should announce Room avatar.", validations=runs
    )
    manifest = ArtifactManifest(checked_base="base", paths={"test_deleted.py": None})
    handoff = collect_worker_tests(store, task, manifest, "worker-commit")
    assert handoff.worker_note == task.report.summary
    assert handoff.test_files == ("ui/avatar.test.js",)
    assert [(r.call_id, r.exit_code) for r in handoff.local_runs] == [
        (r.call_id, r.exit_code) for r in runs[:3]
    ]
    shell, yarn, missing = handoff.local_runs
    assert "sh" in shell.command_display and shell.workdir == yarn.workdir == "ui"
    assert missing.workdir is None
    assert "private" not in handoff.model_dump_json()


@pytest.mark.parametrize("version", ["legacy_v1", "recovery_v1"])
def test_registration_schema_and_correction_match_the_worker_gateway(tmp_path, version):
    context = ToolContext(tmp_path)
    context.tool_contract_version = version
    tool = DeclareBehaviorTool(SimpleNamespace(), SimpleNamespace(repair_origin=None))
    gateway = ToolGateway(context, [tool])
    (spec,) = gateway.specifications()
    assert "examples" not in spec.parameters
    example_request = {"example": source("test", "revision", b"").example.model_dump(mode="json")}
    blocked_request = {"blocked_reason": "offline"}
    example = DeclareBehavior.model_validate(example_request).example
    assert example and example.test_path in example.command
    assert DeclareBehavior.model_validate(blocked_request).blocked_reason
    help_text = spec.parameters["$defs"]["BehaviorExample"]["properties"]["command"]["description"]
    assert "direct test runner" in help_text
    for argv, issue in (
        (["sh", "-c", "yarn test"], "Shell-wrapped"),
        (["yarn", "test", example.test_path], "yarn launcher"),
    ):
        call = ToolCall(
            name=tool.name,
            arguments={
                "example": {
                    **example_request["example"],
                    "command": argv,
                }
            },
        )
        prepared = gateway.prepare_call("worker", call)
        assert prepared.failure and prepared.failure.field_paths == ["example.command"]
        assert prepared.failure.backend_invoked is False
        assert issue in prepared.failure.message
        hint = prepared.failure.details.next_action
        assert hint and tool.name in hint
        rejected = gateway.execute("worker", call)
        assert not rejected.success and rejected.failure
        assert hint in rejected.output
        assert rejected.failure.message == prepared.failure.message
        assert rejected.failure.details == prepared.failure.details
    both = ToolCall(name=tool.name, arguments=example_request | blocked_request)
    failure = gateway.prepare_call("worker", both).failure
    assert failure and "either an example" in failure.message
    assert failure.details.next_action


@pytest.mark.parametrize(
    ("kind", "rc", "output", "status"),
    [
        ("python", 0, "7 passed in 0.4s", "passed"),
        ("python", 0, "Ran 2 tests\nOK (skipped=2)", "unverified"),
        ("python", 5, "no tests ran", "unverified"),
        ("python", 1, "ModuleNotFoundError: infogami", "unverified"),
        ("go", 0, "? example/pkg [no test files]", "unverified"),
        ("go", 0, "ok  example/pkg 0.014s", "unverified"),
        ("js", 0, "Tests:  3 passed, 3 total", "passed"),
        ("js", 0, "compiled successfully", "unverified"),
        ("js", 1, "FAIL RoomAvatar: wrong accessible name", "failed"),
        ("node", 0, "# pass 1\n# fail 0", "passed"),
    ],
)
def test_verified_behavior_outcome(kind, rc, output, status):
    assert result_status(kind, rc, output)[0] == status


def test_case_two_uses_the_workers_jest_receipt_after_both_rejections(tmp_path):
    path = "ui/avatar.test.js"
    (tmp_path / "ui").mkdir()
    (tmp_path / path).write_text(
        "test('avatar', () => {\n  expect(label()).toBe('Room avatar');\n});\n"
    )
    example = {
        "requirement": "Room avatar",
        "entries": ["ui:avatar"],
        "expected": "Room avatar",
        "test_path": path,
    }
    calls = []
    history = SQLiteStore(tmp_path / "history.db")
    for task_id in ("worker", "peer"):
        history.create_task(Task(id=task_id, repository=str(tmp_path), goal="Room avatar"))
    store = SimpleNamespace(
        list_committed_tool_calls=lambda task: calls,
        list_turns=lambda session: [],
        tool_call_id_for_history=history.tool_call_id_for_history,
    )
    job = SimpleNamespace(
        runtime_id="worker",
        session_id="session",
        repair_origin=None,
        repair_for=None,
        spec=SimpleNamespace(goal="Room avatar", plan_text=None),
    )
    gateway = ToolGateway(ToolContext(tmp_path), [DeclareBehaviorTool(store, job)])
    for argv, issue in [
        (["sh", "-c", "yarn test avatar.test.js"], "Shell-wrapped"),
        (["yarn", "test", "avatar.test.js"], "yarn launcher"),
        (["./node_modules/.bin/jest", "avatar.test.js"], None),
    ]:
        run = ToolCall(name="run_command", arguments={"command": argv, "workdir": "ui"})
        receipt = ToolResult(
            call_id=run.id,
            tool_name=run.name,
            success=True,
            validation=ValidationRecord(
                tool_name=run.name,
                passed=True,
                termination="exited",
                exit_code=0,
                requested_command=argv,
                effective_command=argv,
                details="Tests:  1 passed, 1 total",
            ),
        )
        calls.append((run, receipt))
        ref = history.append_history(
            job.runtime_id,
            source_key=f"tool-result:{run.id}",
            kind="tool_result",
            call_id=run.id,
            content=receipt.output,
        ).ref
        call = ToolCall(
            name="declare_behavior_check", arguments={"example": example, "run_ref": ref}
        )
        result = gateway.execute(job.runtime_id, call)
        calls.append((call, result))
        if issue:
            assert issue in run_feedback(receipt)
            assert not result.success and issue in result.output
            items, gap = frozen_handoff(store, job, tmp_path)
            assert not items and gap.local_status == "passed" and gap.test_path == path
            assert gap.call_id == run.id and gap.command == tuple(argv) and gap.workdir == "ui"
        else:
            assert run_feedback(receipt) is None
            assert result.success, result.output
            (item,) = declarations(store, job.runtime_id)
            assert (
                item.request.example.command == tuple(argv) and item.request.example.workdir == "ui"
            )
            assert item.observation.call_id == run.id and item.observation.status == "passed"
            assert frozen_handoff(store, job, tmp_path)[1] is None
    missing = ToolCall(
        name="declare_behavior_check", arguments={"example": example, "run_ref": "other-worker"}
    )
    assert not gateway.execute(job.runtime_id, missing).success
    foreign = history.append_history(
        "peer",
        source_key=f"tool-result:{run.id}",
        kind="tool_result",
        call_id=run.id,
        content="passed",
    ).ref
    unrelated = history.append_history(
        job.runtime_id, source_key="status", kind="program_publication", content=run.id
    ).ref
    for invalid in (foreign, unrelated, "history:h-" + "0" * 64):
        bad = ToolCall(name=missing.name, arguments={"example": example, "run_ref": invalid})
        assert "No matching run" in gateway.execute(job.runtime_id, bad).output
    newer = ToolCall(name=run.name, arguments=run.arguments)
    calls.append((newer, receipt.model_copy(update={"call_id": newer.id})))
    for stale_ref in (run.id, ref):
        stale = ToolCall(name=missing.name, arguments={"example": example, "run_ref": stale_ref})
        assert "superseded" in gateway.execute(job.runtime_id, stale).output


@pytest.mark.parametrize(
    ("code", "output", "status", "environment"),
    [
        (1, "Tests:  1 failed, 1 total", "failed", False),
        (1, "Cannot find module 'jest'", "unverified", True),
        (0, "process exited successfully", "unverified", False),
    ],
)
def test_unregistered_receipt_is_only_local_evidence(tmp_path, code, output, status, environment):
    argv = ["sh", "-c", "yarn test avatar.test.js"]
    run = ToolCall(name="run_command", arguments={"command": argv})
    receipt = ToolResult(
        call_id=run.id,
        tool_name=run.name,
        success=code == 0,
        validation=ValidationRecord(
            tool_name=run.name,
            passed=code == 0,
            exit_code=code,
            requested_command=argv,
            termination="exited",
            details=output,
        ),
    )
    decl = ToolCall(
        name="declare_behavior_check",
        arguments={"example": {"test_path": "missing.js", "command": argv}},
    )
    calls = [
        (run, receipt),
        (decl, ToolResult(call_id=decl.id, tool_name=decl.name, success=False)),
    ]
    store = SimpleNamespace(list_committed_tool_calls=lambda task: calls)
    gap = handoff_gap(store, "worker", calls, tmp_path, "Unavailable")
    assert gap.local_status == status and gap.environment_blocked == environment
    assert gap.test_path is None and gap.call_id == run.id
    tool = DeclareBehaviorTool(
        store,
        SimpleNamespace(runtime_id="worker", repair_origin=None),
    )
    feedback = tool.completion_feedback(tmp_path)
    assert (feedback is None) == environment
    if status == "failed":
        assert "local test run failed" in feedback
    if status == "unverified":
        assert run_feedback(receipt) is None


def test_last_rejection_keeps_the_previous_run_of_the_same_test(tmp_path):
    path = "avatar.test.js"
    (tmp_path / path).write_text("expect(label()).toBe('Room avatar');")
    shell = ["sh", "-c", "yarn test avatar.test.js"]
    run = ToolCall(name="run_command", arguments={"command": shell})
    result = ToolResult(
        call_id=run.id,
        tool_name=run.name,
        success=False,
        validation=ValidationRecord(
            tool_name=run.name, passed=False, exit_code=1, details="Tests: 1 failed, 1 total"
        ),
    )
    calls = [(run, result)]
    for argv in (shell, ["yarn", "test", path]):
        claim = ToolCall(
            name="declare_behavior_check",
            arguments={"example": {"command": argv, "test_path": path}},
        )
        calls.append((claim, ToolResult(call_id=claim.id, tool_name=claim.name, success=False)))
    store = SimpleNamespace(list_committed_tool_calls=lambda task: calls)
    gap = handoff_gap(store, "worker", calls, tmp_path, "Rejected")
    assert gap.local_status == "failed" and gap.call_id == run.id and gap.test_path == path
    edit = ToolCall(name="write_file", arguments={"path": path})
    calls.append((edit, ToolResult(call_id=edit.id, tool_name=edit.name, success=True)))
    assert handoff_gap(store, "worker", calls, tmp_path, "Rejected").local_status == "unverified"


def test_reporting_a_blocker_keeps_a_registered_failure_available_for_replay(tmp_path):
    path = "test_room.py"
    data = b"from pathlib import Path\nassert Path('room.txt').exists()\n"
    (tmp_path / path).write_bytes(data)
    example = source("worker", "rev", data).example.model_copy(update={"command": ("python", path)})
    run = ToolCall(name="run_command", arguments={"command": list(example.command)})
    receipt = ToolResult(
        call_id=run.id,
        tool_name=run.name,
        success=False,
        validation=ValidationRecord(
            tool_name=run.name, passed=False, exit_code=1, details="AssertionError"
        ),
    )
    declare = ToolCall(
        name="declare_behavior_check", arguments={"example": example.model_dump(mode="json")}
    )
    failed = BehaviorObservation(
        status="failed",
        test_kind="script",
        call_id=run.id,
        detail="test exited 1",
        test_digest=content_digest(data),
    )
    blocked = ToolCall(
        name=declare.name, arguments={"blocked_reason": "Waiting for the room fixture"}
    )
    calls = [
        (run, receipt),
        (
            declare,
            ToolResult(
                call_id=declare.id,
                tool_name=declare.name,
                success=True,
                output=failed.model_dump_json(),
            ),
        ),
        (
            blocked,
            ToolResult(
                call_id=blocked.id,
                tool_name=blocked.name,
                success=True,
                output=BehaviorObservation(
                    status="unverified", detail="worker reported a blocker"
                ).model_dump_json(),
            ),
        ),
    ]
    items, gap = frozen_handoff(
        SimpleNamespace(list_committed_tool_calls=lambda task: calls),
        SimpleNamespace(runtime_id="worker", repair_for=None),
        tmp_path,
    )
    assert items[0].request.example == example and items[0].observation == failed
    assert gap.local_status == "failed" and gap.call_id == run.id


def test_unavailable_reference_is_retained_as_a_gap_after_restore():
    case = source("worker", "rev", b"test")
    raw = case.example.model_dump(mode="json", exclude={"command"})
    declare = ToolCall(name="declare_behavior_check", arguments={"example": raw})
    result = ToolResult(
        call_id=declare.id,
        tool_name=declare.name,
        success=True,
        output=case.observation.model_copy(update={"call_id": "missing"}).model_dump_json(),
    )
    (item,) = declarations(
        SimpleNamespace(list_committed_tool_calls=lambda task: [(declare, result)]), "worker"
    )
    assert item.request.blocked_reason and item.request.example is None
    assert item.observation.status == "unverified" and item.observation.call_id == "missing"


def test_go_evidence_binds_a_fresh_run_of_the_declared_test_in_its_package():
    argv = ("go", "test", "-count=1", "-v", "-run", "^TestCleanup$", "./lib")
    case = BehaviorExample(
        requirement="clear cache",
        expected="success",
        entries=("api:clear",),
        test_path="lib/cache_test.go",
        command=argv,
    )
    code = (
        b"package lib\nfunc TestCleanup(t *testing.T) {\n"
        b' if Cleanup() != nil {\n t.Fatal("clear")\n }\n}\n'
    )
    assert classify_test(case, code) == "go"
    output = "--- PASS: TestCleanup (0.00s)\nPASS\nok example/lib 0.006s"
    assert result_status("go", 0, output, argv)[0] == "passed"
    for text in [
        output.replace("TestCleanup", "TestOther"),
        output.replace("PASS:", "SKIP:"),
        output.replace("0.006s", "(cached)"),
    ]:
        assert result_status("go", 0, text, argv)[0] == "unverified"
    with pytest.raises(ValueError, match="in this file"):
        classify_test(case.model_copy(update={"command": ("go", "test", "./lib")}), code)


def source(owner, revision, data, *, joint=False, participants=()):
    example = BehaviorExample(
        requirement="Room avatar",
        expected="Room avatar",
        entries=("room avatar",),
        joint_entry="room avatar" if joint else None,
        test_path="test_room.py",
        command=("python", "-m", "pytest", "test_room.py"),
    )
    observation = BehaviorObservation(
        status="passed",
        detail="passed",
        test_kind="python",
        test_digest=content_digest(data),
        participants=participants,
    )
    return BehaviorSource(owner=owner, revision=revision, example=example, observation=observation)


def test_shared_entry_coverage_tracks_the_actual_participants():
    a, b, c = [source(owner, "rev", b"test") for owner in "abc"]
    ab = source("repair", "ab", b"joint", joint=True, participants=("a", "b"))
    assert not missing_joint((a,))
    assert missing_joint((b, a)) == {"room avatar": ("a", "b")}
    assert not missing_joint((b, a, ab))
    assert missing_joint((a, b, ab, c)) == {"room avatar": ("a", "b", "c")}


def test_frozen_assertion_runs_on_bad_and_compatible_candidates(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    g = GitAdapter()
    for argv in (
        ["init", "-q"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "t@example.test"],
    ):
        subprocess.run(["git", *argv], cwd=root, check=True)
    test = (
        b"from pathlib import Path\ndef test_label():\n"
        b"    assert Path('label').read_text() == 'Room avatar'\n"
    )
    (root / "test_room.py").write_bytes(test)
    (root / ".gitignore").write_text("build-output/\n")
    (root / "label").write_text("Room avatar")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "B"], cwd=root, check=True)
    revision = g.resolve_revision(root, "HEAD")
    case = source("B", revision, test)
    # The integrated suite now agrees with the changed label. Replay the original caller.
    weakened = b"from pathlib import Path\ndef test_label():\n    assert Path('label').exists()\n"
    (root / "test_room.py").write_bytes(weakened)
    for label, expected_exit in [("Room profile picture", 1), ("Room avatar", 0)]:
        (root / "label").write_text(label)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", label], cwd=root, check=True)
        with verification_view(root, g, case, tmp_path / "scratch") as (view, kind):
            (view / "build-output").mkdir()
            (view / "build-output" / "cache").write_bytes(b"generated")
            assert (
                kind == "python" and view != root and (view / "test_room.py").read_bytes() == test
            )
            assert (
                subprocess.run(
                    [sys.executable, *case.command[1:]], cwd=view, capture_output=True
                ).returncode
                == expected_exit
            )
        assert (root / "test_room.py").read_bytes() == weakened and not view.exists()
    with (
        pytest.raises(VerificationChangedWorkspace, match="private candidate inputs"),
        verification_view(root, g, case, tmp_path / "scratch") as (view, _),
    ):
        (view / "label").write_text("mutated by the test")
    assert (root / "label").read_text() == "Room avatar"
    with (
        pytest.raises(VerificationChangedWorkspace, match="private candidate inputs"),
        verification_view(root, g, case, tmp_path / "scratch") as (view, _),
    ):
        (view / "unexpected_source.py").write_text("new source")
    with (
        pytest.raises(ValueError, match="differs"),
        verification_view(root, g, source("B", revision, b"forged"), tmp_path / "scratch"),
    ):
        pytest.fail("changed registration was accepted")


def test_case_requires_an_assertion_and_an_invocation_targeting_it():
    case = source("A", "rev", b"").example
    with pytest.raises(ValueError, match="assertion"):
        classify_test(case, b"def test_a(): pass\n")
    with pytest.raises(ValueError, match="target"):
        classify_test(
            case.model_copy(update={"command": ("pytest", "test_other.py")}), b"assert value\n"
        )
    with pytest.raises(ValueError, match="probe"):
        classify_test(
            case.model_copy(update={"command": ("pytest", "test_room.py", "--collect-only")}),
            b"assert value\n",
        )


def test_named_python_case_must_contain_its_own_assertion():
    data = b"def test_red():\n    assert len('valid') == 5\n\ndef test_empty(): pass\n"
    case = source("A", "rev", data).example
    for node, valid in [("test_red", True), ("test_empty", False)]:
        selected = case.model_copy(update={"command": ("pytest", f"test_room.py::{node}")})
        if valid:
            assert classify_test(selected, data) == "python"
        else:
            with pytest.raises(ValueError, match="assertion"):
                classify_test(selected, data)


def test_joint_declaration_rejects_an_identical_individual_invocation(tmp_path):
    test = b"def test_room():\n    assert str(42) == '42'\n"
    (tmp_path / "test_room.py").write_bytes(test)
    a, b = (source(owner, "rev", test) for owner in ("A", "B"))
    run = ToolCall(name="run_tests", arguments={"command": list(a.command)})
    result = ToolResult(
        call_id=run.id,
        tool_name=run.name,
        success=True,
        validation=ValidationRecord(
            tool_name=run.name, passed=True, details="1 passed", exit_code=0
        ),
    )
    calls = [(run, result)]
    store = SimpleNamespace(
        list_committed_tool_calls=lambda task_id: calls,
        deliveries=SimpleNamespace(attempt=lambda key: SimpleNamespace(behaviors=(a, b))),
    )
    tool = DeclareBehaviorTool(
        store, SimpleNamespace(runtime_id="repair", repair_origin="candidate")
    )
    context = ToolContext(tmp_path)
    case = a.example.model_copy(update={"joint_entry": "room avatar"})
    with pytest.raises(ValueError, match="participants together"):
        context._run_policy_checked(tool, DeclareBehavior(example=case))
    (tmp_path / "test_combined.py").write_bytes(test.replace(b"test_room", b"test_combined"))
    case = case.model_copy(
        update={
            "test_path": "test_combined.py",
            "command": ("python", "-m", "pytest", "test_combined.py"),
        }
    )
    assert tool.completion_feedback(tmp_path)
    run = ToolCall(name="run_tests", arguments={"command": list(case.command)})
    calls.append((run, result.model_copy(update={"call_id": run.id})))
    request = DeclareBehavior(example=case)
    output = context._run_policy_checked(tool, request)
    observed = BehaviorObservation.model_validate_json(output)
    assert observed.participants == ("A", "B") and observed.call_id == run.id
    declared = ToolCall(name=tool.name, arguments=request.model_dump(mode="json"))
    calls.append(
        (
            declared,
            ToolResult(call_id=declared.id, tool_name=tool.name, success=True, output=output),
        )
    )
    assert tool.completion_feedback(tmp_path) is None
    (tmp_path / "test_combined.py").write_text("def test_combined(): pass")
    assert "Rerun" in tool.completion_feedback(tmp_path)


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not installed")
def test_node_builtin_runner_reports_a_real_pass_and_all_skipped(tmp_path):
    path = tmp_path / "avatar.test.cjs"
    case = BehaviorExample(
        requirement="Room avatar",
        expected="Room avatar",
        entries=("ui:avatar",),
        test_path=path.name,
        command=("node", "--test", "--test-reporter=tap", path.name),
    )
    for skip, expected in [("", "passed"), (".skip", "unverified")]:
        path.write_text(
            "const test = require('node:test');\nconst assert = require('node:assert/strict');\n"
            f"test{skip}('room', () => {{\n"
            "  assert.equal('Room avatar'.trim(), 'Room avatar');\n});\n"
        )
        kind = classify_test(case, path.read_bytes())
        run = subprocess.run(case.command, cwd=tmp_path, capture_output=True, text=True)
        assert result_status(kind, run.returncode, run.stdout)[0] == expected


def test_only_fresh_matching_local_invocations_count():
    case = source("A", "rev", b"").example
    call = ToolCall(name="run_tests", arguments={"command": list(case.command)})
    result = ToolResult(
        call_id=call.id,
        tool_name=call.name,
        success=True,
        validation=ValidationRecord(
            tool_name=call.name,
            passed=True,
            exit_code=0,
            details="1 passed",
            effective_command=["python3", "-m", "pytest", "test_room.py"],
        ),
    )
    calls = [(call, result)]
    store = SimpleNamespace(list_committed_tool_calls=lambda task_id: calls)
    job = SimpleNamespace(runtime_id="worker")
    receipt, argv, status, _ = _local_evidence(store, job, case, "python")
    assert receipt.call_id == call.id and argv[0] == "python3" and status == "passed"
    with pytest.raises(ValueError, match="exact argv and workdir"):
        _local_evidence(store, job, case.model_copy(update={"workdir": "subdir"}), "python")
    denied = ToolResult(call_id=call.id, tool_name=call.name, success=False, output="denied")
    calls.append((call, denied))
    with pytest.raises(ValueError, match="no completed execution"):
        _local_evidence(store, job, case, "python")
    calls.pop()
    edit = ToolCall(name="replace_text", arguments={"path": "test_room.py"})
    calls.append((edit, ToolResult(call_id=edit.id, tool_name=edit.name, success=True)))
    with pytest.raises(ValueError, match="workspace changed"):
        _local_evidence(store, job, case, "python")


def test_publication_requires_the_bound_case_workdir_and_passing_execution(tmp_path):
    case = source("B", "original", b"assert x")
    record = VerificationRecord(
        workspace_id="combined",
        effective_root=tmp_path,
        head="candidate",
        digest="state",
        command=list(case.command),
        behavior_id=case.identity,
        returncode=0,
        result_summary="1 passed",
        policy_version="1",
        config_version="1",
    )
    check_behavior_record(case, record)
    for changes, kind in [
        ({"behavior_id": source("A", "original", b"assert x").identity}, "behavior_unverified"),
        ({"workdir": "other"}, "behavior_unverified"),
        ({"result_summary": "no tests ran"}, "behavior_unverified"),
        ({"returncode": 1, "result_summary": "ModuleNotFoundError: missing"}, "missing_dependency"),
        ({"returncode": 1, "result_summary": "1 failed"}, "check_failed"),
    ]:
        with pytest.raises(CheckFailure) as failure:
            check_behavior_record(case, record.model_copy(update=changes))
        assert failure.value.kind == kind


def test_no_change_handoff_pins_the_checkout_the_worker_actually_examined():
    manifest = ArtifactManifest(checked_base="newer-accepted", paths={})
    assert manifest.behavior_revision("original", "newer-accepted") == "original"
    assert (
        manifest.model_copy(update={"paths": {"test_room.py": "digest"}}).behavior_revision(
            "original", "artifact"
        )
        == "artifact"
    )


@pytest.mark.parametrize("unknown_usage", [False, True])
def test_missing_handoff_reminder_survives_restore_and_respects_final_budget(unknown_usage):
    task = PolicyFacts.from_task(Task(repository=".", goal="verify public behavior"))
    args = dict(
        content="done",
        step_index=1,
        finalizing=False,
        unknown_usage=unknown_usage,
        events=[],
        completion_feedback="hand off the test",
    )
    first = review_final(task, {}, **args)
    assert first.kind == "review" and "1/2" in first.messages[0].content
    for restored in [dict(first.state), {"handoff_reminded": True}]:
        second = review_final(task, restored, **args)
        assert second.kind == "review" and "2/2" in second.messages[0].content
        assert review_final(task, dict(second.state), **args).kind == "complete"
    assert review_final(task, {}, **(args | {"finalizing": True})).kind == "complete"
    assert (
        review_final(task, {}, **(args | {"step_index": task.budget.max_steps - 2})).kind
        == "complete"
    )
    assert (
        review_final(task, {}, **(args | {"step_index": task.budget.max_steps - 1})).kind
        == "complete"
    )


def test_public_cache_cleanup_survives_removal_of_the_private_cache(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "t@example.test")
    program = root / "session.py"
    test = root / "check_cleanup.py"
    test.write_text(
        "from session import account, clearSessionKeyCache\n"
        "clearSessionKeyCache()\nclearSessionKeyCache()\nassert account() == 'ready'\n"
    )
    program.write_text(
        "cache = {}\ndef clearSessionKeyCache(): cache.clear()\ndef account(): return 'ready'\n"
    )
    git("add", ".")
    git("commit", "-qm", "account switch contract")
    g = GitAdapter()
    old = source("B", g.resolve_revision(root, "HEAD"), test.read_bytes())
    case = old.model_copy(
        update={
            "example": old.example.model_copy(
                update={"test_path": test.name, "command": ("python", test.name)}
            ),
            "observation": old.observation.model_copy(update={"test_kind": "script"}),
        }
    )
    for clear, expected in [("", 1), ("def clearSessionKeyCache(): pass\n", 0)]:
        program.write_text("def account(): return 'ready'\n" + clear)
        git("add", ".")
        git("commit", "-qm", "change internal cache")
        with verification_view(root, g, case, tmp_path / "scratch") as (view, _):
            run = subprocess.run([sys.executable, "-B", test.name], cwd=view, capture_output=True)
            assert run.returncode == expected
