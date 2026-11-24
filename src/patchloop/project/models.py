"""Frozen project inputs and the durable development/ delivery boundary."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from patchloop.domain import TaskExecutionConfig
from patchloop.execution.policy import ResourceKind, ResourceSelector, digest, normalize_command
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
    checks: tuple[tuple[str, ...], ...] = Field(min_length=1, max_length=64)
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


class TaskSpec(Checks):
    goal: str = Field(min_length=1, max_length=16000)
    plan_text: str | None = Field(default=None, max_length=64000)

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
        sections.append("Requested checks (argv)\n" + json.dumps(self.checks, ensure_ascii=False))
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
CoordinationMode = Literal[
    "off",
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
    coordination: CoordinationMode = "off"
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


class ArtifactManifest(FrozenModel):
    """The approved inputs to freezing, independent of the worker's moving HEAD."""

    checked_base: str
    paths: dict[str, str | None]
    excluded_paths: tuple[str, ...] = ()
    verification_ids: tuple[str, ...] = ()
    plan_id: str | None = None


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


class CheckSource(FrozenModel):
    owner: str
    revision: str
    commands: tuple[tuple[str, ...], ...]
    paths: tuple[str, ...] = ()


class IntegrationAttempt(FrozenModel):
    id: str = Field(default_factory=identifier)
    job_id: str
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
        return tuple(dict.fromkeys(argv for source in self.sources for argv in source.commands))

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
                "receipts": [r.model_dump(mode="json") for r in records],
                **(
                    {"repair_of": self.repair_of, "repair_sha": self.repair_sha}
                    if self.repair_of
                    else {}
                ),
            }
        )
