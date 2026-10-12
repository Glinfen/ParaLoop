"""Bounded static Python navigation, shared by production and the offline probe."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from patchloop.intelligence.index import IGNORED_DIRECTORIES, decode_python

TIMEOUT_SECONDS = 5
MAX_RESULTS = 20
MAX_FILES = 2000
MAX_ENTRIES = 10000
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_CHARS = 6000


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=512)
    line: int = Field(ge=1, le=10_000_000)
    column: int = Field(ge=0, le=MAX_FILE_BYTES)
    operation: Literal["definition", "references"] = "definition"


class NavigationLimitError(ValueError):
    pass


def allowed_path(root: Path, relative: str) -> Path:
    candidate = Path(relative.replace("\\", "/"))
    if candidate.is_absolute() or ".." in candidate.parts or ":" in relative:
        raise ValueError("only repository-relative paths are supported")
    if any(part.startswith(".") or part in IGNORED_DIRECTORIES for part in candidate.parts):
        raise ValueError("ignored path")
    current = root
    for part in candidate.parts:
        current /= part
        if current.is_symlink() or current.is_junction():
            raise ValueError("linked paths are unsupported")
    resolved = current.resolve(strict=True)
    resolved.relative_to(root)
    if resolved.suffix != ".py" or not stat.S_ISREG(resolved.stat().st_mode):
        raise ValueError("only regular Python source files are supported")
    return resolved


def source_paths(root: Path) -> tuple[str, ...]:
    """Names only for policy evaluation; never read file bodies before authorization."""
    root = root.resolve(strict=True)
    started = time.monotonic()
    paths = []
    entries = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        entries += len(dirs) + len(files)
        if entries > MAX_ENTRIES or time.monotonic() - started > TIMEOUT_SECONDS:
            raise NavigationLimitError("source scan limit exceeded")
        dirs[:] = sorted(
            name
            for name in dirs
            if not name.startswith(".")
            and name not in IGNORED_DIRECTORIES
            and not (Path(directory) / name).is_symlink()
            and not (Path(directory) / name).is_junction()
        )
        for name in sorted(files):
            if not name.endswith(".py") or name.startswith("."):
                continue
            relative = (Path(directory) / name).relative_to(root).as_posix()
            try:
                allowed_path(root, relative)
            except (ValueError, OSError):
                continue
            paths.append(relative)
            if len(paths) > MAX_FILES:
                raise NavigationLimitError("Python file count limit exceeded")
    return tuple(sorted(paths))


def worker(root: Path, query: Query, cache: str) -> dict[str, Any]:
    try:
        import jedi  # type: ignore[import-untyped]
    except ImportError:
        return {"status": "unsupported", "reason": "install patchloop[navigation]"}
    return _navigate(root, query, jedi, cache)


def _navigate(root: Path, query: Query, jedi: Any, cache: str) -> dict[str, Any]:
    root = root.resolve(strict=True)
    path = allowed_path(root, query.path)
    raw = path.read_bytes()
    source_hash = hashlib.sha256(raw).hexdigest()
    code = decode_python(raw)
    lines = code.splitlines()
    if query.line > len(lines) or query.column > len(lines[query.line - 1]):
        raise ValueError("cursor is outside source")
    # Explicit project/environment avoids repository .jedi and venv discovery.
    # Imported-module parser caches stay in a disposable directory outside the repository.
    # Jedi requires its in-memory Parso cache; each query has its own process.
    jedi.settings.fast_parser = True
    jedi.settings.cache_directory = cache
    jedi.settings.auto_import_modules = []
    project = jedi.Project(
        str(root),
        environment_path=sys.executable,
        load_unsafe_extensions=False,
        sys_path=[str(root), str(root / "src")],
        smart_sys_path=False,
    )
    script = jedi.Script(code, path=str(path), project=project)
    if query.operation == "definition":
        found = script.goto(query.line, query.column, follow_imports=True)
    else:
        found = script.get_references(query.line, query.column, include_builtins=False)
    candidates: list[dict[str, Any]] = []
    seen = set()
    omitted = 0
    for name in found:
        if name.module_path is None or name.line is None:
            omitted += 1
            continue
        try:
            relative = name.module_path.relative_to(root).as_posix()
            target = allowed_path(root, relative)
        except (ValueError, OSError):
            omitted += 1
            continue
        identity = (relative, name.line, name.column)
        if identity in seen:
            continue
        seen.add(identity)
        if len(candidates) == MAX_RESULTS:
            omitted += 1
            continue
        candidates.append(
            {
                "path": relative,
                "line": name.line,
                "column": name.column,
                "name": name.name,
                "type": name.type,
                "source_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            }
        )
    if path.read_bytes() != raw:
        return {"status": "error", "reason": "source_changed"}
    return {
        "status": "ok" if candidates else "unresolved",
        "candidates": candidates,
        "omitted_count": omitted,
        "source_sha256": source_hash,
        "jedi_version": jedi.__version__,
    }


def _read_source(root: Path, relative: str) -> bytes:
    path = allowed_path(root, relative)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise NavigationLimitError("Python source file exceeds 1 MiB")
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise NavigationLimitError("Python source file exceeds 1 MiB")
    return raw


def _probe(root: Path, query: Query, approved_paths: tuple[str, ...] | None) -> dict[str, Any]:
    root = root.resolve(strict=True)
    allowed_path(root, query.path)
    paths = source_paths(root)
    if approved_paths is not None and paths != approved_paths:
        return {"status": "source_changed", "reason": "source set changed after authorization"}
    started = time.monotonic()
    with TemporaryDirectory(prefix="patchloop-navigation-") as directory:
        temp = Path(directory)
        snapshot = temp / "repo"
        snapshot.mkdir()
        hashes = {}
        total = 0
        for relative in paths:
            raw = _read_source(root, relative)
            total += len(raw)
            if total > MAX_TOTAL_BYTES or time.monotonic() - started > TIMEOUT_SECONDS:
                raise NavigationLimitError("source snapshot budget exceeded")
            hashes[relative] = hashlib.sha256(raw).hexdigest()
            target = snapshot / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        completed = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--worker"],
            input=json.dumps(
                {"root": str(snapshot), "query": query.model_dump(), "cache": str(temp / "cache")}
            ),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            cwd=Path(__file__).resolve().parent,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if completed.returncode:
            return {"status": "error", "reason": f"worker_exit:{completed.returncode}"}
        result = json.loads(completed.stdout)
        try:
            changed = source_paths(root) != paths or any(
                hashlib.sha256(_read_source(root, relative)).hexdigest() != sha
                for relative, sha in hashes.items()
            )
        except (OSError, ValueError):
            changed = True
        if changed:
            return {"status": "source_changed", "reason": "repository changed during navigation"}
        return {**result, "snapshot_files": len(paths), "snapshot_bytes": total}


def probe(
    root: Path, query: Query, *, approved_paths: tuple[str, ...] | None = None
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        result = _probe(root, query, approved_paths)
    except subprocess.TimeoutExpired:
        result = {"status": "timeout", "reason": "worker exceeded 5 seconds"}
    except NavigationLimitError as exc:
        result = {"status": "resource_limit", "reason": str(exc)}
    except (OSError, ValueError) as exc:
        result = {"status": "error", "reason": type(exc).__name__}
    result = {
        "schema_version": "patchloop.python-navigation.v1",
        "query": query.model_dump(),
        "candidates": [],
        "omitted_count": 0,
        **result,
        "elapsed_seconds": round(time.monotonic() - started, 4),
        "complete": False,
        "hint": "Candidates are navigation only; verify with read_file. "
        "If unavailable or unresolved, use search_code/search_text/read_file.",
        "config": {
            "timeout_seconds": TIMEOUT_SECONDS,
            "max_results": MAX_RESULTS,
            "unsafe_extensions": False,
            "smart_sys_path": False,
        },
    }
    while len(json.dumps(result, ensure_ascii=False)) > MAX_OUTPUT_CHARS and result["candidates"]:
        result["candidates"].pop()
        result["omitted_count"] += 1
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--path")
    parser.add_argument("--line", type=int)
    parser.add_argument("--column", type=int)
    parser.add_argument("--operation", choices=["definition", "references"], default="definition")
    args = parser.parse_args()
    if args.worker:
        try:
            data = json.load(sys.stdin)
            result = worker(Path(data["root"]), Query.model_validate(data["query"]), data["cache"])
        except (ValueError, OSError, KeyError, RuntimeError) as exc:
            result = {"status": "error", "reason": type(exc).__name__}
    else:
        if args.root is None:
            parser.error("--root is required")
        result = probe(
            args.root,
            Query(path=args.path, line=args.line, column=args.column, operation=args.operation),
        )
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
