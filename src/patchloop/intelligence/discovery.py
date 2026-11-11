"""Language-independent discovery using ripgrep's public CLI, without a shell."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path


class DiscoveryError(ValueError):
    pass


@dataclass(frozen=True)
class ScanResult:
    output: str
    incomplete: bool = False


def ripgrep_path() -> str | None:
    return shutil.which("rg")


def run_rg(
    executable: str,
    arguments: Sequence[str],
    *,
    root: Path,
    check_cancelled: Callable[[], None],
    timeout: float = 10,
    max_bytes: int = 4 * 1024 * 1024,
) -> ScanResult:
    """Bound stdout/stderr on disk and stop the single rg process on every exit path."""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(
                [executable, "--no-config", "--color", "never", *arguments],
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=errors,
                creationflags=subprocess.CREATE_NO_WINDOW
                if hasattr(subprocess, "CREATE_NO_WINDOW")
                else 0,
            )
        except OSError as exc:
            raise DiscoveryError("search_backend_start_failed") from exc
        start = time.monotonic()
        incomplete = False
        try:
            while process.poll() is None:
                check_cancelled()
                if time.monotonic() - start > timeout:
                    raise DiscoveryError("search_timeout: narrow the search scope")
                if os.fstat(errors.fileno()).st_size > 65536:
                    raise DiscoveryError("search_error_output_limit")
                if os.fstat(output.fileno()).st_size > max_bytes:
                    incomplete = True
                    break
                time.sleep(0.01)
            check_cancelled()
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
        output.seek(0)
        raw = output.read(max_bytes + 1)
        incomplete = incomplete or len(raw) > max_bytes
        if incomplete:
            raw = raw[:max_bytes].rsplit(b"\n", 1)[0] + b"\n"
        elif process.returncode not in (0, 1):
            errors.seek(0)
            detail = errors.read(2048).decode("utf-8", errors="replace")
            raise DiscoveryError(f"search_backend_failed: {detail}")
        return ScanResult(raw.decode("utf-8", errors="strict"), incomplete)


def list_paths(
    executable: str, root: Path, *, ignored: set[str], check_cancelled: Callable[[], None]
) -> tuple[list[Path], bool]:
    argv = ["--files", "--hidden", "--no-ignore", "--null"]
    for name in sorted(ignored):
        argv.extend(["--glob", f"!**/{name}/**"])
    argv.append(".")
    # NUL paths support names with newlines; output overflow is a failure, not an empty listing.
    scan = run_rg(executable, argv, root=root, check_cancelled=check_cancelled)
    if scan.incomplete:
        raise DiscoveryError("file_discovery_limit: narrow the directory")
    paths = []
    for value in scan.output.split("\0"):
        if not value:
            continue
        path = root / value
        resolved = path.resolve()
        if resolved.is_relative_to(root) and not path.is_symlink() and path.is_file():
            paths.append(path)
    return sorted(paths), False


def search_paths(
    executable: str,
    root: Path,
    paths: Sequence[Path],
    query: str,
    *,
    regex: bool,
    case_sensitive: bool,
    max_results: int,
    check_cancelled: Callable[[], None],
) -> tuple[list[dict[str, object]], bool]:
    argv = ["--json", "--encoding", "utf-8", "--regexp", query]
    if not regex:
        argv.append("--fixed-strings")
    if not case_sensitive:
        argv.append("--ignore-case")
    matches: list[dict[str, object]] = []
    # Bound argv on Windows too. File names are positional, never interpreted as options.
    chunks: list[list[str]] = []
    chunk: list[str] = []
    chars = 0
    for path in paths:
        value = path.relative_to(root).as_posix()
        if chunk and chars + len(value) > 12000:
            chunks.append(chunk)
            chunk, chars = [], 0
        chunk.append(value)
        chars += len(value) + 3
    if chunk:
        chunks.append(chunk)
    for chunk in chunks:
        scan = run_rg(executable, [*argv, "--", *chunk], root=root, check_cancelled=check_cancelled)
        for line in scan.output.splitlines():
            try:
                record = json.loads(line)
                if record["type"] != "match":
                    continue
                data = record["data"]
                path = data["path"]["text"]
                text = data["lines"]["text"].rstrip("\r\n")
                number = data["line_number"]
            except (KeyError, TypeError, json.JSONDecodeError) as exc:
                raise DiscoveryError("search_backend_malformed_output") from exc
            matches.append({"path": path, "line": number, "text": text})
            if len(matches) >= max_results:
                return matches, True
        if scan.incomplete:
            return matches, True
    return matches, False
