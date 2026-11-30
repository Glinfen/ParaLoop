"""A foreground dispatcher. Runtime continues to own execution leases and checkpoints."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from patchloop import locking
from patchloop.domain import Task, TaskRuntimeCondition, TaskStatus
from patchloop.execution.approvals import ApprovalPending
from patchloop.execution.models import ApprovalStatus, ExecutionStatus
from patchloop.persistence_contracts import LeaseConflict, StaleVersion
from patchloop.project.delivery import ProjectIntegrator
from patchloop.project.integration import ArtifactFreezer
from patchloop.project.intent import startup_observation
from patchloop.project.models import (
    Dispatcher,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectStatus,
    ProjectTask,
    now,
)
from patchloop.project.service import ProjectService, ensure_session
from patchloop.providers.contracts import ProviderError
from patchloop.sandbox import SandboxError
from patchloop.session.service import SessionService
from patchloop.storage import TaskNotFoundError
from patchloop.workspace.cli import prepare_session_workspace
from patchloop.workspace.models import WorkspaceMode
from patchloop.workspace.ownership import WorkspaceConflict
from patchloop.workspace.service import WorkspaceService


class ProjectRunner:
    def __init__(
        self,
        service: ProjectService,
        runtime: Callable[[Task], SessionService],
        *,
        interval: float = 0.5,
        ttl: float = 30.0,
        max_workers: int | None = None,
    ):
        self.service = service
        self.store = service.store
        self.projects = service.projects
        self.runtime = runtime
        self.interval = interval
        self.ttl = ttl
        self.max_workers = max_workers

    def run(self, project_id: str, stop: Event | None = None) -> None:
        stop = stop if stop is not None else Event()
        lease = self.projects.acquire(
            project_id, uuid4().hex, self.ttl, max_workers=self.max_workers
        )
        done = Event()
        lost = Event()

        def heartbeat() -> None:
            while not done.wait(self.ttl / 3):
                try:
                    self.projects.renew(lease, self.ttl)
                except Exception:
                    lost.set()
                    return

        thread = Thread(target=heartbeat, name="project-lease", daemon=True)
        thread.start()
        futures: dict[str, Future[None]] = {}
        freeze: tuple[str, Future[None]] | None = None
        delivery: tuple[str, Future[None]] | None = None
        try:
            development_slots = self.projects.get(project_id).max_workers
            # One freeze and one integration can progress even when every developer is busy.
            with ThreadPoolExecutor(
                max_workers=development_slots + 2, thread_name_prefix="project-worker"
            ) as pool:
                try:
                    while not stop.is_set():
                        if lost.is_set():
                            raise ProjectConflict("lost project dispatcher lease")
                        project = self.projects.get(project_id)
                        if project.status != ProjectStatus.ACTIVE:
                            project = self.service.advance_initialization(project)
                            if project.status in {
                                ProjectStatus.ATTENTION,
                                ProjectStatus.CHECK_FAILED,
                                ProjectStatus.ENVIRONMENT_ERROR,
                            }:
                                raise ProjectConflict(
                                    project.reason or "project initialization stopped"
                                )
                        else:
                            for job_id, future in list(futures.items()):
                                if future.done():
                                    future.result()
                                    del futures[job_id]
                            if freeze and freeze[1].done():
                                freeze[1].result()
                                freeze = None
                            if delivery and delivery[1].done():
                                delivery[1].result()
                                delivery = None
                            in_flight = set(futures)
                            if freeze:
                                in_flight.add(freeze[0])
                            if delivery:
                                in_flight.add(delivery[0])
                            self._settle_cancels(lease, in_flight)
                            for job in self.projects.externally_finished(project_id):
                                if job.id not in futures:
                                    with suppress(ProjectConflict):
                                        self._record_result(
                                            lease, job, self.store.get_task(job.runtime_id)
                                        )
                            while not stop.is_set() and len(futures) < development_slots:
                                claimed = self.projects.claim(lease, set(futures))
                                if claimed is None:
                                    break
                                futures[claimed.id] = pool.submit(
                                    self._drive, lease, project, claimed
                                )
                            if freeze is None and not stop.is_set():
                                claimed = self.projects.claim_freeze(lease)
                                if claimed is not None:
                                    freeze = (
                                        claimed.id,
                                        pool.submit(self._freeze, lease, project, claimed),
                                    )
                            if delivery is None and not stop.is_set():
                                ready = self.service.deliveries.claim(lease)
                                if ready:
                                    job, attempt = ready
                                    integrator = ProjectIntegrator(
                                        self.service, lease, job, attempt
                                    )
                                    delivery = (job.id, pool.submit(integrator.run))
                        stop.wait(self.interval)
                except KeyboardInterrupt:
                    for job_id in futures:
                        job = self.projects.task(project_id, job_id)
                        try:
                            if (
                                self.store.get_session(job.session_id).active_task_id
                                == job.runtime_id
                            ):
                                SessionService(self.store).request_pause(job.session_id)
                        except (KeyError, StaleVersion, ValueError):
                            continue
                finally:
                    # Keep the dispatcher renewed while existing workers reach a safe boundary.
                    for future in futures.values():
                        future.result()
                    if freeze:
                        freeze[1].result()
                    if delivery:
                        delivery[1].result()
        finally:
            done.set()
            thread.join()
            self.projects.release(lease)

    def _freeze(self, lease: Dispatcher, project: Project, job: ProjectTask) -> None:
        freezer = ArtifactFreezer(self.service, lease, project, job)
        try:
            if job.approval_id:
                decision = self.store.get_approval(job.approval_id).status
                if decision in {ApprovalStatus.DENIED, ApprovalStatus.EXPIRED}:
                    raise WorkspaceConflict(f"artifact approval {decision.value}")
            freezer.run()
        except ApprovalPending as exc:
            self._record(
                lease, freezer.job, JobStatus.WAITING, str(exc), exc.approval.id, phase="freeze"
            )
        except (LeaseConflict, StaleVersion, ProjectConflict):
            return
        except (OSError, SandboxError) as exc:
            status = (
                JobStatus.ATTENTION
                if self.projects.cleanup_unresolved(freezer.job)
                else JobStatus.ENVIRONMENT_ERROR
            )
            self._record(lease, freezer.job, status, str(exc), phase="freeze")
        except Exception as exc:
            self._record(lease, freezer.job, JobStatus.ATTENTION, str(exc), phase="freeze")

    def _drive(self, lease: Dispatcher, project: Project, job: ProjectTask) -> None:
        try:
            if job.approval_id:
                decision = self.store.get_approval(job.approval_id).status
                if decision in {ApprovalStatus.DENIED, ApprovalStatus.EXPIRED}:
                    self.projects.transition(
                        lease, job, status=JobStatus.ATTENTION, reason=f"approval {decision.value}"
                    )
                    return
            self.projects.assert_current(lease)
            reader = WorkspaceService(self.store)
            self.service.accepted_head(project.id, reader)
            source = reader.project_source(project)
            if not job.start_sha:
                raise WorkspaceConflict("missing project task start commit")
            ensure_session(
                self.store,
                job.session_id,
                source.effective_root,
                job.start_sha,
                project.config_digest,
            )
            try:
                task = self.store.get_task(job.runtime_id)
            except TaskNotFoundError:
                prepare_session_workspace(
                    self.store,
                    job.session_id,
                    WorkspaceMode.WORKTREE,
                    job.start_sha,
                    maintenance_id=job.maintenance_id,
                )
                # A cancelled or superseded claim cannot start a new phase.
                job = self.projects.transition(lease, job, phase="development", approval_id=None)
                task = SessionService(self.store).start_task(
                    job.session_id,
                    job.spec.prompt(),
                    task_id=job.runtime_id,
                    execution=project.execution,
                    budget=project.task_budget,
                    initial_observation=startup_observation(self.service, project, job),
                )
            self.projects.assert_current(lease)
            if self.projects.task(project.id, job.id).cancel_requested:
                self.service.signal_cancel(job)
                return
            if task.runtime_condition == TaskRuntimeCondition.WAITING_FOR_APPROVAL:
                pending = next(
                    (
                        a
                        for a in self.store.list_approvals(task.id)
                        if a.status == ApprovalStatus.PENDING
                    ),
                    None,
                )
                if pending:
                    self._record(lease, job, JobStatus.WAITING, "runtime tool approval", pending.id)
                    return
            if task.status in {TaskStatus.CREATED, TaskStatus.RUNNING} and (
                task.runtime_condition
                not in {TaskRuntimeCondition.RECOVERY_REQUIRED, TaskRuntimeCondition.PAUSED}
            ):
                task = self.runtime(task).resume(job.session_id)
            self._record_result(lease, job, task)
        except ApprovalPending as exc:
            self._record(lease, job, JobStatus.WAITING, str(exc), exc.approval.id)
        except (LeaseConflict, StaleVersion, ProjectConflict):
            # A busy source, cancellation or newer generation owns the next decision.
            return
        except (OSError, ProviderError) as exc:
            self._record(lease, job, JobStatus.ENVIRONMENT_ERROR, str(exc))
        except Exception as exc:
            self._record(lease, job, JobStatus.ATTENTION, str(exc))

    def _record_result(self, lease: Dispatcher, job: ProjectTask, task: Task) -> None:
        if task.runtime_condition == TaskRuntimeCondition.RECOVERY_REQUIRED:
            self._record(
                lease,
                job,
                JobStatus.ATTENTION,
                task.error or "runtime recovery required",
                phase="runtime_control",
            )
        elif task.status == TaskStatus.COMPLETED:
            try:
                workspace = WorkspaceService(self.store)
                workspace.project_source(self.projects.get(job.project_id))
                (handle,) = self.store.list_workspaces(job.session_id)
                if (
                    handle.status != "open"
                    or handle.active_effect_id
                    or handle.effective_root != Path(task.repository)
                ):
                    raise WorkspaceConflict("finished task has no matching open worktree")
                workspace.check_managed_identity(handle)
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                self._record(lease, job, JobStatus.ATTENTION, str(exc), phase="workspace_recovery")
                return
            self.projects.transition(
                lease,
                job,
                status=JobStatus.FREEZING,
                phase="freeze",
                approval_id=None,
                reason=None,
            )
        elif task.status == TaskStatus.FAILED:
            self._record(lease, job, JobStatus.FAILED, task.error or "development failed")
        elif task.status == TaskStatus.CANCELLED:
            self.projects.cancel(job)
        elif task.runtime_condition == TaskRuntimeCondition.WAITING_FOR_APPROVAL:
            approvals = self.store.list_approvals(task.id)
            # A concurrent decision may have already approved the pending effect.
            actionable = [a for a in approvals if a.status != ApprovalStatus.CONSUMED]
            if not actionable:
                raise WorkspaceConflict("runtime waiting without an identifiable approval")
            self._record(lease, job, JobStatus.WAITING, "runtime tool approval", actionable[-1].id)
        else:
            self._record(
                lease,
                job,
                JobStatus.ATTENTION,
                task.error
                or (task.report.summary if task.report else task.runtime_condition.value),
                phase="runtime_control",
            )

    def _record(
        self,
        lease: Dispatcher,
        job: ProjectTask,
        status: JobStatus,
        reason: str,
        approval_id: str | None = None,
        *,
        phase: str | None = None,
    ) -> None:
        # Cancellation or a lease transfer can supersede this projection.
        with suppress(ProjectConflict):
            self.projects.transition(
                lease,
                job,
                status=status,
                reason=self.store.redactor.redact_text(reason),
                phase=phase or job.phase,
                approval_id=approval_id,
            )

    def _settle_cancels(self, lease: Dispatcher, in_flight: set[str]) -> None:
        for job in self.projects.cancelling(lease.project_id):
            if (
                job.integration_id
                and self.projects.get(lease.project_id).publishing_attempt == job.integration_id
            ):
                continue
            self.service.signal_cancel(job)
            if job.id in in_flight or job.repair_job_id in in_flight:
                continue
            ids = [key for keys in self.projects.execution_scope(job).values() for key in keys]
            executions = [e for task_id in ids for e in self.store.list_executions(task_id)]
            if any(
                e.status
                in {
                    ExecutionStatus.RUNNING,
                    ExecutionStatus.CLAIMED,
                    ExecutionStatus.PAUSED,
                    ExecutionStatus.WAITING_FOR_APPROVAL,
                }
                and (
                    e.lease_expires_at > now()
                    if e.lease_expires_at is not None
                    else locking.occupied(locking.session_path(self.store.path, e.session_id))
                )
                for e in executions
            ):
                continue
            if self.projects.cleanup_unresolved(job):
                if job.status != JobStatus.ATTENTION:
                    self._record(
                        lease,
                        job,
                        JobStatus.ATTENTION,
                        "cancellation cleanup requires reconciliation",
                    )
                continue
            self.projects.transition(
                lease,
                job,
                status=JobStatus.CANCELLED,
                reason="cancellation settled",
                finished_at=now(),
                approval_id=None,
            )
