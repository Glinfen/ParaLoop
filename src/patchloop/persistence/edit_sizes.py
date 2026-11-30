"""Size references advance atomically with the tool receipt that authorized a removal."""

import sqlite3

from patchloop.persistence.resources import StoreResources
from patchloop.sqlite_support import connect


def reference(db: sqlite3.Connection, task: str, path: str) -> int | None:
    row = db.execute(
        "SELECT reference_lines FROM task_edit_size_references WHERE task_id=? AND path=?",
        (task, path),
    ).fetchone()
    return row[0] if row else None


def edit_reference_lines(resources: StoreResources, task: str, path: str) -> int | None:
    with connect(resources.path) as db:
        return reference(db, task, path)


def record(
    db: sqlite3.Connection, task: str, path: str, original: int, approved_size: int | None
) -> None:
    db.execute(
        "INSERT INTO task_edit_size_references VALUES(?,?,?,?) ON CONFLICT(task_id,path) "
        "DO UPDATE SET reference_lines=excluded.reference_lines WHERE ? IS NOT NULL",
        (task, path, original, original if approved_size is None else approved_size, approved_size),
    )
