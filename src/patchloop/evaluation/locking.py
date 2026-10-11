"""Nonblocking process locks for local evaluation storage.

Guard files persist: ownership belongs to the OS handle, not file existence.
Never unlink a guard, which could let two processes lock different inodes.
"""

from __future__ import annotations

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def reject_legacy_lock(path: Path) -> None:
    if path.exists():
        raise FileExistsError(
            f"legacy lock requires operator audit before resume: {path}; "
            "confirm the old executor has stopped before removing its marker"
        )


@contextmanager
def exclusive_process_lock(path: Path, *, legacy_path: Path) -> Iterator[None]:
    """Release on close or process death; never infer ownership from PID or age."""
    reject_legacy_lock(legacy_path)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise FileExistsError(f"evaluation is already running; lock held: {path}") from exc
            raise
        # Recheck after acquisition; an old marker is never automatically reclaimed.
        reject_legacy_lock(legacy_path)
        yield
        # Closing the handle releases the lock, including when the body raises.
