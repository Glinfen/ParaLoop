"""Restricted local-process fallback for running repository tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import ClassVar

from pydantic import BaseModel, Field, field_validator

from patchloop.domain import ErrorKind
from patchloop.execution.policy import ActionDescriptor
from patchloop.providers.base import ToolSpec
from patchloop.sandbox import (
    GeneralCommandSandbox,
    SandboxError,
    SandboxInterruptedError,
    SandboxResult,
    SandboxTimeoutError,
)
from patchloop.security import SecretRedactor, UntrustedContentGuard
from patchloop.tools.base import (
    PermissionLevel,
    Tool,
    ToolContext,
    ToolInputModel,
    ToolTimeoutError,
)
from patchloop.verification import METADATA_KEY, workspace_observation


class RunTestsInput(ToolInputModel):
    command: list[str] = Field(default_factory=lambda: ["python", "-m", "pytest", "-q"])
    timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    max_output_chars: int = Field(default=30_000, ge=1_000, le=200_000)


class HistoryHintInput(ToolInputModel):
    max_output_chars: int = Field(
        default=8000,
        ge=1000,
        le=8000,
        description=(
            "First display body limit; per-tool and shared context budgets may reduce it. "
            "Use read_history for omitted saved output instead of increasing this parameter."
        ),
    )


class HistoryHintTestsInput(HistoryHintInput, RunTestsInput):
    pass


def _command_source(context: ToolContext, workdir: str | None = None) -> Path:
    if context.native_workspace is not None:
        _end_validation(context, termination="not_started")
        source = context.native_workspace.prepare(workdir)
        _end_validation(context, termination="backend_error")
        return source
    if context.native_workspace_required:
        raise ValueError("private command execution unavailable; use apply_patch for source edits")
    return context.repository


class RunTestsTool(Tool):
    name = "run_tests"
    description = (
        "Run a pytest or unittest command in the repository with a timeout and bounded output. "
        "Only python -m pytest, python -m unittest, or pytest commands are accepted; python -c "
        "and ad-hoc scripts are rejected. Once relevant checks pass, avoid rerunning unchanged "
        "checks without a concrete reason. New edits, failures, uncovered requirements, or "
        "specific unresolved risks justify targeted additional checks. A successful command "
        "is evidence about that command, not proof that the task is complete."
    )
    input_model = RunTestsInput
    permission = PermissionLevel.EXECUTE

    def input_model_for_context(self, context: ToolContext) -> type[RunTestsInput]:
        return (
            HistoryHintTestsInput
            if context.output_recovery_policy == "history_hint_v1"
            else RunTestsInput
        )

    def specification(
        self, version: str = "legacy_v1", *, context: ToolContext | None = None
    ) -> ToolSpec:
        spec = super().specification(version, context=context)
        if context is not None and context.command_execution_policy == "sandboxed_argv_v1":
            spec.description += (
                " Use run_command for reproduction scripts, other runners, interpreter options "
                "and build checks."
            )
        return spec

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model_for_context(context).model_validate(arguments)
        command = self._normalize_command(request.command, context)
        _begin_validation(context, request.command, command)
        _begin_output_access(context, request.max_output_chars)
        sandbox = context.sandbox
        if sandbox is None:
            raise ValueError("sandbox_not_configured")
        _end_validation(context, termination="backend_error")
        try:
            completed = sandbox.execute(
                command,
                _command_source(context),
                timeout_seconds=request.timeout_seconds,
                max_output_chars=(
                    min(request.max_output_chars, 8000)
                    if context.tool_output_policy == "bounded_evidence_v2"
                    else request.max_output_chars
                ),
            )
        except SandboxTimeoutError as exc:
            _end_validation(context, termination="timeout", output_truncated=True)
            _record_timeout_capture(context, exc, command, min(request.max_output_chars, 8000))
            raise ToolTimeoutError(
                f"test command timed out after {request.timeout_seconds:g} seconds"
            ) from exc
        except SandboxInterruptedError as exc:
            _end_validation(context, termination="cancelled", output_truncated=True)
            _record_timeout_capture(context, exc, command, min(request.max_output_chars, 8000))
            raise ValueError(str(exc)) from exc
        except SandboxError as exc:
            raise ValueError(str(exc)) from exc
        if context.native_workspace is not None:
            context.native_workspace.capture(
                context.effect_id or "", context.call_id or "", completed, check_only=True
            )
        completed = _present_completed(context, completed, min(request.max_output_chars, 8000))
        completed = _safe_completed(context, completed)
        _record_history_capture(context, completed)
        _record_execution_identity(context, completed)
        _end_validation(
            context,
            termination="oom" if completed.oom_killed else "exited",
            exit_code=completed.exit_code,
            details=completed.output,
            output_truncated=completed.output_truncated,
        )
        return json.dumps(
            {
                "exit_code": completed.exit_code,
                "output": completed.output,
                "sandbox": completed.backend,
                "output_truncated": completed.output_truncated,
                "stdout_bytes": completed.stdout_bytes,
                "stderr_bytes": completed.stderr_bytes,
                **_capture_metadata(context, completed),
                **(
                    {"unavailable_submodules": context.native_workspace.unavailable}
                    if context.native_workspace and context.native_workspace.unavailable
                    else {}
                ),
                **(
                    {"command": command, "termination": "oom" if completed.oom_killed else "exited"}
                    if context.tool_output_policy == "bounded_evidence_v2"
                    else {}
                ),
            },
            ensure_ascii=False,
        )

    def classify_output(self, output: str) -> ErrorKind | None:
        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            return ErrorKind.TEST_FAILURE
        if not isinstance(payload, dict) or payload.get("exit_code") != 0:
            details = payload.get("output", "") if isinstance(payload, dict) else output
            if isinstance(details, dict):
                details = "\n".join(str(value) for value in details.values())
            if isinstance(details, str) and (
                "SyntaxError" in details or "IndentationError" in details
            ):
                return ErrorKind.SYNTAX_ERROR
            return ErrorKind.TEST_FAILURE
        return None

    @staticmethod
    def _normalize_command(command: list[str], context: ToolContext | None) -> list[str]:
        if not command:
            raise ValueError("test command cannot be empty")
        executable = Path(command[0]).name.casefold()
        arguments = command[1:]
        # A container cannot execute the host venv path. Choose its interpreter here,
        # even after run_command enables Docker's verbatim argv execution mode.
        python = (
            "python"
            if context and isinstance(context.sandbox, GeneralCommandSandbox)
            else sys.executable
        )
        if executable in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}:
            if arguments[:2] not in (["-m", "pytest"], ["-m", "unittest"]):
                raise ValueError("Python test command must use '-m pytest' or '-m unittest'")
            normalized = [python, *arguments]
        elif executable in {"pytest", "pytest.exe", "py.test", "py.test.exe"}:
            normalized = [python, "-m", "pytest", *arguments]
        else:
            raise ValueError("only pytest and unittest test commands are allowed")
        for argument in normalized[3:]:
            candidate = argument.split("=", 1)[1] if "=" in argument else argument
            if argument.startswith("-") and candidate == argument:
                continue
            windows_path = PureWindowsPath(candidate)
            posix_path = PurePosixPath(candidate)
            if (
                windows_path.is_absolute()
                or posix_path.is_absolute()
                or ".." in windows_path.parts
                or ".." in posix_path.parts
            ):
                raise ValueError(f"test path escapes repository: {argument}")
        return normalized


class RunCommandInput(ToolInputModel):
    command: list[str] = Field(min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=60)
    max_output_chars: int = Field(default=20_000, ge=1_000, le=100_000)


class SandboxedCommandInput(RunCommandInput):
    timeout_seconds: float = Field(default=60.0, gt=0, le=300)


class WorkdirCommandInput(SandboxedCommandInput):
    workdir: str = Field(default=".", min_length=1)

    @field_validator("workdir")
    @classmethod
    def normalize_workdir(cls, value: str) -> str:
        if not value or PureWindowsPath(value).drive or PureWindowsPath(value).root:
            raise ValueError("workdir must be repository relative")
        return PurePosixPath(value.replace("\\", "/")).as_posix()


class HistoryHintCommandInput(HistoryHintInput, RunCommandInput):
    pass


class HistoryHintSandboxedInput(HistoryHintInput, SandboxedCommandInput):
    pass


class HistoryHintWorkdirInput(HistoryHintInput, WorkdirCommandInput):
    pass


class NativeWritePaths(ToolInputModel):
    write_paths: list[str] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description=(
            "Exact repository-relative output files. Explicit gofmt -w files are inferred."
        ),
    )


class NativeCommandInput(NativeWritePaths, SandboxedCommandInput):
    pass


class NativeWorkdirInput(NativeWritePaths, WorkdirCommandInput):
    pass


class NativeHistoryInput(HistoryHintInput, NativeCommandInput):
    pass


class NativeHistoryWorkdirInput(HistoryHintInput, NativeWorkdirInput):
    pass


def command_workdir(context: ToolContext, value: str) -> str:
    from patchloop.sandbox import resolve_command_workdir
    from patchloop.tools.contracts import ToolContractError, file_failure
    from patchloop.workspace.native_submodules import SubmoduleUnavailable

    if context.native_workspace is not None:
        try:
            return context.native_workspace.command_workdir(value)
        except SubmoduleUnavailable as exc:
            raise ToolContractError(
                file_failure("submodule_unavailable", str(exc), exc.path, invoked=False)
            ) from exc
    return (
        resolve_command_workdir(context.repository, value)
        .relative_to(context.repository)
        .as_posix()
    )


class RunCommandTool(Tool):
    name = "run_command"
    description = "Run one allowlisted diagnostic command: git status/diff or Python compileall."
    input_model = RunCommandInput
    permission = PermissionLevel.EXECUTE

    def input_model_for_context(self, context: ToolContext) -> type[RunCommandInput]:
        if context.native_workspace is not None:
            relative = context.command_workdir_policy == "repository_relative_v1"
            if context.output_recovery_policy == "history_hint_v1":
                return NativeHistoryWorkdirInput if relative else NativeHistoryInput
            return NativeWorkdirInput if relative else NativeCommandInput
        if context.output_recovery_policy == "history_hint_v1":
            if context.command_workdir_policy == "repository_relative_v1":
                return HistoryHintWorkdirInput
            return (
                HistoryHintSandboxedInput
                if context.command_execution_policy == "sandboxed_argv_v1"
                else HistoryHintCommandInput
            )
        if context.command_workdir_policy == "repository_relative_v1":
            return WorkdirCommandInput
        return (
            SandboxedCommandInput
            if context.command_execution_policy == "sandboxed_argv_v1"
            else RunCommandInput
        )

    def specification(
        self, version: str = "legacy_v1", *, context: ToolContext | None = None
    ) -> ToolSpec:
        spec = super().specification(version, context=context)
        if context is not None and context.command_execution_policy == "sandboxed_argv_v1":
            spec.description = (
                "Execute an argv in the isolated repository (no network, protected paths masked). "
                "Use for reproduction scripts, interpreter options, other test runners and builds. "
                "The command may modify ordinary workspace files. A successful command is evidence "
                "about that command, not proof that the task is complete."
            )
            if context.command_workdir_policy == "repository_relative_v1":
                spec.description += (
                    " Each call starts a new process. cd, export and venv activation do not "
                    "persist across calls. Use repository-relative workdir (default .), explicit "
                    "interpreter paths and argv; explicitly invoke a shell for compound commands."
                )
            if context.native_workspace is not None:
                spec.description += (
                    " Source runs in a private copy. Declare write_paths to apply matching writes. "
                    "If additional files change, inspect and accept their numbered proposals."
                )
        return spec

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        if context.command_execution_policy != "sandboxed_argv_v1":
            return super().policy_descriptor(arguments, context, include_state=include_state)
        from patchloop.execution.policy import (
            PolicyAction,
            ResourceKind,
            ResourceSelector,
            digest,
            normalize_sandboxed_command,
        )
        from patchloop.security import RiskLevel
        from patchloop.workspace.native_commands import declared_paths
        from patchloop.workspace.ownership import safe_path

        if not isinstance(context.sandbox, GeneralCommandSandbox):
            raise ValueError("sandboxed_argv_v1 requires Docker isolation")
        request = self.input_model_for_context(context).model_validate(
            arguments.model_dump(exclude_unset=True)
        )
        container_scoped = (
            context.command_approval_sandbox is context.sandbox
            and context.sandbox.name == "managed"
        )
        cwd = (
            command_workdir(context, request.workdir)
            if context.command_workdir_policy == "repository_relative_v1"
            and isinstance(request, WorkdirCommandInput)
            else None
        )
        identity = (
            context.native_workspace.source_identity()
            if context.native_workspace is not None
            else context.sandbox.prepare_general_execution(context.repository)
        )
        if context.state_store is not None:
            store_path = context.state_store.path.resolve()
            if store_path.is_relative_to(context.repository):
                relative = store_path.relative_to(context.repository).as_posix()
                if not any(
                    relative == path or relative.startswith(path + "/")
                    for path, _ in identity["masks"]
                ):
                    raise ValueError("general_execution_preflight: unprotected runtime store")
        if include_state:
            if context.ledger is None:
                raise ValueError("general_execution_preflight: owned workspace required")
            context.ledger.refresh()
        native_paths = (
            declared_paths(request.command, request.write_paths, cwd)
            if isinstance(request, NativeWritePaths)
            else ()
        )
        if context.native_workspace is not None:
            context.native_workspace.assert_parent_writes(native_paths)
        for path in native_paths:
            safe_path(context.repository, path)
        return ActionDescriptor(
            action=PolicyAction.EXECUTE,
            tool_name=self.name,
            workspace_ref=str(context.repository),
            session_id=context.session_id,
            resources=(
                normalize_sandboxed_command(request.command),
                ResourceSelector(kind=ResourceKind.WORKSPACE, value="."),
                *((ResourceSelector(kind=ResourceKind.PATH, value=cwd),) if cwd else ()),
                *(ResourceSelector(kind=ResourceKind.PATH, value=p) for p in native_paths),
            ),
            native_write_paths=native_paths,
            arguments_fingerprint=digest(arguments.model_dump(mode="json")),
            resource_state_fingerprint=digest(
                {
                    "workspace": (
                        {"authorization_scope": "unattended_container"}
                        if container_scoped
                        else workspace_observation(context)
                    ),
                    "execution": identity,
                    "config": context.config_version,
                }
            )
            if include_state
            else "",
            side_effect=True,
            risk=RiskLevel.HIGH,
        )

    _allowed_git_commands: ClassVar[frozenset[tuple[str, ...]]] = frozenset(
        {
            ("git", "status"),
            ("git", "status", "--short"),
            ("git", "diff"),
            ("git", "diff", "--stat"),
            ("git", "diff", "--check"),
        }
    )

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model_for_context(context).model_validate(arguments)
        general = context.command_execution_policy == "sandboxed_argv_v1"
        if general:
            if not isinstance(context.sandbox, GeneralCommandSandbox):
                raise ValueError("sandboxed_argv_v1 requires Docker isolation")
            if context.native_workspace is None:
                context.sandbox.prepare_general_execution(context.repository)
            command = list(request.command)
        else:
            command = self._normalize_command(request.command, context.repository)
        _begin_validation(context, request.command, command)
        _begin_output_access(context, request.max_output_chars)
        workdir = (
            command_workdir(context, request.workdir)
            if isinstance(request, WorkdirCommandInput)
            else None
        )
        if workdir is not None:
            metadata = context.diagnostics[METADATA_KEY]
            assert isinstance(metadata, dict)
            assert isinstance(context.sandbox, GeneralCommandSandbox)
            metadata["effective_cwd"] = (
                context.native_workspace.sandbox.command_root
                + ("/" + workdir if workdir != "." else "")
                if context.native_workspace is not None
                else context.sandbox.effective_cwd(context.repository, workdir)
            )
            metadata["environment_ref"]["cwd"] = metadata["effective_cwd"]
        sandbox = context.sandbox
        if sandbox is None:
            raise ValueError("sandbox_not_configured")
        _end_validation(context, termination="backend_error")
        try:
            completed = sandbox.execute(
                command,
                _command_source(context, workdir),
                **({"workdir": workdir} if workdir is not None else {}),
                timeout_seconds=request.timeout_seconds,
                max_output_chars=(
                    min(request.max_output_chars, 8000)
                    if context.tool_output_policy == "bounded_evidence_v2"
                    else request.max_output_chars
                ),
            )
        except SandboxTimeoutError as exc:
            _end_validation(context, termination="timeout", output_truncated=True)
            _record_timeout_capture(context, exc, command, min(request.max_output_chars, 8000))
            raise ToolTimeoutError(
                f"command timed out after {request.timeout_seconds:g} seconds"
            ) from exc
        except SandboxInterruptedError as exc:
            _end_validation(context, termination="cancelled", output_truncated=True)
            _record_timeout_capture(context, exc, command, min(request.max_output_chars, 8000))
            raise ValueError(str(exc)) from exc
        except SandboxError as exc:
            raise ValueError(str(exc)) from exc
        native_info = {}
        if context.native_workspace is not None:
            from patchloop.tools.native_changes import page
            from patchloop.workspace.native_commands import declared_paths

            if not context.effect_id or not isinstance(request, NativeWritePaths):
                raise ValueError("native source writes require a claimed command")
            native_info["native_command"] = {
                "private_view": True,
                "execution_id": completed.execution_id,
                "command_id": completed.managed_command_id,
                "image_id": completed.image_id,
            }
            if context.native_workspace.unavailable:
                native_info["unavailable_submodules"] = context.native_workspace.unavailable
            capture = context.native_workspace.capture(
                context.effect_id, context.call_id or "", completed, check_only=False
            )
            if capture is not None:
                declared = declared_paths(command, request.write_paths, workdir)
                numbers = list(range(1, len(capture.files) + 1))
                reductions = context.native_workspace.large_deletions(capture, numbers)
                automatic = not reductions and all(f.path in declared for f in capture.files)
                if automatic:
                    context.native_workspace.select(context.effect_id, capture, numbers)
                else:
                    context.add_context(
                        f"Tool call {capture.call} has {len(capture.files)} private file changes. "
                        "Use inspect_command_changes and accept_command_changes "
                        "to apply the intended files.",
                        source="native_command_changes",
                    )
                native_info["native_changes"] = {
                    **page(capture),
                    "status": "applied" if automatic else "pending_acceptance",
                }
                if reductions:
                    number = next(
                        i for i, f in enumerate(capture.files, 1) if f.path == reductions[0].path
                    )
                    native_info["native_changes"].update(
                        large_deletions=[r.describe() for r in reductions[:25]],
                        inspect={
                            "tool": "inspect_command_changes",
                            "source_call": capture.call,
                            "path_number": number,
                        },
                        review="Request review_large_deletion=true for the exact selection.",
                    )
        completed = _present_completed(context, completed, min(request.max_output_chars, 8000))
        completed = _safe_completed(context, completed)
        _record_history_capture(context, completed)
        _record_execution_identity(context, completed)
        _end_validation(
            context,
            termination="oom" if completed.oom_killed else "exited",
            exit_code=completed.exit_code,
            details=completed.output,
            output_truncated=completed.output_truncated,
        )
        return json.dumps(
            {
                "exit_code": completed.exit_code,
                "output": completed.output,
                "sandbox": completed.backend,
                "output_truncated": completed.output_truncated,
                "stdout_bytes": completed.stdout_bytes,
                "stderr_bytes": completed.stderr_bytes,
                **native_info,
                **_capture_metadata(context, completed),
                **(
                    {"command": command, "termination": "oom" if completed.oom_killed else "exited"}
                    if context.tool_output_policy == "bounded_evidence_v2"
                    else {}
                ),
            },
            ensure_ascii=False,
        )

    def classify_output(self, output: str) -> ErrorKind | None:
        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            return ErrorKind.COMMAND_FAILURE
        if not isinstance(payload, dict) or payload.get("exit_code") != 0:
            return ErrorKind.COMMAND_FAILURE
        return None

    @classmethod
    def _normalize_command(
        cls,
        command: list[str],
        repository: Path | None = None,
    ) -> list[str]:
        executable = Path(command[0]).name.casefold()
        if executable in {
            "python",
            "python.exe",
            "python3",
            "python3.exe",
            "py",
            "py.exe",
        }:
            canonical = ("python", *command[1:])
            normalized = [sys.executable, *command[1:]]
            cls._validate_compileall(canonical, repository)
        elif executable in {"git", "git.exe"}:
            canonical = ("git", *command[1:])
            normalized = ["git", *command[1:]]
            if canonical not in cls._allowed_git_commands:
                raise ValueError(f"command is not allowlisted: {' '.join(canonical)}")
        else:
            raise ValueError("command is not allowlisted")
        return normalized

    @staticmethod
    def _validate_compileall(command: tuple[str, ...], repository: Path | None = None) -> None:
        if command[:3] != ("python", "-m", "compileall"):
            raise ValueError(f"command is not allowlisted: {' '.join(command)}")
        targets = []
        for argument in command[3:]:
            if argument == "-q":
                continue
            if argument.startswith("-"):
                raise ValueError(f"compileall option is not allowlisted: {argument}")
            windows_path = PureWindowsPath(argument)
            posix_path = PurePosixPath(argument)
            if (
                windows_path.is_absolute()
                or posix_path.is_absolute()
                or ".." in windows_path.parts
                or ".." in posix_path.parts
            ):
                raise ValueError(f"compileall path escapes repository: {argument}")
            if repository is not None:
                root = repository.resolve(strict=True)
                resolved = (root / argument).resolve(strict=True)
                try:
                    resolved.relative_to(root)
                except ValueError as exc:
                    raise ValueError(f"compileall path escapes repository: {argument}") from exc
            targets.append(argument)
        if not targets:
            raise ValueError("compileall requires a repository-relative target")


def _safe_command_text(context: ToolContext, text: str) -> str:
    if context.tool_output_policy != "bounded_evidence_v2":
        return text
    redactor = context.state_store.redactor if context.state_store else SecretRedactor()
    return UntrustedContentGuard(redactor).inspect(text).safe_text


def _safe_completed(context: ToolContext, completed: SandboxResult) -> SandboxResult:
    if context.tool_output_policy != "bounded_evidence_v2":
        return completed
    return completed.model_copy(
        update={
            key: _safe_command_text(context, getattr(completed, key))
            for key in ("output", "history_stdout", "history_stderr")
        }
    )


def _record_history_capture(context: ToolContext, completed: SandboxResult) -> None:
    if not context.layered_context and context.tool_contract_version != "recovery_v1":
        return
    body = json.dumps(
        {
            "stdout": completed.history_stdout,
            "stderr": completed.history_stderr,
            **(
                {
                    "display_observation": {
                        "text": completed.output,
                        "projection": (
                            "head_tail_v1"
                            if context.command_output_presentation == "head_tail_v1"
                            else "display_tail"
                        ),
                        "part_of_capture_prefix": False,
                    }
                }
                if context.tool_output_policy == "bounded_evidence_v2"
                else {}
            ),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    context.raw_history_capture = (
        body,
        completed.history_capture_incomplete,
        completed.history_missing_bytes,
    )


def _record_timeout_capture(
    context: ToolContext,
    error: SandboxTimeoutError | SandboxInterruptedError,
    command: list[str],
    limit: int = 8000,
) -> None:
    if context.output_recovery_policy == "history_hint_v1":
        access = context.diagnostics["output_access"]
        assert isinstance(access, dict)
        access["capture_status"] = "partial" if error.captured is not None else "unavailable"
    if context.command_output_presentation == "head_tail_v1":
        from patchloop.sandbox_output import head_tail_streams

        output, omitted = (
            head_tail_streams(error.captured, limit) if error.captured is not None else ({}, False)
        )
        context.diagnostics["command_display"] = {
            "output": {name: _safe_command_text(context, text) for name, text in output.items()},
            "output_presentation": "head_tail_v1",
            "display_omitted": omitted,
            "history_capture_incomplete": True,
            "history_missing_bytes": "unknown",
            "termination": (
                error.reason if isinstance(error, SandboxInterruptedError) else "timeout"
            ),
        }
    if error.captured is not None:
        _end_validation(context, details=error.captured.stdout_tail + error.captured.stderr_tail)
    if (not context.layered_context and context.tool_contract_version != "recovery_v1") or (
        error.captured is None
    ):
        return
    command_display = context.diagnostics.get("command_display")
    body = json.dumps(
        {
            "stdout": _safe_command_text(context, error.captured.stdout_history),
            "stderr": _safe_command_text(context, error.captured.stderr_history),
            "termination": (
                error.reason if isinstance(error, SandboxInterruptedError) else "timeout"
            ),
            **(
                {
                    "command": command,
                    "missing_size_known": False,
                    "display_observation": {
                        "stdout": _safe_command_text(context, error.captured.stdout_tail),
                        "stderr": _safe_command_text(context, error.captured.stderr_tail),
                        "projection": (
                            "head_tail_v1"
                            if context.command_output_presentation == "head_tail_v1"
                            else "display_tail"
                        ),
                        "part_of_capture_prefix": False,
                    },
                }
                if context.tool_output_policy == "bounded_evidence_v2"
                else {}
            ),
            **(
                {
                    "display_observation": {
                        **command_display,
                        "projection": "head_tail_v1",
                        "part_of_capture_prefix": False,
                    }
                }
                if isinstance(command_display, dict)
                else {}
            ),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    context.raw_history_capture = (body, True, error.captured.history_missing_bytes)


def _begin_validation(context: ToolContext, requested: list[str], effective: list[str]) -> None:
    environment = {
        "backend": getattr(context.sandbox, "name", "unknown"),
        "workspace_observation": workspace_observation(context),
    }
    config = getattr(context.sandbox, "config", None)
    if config is not None:
        environment["image_reference"] = config.image
        if config.image.startswith("sha256:"):
            environment["image_id"] = config.image
    context.diagnostics[METADATA_KEY] = {
        "requested_command": requested,
        "effective_command": effective,
        "workspace_ref": str(context.repository),
        "environment_ref": environment,
        "termination": "not_started",
    }


def _end_validation(context: ToolContext, **facts: object) -> None:
    metadata = context.diagnostics[METADATA_KEY]
    assert isinstance(metadata, dict)
    metadata.update(facts)


def _record_execution_identity(context: ToolContext, completed: SandboxResult) -> None:
    metadata = context.diagnostics[METADATA_KEY]
    assert isinstance(metadata, dict)
    environment = metadata["environment_ref"]
    environment["backend"] = completed.backend
    if completed.image_id:
        environment["image_id"] = completed.image_id
    if completed.execution_id or completed.managed_command_id:
        environment["execution"] = {
            "execution_id": completed.execution_id,
            "managed_command_id": completed.managed_command_id,
        }


def _present_completed(context: ToolContext, completed: SandboxResult, limit: int) -> SandboxResult:
    if context.command_output_presentation != "head_tail_v1" or completed.captured is None:
        return completed
    from patchloop.sandbox_output import head_tail_streams, render_head_tail

    output, omitted = render_head_tail(completed.captured, limit)
    context.diagnostics["command_output_streams"] = {
        name: _safe_command_text(context, text)
        for name, text in head_tail_streams(completed.captured, limit)[0].items()
    }
    return completed.model_copy(update={"output": output, "output_truncated": omitted})


def _capture_metadata(context: ToolContext, completed: SandboxResult) -> dict[str, object]:
    if context.output_recovery_policy == "history_hint_v1":
        access = context.diagnostics["output_access"]
        assert isinstance(access, dict)
        access["capture_status"] = (
            "partial"
            if completed.history_capture_incomplete or completed.history_missing_bytes
            else "complete"
            if completed.captured is not None
            or completed.history_stdout
            or completed.history_stderr
            else "unknown"
        )
        access["display_omitted"] = completed.output_truncated
    if context.command_output_presentation != "head_tail_v1":
        return (
            {
                "history_capture_incomplete": completed.history_capture_incomplete,
                "history_missing_bytes": completed.history_missing_bytes,
            }
            if context.output_recovery_policy == "history_hint_v1"
            else {}
        )
    return {
        **(
            {
                "output": context.diagnostics.pop("command_output_streams"),
                "output_presentation": "head_tail_v1",
            }
            if "command_output_streams" in context.diagnostics
            else {}
        ),
        "display_omitted": completed.output_truncated,
        "history_capture_incomplete": completed.history_capture_incomplete,
        "history_missing_bytes": completed.history_missing_bytes,
    }


def _begin_output_access(context: ToolContext, requested: int) -> None:
    if context.output_recovery_policy == "history_hint_v1":
        context.diagnostics["output_access"] = {
            "requested_chars": requested,
            "effective_display_cap_chars": min(requested, 8000),
            "capture_status": "unavailable",
        }
