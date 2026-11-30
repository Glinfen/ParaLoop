"""Project admission, FIFO claims and generation-fenced transitions in the runtime DB."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from patchloop import locking
from patchloop.execution.policy import digest
from patchloop.project.models import (
    Declaration,
    Dispatcher,
    FrozenUserInput,
    IntentScope,
    JobStatus,
    Project,
    ProjectConflict,
    ProjectStatus,
    ProjectTask,
    ScopeDeclarations,
    TaskSpec,
    UserTurnRef,
    WorkerLimit,
    check_snapshot,
    effective_declarations,
    now,
)
from patchloop.sqlite_support import connect, connect_write


def register_session_locks(db: sqlite3.Connection, database: Path) -> None:
    db.create_function(
        "session_locked",
        1,
        lambda session: locking.occupied(locking.session_path(database, session)),
    )


_scope_list: TypeAdapter[tuple[IntentScope, ...]] = TypeAdapter(ScopeDeclarations)


def _job_intents(db: sqlite3.Connection, job: ProjectTask) -> dict[tuple[str, str], Declaration]:
    rows = db.execute(
        "SELECT call_id,json_extract(call_json,'$.arguments.scopes') FROM tool_calls "
        "WHERE task_id=? AND json_extract(call_json,'$.name') "
        "IN ('rewrite_todo_list','update_plan') AND json_type(call_json,'$.arguments.scopes') "
        "= 'array' "
        "AND json_extract(result_json,'$.success')=1 "
        "ORDER BY rowid",
        (job.runtime_id,),
    )
    return effective_declarations(
        job, ((key, _scope_list.validate_json(scopes)) for key, scopes in rows)
    )


def expired_project_observation(db: sqlite3.Connection, task_id: str, event_id: str) -> bool:
    """Revalidate advisory input inside the same transaction that admits it to the checkpoint."""
    row = db.execute(
        "SELECT type,json_extract(payload_json,'$.data') FROM session_events "
        "WHERE id=? AND task_id=? "
        "AND type IN ('project/intent_advisory','project/text_advisory')",
        (event_id, task_id),
    ).fetchone()
    if row is None:
        return False
    data = json.loads(row[1])
    if row[0] == "project/text_advisory":
        return not all(_job(db, data[side]).live_development for side in ("first", "later"))
    target = data["target_kind"], data["key"]
    for frozen in data["declarations"]:
        job = _job(db, frozen["task"])
        if not job.live_development:
            return True
        current = _job_intents(db, job).get(target)
        if not current or (current.scope.operation, current.source, current.revision) != (
            frozen["operation"],
            frozen["source"],
            frozen["revision"],
        ):
            return True
    return False


def _project(db: sqlite3.Connection, project_id: str) -> Project:
    row = db.execute("SELECT payload_json FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown project: {project_id}")
    return Project.model_validate_json(row[0])


def _save_project(db: sqlite3.Connection, project: Project, **changes: Any) -> Project:
    updated = project.model_copy(update={**changes, "version": project.version + 1})
    result = db.execute(
        "UPDATE projects SET version=?,payload_json=? WHERE id=? AND version=?",
        (updated.version, updated.model_dump_json(), project.id, project.version),
    )
    if result.rowcount != 1:
        raise ProjectConflict("project changed concurrently")
    return updated


def _tasks(db: sqlite3.Connection, project_id: str) -> list[ProjectTask]:
    return [
        ProjectTask.model_validate_json(r[0])
        for r in db.execute(
            "SELECT payload_json FROM project_tasks WHERE project_id=? AND sequence>0 "
            "ORDER BY sequence",
            (project_id,),
        )
    ]


def _insert_task(db: sqlite3.Connection, job: ProjectTask) -> None:
    db.execute(
        "INSERT INTO project_tasks(id,project_id,request_id,sequence,session_id,status,"
        "version,payload_json) VALUES(?,?,?,?,?,?,?,?)",
        (
            job.id,
            job.project_id,
            job.request_id,
            job.sequence,
            job.session_id,
            job.status,
            job.version,
            job.model_dump_json(),
        ),
    )


def _job(db: sqlite3.Connection, job_id: str) -> ProjectTask:
    row = db.execute("SELECT payload_json FROM project_tasks WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise KeyError(f"unknown project task: {job_id}")
    return ProjectTask.model_validate_json(row[0])


def _worker_sessions(job: ProjectTask) -> dict[str, tuple[str, ...]]:
    return {
        job.session_id: (job.maintenance_id, job.runtime_id, job.freeze_id),
        job.check_session_id: (job.check_open_id, job.check_task_id),
    }


def _unsettled(db: sqlite3.Connection, task_ids: list[str]) -> bool:
    return (
        db.execute(
            """
        WITH ids AS (SELECT value FROM json_each(?))
        SELECT 1 FROM control_requests WHERE task_id IN ids
          AND status IN ('requested','acknowledged','cleanup_failed')
        UNION ALL SELECT 1 FROM effects WHERE task_id IN ids AND status IN ('unknown','executing')
        UNION ALL SELECT 1 FROM tasks WHERE id IN ids AND runtime_condition='recovery_required'
        UNION ALL SELECT 1 FROM managed_commands c JOIN executions e ON c.execution_id=e.id
          WHERE e.task_id IN ids AND c.status IN ('running','cleanup_failed')
        UNION ALL SELECT 1 FROM provider_requests r
          JOIN provider_attempts a ON a.provider_request_id=r.id
          WHERE r.task_id IN ids AND r.status='pending'
            AND (a.status='running' OR json_extract(a.payload_json,'$.request_sent') IS NOT 0)
        LIMIT 1
        """,
            (json.dumps(task_ids),),
        ).fetchone()
        is not None
    )


def _save_task(db: sqlite3.Connection, job: ProjectTask, **changes: Any) -> ProjectTask:
    updated = job.model_copy(update={**changes, "version": job.version + 1, "updated_at": now()})
    result = db.execute(
        "UPDATE project_tasks SET status=?, version=?, payload_json=?, cancel_requested=?, "
        "approval_id=? WHERE id=? AND version=?",
        (
            updated.status,
            updated.version,
            updated.model_dump_json(),
            updated.cancel_requested,
            updated.approval_id,
            job.id,
            job.version,
        ),
    )
    if result.rowcount != 1:
        raise ProjectConflict("project task changed")
    if updated.repair_for:
        parent = _job(db, updated.repair_for)
        if parent.phase == "rework" and not parent.cancel_requested:
            status = {
                JobStatus.READY: JobStatus.READY,
                JobStatus.WAITING: JobStatus.WAITING,
                JobStatus.FAILED: JobStatus.ATTENTION,
                JobStatus.ATTENTION: JobStatus.ATTENTION,
                JobStatus.CANCELLED: JobStatus.ATTENTION,
                JobStatus.ENVIRONMENT_ERROR: JobStatus.ENVIRONMENT_ERROR,
            }.get(updated.status, JobStatus.REWORK)
            phase = "awaiting_integration" if status == JobStatus.READY else "rework"
            if (status, phase, updated.approval_id, updated.reason) != (
                parent.status,
                parent.phase,
                parent.approval_id,
                parent.reason,
            ):
                _save_task(
                    db,
                    parent,
                    status=status,
                    phase=phase,
                    approval_id=updated.approval_id,
                    reason=updated.reason,
                    ready_sequence=updated.ready_sequence or parent.ready_sequence,
                )
    return updated


def project_for_session(db: sqlite3.Connection, session_id: str | None) -> Project | None:
    if session_id is None:
        return None
    row = db.execute(
        "SELECT id FROM projects WHERE session_id=? UNION ALL "
        "SELECT project_id FROM project_tasks WHERE session_id=? OR id=? UNION ALL "
        "SELECT j.project_id FROM project_integration_attempts i JOIN project_tasks j "
        "ON j.id=i.project_task_id WHERE i.id=?",
        (session_id, session_id, _check_job_id(session_id), _candidate_id(session_id)),
    ).fetchone()
    return _project(db, row[0]) if row else None


def _check_job_id(session_id: str) -> str | None:
    return (
        session_id.removeprefix("project-check-")
        if session_id.startswith("project-check-")
        else None
    )


def _candidate_id(session_id: str) -> str | None:
    return (
        session_id.removeprefix("project-candidate-")
        if session_id.startswith("project-candidate-")
        else None
    )


def _session_job(db: sqlite3.Connection, session_id: str) -> ProjectTask | None:
    row = db.execute(
        "SELECT payload_json FROM project_tasks WHERE session_id=? OR id=? UNION ALL "
        "SELECT j.payload_json FROM project_integration_attempts i JOIN project_tasks j "
        "ON j.id=i.project_task_id WHERE i.id=?",
        (session_id, _check_job_id(session_id), _candidate_id(session_id)),
    ).fetchone()
    return ProjectTask.model_validate_json(row[0]) if row else None


def guard_task_start(
    db: sqlite3.Connection, session_id: str, task_id: str, *, existing_effect: bool = False
) -> None:
    job = _session_job(db, session_id)
    if not job:
        return
    candidate = _candidate_id(session_id)
    if candidate:
        if (
            candidate == job.integration_id
            and not job.cancel_requested
            and job.status == JobStatus.INTEGRATING
            and task_id
            in (
                "workspace-maintenance-stage-" + candidate,
                "workspace-maintenance-verify-" + candidate,
            )
        ):
            return
        if (
            job.status == JobStatus.DELIVERED
            and task_id.startswith("workspace-maintenance-")
            and task_id not in job.execution_ids
        ):
            return
        raise ProjectConflict("candidate maintenance is no longer eligible to start")
    if task_id not in job.execution_ids:
        return
    if task_id in (job.maintenance_id, job.runtime_id):
        eligible = session_id == job.session_id and job.status == JobStatus.DEVELOPING
        if existing_effect and task_id == job.runtime_id and session_id == job.session_id:
            eligible |= job.phase in ("development", "runtime_control") and job.status in (
                JobStatus.WAITING,
                JobStatus.ATTENTION,
                JobStatus.ENVIRONMENT_ERROR,
            )
    else:
        expected_session = job.session_id if task_id == job.freeze_id else job.check_session_id
        eligible = session_id == expected_session and job.status == JobStatus.FREEZING
    if not eligible or job.cancel_requested:
        raise ProjectConflict("project task is no longer eligible to start")


def _fence(db: sqlite3.Connection, lease: Dispatcher) -> None:
    valid = db.execute(
        "SELECT 1 FROM project_dispatchers WHERE project_id=? AND owner=? "
        "AND generation=? AND expires_at>?",
        (lease.project_id, lease.owner, lease.generation, time.time()),
    ).fetchone()
    if not valid:
        raise ProjectConflict("project dispatcher lease expired or was replaced")


class ProjectStore:
    def __init__(self, path: Path):
        self.path = path

    def register(self, intent: Project) -> Project:
        with connect_write(self.path) as db:
            row = db.execute(
                "SELECT id FROM projects WHERE identity=?", (intent.identity,)
            ).fetchone()
            if row:
                existing = _project(db, row[0])
                if existing.config_digest != intent.config_digest:
                    raise ProjectConflict(
                        f"repository already has project {existing.id} with different inputs"
                    )
                return existing
            db.execute(
                "INSERT INTO projects(id,identity,session_id,version,payload_json) "
                "VALUES(?,?,?,?,?)",
                (
                    intent.id,
                    intent.identity,
                    intent.session_id,
                    intent.version,
                    intent.model_dump_json(),
                ),
            )
            return intent

    def get(self, project_id: str) -> Project:
        with connect(self.path) as db:
            return _project(db, project_id)

    def for_repository(self, identity: str) -> Project | None:
        with connect(self.path) as db:
            row = db.execute("SELECT id FROM projects WHERE identity=?", (identity,)).fetchone()
            return _project(db, row[0]) if row else None

    def for_session(self, session_id: str | None) -> Project | None:
        if session_id is None:
            return None
        with connect(self.path) as db:
            return project_for_session(db, session_id)

    def task_for_session(self, session_id: str) -> ProjectTask | None:
        with connect(self.path) as db:
            return _session_job(db, session_id)

    def admitted_text_conflicts(self, task_id: str) -> dict[str, int]:
        """Return the model step at which each file conflict was admitted."""
        with connect(self.path) as db:
            rows = db.execute(
                "SELECT json_extract(e.payload_json,'$.data.issue'), "
                "json_extract(a.payload_json,'$.data.step') FROM session_events a "
                "JOIN session_events e ON e.id=json_extract(a.payload_json,'$.data.event_id') "
                "WHERE a.task_id=? AND a.type='input/admitted' AND e.task_id=a.task_id "
                "AND e.type='project/text_advisory' "
                "AND json_type(e.payload_json,'$.data.issue')='text'",
                (task_id,),
            )
            return {issue: step for issue, step in rows}

    def update_project(self, project: Project, **changes: Any) -> Project:
        if changes.keys() - {
            "status",
            "phase",
            "source_id",
            "accepted_sha",
            "verification_ids",
            "approval_id",
            "reason",
        }:
            raise ProjectConflict("project inputs are immutable")
        with connect_write(self.path) as db:
            return _save_project(db, project, **changes)

    def submit(self, project_id: str, request_id: str, spec: TaskSpec) -> ProjectTask:
        if not re.fullmatch(r"[\w.:-]{1,128}", request_id):
            raise ValueError("invalid project request id")
        check_snapshot(spec)
        fingerprint = digest(spec.model_dump(mode="json"))
        with connect_write(self.path) as db:
            project = _project(db, project_id)
            row = db.execute(
                "SELECT payload_json FROM project_tasks WHERE project_id=? AND request_id=?",
                (project_id, request_id),
            ).fetchone()
            if row:
                job = ProjectTask.model_validate_json(row[0])
                if job.input_digest != fingerprint:
                    raise ProjectConflict("request id already has different frozen input")
                return job
            if project.status != ProjectStatus.ACTIVE:
                raise ProjectConflict("project has no active verified base")
            for peer in {check.with_session for check in spec.joint_checks}:
                if not db.execute(
                    "SELECT 1 FROM project_tasks "
                    "WHERE project_id=? AND session_id=? AND sequence>0",
                    (project_id, peer),
                ).fetchone():
                    raise ValueError(
                        f"joint check requires an earlier original session in this project: {peer}"
                    )
            seq = db.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 FROM project_tasks WHERE project_id=?",
                (project_id,),
            ).fetchone()[0]
            job = ProjectTask(
                project_id=project_id,
                request_id=request_id,
                sequence=seq,
                spec=spec,
                input_digest=fingerprint,
                checks_source_sha=project.accepted_sha,
            )
            _insert_task(db, job)
            return job

    def tasks(self, project_id: str) -> list[ProjectTask]:
        with connect(self.path) as db:
            return _tasks(db, project_id)

    def earlier_pending_tasks(self, job: ProjectTask, limit: int) -> list[ProjectTask]:
        with connect(self.path) as db:
            rows = db.execute(
                "SELECT payload_json FROM project_tasks WHERE project_id=? AND sequence>0 "
                "AND sequence<? AND cancel_requested=0 AND status IN "
                "('queued','developing','waiting_for_approval','freezing','ready_to_integrate',"
                "'integrating','rework') AND json_extract(payload_json,'$.repair_for') IS NULL "
                "ORDER BY sequence DESC LIMIT ?",
                (job.project_id, job.sequence, limit),
            )
            return [ProjectTask.model_validate_json(row[0]) for row in rows]

    def freeze_user_input(self, job: ProjectTask) -> FrozenUserInput:
        with connect(self.path) as db:
            db.execute("BEGIN")
            checkpoint = db.execute(
                "SELECT json_extract(payload_json,'$.consumed_input_sequence') "
                "FROM checkpoints WHERE task_id=?",
                (job.runtime_id,),
            ).fetchone()
            consumed = int(checkpoint[0] or 0) if checkpoint else 0
            turns = tuple(
                UserTurnRef(id=turn_id, sequence=sequence, content_digest=digest(content))
                for turn_id, sequence, content in db.execute(
                    "SELECT id,sequence,json_extract(payload_json,'$.content') FROM turns "
                    "WHERE task_id=? AND session_id=? "
                    "AND json_extract(payload_json,'$.role')='user' "
                    "ORDER BY sequence",
                    (job.runtime_id, job.session_id),
                )
            )
        unseen = [turn.id for turn in turns if turn.sequence > consumed]
        if unseen:
            raise ValueError("accepted user input has no consumption receipt: " + ", ".join(unseen))
        return FrozenUserInput(
            input_digest=job.input_digest, consumed_sequence=consumed, turns=turns
        )

    def live_intents(
        self, project_id: str, receiver: str
    ) -> dict[str, dict[tuple[str, str], Declaration]]:
        """Only committed successful plan replacements and original, live workers participate."""
        with connect(self.path) as db:
            db.execute("BEGIN")
            rows = db.execute(
                "SELECT payload_json FROM project_tasks WHERE project_id=? AND sequence>0 "
                "AND cancel_requested=0 AND status IN (?,?) ORDER BY id",
                (project_id, JobStatus.DEVELOPING, JobStatus.WAITING),
            )
            jobs = [
                j for row in rows if (j := ProjectTask.model_validate_json(row[0])).live_development
            ]
            if len(jobs) < 2 or not any(j.id == receiver for j in jobs):
                return {}
            return {job.id: _job_intents(db, job) for job in jobs}

    def snapshot(self, project_id: str) -> tuple[Project, list[ProjectTask]]:
        with connect(self.path) as db:
            db.execute("BEGIN")
            return _project(db, project_id), _tasks(db, project_id)

    def task(self, project_id: str, task_id: str) -> ProjectTask:
        with connect(self.path) as db:
            row = db.execute(
                "SELECT payload_json FROM project_tasks WHERE project_id=? AND id=?",
                (project_id, task_id),
            ).fetchone()
            if not row:
                raise KeyError(f"unknown project task: {task_id}")
            return ProjectTask.model_validate_json(row[0])

    def cancelling(self, project_id: str) -> list[ProjectTask]:
        with connect(self.path) as db:
            return [
                ProjectTask.model_validate_json(r[0])
                for r in db.execute(
                    "SELECT payload_json FROM project_tasks WHERE project_id=? "
                    "AND cancel_requested=1 AND status!='cancelled'",
                    (project_id,),
                )
            ]

    def externally_finished(self, project_id: str) -> list[ProjectTask]:
        with connect(self.path) as db:
            return [
                ProjectTask.model_validate_json(r[0])
                for r in db.execute(
                    "SELECT j.payload_json FROM project_tasks j JOIN tasks t "
                    "ON t.id='project-dev-'||j.id WHERE j.project_id=? "
                    "AND ((j.status='waiting_for_approval' "
                    "AND json_extract(j.payload_json,'$.phase') "
                    "NOT IN ('freeze','integration','rework')) "
                    "OR (j.status='needs_attention' "
                    "AND json_extract(j.payload_json,'$.phase')='runtime_control')) "
                    "AND j.cancel_requested=0 AND t.runtime_condition!='recovery_required' "
                    "AND t.status IN ('completed','cancelled','failed')",
                    (project_id,),
                )
            ]

    def cancel(self, job: ProjectTask) -> ProjectTask:
        with connect_write(self.path) as db:
            row = db.execute(
                "SELECT payload_json FROM project_tasks WHERE project_id=? AND id=?",
                (job.project_id, job.id),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown project task: {job.id}")
            job = ProjectTask.model_validate_json(row[0])
            if (
                job.status in {JobStatus.DELIVERED, JobStatus.CANCELLED, JobStatus.FAILED}
                or job.cancel_requested
            ):
                return job
            changes: dict[str, Any] = {"cancel_requested": True, "reason": "cancellation requested"}
            if job.status == JobStatus.QUEUED:
                changes.update(status=JobStatus.CANCELLED, finished_at=now())
            job = _save_task(db, job, **changes)
            if job.repair_job_id:
                repair = _job(db, job.repair_job_id)
                if repair.status != JobStatus.READY:
                    _save_task(db, repair, cancel_requested=True)
            return job

    def execution_scope(self, job: ProjectTask) -> dict[str, tuple[str, ...]]:
        """All workers and candidates, including superseded attempts retained for audit."""
        with connect(self.path) as db:
            jobs = [job]
            if job.repair_job_id:
                jobs.append(_job(db, job.repair_job_id))
            result = {}
            for worker in jobs:
                result.update(_worker_sessions(worker))
            for row in db.execute(
                "SELECT id FROM project_integration_attempts WHERE project_task_id=?", (job.id,)
            ):
                key = row[0]
                result["project-candidate-" + key] = (
                    "workspace-maintenance-stage-" + key,
                    "workspace-maintenance-verify-" + key,
                )
            return result

    def cleanup_unresolved(self, job: ProjectTask) -> bool:
        ids = [key for keys in self.execution_scope(job).values() for key in keys]
        with connect(self.path) as db:
            return _unsettled(db, ids)

    def acquire(
        self, project_id: str, owner: str, ttl: float, *, max_workers: int | None = None
    ) -> Dispatcher:
        with connect_write(self.path) as db:
            project = _project(db, project_id)
            row = db.execute(
                "SELECT generation,expires_at FROM project_dispatchers WHERE project_id=?",
                (project_id,),
            ).fetchone()
            if row and row[1] > time.time():
                raise ProjectConflict("another dispatcher holds this project")
            if max_workers is not None:
                limit = TypeAdapter(WorkerLimit).validate_python(max_workers)
                if limit != project.max_workers:
                    _save_project(db, project, max_workers=limit)
            generation = row[0] + 1 if row else 1
            db.execute(
                "INSERT OR REPLACE INTO project_dispatchers VALUES(?,?,?,?)",
                (project_id, owner, generation, time.time() + ttl),
            )
            # A new run may resume a previously allocated repair after the environment
            # has been fixed. Reuse its session, approvals, and frozen start point.
            repairs = db.execute(
                "SELECT payload_json FROM project_tasks WHERE project_id=? "
                "AND sequence<0 AND cancel_requested=0 AND status='environment_error'",
                (project_id,),
            ).fetchall()
            for row in repairs:
                repair = ProjectTask.model_validate_json(row[0])
                ids = [tid for tids in _worker_sessions(repair).values() for tid in tids]
                if not _unsettled(db, ids):
                    status = JobStatus.FREEZING if repair.phase == "freeze" else JobStatus.QUEUED
                    _save_task(db, repair, status=status, reason=None)
            return Dispatcher(project_id=project_id, owner=owner, generation=generation)

    def renew(self, lease: Dispatcher, ttl: float) -> None:
        with connect_write(self.path) as db:
            _fence(db, lease)
            db.execute(
                "UPDATE project_dispatchers SET expires_at=? WHERE project_id=?",
                (time.time() + ttl, lease.project_id),
            )

    def assert_current(self, lease: Dispatcher) -> None:
        with connect(self.path) as db:
            _fence(db, lease)

    def release(self, lease: Dispatcher) -> None:
        with connect_write(self.path) as db:
            db.execute(
                "UPDATE project_dispatchers SET expires_at=0 WHERE project_id=? "
                "AND owner=? AND generation=?",
                (lease.project_id, lease.owner, lease.generation),
            )

    def claim(self, lease: Dispatcher, excluded: set[str]) -> ProjectTask | None:
        with connect_write(self.path) as db:
            register_session_locks(db, self.path)
            _fence(db, lease)
            project = _project(db, lease.project_id)
            if project.status != ProjectStatus.ACTIVE or not project.accepted_sha:
                raise ProjectConflict("project has no active verified base")
            row = db.execute(
                """
                WITH excluded(id) AS (SELECT value FROM json_each(:excluded)),
                live AS (
                    SELECT DISTINCT j.id FROM executions e JOIN project_tasks j
                      ON j.session_id=e.session_id
                    WHERE j.project_id=:project AND (e.lease_expires_at>:now OR
                        (e.lease_expires_at IS NULL AND session_locked(e.session_id)))
                      AND e.task_id IN ('project-dev-'||j.id,'workspace-maintenance-'||j.id)
                      AND e.status IN ('claimed','running','waiting_for_approval','paused')
                ), occupied AS (
                    SELECT id FROM live UNION
                    SELECT id FROM project_tasks
                    WHERE project_id=:project AND status='developing'
                ), running AS (
                    -- During takeover some old reservations have no live worker. Resume them
                    -- only as live executions and this dispatcher's in-flight work leave room.
                    SELECT id FROM live UNION
                    SELECT id FROM occupied WHERE id IN (SELECT id FROM excluded)
                )
                SELECT j.payload_json FROM project_tasks j
                LEFT JOIN approvals a ON a.id=j.approval_id
                WHERE j.project_id=:project AND j.cancel_requested=0
                  AND (j.status IN ('queued','developing')
                       OR (j.status='waiting_for_approval' AND a.status!='pending'
                           AND json_extract(j.payload_json,'$.phase')
                               NOT IN ('freeze','integration','rework')))
                  AND j.id NOT IN (SELECT id FROM excluded)
                  AND j.id NOT IN (SELECT id FROM live)
                  AND ((SELECT COUNT(*) FROM occupied) < :max_workers OR
                       (j.status='developing' AND (SELECT COUNT(*) FROM running) < :max_workers))
                ORDER BY j.sequence LIMIT 1
                """,
                {
                    "project": project.id,
                    "now": now().isoformat(),
                    "excluded": json.dumps(sorted(excluded)),
                    "max_workers": project.max_workers,
                },
            ).fetchone()
            if row is None:
                return None
            job = ProjectTask.model_validate_json(row[0])
            return _save_task(
                db,
                job,
                status=JobStatus.DEVELOPING,
                start_sha=job.start_sha or project.accepted_sha,
                started_at=job.started_at or now(),
                reason=None,
            )

    def claim_freeze(self, lease: Dispatcher) -> ProjectTask | None:
        with connect_write(self.path) as db:
            register_session_locks(db, self.path)
            _fence(db, lease)
            row = db.execute(
                """
                SELECT j.payload_json FROM project_tasks j
                LEFT JOIN approvals a ON a.id=j.approval_id
                WHERE j.project_id=? AND j.cancel_requested=0
                  AND (j.status='freezing' OR
                       (j.status='ready_to_integrate'
                        AND json_extract(j.payload_json,'$.artifact_sha') IS NULL) OR
                       (j.status='waiting_for_approval'
                        AND json_extract(j.payload_json,'$.phase')='freeze'
                        AND a.status!='pending'))
                  AND NOT EXISTS (SELECT 1 FROM executions e
                        WHERE e.session_id IN (j.session_id,'project-check-'||j.id)
                          AND (e.lease_expires_at>? OR
                               (e.lease_expires_at IS NULL AND session_locked(e.session_id)))
                          AND e.status IN ('claimed','running','waiting_for_approval','paused'))
                ORDER BY j.sequence LIMIT 1
                """,
                (lease.project_id, now().isoformat()),
            ).fetchone()
            if not row:
                return None
            job = ProjectTask.model_validate_json(row[0])
            return _save_task(db, job, status=JobStatus.FREEZING, phase="freeze")

    def transition(self, lease: Dispatcher, job: ProjectTask, **changes: Any) -> ProjectTask:
        if changes.get("status") == JobStatus.DELIVERED:
            raise ProjectConflict("delivery requires a settled project publication")
        if changes.keys() - {
            "status",
            "phase",
            "reason",
            "approval_id",
            "finished_at",
            "manifest",
            "artifact_sha",
        }:
            raise ProjectConflict("claimed task inputs and start commit are immutable")
        with connect_write(self.path) as db:
            _fence(db, lease)
            if lease.project_id != job.project_id:
                raise ProjectConflict("dispatcher belongs to another project")
            if job.status in (JobStatus.CANCELLED, JobStatus.DELIVERED) or (
                job.cancel_requested
                and changes.get("status") not in (JobStatus.CANCELLED, JobStatus.ATTENTION)
            ):
                raise ProjectConflict("project task is cancelled or already delivered")
            if "manifest" in changes and (job.status != JobStatus.FREEZING or job.artifact_sha):
                raise ProjectConflict("artifact selection is closed")
            if "artifact_sha" in changes or changes.get("status") == JobStatus.READY:
                if (
                    job.status != JobStatus.FREEZING
                    or changes.get("status") != JobStatus.READY
                    or not changes.get("artifact_sha")
                    or job.cancel_requested
                    or job.manifest is None
                    or len(job.manifest.verification_ids) != len(set(job.spec.checks))
                ):
                    raise ProjectConflict("artifact has no eligible freeze")
                if not job.manifest.paths:
                    checked_base = (
                        job.start_sha
                        if job.repair_for
                        else _project(db, job.project_id).accepted_sha
                    )
                    if (
                        checked_base != changes["artifact_sha"]
                        or checked_base != job.manifest.checked_base
                    ):
                        raise ValueError(
                            "accepted project version changed during no-change verification"
                        )
                changes["ready_sequence"] = assign_ready_sequences(db, job.project_id) + 1
            return _save_task(db, job, **changes)


def assign_ready_sequences(db: sqlite3.Connection, project_id: str) -> int:
    last = db.execute(
        "SELECT COALESCE(MAX(json_extract(payload_json,'$.ready_sequence')),0) "
        "FROM project_tasks WHERE project_id=?",
        (project_id,),
    ).fetchone()[0]
    # TASK-04 databases recorded freeze completion time before a ready counter existed.
    rows = db.execute(
        "SELECT payload_json FROM project_tasks WHERE project_id=? AND status='ready_to_integrate' "
        "AND json_extract(payload_json,'$.artifact_sha') IS NOT NULL "
        "AND json_extract(payload_json,'$.ready_sequence') IS NULL "
        "ORDER BY json_extract(payload_json,'$.finished_at'),sequence",
        (project_id,),
    ).fetchall()
    for row in rows:
        last += 1
        _save_task(db, ProjectTask.model_validate_json(row[0]), ready_sequence=last)
    return int(last)
