"""Tool registration, validation, execution, timing, and error normalization."""

from __future__ import annotations

import hashlib
import json
import os
import traceback
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from threading import Event as CancellationEvent
from time import perf_counter

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from patchloop.context.history import history_id
from patchloop.domain import ErrorKind, ToolAdditionalContext, ToolCall, ToolFailureV1, ToolResult
from patchloop.events import Event, EventLogger
from patchloop.execution.policy import (
    ActionDescriptor,
    PolicyAction,
    PolicyEngine,
    PolicyEvaluation,
    PolicyNormalizationError,
    PolicyRule,
    ResourceKind,
    digest,
)
from patchloop.providers.base import ToolSpec
from patchloop.security import (
    RISK_ORDER,
    ApprovalRequest,
    PolicyDecision,
    RiskAssessment,
    RiskLevel,
    SecretRedactor,
    UnresolvedToolArgument,
    assert_executable_tool_arguments,
)
from patchloop.tools.base import (
    PathDeniedError,
    PermissionLevel,
    ReadCancelled,
    Tool,
    ToolContext,
    ToolTimeoutError,
)
from patchloop.tools.contracts import (
    ERROR_KINDS,
    ToolContractError,
    argument_failure,
    backend_failure,
    file_failure,
    policy_failure,
    validate_arguments,
)
from patchloop.tools.invocation import Continuation, FinishReady, ReadSnapshot, run_serial
from patchloop.verification import METADATA_KEY, brief, command_fact


def _failure_output(tool: Tool | None, failure: ToolFailureV1) -> str:
    if tool and tool.argument_retry_hint and failure.details.kind == "argument":
        return json.dumps(
            {
                "reason": failure.message,
                "field_paths": failure.field_paths,
                "next_action": failure.details.next_action,
            },
            ensure_ascii=False,
        )
    return failure.message


class ToolPolicy:
    def __init__(
        self,
        allowed_permissions: frozenset[PermissionLevel] | None = None,
        require_plan_for_mutations: bool = True,
        approval_threshold: RiskLevel | None = None,
        approval_handler: Callable[[ApprovalRequest], bool] | None = None,
        *,
        policy_extension: bool = False,
        rules: tuple[PolicyRule, ...] = (),
        configuration_fingerprint: str = "",
    ) -> None:
        self.allowed_permissions = (
            frozenset({PermissionLevel.READ})
            if allowed_permissions is None
            else allowed_permissions
        )
        self.require_plan_for_mutations = require_plan_for_mutations
        self.approval_threshold = approval_threshold
        self.approval_handler = approval_handler
        self.policy_extension = policy_extension
        self.rules = rules
        self.configuration_fingerprint = configuration_fingerprint
        self.capabilities: dict[str, str] = {}
        self.contract_version = "legacy_v1"
        self.todo_policy = "legacy_v1"
        self.tool_recovery_policy = "legacy_limits_v1"
        self.rule_loader: Callable[[str], list[PolicyRule]] | None = None
        self.engine = PolicyEngine()

    def allows(self, tool: Tool) -> bool:
        return tool.permission in self.allowed_permissions

    @property
    def version(self) -> str:
        payload = {
            "allowed_permissions": sorted(item.value for item in self.allowed_permissions),
            "approval_threshold": (
                None if self.approval_threshold is None else self.approval_threshold.value
            ),
            "require_plan_for_mutations": self.require_plan_for_mutations,
        }
        if self.policy_extension:
            payload["policy_extension"] = True
        if self.configuration_fingerprint:
            payload["configuration_fingerprint"] = self.configuration_fingerprint
        if self.contract_version != "legacy_v1":
            payload["tool_contract_version"] = self.contract_version
        if self.todo_policy != "legacy_v1":
            payload["todo_policy"] = self.todo_policy
        if self.tool_recovery_policy != "legacy_limits_v1":
            payload["tool_recovery_policy"] = self.tool_recovery_policy
        payload.update(self.capabilities)
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return f"tool-policy-v1:{digest}"

    def plan_required(self, tool: Tool, call: ToolCall, context: ToolContext) -> bool:
        if (
            not context.legacy_limits_enforced
            or not self.require_plan_for_mutations
            or tool.permission is PermissionLevel.READ
        ):
            return False
        if context.todo_policy == "legacy_v1":
            return True
        changed = {p.casefold() if os.name == "nt" else p for p in context.changes.changed_paths()}
        if tool.name == "run_tests":
            return len(changed) > 1
        try:
            parsed = tool.input_model_for_context(context).model_validate(call.arguments)
            descriptor = tool.policy_descriptor(parsed, context, include_state=False)
        except (ValueError, OSError):
            return True
        paths = {r.value for r in descriptor.resources if r.kind is ResourceKind.PATH}
        return (
            tool.permission is not PermissionLevel.WRITE
            or not paths
            or len(paths) != len(descriptor.resources)
            or len(paths | changed) > 1
        )

    @staticmethod
    def failure_requires_replan(result: ToolResult, context: ToolContext) -> bool:
        if not context.legacy_limits_enforced or result.success:
            return False
        failure = result.failure
        if context.todo_policy == "adaptive_v1" and failure is not None:
            local_codes = {
                "unknown_tool",
                "invalid_arguments",
                "revision_conflict",
                "unknown_todo_id",
                "invalid_evidence_ref",
                "empty_path",
                "invalid_line_range",
                "file_not_found",
                "not_a_file",
                "file_exists",
                "edit_match_missing",
                "large_deletion",
                "submodule_unavailable",
                "edit_match_ambiguous",
            }
            if (
                failure.code in local_codes
                and failure.category in {"input", "precondition"}
                and failure.phase in {"arguments", "precondition"}
                and failure.effect_certainty != "unknown"
            ):
                return False
        return True

    def assess(
        self,
        task_id: str,
        call: ToolCall,
        tool: Tool,
        context: ToolContext,
    ) -> RiskAssessment:
        return self._assess(task_id, call, tool, context)

    def assess_for_preparation(
        self,
        task_id: str,
        call: ToolCall,
        tool: Tool,
        context: ToolContext,
    ) -> RiskAssessment:
        """Evaluate policy without consuming or requesting an approval."""

        return self._assess(task_id, call, tool, context)

    def evaluate(
        self,
        task_id: str,
        call: ToolCall,
        tool: Tool,
        context: ToolContext,
        *,
        parsed: BaseModel | None = None,
        include_state: bool | None = None,
    ) -> PolicyEvaluation:
        parsed = parsed or tool.input_model_for_context(context).model_validate(call.arguments)
        if include_state is None and tool.permission is PermissionLevel.WRITE:
            boundary = self.evaluate(
                task_id, call, tool, context, parsed=parsed, include_state=False
            )
            if (
                boundary.decision is not PolicyDecision.REQUIRE_APPROVAL
                and tool.name != "restore_file"
                and not getattr(parsed, "review_large_deletion", False)
            ):
                return boundary
        descriptor = (
            tool.policy_descriptor(parsed, context, include_state=include_state is not False)
            if type(tool).policy_descriptor is Tool.policy_descriptor or tool.policy_state_optional
            else tool.policy_descriptor(parsed, context)
        )
        if (
            descriptor.tool_name != tool.name
            or descriptor.workspace_ref != str(context.repository)
            or descriptor.session_id != context.session_id
            or descriptor.arguments_fingerprint != digest(parsed.model_dump(mode="json"))
        ):
            raise ValueError("tool descriptor binding mismatch")
        rules = self.rules
        if self.rule_loader is not None:
            rules = (*rules, *self.rule_loader(descriptor.workspace_ref))
        evaluation = self.engine.evaluate(
            descriptor,
            rules=rules,
            policy_version=self.version,
            config_version=context.config_version,
        )
        legacy = self._legacy_assess(task_id, call, tool, context)
        if context.structured_failures and evaluation.decision is PolicyDecision.DENY:
            return evaluation
        reason: str | None = None
        if not self.allows(tool):
            reason = f"permission denied for {tool.permission} tool: {call.name}"
        elif (
            descriptor.native_write_paths and PermissionLevel.WRITE not in self.allowed_permissions
        ):
            reason = "native source writes require write permission"
        elif legacy.decision is PolicyDecision.DENY:
            reason = legacy.reason
        elif self.require_plan_for_mutations and tool.permission != PermissionLevel.READ:
            if context.plan is None and self.plan_required(tool, call, context):
                reason = f"an execution plan is required before using {call.name}"
            elif context.legacy_limits_enforced and context.requires_replan:
                plan_tool = (
                    "update_todo_status or rewrite_todo_list"
                    if context.layered_context
                    else "update_plan"
                )
                reason = f"{plan_tool} is required after the previous failure before {call.name}"
        if reason is not None:
            return evaluation.model_copy(update={"decision": PolicyDecision.DENY, "reason": reason})
        if (
            not self.policy_extension
            and not descriptor.large_deletions
            and not (
                tool.name == "run_command"
                and context.command_execution_policy == "sandboxed_argv_v1"
            )
            and not rules
            and descriptor.action in {PolicyAction.READ, PolicyAction.EDIT, PolicyAction.EXECUTE}
            and evaluation.decision is not PolicyDecision.DENY
        ):
            return evaluation.model_copy(
                update={"decision": legacy.decision, "reason": legacy.reason}
            )
        return evaluation

    def _assess(
        self, task_id: str, call: ToolCall, tool: Tool, context: ToolContext
    ) -> RiskAssessment:
        if context.structured_failures:
            risk = {
                PermissionLevel.READ: RiskLevel.LOW,
                PermissionLevel.WRITE: RiskLevel.MEDIUM,
                PermissionLevel.EXECUTE: RiskLevel.HIGH,
            }[tool.permission]
            if not self.allows(tool):
                return RiskAssessment(
                    risk=risk,
                    allowed=False,
                    decision=PolicyDecision.DENY,
                    reason=f"permission denied for {tool.permission} tool: {call.name}",
                )
            parsed, failure = validate_arguments(
                tool.input_model_for_context(context), call.arguments, call.arguments_error
            )
            if failure is not None or parsed is None:
                return RiskAssessment(
                    risk=risk,
                    allowed=False,
                    decision=PolicyDecision.DENY,
                    reason=failure.message if failure is not None else "invalid arguments",
                )
            try:
                evaluation = self.evaluate(
                    task_id, call, tool, context, parsed=parsed, include_state=False
                )
            except (OSError, ValueError):
                return RiskAssessment(
                    risk=RiskLevel.CRITICAL,
                    allowed=False,
                    decision=PolicyDecision.DENY,
                    reason="action descriptor cannot be safely normalized",
                )
            return RiskAssessment(
                risk=evaluation.risk,
                decision=evaluation.decision,
                allowed=evaluation.decision is PolicyDecision.ALLOW,
                approval_required=evaluation.decision is PolicyDecision.REQUIRE_APPROVAL,
                reason=evaluation.reason,
            )
        legacy = self._legacy_assess(task_id, call, tool, context)
        if legacy.decision is PolicyDecision.DENY:
            return legacy
        try:
            evaluation = self.evaluate(task_id, call, tool, context)
        except (ValueError, OSError):
            return RiskAssessment(
                risk=RiskLevel.CRITICAL,
                allowed=False,
                decision=PolicyDecision.DENY,
                reason="action descriptor cannot be safely normalized",
            )
        return RiskAssessment(
            risk=evaluation.risk,
            decision=evaluation.decision,
            allowed=evaluation.decision is PolicyDecision.ALLOW,
            approval_required=evaluation.decision is PolicyDecision.REQUIRE_APPROVAL,
            reason=evaluation.reason,
        )

    def _legacy_assess(
        self,
        task_id: str,
        call: ToolCall,
        tool: Tool,
        context: ToolContext,
    ) -> RiskAssessment:
        risk = {
            PermissionLevel.READ: RiskLevel.LOW,
            PermissionLevel.WRITE: RiskLevel.MEDIUM,
            PermissionLevel.EXECUTE: RiskLevel.HIGH,
        }[tool.permission]
        command = call.arguments.get("command")
        if (
            isinstance(command, list)
            and self._is_dangerous_command(command)
            and not (
                tool.name == "run_command"
                and context.command_execution_policy == "sandboxed_argv_v1"
            )
        ):
            return RiskAssessment(
                risk=RiskLevel.CRITICAL,
                allowed=False,
                decision=PolicyDecision.DENY,
                reason="dangerous or network-capable command syntax is denied",
            )
        for name, value in call.arguments.items():
            if name.casefold().endswith("path") and isinstance(value, str):
                try:
                    context.resolve_path(value, must_exist=False)
                except (OSError, PathDeniedError):
                    return RiskAssessment(
                        risk=RiskLevel.CRITICAL,
                        allowed=False,
                        decision=PolicyDecision.DENY,
                        reason="path escapes repository",
                    )
        approval_required = (
            self.approval_threshold is not None
            and RISK_ORDER[risk] >= RISK_ORDER[self.approval_threshold]
        )
        if not approval_required:
            return RiskAssessment(
                risk=risk,
                allowed=True,
                decision=PolicyDecision.ALLOW,
                reason=f"{tool.permission} action is within the authorized scope",
            )
        return RiskAssessment(
            risk=risk,
            allowed=False,
            approval_required=True,
            decision=PolicyDecision.REQUIRE_APPROVAL,
            reason=f"{risk} action requires operator approval",
        )

    @staticmethod
    def _is_dangerous_command(command: list[object]) -> bool:
        values = [str(item).casefold() for item in command]
        if not values:
            return True
        executable = values[0].replace("\\", "/").rsplit("/", 1)[-1]
        if executable.removesuffix(".exe") in {
            "bash",
            "cmd",
            "curl",
            "nc",
            "netcat",
            "powershell",
            "pwsh",
            "sh",
            "ssh",
            "wget",
        }:
            return True
        return any(
            marker in value for value in values for marker in ("&&", "||", ";", "|", "$(", "`")
        )


class ToolPreparation(BaseModel):
    """Side-effect-free validation result captured with an Effect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str
    action_kind: str
    normalized_arguments: dict[str, object] = Field(default_factory=dict)
    policy_result: RiskAssessment
    policy_evaluation: PolicyEvaluation | None = None
    action_descriptor: ActionDescriptor | None = None
    error: str | None = None
    failure: ToolFailureV1 | None = Field(default=None, exclude_if=lambda value: value is None)


class ToolGateway:
    def __init__(
        self,
        context: ToolContext,
        tools: list[Tool],
        event_logger: EventLogger | None = None,
        policy: ToolPolicy | None = None,
        ownership_assertion: Callable[[PermissionLevel], None] | None = None,
    ) -> None:
        self.context = context
        self._tools = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError("tool names must be unique")
        self.event_logger = event_logger
        self.policy = policy or ToolPolicy()
        self.policy.capabilities = dict(context.capabilities)
        self.policy.tool_recovery_policy = context.tool_recovery_policy
        self.ownership_assertion = ownership_assertion
        self.history: list[ToolResult] = []
        self.claim_validator: Callable[[str, ToolCall], bool] | None = None
        self._executed_claims: set[tuple[str, str]] = set()
        self._consumed_approval_calls: set[tuple[str, str]] = set()

    def is_builtin_file_read(self, name: str) -> bool:
        from patchloop.tools.readonly import ListFilesTool, ReadFileTool, SearchTextTool

        tool_type = {
            "list_files": ListFilesTool,
            "read_file": ReadFileTool,
            "search_text": SearchTextTool,
        }.get(name)
        return tool_type is not None and type(self._tools.get(name)) is tool_type

    def specifications(self) -> list[ToolSpec]:
        self.policy.contract_version = self.context.tool_contract_version
        self.policy.todo_policy = self.context.todo_policy
        self.policy.capabilities = dict(self.context.capabilities)
        self.policy.tool_recovery_policy = self.context.tool_recovery_policy
        return [
            tool.specification(self.context.tool_contract_version, context=self.context)
            for tool in self._tools.values()
            if tool.name != "restore_file" or self.context.edit_recovery_policy == "last_edit_v1"
        ]

    def normalize_observed_arguments(self, call: ToolCall) -> dict[str, object] | None:
        """Normalize a recorded call without policy assessment or tool execution."""
        tool = self._tools.get(call.name)
        if tool is None:
            return None
        arguments = (
            tool.input_model_for_context(self.context)
            .model_validate(call.arguments)
            .model_dump(mode="json")
        )
        if "path" in arguments:
            arguments["path"] = (
                self.context.resolve_path(arguments["path"], must_exist=False)
                .relative_to(self.context.repository)
                .as_posix()
            )
        return arguments

    def _legacy_arguments(
        self, tool: Tool, call: ToolCall
    ) -> tuple[BaseModel | None, str | None, ToolFailureV1 | None]:
        if tool.argument_retry_hint:
            parsed, failure = validate_arguments(
                tool.input_model_for_context(self.context),
                call.arguments,
                call.arguments_error,
                next_action=tool.argument_retry_hint,
            )
            return parsed, failure.message if failure else None, failure
        if call.arguments_error is not None:
            return None, call.arguments_error, None
        try:
            assert_executable_tool_arguments(call.arguments)
            parsed = tool.input_model_for_context(self.context).model_validate(call.arguments)
            return parsed, None, None
        except (UnresolvedToolArgument, ValidationError) as exc:
            return None, str(exc), None

    def prepare_call(self, task_id: str, call: ToolCall) -> ToolPreparation:
        """Validate and normalize a call without invoking a tool or approval callback."""

        self.policy.contract_version = self.context.tool_contract_version
        self.policy.todo_policy = self.context.todo_policy
        self.policy.capabilities = dict(self.context.capabilities)
        self.policy.tool_recovery_policy = self.context.tool_recovery_policy
        if self.context.structured_failures:
            return self._prepare_recovery(task_id, call)

        tool = self._tools.get(call.name)
        self._set_edit_diagnostic_access(task_id, tool, call.arguments)
        if tool is None:
            return ToolPreparation(
                tool_name=call.name,
                action_kind="unknown",
                normalized_arguments=call.arguments,
                policy_result=RiskAssessment(
                    risk=RiskLevel.CRITICAL,
                    allowed=False,
                    decision=PolicyDecision.DENY,
                    reason=f"unknown tool: {call.name}",
                ),
                error=f"unknown tool: {call.name}",
            )
        assessment = self.policy.assess_for_preparation(task_id, call, tool, self.context)
        evaluation = None
        with suppress(ValueError, OSError):
            evaluation = self.policy.evaluate(task_id, call, tool, self.context)
        error: str | None = None
        failure: ToolFailureV1 | None = None
        normalized: dict[str, object] = dict(call.arguments)
        if not self.policy.allows(tool):
            error = f"permission denied for {tool.permission} tool: {call.name}"
            assessment = assessment.model_copy(
                update={
                    "allowed": False,
                    "reason": error,
                    "approval_required": False,
                    "decision": PolicyDecision.DENY,
                }
            )
        else:
            parsed, error, failure = self._legacy_arguments(tool, call)
            if parsed is not None:
                normalized = parsed.model_dump(mode="json")
        if (
            error is None
            and self.policy.require_plan_for_mutations
            and tool.permission in {PermissionLevel.WRITE, PermissionLevel.EXECUTE}
            and self.context.plan is None
            and self.policy.plan_required(tool, call, self.context)
        ):
            error = f"an execution plan is required before using {call.name}"
        if (
            error is None
            and self.policy.require_plan_for_mutations
            and tool.permission in {PermissionLevel.WRITE, PermissionLevel.EXECUTE}
            and self.context.legacy_limits_enforced
            and self.context.requires_replan
        ):
            error = f"update_plan is required after the previous failure before {call.name}"
        if error is not None:
            assessment = assessment.model_copy(
                update={
                    "allowed": False,
                    "approval_required": False,
                    "decision": PolicyDecision.DENY,
                    "reason": error,
                }
            )
        return ToolPreparation(
            tool_name=call.name,
            action_kind=tool.permission.value,
            normalized_arguments=normalized,
            policy_result=assessment,
            policy_evaluation=evaluation,
            action_descriptor=None if evaluation is None else evaluation.descriptor,
            error=error,
            failure=failure,
        )

    def _set_edit_diagnostic_access(
        self, task_id: str, tool: Tool | None, arguments: dict[str, object]
    ) -> None:
        from patchloop.tools.readonly import ReadFileTool

        self.context.diagnostic_read_allowed = False
        path = arguments.get("path")
        if (
            tool is None
            or tool.permission is not PermissionLevel.WRITE
            or not isinstance(path, str)
            or PermissionLevel.READ not in self.policy.allowed_permissions
        ):
            return
        read_call = ToolCall(name="read_file", arguments={"path": path})
        with suppress(OSError, ValueError):
            decision = self.policy.evaluate(
                task_id, read_call, ReadFileTool(), self.context, include_state=False
            )
            self.context.diagnostic_read_allowed = decision.decision is PolicyDecision.ALLOW

    def _prepare_recovery(self, task_id: str, call: ToolCall) -> ToolPreparation:
        self.context.diagnostic_read_allowed = False
        tool = self._tools.get(call.name)
        risk = (
            RiskLevel.CRITICAL
            if tool is None
            else {
                PermissionLevel.READ: RiskLevel.LOW,
                PermissionLevel.WRITE: RiskLevel.MEDIUM,
                PermissionLevel.EXECUTE: RiskLevel.HIGH,
            }[tool.permission]
        )

        def rejected(
            failure: ToolFailureV1, normalized: dict[str, object] | None = None
        ) -> ToolPreparation:
            return ToolPreparation(
                tool_name=call.name,
                action_kind="unknown" if tool is None else tool.permission.value,
                normalized_arguments=call.arguments if normalized is None else normalized,
                policy_result=RiskAssessment(
                    risk=risk,
                    allowed=False,
                    approval_required=False,
                    decision=PolicyDecision.DENY,
                    reason=failure.message,
                ),
                error=failure.message,
                failure=failure,
            )

        if tool is None:
            return rejected(argument_failure("unknown_tool", f"unknown tool: {call.name}"))
        if not self.policy.allows(tool):
            return rejected(
                policy_failure(
                    "permission_denied",
                    f"permission denied for {tool.permission} tool: {call.name}",
                )
            )
        parsed, failure = validate_arguments(
            tool.input_model_for_context(self.context),
            call.arguments,
            call.arguments_error,
            next_action=tool.argument_retry_hint,
        )
        if failure is not None or parsed is None:
            return rejected(failure or argument_failure("invalid_arguments", "invalid arguments"))
        normalized = parsed.model_dump(mode="json")
        try:
            boundary = self.policy.evaluate(
                task_id, call, tool, self.context, parsed=parsed, include_state=False
            )
        except ToolContractError as exc:
            return rejected(exc.failure, normalized)
        except PolicyNormalizationError as exc:
            return rejected(policy_failure(exc.reason_code, str(exc)), normalized)
        except PathDeniedError as exc:
            return rejected(policy_failure("path_outside_workspace", str(exc)), normalized)
        except (OSError, ValueError) as exc:
            return rejected(policy_failure("protected_resource", str(exc)), normalized)
        if boundary.decision is PolicyDecision.DENY:
            reason = boundary.reason
            code = (
                "plan_required"
                if "execution plan is required" in reason
                else "replan_required"
                if "required after the previous failure" in reason
                else "path_outside_workspace"
                if reason.startswith("path escapes")
                else "protected_resource"
            )
            return rejected(
                policy_failure(code, reason, resource_key=boundary.descriptor.resources[0].value),
                normalized,
            )
        self._set_edit_diagnostic_access(task_id, tool, normalized)
        try:
            evaluation = self.policy.evaluate(task_id, call, tool, self.context, parsed=parsed)
        except ToolContractError as exc:
            return rejected(exc.failure, normalized)
        except (OSError, ValueError) as exc:
            return rejected(
                backend_failure(
                    "execution_error",
                    str(exc),
                    invoked=False,
                    exception_type=type(exc).__name__,
                    resource_key=boundary.descriptor.resources[0].value,
                ),
                normalized,
            )
        assessment = RiskAssessment(
            risk=evaluation.risk,
            decision=evaluation.decision,
            allowed=evaluation.decision is PolicyDecision.ALLOW,
            approval_required=evaluation.decision is PolicyDecision.REQUIRE_APPROVAL,
            reason=evaluation.reason,
        )
        return ToolPreparation(
            tool_name=call.name,
            action_kind=tool.permission.value,
            normalized_arguments=normalized,
            policy_result=assessment,
            policy_evaluation=evaluation,
            action_descriptor=evaluation.descriptor,
        )

    def execute(self, task_id: str, call: ToolCall) -> ToolResult:
        return run_serial(self.execute_staged(task_id, call))

    def execute_staged(self, task_id: str, call: ToolCall) -> Continuation[ToolResult]:
        self.policy.contract_version = self.context.tool_contract_version
        self.policy.todo_policy = self.context.todo_policy
        self.policy.capabilities = dict(self.context.capabilities)
        self.policy.tool_recovery_policy = self.context.tool_recovery_policy
        if self.context.structured_failures:
            return (yield from self._execute_recovery(task_id, call))
        started = perf_counter()
        self.context.post_edit_diagnostic = None
        self.context.diagnostics = {}
        tool = self._tools.get(call.name)
        if tool is None:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.UNKNOWN_TOOL,
                output=f"unknown tool: {call.name}",
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        if not self.policy.allows(tool):
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PERMISSION_DENIED,
                output=f"permission denied for {tool.permission} tool: {call.name}",
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        _, error, failure = self._legacy_arguments(tool, call)
        if error is not None:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.INVALID_ARGUMENTS,
                output=_failure_output(tool, failure) if failure else error,
                failure=failure,
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        if (
            self.policy.require_plan_for_mutations
            and tool.permission in {PermissionLevel.WRITE, PermissionLevel.EXECUTE}
            and self.context.plan is None
            and self.policy.plan_required(tool, call, self.context)
        ):
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PERMISSION_DENIED,
                output=f"an execution plan is required before using {call.name}",
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        if (
            self.policy.require_plan_for_mutations
            and tool.permission in {PermissionLevel.WRITE, PermissionLevel.EXECUTE}
            and self.context.legacy_limits_enforced
            and self.context.requires_replan
        ):
            plan_tool = (
                "update_todo_status or rewrite_todo_list"
                if self.context.layered_context
                else "update_plan"
            )
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PERMISSION_DENIED,
                output=f"{plan_tool} is required after the previous failure before {call.name}",
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        assessment = self.policy.assess(task_id, call, tool, self.context)
        approval_consumed = (task_id, call.id) in self._consumed_approval_calls
        self._emit_security(
            task_id,
            call,
            assessment,
            approval_consumed=approval_consumed,
        )
        if assessment.decision is not PolicyDecision.ALLOW and not (
            approval_consumed and assessment.decision is PolicyDecision.REQUIRE_APPROVAL
        ):
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=(
                    ErrorKind.PATH_DENIED
                    if assessment.reason.startswith("path escapes")
                    else ErrorKind.PERMISSION_DENIED
                ),
                output=assessment.reason,
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        if self.ownership_assertion is not None:
            self.ownership_assertion(tool.permission)
        try:
            arguments = tool.input_model_for_context(self.context).model_validate(call.arguments)
            self.context.call_id = call.id
            try:
                output = yield from self._dispatch(tool, arguments, call.id)
            finally:
                self.context.call_id = None
            output_error = tool.classify_output(output)
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=output_error is None,
                output=output,
                error_kind=output_error,
            )
        except ReadCancelled:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PERMISSION_DENIED,
                output='{"effect_status":"cancelled","backend_invoked":true}',
            )
        except ToolContractError as exc:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ERROR_KINDS[exc.failure.code],
                failure=exc.failure,
                output=json.dumps(exc.failure.model_dump(mode="json"), ensure_ascii=False),
            )
        except ValidationError as exc:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.INVALID_ARGUMENTS,
                output=str(exc),
            )
        except PathDeniedError as exc:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PATH_DENIED,
                output=str(exc),
            )
        except ToolTimeoutError as exc:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.TIMEOUT,
                output=str(exc),
            )
        except (OSError, ValueError) as exc:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.EXECUTION_ERROR,
                output=str(exc),
            )
        if (
            not result.success
            and tool.permission
            in {
                PermissionLevel.WRITE,
                PermissionLevel.EXECUTE,
            }
            and self.policy.failure_requires_replan(result, self.context)
        ):
            self.context.requires_replan = True
        return (yield from self._finish_staged(task_id, call, result, started))

    def _execute_recovery(self, task_id: str, call: ToolCall) -> Continuation[ToolResult]:
        started = perf_counter()
        self.context.post_edit_diagnostic = None
        self.context.diagnostics = {}
        prepared = self._prepare_recovery(task_id, call)
        tool = self._tools.get(call.name)
        if prepared.failure is not None:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ERROR_KINDS[prepared.failure.code],
                output=_failure_output(tool, prepared.failure),
                failure=prepared.failure,
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        assessment = prepared.policy_result
        resource_key = (
            prepared.action_descriptor.resources[0].value
            if prepared.action_descriptor is not None
            else "unknown_resource"
        )
        approval_consumed = (task_id, call.id) in self._consumed_approval_calls
        self._emit_security(task_id, call, assessment, approval_consumed=approval_consumed)
        if assessment.decision is not PolicyDecision.ALLOW and not (
            approval_consumed and assessment.decision is PolicyDecision.REQUIRE_APPROVAL
        ):
            failure = policy_failure(
                "permission_denied", assessment.reason, resource_key=resource_key
            )
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PERMISSION_DENIED,
                output=failure.message,
                failure=failure,
            )
            return (yield from self._finish_staged(task_id, call, result, started))
        assert tool is not None
        if self.ownership_assertion is not None:
            self.ownership_assertion(tool.permission)
        try:
            arguments = tool.input_model_for_context(self.context).model_validate(
                prepared.normalized_arguments
            )
            self.context.call_id = call.id
            try:
                output = yield from self._dispatch(tool, arguments, call.id)
            finally:
                self.context.call_id = None
            output_error = tool.classify_output(output)
            output_failure = (
                None
                if output_error is None
                else backend_failure(
                    output_error.value if output_error.value in ERROR_KINDS else "execution_error",
                    output,
                    invoked=True,
                    resource_key=resource_key,
                )
            )
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=output_error is None,
                output=output,
                error_kind=output_error,
                failure=output_failure,
                resource_version=(
                    str(self.context.diagnostics["resource_version"])
                    if output_error is None and "resource_version" in self.context.diagnostics
                    else None
                ),
            )
        except ReadCancelled:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PERMISSION_DENIED,
                output='{"effect_status":"cancelled","backend_invoked":true}',
            )
        except ToolContractError as exc:
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ERROR_KINDS[exc.failure.code],
                output=_failure_output(tool, exc.failure),
                failure=exc.failure,
            )
        except PathDeniedError as exc:
            failure = policy_failure("path_outside_workspace", str(exc))
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.PATH_DENIED,
                output=str(exc),
                failure=failure,
            )
        except ToolTimeoutError as exc:
            failure = backend_failure(
                "timeout",
                str(exc),
                invoked=True,
                exception_type=type(exc).__name__,
                resource_key=resource_key,
            )
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.TIMEOUT,
                output=str(exc),
                failure=failure,
            )
            result._captured_stack = traceback.format_exc()
        except FileNotFoundError:
            path = call.arguments.get("path")
            safe_path = path if isinstance(path, str) else "unknown_resource"
            failure = file_failure(
                "file_not_found",
                f"file not found: {safe_path}",
                safe_path,
                invoked=True,
                resource_key=resource_key,
            )
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.EXECUTION_ERROR,
                output=failure.message,
                failure=failure,
            )
            result._captured_stack = traceback.format_exc()
        except (OSError, ValueError) as exc:
            failure = backend_failure(
                "execution_error",
                str(exc),
                invoked=True,
                exception_type=type(exc).__name__,
                resource_key=resource_key,
            )
            result = ToolResult(
                call_id=call.id,
                tool_name=call.name,
                success=False,
                error_kind=ErrorKind.EXECUTION_ERROR,
                output=str(exc),
                failure=failure,
            )
            result._captured_stack = traceback.format_exc()
        if (
            not result.success
            and tool.permission
            in {
                PermissionLevel.WRITE,
                PermissionLevel.EXECUTE,
            }
            and self.policy.failure_requires_replan(result, self.context)
        ):
            self.context.requires_replan = True
        return (yield from self._finish_staged(task_id, call, result, started))

    def execute_claimed(
        self,
        task_id: str,
        call: ToolCall,
        *,
        approval_consumed: bool,
    ) -> ToolResult:
        return run_serial(
            self.execute_claimed_staged(task_id, call, approval_consumed=approval_consumed)
        )

    def execute_claimed_staged(
        self,
        task_id: str,
        call: ToolCall,
        *,
        approval_consumed: bool,
        staged: bool = False,
    ) -> Continuation[ToolResult]:
        """Execute a store-claimed Effect, honoring only its consumed exact approval."""

        key = (task_id, call.id)
        if (
            approval_consumed
            and key not in self._executed_claims
            and self.claim_validator is not None
            and self.claim_validator(task_id, call)
        ):
            self._consumed_approval_calls.add(key)
            self._executed_claims.add(key)
        previous_effect_id = self.context.effect_id
        self.context.effect_id = previous_effect_id or call.id
        try:
            if staged:
                return (yield from self.execute_staged(task_id, call))
            return self.execute(task_id, call)
        finally:
            self.context.effect_id = previous_effect_id
            self._consumed_approval_calls.discard(key)

    def parallel_safe(self, call: ToolCall) -> bool:
        from patchloop.tools.readonly import ListFilesTool, ReadFileTool, SearchTextTool

        tool = self._tools.get(call.name)
        return (
            tool is not None
            and type(tool) in {ListFilesTool, ReadFileTool, SearchTextTool}
            and tool.scheduling == "read_parallel"
        )

    def _dispatch(self, tool: Tool, arguments: BaseModel, call_id: str) -> Continuation[str]:
        if not self.parallel_safe(ToolCall(id=call_id, name=tool.name)):
            return self.context._run_policy_checked(tool, arguments)
        snapshot = ReadSnapshot(
            tool=tool,
            arguments=arguments.model_copy(deep=True),
            repository=self.context.repository,
            call_id=call_id,
            contract=self.context.tool_contract_version,
            output_policy=self.context.tool_output_policy,
            exploration=self.context.exploration_policy,
            code_understanding_profile=self.context.code_understanding_profile,
            python_code_intelligence=self.context.python_code_intelligence,
            redactor=deepcopy(
                self.context.state_store.redactor if self.context.state_store else SecretRedactor()
            ),
            cancellation=CancellationEvent(),
        )
        outcome = yield snapshot
        assert outcome is not None
        self.context.diagnostics = outcome.diagnostics
        self.context.raw_history_capture = outcome.history_capture
        for path in reversed(outcome.recent_paths):
            self.context.remember_access(self.context.repository / path)
        if outcome.error is not None:
            raise outcome.error
        return outcome.output

    def _finish_staged(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        started: float,
    ) -> Continuation[ToolResult]:
        # Save local fields while this continuation waits behind earlier calls.
        diagnostics = self.context.diagnostics
        capture = self.context.raw_history_capture
        diagnostic = self.context.post_edit_diagnostic
        yield FinishReady()
        self.context.diagnostics = diagnostics
        self.context.raw_history_capture = capture
        self.context.post_edit_diagnostic = diagnostic
        return self._finish(task_id, call, result, started)

    def reject_prepared(
        self,
        task_id: str,
        call: ToolCall,
        reason: str,
        *,
        error_kind: ErrorKind | None = None,
        failure: ToolFailureV1 | None = None,
    ) -> ToolResult:
        """Record a preparation-time rejection without invoking the tool backend."""

        started = perf_counter()
        self.context.post_edit_diagnostic = None
        self.context.diagnostics = {}
        preparation = None if failure is not None else self.prepare_call(task_id, call)
        if failure is None and preparation is not None:
            failure = preparation.failure
        kind = error_kind
        if kind is None and failure is not None:
            kind = ERROR_KINDS[failure.code]
        if kind is None:
            assert preparation is not None
            if call.name not in self._tools:
                kind = ErrorKind.UNKNOWN_TOOL
            elif preparation.policy_result.reason.startswith("path escapes"):
                kind = ErrorKind.PATH_DENIED
            elif (
                not self.policy.allows(self._tools[call.name])
                or preparation.policy_result.decision is PolicyDecision.DENY
            ):
                kind = ErrorKind.PERMISSION_DENIED
            elif call.arguments_error is not None:
                kind = ErrorKind.INVALID_ARGUMENTS
            else:
                kind = ErrorKind.EXECUTION_ERROR
        if preparation is not None:
            self._emit_security(task_id, call, preparation.policy_result)
        result = self._unexecuted_result(
            call,
            reason,
            effect_status="denied",
            next_action=(
                failure.details.next_action
                if failure and failure.details.kind == "argument" and failure.details.next_action
                else "choose_alternative"
            ),
            error_kind=kind,
            failure=failure,
        )
        action_kind = (
            preparation.action_kind
            if preparation is not None
            else self._tools[call.name].permission.value
            if call.name in self._tools
            else "unknown"
        )
        if action_kind in {
            PermissionLevel.WRITE.value,
            PermissionLevel.EXECUTE.value,
        } and self.policy.failure_requires_replan(result, self.context):
            self.context.requires_replan = True
        return self._finish(task_id, call, result, started)

    def observe_unexecuted(
        self,
        task_id: str,
        call: ToolCall,
        reason: str,
        *,
        effect_status: str,
        next_action: str,
        error_kind: ErrorKind = ErrorKind.PERMISSION_DENIED,
        failure: ToolFailureV1 | None = None,
    ) -> ToolResult:
        """Create the Provider observation for an action whose backend was not called."""

        started = perf_counter()
        self.context.post_edit_diagnostic = None
        self.context.diagnostics = {}
        result = self._unexecuted_result(
            call,
            reason,
            effect_status=effect_status,
            next_action=next_action,
            error_kind=error_kind,
            failure=failure,
        )
        tool = self._tools.get(call.name)
        if (
            tool is not None
            and tool.permission
            in {
                PermissionLevel.WRITE,
                PermissionLevel.EXECUTE,
            }
            and self.policy.failure_requires_replan(result, self.context)
        ):
            self.context.requires_replan = True
        return self._finish(task_id, call, result, started)

    @staticmethod
    def _unexecuted_result(
        call: ToolCall,
        reason: str,
        *,
        effect_status: str,
        next_action: str,
        error_kind: ErrorKind,
        failure: ToolFailureV1 | None = None,
    ) -> ToolResult:
        return ToolResult(
            call_id=call.id,
            tool_name=call.name,
            success=False,
            error_kind=error_kind,
            failure=failure,
            output=json.dumps(
                {
                    "backend_invoked": False,
                    "effect_status": effect_status,
                    "next_action": next_action,
                    "reason": reason,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
        )

    def _emit_security(
        self,
        task_id: str,
        call: ToolCall,
        assessment: RiskAssessment,
        *,
        approval_consumed: bool = False,
    ) -> None:
        if self.event_logger is not None:
            self.event_logger.emit(
                Event(
                    type="security.decision",
                    task_id=task_id,
                    data={
                        "call_id": call.id,
                        "tool_name": call.name,
                        "arguments": call.arguments,
                        "assessment": assessment.model_dump(mode="json"),
                        "approval_consumed": approval_consumed,
                    },
                )
            )

    def _finish(
        self,
        task_id: str,
        call: ToolCall,
        result: ToolResult,
        started: float,
    ) -> ToolResult:
        entries = self.context.diagnostics.pop("additional_contexts", None)
        if isinstance(entries, list):
            redactor = (
                self.context.state_store.redactor if self.context.state_store else SecretRedactor()
            )
            result.additional_contexts = [
                ToolAdditionalContext.model_validate(redactor.redact(entry)) for entry in entries
            ]
        observation = self.context.diagnostics.pop("edit_observation", None)
        if result.success and isinstance(observation, dict):
            from patchloop.domain import EditObservation

            redactor = (
                self.context.state_store.redactor if self.context.state_store else SecretRedactor()
            )
            result.edit_observation = EditObservation.model_validate(redactor.redact(observation))
        if result.success and self.context.post_edit_diagnostic is not None:
            from patchloop.domain import PostEditDiagnostics
            from patchloop.tools.syntax import diagnostic_display

            redactor = (
                self.context.state_store.redactor if self.context.state_store else SecretRedactor()
            )
            result.post_edit_diagnostics = PostEditDiagnostics.model_validate(
                redactor.redact(self.context.post_edit_diagnostic.model_dump(mode="json"))
            )
            result.output = json.dumps(
                {
                    "output": result.output,
                    "post_edit_diagnostics": diagnostic_display(result.post_edit_diagnostics),
                },
                ensure_ascii=False,
            )
        self.context.post_edit_diagnostic = None
        if "command_display" in self.context.diagnostics:
            display = self.context.diagnostics.pop("command_display")
            assert isinstance(display, dict)
            result.output = json.dumps({"message": result.output, **display}, ensure_ascii=False)
        if call.name in {"run_tests", "run_command"}:
            if (
                call.name == "run_command"
                and self.context.command_execution_policy == "sandboxed_argv_v1"
                and self.context.ledger is not None
            ):
                self.context.ledger.refresh()
            metadata = self.context.diagnostics.pop(METADATA_KEY, {})
            if not isinstance(metadata, dict):
                metadata = {}
            if "requested_command" not in metadata:
                requested = call.arguments.get("command")
                if isinstance(requested, list) and all(isinstance(arg, str) for arg in requested):
                    metadata["requested_command"] = requested
                metadata["workspace_ref"] = str(self.context.repository)
            redactor = (
                self.context.state_store.redactor if self.context.state_store else SecretRedactor()
            )
            metadata.setdefault("details", redactor.redact_text(result.output))
            result.validation = command_fact(result, redactor.redact(metadata))
            if self.context.behavior_run_feedback:
                notice = self.context.behavior_run_feedback(result)
                if notice:
                    result.additional_contexts.append(
                        ToolAdditionalContext(source="behavior_handoff", content=notice)
                    )
            try:
                payload = json.loads(result.output)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                if "output_access" in self.context.diagnostics:
                    payload["output_access"] = self.context.diagnostics.pop("output_access")
                payload["validation"] = brief(result.validation)
                result.output = json.dumps(payload, ensure_ascii=False)
            elif "output_access" in self.context.diagnostics:
                result.output = json.dumps(
                    {
                        "message": result.output,
                        "output": "",
                        "output_access": self.context.diagnostics.pop("output_access"),
                    },
                    ensure_ascii=False,
                )
        if self.context.structured_failures and result.failure is not None:
            reference = f"history:{history_id(task_id, f'tool-diagnostic:{call.id}')}"
            result.failure = result.failure.model_copy(update={"diagnostic_ref": reference})
            result._available_tools = set(self._tools)
        result.duration_ms = (perf_counter() - started) * 1_000
        self.history.append(result)
        diagnostics = self.context.diagnostics
        self.context.post_edit_diagnostic = None
        self.context.diagnostics = {}
        if self.event_logger is not None:
            self.event_logger.emit(
                Event(
                    type=(
                        "tool.prepared"
                        if self.context.prepared_mutation is not None and result.success
                        else "tool.completed"
                    ),
                    task_id=task_id,
                    data={
                        "call": call.model_dump(mode="json"),
                        "result": result.model_dump(mode="json"),
                        "diagnostics": diagnostics,
                    },
                )
            )
        return result
