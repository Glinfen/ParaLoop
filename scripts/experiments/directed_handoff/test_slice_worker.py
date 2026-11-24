import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import slice_worker as study


def test_contacts_require_a_named_callable_not_just_a_class_or_path():
    assert study.named_calls("Call click.edit() in a.py") & study.named_calls(
        "extend click.edit() in a.py"
    ) == {"click.edit"}
    assert not study.named_calls("Change pkg.Bits() in a.py") & study.named_calls(
        "Add conversion to pkg.Bits() in a.py"
    )


def test_only_new_parseable_files_in_existing_source_directories_transfer():
    base = ["pkg/old.py", "tests/test_old.py"]

    def files(path, content):
        return study.validate_files({"files": [{"path": path, "content": content}]}, base)

    assert files("pkg/new.py", "value = 1") == {"pkg/new.py": "value = 1"}
    for path in ("pkg/old.py", "../other.py", "/pkg/new.py", "pkg//new.py", "missing/new.py"):
        with pytest.raises(ValueError):
            files(path, "x = 1")
    with pytest.raises(SyntaxError):
        files("pkg/new.py", "def (")


def test_gate_releases_verified_predecessor_even_when_draft_is_late():
    worker = SimpleNamespace(
        terminal={"delivered", "development_failed"}, event=lambda *a, **k: None
    )
    gate = study.Admission(worker, "split")
    gate.started = True
    gate.route = True
    gate.routed.set()

    def job(state):
        return SimpleNamespace(status=SimpleNamespace(value=state))

    assert not gate.admit(job("developing"))
    assert gate.admit(job("delivered"))
    assert not gate.ready.is_set()
    gate.route = False
    assert gate.admit(job("developing"))
    serial = study.Admission(worker, "serial")
    assert not serial.admit(job("developing")) and serial.admit(job("delivered"))


def test_semantic_vote_needs_two_genuine_observations(monkeypatch):
    vote = {"depends": True, "quote_a": "migrate", "quote_b": "consume", "defer": "wire"}
    monkeypatch.setattr(study, "completion", lambda *_: vote)
    assert study.semantic("migrate export", "consume export") == vote
    with pytest.raises(ValueError):
        study.semantic("migrate export", "other operation")


def test_reference_router_resolves_separate_verbatim_spans_and_rejects_wrong_owner(monkeypatch):
    a = "Change the wire format. Keep the settings.\nPublish an example."
    b = "Add a reader. Include a diagnostic."
    vote = {
        "depends": True,
        "defer": "connect the reader",
        "independent": "implement formatting",
        "evidence_a": ["A01", "A03"],
        "evidence_b": ["B01"],
    }
    monkeypatch.setattr(study, "completion", lambda *_: vote)
    answer = study.referenced_semantic(a, b)
    assert answer["source_quotes"] == {
        "A01": "Change the wire format.",
        "A03": "Publish an example.",
        "B01": "Add a reader.",
    }
    vote["evidence_b"] = ["A03"]
    with pytest.raises(ValueError, match="evidence ID"):
        study.referenced_semantic(a, b)


def test_private_draft_uses_existing_merge_and_scopes_to_final_b(monkeypatch):
    monkeypatch.setattr(study.SharedWork, "target", lambda *a: "prior channel")
    gate = study.Admission(SimpleNamespace(), "split")
    gate.released, gate.peer = True, "b" * 32
    gate.handles = {"pkg/new.py": (1, "x = 1")}
    gate.install()
    channel = SimpleNamespace(job=SimpleNamespace(request_id="B"))

    def target(local):
        return study.SharedWork.target(channel, gate.peer, 1, "pkg/new.py", local)

    assert target(None) == target("x = 1") == "x = 1"
    with pytest.raises(ValueError):
        target("previous work")
    channel.job.request_id = "A"
    with pytest.raises(ValueError):
        target(None)
