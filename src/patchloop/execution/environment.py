"""Request-scoped workspace observations, separate from verification evidence."""

from __future__ import annotations

from time import monotonic

from patchloop.domain import Task
from patchloop.sandbox import GeneralCommandSandbox
from patchloop.security import SecretRedactor, UntrustedContentGuard
from patchloop.tools.gateway import ToolGateway
from patchloop.workspace.git import GitAdapter


class WorkspaceObserver:
    def __init__(self) -> None:
        self.current: dict[str, object] | None = None
        self._sampled = float("-inf")
        self._mutations = 0
        self._request: tuple[str, int, int] | None = None

    def prepare(self, task: Task, gateway: ToolGateway, step: int, input_revision: int) -> None:
        if task.execution.environment_observation != "workspace_v1" or not (
            task.execution.context_features
            and task.execution.context_features.execution_environment
        ):
            self.current = None
            return
        request = (task.id, step, input_revision)
        if request == self._request:
            return
        self._request = request
        mutations = sum(
            r.tool_name
            in {
                "create_file",
                "write_file",
                "replace_text",
                "apply_patch",
                "restore_file",
                "run_command",
                "run_tests",
            }
            for r in gateway.history
        )
        if (
            self.current is not None
            and mutations == self._mutations
            and monotonic() - self._sampled < 5
        ):
            return
        context = gateway.context
        self._sampled = monotonic()
        self._mutations = mutations
        facts = GitAdapter().observe_workspace(context.repository)
        backend = task.execution.sandbox_backend
        # The default command directory is configuration, not mount evidence.
        # Keep the host workspace reference separate from the target directory.
        cwd = str(context.repository) if backend == "local" else "unknown"
        if isinstance(context.sandbox, GeneralCommandSandbox):
            cwd = context.sandbox.effective_cwd(context.repository)
        # A successful existing sandbox preflight is evidence for the mount mapping.
        mapping = (
            "/workspace"
            if backend == "docker" and getattr(context.sandbox, "_preflight_cache", None)
            else "unknown"
        )
        facts.update(
            backend=backend,
            workspace_ref=str(context.repository),
            cwd=cwd,
            container_workspace=mapping,
            shell="unknown",
            interpreter_version="unknown",
            shell_state="per_call",
        )
        redactor = context.state_store.redactor if context.state_store else SecretRedactor()
        for key, value in facts.items():
            if isinstance(value, str):
                value = UntrustedContentGuard(redactor).inspect(value).safe_text
                facts[key] = value[:100] + ("…" if len(value) > 100 else "")
        self.current = facts
