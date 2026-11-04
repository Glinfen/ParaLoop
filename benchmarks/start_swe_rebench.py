"""Prepare all controls, then launch one frozen paired run. No automatic agent reruns."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import httpx
from swe_rebench_support import command, load_suite, sha256

from patchloop.evaluation.swebench import write_json


def start_broker(root: Path) -> subprocess.Popen:
    network_name = "swerebench30-20261027"
    existing = subprocess.run(
        ["docker", "network", "inspect", network_name], capture_output=True, text=True
    )
    if existing.returncode:
        command(
            [
                "docker",
                "network",
                "create",
                "--internal",
                "--label",
                "patchloop.experiment=swerebench30-20261027",
                network_name,
            ]
        )
    network = json.loads(command(["docker", "network", "inspect", network_name]))[0]
    if not network["Internal"]:
        raise RuntimeError("agent network must be internal")
    write_json(
        root / "network.json",
        {"name": network_name, "gateway": network["IPAM"]["Config"][0]["Gateway"]},
    )
    token = secrets.token_hex(32)
    private = root / "secrets"
    private.mkdir(mode=0o700, exist_ok=True)
    private.chmod(0o700)
    write_json(private / "client.json", {"token": token})
    (private / "client.env").write_text(
        f"OPENAI_API_KEY={token}\nOPENAI_MODEL=gpt-6.1-sol\n"
        "OPENAI_REASONING_EFFORT=high\nOPENAI_BASE_URL=http://127.0.0.1:16441/v1\n"
    )
    for name in ("client.json", "client.env"):
        (private / name).chmod(0o600)
    secret = json.loads((private / "provider.json").read_text())
    # Read-only service probe; no generation, no task sent, no credentials in output.
    with httpx.Client(timeout=30, trust_env=False) as client:
        response = client.get(
            secret["OPENAI_BASE_URL"].rstrip("/") + "/models",
            headers={"Authorization": "Bearer " + secret["OPENAI_API_KEY"]},
        )
        if response.status_code != 200:
            raise RuntimeError(f"model service preflight HTTP {response.status_code}")
    env = dict(os.environ, SWEREBENCH_ROOT=str(root), SWEREBENCH_LEGACY_PROTOCOL="sol-high-v1")
    with (root / "broker.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("swe_rebench_broker.py"))],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    (root / "broker.pid").write_text(str(process.pid))
    time.sleep(1)
    if process.poll() is not None:
        raise RuntimeError("model recorder did not start")
    return process


def verify_native_binaries(root: Path) -> None:
    suite = load_suite(root / "suite.frozen.json")
    binary = root / "bin/codex-exec"
    binary_hash = sha256(binary)
    evidence = []
    for row in suite["instances"]:
        prepared = json.loads(
            (root / "prepared" / row["instance_id"] / "environment.json").read_text()
        )
        version = command(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--mount",
                f"type=bind,source={root / 'bin'},target=/opt/codex-bin,readonly",
                "--entrypoint",
                "/opt/codex-bin/codex-exec",
                prepared["image"],
                "--version",
            ],
            timeout=60,
        )
        evidence.append(
            {"instance_id": row["instance_id"], "image": prepared["image"], "version": version}
        )
    write_json(
        root / "codex-environment-preflight.json", {"binary_sha256": binary_hash, "cases": evidence}
    )


def archive_records(root: Path) -> None:
    candidates = [*root.glob("*.json"), *root.glob("*.log")]
    candidates.extend((root / "wire").rglob("*"))
    for cell in (root / "runs").glob("*/*"):
        candidates.extend(p for p in cell.iterdir() if p.is_file())
        for folder in ("codex-home", "records", "grading", "workspace/.patchloop"):
            candidates.extend((cell / folder).rglob("*"))
    paths = []
    for path in candidates:
        relative = path.relative_to(root)
        parts = relative.parts
        if not path.is_file() or path.is_symlink():
            continue
        keep = len(parts) == 1 and path.suffix in {".json", ".log"}
        keep |= parts[0] == "wire"
        if parts[0] == "runs":
            keep |= "workspace" not in parts and "home" not in parts
            keep |= ".patchloop" in parts
        if keep and "secrets" not in parts and path.name != "auth.json":
            paths.append(path)
    with tarfile.open(root / "records.tar.gz", "w:gz") as archive:
        for path in paths:
            archive.add(path, arcname=path.relative_to(root).as_posix())
    write_json(
        root / "archive.json",
        {
            "files": len(paths),
            "sha256": sha256(root / "records.tar.gz"),
            "created_at": time.time(),
            "credentials_included": False,
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--resume-instance")
    parser.add_argument("--retry-provider-request")
    args = parser.parse_args()
    if bool(args.resume_instance) != bool(args.retry_provider_request):
        raise ValueError("resume requires both the instance and exact provider request ID")
    root = args.root.resolve()
    import fcntl

    broker = None
    with (root / "pipeline.lock").open("w") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            write_json(
                root / "pipeline-status.json",
                {"phase": "preflight", "started_at": time.time(), "model_calls": 0},
            )
            code = subprocess.call(
                [
                    sys.executable,
                    str(Path(__file__).with_name("prepare_swe_rebench.py")),
                    "--root",
                    str(root),
                    "--suite",
                    str(root / "source/benchmarks/swe_rebench/suite-v1.lock.json"),
                    "--jobs",
                    "3",
                ]
            )
            if code:
                raise RuntimeError("environment controls did not all pass; no models started")
            verify_native_binaries(root)
            manifest = json.loads((root / "source-manifest.json").read_text())
            for name, digest in manifest["files"].items():
                if sha256(root / "source" / name) != digest:
                    raise RuntimeError("source differs from frozen manifest: " + name)
            broker = start_broker(root)
            write_json(
                root / "run-protocol.json",
                {
                    "model": "gpt-6.1-sol",
                    "reasoning_effort": "high",
                    "tasks": 30,
                    "attempts_per_agent_per_task": 1,
                    "cost_limit": None,
                    "context_units": 128000,
                    "summary_high_units": 64000,
                    "task_seconds": 3000,
                    "source_archive_sha256": manifest["archive_sha256"],
                    "suite_sha256": sha256(root / "suite.frozen.json"),
                    "started_at": time.time(),
                    "resume_instance": args.resume_instance,
                    "retry_provider_request_id": args.retry_provider_request,
                },
            )
            write_json(
                root / "pipeline-status.json",
                {"phase": "agent_experiment", "started_at": time.time()},
            )
            code = subprocess.call(
                [
                    sys.executable,
                    str(Path(__file__).with_name("run_swe_rebench.py")),
                    "--root",
                    str(root),
                    *(
                        [
                            "--resume-instance",
                            args.resume_instance,
                            "--retry-provider-request",
                            args.retry_provider_request,
                        ]
                        if args.resume_instance
                        else []
                    ),
                ]
            )
            write_json(
                root / "pipeline-status.json",
                {
                    "phase": "completed" if code == 0 else "paused",
                    "exit_code": code,
                    "at": time.time(),
                },
            )
            return code
        except Exception as error:
            write_json(
                root / "pipeline-status.json",
                {
                    "phase": "paused",
                    "type": type(error).__name__,
                    "message": str(error),
                    "at": time.time(),
                },
            )
            raise
        finally:
            try:
                if broker is not None:
                    broker.terminate()
                    try:
                        broker.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        broker.kill()
                        broker.wait(timeout=5)
            finally:
                for name in ("provider.json", "client.json", "client.env"):
                    (root / "secrets" / name).unlink(missing_ok=True)
            archive_records(root)


if __name__ == "__main__":
    raise SystemExit(main())
