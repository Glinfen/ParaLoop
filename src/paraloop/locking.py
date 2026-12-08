"""Nonblocking local writer ownership. The open handle owns the lock."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO
from weakref import WeakValueDictionary


class ProcessLock:
    def __init__(self, path: Path, handle: BinaryIO, token: str):
        self.path = path
        self.handle = handle
        self.token = token
        self.pid = os.getpid()

    @classmethod
    def acquire(cls, path: Path, token: str = "") -> ProcessLock:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as exc:
            handle.close()
            if isinstance(exc, OSError) and exc.errno in {
                errno.EACCES,
                errno.EAGAIN,
                errno.EDEADLK,
            }:
                raise FileExistsError(f"writer already owns {path}") from exc
            raise
        lock = cls(path, handle, token)
        _owned[path] = lock
        return lock

    @property
    def held(self) -> bool:
        return not self.handle.closed and self.pid == os.getpid()

    def close(self) -> None:
        self.handle.close()
        if _owned.get(self.path) is self:
            _owned.pop(self.path, None)

    def __enter__(self) -> ProcessLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


_owned: WeakValueDictionary[Path, ProcessLock] = WeakValueDictionary()


def _close_inherited_handles() -> None:
    for lock in list(_owned.values()):
        lock.close()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_close_inherited_handles)


def native_absolute_path(path: Path) -> Path:
    absolute = str(path.resolve())
    if os.name == "nt" and not absolute.startswith("\\\\?\\"):
        absolute = (
            "\\\\?\\UNC\\" + absolute[2:] if absolute.startswith("\\\\") else "\\\\?\\" + absolute
        )
    return Path(absolute)


def _path(kind: str, identity: str) -> Path:
    configured = os.getenv("PARALOOP_LOCK_DIR") or os.getenv("PATCHLOOP_LOCK_DIR")
    root = Path(configured) if configured else Path.home() / ".patchloop" / "locks"
    if os.name == "nt":
        # Keep stable marker names even under a long user profile.
        root = native_absolute_path(root)
    key = hashlib.sha256(os.fsencode(identity)).hexdigest()
    return root / f"{kind}-{key}.lock"


def session_path(database: Path, session_id: str) -> Path:
    return _path("session", os.path.normcase(str(database.resolve())) + "\0" + session_id)


def workspace_path(workspace_id: str) -> Path:
    return _path("workspace", workspace_id)


def holds(path: Path, token: str) -> bool:
    lock = _owned.get(path)
    return lock is not None and lock.held and lock.token == token


def occupied(path: Path) -> bool:
    lock = _owned.get(path)
    if lock is not None and lock.held:
        return True
    if not path.exists():
        return False
    try:
        with ProcessLock.acquire(path):
            return False
    except FileExistsError:
        return True


def command_marker(workspace_id: str, database: Path, execution_id: str, command_id: str) -> Path:
    lock = workspace_path(workspace_id)
    key = _command_key(database, execution_id, command_id)
    return lock.with_suffix(f".{key}.command.json")


def _command_key(database: Path, execution_id: str, command_id: str) -> str:
    identity = [os.path.normcase(str(database.resolve())), execution_id, command_id]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def register_command_ref(
    workspace_id: str, database: Path, execution_id: str, command_id: str
) -> Path:
    marker = command_marker(workspace_id, database, execution_id, command_id)
    ref = {
        "workspace_id": workspace_id,
        "database": str(database.resolve()),
        "execution_id": execution_id,
        "command_id": command_id,
    }
    if marker.is_file():
        if json.loads(marker.read_text(encoding="utf-8")) != ref:
            raise ValueError("managed command reference conflicts with its reservation")
        return marker
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=marker.parent, delete=False, mode="w", encoding="utf-8"
        ) as stream:
            temporary = Path(stream.name)
            json.dump(ref, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, marker)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return marker


def command_refs(workspace_id: str) -> Iterator[tuple[Path, Path, str, str]]:
    lock = workspace_path(workspace_id)
    for marker in lock.parent.glob(f"{lock.stem}.*.command.json"):
        try:
            ref = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # Its verified terminal result was just committed.
        if not isinstance(ref, dict) or not all(
            isinstance(ref.get(key), str) and ref[key]
            for key in ("workspace_id", "database", "execution_id", "command_id")
        ):
            raise ValueError("invalid managed command reference")
        database = Path(ref["database"])
        if (
            not database.is_absolute()
            or not database.is_file()
            or ref["workspace_id"] != workspace_id
            or marker
            != command_marker(workspace_id, database, ref["execution_id"], ref["command_id"])
        ):
            raise ValueError("managed command reference cannot be verified")
        yield marker, database, ref["execution_id"], ref["command_id"]
