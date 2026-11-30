"""Workspace lifecycle, exact approvals and verified Git commits."""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from patchloop.domain import TaskRuntimeCondition
from patchloop.events import SessionEvent
from patchloop.execution.approvals import ApprovalPending, build_approval
from patchloop.execution.models import Effect, EffectStatus
from patchloop.execution.ownership import (
    ExecutionOwnership,
    ExecutionOwnershipManager,
    bind_command_sandbox,
)
from patchloop.execution.policy import (
    ActionDescriptor,
    PolicyAction,
    PolicyEngine,
    ResourceKind,
    ResourceSelector,
    digest,
    normalize_command,
)
from patchloop.execution.policy_config import PolicyConfigurationSnapshot, load_policy_configuration
from patchloop.project.behavior_models import BehaviorSource, missing_joint
from patchloop.project.models import IntegrationAttempt, JobStatus, Project, ProjectTask
from patchloop.sandbox import CommandSandbox, LocalProcessSandbox, ManagedCommandSandbox
from patchloop.security import PolicyDecision, RiskLevel, SecretRedactor
from patchloop.workspace.git import GitAdapter, canonical_path
from patchloop.workspace.models import (
    CommitPlan,
    OwnershipKind,
    RepositoryInfo,
    VerificationInput,
    VerificationRecord,
    WorkspaceHandle,
    WorkspaceMode,
    WorkspaceStatus,
    verification_arguments,
)
from patchloop.workspace.ownership import (
    ChangeOwnershipLedger,
    VerificationChangedWorkspace,
    WorkspaceConflict,
    capture_baseline,
    file_state,
    safe_path,
    verify_workspace_identity,
)

if TYPE_CHECKING:
    from patchloop.persistence import SQLiteStore


class WorkspaceService:
    def __init__(
        self,
        store: SQLiteStore,
        *,
        git: GitAdapter | None = None,
        manager: ExecutionOwnershipManager | None = None,
        ownership: ExecutionOwnership | None = None,
        policy_version: str = "1",
        config_version: str = "1",
        sandbox: CommandSandbox | None = None,
        artifact_checks: bool = False,
    ) -> None:
        self.store = store
        self.git = git or GitAdapter()
        self.manager = manager or ExecutionOwnershipManager(store)
        self.ownership = ownership
        self.policy_version = policy_version
        self.config_version = config_version
        self.sandbox = sandbox or LocalProcessSandbox()
        self.artifact_checks = artifact_checks

    def _assert(self, root: Path, session_id: str) -> ExecutionOwnership:
        ownership = self.ownership
        if ownership is None or ownership.workspace_lease is None:
            raise WorkspaceConflict("workspace writer lease required")
        self.manager.assert_owned(ownership)
        if (
            canonical_path(Path(ownership.workspace_lease.repository_path)) != canonical_path(root)
            or ownership.execution.session_id != session_id
        ):
            raise WorkspaceConflict("workspace lease binding mismatch")
        return ownership

    def _load(self, workspace_id: str) -> WorkspaceHandle:
        handle = self.store.get_workspace(workspace_id)
        if handle.status != WorkspaceStatus.OPEN:
            raise WorkspaceConflict(handle.recovery_advice or "workspace is not open")
        self._assert(handle.effective_root, handle.session_id)
        try:
            self.store.get_baseline(handle.id)
            project = self.store.projects.for_session(handle.session_id)
            verify_workspace_identity(handle, self.git, check_source_revision=project is None)
            if project and handle.managed_worktree:
                self.check_managed_identity(handle)
            if project and handle.session_id != project.session_id:
                self.project_source(project)
        except Exception as exc:
            self._recovery(handle, str(exc))
            raise
        return handle

    def _managed_target(self, handle: WorkspaceHandle) -> Path:
        project = self.store.projects.for_session(handle.session_id)
        if project:
            state = self.store.path.parent
            name = (
                "source"
                if handle.session_id == project.session_id
                else handle.session_id.removeprefix("project-worker-")
            )
            root = state / "projects" / project.id / name
        else:
            state = handle.repository.repository_root / ".patchloop"
            root = state / "worktrees" / handle.id
        if not root.resolve().is_relative_to(state.parent.resolve()) or not root.is_relative_to(
            state
        ):
            raise WorkspaceConflict("managed worktree destination escapes source repository")
        path = root
        while path != state.parent:
            if path.is_symlink() or path.is_junction():
                raise WorkspaceConflict("managed worktree path was replaced with an alias")
            path = path.parent
        return root

    def check_managed_identity(
        self, handle: WorkspaceHandle, info: RepositoryInfo | None = None
    ) -> None:
        root = self._managed_target(handle)
        if not root.is_dir() or not (root / ".git").is_file():
            raise WorkspaceConflict("managed worktree or linked gitdir is missing")
        info = info or self.git.discover(root)
        marker = info.git_dir / "patchloop-owner"
        if (
            root != handle.effective_root
            or info.repository_root != root
            or info.identity != handle.repository.identity
            or info.git_dir != handle.worktree_git_dir
            or not info.revision.detached
            or info.revision.head != handle.base_revision
            or marker.is_symlink()
            or not marker.is_file()
            or marker.read_text(encoding="ascii") != handle.owner_nonce
        ):
            raise WorkspaceConflict("managed worktree ownership marker or revision mismatch")

    def project_source(self, project: Project) -> WorkspaceHandle:
        if not project.source_id:
            raise WorkspaceConflict("fixed project source is missing")
        handle = self.store.get_workspace(project.source_id)
        if (
            handle.session_id != project.session_id
            or handle.repository.identity != project.identity
            or handle.repository.common_dir != project.common_dir
            or handle.repository.repository_root != project.repository
            or handle.base_revision != project.initial_sha
            or not handle.managed_worktree
            or handle.status != WorkspaceStatus.OPEN
            or handle.active_effect_id
        ):
            raise WorkspaceConflict("fixed project source identity requires recovery")
        self.check_managed_identity(handle)
        if any(
            item.path.split("/")[0] != ".patchloop"
            for item in self.git.status(handle.effective_root).paths
        ):
            raise WorkspaceConflict("fixed project source has changed")
        return handle

    def policy_configuration(self, handle: WorkspaceHandle) -> PolicyConfigurationSnapshot:
        project = self.store.projects.for_session(handle.session_id)
        root = project.repository if project else handle.repository.repository_root
        config = load_policy_configuration(root, session_id=handle.session_id)
        if project and config.fingerprint != project.policy_fingerprint:
            raise WorkspaceConflict("trusted project policy changed; review configuration")
        return config

    def _recovery(
        self,
        handle: WorkspaceHandle,
        reason: str,
        *,
        cleanup_failed: bool = False,
    ) -> None:
        try:
            handle = self.store.get_workspace(handle.id)
        except KeyError:
            self.store.create_workspace(handle)
        handle.status = WorkspaceStatus.RECOVERY_REQUIRED
        if cleanup_failed:
            handle.cleanup_status = "failed"
        handle.recovery_advice = SecretRedactor().redact_text(reason)[:512]
        self.store.update_workspace(handle)
        self._event(handle, "workspace.recovery_required", {"reason": handle.recovery_advice})

    def _event(self, handle: WorkspaceHandle, event: str, data: dict[str, object]) -> None:
        self.store.append_event(
            SessionEvent(
                session_id=handle.session_id,
                task_id=None if self.ownership is None else self.ownership.execution.task_id,
                type=event,
                data={"workspace_id": handle.id, **data},
            )
        )

    def ledger(self, workspace_id: str) -> ChangeOwnershipLedger:
        handle = self._load(workspace_id)

        def assert_owned() -> None:
            self._assert(handle.effective_root, handle.session_id)

        return ChangeOwnershipLedger(
            handle,
            self.store,
            self.git,
            assert_owned,
            ignore_run_outputs=self.artifact_checks,
        )

    def state_digest(self, handle: WorkspaceHandle) -> str:
        config = self.policy_configuration(handle)
        workspace_ref = str(handle.effective_root)
        if self.ownership is not None:
            workspace_ref = self.store.get_task(self.ownership.execution.task_id).repository
        if handle.mode == WorkspaceMode.WORKTREE and handle.cleanup_status == "creating":
            # Creation reads an immutable commit. Only the repository binding and policy
            # can affect authorization; edits in the source checkout are independent.
            source = self.git.discover(handle.effective_root)
            if (
                source.identity != handle.repository.identity
                or source.git_dir != handle.repository.git_dir
                or source.repository_root != handle.repository.repository_root
            ):
                raise WorkspaceConflict(
                    "source repository identity changed during worktree creation"
                )
            return digest(
                {
                    "identity": source.identity,
                    "revision": handle.base_revision,
                    "configuration": config.fingerprint,
                    "rules": [
                        r.model_dump(mode="json")
                        for r in self.store.list_policy_rules(workspace_ref, handle.session_id)
                    ],
                }
            )
        baseline = capture_baseline(handle, self.git, ignore_run_outputs=self.artifact_checks)
        return digest(
            {
                "policy_configuration": config.fingerprint,
                "policy_rules": [
                    rule.model_dump(mode="json")
                    for rule in self.store.list_policy_rules(workspace_ref, handle.session_id)
                ],
                "head": baseline.revision.model_dump(mode="json"),
                "files": baseline.digest,
                "index": baseline.index_digest,
                "status": [
                    item.model_dump(mode="json")
                    for item in baseline.status.paths
                    if item.path.split("/")[0] != ".patchloop"
                ],
            }
        )

    def _descriptor(
        self,
        handle: WorkspaceHandle,
        action: str,
        arguments: dict[str, object],
        state: str,
    ) -> ActionDescriptor:
        selected = arguments.get("paths", [])
        selectors = selected if isinstance(selected, list) else []
        return ActionDescriptor(
            action=PolicyAction.GIT,
            tool_name="workspace." + action,
            workspace_ref=str(handle.effective_root),
            session_id=handle.session_id,
            resources=(
                ResourceSelector(kind=ResourceKind.WORKSPACE, value=handle.id),
                *(
                    ResourceSelector(kind=ResourceKind.PATH, value=path)
                    for path in selectors
                    if isinstance(path, str)
                ),
            ),
            arguments_fingerprint=digest(arguments),
            resource_state_fingerprint=digest(
                {
                    "root": str(handle.effective_root),
                    "base": handle.base_revision,
                    "state": state,
                }
            ),
            side_effect=True,
            risk=RiskLevel.HIGH,
        )

    def check_project_action(self, handle: WorkspaceHandle, action: str) -> None:
        if action in {"commit", "close"}:
            project = self.store.projects.for_session(handle.session_id)
            if project and project.session_id == handle.session_id:
                raise WorkspaceConflict("fixed project source must remain at its initial commit")
            if project and handle.session_id.startswith("project-candidate-"):
                job = self.store.projects.task_for_session(handle.session_id)
                if action == "commit" or not job or job.status != JobStatus.DELIVERED:
                    raise WorkspaceConflict(
                        "retain the candidate for project verification and publication"
                    )
            if project and action == "close":
                job = self.store.projects.task_for_session(handle.session_id)
                if job and self.store.projects.cleanup_unresolved(job):
                    raise WorkspaceConflict(
                        "retain worktree until project effects and cleanup are settled"
                    )
                if (
                    job
                    and job.integration_id
                    and handle.session_id.startswith("project-candidate-")
                ):
                    delivered = self.store.deliveries.attempt(job.integration_id)
                    if delivered.receipted_publication and delivered.publication_id:
                        pinned, veto = self.git.publication_receipts(
                            project.repository, project.id, delivered.publication_id
                        )
                        if veto or pinned != job.delivery_sha:
                            raise WorkspaceConflict(
                                "retain candidate until its publication receipt is confirmed"
                            )
                    else:
                        pinned = self.git.project_head(project.repository, project.id)
                        if pinned != project.accepted_sha:
                            raise WorkspaceConflict(
                                "retain candidate until the project head is confirmed"
                            )
                    if (
                        not pinned
                        or not handle.base_revision
                        or not self.git.is_ancestor(
                            project.repository, handle.base_revision, pinned
                        )
                    ):
                        raise WorkspaceConflict(
                            "retain candidate until its revision is reachable from a published ref"
                        )
                if not job or (job.status == JobStatus.CANCELLED and job.manifest is None):
                    return
                if (
                    not job.artifact_sha
                    or self.git.project_input_head(project.repository, project.id, job.id)
                    != job.artifact_sha
                ):
                    raise WorkspaceConflict("retain worktree until its project input ref is frozen")

    def _authorized[T](
        self,
        handle: WorkspaceHandle,
        action: str,
        arguments: dict[str, object],
        operation: Callable[[], T],
    ) -> T:
        ownership = self._assert(handle.effective_root, handle.session_id)
        self.check_project_action(handle, action)
        state = self.state_digest(handle)
        task = self.store.get_task(ownership.execution.task_id)
        descriptor = self._descriptor(handle, action, arguments, state).model_copy(
            update={"workspace_ref": task.repository}
        )
        if Path(task.repository).resolve() != handle.effective_root.resolve():
            raise WorkspaceConflict("task repository does not match workspace action")
        configuration = self.policy_configuration(handle)
        configured_rules = tuple(
            rule.model_copy(update={"workspace_ref": task.repository})
            for rule in configuration.rules_for(self.policy_version)
        )
        evaluation = PolicyEngine().evaluate(
            descriptor,
            rules=(
                *configured_rules,
                *self.store.list_policy_rules(task.repository, handle.session_id),
            ),
            grants=tuple(self.store.list_grants(handle.session_id)),
            policy_version=self.policy_version,
            config_version=self.config_version,
        )
        if evaluation.decision == PolicyDecision.DENY:
            self._event(handle, "workspace.policy_denied", {"descriptor": descriptor.digest})
            raise PermissionError(evaluation.reason)
        effect_id = digest(
            {
                "task": task.id,
                "descriptor": descriptor.digest,
                "policy": self.policy_version,
                "config": self.config_version,
            }
        )
        try:
            effect = self.store.get_effect(effect_id)
        except KeyError:
            effect = Effect(
                id=effect_id,
                task_id=task.id,
                tool_contract_version=task.execution.tool_contract_version,
                step_id="workspace:" + effect_id,
                batch_position=0,
                provider_call_id=effect_id,
                tool_name=descriptor.tool_name,
                action_kind="git",
                arguments_summary=arguments,
                arguments_fingerprint=descriptor.arguments_fingerprint,
                action_descriptor=descriptor,
                policy_evaluation=evaluation,
            )
            effect = self.store.prepare_effects(
                [effect], expected_version=task.version, lease_guard=ownership.lease_guard
            )[0]
        if effect.status in {EffectStatus.EXECUTING, EffectStatus.UNKNOWN}:
            raise WorkspaceConflict("interrupted workspace operation requires recovery")
        if effect.status == EffectStatus.SUCCEEDED:
            raise WorkspaceConflict("operation already completed; inspect workspace status")
        explicit = action in {
            "commit",
            "close",
            "open_worktree",
            "initialize_project_ref",
            "pin_project_input",
            "publish_project",
        }
        approved = (
            effect.approval_id is not None
            and self.store.get_approval(effect.approval_id).status.value == "approved"
        )
        if not approved and (explicit or evaluation.decision == PolicyDecision.REQUIRE_APPROVAL):
            request = build_approval(
                task, effect, policy_version=self.policy_version, config_version=self.config_version
            )
            _, approval, _ = self.store.request_effect_approval(
                effect.id,
                request,
                expected_version=effect.version,
                lease_guard=ownership.lease_guard,
            )
            raise ApprovalPending(approval)
        if self.state_digest(handle) != state:
            raise WorkspaceConflict("workspace changed after authorization")
        claimed = self.store.claim_effect(
            effect.id,
            expected_version=effect.version,
            lease_guard=ownership.lease_guard,
            effect_fingerprint=effect.content_fingerprint(),
            workspace_ref=task.repository,
            policy_version=self.policy_version,
            config_version=self.config_version,
            current_evaluation=evaluation,
            configured_rules=configured_rules,
        )
        current_task = self.store.get_task(task.id)
        if current_task.runtime_condition != TaskRuntimeCondition.RUNNING:
            self.store.update_task(
                current_task.model_copy(update={"runtime_condition": TaskRuntimeCondition.RUNNING}),
                expected_version=current_task.version,
                lease_guard=ownership.lease_guard,
            )
        self._assert(handle.effective_root, handle.session_id)
        try:
            tracked = self.store.get_workspace(handle.id)
        except KeyError:
            tracked = self.store.create_workspace(handle)
        tracked.active_effect_id = effect.id
        self.store.update_workspace(tracked)
        try:
            result = operation()
        except Exception:
            failed = claimed.model_copy(update={"status": EffectStatus.UNKNOWN})
            self.store.commit_effect(
                failed,
                expected_version=claimed.version,
                result_ref=None,
                observation_ref=None,
                lease_guard=ownership.lease_guard,
            )
            self._recovery(
                handle,
                "workspace operation failed; inspect effect " + effect.id,
                cleanup_failed=action == "close",
            )
            raise
        succeeded = claimed.model_copy(update={"status": EffectStatus.SUCCEEDED})
        self.store.commit_effect(
            succeeded,
            expected_version=claimed.version,
            result_ref=handle.id,
            observation_ref=None,
            lease_guard=ownership.lease_guard,
        )
        tracked = self.store.get_workspace(handle.id)
        tracked.active_effect_id = None
        self.store.update_workspace(tracked)
        self._event(handle, "workspace." + action, {"effect_id": effect.id, "state_digest": state})
        return result

    def open(
        self,
        session_id: str,
        repository: Path,
        *,
        mode: WorkspaceMode = WorkspaceMode.DIRECT,
        base_revision: str | None = None,
        legacy_direct: bool = False,
    ) -> WorkspaceHandle:
        info = self.git.discover(repository)
        session = self.store.get_session(session_id)
        project = self.store.projects.for_session(session_id)
        fixed_source = project is not None and project.session_id == session_id
        if project:
            expected = (
                project.repository if fixed_source else self.project_source(project).effective_root
            )
            if (
                mode != WorkspaceMode.WORKTREE
                or info.repository_root != expected
                or info.identity != project.identity
                or info.common_dir != project.common_dir
                or base_revision != session.workspace_base_revision
            ):
                raise WorkspaceConflict("project workspace binding mismatch")
        if canonical_path(Path(session.workspace_ref)) != info.repository_root:
            raise WorkspaceConflict("session repository mismatch")
        workspaces = self.store.list_workspaces(session_id)
        existing = next(
            (item for item in workspaces if item.status != WorkspaceStatus.CLOSED), None
        )
        if existing is not None and existing.mode != mode:
            raise WorkspaceConflict("session already has another workspace mode")
        if existing is not None and existing.cleanup_status != "creating":
            return self._load(existing.id)
        ownership = self._assert(info.repository_root, session_id)
        if existing is None:
            ref = base_revision or "HEAD"
            revision = self.git.resolve_revision(info.repository_root, ref)
            if mode == WorkspaceMode.DIRECT and revision != info.revision.head:
                raise WorkspaceConflict("direct mode must use current HEAD")
            handle = WorkspaceHandle(
                id=digest(
                    {
                        "session": session_id,
                        "repository": str(info.repository_root),
                        "mode": mode,
                        "revision": revision,
                        "generation": len(workspaces),
                    }
                ),
                session_id=session_id,
                repository=info,
                effective_root=info.repository_root,
                mode=mode,
                base_revision=revision,
                requested_base_ref=ref if mode == WorkspaceMode.WORKTREE else None,
                legacy_direct=legacy_direct,
            )
        else:
            handle = existing
            if handle.active_effect_id is not None:
                self._recovery(handle, "worktree creation was interrupted; inspect managed path")
                raise WorkspaceConflict("worktree creation requires reconciliation")
            if handle.status != WorkspaceStatus.OPEN or handle.base_revision is None:
                raise WorkspaceConflict(
                    handle.recovery_advice or "worktree creation requires recovery"
                )
            revision = handle.base_revision
            # Older pending handles store only the SHA. It remains authoritative on retry.
            if (
                base_revision is not None
                and handle.requested_base_ref is not None
                and base_revision not in {handle.requested_base_ref, revision}
                and self.git.resolve_revision(info.repository_root, base_revision) != revision
            ):
                raise WorkspaceConflict(f"worktree creation is already pinned to {revision}")
        handle.lease_owner = ownership.execution.owner_id
        handle.lease_generation = (
            ownership.workspace_lease.generation if ownership.workspace_lease else None
        )
        if mode == WorkspaceMode.WORKTREE:
            target = self._managed_target(handle)
            if target.exists() or target.is_symlink():
                raise WorkspaceConflict("managed worktree destination already exists")
            handle.cleanup_status = "creating"
            if existing is None:
                self.store.create_workspace(handle)
            self._authorized(
                handle,
                "open_worktree",
                {"revision": revision, "target": str(target)},
                lambda: self.git.create_worktree(info.repository_root, target, revision),
            )
            handle.effective_root = target.resolve()
            handle.managed_worktree = True
            handle.worktree_git_dir = self.git.discover(target).git_dir
            (handle.worktree_git_dir / "patchloop-owner").write_text(
                handle.owner_nonce, encoding="ascii"
            )
            handle.cleanup_status = "pending"
        baseline = capture_baseline(handle, self.git)
        handle.baseline_digest = baseline.digest
        if mode == WorkspaceMode.WORKTREE:
            current = self.store.get_workspace(handle.id)
            handle.version = current.version
            handle.active_effect_id = None
            handle = self.store.update_workspace(handle)
        else:
            self.store.create_workspace(handle)
        self.store.save_baseline(baseline)
        self._event(handle, "workspace.open", {"mode": mode.value})
        return handle

    def status(self, workspace_id: str) -> dict[str, object]:
        handle = self.store.get_workspace(workspace_id)
        changes = self.ledger(workspace_id).refresh()
        git_state = self.git.status(handle.effective_root)
        paths = [item for item in git_state.paths if item.path.split("/")[0] != ".patchloop"]
        return {
            "workspace": handle.model_dump(mode="json"),
            "head": self.git.revision(handle.effective_root).model_dump(mode="json"),
            "dirty_summary": {
                "staged": sum(item.index != "." for item in paths),
                "unstaged": sum(item.worktree != "." for item in paths),
                "untracked": sum(item.untracked for item in paths),
            },
            "changes": [item.model_dump(mode="json", exclude={"baseline"}) for item in changes],
            "verifications": [
                item.model_dump(mode="json") for item in self.store.list_verifications(workspace_id)
            ],
        }

    def diff(self, workspace_id: str, scope: str = "default") -> dict[str, object]:
        return self.ledger(workspace_id).diff(scope)

    def accept(self, workspace_id: str, paths: Sequence[str]) -> None:
        self.ledger(workspace_id).accept(paths)
        self._event(
            self.store.get_workspace(workspace_id), "workspace.accept", {"paths": list(paths)}
        )

    def revert(self, workspace_id: str, paths: Sequence[str]) -> dict[str, object]:
        ledger = self.ledger(workspace_id)
        return self._authorized(
            ledger.handle, "revert", {"paths": sorted(paths)}, lambda: ledger.revert(paths)
        )

    def verify(
        self,
        workspace_id: str,
        result: VerificationInput,
        *,
        behavior: BehaviorSource | None = None,
    ) -> VerificationRecord:
        handle = self._load(workspace_id)
        normalize_command(result.command)
        behavior_id = behavior.identity if behavior else None
        workdir = behavior.example.workdir if behavior else "."
        if behavior and tuple(result.command) != behavior.command:
            raise WorkspaceConflict("verification argv differs from frozen behavior")
        state = self.state_digest(handle)

        def execute() -> VerificationRecord:
            ownership = self._assert(handle.effective_root, handle.session_id)
            managed = self.sandbox if isinstance(self.sandbox, ManagedCommandSandbox) else None
            if managed is not None:

                def probe() -> str | None:
                    self.manager.assert_owned(ownership)
                    request = self.store.get_pending_control(ownership.execution.task_id)
                    return request.kind.value if request is not None else None

                bind_command_sandbox(self.store, managed, ownership, probe)
            try:
                if behavior:
                    from patchloop.project.behavior_replay import verification_view

                    with verification_view(
                        handle.effective_root, self.git, behavior, self.store.path.parent / "tmp"
                    ) as (root, _):
                        output = self.sandbox.execute(
                            result.command,
                            root,
                            timeout_seconds=300,
                            max_output_chars=4000,
                            **({"workdir": workdir} if workdir != "." else {}),
                        )
                else:
                    output = self.sandbox.execute(
                        result.command,
                        handle.effective_root,
                        timeout_seconds=300,
                        max_output_chars=4000,
                    )
            finally:
                if managed is not None:
                    managed.terminate_all("workspace_verify")
                    managed.unbind_execution()
            self._assert(handle.effective_root, handle.session_id)
            if state != self.state_digest(handle):
                raise VerificationChangedWorkspace(
                    "verification changed workspace; rerun on a stable version"
                )
            record = VerificationRecord(
                workspace_id=handle.id,
                effect_id=self.store.get_workspace(handle.id).active_effect_id,
                effective_root=handle.effective_root,
                head=handle.base_revision or "",
                digest=state,
                command=result.command,
                behavior_id=behavior_id,
                workdir=workdir,
                returncode=output.exit_code,
                sandbox_backend=output.backend,
                image_id=output.image_id,
                managed_command_id=output.managed_command_id,
                result_summary=SecretRedactor().redact_text(output.output),
                policy_version=self.policy_version,
                config_version=self.config_version,
            )
            self.store.save_verification(record)
            return record

        return self._authorized(
            handle, "verify", verification_arguments(result.command, behavior_id, workdir), execute
        )

    def initialize_project_ref(self, project: Project) -> tuple[str, ...]:
        handle = self.project_source(project)
        state = self.state_digest(handle)
        records = {
            tuple(record.command): record
            for record in self.store.list_verifications(handle.id)
            if record.digest == state
            and record.head == project.initial_sha
            and record.config_version == project.config_digest
            and record.returncode == 0
        }
        if not all(argv in records for argv in project.checks.checks):
            raise WorkspaceConflict("verified initial checks are missing for this state")
        ids = tuple(records[argv].id for argv in project.checks.checks)
        arguments: dict[str, object] = {
            "ref": project.ref,
            "revision": project.initial_sha,
            "checks": list(ids),
        }
        current = self.git.project_head(handle.effective_root, project.id)
        if current is not None:
            settled = any(
                effect.tool_name == "workspace.initialize_project_ref"
                and effect.status == EffectStatus.SUCCEEDED
                and effect.arguments_fingerprint == digest(arguments)
                for effect in self.store.list_effects(project.verification_task_id)
            )
            if current != project.initial_sha or not settled:
                raise WorkspaceConflict(
                    "existing project ref has no matching settled initialization"
                )
            return ids
        self._load(handle.id)
        ownership = self._assert(handle.effective_root, project.session_id)
        if ownership.execution.task_id != project.verification_task_id:
            raise WorkspaceConflict("unexpected project initialization task")
        self._authorized(
            handle,
            "initialize_project_ref",
            arguments,
            lambda: self.git.create_project_ref(
                handle.effective_root, project.id, project.initial_sha
            ),
        )
        return ids

    def artifact_verifications(
        self, handle: WorkspaceHandle, task_id: str, checked_base: str
    ) -> list[VerificationRecord]:
        settled = {
            e.id: e.arguments_fingerprint
            for e in self.store.list_effects(task_id)
            if e.tool_name == "workspace.verify"
            and e.status == EffectStatus.SUCCEEDED
            and e.result_ref == handle.id
        }
        config = self.store.get_session(handle.session_id).config_version
        return [
            record
            for record in self.store.list_verifications(handle.id)
            if record.effect_id
            and settled.get(record.effect_id)
            == digest(verification_arguments(record.command, record.behavior_id, record.workdir))
            and record.effective_root == handle.effective_root
            and record.head == checked_base
            and record.config_version == config
            and record.policy_version == self.policy_version
        ]

    def publish_project(
        self, handle: WorkspaceHandle, project: Project, attempt: IntegrationAttempt
    ) -> None:
        """Release exactly the candidate and verification records in the persisted intent."""
        handle = self._load(handle.id)
        self.validate_publication(handle, project, attempt)
        assert attempt.candidate_sha
        self._authorized(
            handle,
            "publish_project",
            attempt.publication(project),
            lambda: self.git.publish_project_ref(
                handle.effective_root,
                project.id,
                attempt.expected_sha,
                str(attempt.candidate_sha),
                publication_id=attempt.publication_id if attempt.receipted_publication else None,
            ),
        )

    def validate_publication(
        self, handle: WorkspaceHandle, project: Project, attempt: IntegrationAttempt
    ) -> None:
        ownership = self._assert(handle.effective_root, attempt.session_id)
        self.check_managed_identity(handle)
        revision = attempt.candidate_sha
        if (
            ownership.execution.task_id != attempt.task_id
            or handle.session_id != attempt.session_id
            or not revision
            or handle.base_revision != revision
            or attempt.phase != "publishing"
            or not attempt.publication_id
            or attempt.state_digest != self.state_digest(handle)
            or self.git.project_input_head(handle.effective_root, project.id, attempt.job_id)
            != attempt.artifact_sha
        ):
            raise WorkspaceConflict("candidate or pinned input differs from the publication intent")
        if attempt.repair_of:
            job = self.store.projects.task(project.id, attempt.job_id)
            if (
                not job.repair_job_id
                or self.git.project_input_head(handle.effective_root, project.id, job.repair_job_id)
                != attempt.repair_sha
            ):
                raise WorkspaceConflict("repair input differs from the verified candidate")
        records = {r.id: r for r in self.artifact_verifications(handle, attempt.task_id, revision)}
        verified = [records[k] for k in attempt.verification_ids if k in records]
        if (
            tuple((tuple(r.command), r.behavior_id) for r in verified)
            != tuple(
                (argv, source.identity if source else None)
                for argv, source in attempt.verification_plan
            )
            or bool(attempt.behavior_gaps)
            or bool(missing_joint(attempt.behaviors))
            or any(r.returncode or r.digest != attempt.state_digest for r in verified)
            or attempt.checks_digest != attempt.evidence_digest(verified)
        ):
            raise WorkspaceConflict("candidate has no matching settled combination checks")
        if attempt.behaviors:
            from patchloop.project.behavior import check_behavior_record

            for (_, source), record in zip(attempt.verification_plan, verified, strict=True):
                if source:
                    check_behavior_record(source, record)

    def pin_project_input(self, handle: WorkspaceHandle, job: ProjectTask, revision: str) -> None:
        manifest = job.manifest
        if not manifest or bool(manifest.paths) != bool(manifest.plan_id):
            raise WorkspaceConflict("missing artifact manifest or commit plan")
        if (
            job.cancel_requested
            or job.status != JobStatus.FREEZING
            or self.store.projects.task_for_session(handle.session_id) != job
        ):
            raise WorkspaceConflict("artifact is no longer eligible for pinning")
        task_id = job.freeze_id if manifest.paths else job.check_task_id
        session_id = job.session_id if manifest.paths else job.check_session_id
        if handle.session_id != session_id or handle.base_revision != revision:
            raise WorkspaceConflict("artifact workspace or revision mismatch")
        records = {
            r.id: r for r in self.artifact_verifications(handle, task_id, manifest.checked_base)
        }
        checks = [records[key] for key in manifest.verification_ids if key in records]
        if (
            len(checks) != len(manifest.verification_ids)
            or tuple(tuple(r.command) for r in checks) != tuple(dict.fromkeys(job.spec.checks))
            or any(r.returncode for r in checks)
            or len({r.digest for r in checks}) > 1
        ):
            raise WorkspaceConflict("task checks have no matching settled evidence")
        if manifest.plan_id:
            plan = self.store.get_commit_plan(manifest.plan_id)
            if (
                plan.workspace_id != handle.id
                or plan.commit_revision != revision
                or not manifest.matches_commit_verification(plan.verification_id)
                or (checks and plan.digest != checks[0].digest)
            ):
                raise WorkspaceConflict("commit plan does not match the frozen artifact")
        self.check_managed_identity(handle)
        arguments: dict[str, object] = {
            "ref": job.input_ref,
            "revision": revision,
            "manifest": digest(manifest.model_dump(mode="json")),
            "paths": sorted(manifest.paths),
            "plan_id": manifest.plan_id,
            "checks": list(manifest.verification_ids),
        }
        current = self.git.project_input_head(handle.effective_root, job.project_id, job.id)
        settled = any(
            effect.tool_name == "workspace.pin_project_input"
            and effect.status == EffectStatus.SUCCEEDED
            and effect.arguments_fingerprint == digest(arguments)
            and effect.result_ref == handle.id
            for effect in self.store.list_effects(task_id)
        )
        if current is not None or settled:
            if current != revision or not settled:
                raise WorkspaceConflict("project input ref disagrees with its settled pin effect")
            return
        self._load(handle.id)
        if self._assert(handle.effective_root, session_id).execution.task_id != task_id:
            raise WorkspaceConflict("unexpected artifact maintenance task")
        self._authorized(
            handle,
            "pin_project_input",
            arguments,
            lambda: self.git.create_project_input(
                handle.effective_root, job.project_id, job.id, revision
            ),
        )

    def prepare_commit(
        self, workspace_id: str, message: str, *, plan_id: str | None = None
    ) -> CommitPlan:
        plan = self._validated_plan(workspace_id, message)
        if plan_id is not None:
            plan.id = plan_id
            try:
                previous = self.store.get_commit_plan(plan_id)
            except KeyError:
                pass
            else:
                if previous != plan:
                    raise WorkspaceConflict("saved commit plan has different inputs")
                return previous
        self.store.save_commit_plan(plan)
        return plan

    def _validated_plan(self, workspace_id: str, message: str) -> CommitPlan:
        handle = self._load(workspace_id)
        if not message.strip() or SecretRedactor().redact_text(message) != message:
            raise ValueError("commit message is empty or contains credentials")
        changes = self.ledger(workspace_id).refresh()
        if any(item.ownership == OwnershipKind.MIXED for item in changes):
            raise WorkspaceConflict("mixed changes prevent commit")
        accepted = {
            item.path: item.current_digest
            for item in changes
            if item.ownership == OwnershipKind.AGENT
            and item.accepted
            and item.accepted_digest == item.current_digest
        }
        if not accepted:
            raise WorkspaceConflict("no accepted agent changes")
        state = self.state_digest(handle)
        return CommitPlan(
            workspace_id=workspace_id,
            message=message,
            head=handle.base_revision or "",
            digest=state,
            paths=list(accepted),
            verification_id=self._commit_verification(handle, state, accepted),
            policy_version=self.policy_version,
            config_version=self.config_version,
        )

    def _commit_verification(
        self, handle: WorkspaceHandle, state: str, accepted: dict[str, str | None]
    ) -> str | None:
        if self.artifact_checks and self.ownership:
            job = self.store.projects.task_for_session(handle.session_id)
            if job and self.ownership.execution.task_id == job.freeze_id and not job.spec.checks:
                # Only the freezer can seal an unchecked input, with the exact edits it owns.
                if (
                    job.cancel_requested
                    or job.status != JobStatus.FREEZING
                    or job.session_id != handle.session_id
                    or not job.manifest
                    or job.manifest.checked_base != handle.base_revision
                    or job.manifest.paths != accepted
                ):
                    raise WorkspaceConflict("accepted edits differ from the active freeze manifest")
                return None
        verifications = self.store.list_verifications(handle.id)
        verification = verifications[0] if verifications else None
        if (
            verification is None
            or verification.digest != state
            or verification.returncode != 0
            or verification.head != handle.base_revision
            or verification.effective_root != handle.effective_root
            or verification.policy_version != self.policy_version
            or verification.config_version != self.config_version
        ):
            raise WorkspaceConflict("successful verification of current version required")
        return verification.id

    def commit(self, workspace_id: str, plan_id: str) -> dict[str, object]:
        plan = self.store.get_commit_plan(plan_id)
        if plan.workspace_id != workspace_id:
            raise WorkspaceConflict("commit plan belongs to another workspace")
        if plan.commit_revision is not None:
            return {
                "commit": plan.commit_revision,
                "workspace_id": workspace_id,
                "plan_id": plan_id,
            }
        handle = self._load(workspace_id)
        fresh = self._validated_plan(workspace_id, plan.message)
        if (
            fresh.digest,
            fresh.paths,
            fresh.head,
            fresh.verification_id,
            fresh.policy_version,
            fresh.config_version,
        ) != (
            plan.digest,
            plan.paths,
            plan.head,
            plan.verification_id,
            plan.policy_version,
            plan.config_version,
        ):
            raise WorkspaceConflict("commit plan is stale")

        def execute() -> dict[str, object]:
            contents: dict[str, tuple[bytes, int] | None] = {}
            for relative in plan.paths:
                state = file_state(safe_path(handle.effective_root, relative))
                if state.kind not in {"text", "binary", "missing"}:
                    raise WorkspaceConflict("unsupported commit path")
                contents[relative] = (
                    None
                    if state.kind == "missing"
                    else (
                        base64.b64decode(state.content_base64 or ""),
                        0o100755 if (state.mode or 0) & 0o111 else 0o100644,
                    )
                )
            revision = self.git.build_commit(
                handle.effective_root, plan.head, plan.message, contents
            )
            self._assert(handle.effective_root, handle.session_id)
            if self.state_digest(handle) != plan.digest:
                raise WorkspaceConflict("workspace changed while constructing commit")
            self.git.advance_head(handle.effective_root, revision, plan.head)
            if handle.mode == WorkspaceMode.WORKTREE:
                self.git.synchronize_owned_index(handle.effective_root, revision, plan.paths)
            plan.commit_revision = revision
            self.store.save_commit_plan(plan)
            for change in self.store.list_changes(handle.id):
                if change.path in plan.paths:
                    change.accepted = False
                    change.accepted_digest = None
                    self.store.save_change(change)
            handle.base_revision = revision
            handle.version = self.store.get_workspace(handle.id).version
            self.store.update_workspace(handle)
            return {"workspace_id": workspace_id, "commit": revision, "plan_id": plan_id}

        return self._authorized(handle, "commit", plan.model_dump(mode="json"), execute)

    def close(self, workspace_id: str) -> None:
        handle = self.store.get_workspace(workspace_id)
        if handle.status == WorkspaceStatus.CLOSED:
            return
        self._load(workspace_id)

        def execute() -> None:
            if handle.managed_worktree:
                expected = self._managed_target(handle)
                if any(
                    path.is_symlink() or path.is_junction()
                    for path in (expected, expected.parent, expected.parent.parent)
                ):
                    raise WorkspaceConflict("managed worktree path was replaced with an alias")
                if (
                    canonical_path(expected) != canonical_path(handle.effective_root)
                    or self.git.discover(expected).identity != handle.repository.identity
                ):
                    raise WorkspaceConflict("managed worktree identity mismatch")
                job = self.store.projects.task_for_session(handle.session_id)
                from patchloop.workspace.native_commands import closing_native_workspace

                with closing_native_workspace(self.store.path, job.runtime_id if job else None):
                    self.git.remove_worktree(handle.repository.repository_root, expected)
                handle.cleanup_status = "complete"
            handle.status = WorkspaceStatus.CLOSED
            handle.version = self.store.get_workspace(handle.id).version
            self.store.update_workspace(handle)

        self._authorized(handle, "close", {"workspace_id": workspace_id}, execute)
