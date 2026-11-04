"""Harbor SWE-rebench package, isolation and verifier adapters (no agent loop)."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
import time
from collections import Counter
from pathlib import Path, PurePosixPath
from uuid import uuid4

from patchloop.evaluation.swebench import SWEBenchSandbox, write_json
from patchloop.sandbox import DockerSandbox, DockerSandboxConfig

LANGUAGES = ("go", "java", "python", "rust", "typescript")


def maven_proxy_script(
    host: str, port: int, *, settings_path: str = "/root/.m2/settings.xml"
) -> str:
    """Maven's documented settings.xml proxy, confined to preparation/grading containers."""
    return f"""from pathlib import Path
import xml.etree.ElementTree as ET
p=Path({settings_path!r})
p.parent.mkdir(parents=True,exist_ok=True)
ns='http://maven.apache.org/SETTINGS/1.0.0'
ET.register_namespace('',ns)
tree=ET.parse(p) if p.exists() else ET.ElementTree(ET.Element('{{'+ns+'}}settings'))
root=tree.getroot()
prefix=root.tag.split('}}')[0]+'}}' if root.tag.startswith('{{') else ''
proxies=root.find(prefix+'proxies')
if proxies is None:proxies=ET.SubElement(root,prefix+'proxies')
for existing in proxies:
 active=existing.find(prefix+'active')
 if active is None:active=ET.SubElement(existing,prefix+'active')
 active.text='false'
for protocol in ('http','https'):
 proxy=ET.SubElement(proxies,prefix+'proxy')
 for key,value in {{'id':'patchloop-evaluation-'+protocol,'active':'true','protocol':protocol,
  'host':{host!r},'port':{str(port)!r},'nonProxyHosts':'localhost|127.*|[::1]'}}.items():
  ET.SubElement(proxy,prefix+key).text=value
tree.write(p,encoding='utf-8',xml_declaration=True)
"""


def image_python_link(target: str) -> bool:
    return re.fullmatch(r"/(?:usr/local/bin|usr/bin)/python(?:\d+(?:\.\d+)*)?", target) is not None


def image_python_chain(relative: str, links: dict[str, str]) -> bool:
    current = posixpath.normpath(relative)
    for _ in range(16):
        target = links.get(current)
        if target is None:
            return False
        if target.startswith("/"):
            return image_python_link(target)
        current = posixpath.normpath(posixpath.join(posixpath.dirname(current), target))
        if current == ".." or current.startswith("../"):
            return False
    return False


def java_proxy_options(host: str, port: int) -> str:
    return (
        f"-Dhttp.proxyHost={host} -Dhttp.proxyPort={port} "
        f"-Dhttps.proxyHost={host} -Dhttps.proxyPort={port} "
        "-Dhttp.nonProxyHosts=localhost|127.*|[::1]"
    )


def gradle_freeze_script() -> str:
    """Pin dynamic versions to unambiguous artifacts already present in the base image."""
    return """import json, os, re
from pathlib import Path
home=Path(os.environ.get('GRADLE_USER_HOME','/root/.gradle'))
plugins,modules={},{}
for artifact in (home/'caches/modules-2/files-2.1').glob('*/*'):
    if not artifact.is_dir():continue
    group,name=artifact.parent.name,artifact.name
    versions=[p.name for p in artifact.iterdir() if p.is_dir()]
    if len(versions)!=1:continue
    version=versions[0]
    if not all(re.fullmatch(r'[A-Za-z0-9_.+-]+',v) for v in [group,name,version]):continue
    modules[group+':'+name]=version
    if name==group+'.gradle.plugin':plugins[group]=version
pins={'plugins':plugins,'modules':modules}
folder=home/'init.d';folder.mkdir(parents=True,exist_ok=True)
(folder/'patchloop-frozen-versions.json').write_text(json.dumps(pins,sort_keys=True))
script='''def pins = new groovy.json.JsonSlurper().parse(
  new File(gradle.gradleUserHomeDir, 'init.d/patchloop-frozen-versions.json'))
def replaceable = { wanted, fixed ->
  fixed && wanted in ['latest.release', 'latest.integration', '+'] &&
    !(wanted == 'latest.release' && fixed.endsWith('-SNAPSHOT'))
}
gradle.beforeSettings { s ->
  s.pluginManagement.resolutionStrategy.eachPlugin { r ->
    def v = pins.plugins[r.requested.id.id]
    if (replaceable(r.requested.version, v)) { r.useVersion(v) }
  }
}
allprojects { p ->
  [p.configurations, p.buildscript.configurations].each { configurations ->
    configurations.configureEach { c ->
      c.resolutionStrategy.eachDependency { r ->
        def v = pins.modules[r.requested.group + ':' + r.requested.name]
        if (replaceable(r.requested.version, v)) { r.useVersion(v) }
      }
    }
  }
}
'''
(folder/'patchloop-frozen-plugins.gradle').write_text(script)
print(json.dumps(pins))
"""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_suite(path: Path) -> dict:
    suite = json.loads(path.read_text(encoding="utf-8"))
    rows = suite["instances"]
    if len(rows) != 30 or len({r["instance_id"] for r in rows}) != 30:
        raise ValueError("expected 30 distinct instances")
    if len({r["repo"].casefold() for r in rows}) != 30:
        raise ValueError("expected distinct repositories")
    counts = Counter((r["language"], r["split"]) for r in rows)
    if counts != Counter(
        {
            (lang, split): n
            for lang in LANGUAGES
            for split, n in (("development", 2), ("holdout", 4))
        }
    ):
        raise ValueError("invalid language/split allocation")
    for row in rows:
        if sorted(row["agent_order"]) != ["codex", "patchloop"]:
            raise ValueError("each agent must appear exactly once")
        name = row["instance_id"]
        if not name or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
            for c in name
        ):
            raise ValueError("unsafe instance id")
    return suite


def verify_package(row: dict, folder: Path) -> None:
    for name, expected in row["files"].items():
        path = folder / name
        if not path.resolve().is_relative_to(folder.resolve()) or path.is_symlink():
            raise ValueError("unsafe package path")
        if not path.is_file() or sha256(path) != expected:
            raise ValueError(f"package hash mismatch: {row['instance_id']}/{name}")


def task_prompt(folder: Path) -> str:
    return (folder / "instruction.md").read_text(encoding="utf-8") + (
        "\n\nImplement the requested fix in this repository and run relevant available checks. "
        "Leave the final changes in the working tree.\n"
    )


def command(args: list[str], *, timeout: float = 120, cwd: Path | None = None) -> str:
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{args[:3]} exited {result.returncode}: {result.stderr[-2000:]}")
    return result.stdout.strip()


class SWERebenchSandbox(SWEBenchSandbox):
    """Preserve managed supervision/approval; use the task's original path and environment."""

    def __init__(
        self,
        image: str,
        command_root: str,
        home: Path,
        environment: dict[str, str],
        frozen_links: dict[str, str] | None = None,
    ):
        if not command_root.startswith("/") or ".." in PurePosixPath(command_root).parts:
            raise ValueError("invalid image workdir")
        if command_root in {"/", "/workspace", "/tmp", "/root"}:
            raise ValueError("unsupported repository mount")
        super().__init__(
            DockerSandboxConfig(image=image, cpus=4, memory_mb=8192, pids_limit=1024, tmpfs_mb=1024)
        )
        self.command_root = command_root
        self.home = home.resolve()
        self.environment = dict(environment)
        self.frozen_links = frozen_links or {}

    def benchmark_identity(self) -> dict:
        return {
            "home": str(self.home),
            "environment": self.environment,
            "frozen_links": self.frozen_links,
        }

    def _allow_workspace_link(self, path: Path, repository: Path) -> bool:
        from patchloop.execution.policy import ResourceKind, ResourceSelector

        if not path.is_symlink() or path.is_junction():
            return False
        relative = path.relative_to(repository).as_posix()
        target = os.readlink(path)
        if self.frozen_links.get(relative) != target:
            return False
        if image_python_chain(relative, self.frozen_links):
            # Immutable interpreter inside the container; host file tools independently
            # reject resolutions outside the repository.
            try:
                ResourceSelector(kind=ResourceKind.PATH, value=relative)
            except ValueError:
                return False
            return True
        if Path(target).is_absolute():
            return False
        try:
            exists = path.exists()
            resolved = path.resolve(strict=exists).relative_to(repository.resolve()).as_posix()
            ResourceSelector(kind=ResourceKind.PATH, value=relative)
            # Some repositories track dangling instruction links with a trailing newline.
            # An inert frozen link is safe only while it resolves inside this workspace;
            # if its target is later created, the ordinary strict path check applies.
            checked = resolved if exists else resolved.rstrip("\r\n")
            ResourceSelector(kind=ResourceKind.PATH, value=checked)
        except (OSError, ValueError):
            return False
        return Path(checked).name.casefold() != "credentials.json"

    def _sandbox_arguments(self, repository: Path, workdir: str | None = None) -> list[str]:
        args = DockerSandbox._sandbox_arguments(self, repository, workdir)
        args += ["--entrypoint", ""]
        args += [
            "--mount",
            f"type=bind,source={repository.resolve()},target={self.command_root},bind-recursive=disabled",
            "--mount",
            f"type=bind,source={self.home},target=/root,bind-recursive=disabled",
        ]
        # Build systems execute temporary compiler/test binaries; this is a private tmpfs.
        args[args.index("--tmpfs") + 1] = "/tmp:rw,exec,nosuid,nodev,size=1024m"
        for key, value in self.environment.items():
            args += ["--env", f"{key}={value}"]
        if self._general_execution:
            # Duplicate each protected mount at the original-path alias as well.
            for index, value in list(enumerate(args)):
                if index and args[index - 1] == "--mount" and "target=/workspace/" in value:
                    args += [
                        "--mount",
                        value.replace("target=/workspace/", f"target={self.command_root}/", 1),
                    ]
        return args


def verifier_result(folder: Path, returncode: int, *, timed_out: bool = False) -> dict:
    if timed_out:
        return {
            "outcome": "evaluation_error",
            "reason": "verifier_timeout",
            "returncode": returncode,
        }
    try:
        reward = (folder / "reward.txt").read_text().strip()
        report = json.loads((folder / "report.json").read_text())
    except (OSError, ValueError):
        return {
            "outcome": "evaluation_error",
            "reason": "missing_or_invalid_verifier_output",
            "returncode": returncode,
        }
    if reward not in {"0", "1"} or report.get("resolved") is not (reward == "1"):
        return {
            "outcome": "evaluation_error",
            "reason": "inconsistent_verifier_output",
            "returncode": returncode,
        }
    if returncode not in {0, 1} or (reward == "1" and returncode != 0):
        return {
            "outcome": "evaluation_error",
            "reason": "verifier_process_error",
            "returncode": returncode,
        }
    return {
        "outcome": "resolved" if reward == "1" else "unresolved",
        "reward": int(reward),
        "returncode": returncode,
        "report": report,
    }


def grade(
    root: Path,
    row: dict,
    prepared: dict,
    output: Path,
    *,
    patch: Path | None = None,
    oracle: bool = False,
) -> dict:
    """Run unmodified official verifier in a new evaluator-only container."""
    package = root / "evaluator/tasks" / row["instance_id"]
    verify_package(row, package)
    output.mkdir(parents=True, exist_ok=True)
    if (output / "verifier.log").exists() or (output / "result.json").exists():
        previous = output / "previous" / str(time.time_ns())
        previous.mkdir(parents=True)
        for name in ("verifier.log", "result.json", "apply.log", "verifier"):
            path = output / name
            if path.exists():
                path.rename(previous / name)
    logs = output / "verifier"
    logs.mkdir(exist_ok=True)
    logs.chmod(0o777)  # Evaluator runs as the image user without CAP_DAC_OVERRIDE.
    # Old reward files must never be reused after an interrupted verifier.
    for name in ("reward.txt", "report.json"):
        (logs / name).unlink(missing_ok=True)
    name = "swerebench-grade-" + uuid4().hex[:12]
    args = [
        "docker",
        "create",
        "--name",
        name,
        "--network",
        "bridge",
        "--cpus",
        "4",
        "--memory",
        "8g",
        "--memory-swap",
        "8g",
        "--pids-limit",
        "1024",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CHOWN",
        "--cap-add",
        "DAC_OVERRIDE",
        "--cap-add",
        "FOWNER",
        "--security-opt",
        "no-new-privileges",
        "--env",
        "HTTP_PROXY=http://172.17.0.1:16444",
        "--env",
        "HTTPS_PROXY=http://172.17.0.1:16444",
        "--env",
        "http_proxy=http://172.17.0.1:16444",
        "--env",
        "https_proxy=http://172.17.0.1:16444",
        "--workdir",
        prepared["workdir"],
        "--mount",
        f"type=bind,source={logs.resolve()},target=/logs/verifier",
        "--entrypoint",
        "/bin/bash",
        prepared["image"],
        "-lc",
        "sleep infinity",
    ]
    if row.get("language") == "java":
        position = args.index("--entrypoint")
        options = prepared.get("environment", {}).get("JAVA_TOOL_OPTIONS", "")
        args[position:position] = [
            "--env",
            "JAVA_TOOL_OPTIONS=" + options + " " + java_proxy_options("172.17.0.1", 16444),
        ]
    if "NODE_OPTIONS" in prepared.get("environment", {}):
        position = args.index("--entrypoint")
        args[position:position] = [
            "--env",
            "NODE_OPTIONS=" + prepared["environment"]["NODE_OPTIONS"],
        ]
    command(args)
    result = None
    try:
        command(["docker", "cp", str(package / "tests"), name + ":/tests"])
        command(["docker", "start", name])
        if row.get("language") == "java":
            command(
                ["docker", "exec", name, "python", "-c", maven_proxy_script("172.17.0.1", 16444)]
            )
        command(["docker", "exec", name, "git", "reset", "--hard", row["base_commit"]])
        if oracle:
            command(["docker", "cp", str(package / "solution/solve.sh"), name + ":/tmp/oracle.sh"])
            command(["docker", "exec", name, "/bin/bash", "/tmp/oracle.sh"], timeout=300)
        elif patch is not None and patch.stat().st_size:
            command(["docker", "cp", str(patch), name + ":/tmp/agent.patch"])
            applied = subprocess.run(
                ["docker", "exec", name, "git", "apply", "--whitespace=nowarn", "/tmp/agent.patch"],
                capture_output=True,
                text=True,
            )
            if applied.returncode:
                (output / "apply.log").write_text(applied.stdout + applied.stderr)
                result = {"outcome": "patch_apply_failed", "returncode": applied.returncode}
                return result
        with (output / "verifier.log").open("wb") as log:
            try:
                run = subprocess.run(
                    ["docker", "exec", name, "/bin/bash", "/tests/test.sh"],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=3000,
                )
                result = verifier_result(logs, run.returncode)
            except subprocess.TimeoutExpired:
                result = verifier_result(logs, -1, timed_out=True)
        return result
    finally:
        command(["docker", "rm", "-f", name])
        if result is not None:
            result["image"] = prepared["image"]
            write_json(output / "result.json", result)


def need_agent(state: dict) -> bool:
    if state.get("phase") in {"patch_saved", "grading", "completed"}:
        return False
    if state.get("phase") in {"agent_running", "paused"}:
        raise RuntimeError(
            "interrupted agent requires explicit checkpoint recovery; refusing a fresh attempt"
        )
    return True


def agent_needs_inspection(state: dict) -> bool:
    return state.get("agent_exit") not in {0, -1} or state.get("runtime_condition") not in {
        None,
        "ended",
    }
