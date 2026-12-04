"""Drive a disposable ParallACT container through public PatchLoop commands."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from patchloop import locking
from patchloop.domain import TaskBudget
from patchloop.execution.approvals import ApprovalService
from patchloop.persistence import SQLiteStore

BUDGET = Path(__file__).with_name("repository_task_budget.json")
DB = Path.cwd() / ".patchloop" / "patchloop.db"
TERMINAL = {"delivered", "development_failed", "needs_attention", "cancelled", "environment_error"}
ALLOWED = {
    "workspace.open_worktree",
    "workspace.verify",
    "workspace.initialize_project_ref",
    "workspace.commit",
    "workspace.pin_project_input",
    "workspace.publish_project",
    "workspace.close",
    "write_file",
    "create_file",
    "edit_file",
    "apply_patch",
    "replace_text",
    "replace_in_file",
    "restore_file",
    "inspect_command_changes",
    "accept_command_changes",
    "run_tests",
    "run_command",
    "exec_command",
    "write",
    "apply_edits",
    "run_verification",
}


def emit(event, **data):
    print(json.dumps({"at": time.time(), "event": event, **data}, ensure_ascii=False), flush=True)


def project(*args, expected=(0,)):
    cmd = [sys.executable, "-m", "patchloop", "project", *args]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    if p.returncode not in expected:
        raise RuntimeError(
            f"project {args[0]} exited {p.returncode}: {(p.stderr or p.stdout)[-2500:]}"
        )
    return json.loads(p.stdout)


def approve(db, aid):
    if not aid:
        return
    try:
        with sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5) as reader:
            row = reader.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()
        if not row or row[0] != "pending":
            return
        item = db.get_approval(aid)
        if item.status == "pending":
            effect = db.get_effect(item.effect_id)
            tool = effect.tool_name
            if effect.action_descriptor and effect.action_descriptor.large_deletions:
                ApprovalService(db).decide_current(
                    aid,
                    approved=False,
                    source="natural-session-isolated-operator",
                    reason="Large deletion requires operator review. Candidate retained.",
                )
                emit("large_deletion_requires_operator", id=aid, tool=tool)
                return
            if tool not in ALLOWED:
                raise RuntimeError(f"unexpected operation {tool}")
            ApprovalService(db).decide_current(
                aid, approved=True, source="natural-session-isolated-operator"
            )
            emit("approval", id=aid, tool=tool)
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 255) not in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise
        emit("approval_poll_busy", id=aid)


def check_budget(configured):
    expected = TaskBudget.for_new_task(**json.loads(BUDGET.read_bytes()))
    if configured != expected.model_dump(mode="json"):
        raise RuntimeError("project did not freeze the configured benchmark budget")


def init():
    from parallact_preflight import run_preflight

    db = SQLiteStore(DB)
    environment = Path(os.environ["PARALLACT_ENVIRONMENT"])
    prepared = json.loads(environment.read_bytes())
    if Path(prepared["repository"]).resolve(strict=True) != Path.cwd().resolve():
        raise ValueError("ParallACT environment does not match this checkout")
    emit("worker_preflight", **run_preflight(environment))
    code_index = os.environ.get("PARALLACT_CODE_INDEX") == "1"
    for _ in range(8):
        p = project(
            "init",
            "--task-budget",
            str(BUDGET),
            "--sandbox",
            "docker",
            "--sandbox-image",
            prepared["image"],
            "--command-execution-policy",
            "sandboxed_argv_v1",
            "--command-workdir-policy",
            "repository_relative_v1",
            "--coordination",
            "intent_advisory_v1",
            "--provider-profile",
            "openai-wide",
            "--model",
            "gpt-6-luna",
            "--provider-config",
            os.environ["PARALLACT_PROVIDER_CONFIG"],
            *(["--code-index"] if code_index else []),
            expected=(0, 10),
        )
        if p["status"] == "active":
            check_budget(p.get("task_budget"))
            if p["multilingual_code_index"] != code_index:
                raise RuntimeError("project did not freeze the requested code-index configuration")
            assert p["max_workers"] == 8 and not db.projects.tasks(p["project_id"])
            assert not p["verification_ids"]
            emit("ready", project=p)
            return
        approve(db, p["approval_id"])
    raise RuntimeError("project initialization did not converge")


def drive(pid, n, resume=False, paused_session=None):
    db = SQLiteStore(DB)
    budget = db.projects.get(pid).task_budget
    check_budget(budget.model_dump(mode="json") if budget else None)
    previous = db.projects.tasks(pid)
    if resume:
        assert len([j for j in previous if not j.repair_for]) == n
    else:
        assert not previous
    proc = subprocess.Popen(
        [sys.executable, __file__, "dispatch", pid], stdout=sys.stderr, stderr=sys.stderr
    )
    start = time.time()
    last = None
    ts = 0
    external = None
    last_resume = 0
    try:
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"dispatcher terminated {proc.returncode}")
            pr, jobs = db.projects.snapshot(pid)
            with sqlite3.connect(DB, timeout=8) as conn:
                rows = conn.execute(
                    "SELECT j.session_id,w.repository_path,w.lease_expires_at "
                    "FROM workspace_leases w "
                    "JOIN project_tasks j ON w.task_id='project-dev-'||j.id WHERE j.project_id=?",
                    (pid,),
                )
                now = datetime.now(UTC)
                writes = {
                    sid: path
                    for sid, path, expires in rows
                    if (
                        datetime.fromisoformat(expires) > now
                        if expires
                        else locking.occupied(locking.session_path(DB, sid))
                    )
                }
            state = {
                "jobs": {j.id: [j.status.value, j.phase, j.approval_id] for j in jobs},
                "writers": writes,
                "sequence": pr.delivery_sequence,
                "accepted": pr.accepted_sha,
            }
            if state != last or time.time() - ts > 15:
                emit("snapshot", **state)
                last = state
                ts = time.time()
            for j in jobs:
                approve(db, j.approval_id)
            # A benchmark observer shutdown can request a real runtime pause. Only the
            # operator-specified original session is eligible for native continuation.
            if paused_session:
                job = next(j for j in jobs if j.session_id == paused_session)
                task = db.get_task(job.runtime_id)
                if external and external.poll() is not None:
                    if external.returncode not in (0, 1, 10, 11, 14):
                        raise RuntimeError(f"session continuation exited {external.returncode}")
                    external = None
                if job.status.value != "needs_attention":
                    paused_session = None
                elif job.phase != "runtime_control" or job.reason != "task paused":
                    raise RuntimeError("original pause no longer matches observer interruption")
                elif task.status.value not in ("completed", "cancelled", "failed"):
                    if task.runtime_condition.value == "recovery_required":
                        raise RuntimeError("session requires explicit outcome reconciliation")
                    pending = [a for a in db.list_approvals(task.id) if a.status == "pending"]
                    for record in pending:
                        approve(db, record.id)
                    if external is None and not pending and time.monotonic() - last_resume > 3:
                        external = subprocess.Popen(
                            [
                                sys.executable,
                                "-m",
                                "patchloop",
                                "session",
                                "resume",
                                paused_session,
                            ],
                            stdout=sys.stderr,
                            stderr=sys.stderr,
                        )
                        last_resume = time.monotonic()
                        emit("resume_existing_session", session=paused_session)
            originals = [j for j in jobs if not j.repair_for]
            if (
                not paused_session
                and len(originals) == n
                and all(j.status.value in TERMINAL for j in originals)
            ):
                emit("all_originals_terminal", count=n)
                break
            if time.time() - start > 7200:
                raise TimeoutError("project execution deadline")
            time.sleep(0.15)
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=45)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=15)
    emit("dispatcher_stopped", exit=proc.returncode)


if __name__ == "__main__":
    if sys.argv[1] == "preflight":
        from parallact_preflight import main as preflight

        preflight(sys.argv[2:])
    elif sys.argv[1] == "dispatch":
        from parallact_sandbox import dispatch

        dispatch(Path(os.environ["PARALLACT_ENVIRONMENT"]), sys.argv[2])
    elif sys.argv[1] == "init":
        init()
    else:
        drive(
            sys.argv[2],
            int(sys.argv[3]),
            resume=sys.argv[1] in ("resume", "resume-interrupted"),
            paused_session=sys.argv[4] if sys.argv[1] == "resume-interrupted" else None,
        )
