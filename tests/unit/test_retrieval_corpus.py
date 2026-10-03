"""Checks for frozen P3-04 corpus boundaries and hashes."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from patchloop.evaluation.retrieval_corpus import freeze_corpus


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def test_freeze_corpus_excludes_answers_and_detects_source_drift(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init")
    (source / "src").mkdir()
    (source / "src" / "answer.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "benchmarks").mkdir()
    (source / "benchmarks" / "gold.txt").write_text("secret", encoding="utf-8")
    (source / "data.bin").write_bytes(b"x\0y")
    _git(source, "add", ".")
    _git(
        source,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    revision = _git(source, "rev-parse", "HEAD")

    frozen = tmp_path / "frozen"
    record = freeze_corpus("patchloop", source, frozen, expected_revision=revision)
    assert record["file_count"] == 1
    assert record["python_file_count"] == 1
    assert (frozen / "src" / "answer.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (frozen / "benchmarks").exists()
    assert not (frozen / "data.bin").exists()
    assert (
        record["files"][0]["sha256"]
        == hashlib.sha256((frozen / "src" / "answer.py").read_bytes()).hexdigest()
    )

    with pytest.raises(FileExistsError):
        freeze_corpus("patchloop", source, frozen, expected_revision=revision)
    (source / "src" / "answer.py").write_text("VALUE = 2\n", encoding="utf-8")
    second = tmp_path / "other"
    freeze_corpus("patchloop", source, second, expected_revision=revision)
    assert (second / "src" / "answer.py").read_bytes() == (
        frozen / "src" / "answer.py"
    ).read_bytes()
