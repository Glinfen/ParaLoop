"""Paired, off-peak-only experiment using the archived lab-pc fixtures and graders."""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from patchloop.evaluation.retrieval_cny import offpeak_window
from patchloop.project.models import RECEIPT_MODES, WORK_SHARING_MODES

DATA = Path("/data/PatchLoop")
CLICK = DATA / "parallel-click-20261113"
REPLAY = DATA / "parallel-integrate-1113-r1"
NAT = DATA / "parallel-natural-20261114"
PREVIOUS = DATA / "parallel-delivery-20261114"
HERE = Path(__file__).resolve().parent
MODES = ("off", "directed_v1")
SLICE_MODES = ("serial", "free", "split", "sense", "refs")


def coordination(mode):
    return "shared_work_v1" if mode in SLICE_MODES else mode


CASES = {
    "click": ("click", 60, "8300f4c60d37c1fe7205179c27196e93f14c9282"),
    "bits": ("boltons", 20, "197d26a8ad13df6292b3741f1e5796150e5826c4"),
    "calendar": ("dateutil", 20, "eb5e87d47d451795442990da09e6291cb72a91ee"),
}
IMAGE = "sha256:6367da8ca3ec2f2b2f8e0df241373e8a71f0449536e2346989767ef1a363a036"
PINS = {
    CLICK / "scripts/broker.py": "4e2998fac1a427ac298f5fd5e76542231bd1b9786b0bbc170dd333d13a492f12",
    CLICK / "scripts/relay.py": "8cbf2cca9f7a204963d7fdd039af7121f0ca07e1f89256a1878b5263e15f8b5a",
    PREVIOUS
    / "scripts/worker.py": "95f5bd7874598a68d06132761e27e92b35a3e44e4036ea975e5455db36f6282d",
    PREVIOUS
    / "scripts/fixtures.py": "3ba01ffca7855c8d60b7ae560c26fc78c955d0eafe9cbb4061ada5fc04c78ba9",
    REPLAY
    / "scripts/patch_env.py": "7f2ef5adb7d9115bb660034e2226fd9038c070694368393a78a2e9df8b4560d5",
    REPLAY / "scripts/grade.py": "c2d0cf257d24981d18289d5fcd91ff1bb97569a1a033b7ca831ef5edab20cc1c",
}


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".part")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def output(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def events(log):
    result = []
    if log.exists():
        for line in log.read_text(errors="replace").splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and "event" in value:
                result.append(value)
    return result


def name(root, arm):
    return (
        "pl-handoff-"
        + hashlib.sha256(str(root).encode()).hexdigest()[:8]
        + "-"
        + arm.replace("_", "-")
    )


def prepare(root):
    if not (root / "code/src/patchloop/project/coordination.py").is_file():
        raise ValueError("deploy the committed feature tree under RUN/code first")
    for file, pin in PINS.items():
        if hashlib.sha256(file.read_bytes()).hexdigest() != pin:
            raise ValueError(f"fixture implementation changed: {file}")
    assert output("docker", "image", "inspect", "--format={{.Id}}", IMAGE) == IMAGE
    for subdir in ("inputs", "results", "scripts", "private"):
        (root / subdir).mkdir(exist_ok=True, mode=0o700)
    if not (root / "taskenv").exists():
        (root / "taskenv").symlink_to(REPLAY / "taskenv", target_is_directory=True)
    joint = root / "inputs/cases/click-codex"
    joint.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(CLICK / "scripts/joint.py", joint / "hidden-joint.py")
    pins = {}
    for case, (_, _, sha) in CASES.items():
        dest = root / "inputs" / case
        dest.mkdir(exist_ok=True)
        if case == "click":
            base = CLICK / "inputs/benchtree"
            for label, feature in (("A", 1), ("B", 6)):
                goal = (CLICK / f"inputs/task2068/feature{feature}/feature.md").read_text().strip()
                save(
                    dest / (label + ".json"),
                    {"goal": goal, "checks": [["python", "pilot_check.py", label]]},
                )
            if root.name.startswith("parallel-sense-"):
                # Same public contract and checks. Users need not name the shared callable.
                spec = read(dest / "B.json")
                spec["goal"] = (
                    "When opening an external editor from Click, let callers optionally set the "
                    "CPU priority of the editor process using a process_priority keyword on the "
                    "existing public editing entry point and internal Editor constructor. Accept "
                    "None, low, below_normal, normal, above_normal and high. Invalid values, "
                    "unsupported platforms or OS errors must fall back gracefully. Support "
                    "Windows, macOS and Linux. Defaults and existing editing behavior must "
                    "remain compatible. "
                    "Relevant modules are src/click/_termui_impl.py and src/click/termui.py."
                )
                save(dest / "B.json", spec)
            save(dest / "reg.json", {"checks": [["python", "pilot_check.py", "regression"]]})
            for label in ("A", "B", "regression"):
                shutil.copyfile(CLICK / f"scripts/{label}.py", dest / (label + ".py"))
        else:
            old = PREVIOUS / "inputs" / ("calendar-native" if case == "calendar" else case)
            base = old / "base"
            for file in ("A.json", "B.json", "reg.json", "A.py", "B.py", "regression.py"):
                shutil.copyfile(old / file, dest / file)
        assert output("git", "-C", base, "rev-parse", "HEAD") == sha
        if not (dest / "base").exists():
            (dest / "base").symlink_to(base, target_is_directory=True)
        pins[case] = {
            f.name: hashlib.sha256(f.read_bytes()).hexdigest()
            for f in sorted(dest.iterdir())
            if f.is_file()
        }
    labels = [c + "-" + m for c in CASES for m in MODES]
    # Preserve the audited host-side credential boundary and full request/response archive.
    broker = (CLICK / "scripts/broker.py").read_text()
    broker = broker.replace('arms=("serial","parallel","patchloop")', "arms=" + repr(tuple(labels)))
    location = "        req=urllib.request.Request("
    assert broker.count(location) == 1
    broker = broker.replace(
        location,
        "        from datetime import UTC, datetime\n"
        "        from patchloop.evaluation.retrieval_cny import offpeak_window\n"
        "        if not offpeak_window(datetime.now(UTC), 1200):\n"
        '            self.send_error(503, "off-peak window too short");return\n' + location,
    )
    (root / "scripts/broker.py").write_text(broker)
    save(
        root / "results/protocol.json",
        {
            "source": (root / "revision").read_text().strip(),
            "model": "deepseek-flash",
            "reasoning": "high",
            "arms": list(MODES),
            "cases": CASES,
            "image": IMAGE,
            "deadline_seconds": 1500,
            "workers_per_arm": 2,
            "fixture_sha256": pins,
            "harness_sha256": {str(f): h for f, h in PINS.items()},
            "primary": (
                "time from A arrival to both original jobs delivered "
                "at an independently passing published revision"
            ),
            "first_task": "A arrival to its own delivered SHA passing A and original regression",
            "first_task_time_includes_independent_scoring": False,
            "comparison": (
                "Same frozen worker, tool schema, release, acceptance, trajectories and grader. "
                "Serial admits B after A; free admits B on arrival; split checks named shared "
                "callables and only for a match drafts new B files privately during A. The B "
                "wiring phase reads A's delivered version and may adopt those exact private bytes. "
                "A late draft never delays B. Sense adds a blinded semantic decision only on a "
                "structural miss. Draft and classifier calls count toward the same arm."
                if all(m in SLICE_MODES for m in MODES)
                else "identical notices, receipt schema, prompts, sharing tools and joint grading; "
                "a relevant managed write after notice admission may skip the response in the "
                "optional arm and must have a versioned response in the required arm"
                if MODES == RECEIPT_MODES
                else "identical peer briefs and short messages; optional work ownership agreement "
                "and immutable, consent-based code/test transfer in treatment only"
                if "shared_work_v1" in MODES
                else "independent versus directed coordination"
            ),
            "secondary": [
                "repair jobs",
                "hidden checks",
                "shadow text-conflict opportunities",
                "notes admitted",
                "usage",
                "scorer seconds",
            ],
        },
    )


def make(root, case, mode):
    arm = case + "-" + mode
    area = root / "arms" / arm
    paths = {p: area / p for p in ("work", "home", "public", "visible")}
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    results = root / "results" / arm
    results.mkdir(parents=True, exist_ok=True)
    inputs = root / "inputs" / case
    repo = paths["work"] / "repo"
    if not repo.exists():
        output("git", "init", "-q", repo)
        output(
            "git",
            "-C",
            repo,
            "fetch",
            "-q",
            "--no-tags",
            "--depth=1",
            (inputs / "base").resolve().as_uri(),
            CASES[case][2],
        )
        output("git", "-C", repo, "checkout", "-q", "--detach", "FETCH_HEAD")
    if (
        output("git", "-C", repo, "rev-parse", "HEAD") != CASES[case][2]
        or output("git", "-C", repo, "rev-list", "--all", "HEAD", "--count") != "1"
        or output("git", "-C", repo, "remote")
    ):
        raise RuntimeError("worker has an unexpected input revision or reference")
    if (paths["public"] / "begin").exists() or (repo / ".patchloop").exists():
        raise RuntimeError(f"{arm} already started; preserve its records")
    (paths["home"] / ".gitconfig").write_text(
        "[user]\n name = Study\n email = study@invalid.local\n"
    )
    for source in (
        PREVIOUS / "scripts/worker.py",
        REPLAY / "scripts/patch_env.py",
        CLICK / "scripts/relay.py",
        HERE / "worker_entry.py",
        inputs / "reg.json",
    ):
        shutil.copyfile(source, paths["public"] / source.name)
    if mode in SLICE_MODES:
        from slice_worker import adapt_driver

        driver = paths["public"] / "worker.py"
        driver.write_text(adapt_driver(driver.read_text()))
        shutil.copyfile(HERE / "slice_worker.py", paths["public"] / "slice_worker.py")
    shutil.copyfile(inputs / "regression.py", paths["visible"] / "regression.py")
    socket_dir = root / "sockets" / arm
    socket_dir.mkdir(parents=True, exist_ok=True)
    mounts = [
        (
            p,
            "/" + k if k == "work" else "/home/pilot" if k == "home" else "/pilot/" + k,
            "rw" if k in {"work", "home"} else "ro",
        )
        for k, p in paths.items()
    ]
    mounts.extend(
        [
            (
                PREVIOUS / ("inputs/bin-pytest" if case == "calendar" else "inputs/bin"),
                "/pilot/bin-tools",
                "ro",
            ),
            (REPLAY / "taskenv" if case == "click" else NAT / "taskenv", "/pilot/taskenv", "ro"),
            (REPLAY / "runtimeenv", "/pilot/runtime", "ro"),
            (socket_dir, "/pilot/socket", "ro"),
        ]
    )
    if coordination(mode) in ("peer_notes_v1", *WORK_SHARING_MODES):
        mounts.extend(
            [
                (root / "code/src", "/pilot/code/src", "ro"),
                (root / "code/providers.toml", "/pilot/code/providers.toml", "ro"),
            ]
        )
    else:
        mounts.append((root / "code", "/pilot/code", "ro"))
    container = name(root, arm)
    command = [
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        container,
        "--network",
        "none",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--pids-limit",
        "224",
        "--cpus",
        "2",
        "--memory",
        "4g",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-w",
        "/work/repo",
        "--entrypoint",
        "/usr/bin/python3",
    ]
    env = {
        "HOME": "/home/pilot",
        "PATH": "/pilot/bin-tools:/usr/local/bin:/usr/bin:/bin",
        "PYTHONPATH": "/pilot/code/src",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LC_ALL": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        "DEEPSEEK_API_KEY": "pilot-only",
        "DEEPSEEK_BASE_URL": "http://127.0.0.1:8311",
    }
    for key, val in env.items():
        command.extend(["-e", key + "=" + val])
    for src, dst, permission in mounts:
        command.extend(["-v", f"{src}:{dst}:{permission}"])
    output(*command, IMAGE, "/pilot/public/relay.py")
    pkg = CASES[case][0]
    probe = (
        f"import {pkg},sys;from pathlib import Path;"
        f"assert Path({pkg}.__file__).resolve().is_relative_to('/work/repo');"
        f"print(sys.prefix,{pkg}.__file__)"
    )
    direct = output("docker", "exec", container, "python", "-c", probe)
    assert direct.startswith("/pilot/taskenv ")
    feature = output(
        "docker",
        "exec",
        container,
        "/pilot/runtime/bin/python",
        "-c",
        "import patchloop.project.coordination as c;print(c.__file__)",
    )
    assert feature.startswith("/pilot/code/src/")
    save(
        results / "environment.json",
        {"runtime": feature, "repository_import": direct, "base": CASES[case][2], "mode": mode},
    )
    return container


def stop_container(root, arm):
    subprocess.run(
        ["docker", "stop", "--time", "3", name(root, arm)], capture_output=True, timeout=30
    )


def run_arm(root, case, mode, barrier):
    arm = case + "-" + mode
    folder = root / "results" / arm
    area = root / "arms" / arm
    inputs = root / "inputs" / case
    log = folder / "events.jsonl"

    def expose(label):
        shutil.copyfile(inputs / (label + ".py"), area / "visible" / (label + ".py"))
        temp = area / "public" / (label + ".part")
        shutil.copyfile(inputs / (label + ".json"), temp)
        temp.replace(area / "public" / (label + ".json"))

    try:
        container = make(root, case, mode)
        with log.open("x") as stream:
            proc = subprocess.Popen(
                [
                    "docker",
                    "exec",
                    container,
                    "/pilot/runtime/bin/python",
                    "-u",
                    "/pilot/public/worker_entry.py",
                    mode,
                ],
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
            deadline = time.monotonic() + 150
            while not any(e["event"] == "ready" for e in events(log)):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(f"{arm} initialization failed; inspect {log}")
                time.sleep(0.25)
            barrier.wait(150)
            expose("A")
            start = time.time()
            tmp = area / "public/clock.part"
            tmp.write_text(str(start))
            tmp.replace(area / "public/begin")
            delay = CASES[case][1]
            time.sleep(max(0, start + delay - time.time()))
            expose("B")
            save(folder / "arrivals.json", {"A": start, "B": time.time(), "scheduled_delay": delay})
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=max(1, start + 1550 - time.time()))
    finally:
        stop_container(root, arm)
    repo = area / "work/repo"
    all_events = events(log)
    last = next((e for e in reversed(all_events) if e["event"] == "submission"), None)
    with (
        sqlite3.connect(repo / ".patchloop/patchloop.db") as source,
        sqlite3.connect(folder / "coordination.sqlite") as dest,
    ):
        source.backup(dest)
        project = json.loads(source.execute("SELECT payload_json FROM projects").fetchone()[0])
        assert project["coordination"] == coordination(mode)
        journal = [
            json.loads(row[0])
            for row in source.execute(
                "SELECT payload_json FROM session_events WHERE type LIKE 'project/%' "
                "OR type='input/admitted' ORDER BY created_at"
            )
        ]
        jobs = [
            json.loads(row[0]) for row in source.execute("SELECT payload_json FROM project_tasks")
        ]
    sha = project["accepted_sha"]
    if last and last["sha"] != sha:
        raise RuntimeError("terminal receipt and published project head disagree")
    assert (
        output(
            "git", "-C", repo, "rev-parse", f"refs/patchloop/projects/{project['id']}/integrated"
        )
        == sha
    )
    (folder / "final.diff").write_bytes(
        subprocess.check_output(["git", "-C", repo, "diff", "--binary", CASES[case][2], sha])
    )
    admissions = {
        e["data"].get("event_id"): e["timestamp"] for e in journal if e["type"] == "input/admitted"
    }
    notes = [
        {**e, "admitted_at": admissions.get(e["id"])}
        for e in journal
        if e["type"].startswith("project/")
    ]
    if mode == "off" and notes:
        raise RuntimeError("control received coordination data")
    save(folder / "handoffs.json", notes)
    if coordination(mode) in ("peer_notes_v1", *WORK_SHARING_MODES):
        frozen = folder / "frozen-inputs"
        frozen.mkdir(exist_ok=True)
        for j in jobs:
            if j["artifact_sha"]:
                pinned = f"refs/patchloop/projects/{project['id']}/inputs/{j['id']}"
                assert output("git", "-C", repo, "rev-parse", pinned) == j["artifact_sha"]
                (frozen / (j["id"] + ".diff")).write_bytes(
                    subprocess.check_output(
                        ["git", "-C", repo, "diff", "--binary", j["start_sha"], j["artifact_sha"]]
                    )
                )
                save(
                    frozen / (j["id"] + ".json"),
                    {
                        k: j[k]
                        for k in (
                            "id",
                            "request_id",
                            "start_sha",
                            "artifact_sha",
                            "delivery_sha",
                            "finished_at",
                        )
                    },
                )
    wire = []
    for meta in sorted((root / "results/wire" / arm).glob("*/meta.json")):
        m = read(meta)
        usage = None
        try:
            obj = json.loads(gzip.decompress((meta.parent / "response.gz").read_bytes()))
            usage = obj.get("usage")
        except (OSError, ValueError, EOFError):
            pass
        wire.append({**m, "trace": meta.parent.name, "usage": usage})
    save(folder / "wire-index.json", wire)
    save(
        folder / "execution.json",
        {
            "case": case,
            "arm": mode,
            "accepted_sha": sha,
            "submission": last,
            "repairs": sum(bool(j.get("repair_for")) for j in jobs),
            "submission_seconds": last["elapsed"] if last else None,
            "both_delivered": bool(last and last["both_delivered"]),
            "opportunities": sorted(
                {
                    s["issue"]
                    for e in all_events
                    if e["event"] == "shadow_probe"
                    for s in e["conflicts"]
                }
            ),
            "shadow_errors": sum(e["event"] == "shadow_probe_error" for e in all_events),
            "handoffs": [
                {"kind": e["type"], "at": e["timestamp"], "admitted": bool(e["admitted_at"])}
                for e in notes
            ],
            "requests": len(wire),
            "responses_with_usage": sum(w["usage"] is not None for w in wire),
            "reported_total_tokens": sum((w["usage"] or {}).get("total_tokens", 0) for w in wire),
        },
    )


def check_grader(root, case):
    base = root / "inputs" / case / "base"
    if case == "click":
        sys.path.insert(0, str(REPLAY / "scripts"))
        import grade

        grade.ROOT = root
        good_repo = CLICK / "arms/parallel/work/repo"
        good = "6e22b1f1ce5dbdbf2dc807e3665fc090e7598665"

        def joint(repo, sha, label):
            scored = grade.grade("preflight/" + label, "click-codex", repo, sha, ("joint",))
            return scored["checks"]["joint"]["exit"] == 0
    else:
        sys.path.insert(0, str(PREVIOUS / "scripts"))
        import fixtures

        historical = ("calendar_native" if case == "calendar" else case) + "-parallel"
        good_repo = PREVIOUS / "arms" / historical / "work/repo"
        previous_result = read(PREVIOUS / "results" / historical / "result.json")
        assert previous_result["jointly_delivered"]
        good = previous_result["sha"]

        def joint(repo, sha, label):
            with tempfile.TemporaryDirectory() as tmp:
                tree = Path(tmp) / "tree"
                fixtures.export(repo, sha, tree)
                pkg = CASES[case][0]
                guard = (
                    f"import {pkg} as pkg\nfrom pathlib import Path\n"
                    "assert Path(pkg.__file__).resolve().is_relative_to('/work')\n"
                )
                result = fixtures.in_box(tree, "script", guard + fixtures.CASES[case][5])
            return result["exit"] == 0

    rejected = joint(base, CASES[case][2], case + "-base")
    accepted = joint(good_repo, good, case + "-reference")
    if rejected or not accepted:
        raise RuntimeError(f"{case} joint grader calibration failed: {rejected=}, {accepted=}")
    save(
        root / "results/calibration" / (case + ".json"),
        {
            "base": CASES[case][2],
            "base_passes": rejected,
            "reference": good,
            "reference_passes": accepted,
        },
    )


def score(root, case, mode):
    arm = case + "-" + mode
    folder = root / "results" / arm
    repo = root / "arms" / arm / "work/repo"
    execution = read(folder / "execution.json")
    start = time.monotonic()
    if case == "click":
        sys.path.insert(0, str(REPLAY / "scripts"))
        import grade

        grade.ROOT = root
        data = grade.grade(arm, "click-codex", repo, execution["accepted_sha"])
        checks = {k: v["exit"] == 0 for k, v in data["checks"].items()}
    else:
        sys.path.insert(0, str(PREVIOUS / "scripts"))
        import fixtures

        checks = fixtures.grade(case, repo, execution["accepted_sha"], folder / "grading")
    true_joint = execution["both_delivered"] and all(checks.values())
    result = {
        **execution,
        "checks": checks,
        "jointly_delivered": true_joint,
        "independent_scoring_seconds": round(time.monotonic() - start, 3),
        "joint_delivery_seconds": execution["submission_seconds"] if true_joint else None,
    }
    if coordination(mode) in ("peer_notes_v1", *WORK_SHARING_MODES):
        with sqlite3.connect(folder / "coordination.sqlite") as db:
            job = json.loads(
                db.execute(
                    "SELECT payload_json FROM project_tasks WHERE request_id='A'"
                ).fetchone()[0]
            )
        first_sha = job["delivery_sha"]
        first_ok = False
        if first_sha == execution["accepted_sha"] and first_sha:
            first_ok = checks["A"] and checks["regression"]
        elif first_sha and case == "click":
            first = grade.grade(
                arm + "-first-A", "click-codex", repo, first_sha, ("A", "regression")
            )
            first_ok = all(v["exit"] == 0 for v in first["checks"].values())
        elif first_sha:
            first = fixtures.grade(case, repo, first_sha, folder / "first-A-grading")
            first_ok = first["A"] and first["regression"]
        arrival = read(folder / "arrivals.json")["A"]
        result["first_A"] = {
            "revision": first_sha,
            "passed": first_ok,
            "requested": arrival,
            "seconds": round(datetime.fromisoformat(job["finished_at"]).timestamp() - arrival, 3)
            if first_sha and first_ok
            else None,
        }
    save(folder / "result.json", result)
    print(arm, true_joint, result["joint_delivery_seconds"], checks, flush=True)


def run(root):
    if not (root / "results/preflight.json").exists():
        raise RuntimeError("run preflight first")
    if not offpeak_window(datetime.now(UTC), 3600):
        raise RuntimeError("outside an admitted DeepSeek off-peak window")
    broker = None
    credential = root / "private/credential"
    try:
        broker = subprocess.Popen([sys.executable, "-u", root / "scripts/broker.py"])
        for _ in range(100):
            if broker.poll() is not None:
                raise RuntimeError("model broker stopped during startup")
            if (root / "private/broker.pid").exists() and not credential.exists():
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("model broker is not ready")
        for case in CASES:
            unfinished = [
                m
                for m in MODES
                if not (root / "results" / (case + "-" + m) / "execution.json").exists()
            ]
            if unfinished:
                if not offpeak_window(datetime.now(UTC), 2800):
                    raise RuntimeError("insufficient off-peak time for next pair")
                barrier = threading.Barrier(len(unfinished))
                with concurrent.futures.ThreadPoolExecutor(len(unfinished)) as pool:
                    pending = [pool.submit(run_arm, root, case, m, barrier) for m in unfinished]
                    for job in pending:
                        job.result()
            # Offline scoring runs after both measured workers stop.
            for mode in MODES:
                if not (root / "results" / (case + "-" + mode) / "result.json").exists():
                    subprocess.run(
                        [sys.executable, __file__, "score", str(root), case, mode], check=True
                    )
        save(
            root / "results/complete.json",
            {"cells": len(CASES) * len(MODES), "completed": datetime.now(UTC).isoformat()},
        )
    finally:
        credential.unlink(missing_ok=True)
        (root / "results/stop-broker").touch()
        if broker:
            try:
                broker.wait(timeout=8)
            except subprocess.TimeoutExpired:
                broker.terminate()
                broker.wait(timeout=8)
        (root / "private/broker.pid").unlink(missing_ok=True)


def main():
    import fcntl

    p = argparse.ArgumentParser()
    p.add_argument("action", choices=("preflight", "run", "score", "check-grader"))
    p.add_argument("root", type=Path)
    p.add_argument("case", nargs="?")
    p.add_argument("mode", nargs="?")
    args = p.parse_args()
    root = args.root.resolve(strict=True)
    global MODES, CASES
    if root.parent != DATA or not root.name.startswith(
        (
            "parallel-handoff-", "parallel-workshare-", "parallel-receipt-",
            "parallel-slice-", "parallel-sense-",
        )
    ):
        raise ValueError("expected a dedicated handoff or work-sharing run under /data/PatchLoop")
    if root.name.startswith(("parallel-slice-", "parallel-sense-")):
        MODES = (
            ("split", "sense")
            if root.name.startswith("parallel-sense-")
            else ("serial", "free", "split")
        )
        CASES = {name: CASES[name] for name in ("click", "bits")}
        if root.name.endswith("-refs"):
            MODES = ("refs",)
    elif root.name.startswith(("parallel-workshare-", "parallel-receipt-")):
        MODES = (
            RECEIPT_MODES
            if root.name.startswith("parallel-receipt-")
            else ("peer_notes_v1", "shared_work_v1")
        )
        CASES = {name: CASES[name] for name in ("click", "bits")}
    if args.action in {"score", "check-grader"} and args.case not in CASES:
        p.error("unknown case")
    if args.action == "score" and args.mode not in MODES:
        p.error("unknown arm")
    if args.action == "score":
        score(root, args.case, args.mode)
        return
    if args.action == "check-grader":
        check_grader(root, args.case)
        return
    with (root / "experiment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "preflight":
            prepare(root)
            for case in CASES:
                subprocess.run(
                    [sys.executable, __file__, "check-grader", str(root), case], check=True
                )
                for mode in MODES:
                    try:
                        make(root, case, mode)
                    finally:
                        stop_container(root, case + "-" + mode)
            save(
                root / "results/preflight.json",
                {
                    "containers": len(MODES) * len(CASES),
                    "model_calls": 0,
                    "at": datetime.now(UTC).isoformat(),
                },
            )
            print(f"{len(MODES) * len(CASES)} isolated environments ready; no provider calls")
        else:
            (root / "results/stop-broker").unlink(missing_ok=True)
            run(root)


if __name__ == "__main__":
    main()
