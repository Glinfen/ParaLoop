import subprocess
from pathlib import Path

import pytest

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


def test_shared_part_preserves_compatible_edits_and_refuses_conflicts() -> None:
    from patchloop.project.shared_work import text_merge

    base = "one\n2\n3\n4\n5\n6\nseven\n"
    local = base.replace("one", "first")
    shared = base.replace("seven", "last")
    assert text_merge(base, local, shared) == local.replace("seven", "last")
    assert text_merge(None, None, "new file") == "new file"
    assert text_merge(None, "new file", "new file") == "new file"
    with pytest.raises(ValueError, match="conflict"):
        text_merge(base, local, base.replace("one", "another"))
    with pytest.raises(ValueError, match="conflict"):
        text_merge(None, "local", "peer")


def test_interface_trigger_distinguishes_a_shared_file_from_a_changed_call() -> None:
    from patchloop.project.interfaces import changes, touched

    path = "pkg/core.py"
    base = "class Editor:\n    def edit_file(self, file):\n        return file\n"
    base += "    def other(self):\n        return 1\n"
    assert not changes(path, base, base.replace("return 1", "return 2"))
    assert not changes(path, base, base.replace("self, file", "self, file, flag=None"))
    (change,) = changes(path, base, base.replace("edit_file", "edit_files"))
    assert change.after == "edit_files(self, file)"
    assert touched(change, path, base, base.replace("return file", "return str(file)"))
    assert not touched(change, path, base, base.replace("return 1", "return 2"))
    caller = "from .core import Editor\nEditor().edit_file('a')\n"
    assert touched(change, "pkg/caller.py", caller, caller.replace("'a'", "'b'"))
    unrelated = caller.replace(".core", ".other")
    assert not touched(change, "pkg/caller.py", unrelated, unrelated.replace("'a'", "'b'"))
