"""Candidate snapshots and the atomic Git-publication/SQLite delivery boundary."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import patchloop.persistence.guards as guards
import patchloop.persistence.journal as journal
import patchloop.persistence.rows as rows
from patchloop.events import journal_event_id
from patchloop.execution.models import Effect, EffectStatus
from patchloop.execution.policy import digest
from patchloop.persistence.projects import (
    _fence,
    _insert_task,
    _job,
    _project,
    _save_task,
    assign_ready_sequences,
    register_session_locks,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import LeaseGuard, WorkspaceLeaseGuard
from patchloop.project.behavior_models import BehaviorGap, BehaviorSource
from patchloop.project.models import (
    CheckSource,
    Dispatcher,
    IntegrationAttempt,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectStatus,
    ProjectTask,
    TaskSpec,
    now,
)
from patchloop.sqlite_support import connect, connect_write


def _attempt(db: sqlite3.Connection, key: str) -> IntegrationAttempt:
    row = db.execute("SELECT * FROM project_integration_attempts WHERE id=?", (key,)).fetchone()
    if row is None:
        raise KeyError(f"unknown integration attempt: {key}")
    return IntegrationAttempt.model_validate(
        {
            **json.loads(row["checks_json"]),
            "id": key,
            "job_id": row["project_task_id"],
            "expected_sha": row["expected_sha"],
            "candidate_sha": row["candidate_sha"],
            "publication_id": row["publication_id"],
            "repair_task_id": row["repair_task_id"],
        }
    )


def _save(db: sqlite3.Connection, attempt: IntegrationAttempt) -> None:
    db.execute(
        "INSERT INTO project_integration_attempts(id,project_task_id,expected_sha,candidate_sha,"
        "checks_json,publication_id,repair_task_id) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "candidate_sha=excluded.candidate_sha,checks_json=excluded.checks_json,"
        "publication_id=excluded.publication_id,repair_task_id=excluded.repair_task_id",
        (
            attempt.id,
            attempt.job_id,
            attempt.expected_sha,
            attempt.candidate_sha,
            attempt.model_dump_json(
                exclude={"id", "job_id", "expected_sha", "candidate_sha", "publication_id"}
            ),
            attempt.publication_id,
            attempt.repair_task_id,
        ),
    )


def _write_project(db: sqlite3.Connection, project: Project, **changes: Any) -> None:
    updated = project.model_copy(update={**changes, "version": project.version + 1})
    cursor = db.execute(
        "UPDATE projects SET version=?,payload_json=? WHERE id=? AND version=?",
        (updated.version, updated.model_dump_json(), project.id, project.version),
    )
    if cursor.rowcount != 1:
        raise ProjectConflict("project publication changed concurrently")


def current_base(project: Project, attempt: IntegrationAttempt) -> bool:
    return (project.accepted_sha, project.delivery_sequence) == (
        attempt.expected_sha,
        attempt.expected_sequence,
    )


def reserve_publication(db: sqlite3.Connection, effect: Effect) -> None:
    """Runs in claim_effect's transaction, together with consuming the exact approval."""
    attempt = _attempt(db, str(effect.arguments_summary.get("attempt_id")))
    _fence(db, attempt.dispatcher)
    project = _project(db, attempt.dispatcher.project_id)
    row = db.execute(
        "SELECT payload_json FROM project_tasks WHERE id=? AND project_id=?",
        (attempt.job_id, project.id),
    ).fetchone()
    job = ProjectTask.model_validate_json(row[0]) if row else None
    if (
        not job
        or job.integration_id != attempt.id
        or job.status != JobStatus.INTEGRATING
        or job.cancel_requested
        or project.status != ProjectStatus.ACTIVE
        or attempt.phase != "publishing"
        or attempt.behavior_gaps
        or not attempt.publication_id
        or not attempt.checks_digest
        or not current_base(project, attempt)
        or project.publishing_attempt not in (None, attempt.id)
        or effect.task_id != attempt.task_id
        or effect.arguments_fingerprint != digest(attempt.publication(project))
    ):
        raise ProjectConflict("publication intent is no longer eligible")
    _write_project(db, project, publishing_attempt=attempt.id)


class DeliveryStore:
    def __init__(self, resources: StoreResources):
        self.resources = resources
        self.path = resources.path

    def attempt(self, key: str) -> IntegrationAttempt:
        with connect(self.path) as db:
            return _attempt(db, key)

    def history(self, job_id: str) -> list[IntegrationAttempt]:
        with connect(self.path) as db:
            keys = db.execute(
                "SELECT id FROM project_integration_attempts "
                "WHERE project_task_id=? ORDER BY rowid",
                (job_id,),
            ).fetchall()
            return [_attempt(db, row[0]) for row in keys]

    def claim(self, lease: Dispatcher) -> tuple[ProjectTask, IntegrationAttempt] | None:
        with connect_write(self.path) as db:
            register_session_locks(db, self.path)
            _fence(db, lease)
            project = _project(db, lease.project_id)
            if project.status != ProjectStatus.ACTIVE or not project.accepted_sha:
                return None
            assign_ready_sequences(db, project.id)
            row = db.execute(
                """
                SELECT j.payload_json FROM project_tasks j
                LEFT JOIN approvals a ON a.id=j.approval_id
                LEFT JOIN project_integration_attempts i
                    ON i.id=json_extract(j.payload_json,'$.integration_id')
                WHERE j.project_id=:project AND j.sequence>0
                  AND json_extract(j.payload_json,'$.artifact_sha') IS NOT NULL
                  AND (:reserved IS NULL OR i.id=:reserved)
                  AND (j.cancel_requested=0 OR i.id=:reserved)
                  AND (j.status IN ('ready_to_integrate','integrating') OR
                      (j.status='needs_attention' AND :reserved IS NULL
                       AND json_extract(i.checks_json,'$.failure_kind')
                           ='behavior_handoff_incomplete'
                       AND json_extract(i.checks_json,'$.expected_sequence')!=:seq) OR
                      (i.id=:reserved AND j.status='needs_attention'
                       AND json_extract(i.checks_json,'$.dispatcher.generation')!=:generation) OR
                      (j.status='waiting_for_approval'
                       AND json_extract(j.payload_json,'$.phase')='integration'
                       AND (a.status!='pending' OR i.expected_sha!=:head
                            OR json_extract(i.checks_json,'$.expected_sequence')!=:seq)))
                  AND NOT EXISTS (SELECT 1 FROM executions e
                    WHERE e.session_id='project-candidate-'||i.id AND (e.lease_expires_at>:now OR
                          (e.lease_expires_at IS NULL AND session_locked(e.session_id)))
                    AND e.status IN ('claimed','running','waiting_for_approval','paused'))
                ORDER BY (j.status='needs_attention'),
                         json_extract(j.payload_json,'$.ready_sequence'), j.sequence LIMIT 1
            """,
                {
                    "project": project.id,
                    "reserved": project.publishing_attempt,
                    "now": now().isoformat(),
                    "head": project.accepted_sha,
                    "seq": project.delivery_sequence,
                    "generation": lease.generation,
                },
            ).fetchone()
            if not row:
                return None
            job = ProjectTask.model_validate_json(row[0])
            attempt = _attempt(db, job.integration_id) if job.integration_id else None
            repair = _job(db, job.repair_job_id) if job.repair_job_id else None
            if repair and (repair.status != JobStatus.READY or not repair.artifact_sha):
                raise ProjectConflict("repair result is not frozen")
            if repair and attempt and not attempt.repair_of:
                attempt = None
            if attempt and not current_base(project, attempt) and not project.publishing_attempt:
                _save(
                    db,
                    attempt.model_copy(
                        update={"phase": "superseded", "reason": "accepted version changed"}
                    ),
                )
                attempt = None
            if attempt is None:
                delivered = [
                    ProjectTask.model_validate_json(r[0])
                    for r in db.execute(
                        "SELECT payload_json FROM project_tasks "
                        "WHERE project_id=? AND status='delivered' "
                        "ORDER BY json_extract(payload_json,'$.delivery_sequence')",
                        (project.id,),
                    )
                ]
                sources = [
                    # Retain the base's position in the frozen provenance used by repair.
                    # A check requested at initialization applies only to that revision.
                    CheckSource(
                        owner=project.id,
                        revision=project.initial_sha,
                        commands=(),
                    )
                ]
                coverage = [*delivered, job]
                sessions = {member.session_id for member in coverage}
                sources.extend(
                    CheckSource.for_candidate(member, sessions, project.initial_sha)
                    for member in coverage
                )
                behaviors: list[BehaviorSource] = []
                gaps: dict[str, BehaviorGap] = {}
                if project.behavior_acceptance == "worker_v1":
                    for member in coverage:
                        members = [member]
                        if member.repair_job_id:
                            members.append(_job(db, member.repair_job_id))
                        for origin in members:
                            if not origin.manifest or not origin.artifact_sha:
                                raise ProjectConflict("missing frozen behavior manifest")
                            if origin.manifest.behavior_gap:
                                gaps[origin.id] = origin.manifest.behavior_gap
                            individual = False
                            for declaration in origin.manifest.behaviors:
                                case = declaration.request.example
                                if not case or not declaration.observation.test_digest:
                                    gaps.setdefault(
                                        origin.id,
                                        BehaviorGap(
                                            reason=declaration.request.blocked_reason
                                            or "Missing frozen test evidence"
                                        ),
                                    )
                                    continue
                                individual |= case.joint_entry is None
                                revision = origin.manifest.behavior_revision(
                                    origin.start_sha, origin.artifact_sha
                                )
                                behaviors.append(
                                    BehaviorSource(
                                        owner=origin.id,
                                        revision=revision,
                                        example=case,
                                        observation=declaration.observation,
                                    )
                                )
                            if not origin.repair_for and not individual:
                                gaps.setdefault(
                                    origin.id,
                                    BehaviorGap(reason="Missing individual behavior check"),
                                )
                assert job.artifact_sha
                attempt = IntegrationAttempt(
                    job_id=job.id,
                    expected_sha=project.accepted_sha,
                    expected_sequence=project.delivery_sequence,
                    artifact_sha=job.artifact_sha,
                    config_digest=project.config_digest,
                    sources=tuple(sources),
                    behaviors=tuple(behaviors),
                    behavior_gaps=gaps,
                    dispatcher=lease,
                    repair_of=repair.repair_origin if repair else None,
                    repair_sha=repair.artifact_sha if repair else None,
                )
            else:
                attempt = attempt.model_copy(update={"dispatcher": lease})
                if project.publishing_attempt == attempt.id:
                    attempt = attempt.model_copy(
                        update={"phase": "publishing", "reason": None, "failure_kind": None}
                    )
            _save(db, attempt)
            job = _save_task(
                db,
                job,
                status=JobStatus.INTEGRATING,
                phase="integration",
                integration_id=attempt.id,
                approval_id=job.approval_id if job.integration_id == attempt.id else None,
            )
            return job, attempt

    def after_failure(
        self,
        lease: Dispatcher,
        job: ProjectTask,
        failed: IntegrationAttempt,
        *,
        repair_spec: TaskSpec | None,
    ) -> None:
        """Atomically bind one reproducer or one repair worker to this user request."""
        with connect_write(self.path) as db:
            _fence(db, lease)
            project = _project(db, lease.project_id)
            if (
                job.project_id != project.id
                or _job(db, job.id).version != job.version
                or job.status != JobStatus.INTEGRATING
                or job.integration_id != failed.id
                or failed.dispatcher != lease
                or job.repair_job_id
                or job.cancel_requested
                or not current_base(project, failed)
            ):
                raise ProjectConflict("failed candidate is no longer eligible")
            if repair_spec is None:
                if failed.failure_kind != "check_failed" or failed.reproduction_of:
                    raise ProjectConflict("candidate already has a reproduction")
                _save(db, failed)
                repeat = IntegrationAttempt(
                    job_id=job.id,
                    expected_sha=failed.expected_sha,
                    expected_sequence=failed.expected_sequence,
                    artifact_sha=failed.artifact_sha,
                    config_digest=failed.config_digest,
                    sources=failed.sources,
                    behaviors=failed.behaviors,
                    behavior_gaps=failed.behavior_gaps,
                    dispatcher=lease,
                    candidate_sha=failed.candidate_sha,
                    reproduction_of=failed.id,
                )
                _save(db, repeat)
                _save_task(
                    db,
                    job,
                    status=JobStatus.INTEGRATING,
                    integration_id=repeat.id,
                    reason="reproducing failed combination check",
                    approval_id=None,
                )
                return
            if failed.failure_kind not in {"merge_conflict", "joint_check_required"} and not (
                failed.failure_kind == "check_failed" and failed.reproduction_of
            ):
                raise ProjectConflict("no reproducible integration failure")
            repair = ProjectTask(
                project_id=job.project_id,
                request_id="/repair/" + job.id,
                sequence=-job.sequence,
                spec=repair_spec,
                input_digest=digest(repair_spec.model_dump(mode="json")),
                repair_for=job.id,
                repair_origin=failed.id,
                checks_source_sha=job.checks_source_sha,
                start_sha=failed.candidate_sha or failed.expected_sha,
            )
            _insert_task(db, repair)
            _save(db, failed.model_copy(update={"repair_task_id": repair.runtime_id}))
            _save_task(
                db,
                job,
                status=JobStatus.REWORK,
                phase="rework",
                repair_job_id=repair.id,
                approval_id=None,
                reason=failed.reason,
            )

    def checkpoint(
        self,
        lease: Dispatcher,
        job: ProjectTask,
        attempt: IntegrationAttempt,
        *,
        status: JobStatus = JobStatus.INTEGRATING,
        approval_id: str | None = None,
    ) -> ProjectTask:
        with connect_write(self.path) as db:
            _fence(db, lease)
            if (
                status
                not in (
                    JobStatus.INTEGRATING,
                    JobStatus.WAITING,
                    JobStatus.ATTENTION,
                    JobStatus.ENVIRONMENT_ERROR,
                )
                or job.status != JobStatus.INTEGRATING
                or lease.project_id != job.project_id
                or attempt.dispatcher != lease
                or not current_base(_project(db, lease.project_id), attempt)
                or job.integration_id != attempt.id
                or job.id != attempt.job_id
            ):
                raise ProjectConflict("integration claim changed")
            updated = _save_task(
                db,
                job,
                status=status,
                phase="integration",
                approval_id=approval_id,
                reason="approval required" if status == JobStatus.WAITING else attempt.reason,
            )
            _save(db, attempt)
            return updated

    def reconcile_receipt(
        self,
        lease: Dispatcher,
        attempt: IntegrationAttempt,
        guard: LeaseGuard,
        writer: WorkspaceLeaseGuard,
        effect: Effect,
        workspace_id: str,
        *,
        cancelled: bool,
    ) -> None:
        """Resolve only the reserved CAS, under both leases and its consumed exact approval."""
        with connect_write(self.path) as db:
            _fence(db, lease)
            guards.assert_guard(self.resources, db, guard)
            guards.assert_workspace_guard(self.resources, db, writer, now=now())
            project = _project(db, lease.project_id)
            job = _job(db, attempt.job_id)
            stored = rows.require_effect(self.resources, db, effect.id)
            fingerprint = digest(attempt.publication(project))
            approval = db.execute(
                "SELECT 1 FROM approvals WHERE effect_id=? AND status='consumed' "
                "AND json_extract(payload_json,'$.arguments_fingerprint')=?",
                (effect.id, fingerprint),
            ).fetchone()
            handle = db.execute(
                "SELECT 1 FROM workspaces WHERE id=? AND session_id=?",
                (workspace_id, attempt.session_id),
            ).fetchone()
            if (
                not approval
                or not handle
                or not current_base(project, attempt)
                or attempt != _attempt(db, attempt.id)
                or attempt.dispatcher != lease
                or project.publishing_attempt != attempt.id
                or job.integration_id != attempt.id
                or (cancelled and not job.cancel_requested)
                or not attempt.receipted_publication
                or writer.execution_id != guard.execution_id
                or stored.task_id != guard.task_id
                or guard.task_id != attempt.task_id
                or stored.tool_name != "workspace.publish_project"
                or not stored.approval_consumed
                or stored.arguments_fingerprint != fingerprint
                or stored.version != effect.version
            ):
                raise ProjectConflict("publication recovery no longer owns the verified intent")
            target = EffectStatus.FAILED if cancelled else EffectStatus.SUCCEEDED
            if stored.status == target and stored.result_ref == workspace_id:
                return
            if stored.status not in (EffectStatus.EXECUTING, EffectStatus.UNKNOWN):
                raise ValueError("Git receipt contradicts the settled publication effect")
            resolved = stored.model_copy(
                update={
                    "status": target,
                    "result_ref": workspace_id,
                    "version": stored.version + 1,
                    "updated_at": now(),
                }
            )
            rows.write_effect_row(self.resources, db, resolved)
            event, _ = journal.journal(
                self.resources,
                db,
                rows.require_session(self.resources, db, attempt.session_id),
                event_id=journal_event_id(
                    "project.publication_reconciled", stored.id, resolved.version
                ),
                event_type="project.publication_reconciled",
                task_id=attempt.task_id,
                data={
                    "effect_id": stored.id,
                    "previous": stored.status.value,
                    "status": target.value,
                    "publication_id": attempt.publication_id,
                    "candidate": attempt.candidate_sha,
                },
            )
            journal.advance_checkpoint_event_cursor(
                self.resources, db, attempt.task_id, event.sequence, completed_effect_id=stored.id
            )

    def finish(
        self,
        lease: Dispatcher,
        attempt: IntegrationAttempt,
        actual_sha: str | None,
        *,
        cancelled: bool = False,
    ) -> ProjectTask:
        with connect_write(self.path) as db:
            _fence(db, lease)
            project = _project(db, lease.project_id)
            row = db.execute(
                "SELECT payload_json FROM project_tasks WHERE id=? AND project_id=?",
                (attempt.job_id, project.id),
            ).fetchone()
            if not row:
                raise ProjectConflict("publication belongs to another project")
            job = ProjectTask.model_validate_json(row[0])
            if job.status == JobStatus.DELIVERED and job.integration_id == attempt.id:
                return job
            saved = _attempt(db, attempt.id)
            if (
                saved != attempt
                or job.integration_id != attempt.id
                or attempt.dispatcher != lease
                or attempt.phase != "publishing"
                or attempt.behavior_gaps
                or not attempt.candidate_sha
                or actual_sha != (attempt.expected_sha if cancelled else attempt.candidate_sha)
                or not current_base(project, attempt)
                or project.publishing_attempt != attempt.id
            ):
                raise ProjectConflict("publication no longer matches the reserved delivery")
            settled = db.execute(
                "SELECT 1 FROM effects e JOIN workspaces w "
                "ON w.id=json_extract(e.payload_json,'$.result_ref') AND w.session_id=? "
                "WHERE e.task_id=? AND e.status=? "
                "AND json_extract(e.payload_json,'$.tool_name')='workspace.publish_project' "
                "AND json_extract(e.payload_json,'$.approval_consumed')=1 "
                "AND json_extract(e.payload_json,'$.arguments_fingerprint')=?",
                (
                    attempt.session_id,
                    attempt.task_id,
                    "failed" if cancelled else "succeeded",
                    digest(attempt.publication(project)),
                ),
            ).fetchone()
            if not settled:
                raise ValueError("publication has no settled approved Git effect")
            if cancelled:
                if not job.cancel_requested or not attempt.receipted_publication:
                    raise ValueError("cancelled publication has no matching cancellation")
                _write_project(db, project, publishing_attempt=None)
                _save(db, attempt.model_copy(update={"phase": "publication_cancelled"}))
                return _save_task(
                    db,
                    job,
                    phase="cancel_cleanup",
                    approval_id=None,
                    reason="publication cancelled before the Git update",
                )
            sequence = project.delivery_sequence + 1
            _write_project(
                db,
                project,
                accepted_sha=actual_sha,
                delivery_sequence=sequence,
                publishing_attempt=None,
            )
            _save(db, attempt.model_copy(update={"phase": "delivered"}))
            return _save_task(
                db,
                job,
                status=JobStatus.DELIVERED,
                phase="delivered",
                delivery_sha=actual_sha,
                delivery_sequence=sequence,
                approval_id=None,
                cancel_requested=False,
                reason=None,
                finished_at=now(),
            )
