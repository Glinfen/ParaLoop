"""Thin frozen-suite scheduler; Harbor owns all environments, trials and scoring.

Requires harbor==0.25.0 in the host environment. No task prompt or verifier edits.
Each question is preflighted with official nop/oracle agents before model trials.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
import tomllib
from pathlib import Path

from harbor_protocol import freeze_protocol, protocol_digest, read_protocol


def write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    pending.replace(path)


def validate_task(directory: Path, row: dict) -> None:
    for relative, expected in row["files"].items():
        if hashlib.sha256((directory / relative).read_bytes()).hexdigest() != expected:
            raise ValueError(f"official task changed: {row['instance_id']}/{relative}")
    task = tomllib.loads((directory / "task.toml").read_text())
    if task.get("verifier", {}).get("environment_mode", "shared") != "shared":
        raise ValueError("unexpected verifier mode")


def validate_trial_result(trial, *, name: str, install: bool) -> None:
    """Keep official scored agent failures; stop for environment/verifier failures.

    This follows Harbor's batch semantics: an agent crash or timeout with an
    official reward is a completed trial, not permission to replay the task.
    """
    rewards = trial.verifier_result.rewards if trial.verifier_result is not None else None
    error = trial.exception_info
    scored_agent_failure = (
        not install
        and rewards
        and trial.agent_execution is not None
        and error is not None
        and error.exception_type in {"AgentTimeoutError", "NonZeroAgentExitCodeError"}
    )
    if error is not None and not scored_agent_failure:
        raise RuntimeError(f"Harbor trial exception in {name}: {error}")
    if not install and not rewards:
        raise RuntimeError(f"missing official reward: {name}")


def environment_config(root: Path) -> dict:
    sources = {
        root / "runtime": "/opt/patchloop-runtime",
        root / "site": "/opt/patchloop-site",
        root / "source": "/opt/patchloop",
        # Harbor checks the pinned official npm release before skipping installation.
        root / "official-codex/nvm": "/root/.nvm",
    }
    proxy = "http://172.17.0.1:16444"
    return {
        "type": "docker",
        "delete": True,
        "force_build": False,
        "mounts": [
            {"type": "bind", "source": str(source.resolve()), "target": target, "read_only": True}
            for source, target in sources.items()
        ],
        "extra_docker_compose": [str(root / "build-proxy.json")],
        "env": {
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "http_proxy": proxy,
            "https_proxy": proxy,
            "NO_PROXY": "localhost,127.0.0.1,172.17.0.1",
            "no_proxy": "localhost,127.0.0.1,172.17.0.1",
        },
    }


def agent_config(root: Path, row: dict, agent: str) -> dict:
    protocol = read_protocol(root)
    if agent not in {"patchloop", "codex"}:
        raise ValueError(f"unsupported agent: {agent}")
    common = {
        "model_name": "openai/" + protocol["model"],
        "base_url": f"http://172.17.0.1:16443/{row['instance_id']}--{agent}/v1",
        "model_api_key_name": "OPENAI_API_KEY",
    }
    if agent == "patchloop":
        return {
            **common,
            "import_path": "harbor_agent:PatchLoopAgent",
            "kwargs": {"image_reference": row["image"], "experiment_protocol": protocol},
            "model_api_format": "openai_chat_completions",
        }
    return {
        **common,
        "name": "codex",
        "override_setup_timeout_sec": protocol["codex_setup_timeout_seconds"],
        "model_api_format": "openai_responses",
        "kwargs": {
            "version": protocol["codex_version"],
            "reasoning_effort": protocol["reasoning_effort"],
            "web_search": protocol["web_search"],
            "config": {
                "model": protocol["model"],
                "model_provider": "benchmark-openai",
                "model_reasoning_effort": protocol["reasoning_effort"],
                "web_search": protocol["web_search"],
                "developer_instructions": protocol["developer_instructions"],
                "model_providers": {
                    "benchmark-openai": {
                        "name": "Benchmark recorder",
                        "base_url": common["base_url"],
                        "env_key": "OPENAI_API_KEY",
                        "wire_api": "responses",
                        "requires_openai_auth": False,
                        "supports_websockets": False,
                        "request_max_retries": protocol["request_max_retries"],
                        "stream_max_retries": protocol["request_max_retries"],
                        "stream_idle_timeout_ms": 900000,
                    }
                },
            },
        },
    }


def job_config(root: Path, name: str, row: dict, agents: list[dict], *, install=False) -> dict:
    return {
        "job_name": name,
        "jobs_dir": str(root / "jobs"),
        "n_attempts": 1,
        "n_concurrent_trials": 1,
        "quiet": True,
        "retry": {"max_retries": 0},
        "install_only": install,
        "environment": environment_config(root),
        "agents": agents,
        "tasks": [{"path": str(root / "tasks" / row["instance_id"])}],
    }


def prepare(root: Path) -> dict:
    """Export inspectable official JobConfig inputs, without credentials or execution."""
    protocol = freeze_protocol(root)
    suite = json.loads((root / "suite.frozen.json").read_text(encoding="utf-8"))
    for index, row in enumerate(suite["instances"], 1):
        validate_task(root / "tasks" / row["instance_id"], row)
        prefix = f"{index:02d}-{row['instance_id']}"
        agents = [agent_config(root, row, agent) for agent in row["agent_order"]]
        configs = {
            prefix + "-install": job_config(root, prefix + "-install", row, agents, install=True),
            prefix + "-controls": job_config(
                root, prefix + "-controls", row, [{"name": "nop"}, {"name": "oracle"}]
            ),
            **{
                prefix + "-" + agent: job_config(root, prefix + "-" + agent, row, [config])
                for agent, config in zip(row["agent_order"], agents, strict=True)
            },
        }
        for name, config in configs.items():
            write(root / "prepared-configs" / f"{name}.json", config)
    result = {
        "phase": "configured_not_started",
        "model": protocol["model"],
        "reasoning_effort": protocol["reasoning_effort"],
        "protocol_sha256": protocol_digest(protocol),
        "total_model_cells": sum(len(row["agent_order"]) for row in suite["instances"]),
    }
    write(root / "configuration.json", result)
    return result


async def official_job(root: Path, name: str, row: dict, agents: list[dict], *, install=False):
    from harbor.job import Job
    from harbor.models.job.config import JobConfig

    config = JobConfig.model_validate(job_config(root, name, row, agents, install=install))
    result_file = root / "jobs" / name / "result.json"
    if result_file.exists():
        from harbor.models.job.result import JobResult

        saved = JobConfig.model_validate_json(
            (root / "configs" / f"{name}.json").read_text(encoding="utf-8")
        )
        if saved != config:
            raise ValueError(f"saved job configuration differs: {name}; use a new run directory")
        result = JobResult.model_validate_json(result_file.read_text())
        if result.finished_at is None:
            raise RuntimeError(f"unfinished official job requires inspection: {name}")
    else:
        write(root / "configs" / f"{name}.json", config.model_dump(mode="json"))
        job = await Job.create(config)
        if not install:
            from harbor_process_guard import AgentProcessGuard

            guard = AgentProcessGuard(root / "jobs" / name)
            job.on_agent_started(guard.start)
            job.on_agent_ended(guard.end)
        result = await job.run()
    trials = result.trial_results
    if len(trials) != len(agents):
        # Harbor may omit trial bodies from aggregate JSON; read its own trial files.
        from harbor.models.trial.result import TrialResult

        trials = [
            TrialResult.model_validate_json(p.read_text())
            for p in (root / "jobs" / name).glob("*/result.json")
        ]
    if len(trials) != len(agents):
        raise RuntimeError(f"unexpected Harbor trial count: {name}")
    for trial in trials:
        validate_trial_result(trial, name=name, install=install)
    return trials


async def run(root: Path, limit: int | None) -> None:
    from importlib.metadata import version

    protocol = freeze_protocol(root)
    if version("harbor") != protocol["harbor_version"]:
        raise ValueError("installed Harbor differs from frozen version")
    suite = json.loads((root / "suite.frozen.json").read_text())
    rows = suite["instances"][:limit]
    os.environ["OPENAI_API_KEY"] = json.loads((root / "secrets/client.json").read_text())["token"]
    completed = []
    state = {
        "runner": "harbor==" + protocol["harbor_version"],
        "protocol_sha256": protocol_digest(protocol),
        "model": protocol["model"],
        "reasoning_effort": protocol["reasoning_effort"],
        "total_model_cells": sum(len(row["agent_order"]) for row in rows),
        "started_at": time.time(),
        "completed": completed,
    }

    def progress(phase: str, row: dict):
        state.update(phase=phase, instance_id=row["instance_id"], updated_at=time.time())
        write(root / "status.json", state)
        print(json.dumps({k: v for k, v in state.items() if k != "completed"}), flush=True)

    try:
        for index, row in enumerate(rows, 1):
            validate_task(root / "tasks" / row["instance_id"], row)
            prefix = f"{index:02d}-{row['instance_id']}"
            agents = [agent_config(root, row, a) for a in row["agent_order"]]
            progress("install_preflight", row)
            await official_job(root, prefix + "-install", row, agents, install=True)
            progress("official_nop_oracle_preflight", row)
            controls = await official_job(
                root, prefix + "-controls", row, [{"name": "nop"}, {"name": "oracle"}]
            )
            for trial in controls:
                expected = 1 if trial.config.agent.name == "oracle" else 0
                if trial.verifier_result.rewards.get("reward") != expected:
                    raise RuntimeError(f"control reward mismatch: {trial.trial_name}")
            # Separate one-trial jobs preserve frozen agent order exactly.
            for agent_name, agent in zip(row["agent_order"], agents, strict=True):
                progress("running_" + agent_name, row)
                trials = await official_job(root, prefix + "-" + agent_name, row, [agent])
                trial = trials[0]
                completed.append(
                    {
                        "instance_id": row["instance_id"],
                        "agent": agent_name,
                        "rewards": trial.verifier_result.rewards,
                        "trial_uri": trial.trial_uri,
                        "split": row["split"],
                        "agent_exception": (
                            trial.exception_info.exception_type if trial.exception_info else None
                        ),
                    }
                )
                progress("scored_" + agent_name, row)
            if index == 1:
                write(root / "first-pair-completed.json", completed)
        progress("completed", rows[-1])
    except BaseException as error:
        state.update(
            phase="paused",
            error_type=type(error).__name__,
            error=str(error),
            updated_at=time.time(),
        )
        write(root / "status.json", state)
        raise
    finally:
        # A full stop ends this process's credential use. A resume transfers fresh tokens.
        os.environ.pop("OPENAI_API_KEY", None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    if args.prepare_only:
        print(json.dumps(prepare(args.root.resolve()), indent=2))
    else:
        asyncio.run(run(args.root.resolve(), args.limit))
