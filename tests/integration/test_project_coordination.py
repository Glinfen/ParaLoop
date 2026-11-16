import subprocess
from pathlib import Path

from patchloop.project.conflict_probe import conflict_excerpt
from patchloop.workspace.git import GitAdapter


def test_conflict_probe_distinguishes_shared_path_from_text_conflict() -> None:
    base = b"top\nold\na\nb\nc\nd\nbottom\n"
    left = base.replace(b"old", b"alice")
    right = base.replace(b"bottom", b"bob")
    assert conflict_excerpt(base, left, right) is None
    assert conflict_excerpt(base, left, left) is None
    excerpt = conflict_excerpt(base, left, base.replace(b"old", b"bob"))
    assert excerpt and all(word in excerpt for word in ("alice", "old", "bob"))
    assert "bottom" not in excerpt


def test_conflict_excerpt_bounds_each_side_of_a_large_hunk() -> None:
    excerpt = conflict_excerpt(b"old\n", b"L" * 3000 + b"\n", b"R" * 4000 + b"\n")
    assert excerpt and len(excerpt) < 1400
    assert "common base\nold" in excerpt and excerpt.count("[…]") == 2


def test_custom_or_binary_merge_policy_excludes_text_probe(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitattributes").write_text("*.dat -merge\n*.log merge=union\n")
    git = GitAdapter()
    assert git.uses_text_merge(tmp_path, "code.py")
    assert not git.uses_text_merge(tmp_path, "records.dat")
    assert not git.uses_text_merge(tmp_path, "notes.log")
