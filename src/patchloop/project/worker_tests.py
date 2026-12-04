"""Build advisory test handoffs from ordinary worker reports and their committed tool calls."""

from __future__ import annotations

import json
import re
import sqlite3
from difflib import unified_diff
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from patchloop.context.history import history_id
from patchloop.domain import Task, ToolCall, ValidationRecord
from patchloop.execution.policy import ResourceKind, ResourceSelector
from patchloop.project.behavior import TEST_TOTALS, looks_like_test_file
from patchloop.project.models import ArtifactManifest, WorkerTestHandoff, WorkerTestRun

if TYPE_CHECKING:
    from patchloop.persistence import SQLiteStore
    from patchloop.workspace.git import GitAdapter


def excerpt(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    marker = "\n[…]\n"
    head = (limit - len(marker)) // 2
    return value[:head] + marker + value[-(limit - len(marker) - head) :]


def frozen_test_text(
    git: GitAdapter, repository: Path, revision: str, path: str, *, changed_from: str | None
) -> str | None:
    """Read an already-authorized path, preferring the worker's changed hunk when available."""
    data = git.small_regular_blob(repository, revision, path, max_bytes=65536)
    if not data or b"\0" in data:
        return None
    text = data.decode("utf-8")
    if changed_from:
        before = git.small_regular_blob(repository, changed_from, path, max_bytes=65536)
        if before and before != data and b"\0" not in before:
            patch = unified_diff(
                before.decode("utf-8", errors="replace").splitlines(),
                text.splitlines(),
                n=2,
                lineterm="",
            )
            return "\n".join(patch) or text
    return text


def _relative_path(value: str) -> str | None:
    if not value or len(value) > 256:
        return None
    path = PurePosixPath(value.replace("\\", "/")).as_posix()
    try:
        return ResourceSelector(kind=ResourceKind.PATH, value=path).value
    except ValueError:
        return None


def _recorded_workdir(store: SQLiteStore, task_id: str, receipt: ValidationRecord) -> str | None:
    ref = history_id(task_id, f"tool-request:{receipt.call_id}")
    try:
        page = store.read_history(task_id, f"history:{ref}")
        if page.kind == "tool_request" and page.complete:
            call = ToolCall.model_validate_json(page.content)
            if call.id == receipt.call_id and call.name == receipt.tool_name:
                workdir = call.arguments.get("workdir", ".")
                return _relative_path(workdir) if isinstance(workdir, str) else None
    except (LookupError, ValueError, sqlite3.OperationalError):
        pass
    return None


_SHELLS = {"sh", "bash", "dash", "zsh", "cmd", "pwsh", "powershell"}
_TEST_COMMAND = re.compile(r"\b(?:test|pytest|unittest|jest|vitest|mocha|rspec)\b", re.I)
_PRIVATE_OPTION = re.compile(
    r"(?:^|\s)--?(?:(?:api|access|auth|private)[_-]?(?:key|token)|token|secret|password|"
    r"passwd|authorization)(?=$|[=\s])",
    re.I,
)


def collect_worker_tests(
    store: SQLiteStore, worker: Task, manifest: ArtifactManifest, revision: str
) -> WorkerTestHandoff:
    report = worker.report
    edited = [
        path
        for path, value in manifest.paths.items()
        if value and looks_like_test_file(path) and _relative_path(path)
    ]
    referenced: list[str] = []
    runs: list[WorkerTestRun] = []
    for record in reversed(report.validations if report else ()):
        argv = record.effective_command or record.requested_command
        if not argv or not record.call_id or record.schema_version != 1:
            continue
        if record.command_kind in {"probe", "collection"}:
            continue
        executable = PurePosixPath(argv[0].replace("\\", "/")).stem.casefold()
        if not (
            record.tool_name == "run_tests"
            or record.command_kind == "test"
            or TEST_TOTALS.search(record.details)
            or _TEST_COMMAND.fullmatch(executable)
            or any(_TEST_COMMAND.fullmatch(arg.lstrip("-").partition(":")[0]) for arg in argv[1:])
            or (executable in _SHELLS and any(_TEST_COMMAND.search(arg) for arg in argv[1:]))
        ):
            continue
        workdir = _recorded_workdir(store, worker.id, record)
        # Shell bodies stay opaque. Only standalone file arguments can identify a source.
        private = any(_PRIVATE_OPTION.search(arg) for arg in argv)
        if workdir and not private and executable not in _SHELLS:
            for arg in argv[1:]:
                name = arg.partition("::")[0]
                if name.startswith("-") or not _relative_path(name):
                    continue
                path = _relative_path((PurePosixPath(workdir) / name).as_posix())
                if path and (
                    looks_like_test_file(path)
                    or (record.command_kind == "test" and PurePosixPath(path).suffix == ".py")
                ):
                    referenced.append(path)
        display = (
            "[command arguments withheld]"
            if private
            else json.dumps(store.redactor.redact(argv), ensure_ascii=False)
        )
        runs.append(
            WorkerTestRun(
                call_id=record.call_id,
                command_display=excerpt(display, 320),
                workdir=workdir,
                outcome=record.command_outcome,
                exit_code=record.exit_code,
            )
        )
        if len(runs) == 3:
            break
    files = dict.fromkeys([*(p for p in referenced if p in edited), *referenced, *edited])
    return WorkerTestHandoff(
        source_revision=revision,
        worker_note=excerpt(store.redactor.redact_text(report.summary.strip()), 1200)
        if report
        else "",
        test_files=tuple(files)[:4],
        local_runs=tuple(reversed(runs)),
    )
