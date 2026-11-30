"""Typed tool contract and repository boundary enforcement."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextvars import ContextVar
from enum import StrEnum
from functools import wraps
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from patchloop.changes import FileChangeTracker
from patchloop.domain import ErrorKind, Plan, PostEditDiagnostics, ToolAdditionalContext
from patchloop.execution.policy import (
    ActionDescriptor,
    PolicyAction,
    PolicyNormalizationError,
    ResourceKind,
    ResourceSelector,
    digest,
    normalize_command,
    normalize_path,
)
from patchloop.providers.base import ToolSpec
from patchloop.security import RiskLevel, SecretRedactor

if TYPE_CHECKING:
    from patchloop.context.mutations import PreparedTaskMutation
    from patchloop.domain import ToolResult
    from patchloop.events import SessionEvent
    from patchloop.execution.models import FileEffectPrecondition
    from patchloop.persistence import SQLiteStore
    from patchloop.sandbox import CommandSandbox
    from patchloop.workspace.models import ChangeRecord, WorkspaceHandle
    from patchloop.workspace.native_commands import NativeCommandWorkspace
    from patchloop.workspace.ownership import ChangeOwnershipLedger


_invocation: ContextVar[tuple[int, int] | None] = ContextVar("policy_checked_tool", default=None)


class PathDeniedError(ValueError):
    pass


class ToolTimeoutError(TimeoutError):
    pass


class ReadCancelled(BaseException):
    """Cooperative control signal, never normalized to an ordinary tool failure."""


class PermissionLevel(StrEnum):
    READ = "read"
    WRITE = "write"
    EXECUTE = "execute"


class ToolInputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolContext:
    def __init__(
        self,
        repository: Path,
        sandbox: CommandSandbox | None = None,
        *,
        workspace: WorkspaceHandle | None = None,
        ledger: ChangeOwnershipLedger | None = None,
    ) -> None:
        self.repository = repository.resolve(strict=True)
        if not self.repository.is_dir():
            raise ValueError(f"repository is not a directory: {self.repository}")
        self.changes = FileChangeTracker(self.repository)
        self.plan: Plan | None = None
        self.requires_replan = False
        self.replan_count = 0
        self.recent_paths: list[str] = []
        self.sandbox = sandbox
        # Host-only authorization for an attested unattended container. Never populated
        # from model arguments or ordinary TaskExecutionConfig/CLI settings.
        self.command_approval_sandbox: CommandSandbox | None = None
        self.session_id = ""
        self.worker_instructions = ""
        self.step_observations: Callable[[int], list[SessionEvent]] | None = None
        self.completion_feedback: Callable[[], str | None] | None = None
        self.behavior_run_feedback: Callable[[ToolResult], str | None] | None = None
        self.config_version = "1"
        self.workspace = workspace
        self.ledger = ledger
        self.effect_id: str | None = None
        self.edit_snapshot: FileEffectPrecondition | None = None
        self.workspace_change: ChangeRecord | None = None
        self.native_workspace: NativeCommandWorkspace | None = None
        self.native_workspace_required = False
        self.task_id: str = ""
        self.state_store: SQLiteStore | None = None
        self.layered_context = False
        self.exploration_policy = "legacy_v1"
        self.tool_output_policy = "legacy_v1"
        self.code_understanding_profile = "legacy_v1"
        self.python_code_intelligence = True
        self.command_execution_policy = "restricted_v1"
        self.tool_contract_version = "legacy_v1"
        self.todo_policy = "legacy_v1"
        self.tool_recovery_policy: Literal["legacy_limits_v1", "feedback_v1"] = "legacy_limits_v1"
        self.task_notes_policy = "legacy_v1"
        self.post_edit_diagnostics = "off"
        self.output_recovery_policy = "legacy_v1"
        self.edit_recovery_policy = "off"
        self.repair_feedback_policy = "off"
        self.command_output_presentation = "legacy_tail_v1"
        self.environment_observation = "legacy_v1"
        self.command_workdir_policy = "repository_root_v1"
        self.tool_scheduling_policy = "serial_v1"
        self.capabilities: dict[str, str] = {}
        self.diagnostic_read_allowed = False
        self.prepared_mutation: PreparedTaskMutation | None = None
        self.call_id: str | None = None
        self.post_edit_diagnostic: PostEditDiagnostics | None = None
        self.read_redactor: SecretRedactor | None = None
        self.cancellation: Event | None = None
        self.raw_history_capture: tuple[str, bool, int] | None = None
        # Invocation-local trace evidence, never part of the model-facing tool output.
        self.diagnostics: dict[str, object] = {}
        self.restored_validation_call_ids: set[str] = set()
        if workspace is not None and workspace.effective_root.resolve() != self.repository:
            raise ValueError("workspace does not match tool repository")

    def add_context(self, content: str, *, source: str) -> None:
        """Attach a message to this call's receipt for the next model step."""
        entry = ToolAdditionalContext(source=source, content=content)
        entries = self.diagnostics.setdefault("additional_contexts", [])
        if not isinstance(entries, list):
            raise TypeError("additional_contexts must be a list")
        entries.append(entry.model_dump(mode="json"))

    @property
    def legacy_limits_enforced(self) -> bool:
        return self.tool_recovery_policy == "legacy_limits_v1"

    @property
    def structured_failures(self) -> bool:
        return self.tool_contract_version == "recovery_v1" or self.todo_policy == "adaptive_v1"

    def _run_policy_checked(self, tool: Tool, arguments: BaseModel) -> str:
        """Gateway-only dispatch; this is an API guard, not Python process isolation."""
        token = _invocation.set((id(tool), id(self)))
        try:
            return tool.run(arguments, self)
        finally:
            _invocation.reset(token)

    def resolve_path(self, relative_path: str, *, must_exist: bool = True) -> Path:
        value = (
            relative_path.replace("\\", "/")
            if self.tool_contract_version == "recovery_v1"
            else relative_path
        )
        candidate = (self.repository / value).resolve(strict=must_exist)
        try:
            candidate.relative_to(self.repository)
        except ValueError as exc:
            raise PathDeniedError(f"path escapes repository: {relative_path}") from exc
        return candidate

    def remember_access(self, path: Path) -> None:
        relative = path.relative_to(self.repository).as_posix()
        self.recent_paths = [relative, *[item for item in self.recent_paths if item != relative]][
            :20
        ]

    def check_cancelled(self) -> None:
        if self.cancellation is not None and self.cancellation.is_set():
            raise ReadCancelled()


class Tool(ABC):
    name: str
    description: str
    input_model: type[BaseModel]
    argument_retry_hint: str | None = None
    permission: PermissionLevel = PermissionLevel.READ
    scheduling: Literal["exclusive", "read_parallel"] = "exclusive"
    policy_state_optional = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        implementation = cls.__dict__.get("run")
        if implementation is None:
            return

        @wraps(implementation)
        def guarded(self: Tool, arguments: BaseModel, context: ToolContext) -> str:
            if _invocation.get() != (id(self), id(context)):
                raise PermissionError("tools must execute through the policy gateway")
            # Do not let an adapter invoke another tool with its own authorization.
            _invocation.set(None)
            result: str = implementation(self, arguments, context)
            return result

        cls.run = guarded  # type: ignore[method-assign]

    def input_model_for(self, version: str) -> type[BaseModel]:
        return self.input_model

    def input_model_for_context(self, context: ToolContext) -> type[BaseModel]:
        return self.input_model_for(context.tool_contract_version)

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        """Describe repository tools; external tools must override this contract."""
        values = arguments.model_dump(mode="json")
        resources: list[ResourceSelector] = []
        file_states: list[dict[str, object]] = []
        for name, value in values.items():
            if name.casefold().endswith("path") and isinstance(value, str):
                resource = normalize_path(value, context)
                resources.append(resource)
                if include_state and self.permission is PermissionLevel.WRITE:
                    path = context.resolve_path(value, must_exist=False)
                    if context.structured_failures and path.exists() and not path.is_file():
                        from patchloop.tools.contracts import ToolContractError, file_failure

                        code = "file_exists" if self.name == "create_file" else "not_a_file"
                        raise ToolContractError(
                            file_failure(
                                code,
                                f"{code.replace('_', ' ')}: {value}",
                                value,
                                invoked=False,
                            )
                        )
                    file_states.append(
                        {
                            "path": resource.value,
                            "existed": path.exists(),
                            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()
                            if path.exists()
                            else None,
                        }
                    )
        command = values.get("command")
        if command is not None:
            if not isinstance(command, list) or not all(isinstance(item, str) for item in command):
                raise PolicyNormalizationError("command must be an argument vector")
            resources.append(normalize_command(command))
        if not resources:
            resources.append(ResourceSelector(kind=ResourceKind.WORKSPACE, value="."))
        action, risk = {
            PermissionLevel.READ: (PolicyAction.READ, RiskLevel.LOW),
            PermissionLevel.WRITE: (PolicyAction.EDIT, RiskLevel.MEDIUM),
            PermissionLevel.EXECUTE: (PolicyAction.EXECUTE, RiskLevel.HIGH),
        }[self.permission]
        return ActionDescriptor(
            action=action,
            tool_name=self.name,
            workspace_ref=str(context.repository),
            session_id=context.session_id,
            resources=tuple(resources),
            arguments_fingerprint=digest(values),
            resource_state_fingerprint=digest(file_states) if file_states else "",
            side_effect=self.permission != PermissionLevel.READ,
            risk=risk,
        )

    def specification(
        self, version: str = "legacy_v1", *, context: ToolContext | None = None
    ) -> ToolSpec:
        model = self.input_model_for_context(context) if context else self.input_model_for(version)
        schema: dict[str, Any] = model.model_json_schema()
        description = self.description
        if (
            context is not None
            and context.edit_recovery_policy == "last_edit_v1"
            and self.name in {"write_file", "replace_text", "apply_patch"}
        ):
            description += (
                " Prefer replace_text/apply_patch for localized changes to existing files. "
                "write_file requires the complete target file, never a read excerpt, "
                "truncated output or placeholder comment."
            )
        return ToolSpec(
            name=self.name,
            description=description,
            parameters=schema,
            permission=self.permission,
        )

    def classify_output(self, output: str) -> ErrorKind | None:
        return None

    @abstractmethod
    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        raise NotImplementedError
