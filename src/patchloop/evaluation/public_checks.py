"""Explicit public commands, using the existing test tool and Agent sandbox."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from patchloop.domain import ToolCall
from patchloop.evaluation.swebench import InstanceLock
from patchloop.sandbox import CommandSandbox
from patchloop.tools.base import PermissionLevel, ToolContext
from patchloop.tools.execute import RunTestsInput, RunTestsTool
from patchloop.tools.gateway import ToolGateway, ToolPolicy
from patchloop.verification import command_kind


class PublicCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    argv: list[str] = Field(min_length=1)
    timeout_seconds: float = Field(gt=0, le=300)


class PublicCheckEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance_id: str
    repo: str
    base_commit: str
    source_paths: list[str] = Field(min_length=1)
    collection: PublicCommand | None = None
    smoke: PublicCommand | None = None

    @model_validator(mode="after")
    def check_commands(self) -> PublicCheckEntry:
        if self.collection is None and self.smoke is None:
            raise ValueError("collection or smoke is required")
        for label, check in (("collection", self.collection), ("test", self.smoke)):
            if check is not None:
                request = RunTestsInput(command=check.argv, timeout_seconds=check.timeout_seconds)
                normalized = RunTestsTool._normalize_command(request.command, None)
                if command_kind("run_tests", normalized) != label:
                    raise ValueError(f"public {label} command has the wrong command kind")
        for path in self.source_paths:
            posix, windows = PurePosixPath(path), PureWindowsPath(path)
            if (
                not path
                or posix.is_absolute()
                or windows.drive
                or windows.root
                or ".." in posix.parts
                or ".." in windows.parts
            ):
                raise ValueError("public source path must stay in the checkout")
            parts = path.replace("\\", "/").lower().split("/")
            if not (
                parts[-1].startswith(("readme", "contributing", "test"))
                or parts[0] in {".github", ".circleci", "tests", "testing", "ci"}
                or parts[-1] in {"tox.ini", "pytest.ini", "pyproject.toml", ".travis.yml"}
            ):
                raise ValueError("source must be public project/test/CI documentation")
        return self


class PublicChecks(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1]
    entries: list[PublicCheckEntry]

    @model_validator(mode="after")
    def unique_instances(self) -> PublicChecks:
        ids = [entry.instance_id for entry in self.entries]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate public check instance")
        return self

    def bind(self, instances: list[InstanceLock]) -> None:
        locked = {item.instance_id: item for item in instances}
        for entry in self.entries:
            instance = locked.get(entry.instance_id)
            if (
                instance is None
                or instance.repo != entry.repo
                or instance.base_commit != entry.base_commit
            ):
                raise ValueError("public check instance/repo/base_commit mismatch")

    def entry_for(self, instance_id: str) -> PublicCheckEntry | None:
        return next((entry for entry in self.entries if entry.instance_id == instance_id), None)

    def archive(self) -> dict[str, Any]:
        content = self.model_dump(mode="json")
        digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        return {"content": content, "sha256": digest}


def public_sources(entry: PublicCheckEntry, workspace: Path) -> list[dict[str, str]]:
    """Read public files from the base checkout exported by prepare_workspace."""
    # prepare_workspace verifies the official base tree, then creates a clean Git
    # repository. The upstream commit object no longer exists in that exported repo.
    sources = []
    for path in entry.source_paths:
        path = path.replace("\\", "/")
        content = subprocess.run(
            ["git", "show", f"HEAD:{path}"],
            cwd=workspace,
            check=True,
            capture_output=True,
            timeout=30,
        ).stdout
        sources.append(
            {
                "path": path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "declared_base_commit": entry.base_commit,
            }
        )
    return sources


def run_public_checks(
    entry: PublicCheckEntry | None,
    workspace: Path,
    sandbox: CommandSandbox,
) -> dict[str, Any]:
    # Probe is always preserved, even when no collection/smoke commands were configured.
    gateway = ToolGateway(
        ToolContext(workspace, sandbox),
        [RunTestsTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.EXECUTE}), require_plan_for_mutations=False),
    )
    report: dict[str, Any] = {
        "public_checks": "not_configured" if entry is None else "unknown",
        "blocked": False,
        "checks": [],
        "sources": [] if entry is None else public_sources(entry, workspace),
    }
    commands = [
        ("probe", PublicCommand(argv=["python", "-m", "pytest", "--version"], timeout_seconds=60))
    ]
    if entry is not None:
        commands += [
            (name, value)
            for name, value in (("collection", entry.collection), ("smoke", entry.smoke))
            if value is not None
        ]
    for name, check in commands:
        gateway.context.requires_replan = False
        result = gateway.execute(
            "public-preflight",
            ToolCall(
                name="run_tests",
                arguments={
                    "command": check.argv,
                    "timeout_seconds": check.timeout_seconds,
                    "max_output_chars": 4000,
                },
            ),
        )
        fact = result.validation
        assert fact is not None
        report["checks"].append({"name": name, "validation": fact.model_dump(mode="json")})
        baseline_failure = name == "smoke" and fact.termination == "exited" and fact.exit_code == 1
        if baseline_failure:
            report["public_checks"] = "baseline_check_failed"
        elif fact.command_outcome != "succeeded":
            report["blocked"] = True
            report["public_checks"] = (
                "collection_failed" if name == "collection" else "check_failed"
            )
            break
    if entry is not None and not report["blocked"] and report["public_checks"] == "unknown":
        report["public_checks"] = (
            "declared_checks_succeeded"
            if entry.collection and entry.smoke
            else "configured_checks_succeeded"
        )
    return report
