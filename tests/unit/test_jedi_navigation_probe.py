import subprocess

import pytest

from benchmarks.jedi_navigation_cases import CASES, setup_case
from benchmarks.jedi_navigation_probe import Query, probe


@pytest.mark.parametrize("case", CASES, ids=[case[0] for case in CASES])
def test_static_navigation_cases(tmp_path, case):
    query = setup_case(tmp_path, case)
    before = {path: (tmp_path / path).read_bytes() for path in case[1]}
    result = probe(tmp_path, query)
    assert result["status"] == ("ok" if case[-1] else "unresolved"), result
    assert {(item["path"], item["line"]) for item in result["candidates"]} == set(case[-1])
    assert all(len(item["source_sha256"]) == 64 for item in result["candidates"])
    assert {path: (tmp_path / path).read_bytes() for path in case[1]} == before
    assert not (tmp_path / ".jedi").exists()


@pytest.mark.parametrize("path", ["../outside.py", ".venv/hidden.py"])
def test_navigation_rejects_outside_or_ignored_input(tmp_path, path):
    result = probe(tmp_path, Query(path=path, line=1, column=0))
    assert result["status"] == "error" and not result["candidates"]


def test_worker_timeout_is_terminal(monkeypatch, tmp_path):
    (tmp_path / "main.py").write_text("a = 1\n", encoding="utf-8")
    calls = []

    def expire(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", expire)
    result = probe(tmp_path, Query(path="main.py", line=1, column=0))
    assert result["status"] == "timeout" and calls == [5]


def test_analyzed_source_is_not_executed(tmp_path):
    (tmp_path / "main.py").write_text(
        "raise RuntimeError('must never execute')\ndef work(): pass\nwork()\n",
        encoding="utf-8",
    )
    result = probe(tmp_path, Query(path="main.py", line=3, column=0))
    assert result["status"] == "ok", result
    assert result["candidates"][0]["line"] == 2


def test_references_are_bounded_and_do_not_execute_imports(tmp_path):
    (tmp_path / "main.py").write_text(
        "from lib import work\n" + "work()\n" * 30, encoding="utf-8"
    )
    (tmp_path / "lib.py").write_text(
        "raise RuntimeError('must never execute import')\ndef work(): pass\n",
        encoding="utf-8",
    )
    result = probe(tmp_path, Query(path="main.py", line=2, column=0, operation="references"))
    assert result["status"] == "ok", result
    assert len(result["candidates"]) == 20 and result["omitted_count"] > 0
