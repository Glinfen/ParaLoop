"""Public behavior examples and their immutable worker provenance."""

from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from patchloop.execution.policy import (
    PolicyNormalizationError,
    ResourceKind,
    ResourceSelector,
    digest,
    normalize_command,
)

BehaviorPolicy = Literal["off", "worker_v1"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
Entry = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
LocalStatus = Literal["passed", "failed", "unverified"]
BehaviorTestKind = Literal["python", "go", "js", "node", "script"]
RETRY_DECLARATION = (
    "Correct the field and call declare_behavior_check again. Run a changed command first."
)


def replay_restriction(argv: tuple[str, ...]) -> str | None:
    try:
        normalize_command(list(argv))
    except PolicyNormalizationError as exc:
        name = (
            PurePosixPath(argv[0].replace("\\", "/")).name.casefold().removesuffix(".exe")
            if argv
            else ""
        )
        if name in {"sh", "bash", "cmd", "pwsh", "powershell"}:
            return (
                "Shell-wrapped commands cannot be registered for automatic replay. "
                "Run the target test with its direct test runner."
            )
        if name in {"npm", "npx", "yarn", "pnpm", "uv", "poetry", "conda"}:
            return (
                f"The {name} launcher cannot be registered for automatic replay. "
                "Run the installed test runner directly on the target test."
            )
        return f"Automatic replay does not accept this command ({exc}). Use a direct test runner."
    return None


class BehaviorModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BehaviorExample(BehaviorModel):
    requirement: Text = Field(description="Quote a literal excerpt of the user's requirement.")
    entries: tuple[Entry, ...] = Field(
        min_length=1, max_length=8, description="Public entry names exercised by this test."
    )
    expected: Text = Field(description="Caller-visible result asserted by the test.")
    test_path: str = Field(
        min_length=1,
        max_length=512,
        description="Exact repository-relative test file containing the assertion.",
    )
    command: tuple[Annotated[str, StringConstraints(max_length=4096)], ...] = Field(
        default_factory=tuple,
        min_length=1,
        max_length=128,
        exclude_if=lambda v: not v,
        description="Optional exact argv of a direct test runner.",
    )
    workdir: str = Field(default=".", description="Same repository-relative cwd as the test run.")
    joint_entry: Entry | None = Field(
        default=None, description="Integration workers only. Copy the requested shared entry."
    )

    @field_validator("entries")
    @classmethod
    def unique_entries(cls, keys: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(set(keys)))

    @field_validator("test_path", "workdir")
    @classmethod
    def relative_path(cls, value: str, info: ValidationInfo) -> str:
        if value == ".":
            if info.field_name == "test_path":
                raise ValueError("select an exact test file relative to the repository")
            return value
        path = ResourceSelector(kind=ResourceKind.PATH, value=value).value
        parts = PurePosixPath(path).parts
        if path != value or any(p.casefold() in {".git", ".patchloop"} for p in parts):
            raise ValueError("use a canonical path relative to the repository")
        return path

    @field_validator("command")
    @classmethod
    def direct_invocation(cls, argv: tuple[str, ...]) -> tuple[str, ...]:
        if reason := replay_restriction(argv):
            raise ValueError(reason)
        return argv

    @model_validator(mode="after")
    def check_joint_entry(self) -> BehaviorExample:
        if self.joint_entry and self.joint_entry not in self.entries:
            raise ValueError("include the shared public entry in entries")
        return self


class DeclareBehavior(BehaviorModel):
    """Supply an example or a concrete blocker."""

    run_ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        exclude_if=lambda v: v is None,
        description="Command call ID or history reference. Defaults to this task's latest run.",
    )
    example: BehaviorExample | None = Field(
        default=None, description="Hand off a test already run in this task after the last edit."
    )
    blocked_reason: Text | None = Field(
        default=None,
        description="Concrete remaining blocker if the behavior cannot be tested after correction.",
    )

    @model_validator(mode="after")
    def one_kind(self) -> DeclareBehavior:
        if bool(self.example) == bool(self.blocked_reason):
            raise ValueError("supply either an example or the concrete blocking reason")
        if self.run_ref and (not self.example or self.example.command):
            raise ValueError("use run_ref with an example and omit command")
        return self


class BehaviorObservation(BehaviorModel):
    status: LocalStatus
    test_kind: BehaviorTestKind | None = None
    detail: str = Field(max_length=1000)
    call_id: str | None = None
    test_digest: str | None = None
    effective_command: tuple[str, ...] = ()
    participants: tuple[str, ...] = ()


class BehaviorDeclaration(BehaviorModel):
    request: DeclareBehavior
    observation: BehaviorObservation


class BehaviorGap(BehaviorModel):
    """Historical evidence for a candidate with no eligible replay of this behavior."""

    reason: str
    local_status: LocalStatus = "unverified"
    test_path: str | None = None
    call_id: str | None = None
    command: tuple[str, ...] = ()
    workdir: str | None = None
    environment_blocked: bool = False


class BehaviorSource(BehaviorModel):
    owner: str
    revision: str
    example: BehaviorExample
    observation: BehaviorObservation

    @model_validator(mode="after")
    def require_bound_command(self) -> BehaviorSource:
        if not self.example.command:
            raise ValueError("a replay source requires a bound worker command")
        return self

    @property
    def identity(self) -> str:
        return digest(self.model_dump(mode="json"))

    @property
    def command(self) -> tuple[str, ...]:
        return self.observation.effective_command or self.example.command


def test_digest(data: bytes) -> str:
    # Git normalizes tracked text when the checkout uses CRLF.
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def shared_entries(sources: tuple[BehaviorSource, ...]) -> dict[str, tuple[str, ...]]:
    owners: dict[str, set[str]] = {}
    for source in sources:
        if not source.example.joint_entry:
            for entry in source.example.entries:
                owners.setdefault(entry, set()).add(source.owner)
    return {key: tuple(sorted(ids)) for key, ids in owners.items() if len(ids) > 1}


def missing_joint(sources: tuple[BehaviorSource, ...]) -> dict[str, tuple[str, ...]]:
    covered = {(s.example.joint_entry, s.observation.participants) for s in sources}
    return {k: ids for k, ids in shared_entries(sources).items() if (k, ids) not in covered}
