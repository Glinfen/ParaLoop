"""Start a prepared work-sharing trial when provider time becomes available."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import lab

from patchloop.evaluation.retrieval_cny import BEIJING, offpeak_window


def main(root: Path) -> None:
    root = root.resolve(strict=True)
    if root.parent != lab.DATA or not root.name.startswith(
        ("parallel-workshare-", "parallel-receipt-")
    ):
        raise ValueError("expected a dedicated work-sharing run")
    results = root / "results"
    if lab.read(results / "preflight.json")["containers"] != 4:
        raise ValueError("incomplete preflight")
    if not (root / "private/credential").is_file():
        raise ValueError("missing private broker credential")
    with (root / "launch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = datetime.now(UTC)
        start = now
        if not offpeak_window(now, 3600):
            start = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            while not offpeak_window(start, 3600):
                start += timedelta(minutes=1)
        lab.save(
            results / "launch.json",
            {
                "status": "scheduled",
                "pid": os.getpid(),
                "queued_at": now.isoformat(),
                "earliest_start_beijing": start.astimezone(BEIJING).isoformat(),
            },
        )
        try:
            while not offpeak_window(datetime.now(UTC), 3600):
                time.sleep(max(1, min(30, (start - datetime.now(UTC)).total_seconds())))
            lab.save(
                results / "launch.json",
                {
                    "status": "running",
                    "pid": os.getpid(),
                    "started": datetime.now(UTC).isoformat(),
                },
            )
            subprocess.run([sys.executable, "-u", lab.__file__, "run", str(root)], check=True)
            report = (
                "receipt_report.py"
                if root.name.startswith("parallel-receipt-")
                else "work_report.py"
            )
            subprocess.run(
                [sys.executable, "-u", Path(__file__).with_name(report), str(root)],
                check=True,
            )
        except BaseException as exc:
            lab.save(
                results / "launch.json",
                {
                    "status": "failed",
                    "ended": datetime.now(UTC).isoformat(),
                    "cause": type(exc).__name__,
                },
            )
            raise
        finally:
            (root / "private/credential").unlink(missing_ok=True)
        lab.save(
            results / "launch.json", {"status": "complete", "ended": datetime.now(UTC).isoformat()}
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
