"""PatchLoop worker inside a Harbor-owned container; no evaluation or scoring loop."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import select
import socket
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from harbor_protocol import protocol_digest
from pydantic import BaseModel

from patchloop.domain import TaskBudget, TaskExecutionConfig
from patchloop.evaluation.swebench import write_json
from patchloop.providers.config import ProfileResolver
from patchloop.providers.contracts import ProviderBinding
from patchloop.sandbox import LocalProcessSandbox, SandboxError, resolve_command_workdir


class HarborEnvironmentConfig(BaseModel):
    image: str
    repository: str
    trial_id: str


@contextmanager
def loopback_transport(remote_url: str):
    """Expose the host recorder on loopback without altering HTTP payloads.

    Only the disposable recorder token crosses this isolated Docker bridge;
    the actual provider key remains in the host broker and encrypted SSH tunnel.
    """
    target = urlsplit(remote_url)
    if target.scheme != "http" or target.hostname != "172.17.0.1" or target.port != 16443:
        raise ValueError("unexpected Harbor recorder endpoint")

    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.create_connection((target.hostname, target.port), timeout=30) as peer:
                peer.settimeout(None)
                sockets = [self.request, peer]
                while True:
                    readable, _, _ = select.select(sockets, [], [], 960)
                    if not readable:
                        return
                    for source in readable:
                        data = source.recv(65536)
                        if not data:
                            return
                        (peer if source is self.request else self.request).sendall(data)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Relay) as relay:
        relay.daemon_threads = True
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        try:
            yield urlunsplit(target._replace(netloc=f"127.0.0.1:{relay.server_address[1]}"))
        finally:
            relay.shutdown()
            thread.join()


class HarborProcessSandbox(LocalProcessSandbox):
    """Use Harbor's outer isolation, retaining managed process/output/cancel handling.

    Only the installed worker constructs this backend. Normal CLI configuration
    cannot create it. The launcher manifest binds it to this container and repo.
    """

    name = "managed"

    def __init__(self, manifest: Path) -> None:
        super().__init__()
        raw = manifest.read_bytes()
        data = json.loads(raw)
        if not Path("/.dockerenv").is_file() or data.get("runner") != "harbor":
            raise SandboxError("Harbor container attestation missing")
        if data.get("hostname") != os.uname().nodename:
            raise SandboxError("Harbor container identity changed")
        self.config = HarborEnvironmentConfig.model_validate(data["execution"])
        self.command_root = self.config.repository
        self._manifest = manifest
        self._digest = hashlib.sha256(raw).hexdigest()

    def prepare_general_execution(self, repository: Path) -> dict:
        if repository.resolve() != Path(self.config.repository).resolve():
            raise SandboxError("Harbor repository identity changed")
        if hashlib.sha256(self._manifest.read_bytes()).hexdigest() != self._digest:
            raise SandboxError("Harbor execution manifest changed")
        return {"image": self.config.image, "config": self.benchmark_identity(), "masks": []}

    def benchmark_identity(self) -> dict:
        return {"owner": "harbor", **self.config.model_dump(), "manifest_sha256": self._digest}

    def effective_cwd(self, repository: Path, workdir: str | None = None) -> str:
        self.prepare_general_execution(repository)
        return str(resolve_command_workdir(repository, workdir or "."))

    def _environment(self) -> dict[str, str]:
        # Preserve the task image's language/proxy/cache environment. Keep the
        # worker's Python imports and inference credentials out of tool processes.
        return {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OPENAI_", "CODEX_", "PATCHLOOP_"))
            and key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
        }


def provider_binding(source: Path, protocol: dict) -> ProviderBinding:
    resolved = ProfileResolver().resolve(
        "openai-wide", protocol["model"], config_path=source / "providers.toml"
    )
    payload = resolved.model_dump(mode="json", exclude={"fingerprint"})
    payload["pricing"] = None
    # Explicit frozen values win over ambient .env / shell defaults, including high.
    payload["generation"]["reasoning_effort"] = protocol["reasoning_effort"]
    payload["transport"]["max_retries"] = protocol["request_max_retries"]
    payload["transport"]["retry_delay_seconds"] = protocol["retry_delay_seconds"]
    return ProviderBinding.model_validate(payload)


def worker_execution(protocol: dict) -> TaskExecutionConfig:
    from run_swe_rebench import execution_config

    return TaskExecutionConfig.model_validate(
        {
            **execution_config().model_dump(mode="json"),
            **protocol.get("patchloop_execution_overrides", {}),
            "sandbox_backend": "managed",
            "project_instructions": protocol["developer_instructions"],
        }
    )


def worker_budget(protocol: dict) -> TaskBudget:
    return TaskBudget.for_new_task(
        **{
            "max_context_tokens": 128000,
            "max_steps": 300,
            "max_seconds": 3000,
            "max_cost_usd": None,
            **protocol.get("patchloop_budget_overrides", {}),
        }
    )


def worker(manifest: Path, instruction: Path, output: Path) -> int:
    from run_swebench import evaluable_task, run_agent

    output.mkdir(parents=True, exist_ok=True)
    sandbox = HarborProcessSandbox(manifest)
    repository = Path(sandbox.command_root)
    if output.resolve().is_relative_to(repository.resolve()):
        raise ValueError("Harbor state must be outside the evaluated repository")
    source = Path(__file__).resolve().parents[1]
    protocol = json.loads(manifest.read_text(encoding="utf-8"))["experiment_protocol"]
    binding = provider_binding(source, protocol)
    execution = worker_execution(protocol)
    budget = worker_budget(protocol)
    write_json(
        output / "experiment-protocol.json",
        {"protocol": protocol, "sha256": protocol_digest(protocol)},
    )
    write_json(output / "binding.json", binding.model_dump(mode="json"))
    write_json(output / "execution.json", execution.model_dump(mode="json"))
    write_json(output / "budget.json", budget.model_dump(mode="json"))
    task = None
    try:
        task = run_agent(
            None,
            {},
            repository,
            sandbox.config.image,
            binding,
            budget,
            None,
            execution_config=execution,
            task_goal=instruction.read_text(encoding="utf-8"),
            sandbox_override=sandbox,
            state_directory=output,
            benchmark_approval="sandboxed_benchmark_v1",
        )
        write_json(output / "task.json", task.model_dump(mode="json"))
    finally:
        # Diagnostic artifact only: Harbor grades the original shared environment.
        # Do not stage the user's tree just to collect a patch for analysis.
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            index = Path(temporary) / "index"
            env = dict(os.environ, GIT_INDEX_FILE=str(index))
            subprocess.run(["git", "read-tree", "HEAD"], cwd=repository, env=env, check=True)
            subprocess.run(["git", "add", "-A", "."], cwd=repository, env=env, check=True)
            patch = subprocess.check_output(
                ["git", "diff", "--cached", "--binary", "HEAD"], cwd=repository, env=env
            )
            (output / "patch.diff").write_bytes(patch)
    if task is not None and evaluable_task(task):
        return 0
    print("PATCHLOOP_INFRASTRUCTURE_PAUSE: inspect task.json and checkpoint", flush=True)
    return 75


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--instruction", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with loopback_transport(os.environ["OPENAI_BASE_URL"]) as local_url:
        os.environ["OPENAI_BASE_URL"] = local_url
        raise SystemExit(worker(args.manifest, args.instruction, args.output))
