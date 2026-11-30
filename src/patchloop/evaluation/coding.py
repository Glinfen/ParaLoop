"""End-to-end coding task execution with independent test verification."""

from __future__ import annotations

import hashlib
import shutil
import statistics
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import perf_counter
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolContractVersion
from patchloop.evaluation.manifest import IGNORED_PARTS, repository_tree_sha256
from patchloop.evaluation.models import Difficulty, TaskType
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers.base import ModelProvider
from patchloop.runtime import AgentRuntime
from patchloop.sandbox import CommandSandbox, SandboxError, SandboxTimeoutError
from patchloop.tools import (
    ApplyPatchTool,
    CreateFileTool,
    GetDiffTool,
    PermissionLevel,
    ReadHistoryTool,
    ReplaceTextTool,
    RestoreFileTool,
    RewriteTodoListTool,
    RunCommandTool,
    RunTestsTool,
    ToolContext,
    ToolGateway,
    ToolPolicy,
    UpdatePlanTool,
    UpdateTodoStatusTool,
    WriteFileTool,
    WriteTaskNoteTool,
)
from patchloop.tools.base import Tool
from patchloop.tools.catalog import repository_tools


class HiddenTestDefinition(BaseModel):
    source: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CodingTaskDefinition(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    fixture: str
    fixture_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    goal: str = Field(min_length=1)
    task_type: TaskType
    difficulty: Difficulty
    test_command: list[str] = Field(min_length=1)
    expected_changed_files: list[str] = Field(min_length=1)
    forbidden_changed_files: list[str] = Field(default_factory=list)
    allowed_extra_files: list[str] = Field(default_factory=list)
    hidden_tests: list[HiddenTestDefinition] = Field(default_factory=list)
    max_steps: int = Field(default=24, ge=1, le=100)
    max_cost_usd: float = Field(default=1.0, gt=0.0)


class CodingTaskManifest(BaseModel):
    schema_version: str = Field(default="1.0", pattern=r"^1\.0$")
    suite_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    revision: str = Field(min_length=1)
    tasks: list[CodingTaskDefinition] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_tasks(self) -> CodingTaskManifest:
        identifiers = [task.id for task in self.tasks]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("coding task ids must be unique")
        return self


class CodingTaskResult(BaseModel):
    task_id: str
    repeat: int = Field(ge=1)
    success: bool
    agent_status: TaskStatus
    tests_passed: bool
    expected_files_changed: bool
    forbidden_files_unchanged: bool
    only_allowed_files_changed: bool
    changed_files: list[str]
    missing_expected_files: list[str]
    forbidden_changes: list[str]
    unexpected_changes: list[str]
    hidden_tests_used: int = Field(ge=0)
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_usd: float = Field(ge=0.0)
    duration_ms: float = Field(ge=0.0)
    verifier_exit_code: int | None = None
    verifier_output: str = ""
    error: str | None = None
    workspace: str
    trace_path: str


class CodingBenchmarkReport(BaseModel):
    suite_id: str
    suite_revision: str
    provider: str
    repeats: int = Field(ge=1)
    total_runs: int = Field(ge=0)
    successful_runs: int = Field(ge=0)
    success_rate: float = Field(ge=0.0, le=1.0)
    test_pass_rate: float = Field(ge=0.0, le=1.0)
    agent_completion_rate: float = Field(ge=0.0, le=1.0)
    mean_duration_ms: float = Field(ge=0.0)
    total_input_tokens: int = Field(ge=0)
    total_output_tokens: int = Field(ge=0)
    total_cost_usd: float = Field(ge=0.0)
    results: list[CodingTaskResult]


def load_coding_manifest(path: Path) -> CodingTaskManifest:
    return CodingTaskManifest.model_validate_json(path.read_text(encoding="utf-8"))


class CodingBenchmarkRunner:
    def __init__(
        self,
        root: Path,
        work_root: Path,
        provider_factory: Callable[[], ModelProvider],
        sandbox_factory: Callable[[], CommandSandbox],
        *,
        repeats: int = 1,
        tool_contract_version: ToolContractVersion = "legacy_v1",
        execution: TaskExecutionConfig | None = None,
    ) -> None:
        if repeats < 1:
            raise ValueError("coding benchmark repeats must be positive")
        self.root = root.resolve(strict=True)
        self.work_root = work_root.resolve()
        self.provider_factory = provider_factory
        self.sandbox_factory = sandbox_factory
        self.repeats = repeats
        self.tool_contract_version = tool_contract_version
        self.execution = (
            TaskExecutionConfig.for_new_task(
                tool_contract_version=tool_contract_version, tool_recovery_policy="legacy_limits_v1"
            )
            if execution is None
            else execution.model_copy(deep=True)
        )

    def run(self, manifest: CodingTaskManifest) -> CodingBenchmarkReport:
        first_provider = self.provider_factory()
        run_root = self.work_root / f"run-{uuid4()}"
        run_root.mkdir(parents=True, exist_ok=False)
        results = []
        provider_name = first_provider.name
        first_provider_pending = True
        for repeat in range(1, self.repeats + 1):
            for definition in manifest.tasks:
                if first_provider_pending:
                    provider = first_provider
                    first_provider_pending = False
                else:
                    provider = self.provider_factory()
                results.append(self._run_task(definition, repeat, run_root, provider))
        total = len(results)
        durations = [result.duration_ms for result in results]
        return CodingBenchmarkReport(
            suite_id=manifest.suite_id,
            suite_revision=manifest.revision,
            provider=provider_name,
            repeats=self.repeats,
            total_runs=total,
            successful_runs=sum(result.success for result in results),
            success_rate=sum(result.success for result in results) / total if total else 0.0,
            test_pass_rate=sum(result.tests_passed for result in results) / total if total else 0.0,
            agent_completion_rate=(
                sum(result.agent_status is TaskStatus.COMPLETED for result in results) / total
                if total
                else 0.0
            ),
            mean_duration_ms=statistics.mean(durations) if durations else 0.0,
            total_input_tokens=sum(result.input_tokens for result in results),
            total_output_tokens=sum(result.output_tokens for result in results),
            total_cost_usd=sum(result.cost_usd for result in results),
            results=results,
        )

    def _run_task(
        self,
        definition: CodingTaskDefinition,
        repeat: int,
        run_root: Path,
        provider: ModelProvider,
    ) -> CodingTaskResult:
        source = (self.root / definition.fixture).resolve(strict=True)
        source.relative_to(self.root)
        actual_hash = repository_tree_sha256(source)
        if actual_hash != definition.fixture_sha256:
            raise ValueError(
                f"coding fixture {definition.id} fingerprint mismatch: "
                f"expected {definition.fixture_sha256}, got {actual_hash}"
            )
        workspace = run_root / f"{definition.id}-r{repeat}"
        hidden_sources = self._validate_hidden_tests(definition)
        shutil.copytree(
            source,
            workspace,
            ignore=shutil.ignore_patterns(*IGNORED_PARTS),
        )
        original_files = _workspace_file_hashes(workspace)
        state = workspace / ".patchloop"
        trace = EventLogger(state / "trace.jsonl")
        store = SQLiteStore(state / "patchloop.db")
        context = ToolContext(workspace, self.sandbox_factory())
        gateway = ToolGateway(
            context,
            _coding_tools(
                layered=self.execution.append_only_optimization == "layered_v1",
                recovery=self.execution.tool_contract_version == "recovery_v1",
                edit_recovery=self.execution.edit_recovery_policy == "last_edit_v1",
                jedi_navigation=self.execution.python_navigation == "jedi_v1",
                python_index=self.execution.python_code_intelligence,
                multilingual_code_index=self.execution.multilingual_code_index,
                command_execution_policy=self.execution.command_execution_policy,
            ),
            trace,
            ToolPolicy(
                frozenset({PermissionLevel.READ, PermissionLevel.WRITE, PermissionLevel.EXECUTE})
            ),
        )
        task = Task(
            goal=definition.goal,
            repository=str(workspace),
            budget=TaskBudget(
                max_steps=definition.max_steps,
                max_cost_usd=definition.max_cost_usd,
            ),
            execution=self.execution.model_copy(deep=True),
        )
        started = perf_counter()
        result = AgentRuntime(provider, gateway, trace, store).run(task)
        agent_files = _workspace_file_hashes(workspace)
        verifier_exit_code: int | None = None
        verifier_output = ""
        verification_error: str | None = None
        try:
            self._inject_hidden_tests(hidden_sources, workspace)
            command = RunTestsTool._normalize_command(definition.test_command, context)
            verification = self.sandbox_factory().execute(
                command,
                workspace,
                timeout_seconds=120.0,
                max_output_chars=20_000,
            )
            verifier_exit_code = verification.exit_code
            verifier_output = verification.output
        except (OSError, ValueError, SandboxError, SandboxTimeoutError) as exc:
            verification_error = f"{type(exc).__name__}: {exc}"
        duration_ms = (perf_counter() - started) * 1_000
        changed_files = sorted(
            path
            for path in original_files.keys() | agent_files.keys()
            if original_files.get(path) != agent_files.get(path)
        )
        expected = set(definition.expected_changed_files)
        forbidden = set(definition.forbidden_changed_files)
        allowed = expected | set(definition.allowed_extra_files)
        missing = sorted(expected - set(changed_files))
        forbidden_changes = sorted(forbidden & set(changed_files))
        unexpected_changes = sorted(set(changed_files) - allowed)
        tests_passed = verifier_exit_code == 0
        success = tests_passed and not missing and not forbidden_changes and not unexpected_changes
        report = result.report
        error_parts = [item for item in (result.error, verification_error) if item]
        return CodingTaskResult(
            task_id=definition.id,
            repeat=repeat,
            success=success,
            agent_status=result.status,
            tests_passed=tests_passed,
            expected_files_changed=not missing,
            forbidden_files_unchanged=not forbidden_changes,
            only_allowed_files_changed=not unexpected_changes,
            changed_files=changed_files,
            missing_expected_files=missing,
            forbidden_changes=forbidden_changes,
            unexpected_changes=unexpected_changes,
            hidden_tests_used=len(hidden_sources),
            steps=len(store.list_steps(task.id)),
            tool_calls=report.tool_calls if report is not None else 0,
            input_tokens=report.input_tokens if report is not None else 0,
            output_tokens=report.output_tokens if report is not None else 0,
            cost_usd=report.cost_usd if report is not None else 0.0,
            duration_ms=duration_ms,
            verifier_exit_code=verifier_exit_code,
            verifier_output=verifier_output[-4_000:],
            error="; ".join(error_parts) or None,
            workspace=str(workspace),
            trace_path=str(trace.path),
        )

    def _validate_hidden_tests(self, definition: CodingTaskDefinition) -> list[tuple[Path, str]]:
        resolved: list[tuple[Path, str]] = []
        destinations: set[str] = set()
        for hidden in definition.hidden_tests:
            source = (self.root / hidden.source).resolve(strict=True)
            source.relative_to(self.root)
            if not source.is_file():
                raise ValueError(f"hidden test source is not a file: {hidden.source}")
            actual_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            if actual_hash != hidden.sha256:
                raise ValueError(
                    f"hidden test fingerprint mismatch for {definition.id}: "
                    f"expected {hidden.sha256}, got {actual_hash}"
                )
            destination = _safe_relative_path(hidden.destination)
            if destination in destinations:
                raise ValueError(f"duplicate hidden test destination: {destination}")
            destinations.add(destination)
            resolved.append((source, destination))
        return resolved

    @staticmethod
    def _inject_hidden_tests(hidden_tests: list[tuple[Path, str]], workspace: Path) -> None:
        for source, relative in hidden_tests:
            destination = (workspace / relative).resolve(strict=False)
            destination.relative_to(workspace)
            if destination.exists():
                raise ValueError(f"hidden test destination already exists: {relative}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


def _coding_tools(
    *,
    layered: bool = False,
    recovery: bool = False,
    edit_recovery: bool = False,
    jedi_navigation: bool = False,
    python_index: bool = False,
    multilingual_code_index: bool = False,
    command_execution_policy: str = "restricted_v1",
) -> list[Tool]:
    plan_tools: list[Tool] = (
        [RewriteTodoListTool(), UpdateTodoStatusTool(), WriteTaskNoteTool(), ReadHistoryTool()]
        if layered
        else [UpdatePlanTool(), *([ReadHistoryTool()] if recovery else [])]
    )
    return [
        *repository_tools(
            python_index=python_index,
            multilingual_code_index=multilingual_code_index,
            jedi_navigation=jedi_navigation,
        ),
        *plan_tools,
        CreateFileTool(),
        ApplyPatchTool(),
        ReplaceTextTool(),
        WriteFileTool(),
        *([RestoreFileTool()] if edit_recovery else []),
        RunTestsTool(),
        *([RunCommandTool()] if command_execution_policy == "sandboxed_argv_v1" else []),
        GetDiffTool(),
    ]


def _workspace_file_hashes(repository: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in repository.rglob("*"):
        relative = path.relative_to(repository)
        if any(part in IGNORED_PARTS for part in relative.parts):
            continue
        if path.is_symlink():
            hashes[relative.as_posix()] = f"symlink:{path.readlink()}"
        elif path.is_file():
            hashes[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _safe_relative_path(value: str) -> str:
    windows_path = PureWindowsPath(value)
    posix_path = PurePosixPath(value)
    if (
        windows_path.is_absolute()
        or posix_path.is_absolute()
        or ".." in windows_path.parts
        or ".." in posix_path.parts
    ):
        raise ValueError(f"hidden test destination escapes workspace: {value}")
    return posix_path.as_posix()
