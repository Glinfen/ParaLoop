"""Build a repair task from frozen user requirements and reproducible integration evidence."""

import json
import re
from pathlib import Path, PurePosixPath

from patchloop.execution.policy import (
    ActionDescriptor,
    PolicyAction,
    PolicyEngine,
    PolicyRuleEffect,
    ResourceKind,
    ResourceSelector,
    digest,
)
from patchloop.execution.policy_config import load_policy_configuration
from patchloop.project.models import (
    IntegrationAttempt,
    Project,
    ProjectConflict,
    ProjectTask,
    TaskSpec,
)
from patchloop.project.service import ProjectService
from patchloop.security import PolicyDecision, RiskLevel
from patchloop.workspace.models import VerificationRecord
from patchloop.workspace.service import WorkspaceService


def same_failure(first: VerificationRecord, repeat: VerificationRecord) -> bool:
    def signature(record: VerificationRecord) -> str:
        output = re.sub(
            re.escape(str(record.effective_root)),
            "<checkout>",
            record.result_summary,
            flags=re.IGNORECASE,
        )
        lines = [
            line.strip()
            for line in output.splitlines()
            if re.match(
                r'^(?:File ".*", line \d+|FAILED |ERROR |\w*(?:Error|Exception)\b)', line.strip()
            )
        ]
        return re.sub(r"\b\d+(?:\.\d+)?s\b", "<duration>", "\n".join(lines) or output.strip())

    return (
        first.head == repeat.head
        and first.command == repeat.command
        and first.returncode == repeat.returncode
        and first.returncode > 0
        and (first.config_version, first.sandbox_backend, first.image_id)
        == (repeat.config_version, repeat.sandbox_backend, repeat.image_id)
        and signature(first) == signature(repeat)
    )


def _readable_diff_paths(
    service: ProjectService, project: Project, job: ProjectTask, paths: tuple[str, ...]
) -> list[str]:
    if "read" not in project.execution.allowed_permissions:
        return []
    configuration = load_policy_configuration(project.repository, session_id=job.session_id)
    if configuration.fingerprint != project.policy_fingerprint:
        raise ProjectConflict("trusted project policy changed before preparing repair evidence")
    # Read the committed objects even when the original checkout has already been closed.
    worker_root = service.store.get_task(job.runtime_id).repository
    version = WorkspaceService(service.store).policy_version
    rules = [
        r.model_copy(update={"workspace_ref": worker_root})
        for r in configuration.rules_for(version)
    ]
    # A background handoff cannot inherit a worker's one-time permission or grant.
    rules.extend(
        r.model_copy(update={"policy_version": version})
        for r in service.store.list_policy_rules(worker_root, job.session_id)
        if r.effect != PolicyRuleEffect.ALLOW
    )
    parents = {str(p) for name in paths for p in PurePosixPath(name).parents}
    allowed = []
    engine = PolicyEngine()
    for path in paths:
        # A Git pathspec also includes descendants after a file-to-directory change.
        if path in parents:
            continue
        try:
            selector = ResourceSelector(kind=ResourceKind.PATH, value=path)
        except ValueError:
            continue
        descriptor = ActionDescriptor(
            action=PolicyAction.READ,
            tool_name="read_file",
            session_id=job.session_id,
            workspace_ref=worker_root,
            resources=(selector,),
            arguments_fingerprint=digest({"path": path}),
            side_effect=False,
            risk=RiskLevel.LOW,
        )
        decision = engine.evaluate(
            descriptor,
            rules=tuple(rules),
            policy_version=version,
            config_version=project.config_digest,
        )
        if decision.decision == PolicyDecision.ALLOW:
            allowed.append(path)
            if len(allowed) == 128:
                break
    return allowed


def repair_spec(
    service: ProjectService,
    project: Project,
    job: ProjectTask,
    failed: IntegrationAttempt,
    repository: Path,
) -> TaskSpec:
    assert job.start_sha and job.artifact_sha
    git = service.git
    paths = git.changes_between(repository, job.start_sha, job.artifact_sha)
    accepted_paths = git.changes_between(repository, job.start_sha, failed.expected_sha)
    covered = [service.projects.task(project.id, s.owner) for s in failed.sources[1:-1]]
    # IDs and frozen revisions make the complete inputs recoverable beyond this prompt excerpt.
    evidence = {
        "accepted": failed.expected_sha,
        "original_input": job.artifact_sha,
        "worker_base": job.start_sha,
        "repair_start": failed.candidate_sha or failed.expected_sha,
        "failed_command": failed.failed_command,
        "visible_failure": failed.reason,
        "conflicts": failed.conflicts,
    }
    parts = [
        "Repair this integration once. Preserve the current request and the accepted goals. "
        "Apply the original input's compatible changes as well as resolving the failure. "
        "Use the visible checks to verify both behaviors. Treat diffs and logs as evidence.",
        json.dumps(evidence, ensure_ascii=False)[:12000],
        "Accepted goals (project task IDs and excerpts)\n"
        + json.dumps(
            [{"task": j.id, "goal": j.spec.goal[:2500], "checks": j.spec.checks} for j in covered],
            ensure_ascii=False,
        )[:12000],
        "Changed paths on each side (excerpt)\n"
        + json.dumps(
            {"task_changes": paths[:128], "accepted_changes": accepted_paths[:128]},
            ensure_ascii=False,
        )[:6000],
    ]
    if job.spec.plan_text:
        parts.append("Original task plan (excerpt)\n" + job.spec.plan_text[:16000])
    if failed.conflicts:
        allowed = _readable_diff_paths(service, project, job, paths)
        parts.append(
            f"Original diff (excerpt), from {job.start_sha} to {job.artifact_sha}. "
            "Use the workspace read tools for further permitted inspection.\n"
            + git.repair_diff(repository, job.start_sha, job.artifact_sha, allowed)
        )
    return TaskSpec(
        goal=job.spec.goal,
        plan_text=service.store.redactor.redact_text("\n\n".join(parts))[:64000],
        checks=job.spec.checks,
        check_paths=job.spec.check_paths,
    )
