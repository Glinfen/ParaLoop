"""Read-only three-way probes over two confirmed, policy-readable worker edits."""

from __future__ import annotations

import base64
import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from patchloop.execution.models import EffectStatus
from patchloop.execution.policy import digest
from patchloop.project.models import Project, ProjectTask
from patchloop.project.rework import readable_evidence_paths
from patchloop.project.service import ProjectService
from patchloop.workspace.models import ChangeRecord, OwnershipKind, WorkspaceHandle, WorkspaceStatus
from patchloop.workspace.ownership import file_state, safe_path
from patchloop.workspace.service import WorkspaceService

MAX_FILE = 256 * 1024


def conflict_excerpt(base: bytes, left: bytes, right: bytes) -> str | None:
    """Run Git's text merge on immutable copies. Never touch an index or worktree."""
    if left in (right, base) or right == base:
        return None
    with TemporaryDirectory(prefix="patchloop-merge-") as scratch:
        for name, value in (("left", left), ("base", base), ("right", right)):
            (Path(scratch) / name).write_bytes(value)
        result = subprocess.run(
            [
                "git",
                "merge-file",
                "-p",
                "--diff3",
                "--marker-size=17",
                "-L",
                "first writer",
                "-L",
                "common base",
                "-L",
                "later writer",
                "--",
                "left",
                "base",
                "right",
            ],
            cwd=scratch,
            capture_output=True,
            timeout=5,
            check=False,
        )
    if not 1 <= result.returncode <= 127:
        return None
    lines = result.stdout.decode("utf-8").splitlines()
    markers = [
        "<" * 17 + " first writer",
        "|" * 17 + " common base",
        "=" * 17,
        ">" * 17 + " later writer",
    ]
    bounds = []
    for marker in markers:
        try:
            bounds.append(lines.index(marker, bounds[-1] + 1 if bounds else 0))
        except ValueError:
            return None
    parts = []
    for label, start, end in zip(
        ("first writer", "common base", "later writer"), bounds[:-1], bounds[1:], strict=True
    ):
        segment = "\n".join(lines[start + 1 : end])
        if len(segment) > 600:
            segment = segment[:360] + "\n[…]\n" + segment[-200:]
        parts.append(label + "\n" + segment)
    return "\n".join(parts)


@dataclass(frozen=True)
class WorkerEdits:
    job: ProjectTask
    workspace: WorkspaceHandle
    changes: dict[str, ChangeRecord]


@dataclass(frozen=True)
class Conflict:
    issue: str
    version: str
    path: str
    first: ProjectTask
    later: ProjectTask
    excerpt: str
    first_digest: str
    later_digest: str


class ConflictProbe:
    def __init__(self, service: ProjectService, project: Project):
        self.service = service
        self.project = project
        self.workspace = WorkspaceService(service.store)
        self.cache: dict[str, str | None] = {}

    def edits(self, job: ProjectTask) -> WorkerEdits | None:
        handles = self.service.store.list_workspaces(job.session_id)
        if len(handles) != 1:
            return None
        handle = handles[0]
        if not (
            handle.managed_worktree
            and handle.repository.identity == self.project.identity
            and handle.base_revision == job.start_sha
            and handle.status == WorkspaceStatus.OPEN
        ):
            return None
        changes = {
            c.path: c
            for c in self.service.store.list_changes(handle.id)
            if c.ownership == OwnershipKind.AGENT
            and c.effect_ids
            and c.baseline.kind == "text"
            and c.agent_expected_digest
            and c.current_digest == c.agent_expected_digest
            and c.current_digest != c.baseline.digest
        }
        return WorkerEdits(job, handle, changes)

    def readable(self, left: ProjectTask, right: ProjectTask, paths: set[str]) -> list[str]:
        if not paths:
            return []
        names = tuple(sorted(paths))
        a = readable_evidence_paths(self.service, self.project, left, names)
        b = readable_evidence_paths(self.service, self.project, right, tuple(a))
        return b

    def check(self, left: WorkerEdits, right: WorkerEdits, path: str) -> Conflict | None:
        if left.job.start_sha != right.job.start_sha:
            return None
        # Both participants must have committed their latest recorded edit to this path.
        sides = []
        for worker in (left, right):
            rec = worker.changes[path]
            first = self.service.store.get_effect(rec.effect_ids[0])
            last = (
                first
                if len(rec.effect_ids) == 1
                else self.service.store.get_effect(rec.effect_ids[-1])
            )
            if any(
                e.task_id != worker.job.runtime_id or e.status != EffectStatus.SUCCEEDED
                for e in (first, last)
            ):
                return None
            self.workspace.check_managed_identity(worker.workspace)
            if not self.service.git.uses_text_merge(worker.workspace.effective_root, path):
                return None
            local = safe_path(worker.workspace.effective_root, path)
            if local.stat().st_size > MAX_FILE or len(rec.baseline.content_base64 or "") > 4 * (
                MAX_FILE // 3 + 1
            ):
                return None
            state = file_state(local)
            if state.kind != "text" or state.digest != rec.agent_expected_digest:
                return None
            sides.append((first.updated_at, worker.job.sequence, worker.job, rec, state))
        sides.sort(key=lambda item: (item[0], item[1]))
        (_, _, early, a, sa), (_, _, later, b, sb) = sides
        if a.baseline.content_base64 != b.baseline.content_base64:
            return None
        issue = digest([self.project.id, sorted([early.id, later.id]), path])
        version = digest([issue, early.start_sha, early.id, sa.digest, later.id, sb.digest])
        early_bytes = base64.b64decode(sa.content_base64 or "")
        later_bytes = base64.b64decode(sb.content_base64 or "")
        if version not in self.cache:
            if len(self.cache) >= 128:
                self.cache.clear()
            self.cache[version] = conflict_excerpt(
                base64.b64decode(a.baseline.content_base64 or ""),
                early_bytes,
                later_bytes,
            )
        excerpt = self.cache[version]
        if excerpt is None:
            return None
        return Conflict(
            issue,
            version,
            path,
            early,
            later,
            excerpt,
            hashlib.sha256(early_bytes).hexdigest(),
            hashlib.sha256(later_bytes).hexdigest(),
        )
