"""Real Git adapter boundaries and lossless porcelain parsing."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from paraloop.workspace.git import (
    GitAdapter,
    GitCommandError,
    GitError,
    GitParseError,
    GitTimeout,
    GitUnavailable,
    parse_status,
)


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True).stdout


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    git(tmp_path, "init")
    git(tmp_path, "config", "user.name", "Workspace Test")
    git(tmp_path, "config", "user.email", "workspace@example.test")
    (tmp_path / "tracked.txt").write_text("baseline\n")
    git(tmp_path, "add", "--", "tracked.txt")
    git(tmp_path, "commit", "-m", "baseline")
    return tmp_path


def test_discovery_and_dirty_status(repository: Path) -> None:
    adapter = GitAdapter()
    child = repository / "child"
    child.mkdir()
    assert adapter.discover(child) == adapter.discover(repository)
    assert not adapter.status(repository).dirty
    (repository / "tracked.txt").write_text("staged\n")
    git(repository, "add", "tracked.txt")
    (repository / "tracked.txt").write_text("unstaged\n")
    (repository / "new file.txt").write_bytes(b"\0binary")
    states = {item.path: item for item in adapter.status(repository).paths}
    assert states["tracked.txt"].index == "M"
    assert states["tracked.txt"].worktree == "M"
    assert states["new file.txt"].untracked


def test_rename_delete_and_literal_names(repository: Path) -> None:
    git(repository, "mv", "tracked.txt", "quoted name.txt")
    item = GitAdapter().status(repository).paths[0]
    assert item.original_path == "tracked.txt"
    assert item.path == "quoted name.txt"
    (repository / "quoted name.txt").unlink()
    assert GitAdapter().status(repository).paths[0].worktree == "D"


def test_worktree_gitfile_and_source_isolation(repository: Path, tmp_path: Path) -> None:
    adapter = GitAdapter()
    target = tmp_path / "isolated"
    info = adapter.create_worktree(repository, target, "HEAD")
    assert info.detached
    assert (target / ".git").is_file()
    assert adapter.discover(target).identity == adapter.discover(repository).identity
    assert adapter.discover(target).git_dir != adapter.discover(repository).git_dir
    (target / "tracked.txt").write_text("isolated change")
    assert (repository / "tracked.txt").read_text() == "baseline\n"
    with pytest.raises(GitCommandError):
        adapter.remove_worktree(repository, target)
    (target / "tracked.txt").write_text("baseline\n")
    adapter.remove_worktree(repository, target)
    assert not target.exists()


@pytest.mark.parametrize("branch", ["paraloop/task", "patchloop/task"])
def test_managed_branch_names(repository: Path, branch: str) -> None:
    adapter = GitAdapter()
    target = repository / "isolated"
    info = adapter.create_worktree(repository, target, "HEAD", branch=branch)
    assert info.branch == f"refs/heads/{branch}"
    adapter.remove_worktree(repository, target)


@pytest.mark.parametrize("worktree_config", ["true", "false"])
def test_worktree_with_shared_core_worktree_preserves_source_checkout(
    repository: Path, worktree_config: str
) -> None:
    adapter = GitAdapter()
    target = repository / "isolated"
    git(repository, "config", "core.worktree", str(repository))
    git(repository, "config", "extensions.worktreeConfig", worktree_config)
    config = (repository / ".git" / "config").read_bytes()
    index = (repository / ".git" / "index").read_bytes()
    (repository / "tracked.txt").write_bytes(b"unfinished local change")

    adapter.create_worktree(repository, target, "HEAD")
    assert (repository / "tracked.txt").read_bytes() == b"unfinished local change"
    assert (repository / ".git" / "index").read_bytes() == index
    assert (repository / ".git" / "config").read_bytes() == config
    assert adapter.discover(target).repository_root == target
    assert (target / "tracked.txt").read_text() == "baseline\n"
    assert not adapter.status(target).dirty


@pytest.mark.parametrize(
    "data", [b"garbage\0", b"? foo", b"1 M N...\0", b"2 R. N... 1 1 1 a b R100 x\0"]
)
def test_malformed_porcelain_fails_closed(data: bytes) -> None:
    with pytest.raises(GitParseError):
        parse_status(data)


def test_porcelain_special_paths_and_submodules() -> None:
    state = parse_status(
        b'? "literal"\tline\nname\x00! ignored\x001 .M S.MU 160000 160000 160000 abc def sub\x00'
    )
    assert state.paths[0].path == '"literal"\tline\nname'
    assert state.paths[1].ignored
    assert state.paths[2].submodule == "S.MU"


def test_failures_and_option_injection(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(GitUnavailable):
        GitAdapter(executable="patchloop-no-such-git").status(repository)
    with pytest.raises(GitError):
        GitAdapter().resolve_revision(repository, "--help")
    with pytest.raises(GitCommandError):
        GitAdapter().resolve_revision(repository, "HEAD; echo injected")

    def timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(GitTimeout):
        GitAdapter().status(repository)


def test_nested_repository_is_explicit(repository: Path) -> None:
    nested = repository / "nested"
    nested.mkdir()
    git(nested, "init")
    git(nested, "config", "user.name", "Nested")
    git(nested, "config", "user.email", "nested@example.test")
    git(nested, "commit", "--allow-empty", "-m", "nested")
    assert GitAdapter().discover(nested).identity != GitAdapter().discover(repository).identity


def test_ambient_git_overrides_are_removed(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(repository / "nonexistent"))
    assert not GitAdapter().status(repository).dirty


def test_bounded_workspace_observation_tracks_dirty_detached_and_unborn(repository, tmp_path):
    adapter = GitAdapter()
    initial = adapter.observe_workspace(repository)
    assert initial["availability"] == "available"
    assert initial["staged"] == initial["unstaged"] == initial["conflicts"] == 0
    assert initial["untracked"] is False
    (repository / "tracked.txt").write_text("staged")
    git(repository, "add", "tracked.txt")
    (repository / "tracked.txt").write_text("unstaged")
    (repository / "new.txt").write_text("new")
    dirty = adapter.observe_workspace(repository)
    assert dirty["staged"] == dirty["unstaged"] == 1 and dirty["untracked"] is True
    git(repository, "checkout", "--detach")
    assert adapter.observe_workspace(repository)["branch"] == "(detached)"
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    git(unborn, "init")
    assert adapter.observe_workspace(unborn)["head"] == "unborn"
    assert (
        GitAdapter(executable="missing-patchloop-git").observe_workspace(repository)["staged"]
        == "unknown"
    )


def test_bounded_workspace_observation_never_counts_truncated_status(repository, monkeypatch):
    from paraloop import sandbox_output

    collect = sandbox_output.collect_process_output

    def bounded(*args, **kwargs):
        captured = collect(*args, **kwargs)
        return captured.model_copy(update={"history_capture_incomplete": True})

    monkeypatch.setattr(sandbox_output, "collect_process_output", bounded)
    assert GitAdapter().observe_workspace(repository)["staged"] == "unknown"


def test_bounded_workspace_observation_timeout_and_non_repository_are_unknown(
    tmp_path, monkeypatch
):
    from paraloop import sandbox_output

    # A broken gitdir prevents parent discovery when pytest's base lives in a repo.
    (tmp_path / ".git").write_text("gitdir: missing\n")
    assert GitAdapter().observe_workspace(tmp_path)["availability"] == "unknown"

    def timeout(*args, **kwargs):
        raise sandbox_output.OutputCollectionTimeout()

    monkeypatch.setattr(sandbox_output, "collect_process_output", timeout)
    observed = GitAdapter().observe_workspace(tmp_path)
    assert observed["availability"] == "unknown"
    assert observed["staged"] == observed["untracked"] == "unknown"
