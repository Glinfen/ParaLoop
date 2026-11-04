"""Harbor's installed-agent adapter. Harbor owns lifecycle, timeouts and grading."""

from __future__ import annotations

import json
import shlex
from uuid import uuid4

from harbor.agents.agent_auth_resolution import ModelConnectionSpec, ProviderAccess
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.models.model_api_format import ModelApiFormat


class PatchLoopAgent(BaseInstalledAgent):
    capabilities = AgentCapabilities(base_url=True)
    MODEL_CONNECTION = ModelConnectionSpec(
        default_provider="openai",
        agent_provider_access=ProviderAccess(
            api_key_candidate_names=["OPENAI_API_KEY"],
            base_url_candidate_names=["OPENAI_BASE_URL"],
        ),
        api_key_destination_names={"default": "OPENAI_API_KEY"},
        base_url_destination_names={"default": "OPENAI_BASE_URL"},
        supported_api_formats=[ModelApiFormat.OPENAI_CHAT_COMPLETIONS],
        default_api_format_by_provider={"default": ModelApiFormat.OPENAI_CHAT_COMPLETIONS},
    )

    def __init__(self, *args, image_reference: str, experiment_protocol: dict, **kwargs):
        self.image_reference = image_reference
        self.experiment_protocol = experiment_protocol
        super().__init__(*args, **kwargs)
        if self.model_name != "openai/" + experiment_protocol["model"]:
            raise ValueError("Harbor model differs from frozen experiment protocol")

    @staticmethod
    def name() -> str:
        return "patchloop"

    def get_version_command(self) -> str:
        return "/opt/patchloop-runtime/bin/python3 -c 'print(\"patchloop-harbor-v1\")'"

    async def install(self, environment) -> None:
        await self.exec_as_agent(
            environment,
            command="/opt/patchloop-runtime/bin/python3 -c 'import pydantic, httpx, jedi'",
            env={"PYTHONPATH": "/opt/patchloop-site"},
        )

    async def run(self, instruction, environment, context) -> None:
        observation = await environment.exec(command="pwd -P; hostname")
        if observation.return_code:
            raise RuntimeError("Harbor environment observation failed")
        repository, hostname = observation.stdout.strip().splitlines()[-2:]
        marker = {
            "runner": "harbor",
            "experiment_protocol": self.experiment_protocol,
            "hostname": hostname,
            "execution": {
                "image": self.image_reference,
                "repository": repository,
                "trial_id": str(uuid4()),
            },
        }
        remote = str(self.environment_logs_dir)
        manifest = self.logs_dir / "execution-manifest.json"
        manifest.write_text(json.dumps(marker), encoding="utf-8")
        prompt = self.logs_dir / "instruction.md"
        prompt.write_text(instruction, encoding="utf-8")
        await environment.upload_file(manifest, remote + "/execution-manifest.json")
        await environment.upload_file(prompt, remote + "/instruction.md")
        access = self.model_connection
        env = {
            **access.env,
            "OPENAI_BASE_URL": access.execution_base_url or access.candidate_base_url,
            "OPENAI_MODEL": self.experiment_protocol["model"],
            "OPENAI_REASONING_EFFORT": self.experiment_protocol["reasoning_effort"],
            "PYTHONPATH": "/opt/patchloop-site:/opt/patchloop/src:/opt/patchloop/benchmarks",
        }
        command = (
            "/opt/patchloop-runtime/bin/python3 /opt/patchloop/benchmarks/harbor_worker.py"
            f" --manifest {shlex.quote(remote + '/execution-manifest.json')}"
            f" --instruction {shlex.quote(remote + '/instruction.md')}"
            f" --output {shlex.quote(remote + '/patchloop')}"
        )
        await self.exec_as_agent(environment, command=command, env=env)

    def populate_context_post_run(self, context) -> None:
        path = self.logs_dir / "patchloop/task.json"
        if not path.exists():
            return
        task = json.loads(path.read_text())
        context.metadata = {**(context.metadata or {}), "patchloop_task": task.get("id")}
