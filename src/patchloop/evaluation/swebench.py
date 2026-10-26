"""SWE-bench preparation contracts; no credentials or model calls on import."""

from __future__ import annotations

import hashlib
import json
import random
import subprocess
from collections import defaultdict
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from patchloop.sandbox import DockerSandbox

DATASET = "princeton-nlp/SWE-bench_Verified"
DATASET_REVISION = "c104f840cc67f8b6eec6f759ebc8b2693d585d4a"
HARNESS_REVISION = "726c5461e2ef52d83cf1ea2107870a8bb3328d57"  # official v4.1.0
ELIGIBLE_REPOS = (
    "astropy/astropy",
    "pydata/xarray",
    "pytest-dev/pytest",
    "sphinx-doc/sphinx",
    "sympy/sympy",
)
SEED = 20260926


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class InstanceLock(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    instance_id: str = Field(pattern=r"^[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+-[0-9]+$")
    repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    base_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    version: str
    problem_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    split: Literal["diagnostic", "holdout"]
    image_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    registry_size_bytes: int | None = Field(default=None, gt=0)

    @property
    def image(self) -> str:
        identifier = self.instance_id.lower().replace("__", "_1776_")
        return f"swebench/sweb.eval.x86_64.{identifier}:latest"

    @property
    def image_reference(self) -> str:
        if self.image_digest is None:
            raise ValueError("image digest must be pinned before server execution")
        return self.image.removesuffix(":latest") + "@" + self.image_digest


class SuiteLock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["patchloop.swebench.v1"] = "patchloop.swebench.v1"
    dataset: str = DATASET
    dataset_revision: str = DATASET_REVISION
    parquet_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    harness_revision: str = HARNESS_REVISION
    seed: int = SEED
    selection: str = "sorted IDs, seeded shuffle per repo; first 4 diagnostic, next 6 holdout"
    eligibility: str = (
        "Five Python repositories with pytest-compatible public tests; excludes Django's "
        "custom test runner and other repositories. This is not a representative full-score sample."
    )
    smoke_ids: list[str]
    instances: list[InstanceLock]

    @model_validator(mode="after")
    def validate_splits(self) -> SuiteLock:
        ids = [item.instance_id for item in self.instances]
        diagnostic = {i.instance_id for i in self.instances if i.split == "diagnostic"}
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate instance IDs")
        if len(diagnostic) != 20 or len(ids) != 50:
            raise ValueError("expected 20 diagnostic and 30 held-out instances")
        if len(set(self.smoke_ids)) != 3 or not set(self.smoke_ids) <= diagnostic:
            raise ValueError("smoke must contain three distinct diagnostic IDs")
        return self

    def selected(self, stage: str, *, allow_holdout: bool = False) -> list[InstanceLock]:
        if stage == "smoke":
            by_id = {i.instance_id: i for i in self.instances}
            return [by_id[i] for i in self.smoke_ids]
        if stage == "diagnostic":
            return [i for i in self.instances if i.split == "diagnostic"]
        if stage == "holdout" and allow_holdout:
            return [i for i in self.instances if i.split == "holdout"]
        raise ValueError("holdout is reserved; this runner supports only smoke/diagnostic")


def select_suite(rows: list[dict[str, Any]], parquet_sha256: str) -> SuiteLock:
    """Select without examining gold patches, test targets, or issue difficulty."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["repo"] in ELIGIBLE_REPOS:
            groups[row["repo"]].append(row)
    instances = []
    for repo in ELIGIBLE_REPOS:
        candidates = sorted(groups[repo], key=lambda row: row["instance_id"])
        if len(candidates) < 10:
            raise ValueError(f"not enough instances for {repo}")
        random.Random(f"{SEED}:{repo}").shuffle(candidates)
        for index, row in enumerate(candidates[:10]):
            instances.append(
                InstanceLock(
                    instance_id=row["instance_id"],
                    repo=repo,
                    base_commit=row["base_commit"],
                    version=row["version"],
                    problem_sha256=hashlib.sha256(row["problem_statement"].encode()).hexdigest(),
                    split="diagnostic" if index < 4 else "holdout",
                )
            )
    # Three different repositories; no task-success or gold information used.
    smoke_repos = ("pytest-dev/pytest", "sphinx-doc/sphinx", "sympy/sympy")
    smoke = [next(i.instance_id for i in instances if i.repo == repo) for repo in smoke_repos]
    return SuiteLock(parquet_sha256=parquet_sha256, smoke_ids=smoke, instances=instances)


def public_problem(
    instance: InstanceLock,
    row: dict[str, Any],
    command_execution_policy: str = "restricted_v1",
) -> str:
    for key in ("instance_id", "repo", "base_commit", "version"):
        if row.get(key) != getattr(instance, key):
            raise ValueError(f"dataset identity mismatch: {key}")
    problem = row["problem_statement"]
    if not isinstance(problem, str):
        raise ValueError("problem statement must be text")
    if hashlib.sha256(problem.encode()).hexdigest() != instance.problem_sha256:
        raise ValueError("problem statement changed")
    command_help = (
        "Use run_command for sandboxed argv commands, including small reproductions. "
        if command_execution_policy == "sandboxed_argv_v1"
        else ""
    )
    return (
        "Fix the following repository issue. Inspect the code, make the smallest appropriate "
        "change, and run focused existing or newly written public tests with run_tests. "
        + command_help
        + "Dependencies are already installed. Network access and dependency installation are "
        "unavailable. Do not modify .git or .patchloop. Finish with a concise report.\n\n" + problem
    )


class SWEBenchSandbox(DockerSandbox):
    """Keep managed Docker isolation; also mount the same workspace at editable-install path."""

    command_root = "/testbed"

    def _sandbox_arguments(self, repository: Path, workdir: str | None = None) -> list[str]:
        arguments = super()._sandbox_arguments(repository, workdir)
        arguments.extend(
            [
                "--mount",
                f"type=bind,source={repository.resolve()},target=/testbed,bind-recursive=disabled",
                "--env",
                "PATH=/opt/miniconda3/envs/testbed/bin:/opt/miniconda3/bin:/usr/local/bin:/usr/bin:/bin",
                "--env",
                "PYTHONPATH=/opt/patchloop-test-tools:/testbed",
                "--env",
                "PYTHONDONTWRITEBYTECODE=1",
                "--env",
                "HOME=/tmp",
                "--env",
                "MPLCONFIGDIR=/tmp/matplotlib",
            ]
        )
        return arguments


def verify_base_checkout(workspace: Path, base_commit: str) -> None:
    """Allow empty image-build commits, but reject changed source trees or tracked files."""
    trees = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}", f"{base_commit}^{{tree}}"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.splitlines()
    if len(trees) != 2 or trees[0] != trees[1]:
        raise ValueError("official image base_commit tree mismatch")
    subprocess.run(
        ["git", "diff", "--exit-code", base_commit, "--"],
        cwd=workspace,
        check=True,
        capture_output=True,
        timeout=30,
    )


def export_patch(workspace: Path) -> str:
    """Use Git's actual final tree, including new files and deletions; exclude runtime state."""

    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", *args], cwd=workspace, check=True, capture_output=True, timeout=60
        ).stdout

    git("add", "-A", "--", ".", ":(exclude).patchloop", ":(exclude).patchloop/**")
    return git("diff", "--cached", "--binary", "HEAD", "--", ".").decode("utf-8")


def official_outcome(report: dict[str, Any] | None, instance_id: str, patch: str) -> str:
    if not patch.strip():
        return "empty_patch"
    if report is None or instance_id not in report:
        return "evaluation_error"
    result = report[instance_id]
    if not result.get("patch_successfully_applied", False):
        return "patch_apply_failed"
    return "resolved" if result.get("resolved") is True else "unresolved"


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


class EvaluationBudgetError(ValueError):
    pass


class EvaluationBudgetLedger:
    """Share a conservative spend ceiling across serial smoke/diagnostic runs.

    A crash keeps its reservation outstanding. Unknown usage blocks further calls;
    neither a new run ID nor restarting the process resets the authorized budget.
    """

    def __init__(
        self,
        path: Path,
        limit_usd: float,
        *,
        currency: Literal["USD", "CNY"] = "USD",
        allow_unknown: bool = False,
        crash_safe_lock: bool = False,
    ) -> None:
        self.path = path
        self.limit = Decimal(str(limit_usd))
        if currency not in {"USD", "CNY"}:
            raise ValueError("unsupported ledger currency")
        self.currency = currency
        self.allow_unknown = allow_unknown
        self.crash_safe_lock = crash_safe_lock
        self.limit_key = f"limit_{currency.lower()}"
        self.cap_key = f"cap_{currency.lower()}"
        self.cost_key = f"cost_{currency.lower()}"
        if not self.limit.is_finite() or self.limit <= 0:
            raise ValueError("invalid evaluation budget")
        if self.crash_safe_lock:
            from patchloop.evaluation.locking import reject_legacy_lock

            reject_legacy_lock(self.path.with_suffix(self.path.suffix + ".lock"))

    @contextmanager
    def _transaction(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(self.path.suffix + ".lock")
        with ExitStack() as stack:
            if self.crash_safe_lock:
                from patchloop.evaluation.locking import exclusive_process_lock

                stack.enter_context(
                    exclusive_process_lock(
                        self.path.with_suffix(self.path.suffix + ".guard"), legacy_path=lock
                    )
                )
            else:
                lock.open("x").close()
                stack.callback(lock.unlink)
            data = (
                json.loads(self.path.read_text())
                if self.path.exists()
                else {self.limit_key: str(self.limit), "entries": {}}
            )
            if self.limit_key not in data or Decimal(str(data[self.limit_key])) != self.limit:
                raise EvaluationBudgetError("evaluation budget differs from existing ledger")
            yield data
            write_json(self.path, data)

    def reserve(self, identity: str, cap_usd: float) -> None:
        cap = Decimal(str(cap_usd))
        if not cap.is_finite() or cap <= 0:
            raise ValueError("invalid task budget")
        with self._transaction() as data:
            entries = data["entries"]
            allowed = {"settled", "unknown"} if self.allow_unknown else {"settled"}
            if identity in entries or any(e["state"] not in allowed for e in entries.values()):
                raise EvaluationBudgetError(
                    "outstanding or duplicate request budget; audit before continuing"
                )
            spent = sum(
                (
                    Decimal(e[self.cap_key] if e["state"] == "unknown" else e[self.cost_key])
                    for e in entries.values()
                ),
                Decimal(0),
            )
            if spent + cap > self.limit:
                raise EvaluationBudgetError("remaining evaluation budget cannot cover the task cap")
            entries[identity] = {"state": "reserved", self.cap_key: str(cap)}

    def settle(self, identity: str, cost_usd: float, *, usage_known: bool) -> None:
        with self._transaction() as data:
            entry = data["entries"][identity]
            if entry["state"] != "reserved":
                raise ValueError("request budget is not reserved")
            cost = Decimal(str(cost_usd))
            if not cost.is_finite() or cost < 0 or cost > Decimal(entry[self.cap_key]):
                raise ValueError("reported cost is outside the reserved budget")
            entry.update(state="settled" if usage_known else "unknown")
            entry[self.cost_key] = str(cost)
