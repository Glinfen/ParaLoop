"""Freeze a finished worker into a verified, independently addressable Git input."""

from pathlib import Path

from patchloop.domain import TaskStatus
from patchloop.execution.models import EffectStatus
from patchloop.execution.policy import digest
from patchloop.project.behavior import committed_test, frozen_handoff, read_test
from patchloop.project.behavior_models import test_digest
from patchloop.project.models import (
    ArtifactManifest,
    Dispatcher,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectTask,
    now,
)
from patchloop.project.service import ProjectService, ensure_session
from patchloop.project.worker_tests import collect_worker_tests
from patchloop.project.workspaces import (
    check_clean,
    complete_maintenance,
    maintenance_task,
    maintenance_workspace,
    settled_workspace,
)
from patchloop.workspace.cli import prepare_session_workspace
from patchloop.workspace.git import GitError
from patchloop.workspace.models import (
    OwnershipKind,
    VerificationInput,
    WorkspaceHandle,
    WorkspaceMode,
)
from patchloop.workspace.ownership import WorkspaceConflict, is_run_output
from patchloop.workspace.service import WorkspaceService


class ArtifactFreezer:
    def __init__(
        self, service: ProjectService, lease: Dispatcher, project: Project, job: ProjectTask
    ):
        self.service = service
        self.store = service.store
        self.projects = service.projects
        self.lease = lease
        self.project = project
        self.job = job

    def _guard(self) -> None:
        self.projects.assert_current(self.lease)
        current = self.projects.task(self.project.id, self.job.id)
        if (
            current.version != self.job.version
            or current.cancel_requested
            or current.status != JobStatus.FREEZING
        ):
            raise ProjectConflict("artifact claim changed")

    def _no_change_base(self, workspace: WorkspaceService) -> str:
        if self.job.repair_for:
            assert self.job.start_sha
            return self.job.start_sha
        return self.service.accepted_head(self.project.id, workspace)

    def _save(self, manifest: ArtifactManifest) -> None:
        self.job = self.projects.transition(
            self.lease, self.job, manifest=manifest, approval_id=None, reason=None
        )

    def run(self) -> None:
        job = self.job
        self._guard()
        worker = self.store.get_task(job.runtime_id)
        (handle,) = self.store.list_workspaces(job.session_id)
        reader = WorkspaceService(self.store)
        reader.check_managed_identity(handle)
        if (
            worker.status != TaskStatus.COMPLETED
            or Path(worker.repository) != handle.effective_root
            or not job.start_sha
        ):
            raise WorkspaceConflict(
                "artifact requires a completed worker at its original workspace"
            )
        self.service.accepted_head(self.project.id, reader)
        task = maintenance_task(
            self.store, self.project, handle, job.freeze_id, "freeze project task result"
        )
        if task.status == TaskStatus.COMPLETED:
            revision = self._recover_pin(reader)
        else:
            with maintenance_workspace(
                self.store, self.project, task, artifact_checks=True
            ) as workspace:
                revision = self._freeze(workspace, settled_workspace(workspace, handle, task))
                self._guard()
                complete_maintenance(workspace, task)
        self._guard()
        if (
            reader.git.project_input_head(handle.effective_root, self.project.id, job.id)
            != revision
        ):
            raise WorkspaceConflict("project input ref changed after freezing")
        if (
            self.job.manifest
            and not self.job.manifest.paths
            and revision != self._no_change_base(reader)
        ):
            raise WorkspaceConflict("accepted project version changed after no-change verification")
        manifest = self.job.manifest
        if manifest and manifest.behaviors:
            origin = manifest.behavior_revision(job.start_sha, revision)
            for declaration in manifest.behaviors:
                case = declaration.request.example
                if case:
                    try:
                        committed_test(
                            reader.git,
                            handle.effective_root,
                            origin,
                            case.test_path,
                            declaration.observation.test_digest,
                        )
                    except (ValueError, GitError) as exc:
                        raise WorkspaceConflict(
                            f"worker commit does not contain the registered test: {case.test_path}"
                        ) from exc
        if manifest and not job.repair_for and manifest.test_handoff is None:
            source = manifest.behavior_revision(job.start_sha, revision)
            handoff = collect_worker_tests(self.store, worker, manifest, source)
            manifest = manifest.model_copy(update={"test_handoff": handoff})
        self.projects.transition(
            self.lease,
            self.job,
            status=JobStatus.READY,
            phase="awaiting_integration",
            artifact_sha=revision,
            manifest=manifest,
            reason=None,
            approval_id=None,
            finished_at=now(),
        )

    def _inspect(
        self, workspace: WorkspaceService, handle: WorkspaceHandle
    ) -> tuple[dict[str, str | None], tuple[str, ...]]:
        changes = {change.path: change for change in workspace.ledger(handle.id).refresh()}
        status = {
            entry.path: entry
            for entry in workspace.git.status(handle.effective_root).paths
            if entry.path.split("/")[0] != ".patchloop"
        }
        effects = self.store.list_effects(self.job.runtime_id)
        if any(
            effect.status in (EffectStatus.UNKNOWN, EffectStatus.EXECUTING) for effect in effects
        ):
            raise WorkspaceConflict("worker has unsettled effects")
        succeeded = {effect.id for effect in effects if effect.status == EffectStatus.SUCCEEDED}
        paths: dict[str, str | None] = {}
        outputs = []
        for path in sorted(changes.keys() | status.keys()):
            entry = status.get(path)
            record = changes.get(path)
            if entry and entry.untracked and is_run_output(path):
                outputs.append(path)
                continue
            if (
                not entry
                or entry.index != "."
                or entry.conflicted
                or entry.submodule != "N..."
                or not record
                or record.ownership != OwnershipKind.AGENT
                or not record.effect_ids
                or not succeeded.issuperset(record.effect_ids)
                or record.current_digest != record.agent_expected_digest
            ):
                reason = "ownership, effect identity or Git status differs"
                if not record or not record.effect_ids:
                    reason = "no successful file-write receipt"
                elif record.current_digest != record.agent_expected_digest:
                    reason = "content changed since the last recorded write"
                raise WorkspaceConflict(
                    f"cannot attribute change to the completed worker: {path} ({reason})"
                )
            paths[path] = record.current_digest
        return paths, tuple(outputs)

    def _freeze(self, workspace: WorkspaceService, handle: WorkspaceHandle) -> str:
        job = self.job
        if job.manifest and job.manifest.plan_id:
            plan = self.store.get_commit_plan(job.manifest.plan_id)
            if plan.commit_revision:
                return self._pin_commit(workspace, handle)
        if not handle.base_revision or handle.base_revision != job.start_sha:
            raise WorkspaceConflict("worker HEAD moved without a settled artifact commit")
        paths, outputs = self._inspect(workspace, handle)
        if job.manifest is None:
            behaviors, gap = (
                frozen_handoff(self.store, job, handle.effective_root)
                if self.project.behavior_acceptance == "worker_v1"
                else ((), None)
            )
            self._save(
                ArtifactManifest(
                    checked_base=handle.base_revision if paths else self._no_change_base(workspace),
                    paths=paths,
                    excluded_paths=outputs,
                    behaviors=behaviors,
                    behavior_gap=gap,
                    user_input=self.projects.freeze_user_input(job) if not job.repair_for else None,
                )
            )
        elif job.manifest.paths != paths:
            raise WorkspaceConflict("worker paths or digests changed after artifact selection")
        if self.project.behavior_acceptance == "worker_v1":
            assert self.job.manifest
            for item in self.job.manifest.behaviors:
                case = item.request.example
                if (
                    case
                    and test_digest(read_test(handle.effective_root, case.test_path))
                    != item.observation.test_digest
                ):
                    raise WorkspaceConflict(
                        "behavior test changed after declaration: " + case.test_path
                    )
        if not paths:
            return self._no_change(workspace)
        accepted = {
            r.path
            for r in self.store.list_changes(handle.id)
            if r.accepted and r.accepted_digest == r.current_digest
        }
        if not accepted.issuperset(paths):
            workspace.accept(handle.id, sorted(paths))
        self._verify(workspace, handle)
        self._guard()
        manifest = self.job.manifest
        assert manifest is not None
        plan = workspace.prepare_commit(
            handle.id, f"Freeze project task {job.id}", plan_id="project-freeze-" + job.id
        )
        if (
            sorted(plan.paths) != sorted(paths)
            or plan.head != job.start_sha
            or not manifest.matches_commit_verification(plan.verification_id)
        ):
            raise WorkspaceConflict("commit plan does not match the verified manifest")
        if manifest.plan_id != plan.id:
            self._save(manifest.model_copy(update={"plan_id": plan.id}))
        self._guard()
        workspace.commit(handle.id, plan.id)
        return self._pin_commit(workspace, self.store.get_workspace(handle.id))

    def _verify(self, workspace: WorkspaceService, handle: WorkspaceHandle) -> None:
        manifest = self.job.manifest
        assert manifest is not None
        task_id = self.job.freeze_id if manifest.paths else self.job.check_task_id
        state = workspace.state_digest(handle)
        records = {
            tuple(v.command): v
            for v in reversed(
                workspace.artifact_verifications(handle, task_id, manifest.checked_base)
            )
            if v.digest == state
        }
        ids = []
        for argv in dict.fromkeys(self.job.spec.checks):
            self._guard()
            record = records.get(argv) or workspace.verify(
                handle.id, VerificationInput(command=list(argv))
            )
            if record.digest != state or record.head != manifest.checked_base:
                raise WorkspaceConflict("workspace changed between task checks")
            ids.append(record.id)
            if record.returncode:
                self._save(manifest.model_copy(update={"verification_ids": tuple(ids)}))
                raise WorkspaceConflict(
                    f"task check {record.id} exited {record.returncode}: {record.result_summary}"
                )
        if manifest.verification_ids != tuple(ids):
            self._save(manifest.model_copy(update={"verification_ids": tuple(ids)}))

    def _no_change(self, worker_workspace: WorkspaceService) -> str:
        job = self.job
        assert job.manifest is not None
        revision = job.manifest.checked_base
        if self._no_change_base(worker_workspace) != revision:
            raise WorkspaceConflict(
                "accepted project version changed during no-change verification"
            )
        source = worker_workspace.project_source(self.project)
        ensure_session(
            self.store,
            job.check_session_id,
            source.effective_root,
            revision,
            self.project.config_digest,
        )
        self._guard()
        prepare_session_workspace(
            self.store,
            job.check_session_id,
            WorkspaceMode.WORKTREE,
            revision,
            maintenance_id=job.check_open_id,
        )
        (handle,) = self.store.list_workspaces(job.check_session_id)
        task = maintenance_task(
            self.store, self.project, handle, job.check_task_id, "verify no-change project task"
        )
        if task.status == TaskStatus.COMPLETED:
            return self._recover_pin(WorkspaceService(self.store))
        with maintenance_workspace(
            self.store, self.project, task, artifact_checks=True
        ) as workspace:
            handle = settled_workspace(workspace, handle, task)
            check_clean(workspace, handle, revision)
            self._verify(workspace, handle)
            self._guard()
            if self._no_change_base(workspace) != revision:
                raise WorkspaceConflict(
                    "accepted project version changed during no-change verification"
                )
            check_clean(workspace, handle, revision)
            workspace.pin_project_input(handle, self.job, revision)
            complete_maintenance(workspace, task)
        return revision

    def _pin_commit(self, workspace: WorkspaceService, handle: WorkspaceHandle) -> str:
        manifest = self.job.manifest
        if not manifest or not manifest.plan_id:
            raise WorkspaceConflict("artifact commit plan is missing")
        plan = self.store.get_commit_plan(manifest.plan_id)
        revision = plan.commit_revision
        if (
            not revision
            or plan.workspace_id != handle.id
            or plan.head != self.job.start_sha
            or sorted(plan.paths) != sorted(manifest.paths)
            or not manifest.matches_commit_verification(plan.verification_id)
        ):
            raise WorkspaceConflict("saved commit disagrees with the artifact manifest")
        original = plan.model_dump(mode="json")
        original["commit_revision"] = None
        if not any(
            e.tool_name == "workspace.commit"
            and e.status == EffectStatus.SUCCEEDED
            and e.arguments_fingerprint == digest(original)
            and e.result_ref == handle.id
            for e in self.store.list_effects(self.job.freeze_id)
        ):
            raise WorkspaceConflict("artifact commit has no matching settled Git effect")
        check_clean(workspace, handle, revision)
        self._guard()
        workspace.pin_project_input(handle, self.job, revision)
        return revision

    def _recover_pin(self, reader: WorkspaceService) -> str:
        manifest = self.job.manifest
        if not manifest:
            raise WorkspaceConflict("finished maintenance has no artifact manifest")
        if manifest.paths:
            (handle,) = self.store.list_workspaces(self.job.session_id)
            return self._pin_commit(reader, handle)
        (handle,) = self.store.list_workspaces(self.job.check_session_id)
        if self._no_change_base(reader) != manifest.checked_base:
            raise WorkspaceConflict("accepted project version changed after no-change verification")
        check_clean(reader, handle, manifest.checked_base)
        reader.pin_project_input(handle, self.job, manifest.checked_base)
        return manifest.checked_base
