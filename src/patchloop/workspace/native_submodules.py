"""Project pinned Git objects into private read-only mounts, without checking out submodules."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from patchloop.execution.policy import ResourceKind, ResourceSelector
from patchloop.workspace.git import GitAdapter, GitCommandError
from patchloop.workspace.ownership import WorkspaceConflict, safe_path


class SubmoduleUnavailable(ValueError):
    def __init__(self, path: str, commit: str):
        self.path = path
        super().__init__(f"submodule_unavailable: {path} at {commit}")


def below_module(path: str, modules: Mapping[str, object]) -> str | None:
    if not modules:
        return None
    relative = PurePosixPath(path)
    for part in (relative, *relative.parents):
        name = part.as_posix()
        if name in modules:
            return name
        if os.name == "nt":
            for registered in modules:
                if registered.casefold() == name.casefold():
                    return registered
    return None


def local_module_objects(checkout: Path, path: str, roots: tuple[Path, ...]) -> Path | None:
    relative = PurePosixPath(path)
    ResourceSelector(kind=ResourceKind.PATH, value=path)
    for ancestor in relative.parents:
        ResourceSelector(kind=ResourceKind.PATH, value=ancestor.as_posix())
    parent = (
        checkout
        if relative.parent == PurePosixPath(".")
        else safe_path(checkout, str(relative.parent))
    )
    module = parent / relative.name
    if module.is_symlink() or module.is_junction() or not module.is_dir():
        return None
    marker = module / ".git"
    if marker.is_symlink() or marker.is_junction():
        return None
    if marker.is_dir():
        return marker
    if not marker.is_file() or marker.stat().st_size > 8192:
        return None
    line = marker.read_bytes().rstrip(b"\r\n")
    if not line.startswith(b"gitdir: ") or any(char in line for char in (b"\n", b"\r", b"\0")):
        return None
    directory = (marker.parent / os.fsdecode(line[8:])).resolve()
    if any(directory.is_relative_to(root / "modules") for root in roots) and directory.is_dir():
        return directory
    return None


def _export(git: GitAdapter, checkout: Path, objects: Path, oid: str, target: Path) -> None:
    raw = git.read_local_objects(checkout, objects, ["ls-tree", "-rlz", "--full-tree", oid])
    batch: list[tuple[Path, bytes, bytes, int]] = []
    links: list[tuple[Path, str]] = []

    def flush() -> None:
        data = git.read_local_objects(
            checkout,
            objects,
            ["cat-file", "--batch"],
            b"".join(obj + b"\n" for _, _, obj, _ in batch),
        )
        pos = 0
        for out, mode, obj, size in batch:
            end = data.index(b"\n", pos)
            if data[pos:end].split() != [obj, b"blob", str(size).encode()]:
                raise ValueError("submodule object differs from pinned tree")
            pos = end + 1
            body = data[pos : pos + size]
            pos += size
            if data[pos : pos + 1] != b"\n":
                raise ValueError("incomplete submodule blob")
            pos += 1
            if mode == b"120000":
                links.append((out, os.fsdecode(body)))
            else:
                out.write_bytes(body)
                out.chmod(0o755 if mode == b"100755" else 0o644)
        batch.clear()

    total = 0
    for row in raw.split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, kind, obj, size = header.split()
        name_text = os.fsdecode(name)
        rel = PurePosixPath(name_text)
        if rel.as_posix() != name_text:
            continue
        try:
            for parent in rel.parents:
                ResourceSelector(kind=ResourceKind.PATH, value=parent.as_posix())
            out = safe_path(target, name_text)
        except (ValueError, WorkspaceConflict):
            continue  # Omit protected files and ambiguous platform names.
        if mode == b"160000":
            out.mkdir(parents=True, exist_ok=True)
        elif kind == b"blob" and mode in {b"100644", b"100755", b"120000"}:
            out.parent.mkdir(parents=True, exist_ok=True)
            batch.append((out, mode, obj, int(size)))
            total += int(size)
            if total >= 4 * 1024 * 1024 or len(batch) >= 128:
                flush()
                total = 0
    if batch:
        flush()
    for out, link in links:
        # Only make relative aliases to already-exported content of this exact tree.
        if not link or Path(link).anchor or "\\" in link or "\x00" in link:
            continue
        depth = len(out.parent.relative_to(target).parts)
        for component in PurePosixPath(link).parts:
            depth += -1 if component == ".." else 1
            if depth < 0:
                break
        if depth < 0:
            continue
        resolved = (out.parent / link).resolve()
        if resolved.is_relative_to(target) and resolved.exists():
            try:
                out.symlink_to(link, target_is_directory=resolved.is_dir())
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise


def module_mount(
    git: GitAdapter,
    checkouts: tuple[Path, ...],
    git_dirs: tuple[Path, ...],
    path: str,
    oid: str,
    cache: Path,
) -> tuple[Path, bool]:
    if cache.is_symlink() or cache.is_junction():
        raise WorkspaceConflict("submodule snapshot storage was replaced with a link")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    for checkout in checkouts:
        objects = local_module_objects(checkout, path, git_dirs)
        if objects is None:
            continue
        key = hashlib.sha256(os.fsencode(objects) + b"\0" + oid.encode("ascii")).hexdigest()
        final = cache / key
        if final.is_symlink() or final.is_junction():
            raise WorkspaceConflict("invalid submodule snapshot")
        if final.is_dir():
            return final, True
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            candidate = Path(tmp) / "tree"
            candidate.mkdir()
            try:
                if (
                    git.read_local_objects(checkout, objects, ["cat-file", "-t", oid]).strip()
                    != b"commit"
                ):
                    continue
                _export(git, checkout, objects, oid, candidate)
            except GitCommandError:
                continue  # Missing objects in an offline/partial checkout.
            try:
                candidate.rename(final)
            except OSError:
                # A sibling worker can publish the same complete tree during export.
                if final.is_symlink() or final.is_junction() or not final.is_dir():
                    raise
        return final, True
    empty = cache / "empty"
    if empty.is_symlink() or empty.is_junction():
        raise WorkspaceConflict("invalid empty submodule snapshot")
    empty.mkdir(exist_ok=True)
    return empty, False
