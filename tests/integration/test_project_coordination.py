import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from patchloop.project.conflict_probe import Conflict, WorkerEdits, conflict_excerpt
from patchloop.project.coordination import (
    TextConflictReminder,
    enable_scope_schemas,
    intent_conflict,
)
from patchloop.project.models import (
    IntentScope,
    JointCheck,
    ProjectTask,
    TaskSpec,
    effective_declarations,
)
from patchloop.tools.plan import RewriteTodoListTool, UpdatePlanTool
from patchloop.workspace.git import GitAdapter


@pytest.mark.parametrize(
    ("left", "right", "key", "rule"),
    [
        ("rename", "extend", "billing.Report::render", "may_break_existing_use"),
        ("remove", "migrate", "billing.Report::render", "divergent_rewrite"),
        ("modify", "add", "billing.Report::render", None),
        ("remove", "replace", "admin.Report::render", None),
        ("remove", "modify", "billing.Report::Render", None),
    ],
)
def test_intent_rules_match_exact_qualified_targets_symmetrically(left, right, key, rule) -> None:
    a = IntentScope(kind="symbol", key=" billing.Report::render ", operation=left)
    b = IntentScope(kind="symbol", key=key, operation=right)
    assert intent_conflict(a, b) == intent_conflict(b, a) == rule
    assert intent_conflict(a, b.model_copy(update={"kind": "contract"})) is None
    with pytest.raises(ValidationError):
        IntentScope.model_validate({"kind": "file", "key": "same.py", "operation": "remove"})


def test_legacy_spec_and_opt_in_plan_contracts_keep_their_boundaries() -> None:
    spec = TaskSpec(goal="target", checks=(("pytest",),))
    assert spec.model_dump(mode="json") == {
        "goal": "target",
        "checks": [["pytest"]],
        "plan_text": None,
    }
    for tool_class in (UpdatePlanTool, RewriteTodoListTool):
        scoped = tool_class()
        enable_scope_schemas([scoped])
        assert "scopes" in scoped.specification().parameters["properties"]
        assert "scopes" not in tool_class().specification().parameters["properties"]

    a = IntentScope(kind="api", key="GET /reports", operation="rename")
    combined = spec.model_copy(
        update={
            "scopes": (a,),
            "joint_checks": (JointCheck(with_session="peer-A", command=("python", "combined.py")),),
        }
    )
    assert spec.prompt() == 'target\n\nRequested checks (argv)\n[["pytest"]]'
    assert all(
        s in combined.prompt()
        for s in ("GET /reports", "once both sessions", "peer-A", "combined.py")
    )
    b = IntentScope(kind="symbol", key="m.Report", operation="modify")
    with pytest.raises(ValidationError, match="once"):
        TaskSpec(goal="target", checks=spec.checks, scopes=(a, a))
    job = ProjectTask(
        project_id="p",
        sequence=1,
        request_id="r",
        input_digest="input",
        spec=spec.model_copy(update={"scopes": (a,)}),
    )
    updates = [("first", (a.model_copy(update={"operation": "remove"}), b)), ("unrelated", (b,))]
    effective = effective_declarations(job, updates)
    assert effective[a.target].scope == a and effective[a.target].source == "user"
    assert effective[b.target].revision == "first" and effective[b.target].source == "worker"
    assert b.target not in effective_declarations(job, [*updates, ("withdraw", ())])
    assert (
        effective_declarations(job, [*updates, ("withdraw", ()), ("restore", (b,))])[
            b.target
        ].revision
        == "restore"
    )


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


def test_text_reminder_rechecks_unconfirmed_edits_and_preserves_the_step_limit(monkeypatch):
    def task(label, sequence):
        return ProjectTask(
            project_id="p",
            sequence=sequence,
            request_id=label,
            input_digest=label,
            spec=TaskSpec(goal=label),
            start_sha="a" * 40,
        )

    first, later = task("first", 1), task("later", 2)
    paths = ("a.py", "b.py", "c.py")
    edits = {path: Mock(effect_ids=[path]) for path in paths}
    pair = (WorkerEdits(later, Mock(), edits), WorkerEdits(first, Mock(), edits))
    admitted = {}
    confirmed = False

    def probe(_own, _peer, path):
        if confirmed:
            return Conflict(path, path, path, first, later, "hunk", "left", "right")
        return None

    def new_reminder():
        service = Mock()
        service.projects.admitted_text_conflicts.return_value = admitted
        service.store.get_session_event.return_value = None
        service.store.append_event.side_effect = lambda event: event
        reminder = TextConflictReminder(service, Mock(), later)
        monkeypatch.setattr(reminder, "_peers", lambda: iter([pair]))
        monkeypatch.setattr(reminder.probe, "readable", lambda _own, _peer, paths: paths)
        monkeypatch.setattr(reminder.probe, "check", probe)
        return reminder

    reminder = new_reminder()
    assert reminder.for_step(2) == []
    confirmed = True
    assert [notice.data["path"] for notice in reminder.for_step(3)] == ["a.py", "b.py"]
    admitted.update({"a.py": 3, "b.py": 3})
    recovered = new_reminder()
    assert recovered.for_step(3) == []
    assert [notice.data["path"] for notice in recovered.for_step(4)] == ["c.py"]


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
