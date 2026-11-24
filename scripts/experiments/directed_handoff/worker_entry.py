"""Run the frozen two-worker fixture. Observe both arms without prompting either model."""

import sys
import threading
from functools import partial

import worker

from patchloop.project.conflict_probe import ConflictProbe
from patchloop.project.coordination import is_live
from patchloop.project.models import RECEIPT_MODES, WORK_SHARING_MODES


def observe(project, stop):
    probe = ConflictProbe(worker.svc, project)
    previous = None
    while not stop.wait(3):
        try:
            live = [j for j in worker.store.projects.tasks(project.id) if is_live(j)]
            if len(live) != 2:
                continue
            a, b = [probe.edits(j) for j in live]
            if not a or not b:
                continue
            paths = probe.readable(a.job, b.job, set(a.changes) & set(b.changes))
            conflicts = []
            for path in paths:
                found = probe.check(a, b, path)
                if found:
                    conflicts.append({"path": path, "version": found.version, "issue": found.issue})
            snapshot = (paths, conflicts)
            if previous != snapshot:
                worker.event("shadow_probe", paths=paths, conflicts=conflicts)
                previous = snapshot
        except Exception as exc:
            worker.event("shadow_probe_error", reason=type(exc).__name__)


def main(mode):
    if mode in ("serial", "free", "split", "sense", "refs"):
        from slice_worker import Admission

        Admission(worker, mode).install()
        mode = "shared_work_v1"
    if mode not in ("off", "directed_v1", "peer_notes_v1", *WORK_SHARING_MODES):
        raise ValueError(mode)
    worker.svc.initialize = partial(worker.svc.initialize, coordination=mode)
    worker.allowed.add("coordinate_task")
    if mode in ("peer_notes_v1", *WORK_SHARING_MODES):
        worker.allowed.add("send_peer_note")
    if mode in WORK_SHARING_MODES:
        worker.allowed.update(
            ("offer_work_part", "accept_work_part", "publish_work_part", "apply_shared_work")
        )
    if mode in RECEIPT_MODES:
        worker.allowed.add("respond_interface")
    stop = threading.Event()
    setup = worker.setup

    def observed_setup():
        project = setup()
        assert project.coordination == mode
        threading.Thread(target=observe, args=(project, stop), daemon=True).start()
        return project

    worker.setup = observed_setup
    try:
        worker.run("parallel")
    finally:
        stop.set()


if __name__ == "__main__":
    main(sys.argv[1])
