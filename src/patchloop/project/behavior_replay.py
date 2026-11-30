"""Replay an immutable test against candidate code without editing the candidate."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from patchloop.project.behavior import frozen_test, test_kind
from patchloop.project.behavior_models import BehaviorSource, test_digest
from patchloop.workspace.git import GitAdapter
from patchloop.workspace.ownership import VerificationChangedWorkspace, is_run_output, safe_path


def _input_state(root: Path, paths: set[str]) -> dict[str, tuple[int, str]]:
    directories = {p.as_posix() for name in paths for p in PurePosixPath(name).parents}
    state = {}
    for directory, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if relative not in paths and relative not in directories:
                if name in dirs:
                    dirs.remove(name)
                continue
            mode = path.lstat().st_mode
            if path.is_symlink() or path.is_junction():
                if name in dirs:
                    dirs.remove(name)
                state[relative] = (mode, os.readlink(path))
            elif stat.S_ISREG(mode):
                with path.open("rb") as stream:
                    state[relative] = (mode, hashlib.file_digest(stream, "sha256").hexdigest())
    return state


@contextmanager
def verification_view(
    root: Path, git: GitAdapter, source: BehaviorSource, scratch: Path
) -> Iterator[tuple[Path, str]]:
    case = source.example
    original = frozen_test(git, root, source)
    kind = test_kind(case, original)
    if kind != source.observation.test_kind:
        raise ValueError("test runner differs from the registered worker invocation")
    current = safe_path(root, case.test_path)
    if (
        current.is_file()
        and current.stat().st_size <= 1024 * 1024
        and test_digest(current.read_bytes()) == source.observation.test_digest
    ):
        yield root, kind
        return
    # Materialize the checked-out candidate index, then restore just the worker's test.
    # No shared Git metadata or dirty worktree is exposed to the temporary replay.
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="behavior-", dir=scratch) as temp:
        view = Path(temp)
        git.export_index(root, view)
        target = safe_path(view, case.test_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_dir():
            raise ValueError("frozen test path is a directory in the candidate")
        target.write_bytes(original)
        inputs = set(git.tracked_paths(root)) | {case.test_path}
        before = _input_state(view, inputs)
        git_dir = git.discover(root).git_dir
        yield view, kind
        created = git.command_untracked_paths(root, git_dir, view) - inputs
        if any(not is_run_output(name) for name in created) or _input_state(view, inputs) != before:
            raise VerificationChangedWorkspace("verification changed its private candidate inputs")
