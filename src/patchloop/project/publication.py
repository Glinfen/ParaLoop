"""Reconcile the single reserved publication against Git and the exact effect approval."""

from patchloop.domain import TaskStatus
from patchloop.execution.models import ApprovalStatus, EffectStatus
from patchloop.execution.policy import digest
from patchloop.project.checks import CheckFailure
from patchloop.project.models import Dispatcher, IntegrationAttempt, Project
from patchloop.project.service import ProjectService
from patchloop.project.workspaces import complete_maintenance, maintenance_workspace
from patchloop.workspace.git import GitError
from patchloop.workspace.models import WorkspaceStatus
from patchloop.workspace.service import WorkspaceService


def recover_publication(
    service: ProjectService, lease: Dispatcher, project: Project, attempt: IntegrationAttempt
) -> None:
    store = service.store
    reader = WorkspaceService(store)
    (handle,) = store.list_workspaces(attempt.session_id)
    reader.check_managed_identity(handle)
    root = handle.effective_root
    revision = attempt.candidate_sha
    if not revision or handle.base_revision != revision or not attempt.publication_id:
        raise CheckFailure(
            "publication_unconfirmed", "candidate worktree differs from the reserved intent"
        )
    fingerprint = digest(attempt.publication(project))
    effects = store.list_effects(attempt.task_id)
    matching = [
        e
        for e in effects
        if e.tool_name == "workspace.publish_project"
        and e.approval_consumed
        and e.arguments_fingerprint == fingerprint
    ]
    if len(matching) != 1 or not any(
        a.effect_id == matching[0].id
        and a.status == ApprovalStatus.CONSUMED
        and a.arguments_fingerprint == fingerprint
        and a.config_version == attempt.config_digest
        for a in store.list_approvals(attempt.task_id)
    ):
        raise CheckFailure(
            "publication_unconfirmed", "reserved publication has no unique consumed approval"
        )
    effect = matching[0]
    if (
        handle.active_effect_id not in (None, effect.id)
        or any(
            e.id != effect.id and e.status in (EffectStatus.UNKNOWN, EffectStatus.EXECUTING)
            for e in effects
        )
        or (
            handle.status != WorkspaceStatus.OPEN
            and not (
                handle.status == WorkspaceStatus.RECOVERY_REQUIRED
                and handle.active_effect_id == effect.id
                and handle.recovery_advice
                == "workspace operation failed; inspect effect " + effect.id
            )
        )
    ):
        raise CheckFailure(
            "publication_unconfirmed", "another unresolved workspace operation requires review"
        )

    def outcome() -> str:
        if not attempt.receipted_publication:
            if (
                service.git.project_head(root, project.id) == revision
                and effect.status == EffectStatus.SUCCEEDED
                and effect.result_ref == handle.id
            ):
                return "published"
            raise CheckFailure(
                "publication_unconfirmed", "legacy publication has no matching settled Git effect"
            )
        assert attempt.publication_id
        published, vetoed = service.git.publication_receipts(
            root, project.id, attempt.publication_id
        )
        actual = service.git.project_head(root, project.id)
        if published is None and vetoed is None and actual != attempt.expected_sha:
            # The previous process can commit between the receipt and head reads.
            published, vetoed = service.git.publication_receipts(
                root, project.id, attempt.publication_id
            )
        if (published, vetoed, actual) == (revision, None, revision):
            return "published"
        if (published, vetoed, actual) == (None, attempt.expected_sha, attempt.expected_sha):
            return "cancelled"
        if (published, vetoed, actual) == (None, None, attempt.expected_sha):
            return "pending"
        raise CheckFailure(
            "publication_unconfirmed",
            "private ref or publication receipts differ from the reserved intent",
        )

    result = outcome()
    task = store.get_task(attempt.task_id)
    if task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED):
        raise CheckFailure(
            "publication_unconfirmed", "reserved maintenance task ended before reconciliation"
        )
    if task.status != TaskStatus.COMPLETED:
        with maintenance_workspace(store, project, task, artifact_checks=True) as workspace:
            workspace.validate_publication(handle, project, attempt)
            if result == "pending":
                if effect.status not in (EffectStatus.EXECUTING, EffectStatus.UNKNOWN):
                    raise CheckFailure(
                        "publication_unconfirmed", "Git does not confirm the settled effect"
                    )
                service.projects.assert_current(lease)
                job = service.projects.task(project.id, attempt.job_id)
                if (
                    job.integration_id != attempt.id
                    or service.projects.get(project.id).publishing_attempt != attempt.id
                ):
                    raise CheckFailure("publication_unconfirmed", "reserved publication changed")
                try:
                    service.git.publish_project_ref(
                        root,
                        project.id,
                        attempt.expected_sha,
                        revision,
                        publication_id=attempt.publication_id,
                        cancel=job.cancel_requested,
                    )
                except GitError:
                    if outcome() == "pending":
                        raise
                result = outcome()
            if result == "pending":
                raise CheckFailure(
                    "publication_unconfirmed", "Git did not record a publication outcome"
                )
            if attempt.receipted_publication:
                assert workspace.ownership and workspace.ownership.workspace_guard
                service.deliveries.reconcile_receipt(
                    lease,
                    attempt,
                    workspace.ownership.lease_guard,
                    workspace.ownership.workspace_guard,
                    effect,
                    handle.id,
                    cancelled=result == "cancelled",
                )
            if handle.active_effect_id:
                handle.active_effect_id = None
                handle.status = WorkspaceStatus.OPEN
                handle.recovery_advice = None
                store.update_workspace(handle)
            complete_maintenance(workspace, task)
    if result == "pending" or outcome() != result:
        raise CheckFailure("publication_unconfirmed", "publication changed during reconciliation")
    if result == "cancelled":
        service.deliveries.finish(lease, attempt, attempt.expected_sha, cancelled=True)
    else:
        service.deliveries.finish(lease, attempt, revision)
