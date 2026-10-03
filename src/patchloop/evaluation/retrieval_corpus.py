"""Freeze a common, answer-free file corpus for the P3-04 experiment."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from tokenize import detect_encoding

from patchloop.evaluation.manifest import repository_tree_sha256

PROTOCOL = "patchloop.retrieval-experiment.v1"
EXCLUDED_PARTS = frozenset(
    {
        ".git",
        ".github",
        ".patchloop",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        ".pytest_cache",
        "certs",
        "credentials",
        "secrets",
        "deploy",
        "deployment",
        "k8s",
        "terraform",
    }
)
ROOT_PUBLIC_CONFIG = frozenset(
    {"README.md", "LICENSE", "LICENSE.txt", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini"}
)


def _git(source: Path, *arguments: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(source), *arguments])


def _tracked(source: Path) -> list[tuple[str, str, str]]:
    entries = []
    for row in _git(source, "ls-tree", "-r", "-z", "HEAD").split(b"\0"):
        if not row:
            continue
        metadata, path = row.split(b"\t", 1)
        mode, kind, blob = metadata.decode("ascii").split()
        if kind not in {"blob", "commit"}:
            raise ValueError(f"unexpected Git tree entry: {kind}")
        entries.append((path.decode("utf-8"), mode, blob))
    return sorted(entries)


def _allowed(repository_id: str, relative: str) -> bool:
    path = Path(relative)
    if any(part in EXCLUDED_PARTS for part in path.parts):
        return False
    if any(part.startswith(".") for part in path.parts):
        return False
    if path.name.casefold().startswith(("dockerfile", "docker-compose")):
        return False
    if path.suffix.casefold() in {".key", ".pem", ".p12", ".pfx", ".crt", ".csr", ".der"}:
        return False
    if repository_id != "patchloop":
        return True
    if path.parts[0] in {"src", "tests"}:
        return True
    if path.parts[0] == "docs":
        name = path.name.upper()
        return "milestones" not in path.parts and not any(
            word in name for word in ("PLAN", "REPORT", "RESULT", "EVALUATION", "RUNBOOK")
        )
    return relative in ROOT_PUBLIC_CONFIG


def _text_encoding(relative: str, content: bytes) -> str | None:
    if b"\0" in content:
        return None
    try:
        content.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        if not relative.endswith(".py"):
            return None
        try:
            encoding, _ = detect_encoding(iter(content.splitlines(keepends=True)).__next__)
            content.decode(encoding)
            return encoding
        except (SyntaxError, StopIteration, UnicodeDecodeError, LookupError):
            return None


def freeze_corpus(
    repository_id: str,
    source: Path,
    destination: Path,
    *,
    expected_revision: str,
) -> dict[str, object]:
    """Copy only tracked allowed text at a clean, exact revision; never overwrite a corpus."""
    source = source.resolve(strict=True)
    actual_revision = _git(source, "rev-parse", "HEAD").decode().strip()
    if actual_revision != expected_revision:
        raise ValueError(f"{repository_id}: expected {expected_revision}, got {actual_revision}")
    tracked = _tracked(source)
    if destination.exists() and any(destination.iterdir()):
        raise FileExistsError(f"frozen corpus already exists: {destination}")

    records: list[dict[str, object]] = []
    skipped: list[dict[str, str]] = []
    total_bytes = 0
    python_files = 0
    code_lines = 0
    with subprocess.Popen(
        ["git", "-C", str(source), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        for relative, mode, blob in tracked:
            if not _allowed(repository_id, relative):
                skipped.append({"path": relative, "reason": "scope"})
                continue
            if mode not in {"100644", "100755"}:
                skipped.append({"path": relative, "reason": "non_regular"})
                continue
            process.stdin.write(f"{blob}\n".encode("ascii"))
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[0].decode("ascii") != blob or header[1] != b"blob":
                raise ValueError(f"invalid Git blob for {relative}")
            content = process.stdout.read(int(header[2]))
            if len(content) != int(header[2]) or process.stdout.read(1) != b"\n":
                raise ValueError(f"truncated Git blob for {relative}")
            encoding = _text_encoding(relative, content)
            if encoding is None:
                skipped.append({"path": relative, "reason": "non_text"})
                continue
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            total_bytes += len(content)
            if relative.endswith(".py"):
                python_files += 1
                code_lines += len(content.decode(encoding).splitlines())
            records.append(
                {
                    "path": relative,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "bytes": len(content),
                    "encoding": encoding,
                }
            )
        process.stdin.close()
        if process.wait() != 0:
            raise RuntimeError("Git blob reader failed")
    if not records:
        raise ValueError(f"{repository_id}: no text files selected")
    return {
        "repository_id": repository_id,
        "revision": actual_revision,
        "file_count": len(records),
        "python_file_count": python_files,
        "code_lines": code_lines,
        "bytes": total_bytes,
        "corpus_sha256": repository_tree_sha256(destination),
        "files": records,
        "skipped": skipped,
    }


def write_manifest(records: list[dict[str, object]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"protocol": PROTOCOL, "repositories": records}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
