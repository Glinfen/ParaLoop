"""Offline, isolated Python navigation probe; never registered as an Agent tool."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from patchloop.intelligence.index import IGNORED_DIRECTORIES, decode_python
from patchloop.tools.base import ToolContext

TIMEOUT_SECONDS = 5
MAX_RESULTS = 20


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1)
    line: int = Field(ge=1)
    column: int = Field(ge=0)
    operation: Literal["definition", "references"] = "definition"


def allowed_path(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("only repository-relative paths are supported")
    if any(part in IGNORED_DIRECTORIES for part in candidate.parts):
        raise ValueError("ignored path")
    current = root
    for part in candidate.parts:
        current /= part
        if current.is_symlink() or current.is_junction():
            raise ValueError("linked paths are unsupported")
    resolved = ToolContext(root).resolve_path(relative)
    if resolved.suffix != ".py" or not resolved.is_file():
        raise ValueError("only Python source files are supported")
    return resolved


def worker(root: Path, query: Query) -> dict:
    try:
        import jedi
    except ImportError:
        return {"status": "unsupported", "reason": "install the locked dev dependencies"}
    with TemporaryDirectory(prefix="patchloop-jedi-") as cache:
        return _navigate(root, query, jedi, cache)


def _navigate(root: Path, query: Query, jedi, cache: str) -> dict:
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
    candidates = []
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


def probe(root: Path, query: Query) -> dict:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--worker"],
            input=json.dumps({"root": str(root.resolve()), "query": query.model_dump()}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            cwd=Path(__file__).resolve().parent,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if completed.returncode:
            result = {"status": "error", "reason": f"worker_exit:{completed.returncode}"}
        else:
            result = json.loads(completed.stdout)
    except subprocess.TimeoutExpired:
        result = {"status": "timeout", "reason": "worker exceeded 5 seconds"}
    except (OSError, ValueError) as exc:
        result = {"status": "error", "reason": type(exc).__name__}
    return {
        "schema_version": "patchloop.jedi-probe.v1",
        "query": query.model_dump(),
        "candidates": [],
        **result,
        "elapsed_seconds": round(time.monotonic() - started, 4),
        "config": {
            "timeout_seconds": TIMEOUT_SECONDS,
            "max_results": MAX_RESULTS,
            "trusted_python": sys.executable,
            "unsafe_extensions": False,
            "smart_sys_path": False,
        },
    }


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
            result = worker(Path(data["root"]), Query.model_validate(data["query"]))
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
