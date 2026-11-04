"""Drain agent-created processes through Harbor's public lifecycle hooks.

Docker exec cancellation does not terminate the process inside the container.
Before shared verification, preserve the pre-agent processes and stop all new
ones. Linux pidfds prevent PID reuse from targeting an unrelated process.
This changes neither the agent loop nor the official verifier.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path


def process_table() -> dict[str, dict]:
    rows = {}
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            raw = (path / "stat").read_text()
            fields = raw[raw.rfind(")") + 2 :].split()
            rows[path.name] = {
                "parent": fields[1],
                "start": fields[19],
                "state": fields[0],
            }
        except (OSError, ValueError, IndexError):
            continue
    return rows


def candidates(rows: dict, baseline: dict, observer: str) -> dict:
    """Keep PID 1, the observer's ancestry and original process identities."""
    protected = {"1"}
    services = {
        pid
        for pid, row in rows.items()
        if pid != "1" and row["start"] == baseline.get(pid, {}).get("start")
    }
    while True:
        expanded = services | {pid for pid, row in rows.items() if row["parent"] in services}
        if expanded == services:
            break
        services = expanded
    protected.update(services)
    current = observer
    seen = set()
    while current in rows and current not in seen:
        seen.add(current)
        protected.add(current)
        current = rows[current]["parent"]
    return {
        pid: row
        for pid, row in rows.items()
        if pid not in protected
        and row["state"] not in {"Z", "X"}
        and row["start"] != baseline.get(pid, {}).get("start")
    }


def container_operation(payload: dict) -> dict:
    if not Path("/.dockerenv").exists() or socket.gethostname() != payload["hostname"]:
        raise RuntimeError("process guard container identity mismatch")
    rows = process_table()
    if payload["phase"] == "snapshot":
        rows.pop(str(os.getpid()), None)
        return {"hostname": socket.gethostname(), "processes": rows}
    if payload["phase"] != "quiesce" or not payload["baseline"].get("1"):
        raise RuntimeError("missing pre-agent process baseline")
    baseline = payload["baseline"]
    held: dict[str, tuple[int, str]] = {}
    try:
        # Stop parents and descendants first, then rescan for forks in flight.
        for _ in range(12):
            targets = candidates(process_table(), baseline, str(os.getpid()))
            additions = {
                pid: row
                for pid, row in targets.items()
                if pid not in held or held[pid][1] != row["start"]
            }
            if not additions:
                break
            for pid, row in additions.items():
                try:
                    descriptor = os.pidfd_open(int(pid))
                except ProcessLookupError:
                    continue
                if process_table().get(pid, {}).get("start") != row["start"]:
                    os.close(descriptor)
                    continue
                if pid in held:
                    os.close(held.pop(pid)[0])
                held[pid] = (descriptor, row["start"])
                with contextlib.suppress(ProcessLookupError):
                    signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
        else:
            raise RuntimeError("agent processes did not stop for quiescence")
    finally:
        for descriptor, _ in held.values():
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(descriptor)
    deadline = time.monotonic() + 5
    while candidates(process_table(), baseline, str(os.getpid())):
        if time.monotonic() >= deadline:
            raise RuntimeError("agent processes remained before verification")
        time.sleep(0.05)
    return {
        "hostname": socket.gethostname(),
        "killed": {pid: start for pid, (_, start) in held.items()},
    }


async def docker(*args: str, stdin: dict | None = None) -> str:
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(json.dumps(stdin).encode() if stdin is not None else None),
            timeout=40,
        )
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError(
            f"Harbor process guard failed: {stderr.decode(errors='replace')[-1500:]}"
        )
    return stdout.decode()


class AgentProcessGuard:
    """One guard per Job; events and errors remain under official Trial control."""

    def __init__(self, job_directory: Path):
        self.job_directory = job_directory
        self.baselines: dict[str, dict] = {}

    def save(self, event, phase: str, record: dict) -> None:
        target = self.job_directory / event.trial_name / "process-guard"
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{phase}.json").write_text(json.dumps(record, indent=2))

    async def start(self, event) -> None:
        project = event.trial_name.lower() + "__env"
        ids = (
            await docker(
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                "label=com.docker.compose.service=main",
            )
        ).split()
        if len(ids) != 1:
            raise RuntimeError("expected one Harbor main container for process guard")
        info = json.loads(await docker("inspect", ids[0]))[0]
        container = info["Id"]
        hostname = info["Config"]["Hostname"]
        snapshot = json.loads(
            await docker(
                "exec",
                "-i",
                "--user",
                "0",
                container,
                "/opt/patchloop-runtime/bin/python3",
                "/opt/patchloop/benchmarks/harbor_process_guard.py",
                stdin={"phase": "snapshot", "hostname": hostname},
            )
        )
        record = {"container": container, **snapshot, "recorded_at": time.time()}
        self.baselines[event.trial_name] = record
        self.save(event, "start", record)

    async def end(self, event) -> None:
        baseline = self.baselines.pop(event.trial_name)
        result = json.loads(
            await docker(
                "exec",
                "-i",
                "--user",
                "0",
                baseline["container"],
                "/opt/patchloop-runtime/bin/python3",
                "/opt/patchloop/benchmarks/harbor_process_guard.py",
                stdin={
                    "phase": "quiesce",
                    "hostname": baseline["hostname"],
                    "baseline": baseline["processes"],
                },
            )
        )
        self.save(event, "end", {**result, "recorded_at": time.time()})


if __name__ == "__main__":
    print(json.dumps(container_operation(json.load(sys.stdin))))
