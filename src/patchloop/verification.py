"""Command facts and conservative projections; never infer assertions from output text."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, Protocol

from patchloop.context.history import history_id
from patchloop.domain import ToolResult, ValidationRecord

if TYPE_CHECKING:
    from patchloop.context.history import HistoryPage
    from patchloop.tools.base import ToolContext
    from patchloop.tools.gateway import ToolGateway


def workspace_observation(context: ToolContext) -> dict[str, str]:
    observation = {"cwd": str(context.repository)}
    if context.workspace is not None:
        observation.update(
            workspace_id=context.workspace.id,
            base_revision=context.workspace.base_revision or "unknown",
            baseline_digest=context.workspace.baseline_digest,
        )
    if context.ledger is not None:
        # Existing ownership observations only. Do not refresh or scan the workspace.
        records = context.ledger.store.list_changes(context.ledger.handle.id)
        known = sorted((item.path, item.current_digest, item.ownership.value) for item in records)
        observation["known_changes_digest"] = hashlib.sha256(
            json.dumps(known, sort_keys=True).encode()
        ).hexdigest()
    return observation


def environment_scope(environment: dict[str, Any] | None) -> dict[str, Any] | None:
    if environment is None:
        return None
    return {
        key: value
        for key, value in environment.items()
        if key not in {"execution", "workspace_observation"}
    }


LIMITATION = "未校验测试自身写入、外部并发修改及完整依赖状态"
REVIEW_NOTE = "如修改了测试或共享数据，请核对相关回归；命令结果只描述执行时使用的测试"  # noqa: RUF001
WRITE_TOOLS = frozenset(
    {
        "apply_patch",
        "create_file",
        "replace_text",
        "write_file",
        "restore_file",
        "apply_shared_work",
    }
)
METADATA_KEY = "_validation_execution"


def _python_test_module(arguments: list[str]) -> bool:
    """Recognize module execution only before any script or inline-code argument."""
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "-m":
            return arguments[index + 1 : index + 2] in (["pytest"], ["unittest"])
        if argument in {"-W", "-X"}:
            index += 2
            continue
        if argument.startswith(("-W", "-X")) and len(argument) > 2:
            index += 1
            continue
        if not re.fullmatch(r"-[bBdEiIOPqRsSuv]+", argument):
            return False
        index += 1
    return False


def command_kind(
    tool_name: str,
    command: list[str] | None,
) -> Literal["test", "collection", "probe", "diagnostic", "unknown"]:
    if tool_name == "run_command":
        if not command:
            return "unknown"
        executable = command[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
        runner = executable in {"pytest", "py.test"} or (
            re.fullmatch(r"(?:python(?:3(?:\.\d+)?)?|py)", executable) is not None
            and _python_test_module(command[1:])
        )
        if not runner:
            return "diagnostic"
        tool_name = "run_tests"
    if tool_name != "run_tests" or not command:
        return "unknown"
    # Only called on validated runner argv. Probe takes precedence over collection.
    if any(arg in {"--version", "--help", "-h", "-V"} for arg in command[1:]):
        return "probe"
    if any(arg in {"--collect-only", "--co"} for arg in command[1:]):
        return "collection"
    return "test"


def command_fact(result: ToolResult, metadata: dict[str, Any]) -> ValidationRecord:
    termination = metadata.get("termination", "not_started")
    code = metadata.get("exit_code")
    kind = command_kind(result.tool_name, metadata.get("effective_command"))
    outcome: Literal["succeeded", "failed", "not_run", "unknown"] = "unknown"
    reason = termination
    if termination == "exited" and code is not None:
        outcome = "succeeded" if code == 0 else "failed"
        reason = "command_succeeded" if code == 0 else "nonzero_exit"
        if "pytest" in (metadata.get("effective_command") or []):
            reason = {
                0: "command_succeeded",
                1: "nonzero_exit",
                2: "interrupted_or_collection_error",
                3: "runner_error",
                4: "usage_error",
                5: "no_tests",
            }.get(code, "nonzero_exit")
    elif termination == "not_started":
        outcome = "not_run"
    elif termination != "unknown":
        outcome = "failed"
    return ValidationRecord(
        schema_version=1,
        call_id=result.call_id,
        tool_name=result.tool_name,
        passed=result.success and code == 0 and termination == "exited",
        error_kind=result.error_kind,
        exit_code=code,
        details=str(metadata.get("details", result.output))[-5000:],
        requested_command=metadata.get("requested_command"),
        effective_command=metadata.get("effective_command"),
        effective_cwd=metadata.get("effective_cwd"),
        command_kind=kind,
        termination=termination,
        command_outcome=outcome,
        reason_code=reason,
        workspace_ref=metadata.get("workspace_ref"),
        environment_ref=metadata.get("environment_ref"),
        output_ref=f"tool-result:{result.call_id}",
        output_truncated=metadata.get("output_truncated"),
    )


def brief(record: ValidationRecord) -> dict[str, Any]:
    return {
        "command_kind": record.command_kind,
        "termination": record.termination,
        "command_outcome": record.command_outcome,
        "reason_code": record.reason_code,
        "assertion_status": "not_assessed",
        "output_scope": "bounded_output",
    }


def repeat_check_feedback(
    task_id: str,
    committed: Sequence[ToolResult],
    *,
    readable_refs: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Derive triggers from receipts, using only history refs verified by Context."""
    seen: set[str] = set()
    failures: dict[str, list[str]] = {}
    hints: dict[str, dict[str, Any]] = {}
    for result in committed:
        if result.call_id in seen:
            continue
        seen.add(result.call_id)
        record = result.validation
        if (
            record is None
            or record.schema_version != 1
            or record.command_kind != "test"
            or record.termination != "exited"
        ):
            continue
        scope = environment_scope(record.environment_ref)
        cwd = record.effective_cwd or (
            "run_tests:repository_default" if result.tool_name == "run_tests" else None
        )
        if (
            not record.effective_command
            or not record.workspace_ref
            or not cwd
            or not scope
            or scope.get("backend") in {None, "unknown"}
        ):
            continue
        if scope.get("backend") != "local" and not (
            scope.get("image_id") or scope.get("image_reference")
        ):
            continue
        identity = hashlib.sha256(
            json.dumps(
                [record.effective_command, cwd, record.workspace_ref, scope], sort_keys=True
            ).encode()
        ).hexdigest()
        if record.command_outcome == "succeeded" and record.reason_code == "command_succeeded":
            failures[identity] = []
        elif record.command_outcome == "failed" and record.reason_code == "nonzero_exit":
            segment = failures.setdefault(identity, [])
            segment.append(result.call_id)
            if len(segment) == 3 and len(hints) < 2:
                hints[result.call_id] = {
                    "id": hashlib.sha256(
                        f"{task_id}\0{result.call_id}\0repeat_check_v1".encode()
                    ).hexdigest(),
                    "check_id": identity,
                    "failure_count": 3,
                    "evidence_refs": [
                        readable_refs[call_id]
                        for call_id in segment[-2:]
                        if call_id in readable_refs
                    ],
                    "suggestion": (
                        "Same check failed 3 times; edits may have occurred. Review evidence, "
                        "the repair hypothesis and new test expectations. Consider a smaller "
                        "reproduction or restoring an incorrect edit."
                    ),
                }
    return hints


def verification_summary(
    results: Sequence[ToolResult],
    *,
    restored_call_ids: set[str] | None = None,
    current_workspace: dict[str, str] | None = None,
) -> dict[str, Any]:
    restored = restored_call_ids or set()
    observations: list[dict[str, Any]] = []
    latest: dict[str, dict[str, Any]] = {}

    for index, result in enumerate(results):
        if result.tool_name not in {"run_tests", "run_command"}:
            continue
        record = result.validation
        if record is not None and record.schema_version != 1:
            record = None
        freshness = "no_observed_changes" if record is not None else "unknown"
        if result.call_id in restored:
            freshness = "unknown"
        for later in results[index + 1 :]:
            if later.tool_name == "run_command" and freshness != "needs_recheck":
                freshness = "unknown"
            if later.tool_name in WRITE_TOOLS:
                if later.success or (
                    later.failure is not None and later.failure.effect_certainty == "confirmed"
                ):
                    freshness = "needs_recheck"
                elif freshness != "needs_recheck" and (
                    later.failure is None or later.failure.effect_certainty != "not_started"
                ):
                    freshness = "unknown"
            other = later.validation
            if (
                record is not None
                and other is not None
                and other.schema_version == 1
                and freshness != "needs_recheck"
                and (
                    other.workspace_ref != record.workspace_ref
                    or environment_scope(other.environment_ref)
                    != environment_scope(record.environment_ref)
                )
            ):
                freshness = "unknown"
        if record is not None and current_workspace is not None:
            previous = (record.environment_ref or {}).get("workspace_observation")
            if previous is not None and previous != current_workspace:
                freshness = "needs_recheck"
        entry = {
            "call_id": result.call_id,
            "command": record.effective_command if record is not None else None,
            "command_kind": record.command_kind if record is not None else "unknown",
            "command_outcome": record.command_outcome if record is not None else "unknown",
            "termination": record.termination if record is not None else "unknown",
            "reason_code": record.reason_code if record is not None else "legacy_unknown",
            "exit_code": record.exit_code if record else None,
            "freshness": freshness,
            "output_ref": record.output_ref
            if record is not None
            else f"tool-result:{result.call_id}",
            "output_truncated": record.output_truncated if record is not None else None,
            "output_scope": "bounded_output",
            "workspace_ref": record.workspace_ref if record is not None else None,
            "environment_ref": record.environment_ref if record is not None else None,
        }
        observations.append(entry)
        # Merge only known scopes and environments; an unknown result cannot erase a failure.
        key = result.call_id
        if (
            record is not None
            and record.environment_ref
            and record.environment_ref.get("image_id")
            and record.workspace_ref
            and record.command_outcome in {"succeeded", "failed"}
        ):
            key = json.dumps(
                [
                    record.effective_command,
                    record.workspace_ref,
                    environment_scope(record.environment_ref),
                ],
                sort_keys=True,
            )
        latest[key] = entry
    scopes = list(latest.values())
    tests = [
        entry
        for entry in scopes
        if entry["command_kind"] == "test" and entry["command_outcome"] != "not_run"
    ]
    freshness = (
        "needs_recheck"
        if any(e["freshness"] == "needs_recheck" for e in tests)
        else "unknown"
        if not tests or any(e["freshness"] == "unknown" for e in tests)
        else "no_observed_changes"
    )
    return {
        "observations": scopes,
        "history_refs": [entry["output_ref"] for entry in observations],
        "status": "needs_recheck"
        if freshness == "needs_recheck"
        else "observed"
        if tests
        else "not_run",
        "freshness": freshness,
        "coverage": "not_assessed",
        "task_correctness": "not_assessed",
        "limitation": LIMITATION,
        "review_note": REVIEW_NOTE,
    }


class VerificationStore(Protocol):
    def read_history(
        self, task_id: str, ref: str, *, offset: int = 0, limit: int = 4_000
    ) -> HistoryPage: ...


def collect_verification(gateway: ToolGateway, store: VerificationStore | None) -> dict[str, Any]:
    summary = verification_summary(
        gateway.history,
        restored_call_ids=gateway.context.restored_validation_call_ids,
        current_workspace=workspace_observation(gateway.context),
    )
    if store is not None:
        for entry in summary["observations"]:
            source_key = "tool-result:" + entry["call_id"]
            ref = f"history:{history_id(gateway.context.task_id, source_key)}"
            try:
                page = store.read_history(gateway.context.task_id, ref, limit=1)
            except (KeyError, ValueError):
                entry["output_scope"] = "bounded_output"
            else:
                entry["result_ref"] = entry["output_ref"]
                entry["output_ref"] = page.ref
                entry["capture_incomplete"] = page.capture_incomplete
                entry["output_scope"] = "archived_result_or_capture"
    return summary
