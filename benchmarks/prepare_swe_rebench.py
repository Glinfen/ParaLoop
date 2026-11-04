"""Prepare pinned multilingual task environments and official controls; never call a model."""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tarfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from uuid import uuid4

from swe_rebench_support import (
    SWERebenchSandbox,
    command,
    grade,
    gradle_freeze_script,
    image_python_chain,
    java_proxy_options,
    load_suite,
    maven_proxy_script,
    sha256,
    verify_package,
)

from patchloop.evaluation.swebench import verify_base_checkout, write_json


def copy_directory(container: str, source: str, destination: Path, *, merge: bool = False) -> None:
    """Extract directories last; Docker cp otherwise fails on read-only Go module caches."""
    archive_path = destination.with_suffix(".tar")
    with archive_path.open("wb") as stream:
        subprocess.run(
            ["docker", "cp", f"{container}:{source}/.", "-"], stdout=stream, check=True, timeout=900
        )
    destination.mkdir(exist_ok=merge)
    with tarfile.open(archive_path) as archive:
        links = {posixpath.normpath(m.name): m.linkname for m in archive.getmembers() if m.issym()}

        def writable(member, path):
            if (
                source in {"/root", "/workspace"}
                and member.issym()
                and re.fullmatch(
                    r"\.local/share/pnpm/store/v\d+/projects/[0-9a-f]+",
                    posixpath.normpath(member.name),
                )
            ):
                # pnpm's prune registry points back to the old project, not package contents.
                return None
            absolute_python = member.issym() and image_python_chain(member.name, links)
            safe_member = (
                member.replace(linkname="python-runtime-placeholder") if absolute_python else member
            )
            item = tarfile.data_filter(safe_member, path)
            if item is not None and absolute_python:
                item = item.replace(linkname=member.linkname)
            if item is not None and item.mode is not None:
                item.mode |= stat.S_IWUSR
            return item

        archive.extractall(destination, filter=writable)
    archive_path.unlink()
    for base, _, names in os.walk(destination):
        for name in names:
            path = Path(base) / name
            if not path.is_symlink() and path.stat().st_nlink > 1:
                temporary = path.with_name(path.name + ".copy-" + uuid4().hex)
                shutil.copy2(path, temporary)
                temporary.replace(path)


def prepare_one(root: Path, row: dict, registry: str) -> dict:
    case = root / "prepared" / row["instance_id"]
    record = case / "environment.json"
    expected_version = {"java": 6, "typescript": 3}.get(row["language"], 2)
    if record.exists():
        prepared = json.loads(record.read_text())
        cached_version = expected_version
        if row["language"] == "java" and not (Path(prepared["workspace"]) / "gradlew").is_file():
            cached_version = 4  # The Gradle-only change does not invalidate Maven controls.
        if prepared.get("preparer_version") == cached_version:
            command(["docker", "image", "inspect", prepared["image"]])
            return prepared
        record.rename(record.with_name("environment.previous-" + uuid4().hex[:8] + ".json"))
    package = root / "evaluator/tasks" / row["instance_id"]
    verify_package(row, package)
    case.mkdir(parents=True, exist_ok=True)
    # Only incomplete preparation outputs, never an agent run, can be rebuilt here.
    for name in ("workspace", "home"):
        partial = case / name
        if partial.exists():
            partial.resolve().relative_to(case.resolve())
            for folder, _dirs, _files in os.walk(partial):
                os.chmod(folder, 0o700)
            shutil.rmtree(partial)
    reference = registry + "/" + row["image"].removeprefix("docker.io/")
    inspected = subprocess.run(
        ["docker", "image", "inspect", reference], capture_output=True, text=True
    )
    if inspected.returncode:
        with (case / "pull.log").open("ab") as log:
            subprocess.run(
                ["docker", "pull", reference],
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=3600,
                check=True,
            )
    info = json.loads(command(["docker", "image", "inspect", reference]))[0]
    digest = next((d.split("@", 1)[1] for d in info["RepoDigests"] if "@sha256:" in d), None)
    if not digest:
        raise RuntimeError("registry did not return an immutable digest")
    workdir = info["Config"].get("WorkingDir")
    if not workdir or workdir in {"/", "/root", "/workspace"}:
        raise RuntimeError("official image has no supported repository workdir")
    env = dict(v.split("=", 1) for v in info["Config"].get("Env", []) if "=" in v)
    # Only language-related environment is projected to the agent runtime.
    env = {
        k: v
        for k, v in env.items()
        if k
        in {
            "PATH",
            "JAVA_HOME",
            "GOPATH",
            "GOROOT",
            "RUSTUP_HOME",
            "CARGO_HOME",
            "VIRTUAL_ENV",
            "PYTHONPATH",
            "PNPM_HOME",
            "NODE_PATH",
            "NODE_OPTIONS",
            "MAVEN_CONFIG",
            "GRADLE_USER_HOME",
            "JAVA_TOOL_OPTIONS",
            "_JAVA_OPTIONS",
            "MAVEN_OPTS",
            "GRADLE_OPTS",
            "GOMODCACHE",
            "GOCACHE",
            "GOTOOLCHAIN",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
        }
    }
    # /workspace is the supervisor's repository alias. Keep image caches in private HOME.
    env = {k: v.replace("/workspace/", "/root/") for k, v in env.items()}
    env.update(HOME="/root", PYTHONDONTWRITEBYTECODE="1")
    if row["language"] == "typescript":
        # Keep localhost listeners and fetch on the same family in Docker's IPv4 network.
        env["NODE_OPTIONS"] = (
            env.get("NODE_OPTIONS", "") + " --dns-result-order=ipv4first"
        ).strip()
    name = "swerebench-prepare-" + uuid4().hex[:12]
    command(
        [
            "docker",
            "create",
            "--name",
            name,
            "--network",
            "host",
            "--cpus",
            "4",
            "--memory",
            "8g",
            "--memory-swap",
            "8g",
            "--workdir",
            workdir,
            "--entrypoint",
            "/bin/bash",
            info["Id"],
            "-lc",
            "sleep infinity",
        ]
    )
    try:
        command(["docker", "start", name])
        # Official Dockerfile adds uv 0.7.13. Python is shared command-supervisor infrastructure.
        script = """set -eu
if ! command -v python3 >/dev/null; then apt-get update && apt-get install -y python3; fi
if ! command -v python >/dev/null; then ln -s "$(command -v python3)" /usr/local/bin/python; fi
if ! command -v uv >/dev/null; then
  curl -LsSf https://astral.sh/uv/0.7.13/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
fi
mkdir -p /logs
chmod a+rx /root
"""
        with (case / "bootstrap.log").open("wb") as log:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "-e",
                    "HTTP_PROXY=http://127.0.0.1:7897",
                    "-e",
                    "HTTPS_PROXY=http://127.0.0.1:7897",
                    name,
                    "/bin/bash",
                    "-lc",
                    script,
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=1200,
            )
        command(["docker", "exec", name, "git", "reset", "--hard", row["base_commit"]])
        if row["language"] == "java":
            command(
                [
                    "docker",
                    "exec",
                    name,
                    "/bin/bash",
                    "-c",
                    "if [ -f /root/.m2/settings.xml ]; then "
                    "cp /root/.m2/settings.xml /tmp/patchloop-original-maven-settings.xml; fi",
                ]
            )
            command(["docker", "exec", name, "python", "-c", maven_proxy_script("127.0.0.1", 7897)])
            warm = """set -eu
if [ -x ./mvnw ]; then
  for dir in /root/.m2/repository/org/apache/maven/plugins/maven-surefire-plugin/*; do
    [ -d "$dir" ] || continue
    version=$(basename "$dir")
    ./mvnw -q -B dependency:get \\
      -Dartifact=org.apache.maven.surefire:surefire-junit-platform:"$version"
  done
fi
if [ -f /tmp/patchloop-original-maven-settings.xml ]; then
  mv /tmp/patchloop-original-maven-settings.xml /root/.m2/settings.xml
else
  rm -f /root/.m2/settings.xml
fi
"""
            with (case / "maven-warm.log").open("wb") as log:
                subprocess.run(
                    ["docker", "exec", name, "/bin/bash", "-lc", warm],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=1200,
                    check=True,
                )
            if (
                subprocess.run(
                    ["docker", "exec", name, "test", "-x", "./gradlew"], capture_output=True
                ).returncode
                == 0
            ):
                # Use Gradle's native plugin resolution rules to retain the version in
                # the official image instead of resolving latest.release on today's date.
                pins = json.loads(
                    command(["docker", "exec", name, "python", "-c", gradle_freeze_script()])
                )
                write_json(case / "gradle-plugin-pins.json", pins["plugins"])
                write_json(case / "gradle-dependency-pins.json", pins["modules"])
                install = json.loads((package / "tests/config.json").read_text())[
                    "install_config"
                ].get("install", [])
                prefixes = sorted(
                    {
                        m.group(1)
                        for line in install
                        for m in re.finditer(r"(:[\w:-]+):(?:compileTestJava|testClasses)\b", line)
                    }
                )
                targets = [p + ":patchloopResolveDependencies" for p in prefixes] or [
                    "patchloopResolveDependencies"
                ]
                init_script = (
                    "allprojects { p -> p.tasks.register('patchloopResolveDependencies') { "
                    "doLast { "
                    "p.configurations.findAll { it.canBeResolved && "
                    "it.name.toLowerCase().contains('testruntime') }.each { it.resolve() } } } }"
                )
                command(
                    [
                        "docker",
                        "exec",
                        name,
                        "python",
                        "-c",
                        "from pathlib import Path;"
                        "Path('/tmp/patchloop-dependencies.gradle').write_text("
                        + repr(init_script)
                        + ")",
                    ]
                )
                with (case / "gradle-warm.log").open("wb") as log:
                    warm_args = [
                        "docker",
                        "exec",
                        "-e",
                        "JAVA_TOOL_OPTIONS="
                        + env.get("JAVA_TOOL_OPTIONS", "")
                        + " "
                        + java_proxy_options("127.0.0.1", 7897),
                        name,
                        "./gradlew",
                        "--no-daemon",
                        "--no-configuration-cache",
                        "--console=plain",
                        "-I",
                        "/tmp/patchloop-dependencies.gradle",
                        *targets,
                    ]
                    cached = subprocess.run(
                        [*warm_args, "--offline"],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=1200,
                    )
                    if cached.returncode:
                        subprocess.run(
                            warm_args,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                            timeout=1200,
                            check=True,
                        )
                command(["docker", "exec", name, "rm", "/tmp/patchloop-dependencies.gradle"])
        # Snapshot preinstalled caches before either agent or verifier can affect them.
        workspace = case / "workspace"
        home = case / "home"
        copy_directory(name, workdir, workspace)
        if (
            subprocess.run(
                ["docker", "exec", name, "test", "-d", "/workspace"], capture_output=True
            ).returncode
            == 0
        ):
            copy_directory(name, "/workspace", home)
        else:
            home.mkdir()
        copy_directory(name, "/root", home, merge=True)
        verify_base_checkout(workspace, row["base_commit"])
        # Preserve only ancestors and reachable version tags. No future branches or reflogs.
        command(["git", "checkout", "--detach", row["base_commit"]], cwd=workspace)
        refs = command(["git", "for-each-ref", "--format=%(refname)"], cwd=workspace).splitlines()
        for ref in refs:
            keep = (
                ref.startswith("refs/tags/")
                and subprocess.run(
                    ["git", "merge-base", "--is-ancestor", ref, row["base_commit"]],
                    cwd=workspace,
                    capture_output=True,
                ).returncode
                == 0
            )
            if not keep:
                command(["git", "update-ref", "-d", ref], cwd=workspace)
        command(["git", "reflog", "expire", "--expire=now", "--all"], cwd=workspace)
        command(["git", "gc", "--prune=now"], cwd=workspace, timeout=300)
        command(["git", "config", "user.name", "Benchmark"], cwd=workspace)
        command(["git", "config", "user.email", "benchmark@localhost"], cwd=workspace)
        image = command(
            ["docker", "commit", name, "patchloop-swerebench:" + row["task_content_hash"][:20]],
            timeout=600,
        )
        versions = command(
            [
                "docker",
                "exec",
                name,
                "/bin/bash",
                "-c",
                "pwd; python --version; uv --version; "
                "for c in go node java rustc cargo; do "
                "command -v $c >/dev/null && $c --version 2>&1 | head -2 || true; done",
            ]
        )
        links = {
            p.relative_to(workspace).as_posix(): os.readlink(p)
            for p in workspace.rglob("*")
            if p.is_symlink()
        }
        prepared = {
            "preparer_version": (
                4
                if row["language"] == "java" and not (workspace / "gradlew").is_file()
                else expected_version
            ),
            "instance_id": row["instance_id"],
            "package_hash": row["task_content_hash"],
            "official_image_digest": digest,
            "official_image_id": info["Id"],
            "image": image,
            "workdir": workdir,
            "environment": env,
            "versions": versions,
            "workspace": str(workspace),
            "home": str(home),
            "uid": os.getuid(),
            "frozen_links": links,
        }
        write_json(record, prepared)
        return prepared
    finally:
        command(["docker", "rm", "-f", name])


def preflight(root: Path, row: dict, prepared: dict) -> dict:
    folder = root / "controls" / row["instance_id"]
    results = {}
    for kind in ("noop", "oracle"):
        result_path = folder / kind / "result.json"
        if result_path.exists():
            result = json.loads(result_path.read_text())
        else:
            result = {"outcome": "evaluation_error"}
        if result["outcome"] == "evaluation_error" or result.get("image") != prepared["image"]:
            result = grade(root, row, prepared, folder / kind, oracle=kind == "oracle")
        results[kind] = result["outcome"]
    results["passed"] = results == {"noop": "unresolved", "oracle": "resolved"}
    if not results["passed"]:
        write_json(folder / "preflight.json", results)
        raise RuntimeError("official control failed: " + row["instance_id"] + " " + str(results))
    smoke_path = folder / "agent-environment.json"
    previous = json.loads(smoke_path.read_text()) if smoke_path.exists() else {}
    if previous.get("image") != prepared["image"] or previous.get("exit_code") != 0:
        sandbox = SWERebenchSandbox(
            prepared["image"],
            prepared["workdir"],
            Path(prepared["home"]),
            prepared["environment"],
            prepared.get("frozen_links"),
        )
        sandbox.prepare_general_execution(Path(prepared["workspace"]))
        smoke = sandbox.execute(
            ["python", "-c", "import os;print(os.getcwd());print(os.getuid())"],
            Path(prepared["workspace"]),
            timeout_seconds=60,
            max_output_chars=8000,
        )
        write_json(smoke_path, {**smoke.model_dump(mode="json"), "image": prepared["image"]})
        if smoke.exit_code:
            raise RuntimeError("agent sandbox preflight failed")
    results["image"] = prepared["image"]
    results["agent_sandbox_passed"] = True
    write_json(folder / "preflight.json", results)
    return results


def prepare_case(root: Path, row: dict, registry: str, images_only: bool) -> None:
    """Serialize the same task across batch and targeted preparation processes."""
    import fcntl

    folder = root / "prepared" / row["instance_id"]
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "preparation.lock").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        prepared = prepare_one(root, row, registry)
        if not images_only:
            preflight(root, row, prepared)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--registry", default="127.0.0.1:25415")
    parser.add_argument("--instance")
    parser.add_argument("--images-only", action="store_true")
    parser.add_argument("--jobs", type=int, choices=range(1, 4), default=1)
    args = parser.parse_args()
    suite = load_suite(args.suite)
    try:
        failures = []
        selected = [
            r for r in suite["instances"] if not args.instance or r["instance_id"] == args.instance
        ]
        if not selected:
            raise ValueError("unknown instance")
        status_path = args.root / (
            "preparation-status.json"
            if not args.instance
            else f"prepared/{args.instance}/status.json"
        )
        status_path.parent.mkdir(parents=True, exist_ok=True)
        if not args.instance:
            write_json(args.root / "preparation-failures.json", [])
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            pending = {
                pool.submit(prepare_case, args.root, r, args.registry, args.images_only): r
                for r in selected
            }

            def update_status() -> None:
                write_json(
                    status_path,
                    {
                        "phase": "preparing",
                        "remaining": [r["instance_id"] for r in pending.values()],
                        "jobs": args.jobs,
                    },
                )

            update_status()
            for future in as_completed(pending.copy()):
                row = pending.pop(future)
                try:
                    future.result()
                except Exception as error:
                    failures.append(
                        {
                            "instance_id": row["instance_id"],
                            "type": type(error).__name__,
                            "message": str(error),
                        }
                    )
                    if args.instance:
                        raise
                    write_json(args.root / "preparation-failures.json", failures)
                else:
                    print(
                        json.dumps(
                            {"prepared": row["instance_id"], "controls": not args.images_only}
                        ),
                        flush=True,
                    )
                update_status()
        if failures:
            raise RuntimeError(
                f"{len(failures)} environments did not pass; inspect preparation-failures.json"
            )
        if not args.instance and not args.images_only:
            frozen = dict(suite, status="environment_preflight_passed")
            for row in frozen["instances"]:
                environment = json.loads(
                    (args.root / "prepared" / row["instance_id"] / "environment.json").read_text()
                )
                row["image_digest"] = environment["official_image_digest"]
            write_json(args.root / "suite.frozen.json", frozen)
            write_json(
                args.root / "preparation-status.json",
                {
                    "phase": "passed",
                    "tasks": 30,
                    "model_calls": 0,
                    "suite_sha256": sha256(args.root / "suite.frozen.json"),
                },
            )
        return 0
    except Exception as error:
        write_json(
            args.root / "preparation-error.json",
            {"type": type(error).__name__, "message": str(error)},
        )
        raise


if __name__ == "__main__":
    raise SystemExit(main())
