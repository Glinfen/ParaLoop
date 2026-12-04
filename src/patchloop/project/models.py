"""Frozen project inputs and the durable development/ delivery boundary."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from patchloop.domain import TaskBudget, TaskExecutionConfig
from patchloop.execution.policy import ResourceKind, ResourceSelector, digest, normalize_command
from patchloop.project.behavior_models import (
    BehaviorDeclaration,
    BehaviorGap,
    BehaviorPolicy,
    BehaviorSource,
)
from patchloop.security import SecretRedactor
from patchloop.workspace.models import VerificationRecord


def now() -> datetime:
    return datetime.now(UTC)


def identifier() -> str:
    return uuid4().hex


class ProjectConflict(RuntimeError):
    pass


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Checks(FrozenModel):
    checks: tuple[tuple[str, ...], ...] = Field(default=(), max_length=64)
    check_paths: tuple[str, ...] = Field(default=(), max_length=128, exclude_if=lambda v: not v)

    @field_validator("check_paths")
    @classmethod
    def validate_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(ResourceSelector(kind=ResourceKind.PATH, value=p).value for p in paths)
        )

    @field_validator("checks")
    @classmethod
    def validate_commands(cls, value: tuple[tuple[str, ...], ...]) -> tuple[tuple[str, ...], ...]:
        for argv in value:
            normalize_command(list(argv))
            if len(argv) > 128 or any(len(arg) > 8192 for arg in argv):
                raise ValueError("check argv exceeds the input limit")
        return value


class JointCheck(FrozenModel):
    with_session: str = Field(min_length=1, max_length=160)
    command: tuple[str, ...]
    check_paths: tuple[str, ...] = Field(default=(), max_length=128, exclude_if=lambda v: not v)

    @field_validator("command")
    @classmethod
    def validate_command(cls, argv: tuple[str, ...]) -> tuple[str, ...]:
        return Checks.validate_commands((argv,))[0]

    @field_validator("check_paths")
    @classmethod
    def validate_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        return Checks.validate_paths(paths)


class IntentScope(FrozenModel):
    kind: Literal["symbol", "api", "schema", "contract"]
    key: str = Field(min_length=1, max_length=512)
    operation: Literal["add", "extend", "modify", "remove", "rename", "replace", "migrate"]

    @field_validator("key")
    @classmethod
    def qualified_key(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("scope key is empty")
        return value.strip()

    @property
    def target(self) -> tuple[str, str]:
        return self.kind, self.key


def _unique_scopes(scopes: tuple[IntentScope, ...]) -> tuple[IntentScope, ...]:
    if len({s.target for s in scopes}) != len(scopes):
        raise ValueError("declare each scope target once")
    return tuple(sorted(scopes, key=lambda s: s.target))


ScopeDeclarations = Annotated[
    tuple[IntentScope, ...], Field(max_length=16), AfterValidator(_unique_scopes)
]


class TaskSpec(Checks):
    goal: str = Field(min_length=1, max_length=16000)
    plan_text: str | None = Field(default=None, max_length=64000)
    joint_checks: tuple[JointCheck, ...] = Field(
        default=(), max_length=16, exclude_if=lambda v: not v
    )
    scopes: ScopeDeclarations = Field(default=(), exclude_if=lambda v: not v)

    @field_validator("goal")
    @classmethod
    def meaningful_goal(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty project task goal")
        return value

    def prompt(self) -> str:
        sections = [self.goal]
        if self.plan_text:
            sections.append(self.plan_text)
        if self.checks:
            sections.append(
                "Requested checks (argv)\n" + json.dumps(self.checks, ensure_ascii=False)
            )
        if self.scopes:
            sections.append(
                "User-declared targets\n"
                + json.dumps([s.model_dump() for s in self.scopes], ensure_ascii=False)
            )
        if self.joint_checks:
            sections.append(
                "Acceptance on the integrated candidate once both sessions are present\n"
                + json.dumps([c.model_dump() for c in self.joint_checks], ensure_ascii=False)
            )
        return "\n\n".join(sections)


def check_snapshot(model: BaseModel) -> None:
    payload = model.model_dump(mode="json")
    if SecretRedactor().redact(payload) != payload:
        raise ValueError("project inputs contain credential material")


class ProjectStatus(StrEnum):
    INITIALIZING = "initializing"
    WAITING = "waiting_for_approval"
    ACTIVE = "active"
    CHECK_FAILED = "initial_check_failed"
    ENVIRONMENT_ERROR = "environment_error"
    ATTENTION = "needs_attention"


class JobStatus(StrEnum):
    QUEUED = "queued"
    DEVELOPING = "developing"
    FREEZING = "freezing"
    WAITING = "waiting_for_approval"
    READY = "ready_to_integrate"
    INTEGRATING = "integrating"
    REWORK = "rework"
    DELIVERED = "delivered"
    FAILED = "development_failed"
    CANCELLED = "cancelled"
    ENVIRONMENT_ERROR = "environment_error"
    ATTENTION = "needs_attention"


RECEIPT_MODES = ("receipt_optional_v1", "receipt_required_v1")
WORK_SHARING_MODES = ("shared_work_v1", *RECEIPT_MODES)
WorkerLimit = Annotated[int, Field(strict=True, ge=1, le=sys.maxsize)]
CoordinationMode = Literal[
    "off",
    "intent_advisory_v1",
    "directed_v1",
    "peer_notes_v1",
    "shared_work_v1",
    "receipt_optional_v1",
    "receipt_required_v1",
]


class Project(FrozenModel):
    id: str = Field(default_factory=identifier)
    identity: str
    repository: Path
    common_dir: Path
    base_selector: str = "HEAD"
    initial_sha: str
    checks: Checks
    execution: TaskExecutionConfig
    task_budget: TaskBudget | None = Field(default=None, exclude_if=lambda v: v is None)
    coordination: CoordinationMode = "off"
    behavior_acceptance: BehaviorPolicy = Field(default="off", exclude_if=lambda v: v == "off")
    max_workers: WorkerLimit = 8
    env_file: Path | None
    policy_fingerprint: str
    config_digest: str
    status: ProjectStatus = ProjectStatus.INITIALIZING
    phase: str = "source"
    source_id: str | None = None
    accepted_sha: str | None = None
    delivery_sequence: int = 0
    publishing_attempt: str | None = None
    verification_ids: tuple[str, ...] = ()
    approval_id: str | None = None
    reason: str | None = None
    version: int = 1
    created_at: datetime = Field(default_factory=now)

    @property
    def ref(self) -> str:
        return f"refs/patchloop/projects/{self.id}/integrated"

    @property
    def session_id(self) -> str:
        return "project-source-" + self.id

    @property
    def maintenance_id(self) -> str:
        return "workspace-maintenance-source-" + self.id

    @property
    def verification_task_id(self) -> str:
        return "workspace-maintenance-init-" + self.id


class UserTurnRef(FrozenModel):
    id: str
    sequence: int
    content_digest: str


class FrozenUserInput(FrozenModel):
    input_digest: str
    consumed_sequence: int
    turns: tuple[UserTurnRef, ...]


class WorkerTestRun(FrozenModel):
    call_id: str
    command_display: str
    workdir: str | None
    outcome: str
    exit_code: int | None


class WorkerTestHandoff(FrozenModel):
    """The worker's interpretation and local observations, for the coordinator to read."""

    source_revision: str
    worker_note: str
    test_files: tuple[str, ...]
    local_runs: tuple[WorkerTestRun, ...]


class ArtifactManifest(FrozenModel):
    """The approved inputs to freezing, independent of the worker's moving HEAD."""

    checked_base: str
    behaviors: tuple[BehaviorDeclaration, ...] = Field(default=(), exclude_if=lambda v: not v)
    behavior_gap: BehaviorGap | None = Field(default=None, exclude_if=lambda v: v is None)
    paths: dict[str, str | None]
    excluded_paths: tuple[str, ...] = ()
    verification_ids: tuple[str, ...] = ()
    plan_id: str | None = None
    user_input: FrozenUserInput | None = Field(default=None, exclude_if=lambda v: v is None)
    test_handoff: WorkerTestHandoff | None = Field(default=None, exclude_if=lambda v: v is None)

    def behavior_revision(self, start: str | None, artifact: str) -> str:
        if self.paths:
            return artifact
        if start is None:
            raise ValueError("a no-change worker requires its original checkout")
        return start

    def matches_commit_verification(self, verification_id: str | None) -> bool:
        if verification_id is None:
            return not self.verification_ids
        return verification_id in self.verification_ids


class ProjectTask(FrozenModel):
    id: str = Field(default_factory=identifier)
    project_id: str
    request_id: str
    sequence: int
    spec: TaskSpec
    input_digest: str
    status: JobStatus = JobStatus.QUEUED
    phase: str = "workspace"
    start_sha: str | None = None
    checks_source_sha: str | None = None
    ready_sequence: int | None = None
    artifact_sha: str | None = None
    manifest: ArtifactManifest | None = None
    delivery_sha: str | None = None
    delivery_sequence: int | None = None
    integration_id: str | None = None
    repair_job_id: str | None = None
    repair_for: str | None = None
    repair_origin: str | None = None
    approval_id: str | None = None
    reason: str | None = None
    cancel_requested: bool = False
    version: int = 1
    created_at: datetime = Field(default_factory=now)
    started_at: datetime | None = None
    updated_at: datetime = Field(default_factory=now)
    finished_at: datetime | None = None

    @property
    def live_development(self) -> bool:
        return (
            not self.repair_for
            and not self.cancel_requested
            and self.start_sha is not None
            and self.phase == "development"
            and self.status in (JobStatus.DEVELOPING, JobStatus.WAITING)
        )

    @property
    def session_id(self) -> str:
        return "project-worker-" + self.id

    @property
    def runtime_id(self) -> str:
        return "project-dev-" + self.id

    @property
    def maintenance_id(self) -> str:
        return "workspace-maintenance-" + self.id

    @property
    def freeze_id(self) -> str:
        return "workspace-maintenance-freeze-" + self.id

    @property
    def check_session_id(self) -> str:
        return "project-check-" + self.id

    @property
    def check_open_id(self) -> str:
        return "workspace-maintenance-open-" + self.id

    @property
    def check_task_id(self) -> str:
        return "workspace-maintenance-check-" + self.id

    @property
    def execution_ids(self) -> tuple[str, ...]:
        return (
            self.maintenance_id,
            self.runtime_id,
            self.freeze_id,
            self.check_open_id,
            self.check_task_id,
            *(
                (
                    "workspace-maintenance-stage-" + self.integration_id,
                    "workspace-maintenance-verify-" + self.integration_id,
                )
                if self.integration_id
                else ()
            ),
        )

    @property
    def input_ref(self) -> str:
        return f"refs/patchloop/projects/{self.project_id}/inputs/{self.id}"


class Dispatcher(FrozenModel):
    project_id: str
    owner: str
    generation: int


@dataclass(frozen=True)
class Declaration:
    scope: IntentScope
    source: str
    revision: str


def effective_declarations(
    job: ProjectTask, updates: Iterable[tuple[str, tuple[IntentScope, ...]]]
) -> dict[tuple[str, str], Declaration]:
    current: dict[tuple[str, str], Declaration] = {}
    for call_id, scopes in updates:
        # A replacement only changes the revision of targets that actually changed.
        previous, current = current, {}
        for scope in scopes:
            prior = previous.get(scope.target)
            current[scope.target] = (
                prior if prior and prior.scope == scope else Declaration(scope, "worker", call_id)
            )
    current.update({s.target: Declaration(s, "user", job.input_digest) for s in job.spec.scopes})
    return current


class CheckSource(FrozenModel):
    owner: str
    revision: str
    commands: tuple[tuple[str, ...], ...]
    paths: tuple[str, ...] = ()
    joint_checks: tuple[JointCheck, ...] = Field(default=(), exclude_if=lambda v: not v)
    single_commands: tuple[tuple[str, ...], ...] = Field(default=(), exclude_if=lambda v: not v)

    @property
    def individual_commands(self) -> tuple[tuple[str, ...], ...]:
        return self.single_commands if self.joint_checks else self.commands

    @classmethod
    def for_candidate(cls, job: ProjectTask, sessions: set[str], initial_sha: str) -> CheckSource:
        due = tuple(check for check in job.spec.joint_checks if check.with_session in sessions)
        commands = job.spec.checks
        paths = job.spec.check_paths
        if due:
            commands = tuple(dict.fromkeys((*commands, *(c.command for c in due))))
            paths = tuple(dict.fromkeys((*paths, *(p for c in due for p in c.check_paths))))
        return cls(
            owner=job.id,
            revision=job.checks_source_sha or job.start_sha or initial_sha,
            commands=commands,
            paths=paths,
            joint_checks=due,
            single_commands=job.spec.checks if due else (),
        )


class IntegrationAttempt(FrozenModel):
    id: str = Field(default_factory=identifier)
    job_id: str
    behaviors: tuple[BehaviorSource, ...] = Field(default=(), exclude_if=lambda v: not v)
    behavior_gaps: dict[str, BehaviorGap] = Field(default_factory=dict, exclude_if=lambda v: not v)
    failed_behavior: str | None = Field(default=None, exclude_if=lambda v: v is None)
    expected_sha: str
    expected_sequence: int
    artifact_sha: str
    config_digest: str
    sources: tuple[CheckSource, ...]
    candidate_sha: str | None = None
    phase: str = "candidate"
    conflicts: tuple[str, ...] = ()
    failure_kind: str | None = None
    failed_command: tuple[str, ...] | None = None
    reason: str | None = None
    verification_ids: tuple[str, ...] = ()
    checks_digest: str | None = None
    state_digest: str | None = None
    publication_id: str | None = None
    receipted_publication: bool = False
    reproduction_of: str | None = None
    repair_task_id: str | None = None
    repair_of: str | None = None
    repair_sha: str | None = None
    dispatcher: Dispatcher

    @property
    def session_id(self) -> str:
        return "project-candidate-" + self.id

    @property
    def open_id(self) -> str:
        return "workspace-maintenance-stage-" + self.id

    @property
    def task_id(self) -> str:
        return "workspace-maintenance-verify-" + self.id

    @property
    def commands(self) -> tuple[tuple[str, ...], ...]:
        single = (argv for s in self.sources for argv in s.individual_commands)
        joint = (check.command for s in self.sources for check in s.joint_checks)
        return tuple(dict.fromkeys((*single, *joint)))

    @property
    def verification_plan(self) -> tuple[tuple[tuple[str, ...], BehaviorSource | None], ...]:
        return (
            *((argv, None) for argv in self.commands),
            *((s.command, s) for s in self.behaviors),
        )

    def publication(self, project: Project) -> dict[str, object]:
        prefix = project.ref.rsplit("/", 1)[0]
        return {
            "publication_id": self.publication_id,
            "attempt_id": self.id,
            "ref": project.ref,
            "old": self.expected_sha,
            "new": self.candidate_sha,
            "delivery_sequence": self.expected_sequence,
            "checks_digest": self.checks_digest,
            **(
                {
                    "receipt": f"{prefix}/publications/{self.publication_id}",
                    "cancel_receipt": f"{prefix}/cancelled/{self.publication_id}",
                }
                if self.receipted_publication
                else {}
            ),
        }

    def evidence_digest(self, records: list[VerificationRecord]) -> str:
        return digest(
            {
                "candidate": self.candidate_sha,
                "base": self.expected_sha,
                "delivery_sequence": self.expected_sequence,
                "config": self.config_digest,
                "sources": [s.model_dump(mode="json") for s in self.sources],
                **(
                    {"behaviors": [s.model_dump(mode="json") for s in self.behaviors]}
                    if self.behaviors
                    else {}
                ),
                "receipts": [r.model_dump(mode="json") for r in records],
                **(
                    {"repair_of": self.repair_of, "repair_sha": self.repair_sha}
                    if self.repair_of
                    else {}
                ),
            }
        )
