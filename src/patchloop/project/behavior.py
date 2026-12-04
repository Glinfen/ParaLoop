"""Worker declarations are ordinary committed tool calls; the host supplies all identities."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

from patchloop.domain import (
    ArgumentFailureDetails,
    Task,
    TaskOutcome,
    ToolCall,
    ToolFailureV1,
    ToolResult,
)
from patchloop.events import SessionEvent, journal_event_id
from patchloop.execution.policy import ActionDescriptor, ResourceKind, ResourceSelector
from patchloop.project.behavior_models import (
    RETRY_DECLARATION,
    BehaviorDeclaration,
    BehaviorExample,
    BehaviorGap,
    BehaviorObservation,
    BehaviorSource,
    BehaviorTestKind,
    DeclareBehavior,
    LocalStatus,
    missing_joint,
    replay_restriction,
    test_digest,
)
from patchloop.project.checks import (
    CheckFailure,
    _contains_assertion,
    _executable,
    _probe,
    _python_args,
    _runner,
)
from patchloop.project.models import ProjectTask, check_snapshot
from patchloop.tools.base import Tool, ToolContext
from patchloop.tools.contracts import ToolContractError
from patchloop.verification import WRITE_TOOLS
from patchloop.workspace.ownership import WorkspaceConflict, safe_path

if TYPE_CHECKING:
    from patchloop.persistence import SQLiteStore
    from patchloop.workspace.git import GitAdapter
    from patchloop.workspace.models import VerificationRecord

TOOL = "declare_behavior_check"
ACCEPTANCE_TEST_GUIDANCE = (
    "When designing an acceptance test, identify who uses the feature, exercise their actual "
    "entry point, and assert the result they can observe. "
    "Before handoff, if the test would still pass when the implementation works but the user "
    "can no longer reach it through that entry point, revise the test to cover that path. "
    "End your normal final reply with a brief example for the integration coordinator: "
    "the user's action and expected result, the test file or command if available, "
    "and what you observed or could not test."
)
WORKER_GUIDE = (
    "Hand off a test of the user's public behavior. Exercise the product's real entry "
    "through its own registry or router where applicable. Include both names for a rename. "
    "Run the focused test directly, then register its file and expected result. "
    "The host reads argv and cwd from your run."
)
_RUN_TOOLS = {"run_tests", "run_command"}
CallHistory = list[tuple[ToolCall, ToolResult]]


def schedule_handoff_reminder(store: SQLiteStore, task: Task) -> None:
    limit = task.budget.max_steps
    if (
        task.session_id is None
        or task.outcome != TaskOutcome.ACTIVE
        or task.execution.exploration_policy == "bounded_v1"
        or limit == 1
    ):
        return
    event_id = journal_event_id("inbox/observation", task.id, "handoff-step-budget")
    if store.get_session_event(event_id) is not None:
        return
    remaining = min(10, max(1, limit // 10))
    store.append_event(
        SessionEvent(
            id=event_id,
            type="inbox/observation",
            session_id=task.session_id,
            task_id=task.id,
            data={
                "available_step": limit - remaining,
                "content": (
                    f"Step budget reminder. You have at most {remaining} of {limit} model steps "
                    "left, including this reply. Prioritize the requested change and a focused "
                    "check of the user-visible result. Keep one step for a final response "
                    "reporting verified results and remaining gaps."
                ),
            },
        )
    )


def declarations(
    store: SQLiteStore, task_id: str, *, calls: CallHistory | None = None
) -> tuple[BehaviorDeclaration, ...]:
    latest: dict[str | None, BehaviorDeclaration] = {}
    blocker = None
    runs: dict[str, ToolCall] = {}
    if calls is None:
        calls = store.list_committed_tool_calls(task_id)
    for call, result in calls:
        if call.name in _RUN_TOOLS:
            runs[call.id] = call
        if call.name == TOOL and result.success:
            request = DeclareBehavior.model_validate(call.arguments)
            observation = BehaviorObservation.model_validate_json(result.output)
            if request.example and not request.example.command:
                try:
                    run = runs[observation.call_id or ""]
                    request = DeclareBehavior(example=_bound_example(request.example, run))
                except (KeyError, ValidationError):
                    reason = "The recorded test invocation could not be recovered"
                    request = DeclareBehavior(blocked_reason=reason)
                    observation = BehaviorObservation(
                        status="unverified", detail=reason, call_id=observation.call_id
                    )
            item = BehaviorDeclaration(request=request, observation=observation)
            if request.example is None:
                # An explicit blocker may coexist with real checks, including a known failure.
                blocker = item
                continue
            if blocker:
                latest.clear()
                blocker = None
            latest[request.example.joint_entry] = item
    return (*latest.values(), blocker) if blocker else tuple(latest.values())


def looks_like_test_file(path: str) -> bool:
    p = PurePosixPath(path.lower())
    return (
        any(part in {"test", "tests", "__tests__", "spec", "specs", "qa"} for part in p.parts[:-1])
        or p.name.startswith(("test_", "test-", "verify_", "verify-", "check_", "check-", "qa_"))
        or ".test." in p.name
        or ".spec." in p.name
        or p.name.endswith(("_test.go", "_test.py", "test.ts", "test.tsx", "test.java"))
    )


def _go_test_name(command: tuple[str, ...]) -> str | None:
    for index, arg in enumerate(command):
        if arg.startswith("-run="):
            selector = arg.partition("=")[2]
        elif arg == "-run" and index + 1 < len(command):
            selector = command[index + 1]
        else:
            continue
        match = re.fullmatch(r"\^?(Test\w+)\$?", selector)
        return match[1] if match else None
    return None


def test_kind(example: BehaviorExample, data: bytes) -> BehaviorTestKind:
    """Require a real assertion and an argv selecting this test or its Go package."""
    argv = example.command
    if _probe(argv) or not looks_like_test_file(example.test_path):
        raise ValueError("select an assertion-bearing test file and run it, not a probe")
    path = PurePosixPath(example.test_path)
    cwd = PurePosixPath(example.workdir)
    executable, runner = _executable(argv), _runner(argv)
    targets = [arg for arg in argv if (cwd / arg.partition("::")[0]).as_posix() == str(path)]
    selected = bool(targets)
    selectors = {tuple(arg.split("::")[1:]) for arg in targets if "::" in arg}
    if runner == "unittest":
        module = ".".join(path.with_suffix("").relative_to(cwd).parts)
        selected |= any(arg == module or arg.startswith(module + ".") for arg in argv)
        selectors.update(
            tuple(arg[len(module) + 1 :].split(".")) for arg in argv if arg.startswith(module + ".")
        )
    script = False
    kind: BehaviorTestKind
    if runner in {"pytest", "py.test", "unittest"}:
        kind = "python"
    elif executable == "go" and argv[1:2] == ("test",) and path.name.endswith("_test.go"):
        name = _go_test_name(argv)
        if (
            not name
            or "-v" not in argv
            or not re.search(rb"(?m)^\s*func\s+" + re.escape(name.encode()) + rb"\s*\(", data)
        ):
            raise ValueError("use go test -count=1 -v -run ^TestName$ for a test in this file")
        packages = [arg for arg in argv[2:] if arg == "." or arg.startswith("./")]
        selected |= (not packages and path.parent == cwd) or any(
            (cwd / arg).as_posix() == path.parent.as_posix() for arg in packages
        )
        kind = "go"
    elif executable in {"jest", "jest.js", "vitest", "yarn", "pnpm", "npm", "npx"} or (
        executable == "node" and any("jest" in arg or "vitest" in arg for arg in argv[1:3])
    ):
        kind = "js"
    elif executable == "node" and "--test" in argv:
        kind = "node"
    else:
        args = _python_args(argv) if re.fullmatch(r"python[\d.]*|py", executable) else argv[1:]
        script = bool(args and (cwd / args[0]).as_posix() == str(path)) and (
            re.fullmatch(r"python[\d.]*|py", executable) is not None
            or executable in {"node", "bash", "sh"}
        )
        if not script:
            raise ValueError("use a focused test runner or an assertion-bearing test script")
        kind = "script"
    if len(selectors) > 1:
        raise ValueError("select one focused case or its single test file")
    if not selected or not _contains_assertion(
        data, str(path), script=script, python_item=next(iter(selectors), ())
    ):
        raise ValueError(
            "argv must target the declared test and the test must contain an assertion"
        )
    return kind


_MISSING = re.compile(
    r"ModuleNotFoundError|No module named|Cannot find (?:module|package)|command not found|"
    r"no space left on device|could not (?:download|resolve host)|read-only file system|"
    r"ENETUNREACH|ERR_PNPM_NO_OFFLINE_(?:TARBALL|META)",
    re.I,
)
_EMPTY = re.compile(
    r"\[no test files\]|\[no tests to run\]|no tests (?:ran|found|collected)|"
    r"Ran 0 tests?\b|collected 0 items",
    re.I,
)
_PASSED = {
    "python": r"\b[1-9]\d* passed\b|\bRan [1-9]\d* tests?\b",
    "js": r"(?im)^\s*(?:Tests?:?\s+).*\b[1-9]\d* passed\b",
    "node": r"(?im)^\s*(?:#|\u2139)?\s*pass\s+[1-9]\d*\b",
}

TEST_TOTALS = re.compile(
    r"(?im)^\s*Tests?:\s+.*\b[1-9]\d* (?:passed|failed)\b|"
    r"^\s*(?:=+\s*)?\d+ (?:passed|failed)\b.*\bin [\d.]+s|"
    r"^\s*(?:#|\u2139)\s*(?:pass|fail)\s+[1-9]\d*\b|^Ran [1-9]\d* tests?\b"
)


def run_feedback(result: ToolResult) -> str | None:
    facts = result.validation
    if (
        not facts
        or facts.termination != "exited"
        or not (facts.command_kind == "test" or TEST_TOTALS.search(facts.details))
    ):
        return None
    return replay_restriction(tuple(facts.requested_command or ()))


def result_status(
    kind: str, code: int | None, output: str, command: tuple[str, ...] = ()
) -> tuple[LocalStatus, str]:
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    if code is None or (code and _MISSING.search(output)):
        return "unverified", "test environment or execution unavailable"
    if _EMPTY.search(output) or (kind == "python" and code == 5):
        return "unverified", "no tests executed"
    if code:
        return "failed", f"test exited {code}"
    if kind == "go":
        name = _go_test_name(command)
        if (
            not name
            or "(cached)" in output
            or not re.search(rf"(?m)^\s*--- PASS: {re.escape(name)}\s+\(", output)
        ):
            return "unverified", "no fresh PASS for the declared Go test; use -count=1 -v -run"
        return "passed", "focused test passed"
    if kind != "script" and (kind not in _PASSED or not re.search(_PASSED[kind], output)):
        return "unverified", "runner did not report a passing test"
    if kind == "python":
        ran = re.search(r"Ran (\d+) tests?", output)
        skipped = re.search(r"skipped=(\d+)", output)
        if ran and skipped and int(skipped[1]) >= int(ran[1]):
            return "unverified", "all tests skipped"
    return "passed", "focused test passed"


def check_behavior_record(source: BehaviorSource, record: VerificationRecord) -> None:
    if (
        record.behavior_id != source.identity
        or record.workdir != source.example.workdir
        or tuple(record.command) != source.command
    ):
        raise CheckFailure("behavior_unverified", "receipt belongs to another behavior invocation")
    status, detail = result_status(
        source.observation.test_kind or "", record.returncode, record.result_summary, source.command
    )
    if status == "passed":
        return
    if record.returncode and _MISSING.search(record.result_summary):
        kind = "missing_dependency"
    else:
        kind = "check_failed" if status == "failed" else "behavior_unverified"
    raise CheckFailure(kind, f"{source.example.test_path}: {detail}. {record.result_summary}")


def _declaration_error(message: str, *fields: str) -> ToolContractError:
    return ToolContractError(
        ToolFailureV1(
            code="invalid_arguments",
            phase="precondition",
            category="input",
            message=message,
            field_paths=list(fields),
            resource_key="behavior_handoff",
            backend_invoked=True,
            effect_certainty="confirmed",
            details=ArgumentFailureDetails(next_action=RETRY_DECLARATION),
        )
    )


def _bound_example(example: BehaviorExample, run: ToolCall) -> BehaviorExample:
    return BehaviorExample.model_validate(
        example.model_dump()
        | {
            "command": run.arguments.get("command"),
            "workdir": run.arguments.get("workdir") or ".",
        }
    )


def _select_run(
    calls: CallHistory, run_ref: object, command: object, workdir: object
) -> tuple[ToolCall, ToolResult] | None:
    for call, result in reversed(calls):
        if call.name not in _RUN_TOOLS or (run_ref and call.id != run_ref):
            continue
        if command and (
            not isinstance(command, (list, tuple))
            or list(command) != call.arguments.get("command")
            or (workdir or ".") != (call.arguments.get("workdir") or ".")
        ):
            continue
        return call, result
    return None


def _declared_run(
    store: SQLiteStore,
    task_id: str,
    calls: CallHistory,
    run_ref: object,
    command: object = None,
    workdir: object = None,
) -> tuple[ToolCall, ToolResult] | None:
    if isinstance(run_ref, str) and run_ref.startswith("history:"):
        run_ref = store.tool_call_id_for_history(task_id, run_ref)
        if run_ref is None:
            return None
    return _select_run(calls, run_ref, command, workdir)


def _changed_workspace(call: ToolCall, result: ToolResult) -> bool:
    return result.success and (
        call.name in WRITE_TOOLS
        or call.name == "accept_command_changes"
        or (call.name == "run_command" and bool(call.arguments.get("write_paths")))
    )


def _local_evidence(
    store: SQLiteStore,
    job: ProjectTask,
    example: BehaviorExample,
    kind: str,
    *,
    calls: CallHistory | None = None,
) -> tuple[ToolResult, tuple[str, ...], LocalStatus, str]:
    later_edit = False
    if calls is None:
        calls = store.list_committed_tool_calls(job.runtime_id)
    for call, result in reversed(calls):
        if _changed_workspace(call, result):
            later_edit = True
            continue
        if call.name not in {"run_tests", "run_command"}:
            continue
        if (
            tuple(call.arguments.get("command", ())) != example.command
            or (call.arguments.get("workdir") or ".") != example.workdir
        ):
            continue
        if later_edit:
            raise _declaration_error(
                "the workspace changed after the recorded run; rerun the focused test",
                "example.command",
            )
        facts = result.validation
        raw: dict[str, Any] = {}
        try:
            parsed = json.loads(result.output)
            if isinstance(parsed, dict):
                raw = parsed
        except ValueError:
            pass
        code = facts.exit_code if facts else raw.get("exit_code")
        if (
            not isinstance(code, int)
            or (facts and facts.schema_version == 1 and facts.termination != "exited")
            or (result.failure and result.failure.backend_invoked is False)
        ):
            raise _declaration_error(
                "no completed execution of this command; run the focused test first",
                "example.command",
                "example.workdir",
            )
        output = str(facts.details if facts else raw.get("output", result.output))
        effective = tuple(facts.effective_command or example.command) if facts else example.command
        status, detail = result_status(kind, code, output, effective)
        if not result.success and status == "passed":
            status, detail = "unverified", "worker command did not complete successfully"
        return result, effective, status, detail
    raise _declaration_error(
        "run this exact argv and workdir first, or select a matching completed invocation",
        "example.command",
        "example.workdir",
    )


def origin_requirements(store: SQLiteStore, job: ProjectTask) -> list[str]:
    return [
        job.spec.goal,
        job.spec.plan_text or "",
        *(
            t.content
            for t in store.list_turns(job.session_id)
            if t.task_id == job.runtime_id and t.role.value == "user" and t.sequence > 0
        ),
    ]


def handoff_gap(
    store: SQLiteStore, task_id: str, calls: CallHistory, root: Path, reason: str
) -> BehaviorGap:
    """Attach local evidence to an incomplete handoff. Never produces a replay command."""
    run = None
    path = None
    registered = None
    saw_declaration = False
    for index in range(len(calls) - 1, -1, -1):
        declaration, response = calls[index]
        raw = declaration.arguments.get("example")
        if declaration.name != TOOL or not isinstance(raw, dict):
            continue
        name = raw.get("test_path")
        if not saw_declaration:
            saw_declaration = True
            if not response.success and response.failure:
                reason = f"{reason}. {response.failure.message}"[:1000]
            if isinstance(name, str) and looks_like_test_file(name):
                try:
                    read_test(root, name)
                    path = name
                except (OSError, ValueError, WorkspaceConflict):
                    pass
        elif not path or name != path:
            continue
        run = _declared_run(
            store,
            task_id,
            calls[:index],
            declaration.arguments.get("run_ref"),
            raw.get("command"),
            raw.get("workdir"),
        )
        if run:
            if response.success:
                registered = BehaviorObservation.model_validate_json(response.output)
            break
    if not saw_declaration:
        # Only a recognizable test receipt can support a blocker without a declaration.
        for call, result in reversed(calls):
            facts = result.validation
            if (
                call.name in _RUN_TOOLS
                and facts
                and (call.name == "run_tests" or TEST_TOTALS.search(facts.details))
            ):
                run = (call, result)
                break
    gap = BehaviorGap(reason=reason, test_path=path)
    return _observed_gap(gap, calls, run, registered) if run else gap


def _observed_gap(
    gap: BehaviorGap,
    calls: CallHistory,
    run: tuple[ToolCall, ToolResult],
    registered: BehaviorObservation | None,
) -> BehaviorGap:
    call, result = run
    argv = call.arguments.get("command")
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        return gap
    command = tuple(argv)
    workdir = call.arguments.get("workdir") or "."
    if not isinstance(workdir, str):
        return gap
    # A later run of the exact invocation supersedes both a local pass and a local failure.
    latest = _select_run(calls, None, command, workdir)
    if latest:
        call, result = latest
    facts = result.validation
    gap = gap.model_copy(update={"call_id": call.id, "command": command, "workdir": workdir})
    for after, outcome in reversed(calls):
        if after.id == call.id:
            break
        if _changed_workspace(after, outcome):
            return gap.model_copy(update={"reason": gap.reason + ". Earlier run superseded."})
    if (
        not facts
        or facts.exit_code is None
        or (facts.schema_version == 1 and facts.termination != "exited")
    ):
        return gap
    output = re.sub(r"\x1b\[[0-9;]*m", "", facts.details)
    if facts.exit_code and _MISSING.search(output):
        return gap.model_copy(update={"environment_blocked": True})
    if registered and registered.call_id == call.id:
        return gap.model_copy(update={"local_status": registered.status})
    if TEST_TOTALS.search(output) and not _EMPTY.search(output):
        if facts.exit_code:
            return gap.model_copy(update={"local_status": "failed"})
        if (
            result.success
            and "skipped=" not in output
            and any(re.search(pattern, output) for pattern in _PASSED.values())
        ):
            return gap.model_copy(update={"local_status": "passed"})
    return gap


def frozen_handoff(
    store: SQLiteStore, job: ProjectTask, root: Path
) -> tuple[tuple[BehaviorDeclaration, ...], BehaviorGap | None]:
    calls = store.list_committed_tool_calls(job.runtime_id)
    items = declarations(store, job.runtime_id, calls=calls)
    eligible = []
    reason = None
    for item in items:
        case = item.request.example
        if case is None:
            reason = item.request.blocked_reason
            eligible.append(item)
            continue
        try:
            current = test_digest(read_test(root, case.test_path))
        except (OSError, ValueError, WorkspaceConflict):
            current = None
        if not current or current != item.observation.test_digest:
            reason = "Test changed after declaration: " + case.test_path
            continue
        eligible.append(item)
    if not items and not job.repair_for:
        reason = "No replayable behavior check registered"
    gap = handoff_gap(store, job.runtime_id, calls, root, reason) if reason else None
    return tuple(eligible), gap


class DeclareBehaviorTool(Tool):
    name = TOOL
    description = WORKER_GUIDE
    input_model = DeclareBehavior
    argument_retry_hint = RETRY_DECLARATION

    def __init__(self, store: SQLiteStore, job: ProjectTask):
        self.store = store
        self.job = job
        if job.repair_origin:
            self.description = (
                "If required by the integration handoff, register a focused combined test for "
                "each shared entry. Exercise all participating user behaviors together. "
                "For a dispute or execution blocker, declare the specific reason."
            )

    def completion_feedback(self, repository: Path | None = None) -> str | None:
        calls = self.store.list_committed_tool_calls(self.job.runtime_id)
        items = declarations(self.store, self.job.runtime_id, calls=calls)
        blocked = any(d.request.blocked_reason for d in items)
        if repository is not None and not self.job.repair_origin and (blocked or not items):
            reason = "Worker reported a blocker" if blocked else "Missing behavior handoff"
            gap = handoff_gap(self.store, self.job.runtime_id, calls, repository, reason)
            if gap.environment_blocked:
                return None
            if gap.local_status == "failed":
                return (
                    f"The local test run failed. Inspect its result and fix the failing behavior "
                    f"before rerunning the test. {gap.reason}."
                )
            if blocked:
                return (
                    gap.reason + ". Try a smaller test of the same public entry if feasible, "
                    "then register it with declare_behavior_check. If still blocked, finish."
                )
            if any(call.name == TOOL for call, _ in calls):
                return f"{gap.reason}. {RETRY_DECLARATION}"
            return WORKER_GUIDE
        if blocked:
            return None
        if repository:
            for item in items:
                example = item.request.example
                if example:
                    try:
                        current = test_digest(read_test(repository, example.test_path))
                    except (OSError, ValueError, RuntimeError):
                        current = None
                    if current != item.observation.test_digest:
                        return f"Rerun and register the current test file: {example.test_path}"
                    if item.observation.status != "passed":
                        if item.observation.detail == "test environment or execution unavailable":
                            return None
                        return (
                            f"Local check {example.test_path}: {item.observation.detail}. "
                            "Correct and rerun it if possible, or explain the blocker. "
                            "A dependency on another task can be tested on the merged candidate."
                        )
        if self.job.repair_origin:
            needed = missing_joint(self.store.deliveries.attempt(self.job.repair_origin).behaviors)
            declared = {d.request.example.joint_entry for d in items if d.request.example}
            pending = sorted(k for k in needed if k not in declared)
            return f"Register a combined behavioral example for: {pending}" if pending else None
        return None if items else WORKER_GUIDE

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        action = super().policy_descriptor(arguments, context, include_state=include_state)
        example = DeclareBehavior.model_validate(arguments).example
        if example is not None:
            action = action.model_copy(
                update={
                    "resources": (
                        ResourceSelector(kind=ResourceKind.PATH, value=example.test_path),
                    )
                }
            )
        return action

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = DeclareBehavior.model_validate(arguments)
        check_snapshot(request)
        example = request.example
        if not example:
            return BehaviorObservation(
                status="unverified", detail="worker reported a blocker"
            ).model_dump_json()
        calls = self.store.list_committed_tool_calls(self.job.runtime_id)
        selected_id = None
        if not example.command:
            selected = _declared_run(self.store, self.job.runtime_id, calls, request.run_ref)
            if selected is None:
                raise _declaration_error(
                    "No matching run in this task. Run the focused test first.", "run_ref"
                )
            selected_id = selected[0].id
            try:
                bound = _bound_example(example, selected[0])
            except ValidationError as exc:
                error = exc.errors(include_input=False)[0]
                raise _declaration_error(error["msg"], "run_ref") from exc
            if "workdir" in example.model_fields_set and example.workdir != bound.workdir:
                raise _declaration_error("workdir differs from the recorded run", "example.workdir")
            example = bound
            check_snapshot(example)
        participants: tuple[str, ...] = ()
        peers: tuple[BehaviorSource, ...] = ()
        if self.job.repair_origin:
            origin = self.store.deliveries.attempt(self.job.repair_origin)
            needed = missing_joint(origin.behaviors)
            if not example.joint_entry or example.joint_entry not in needed:
                raise _declaration_error(
                    f"declare a combination for one of these entries: {sorted(needed)}",
                    "example.joint_entry",
                )
            participants = needed[example.joint_entry]
            peers = tuple(s for s in origin.behaviors if s.owner in participants)
            requirements = [s.example.requirement for s in peers]
        else:
            if example.joint_entry:
                raise _declaration_error(
                    "omit joint_entry for an individual worker", "example.joint_entry"
                )
            requirements = origin_requirements(self.store, self.job)
        if not any(example.requirement in q for q in requirements):
            raise _declaration_error(
                "quote a literal excerpt from the original user requirement", "example.requirement"
            )
        try:
            data = read_test(context.repository, example.test_path)
        except (ValueError, WorkspaceConflict) as exc:
            raise _declaration_error(str(exc), "example.test_path") from exc
        try:
            kind = test_kind(example, data)
        except ValueError as exc:
            raise _declaration_error(str(exc), "example.command", "example.test_path") from exc
        result, effective, status, detail = _local_evidence(
            self.store, self.job, example, kind, calls=calls
        )
        if request.run_ref and selected_id != result.call_id:
            raise _declaration_error(
                "a newer invocation superseded this run; use its receipt", "run_ref"
            )
        if reason := replay_restriction(effective):
            raise _declaration_error(reason, "example.command")
        fingerprint = test_digest(data)
        if any(
            s.observation.test_digest == fingerprint
            and (s.example.test_path, s.example.workdir, s.command)
            == (example.test_path, example.workdir, effective)
            for s in peers
        ):
            raise _declaration_error(
                "select or add a combined test that exercises the participants together",
                "example.test_path",
                "example.command",
            )
        return BehaviorObservation(
            status=status,
            test_kind=kind,
            detail=detail,
            call_id=result.call_id,
            test_digest=fingerprint,
            effective_command=effective,
            participants=participants,
        ).model_dump_json()


def read_test(root: Path, name: str) -> bytes:
    path = safe_path(root, name)
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("select a regular focused test file of at most 1 MiB")
    return path.read_bytes()


def frozen_test(git: GitAdapter, root: Path, source: BehaviorSource) -> bytes:
    return committed_test(
        git, root, source.revision, source.example.test_path, source.observation.test_digest
    )


def committed_test(
    git: GitAdapter, root: Path, revision: str, path: str, expected: str | None
) -> bytes:
    data = git.blob(root, revision, path)
    if test_digest(data) != expected:
        raise ValueError("frozen test differs from the registered worker assertion")
    return data
