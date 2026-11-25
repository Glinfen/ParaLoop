"""Nonblocking process locks for local evaluation storage.

Guard files persist: ownership belongs to the OS handle, not file existence.
Never unlink a guard, which could let two processes lock different inodes.
"""

from __future__ import annotations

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
    from patchloop.locking import ProcessLock

    try:
        lock = ProcessLock.acquire(path)
    except FileExistsError as exc:
        raise FileExistsError(f"evaluation is already running; lock held: {path}") from exc
    with lock:
        reject_legacy_lock(legacy_path)
        yield
