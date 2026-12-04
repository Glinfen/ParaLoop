"""Project admission, initial verification and public status projections."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from patchloop.domain import (
    TaskBudget,
    TaskExecutionConfig,
    TaskStatus,
)
from patchloop.execution.approvals import ApprovalPending
from patchloop.execution.models import ApprovalStatus
from patchloop.execution.policy import digest
from patchloop.execution.policy_config import load_policy_configuration
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import LeaseConflict, StaleVersion
from patchloop.project.behavior import result_status
from patchloop.project.behavior_models import BehaviorPolicy, missing_joint
from patchloop.project.checks import CheckFailure, check_result
from patchloop.project.models import (
    Checks,
    CoordinationMode,
    IntegrationAttempt,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectStatus,
    ProjectTask,
    check_snapshot,
)
from patchloop.project.workspaces import complete_maintenance, maintenance_workspace
from patchloop.session.models import Session
from patchloop.session.service import SessionService
from patchloop.storage import TaskNotFoundError
from patchloop.workspace.cli import prepare_session_workspace
from patchloop.workspace.git import GitAdapter
from patchloop.workspace.models import VerificationInput, VerificationRecord, WorkspaceMode
from patchloop.workspace.ownership import WorkspaceConflict
from patchloop.workspace.service import WorkspaceService


def ensure_session(
    store: SQLiteStore, session_id: str, source: Path, sha: str, config: str
) -> Session:
    try:
        session = store.get_session(session_id)
    except KeyError:
        try:
            session = SessionService(store).create(
                str(source),
                session_id=session_id,
                workspace_mode="worktree",
                base_revision=sha,
                config_version=config,
            )
        except ValueError:
            # The other initializer may have inserted the same scoped ID first.
            session = store.get_session(session_id)
    if (
        Path(session.workspace_ref) != source
        or session.workspace_mode != "worktree"
        or session.workspace_base_revision != sha
        or session.config_version != config
        or session.status != "open"
    ):
        raise WorkspaceConflict("persisted project session has a different binding")
    return session


class FailedCheck(RuntimeError):
    def __init__(self, record: VerificationRecord):
        self.verification_id = record.id
        super().__init__(
            f"initial check {record.id} exited {record.returncode}: {record.result_summary}"
        )


class ProjectService:
    def __init__(self, store: SQLiteStore):
        self.store = store
        self.projects = store.projects
        self.deliveries = store.deliveries
        self.git = GitAdapter()

    def initialize(
        self,
        root: Path,
        base: str,
        checks: Checks,
        execution: TaskExecutionConfig,
        env_file: Path | None = None,
        *,
        coordination: CoordinationMode | None = None,
        behavior_acceptance: BehaviorPolicy | None = None,
        task_budget: TaskBudget | None = None,
    ) -> Project:
        check_snapshot(checks)
        info = self.git.discover(root)
        self.git.require_merge_tree(info.repository_root)
        existing = self.projects.for_repository(info.identity)
        if coordination is None:
            coordination = existing.coordination if existing else "intent_advisory_v1"
        if behavior_acceptance is None:
            behavior_acceptance = existing.behavior_acceptance if existing else "off"
        if task_budget is None and existing is not None:
            task_budget = existing.task_budget
        sha = (
            existing.initial_sha
            if existing and existing.base_selector == base
            else self.git.resolve_revision(info.repository_root, base)
        )
        policy = load_policy_configuration(info.repository_root)
        config = digest(
            {
                "root": str(info.repository_root),
                "sha": sha,
                "checks": checks.model_dump(mode="json"),
                "execution": execution.model_dump(mode="json"),
                **({"task_budget": task_budget.model_dump(mode="json")} if task_budget else {}),
                "policy": policy.fingerprint,
                "env_file": str(env_file) if env_file else None,
                **({"coordination": coordination} if coordination != "off" else {}),
                **(
                    {"behavior_acceptance": behavior_acceptance}
                    if behavior_acceptance != "off"
                    else {}
                ),
            }
        )
        project = self.projects.register(
            Project(
                identity=info.identity,
                repository=info.repository_root,
                common_dir=info.common_dir,
                base_selector=base,
                initial_sha=sha,
                checks=checks,
                execution=execution,
                task_budget=task_budget,
                coordination=coordination,
                behavior_acceptance=behavior_acceptance,
                env_file=env_file,
                policy_fingerprint=policy.fingerprint,
                config_digest=config,
            )
        )
        return self.advance_initialization(project)

    def advance_initialization(self, project: Project) -> Project:
        if project.status not in {ProjectStatus.INITIALIZING, ProjectStatus.WAITING}:
            return project
        if project.approval_id:
            status = self.store.get_approval(project.approval_id).status
            if status == ApprovalStatus.PENDING:
                return project
            if status in {ApprovalStatus.DENIED, ApprovalStatus.EXPIRED}:
                return self.projects.update_project(
                    project,
                    status=ProjectStatus.ATTENTION,
                    reason=f"initialization approval {status.value}",
                )
        try:
            if project.source_id is None:
                ensure_session(
                    self.store,
                    project.session_id,
                    project.repository,
                    project.initial_sha,
                    project.config_digest,
                )
                prepare_session_workspace(
                    self.store,
                    project.session_id,
                    WorkspaceMode.WORKTREE,
                    project.initial_sha,
                    maintenance_id=project.maintenance_id,
                )
                (handle,) = self.store.list_workspaces(project.session_id)
                project = self.projects.update_project(
                    project,
                    source_id=handle.id,
                    phase="verify",
                    status=ProjectStatus.INITIALIZING,
                    reason=None,
                    approval_id=None,
                )
            return self._verify_and_activate(project)
        except ApprovalPending as exc:
            action = self.store.get_effect(exc.approval.effect_id).tool_name
            return self.projects.update_project(
                project,
                status=ProjectStatus.WAITING,
                phase=action,
                reason="approval required",
                approval_id=exc.approval.id,
            )
        except (LeaseConflict, StaleVersion, ProjectConflict):
            # Another invocation can own this exact phase and its durable maintenance task.
            return self.projects.get(project.id)
        except FailedCheck as exc:
            return self.projects.update_project(
                project,
                status=ProjectStatus.CHECK_FAILED,
                reason=self.store.redactor.redact_text(str(exc)),
                verification_ids=(exc.verification_id,),
                approval_id=None,
            )
        except OSError as exc:
            return self.projects.update_project(
                project,
                status=ProjectStatus.ENVIRONMENT_ERROR,
                reason=self.store.redactor.redact_text(str(exc)),
            )
        except (RuntimeError, KeyError, ValueError) as exc:
            return self.projects.update_project(
                project,
                status=ProjectStatus.ATTENTION,
                reason=self.store.redactor.redact_text(str(exc)),
            )

    def _verify_and_activate(self, project: Project) -> Project:
        handle = WorkspaceService(self.store).project_source(project)
        session = self.store.get_session(project.session_id)
        try:
            task = self.store.get_task(project.verification_task_id)
        except TaskNotFoundError:
            task = SessionService(self.store).start_task(
                session.id,
                "verify fixed project base",
                task_id=project.verification_task_id,
                execution=project.execution,
            )
        if Path(task.repository) != handle.effective_root:
            raise WorkspaceConflict("initial verification task has a different execution root")
        if task.status == TaskStatus.COMPLETED:
            # Crash after settling the maintenance task but before recording the project.
            # Without a writer this can only confirm an existing, journalled private ref.
            ids = WorkspaceService(self.store).initialize_project_ref(project)
            return self._activate(project, ids)
        if task.status in {TaskStatus.CANCELLED, TaskStatus.FAILED}:
            raise WorkspaceConflict(f"initial verification task is {task.status.value}")
        with maintenance_workspace(self.store, project, task) as workspace:
            state = workspace.state_digest(handle)
            previous = {
                tuple(v.command): v
                for v in self.store.list_verifications(handle.id)
                if v.digest == state
                and v.config_version == project.config_digest
                and v.head == project.initial_sha
            }
            for argv in dict.fromkeys(project.checks.checks):
                record = previous.get(argv) or workspace.verify(
                    handle.id, VerificationInput(command=list(argv))
                )
                if record.returncode:
                    raise FailedCheck(record)
            ids = workspace.initialize_project_ref(project)
            # Settle both facts in recoverable order. If the process stops here the settled
            # effect and exact verification records identify the already-created ref.
            complete_maintenance(workspace, task)
            return self._activate(project, ids)

    def _activate(self, project: Project, ids: tuple[str, ...]) -> Project:
        return self.projects.update_project(
            project,
            status=ProjectStatus.ACTIVE,
            phase="active",
            verification_ids=ids,
            accepted_sha=project.initial_sha,
            approval_id=None,
            reason=None,
        )

    def accepted_head(self, project_id: str, workspace: WorkspaceService) -> str:
        project = self.projects.get(project_id)
        source = workspace.project_source(project)
        head = workspace.git.project_head(source.effective_root, project.id)
        if project.accepted_sha and head == project.accepted_sha:
            return project.accepted_sha
        latest = self.projects.get(project_id)
        if project.version != latest.version:
            raise ProjectConflict("project publication advanced during observation")
        if project.publishing_attempt and project.accepted_sha:
            pending = self.deliveries.attempt(project.publishing_attempt)
            if head == pending.candidate_sha and pending.expected_sha == project.accepted_sha:
                return project.accepted_sha
        raise WorkspaceConflict("private project ref differs from the accepted commit")

    def cancel(self, project_id: str, task_id: str) -> ProjectTask:
        job = self.projects.task(project_id, task_id)
        job = self.projects.cancel(
            self.projects.task(project_id, job.repair_for) if job.repair_for else job
        )
        if job.cancel_requested and job.status != JobStatus.CANCELLED:
            self.signal_cancel(job)
        return job

    def signal_cancel(self, job: ProjectTask) -> None:
        if (
            job.integration_id
            and self.projects.get(job.project_id).publishing_attempt == job.integration_id
        ):
            return
        for session_id, task_ids in self.projects.execution_scope(job).items():
            try:
                session = self.store.get_session(session_id)
            except KeyError:
                continue
            active = session.active_task_id
            if active is None or active not in task_ids:
                continue
            try:
                # The CLI and dispatcher may signal the same worker concurrently.
                SessionService(self.store).request_cancel(
                    session_id, request_id=f"project-cancel-{active}"
                )
            except StaleVersion:
                # The job's cancellation is durable. Dispatch will revisit an active worker.
                continue
            except ValueError:
                if self.store.get_session(session_id).active_task_id == active:
                    raise

    def project_status(
        self, project: Project, jobs: list[ProjectTask] | None = None
    ) -> dict[str, Any]:
        if jobs is None:
            jobs = self.projects.tasks(project.id)
        delivered = sorted(
            (
                j
                for j in jobs
                if j.delivery_sequence and j.delivery_sequence <= project.delivery_sequence
            ),
            key=lambda j: j.delivery_sequence or 0,
        )
        return {
            "project_id": project.id,
            "coordination": project.coordination,
            "behavior_acceptance": project.behavior_acceptance,
            "multilingual_code_index": project.execution.multilingual_code_index,
            "task_budget": (
                project.task_budget
                or TaskBudget.for_new_task(
                    context_budget_policy=project.execution.context_budget_policy
                )
            ).model_dump(mode="json"),
            "max_workers": project.max_workers,
            "status": project.status,
            "phase": project.phase,
            "reason": project.reason,
            "ref": project.ref,
            "initial_sha": project.initial_sha,
            "accepted_sha": project.accepted_sha,
            "delivery_sequence": project.delivery_sequence,
            "delivered_task_ids": [j.id for j in delivered],
            "publishing_attempt": project.publishing_attempt,
            "source_workspace_id": project.source_id,
            "session_id": project.session_id,
            "maintenance_task_id": project.maintenance_id,
            "verification_task_id": project.verification_task_id,
            "verification_ids": project.verification_ids,
            "approval_id": project.approval_id,
            "next_command": self._approval_command(project.approval_id),
        }

    def _approval_command(self, approval_id: str | None) -> list[str] | None:
        if (
            approval_id is None
            or self.store.get_approval(approval_id).status != ApprovalStatus.PENDING
        ):
            return None
        return [
            "patchloop",
            "approval",
            "--repo",
            str(self.store.path.parent.parent),
            "decide",
            approval_id,
            "--approve",
        ]

    def result(
        self, project_id: str, session_ids: list[str], branch: str | None = None
    ) -> dict[str, Any]:
        """Hand off one confirmed snapshot containing every requested original session."""
        project, jobs = self.projects.snapshot(project_id)
        requests = {job.session_id: job for job in jobs if not job.repair_for}
        unknown = set(session_ids) - requests.keys()
        if unknown:
            raise ValueError(f"unknown project session: {', '.join(sorted(unknown))}")
        selected = (
            [requests[key] for key in dict.fromkeys(session_ids)]
            if session_ids
            else [job for job in requests.values() if job.status != JobStatus.CANCELLED]
        )
        unfinished = [job for job in selected if job.status != JobStatus.DELIVERED]
        stopped = {
            JobStatus.ATTENTION,
            JobStatus.FAILED,
            JobStatus.ENVIRONMENT_ERROR,
            JobStatus.CANCELLED,
        }
        status = "empty"
        commit = None
        if any(job.status in stopped for job in unfinished):
            status = "needs_attention"
        elif unfinished:
            status = "in_progress"
        elif selected:
            # The queue may advance between the SQLite snapshot and the Git read. Export
            # only the exact, confirmed commit that our task selection describes.
            commit = self.accepted_head(project.id, WorkspaceService(self.store))
            if commit != project.accepted_sha:
                raise ProjectConflict("another delivery advanced the project; retry result")
            status = "delivered"
        latest = next(
            (
                j
                for j in jobs
                if j.delivery_sequence == project.delivery_sequence and j.integration_id
            ),
            None,
        )
        accepted = (
            self.deliveries.attempt(latest.integration_id)
            if latest and latest.integration_id
            else None
        )
        if accepted and accepted.candidate_sha != project.accepted_sha:
            raise ProjectConflict("accepted commit and candidate evidence disagree")
        accepted_checks = self._candidate_checks(accepted, jobs)
        result = {
            "project_id": project.id,
            "status": status,
            "commit": commit,
            "branch": branch if commit else None,
            "ref": project.ref,
            "accepted_checks": accepted_checks,
            "sessions": [
                {
                    "session_id": job.session_id,
                    "runtime_task_id": job.runtime_id,
                    "request_id": job.request_id,
                    "goal": job.spec.goal,
                    "status": job.status,
                    "reason": job.reason,
                    "artifact_sha": job.artifact_sha,
                    "input_ref": job.input_ref if job.artifact_sha else None,
                    "delivery_sha": job.delivery_sha,
                    "test_handoff": job.manifest.test_handoff.model_dump(mode="json")
                    if job.manifest and job.manifest.test_handoff
                    else None,
                    "accepted_verification": self._accepted_verification(job, accepted_checks),
                    "candidate_checks": self._candidate_checks(
                        self.deliveries.attempt(job.integration_id), jobs
                    )
                    if job.integration_id and job.status != JobStatus.DELIVERED
                    else None,
                    "next_command": self._approval_command(job.approval_id),
                }
                for job in selected
            ],
        }
        if branch is not None and commit:
            self.git.export_branch(project.repository, branch, commit)
        return result

    @staticmethod
    def _accepted_verification(job: ProjectTask, checks: dict[str, Any]) -> dict[str, Any]:
        """Report checks on the current accepted commit that apply to this session."""
        ids = []
        for group in ("single", "joint", "behavior_checks"):
            for check in checks[group]:
                if check["status"] != "passed" or not check["verification_id"]:
                    continue
                if (
                    check["owner"] == job.id
                    or check.get("with_session") == job.session_id
                    or job.id in check.get("participants", ())
                ):
                    ids.append(check["verification_id"])
        return {
            "status": "checks_passed" if ids else "unverified",
            "verification_ids": list(dict.fromkeys(ids)),
        }

    def _candidate_checks(
        self,
        attempt: IntegrationAttempt | None,
        jobs: list[ProjectTask],
        records: dict[str, VerificationRecord] | None = None,
    ) -> dict[str, Any]:
        sha = attempt.candidate_sha if attempt else None
        if attempt and records is None:
            handles = self.store.list_workspaces(attempt.session_id)
            records = (
                {r.id: r for r in self.store.list_verifications(handles[0].id)} if handles else {}
            )
        by_command = {
            (tuple(r.command), r.behavior_id): r
            for key in (attempt.verification_ids if attempt else ())
            if (r := (records or {}).get(key)) and r.head == sha
        }

        def receipt(command: tuple[str, ...]) -> dict[str, Any]:
            found = by_command.get((command, None))
            status = "not_run"
            if found:
                try:
                    check_result(found)
                    status = "passed"
                except CheckFailure:
                    status = "failed"
            return {
                "command": list(command),
                "verification_id": found.id if found else None,
                "returncode": found.returncode if found else None,
                "status": status,
            }

        sources = {s.owner: s for s in attempt.sources} if attempt else {}
        single = [
            {"owner": source.owner, **receipt(argv)}
            for source in sources.values()
            for argv in source.individual_commands
        ]
        joint = []
        cancelled = {j.session_id for j in jobs if j.status == JobStatus.CANCELLED}
        for job in jobs:
            for check in job.spec.joint_checks:
                source = sources.get(job.id)
                due = source and check in source.joint_checks
                result = (
                    receipt(check.command)
                    if due
                    else {
                        "command": list(check.command),
                        "status": "not_applicable"
                        if cancelled.intersection((job.session_id, check.with_session))
                        else "pending",
                        "verification_id": None,
                        "returncode": None,
                    }
                )
                joint.append(
                    {
                        "owner": job.id,
                        "session_id": job.session_id,
                        "with_session": check.with_session,
                        "source_sha": job.checks_source_sha,
                        **result,
                    }
                )
        states = {r["status"] for r in joint}
        behavior_checks = []
        for case in attempt.behaviors if attempt else ():
            record = by_command.get((case.command, case.identity))
            outcome, detail = (
                result_status(
                    case.observation.test_kind or "",
                    record.returncode,
                    record.result_summary,
                    case.command,
                )
                if record
                else ("not_run", "")
            )
            behavior_checks.append(
                {
                    "owner": case.owner,
                    "source_sha": case.revision,
                    "behavior_id": case.identity,
                    "example": case.example.model_dump(mode="json"),
                    "participants": case.observation.participants,
                    "local": case.observation.model_dump(mode="json"),
                    "status": outcome,
                    "detail": detail,
                    "returncode": record.returncode if record else None,
                    "failure_output": record.result_summary
                    if record and outcome != "passed"
                    else None,
                    "verification_id": record.id if record else None,
                }
            )
        status = "pending"
        if not states:
            status = "not_registered"
        elif "failed" in states:
            status = "failed"
        elif states == {"not_applicable"}:
            status = "not_applicable"
        elif states <= {"passed", "not_applicable"}:
            status = "passed"
        elif "not_run" in states and attempt and attempt.failure_kind:
            status = "unverified"
        return {
            "candidate_sha": sha,
            "attempt_id": attempt.id if attempt else None,
            "failure_kind": attempt.failure_kind if attempt else None,
            "single": single,
            "joint": joint,
            "joint_status": status,
            "behavior_checks": behavior_checks,
            "behavior_gaps": {
                owner: gap.model_dump(mode="json") for owner, gap in attempt.behavior_gaps.items()
            }
            if attempt
            else {},
            "missing_combined_entries": missing_joint(attempt.behaviors) if attempt else {},
        }

    def task_status(self, job: ProjectTask) -> dict[str, Any]:
        project = self.projects.get(job.project_id)
        legacy_ready = job.status == JobStatus.READY and job.artifact_sha is None
        try:
            runtime = self.store.get_task(job.runtime_id)
        except TaskNotFoundError:
            runtime = None
        handles = self.store.list_workspaces(job.session_id)
        command = self._approval_command(job.approval_id)
        if job.status in (JobStatus.ATTENTION, JobStatus.ENVIRONMENT_ERROR) and command is None:
            command = [
                "patchloop",
                "session",
                "--repo",
                str(self.store.path.parent.parent),
                "show",
                job.session_id,
            ]
            if runtime is None:
                handle_id = handles[0].id if handles else project.source_id
                if handle_id:
                    command = [
                        "patchloop",
                        "workspace",
                        "show",
                        handle_id,
                        "--repo",
                        str(self.store.path.parent.parent),
                    ]
        if (
            job.status == JobStatus.CANCELLED
            and handles
            and handles[0].managed_worktree
            and (job.artifact_sha or job.manifest is None)
        ):
            command = [
                "patchloop",
                "workspace",
                "close",
                handles[0].id,
                "--repo",
                str(self.store.path.parent.parent),
            ]
        history = self.deliveries.history(job.id) if job.integration_id else []
        members = self.projects.tasks(project.id) if history else []
        attempts = []
        for attempt in history:
            worktrees = self.store.list_workspaces(attempt.session_id)
            checks = (
                {r.id: r for r in self.store.list_verifications(worktrees[0].id)}
                if worktrees
                else {}
            )
            attempts.append(
                {
                    **attempt.model_dump(mode="json", exclude={"dispatcher"}),
                    "session_id": attempt.session_id,
                    "open_task_id": attempt.open_id,
                    "verification_task_id": attempt.task_id,
                    "workspace_id": worktrees[0].id if worktrees else None,
                    "candidate_checks": self._candidate_checks(attempt, members, checks),
                    "publication_intent": attempt.publication(project)
                    if attempt.publication_id
                    else None,
                    "results": [
                        checks[key].model_dump(mode="json")
                        for key in attempt.verification_ids
                        if key in checks
                    ],
                }
            )
        if job.phase == "integration" and job.status in (
            JobStatus.ATTENTION,
            JobStatus.ENVIRONMENT_ERROR,
        ):
            if attempts and attempts[-1]["workspace_id"]:
                command = [
                    "patchloop",
                    "workspace",
                    "show",
                    attempts[-1]["workspace_id"],
                    "--repo",
                    str(self.store.path.parent.parent),
                ]
            else:
                command = [
                    "patchloop",
                    "project",
                    "--repo",
                    str(self.store.path.parent.parent),
                    "status",
                    job.project_id,
                ]
        repair = (
            self.task_status(self.projects.task(job.project_id, job.repair_job_id))
            if job.repair_job_id
            else None
        )
        if repair and job.phase == "rework":
            command = repair["next_command"]
        return {
            "project_id": job.project_id,
            "project_task_id": job.id,
            "request_id": job.request_id,
            "sequence": job.sequence,
            "status": JobStatus.FREEZING if legacy_ready else job.status,
            "phase": "freeze" if legacy_ready else job.phase,
            "reason": job.reason,
            "session_id": job.session_id,
            "maintenance_task_id": job.maintenance_id,
            "runtime_task_id": job.runtime_id,
            "runtime_status": runtime.status if runtime else None,
            "runtime_condition": runtime.runtime_condition if runtime else None,
            "workspace_id": handles[0].id if handles else None,
            "effective_root": runtime.repository
            if runtime
            else (
                str(handles[0].effective_root) if handles and handles[0].managed_worktree else None
            ),
            "cleanup_status": handles[0].cleanup_status if handles else None,
            "input_digest": job.input_digest,
            "registered_joint_checks": [c.model_dump(mode="json") for c in job.spec.joint_checks],
            "start_sha": job.start_sha,
            "freeze_task_id": job.freeze_id,
            "check_session_id": job.check_session_id
            if job.manifest and not job.manifest.paths
            else None,
            "check_open_task_id": job.check_open_id
            if job.manifest and not job.manifest.paths
            else None,
            "check_task_id": job.check_task_id if job.manifest and not job.manifest.paths else None,
            "artifact_kind": ("changes" if job.manifest.paths else "already_satisfied")
            if job.artifact_sha and job.manifest
            else None,
            "artifact_manifest": job.manifest.model_dump(mode="json") if job.manifest else None,
            "input_ref": job.input_ref if job.artifact_sha else None,
            "artifact_sha": job.artifact_sha,
            "delivery_sha": job.delivery_sha,
            "ready_sequence": job.ready_sequence,
            "delivery_sequence": job.delivery_sequence,
            "integration_attempts": attempts,
            "repair": repair,
            "repair_for": job.repair_for,
            "repair_origin": job.repair_origin,
            "approval_id": job.approval_id,
            "cancel_requested": job.cancel_requested,
            "created_at": job.created_at.isoformat(),
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "updated_at": job.updated_at.isoformat(),
            "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            "next_command": command,
        }
