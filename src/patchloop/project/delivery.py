"""Integrate a frozen task with the last accepted version and publish verified evidence."""

from contextlib import suppress

from patchloop.domain import TaskStatus
from patchloop.execution.approvals import ApprovalPending
from patchloop.execution.models import ApprovalStatus
from patchloop.persistence.project_delivery import current_base
from patchloop.persistence_contracts import LeaseConflict, StaleVersion
from patchloop.project.behavior import check_behavior_record
from patchloop.project.behavior_models import missing_joint
from patchloop.project.checks import CheckFailure, bind_check_sources, check_result
from patchloop.project.models import (
    Dispatcher,
    IntegrationAttempt,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectTask,
    identifier,
)
from patchloop.project.publication import recover_publication
from patchloop.project.rework import repair_spec, same_failure
from patchloop.project.service import ProjectService, ensure_session
from patchloop.project.workspaces import (
    check_clean,
    complete_maintenance,
    maintenance_task,
    maintenance_workspace,
    settled_workspace,
)
from patchloop.sandbox import SandboxCleanupError, SandboxError
from patchloop.workspace.cli import prepare_session_workspace
from patchloop.workspace.git import GitError, MergeConflict
from patchloop.workspace.models import (
    VerificationInput,
    VerificationRecord,
    WorkspaceHandle,
    WorkspaceMode,
)
from patchloop.workspace.ownership import VerificationChangedWorkspace, WorkspaceConflict
from patchloop.workspace.service import WorkspaceService


class ProjectIntegrator:
    def __init__(
        self,
        service: ProjectService,
        lease: Dispatcher,
        job: ProjectTask,
        attempt: IntegrationAttempt,
    ):
        self.service = service
        self.store = service.store
        self.lease = lease
        self.job = job
        self.attempt = attempt
        self.reconciling = False
        self.checking_command: tuple[str, ...] | None = None
        self.checking_behavior: str | None = None

    def _save(self, **changes: object) -> None:
        attempt = self.attempt.model_copy(update=changes)
        self.job = self.service.deliveries.checkpoint(self.lease, self.job, attempt)
        self.attempt = attempt

    def _guard(self) -> Project:
        projects = self.service.projects
        projects.assert_current(self.lease)
        project = projects.get(self.job.project_id)
        current = projects.task(project.id, self.job.id)
        reserved = project.publishing_attempt == self.attempt.id
        if (
            current.integration_id != self.attempt.id
            or current.status != JobStatus.INTEGRATING
            or not current_base(project, self.attempt)
            or (current.cancel_requested and not reserved)
            or (current.version != self.job.version and not reserved)
        ):
            raise ProjectConflict("candidate needs a fresh claim")
        return project

    def run(self) -> None:
        try:
            if self.job.approval_id:
                decision = self.store.get_approval(self.job.approval_id).status
                if decision in (ApprovalStatus.DENIED, ApprovalStatus.EXPIRED):
                    raise CheckFailure(
                        "approval_" + decision.value, f"candidate approval {decision.value}"
                    )
            self._integrate()
        except ApprovalPending as exc:
            with suppress(ProjectConflict):
                self.service.deliveries.checkpoint(
                    self.lease,
                    self.job,
                    self.attempt,
                    status=JobStatus.WAITING,
                    approval_id=exc.approval.id,
                )
        except (LeaseConflict, StaleVersion, ProjectConflict):
            return
        except MergeConflict as exc:
            self._failed("merge_conflict", exc, conflicts=exc.paths)
        except CheckFailure as exc:
            self._failed(exc.kind, exc, environment=exc.kind == "missing_dependency")
        except TimeoutError as exc:
            self._failed("check_timeout", exc, environment=True)
        except FileNotFoundError as exc:
            self._failed("missing_dependency", exc, environment=True)
        except (OSError, SandboxError, SandboxCleanupError) as exc:
            self._failed("environment_error", exc, environment=True)
        except GitError as exc:
            self._failed("git_error", exc)
        except Exception as exc:
            self._failed("workspace_requires_review", exc)

    def _failed(
        self,
        kind: str,
        exc: Exception,
        *,
        conflicts: tuple[str, ...] = (),
        environment: bool = False,
    ) -> None:
        with suppress(ProjectConflict):
            project = self._guard()
            if project.publishing_attempt == self.attempt.id and not self.reconciling:
                # Git may have completed before the effect receipt was recorded.
                # Leave the reserved intent to the reconciliation path.
                return
            attempt = self.attempt.model_copy(
                update={
                    "failure_kind": kind,
                    "failed_command": self.checking_command,
                    "failed_behavior": self.checking_behavior,
                    "phase": "failed",
                    "conflicts": conflicts,
                    "reason": self.store.redactor.redact_text(str(exc)),
                }
            )
            if not self.job.repair_job_id and kind in {
                "merge_conflict",
                "check_failed",
                "joint_check_required",
            }:
                if kind == "check_failed" and not attempt.reproduction_of:
                    self.service.deliveries.after_failure(
                        self.lease, self.job, attempt, repair_spec=None
                    )
                    return
                if attempt.reproduction_of:
                    origin = self.service.deliveries.attempt(attempt.reproduction_of)
                    first, repeat = self._failed_receipt(origin), self._failed_receipt(attempt)
                    if not (first and repeat and same_failure(first, repeat)):
                        attempt = attempt.model_copy(
                            update={
                                "failure_kind": "check_not_reproduced",
                                "reason": "the clean reproduction produced a different failure",
                            }
                        )
                    else:
                        self._schedule_repair(project, attempt)
                        return
                else:
                    self._schedule_repair(project, attempt)
                    return
            self.service.deliveries.checkpoint(
                self.lease,
                self.job,
                attempt,
                status=JobStatus.ENVIRONMENT_ERROR if environment else JobStatus.ATTENTION,
            )

    def _failed_receipt(self, attempt: IntegrationAttempt) -> VerificationRecord | None:
        handles = self.store.list_workspaces(attempt.session_id)
        if len(handles) != 1 or not attempt.verification_ids:
            return None
        return next(
            (
                r
                for r in self.store.list_verifications(handles[0].id)
                if r.id == attempt.verification_ids[-1]
                and tuple(r.command) == attempt.failed_command
                and r.behavior_id == attempt.failed_behavior
            ),
            None,
        )

    def _schedule_repair(self, project: Project, attempt: IntegrationAttempt) -> None:
        try:
            source = WorkspaceService(self.store).project_source(project).effective_root
            spec = repair_spec(self.service, project, self.job, attempt, source)
        except (OSError, RuntimeError, ValueError) as exc:
            attempt = attempt.model_copy(
                update={
                    "reason": self.store.redactor.redact_text(str(exc)),
                    "failure_kind": "repair_inputs_unavailable",
                }
            )
            self.service.deliveries.checkpoint(
                self.lease, self.job, attempt, status=JobStatus.ATTENTION
            )
            return
        self.service.deliveries.after_failure(self.lease, self.job, attempt, repair_spec=spec)

    def _integrate(self) -> None:
        project = self._guard()
        self.reconciling = project.publishing_attempt == self.attempt.id
        reader = WorkspaceService(self.store)
        source = reader.project_source(project).effective_root
        git = self.service.git
        if git.project_input_head(source, project.id, self.job.id) != self.attempt.artifact_sha:
            raise CheckFailure("input_ref_changed", "pinned task ref differs from the frozen input")
        actual = git.project_head(source, project.id)
        if project.publishing_attempt == self.attempt.id:
            recover_publication(self.service, self.lease, project, self.attempt)
            return
        if actual != self.attempt.expected_sha:
            self._guard()
            raise CheckFailure(
                "project_ref_changed", "private project ref differs from the registered version"
            )
        if not self.attempt.candidate_sha:
            incoming = self.attempt.artifact_sha
            if self.attempt.repair_of and self.job.repair_job_id:
                original = self.service.deliveries.attempt(self.attempt.repair_of)
                repair = self.service.projects.task(project.id, self.job.repair_job_id)
                revision = self.attempt.repair_sha
                if (
                    not revision
                    or not repair.start_sha
                    or repair.repair_for != self.job.id
                    or git.project_input_head(source, project.id, repair.id) != revision
                ):
                    raise CheckFailure(
                        "repair_ref_changed", "repair ref differs from the frozen input"
                    )
                incoming = git.repaired_input(
                    source, original.expected_sha, incoming, repair.start_sha, revision, original.id
                )
            revision = git.merge_candidate(
                source, self.attempt.expected_sha, incoming, self.attempt.id
            )
            self._save(candidate_sha=revision)
        candidate = self.attempt.candidate_sha
        assert candidate
        if self.attempt.phase == "candidate":
            bind_check_sources(git, source, candidate, self.attempt.sources)
            self._save(phase="checking")
        ensure_session(
            self.store, self.attempt.session_id, source, candidate, project.config_digest
        )
        prepare_session_workspace(
            self.store,
            self.attempt.session_id,
            WorkspaceMode.WORKTREE,
            candidate,
            maintenance_id=self.attempt.open_id,
        )
        (handle,) = self.store.list_workspaces(self.attempt.session_id)
        task = maintenance_task(
            self.store,
            project,
            handle,
            self.attempt.task_id,
            "verify and publish combined project candidate",
        )
        if task.status == TaskStatus.COMPLETED:
            raise WorkspaceConflict("completed candidate task has no reserved publication")
        with maintenance_workspace(self.store, project, task, artifact_checks=True) as workspace:
            handle = settled_workspace(workspace, handle, task)
            check_clean(workspace, handle, candidate)
            if self.attempt.phase == "checking":
                try:
                    self._verify(workspace, handle, candidate)
                except CheckFailure as exc:
                    if exc.kind in {
                        "check_failed",
                        "check_not_reproduced",
                        "joint_check_required",
                        "behavior_handoff_incomplete",
                    }:
                        # Persist the next step first. An exit before this write can
                        # still reconstruct the failure from the settled check receipt.
                        self._failed(exc.kind, exc)
                        complete_maintenance(workspace, task)
                        return
                    raise
            self._guard()
            workspace.publish_project(handle, project, self.attempt)
            complete_maintenance(workspace, task)
        if self.attempt.receipted_publication:
            assert self.attempt.publication_id
            if git.publication_receipts(source, project.id, self.attempt.publication_id) != (
                candidate,
                None,
            ):
                raise CheckFailure(
                    "publication_unconfirmed", "Git did not confirm the approved publication"
                )
        self.service.deliveries.finish(
            self.lease, self.attempt, git.project_head(source, project.id)
        )

    def _verify(self, workspace: WorkspaceService, handle: WorkspaceHandle, candidate: str) -> None:
        state = workspace.state_digest(handle)
        receipts = {
            (tuple(r.command), r.behavior_id): r
            for r in workspace.artifact_verifications(handle, self.attempt.task_id, candidate)
            if r.digest == state
        }
        verified: list[VerificationRecord] = []
        plan = self.attempt.verification_plan
        if self.attempt.reproduction_of:
            first = self.service.deliveries.attempt(self.attempt.reproduction_of)
            plan = tuple(
                (argv, case)
                for argv, case in plan
                if argv == first.failed_command
                and (case.identity if case else None) == first.failed_behavior
            )
            if len(plan) != 1:
                raise WorkspaceConflict("reproduction has no registered failing command")
        for argv, case in plan:
            self._guard()
            self.checking_command = argv
            self.checking_behavior = case.identity if case else None
            try:
                record = receipts.get((argv, self.checking_behavior)) or workspace.verify(
                    handle.id,
                    VerificationInput(command=list(argv)),
                    **({"behavior": case} if case else {}),
                )
            except VerificationChangedWorkspace as exc:
                raise CheckFailure("source_modified", str(exc)) from exc
            verified.append(record)
            ids = tuple(r.id for r in verified)
            if self.attempt.verification_ids[: len(ids)] != ids:
                self._save(verification_ids=ids)
            if case:
                check_behavior_record(case, record)
            else:
                check_result(record)
            self.checking_command = None
            self.checking_behavior = None
        if self.attempt.reproduction_of:
            raise CheckFailure(
                "check_not_reproduced", "the failing command passed on the clean reproduction"
            )
        if self.attempt.behavior_gaps:
            raise CheckFailure(
                "behavior_handoff_incomplete",
                "Candidate retained; incomplete behavior handoff: "
                + ", ".join(
                    f"{owner} ({gap.reason})" for owner, gap in self.attempt.behavior_gaps.items()
                ),
            )
        if shared := missing_joint(self.attempt.behaviors):
            raise CheckFailure(
                "joint_check_required", "combined example required for " + ", ".join(shared)
            )
        self._save(
            phase="publishing",
            checks_digest=self.attempt.evidence_digest(verified),
            state_digest=state,
            publication_id=identifier(),
            receipted_publication=True,
        )
