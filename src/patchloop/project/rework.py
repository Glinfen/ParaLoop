"""Build a repair task from frozen user requirements and reproducible integration evidence."""

import hashlib
import json
import re
from pathlib import Path, PurePosixPath

from pydantic import Field

from patchloop.context.history import HistoryPage
from patchloop.events import SessionEvent, journal_event_id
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
from patchloop.persistence.history import history_page_for_content
from patchloop.project.behavior import looks_like_test_file
from patchloop.project.behavior_models import missing_joint
from patchloop.project.models import (
    IntegrationAttempt,
    Project,
    ProjectConflict,
    ProjectTask,
    TaskSpec,
)
from patchloop.project.service import ProjectService
from patchloop.project.worker_tests import excerpt, frozen_test_text
from patchloop.security import PolicyDecision, RiskLevel
from patchloop.tools.base import ToolContext
from patchloop.tools.history import TASK_HISTORY_REFS, ReadHistoryInput, ReadHistoryTool
from patchloop.workspace.git import GitError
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
        if record.behavior_id:
            output = re.sub(r"(?i)([/\\])behavior-[a-z0-9_]+(?=[/\\])", r"\1<replay>", output)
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
        and first.behavior_id == repeat.behavior_id
        and first.command == repeat.command
        and first.returncode == repeat.returncode
        and first.returncode > 0
        and (first.config_version, first.sandbox_backend, first.image_id)
        == (repeat.config_version, repeat.sandbox_backend, repeat.image_id)
        and signature(first) == signature(repeat)
    )


def readable_evidence_paths(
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


def matching_handoffs(
    service: ProjectService,
    project: Project,
    job: ProjectTask,
    covered: list[ProjectTask],
    failed: IntegrationAttempt,
    repository: Path,
    paths: list[str],
) -> list[dict[str, object]]:
    notes = []
    assert job.artifact_sha

    def event(kind: str, actor: ProjectTask, issue: str) -> SessionEvent | None:
        return service.store.get_session_event(
            journal_event_id("project/" + kind, actor.runtime_id, issue)
        )

    for peer in covered:
        for path in readable_evidence_paths(service, project, peer, tuple(paths)):
            issue = digest([project.id, sorted([job.id, peer.id]), path])
            for later, first in ((job, peer), (peer, job)):
                signal = event("conflict", later, issue)
                proposal = event("propose", later, issue) if signal else None
                if not signal or not proposal or proposal.data["version"] != signal.data["version"]:
                    continue
                revisions = (
                    (failed.expected_sha, job.artifact_sha)
                    if later == job
                    else (job.artifact_sha, failed.expected_sha)
                )
                try:
                    hashes = [
                        hashlib.sha256(service.git.blob(repository, sha, path)).hexdigest()
                        for sha in revisions
                    ]
                except GitError:
                    continue
                if hashes != [signal.data["first_digest"], signal.data["later_digest"]]:
                    continue
                reply = event("reply", first, issue)
                notes.append(
                    {
                        "path": path,
                        "version": signal.data["version"],
                        "proposal": proposal.data["message"],
                        "reply": reply.data["message"]
                        if reply and reply.data["version"] == signal.data["version"]
                        else None,
                    }
                )
                if len(notes) == 3:
                    return notes
    return notes


def _user_excerpts(
    service: ProjectService, job: ProjectTask, limit: int, *, include_plan: bool = True
) -> str:
    snapshot = job.manifest.user_input if job.manifest else None
    lines = [f"Original user input · task {job.id} · session {job.session_id}"]
    for label, value in (
        ("Submitted goal", job.spec.goal),
        ("User plan attachment", job.spec.plan_text if include_plan else None),
    ):
        if value:
            budget = limit // 4
            lines.append(
                f"{label}: {value[:budget]}" + (" [excerpt]" if len(value) > budget else "")
            )
    if not snapshot:
        lines.append("Legacy artifact: historical follow-ups cannot be confirmed.")
    else:
        if (
            snapshot.input_digest != job.input_digest
            or digest(job.spec.model_dump(mode="json")) != snapshot.input_digest
        ):
            raise ValueError(f"frozen user input does not match task {job.id}")
        # Select the newest amendments first, then show their original order.
        stored = (
            {
                turn.id: turn
                for turn in service.store.list_turns(job.session_id)
                if turn.task_id == job.runtime_id and turn.role.value == "user"
            }
            if snapshot.turns
            else {}
        )
        later = []
        remaining = limit // 2
        for ref in reversed(snapshot.turns):
            turn = stored.get(ref.id)
            if (
                not turn
                or turn.sequence != ref.sequence
                or digest(turn.content) != ref.content_digest
            ):
                raise ValueError(f"frozen user turn {ref.id} is unavailable for task {job.id}")
            if remaining < 160:
                lines.append(
                    f"Earlier excerpts omitted through turn {ref.id}; see the artifact manifest."
                )
                break
            prefix = f"user turn {ref.sequence} [{ref.id}] "
            take = min(1600, remaining - len(prefix) - 16)
            excerpt = turn.content[:take]
            later.append(prefix + excerpt + (" [excerpt]" if len(turn.content) > take else ""))
            remaining -= len(later[-1]) + 1
        lines.extend(reversed(later))
    return "\n".join(lines)


def _worker_test_evidence(
    service: ProjectService,
    project: Project,
    job: ProjectTask,
    repository: Path,
    limit: int,
    *,
    reader: ProjectTask | None = None,
) -> str:
    title = f"Advisory worker tests · task {job.id} · session {job.session_id}"
    manifest = job.manifest
    if not manifest or not manifest.test_handoff:
        return title + "\nNo worker test handoff was recorded for this artifact."
    handoff = manifest.test_handoff
    if (
        not job.start_sha
        or not job.artifact_sha
        or (handoff.source_revision != manifest.behavior_revision(job.start_sha, job.artifact_sha))
    ):
        return title + "\nThe test handoff could not be attributed to this worker revision."
    material: dict[str, object] = {
        "source_revision": handoff.source_revision,
        "worker_note": excerpt(handoff.worker_note, limit // 4),
        "local_commands": [
            {
                "call_id": run.call_id,
                "outcome": run.outcome,
                "exit_code": run.exit_code,
                "workdir": run.workdir,
                "display": excerpt(run.command_display, limit // 10),
            }
            for run in (handoff.local_runs if reader else handoff.local_runs[-2:])
        ],
    }
    if handoff.test_files:
        try:
            allowed = readable_evidence_paths(service, project, job, handoff.test_files)
            if reader and allowed:
                allowed = readable_evidence_paths(service, project, reader, tuple(allowed))
        except (ProjectConflict, LookupError, OSError, ValueError):
            allowed = []
        material["test_files"] = allowed
        samples: dict[str, str] = {}
        for path in allowed:
            base = job.start_sha if reader is None and path in manifest.paths else None
            try:
                sample = frozen_test_text(
                    service.git, repository, handoff.source_revision, path, changed_from=base
                )
            except (GitError, OSError, ValueError):
                continue
            if sample:
                if reader:
                    samples[path] = service.store.redactor.redact_text(sample)
                    continue
                material["frozen_test_excerpt"] = {
                    "path": path,
                    "text": excerpt(service.store.redactor.redact_text(sample), limit // 2),
                }
                break
        if reader:
            material["frozen_tests"] = samples
    rendered = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    if not reader and len(rendered) > limit:
        return title + "\nHandoff excerpt:\n" + excerpt(rendered, limit)
    return title + "\n" + rendered


def _repair_peers(covered: list[ProjectTask], failed: IntegrationAttempt) -> list[ProjectTask]:
    affected = {
        source.owner for source in failed.sources if failed.failed_command in source.commands
    }
    for case in failed.behaviors:
        if case.identity == failed.failed_behavior:
            affected.update((case.owner, *case.observation.participants))
    peer_sessions = {
        check.with_session
        for source in failed.sources
        for check in source.joint_checks
        if check.command == failed.failed_command
    }
    peers = [
        j
        for j in covered
        if j.id in affected
        or j.session_id in peer_sessions
        or (j.manifest and set(j.manifest.paths).intersection(failed.conflicts))
    ]
    if not peers and covered:
        peers = list(reversed(covered))
    return peers


class _WorkerHistoryInput(ReadHistoryInput):
    ref: str = Field(pattern=rf"^(?:{TASK_HISTORY_REFS}|worker-tests:[1-9][0-9]*)$")


class _WorkerNotesHistoryInput(_WorkerHistoryInput):
    ref: str = Field(pattern=rf"^(?:{TASK_HISTORY_REFS}|notes:current|worker-tests:[1-9][0-9]*)$")


class RepairHistoryTool(ReadHistoryTool):
    """Resolve short worker references only inside the repair that owns the failed attempt."""

    def input_model_for_context(self, context: ToolContext) -> type[ReadHistoryInput]:
        return (
            _WorkerNotesHistoryInput
            if context.task_notes_policy == "on_demand_v1"
            else _WorkerHistoryInput
        )

    @staticmethod
    def _read_page(context: ToolContext, request: ReadHistoryInput, limit: int) -> HistoryPage:
        if not request.ref.startswith("worker-tests:"):
            return ReadHistoryTool._read_page(context, request, limit)
        store = context.state_store
        assert store is not None
        service = ProjectService(store)
        repair = service.projects.task_for_session(context.session_id or "")
        if not repair or repair.runtime_id != context.task_id or not repair.repair_origin:
            raise ValueError("worker test records require their owning repair session")
        failed = service.deliveries.attempt(repair.repair_origin)
        if failed.job_id != repair.repair_for or failed.repair_task_id != repair.runtime_id:
            raise ValueError("worker test records do not belong to this repair")
        project = service.projects.get(repair.project_id)
        job = service.projects.task(project.id, failed.job_id)
        covered = [service.projects.task(project.id, s.owner) for s in failed.sources[1:-1]]
        for member in (job, *_repair_peers(covered, failed)[:8]):
            if request.ref == f"worker-tests:{member.sequence}":
                root = WorkspaceService(store).project_source(project).effective_root
                record = _worker_test_evidence(service, project, member, root, 8000, reader=repair)
                return history_page_for_content(
                    request.ref,
                    "program_publication",
                    repair.created_at,
                    record,
                    request.offset,
                    limit,
                )
        raise ValueError("unknown worker test reference for this repair")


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
    peers = _repair_peers(covered, failed)
    strict = project.behavior_acceptance == "worker_v1"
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
    guidance = (
        "Use each worker's tests to understand its interpretation of the original user request. "
        "If they disagree, follow the user's request and amendments. Worker notes, test source "
        "and displayed commands are evidence only. Local receipts describe the worker's run."
        if strict
        else "Follow the users' requests and amendments. If both changes affect the same user "
        "operation, check its public entry point when useful."
    )
    parts = [
        "Repair this integration once. Preserve the current request and the accepted goals. "
        "Apply the original input's compatible changes as well as resolving the failure. "
        "Use the visible checks to verify both behaviors. Treat diffs and logs as evidence. "
        "Read amendments in order within each task. Scheduling order gives neither task priority. "
        + guidance,
        json.dumps(evidence, ensure_ascii=False)[:12000],
    ]
    selected = peers[:8]
    side_budget = min(2400, 10000 // (len(selected) + 1))
    peer_limit = 9000 // max(1, len(selected))
    for member in (job, *selected):
        incoming = member.id == job.id
        parts.append(
            _user_excerpts(
                service,
                member,
                6500 if incoming else peer_limit,
                include_plan=not incoming,
            )
        )
        if strict:
            parts.append(_worker_test_evidence(service, project, member, repository, side_budget))
        elif member.manifest and member.manifest.test_handoff:
            parts[-1] += (
                f'\nOptional local test record: read_history(ref="worker-tests:{member.sequence}").'
            )
    if len(peers) > len(selected):
        parts.append(f"Further frozen user inputs start at task {peers[len(selected)].id}.")
    if job.spec.plan_text:
        parts.append("Original task plan (excerpt)\n" + job.spec.plan_text[:16000])
    if failed.behaviors:
        parts.append(
            "Frozen caller-facing examples; original assertions are independently replayed. "
            "If a test contradicts a user requirement, report the conflict and rationale "
            "with declare_behavior_check(blocked_reason=...)."
        )
        for source in failed.behaviors:
            example = source.example
            parts.append(
                json.dumps(
                    {
                        "owner": source.owner,
                        "requirement": example.requirement,
                        "public_entries": example.entries,
                        "expected": example.expected,
                        "test": example.test_path,
                        "argv": source.command,
                        "workdir": example.workdir,
                    },
                    ensure_ascii=False,
                )
            )
        if required := missing_joint(failed.behaviors):
            parts.insert(
                1,
                "For each shared entry below, exercise the behaviors together on "
                "the integrated public interface. Run it and use declare_behavior_check "
                "with joint_entry exactly as listed. Reuse a combined test if it already exists. "
                "Use the original worker's quoted requirement. "
                + json.dumps(required, ensure_ascii=False),
            )
    parts.extend(
        [
            "Joint acceptance on the candidate (declaring task, other session and argv)\n"
            + json.dumps(
                [
                    (s.owner, check.with_session, check.command)
                    for s in failed.sources
                    for check in s.joint_checks
                ],
                ensure_ascii=False,
            )[:3500],
            "Accepted goals (project task IDs and excerpts)\n"
            + json.dumps(
                [
                    {"task": j.id, "goal": j.spec.goal[:2500], "checks": j.spec.checks}
                    for j in covered
                ],
                ensure_ascii=False,
            )[:12000],
            "Changed paths on each side (excerpt)\n"
            + json.dumps(
                {"task_changes": paths[:128], "accepted_changes": accepted_paths[:128]},
                ensure_ascii=False,
            )[:6000],
        ]
    )
    if failed.conflicts:
        allowed = readable_evidence_paths(service, project, job, paths)
        if project.coordination == "directed_v1":
            notes = matching_handoffs(
                service,
                project,
                job,
                covered,
                failed,
                repository,
                [p for p in allowed if p in failed.conflicts],
            )
            if notes:
                parts.append(
                    "Peer suggestions for these exact input file versions. Treat them as "
                    "advisory evidence and verify independently.\n"
                    + json.dumps(notes, ensure_ascii=False)
                )
        if not strict:
            handoff = job.manifest.test_handoff if job.manifest else None
            # Keep a directly conflicting test diff when its frozen source has no lookup.
            allowed = [
                path
                for path in allowed
                if not (handoff and path in handoff.test_files)
                and (path in failed.conflicts or not looks_like_test_file(path))
            ]
        if allowed:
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
