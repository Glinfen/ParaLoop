"""Opt-in local/CI provenance for integration JUnit evidence; never reads .env."""

from __future__ import annotations

import hashlib
import importlib.metadata
import ipaddress
import json
import platform
import socket
import subprocess
import sys
from pathlib import Path

import pytest


def source_snapshot(root: Path) -> dict:
    names = (
        subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root
        )
        .decode("utf-8")
        .split("\0")
    )
    names = sorted(
        set(
            name
            for name in names
            if name.startswith(("src/", "tests/", "benchmarks/", ".github/"))
            or name in {"pyproject.toml", "uv.lock", "providers.toml", "AGENTS.md"}
        )
    )
    files = {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in names
        if (root / name).is_file()
    }
    return {
        "source_revision": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
        "files": files,
    }


def pytest_addoption(parser):
    parser.addoption("--stability-evidence-dir", type=Path)
    parser.addoption("--stability-run-label", default="pytest")


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    if session.config.getoption("stability_evidence_dir") is None:
        return
    root = Path(session.config.rootpath)
    session._stability_source = source_snapshot(root)
    session._stability_nodes = []
    # Fail closed for unexpected external transport, while retaining actual loopback HTTP.
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def check(address):
        if isinstance(address, tuple):
            host = address[0]
            if host != "localhost":
                try:
                    allowed = ipaddress.ip_address(host).is_loopback
                except ValueError:
                    allowed = False
                if not allowed:
                    raise RuntimeError("integration stability disallows external sockets")

    def connect(sock, address):
        check(address)
        return original_connect(sock, address)

    def connect_ex(sock, address):
        check(address)
        return original_connect_ex(sock, address)

    session._stability_socket_originals = (original_connect, original_connect_ex)
    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex


def pytest_collection_finish(session):
    if hasattr(session, "_stability_source"):
        session._stability_nodes = [item.nodeid for item in session.items]


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    destination = session.config.getoption("stability_evidence_dir")
    if destination is None:
        return
    socket.socket.connect, socket.socket.connect_ex = session._stability_socket_originals
    destination.mkdir(parents=True, exist_ok=True)
    label = session.config.getoption("stability_run_label")
    snapshot = session._stability_source
    current = source_snapshot(Path(session.config.rootpath))
    junit = session.config.getoption("xmlpath", default=None)
    evidence = {
        **snapshot,
        "source_unchanged": current == snapshot,
        "exit_code": int(exitstatus),
        "python": sys.executable,
        "version": sys.version,
        "platform": platform.platform(),
        "capabilities": [
            "windows" if sys.platform == "win32" else "linux",
            "localhost_http",
            "subprocess",
        ],
        "dependencies": {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()},
        "collected_nodeids": session._stability_nodes,
        "junit": str(Path(junit).resolve()) if junit else None,
        "junit_sha256": hashlib.sha256(Path(junit).read_bytes()).hexdigest()
        if junit and Path(junit).is_file()
        else None,
    }
    (destination / f"{label}-evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    # CI can execute matrix selectors without shell interpolation of node IDs.
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--matrix", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    selectors = sorted(
        {n for s in json.loads(args.matrix.read_text("utf-8"))["scenarios"] for n in s["nodeids"]}
    )
    common = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        __spec__.name,
        f"--stability-evidence-dir={args.output}",
    ]
    inventory = subprocess.run(
        [*common, "--collect-only", "-q", "tests", "--stability-run-label=inventory"], check=False
    )
    if inventory.returncode:
        raise SystemExit(inventory.returncode)
    raise SystemExit(
        subprocess.run(
            [
                *common,
                *selectors,
                f"--junitxml={args.output / 'contracts.xml'}",
                "--stability-run-label=contracts",
            ],
            check=False,
        ).returncode
    )
