"""Run a frozen SWE-rebench suite once per native agent; persist every stage."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from swe_rebench_support import (
    SWERebenchSandbox,
    agent_needs_inspection,
    command,
    grade,
    load_suite,
    need_agent,
    sha256,
    task_prompt,
)

from patchloop.domain import TaskBudget, TaskExecutionConfig
from patchloop.evaluation.swebench import export_patch, write_json
from patchloop.persistence import SQLiteStore
from patchloop.providers import ProfileResolver
from patchloop.providers.contracts import ProviderBinding


def repository_benchmark_budget(overrides: dict | None = None) -> TaskBudget:
    defaults = json.loads(Path(__file__).with_name("repository_task_budget.json").read_bytes())
    return TaskBudget.for_new_task(**{**defaults, **(overrides or {})})


def execution_config() -> TaskExecutionConfig:
    return TaskExecutionConfig.for_new_task(
        # This benchmark baseline predates portable discovery; preserve frozen runs.
        # A new Harbor protocol can explicitly override these two fields.
        code_understanding_profile="legacy_v1",
        python_code_intelligence=True,
        tool_contract_version="recovery_v1",
        tool_recovery_policy="feedback_v1",
        python_navigation="jedi_v1",
        command_execution_policy="sandboxed_argv_v1",
        harness_summary_tiers_units={
            "low": 8000,
            "mid_low": 16000,
            "mid": 32000,
            "mid_high": 48000,
            "high": 64000,
        },
        output_recovery_policy="history_hint_v1",
        edit_recovery_policy="last_edit_v1",
        repair_feedback_policy="repeat_check_v1",
        post_edit_diagnostics="python_compile_v1",
        command_output_presentation="head_tail_v1",
        environment_observation="workspace_v1",
        command_workdir_policy="repository_relative_v1",
        tool_scheduling_policy="read_parallel_v1",
        repair_scope_policy="off",
    )


def resume_checkpoint(cell: Path, request_id: str):
    """Locate exactly one existing task; never infer a fresh run from a missing checkpoint."""
    path = cell / "workspace/.patchloop/patchloop.db"
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        ids = [row[0] for row in connection.execute("SELECT id FROM tasks")]
    if len(ids) != 1:
        raise ValueError("resume requires exactly one persisted task")
    store = SQLiteStore(path)
    task = store.get_task(ids[0])
    checkpoint = store.get_checkpoint(task.id)
    if (
        task.status.value != "running"
        or checkpoint.pending_provider_request_id != request_id
        or checkpoint.pending_effect_ids
    ):
        raise ValueError("resume does not match the interrupted provider request")
    return store, task, checkpoint


def resume_provider_call(invoke, cell: Path, request_id: str):
    _, task, _ = resume_checkpoint(cell, request_id)
    # Runtime claims ownership, checks the receipt, and accounts for unknown usage.
    return invoke(task, request_id)


def patchloop_worker(
    root: Path, row: dict, prepared: dict, cell: Path, retry_provider_request_id: str | None = None
) -> None:
    from run_swebench import run_agent

    for key in ("OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_BASE_URL", "OPENAI_REASONING_EFFORT"):
        os.environ.pop(key, None)
    env = root / "secrets/client.env"
    resolved = ProfileResolver().resolve(
        "openai-wide", "gpt-6.1-sol", config_path=root / "source/providers.toml", env_file=env
    )
    payload = resolved.model_dump(mode="json", exclude={"fingerprint"})
    # Runtime runs on the host; plaintext provider transport is loopback-only.
    payload["base_url"] = f"http://127.0.0.1:16443/{row['instance_id']}--patchloop/v1"
    payload["pricing"] = None
    binding = ProviderBinding.model_validate(payload)
    if binding.generation.reasoning_effort != "high":
        raise ValueError("reasoning effort differs from frozen protocol")
    workspace = cell / "workspace"
    sandbox = SWERebenchSandbox(
        prepared["image"],
        prepared["workdir"],
        cell / "home",
        prepared["environment"],
        prepared.get("frozen_links"),
    )
    budget = repository_benchmark_budget()
    write_json(cell / "binding.json", binding.model_dump(mode="json"))
    write_json(cell / "execution.json", execution_config().model_dump(mode="json"))

    def invoke(resume_task=None, request_id=None):
        return run_agent(
            None,
            {},
            workspace,
            prepared["image"],
            binding,
            budget,
            env,
            execution_config=execution_config(),
            task_goal=(cell / "prompt.txt").read_text(),
            sandbox_override=sandbox,
            benchmark_approval="sandboxed_benchmark_v1",
            resume_task=resume_task,
            retry_provider_request_id=request_id,
        )

    task = (
        resume_provider_call(invoke, cell, retry_provider_request_id)
        if retry_provider_request_id
        else invoke()
    )
    write_json(cell / "task.json", task.model_dump(mode="json"))


def codex_config(gateway: str, instance_id: str) -> str:
    return f"""model = "gpt-6.1-sol"
model_provider = "benchmark-openai"
model_reasoning_effort = "high"
approval_policy = "never"
sandbox_mode = "danger-full-access"
web_search = "disabled"
[model_providers.benchmark-openai]
name = "Benchmark recorder"
base_url = "http://{gateway}:16443/{instance_id}--codex/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 2
stream_idle_timeout_ms = 900000
"""


def codex_command(root: Path, row: dict, prepared: dict, cell: Path) -> list[str]:
    network = json.loads((root / "network.json").read_text())
    codex_home = cell / "codex-home"
    codex_home.mkdir(exist_ok=True)
    (codex_home / "config.toml").write_text(codex_config(network["gateway"], row["instance_id"]))
    client = json.loads((root / "secrets/client.json").read_text())
    args = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--name",
        "swerebench-codex",
        "--network",
        network["name"],
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--cpus",
        "4",
        "--memory",
        "8g",
        "--memory-swap",
        "8g",
        "--pids-limit",
        "1024",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:rw,exec,nosuid,nodev,size=1024m",
        "--workdir",
        prepared["workdir"],
    ]
    for source, target, readonly in [
        (cell / "workspace", prepared["workdir"], False),
        (cell / "home", "/root", False),
        (root / "bin", "/opt/codex-bin", True),
        (codex_home, "/codex-home", False),
        (cell / "records", "/records", False),
    ]:
        source.mkdir(exist_ok=True)
        args += [
            "--mount",
            f"type=bind,source={source},target={target}" + (",readonly" if readonly else ""),
        ]
    env = dict(
        prepared["environment"],
        CODEX_HOME="/codex-home",
        OPENAI_API_KEY=client["token"],
        NO_PROXY="*",
        TERM="dumb",
        RUST_LOG="warn",
    )
    env["PATH"] = "/opt/codex-bin:" + env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    for key, value in env.items():
        args += ["--env", key + "=" + value]
    return [
        *args,
        "--entrypoint",
        "/opt/codex-bin/codex-exec",
        prepared["image"],
        "--json",
        "--color",
        "never",
        "--output-last-message",
        "/records/final.txt",
        "-",
    ]


def initialize_cell(root: Path, row: dict, prepared: dict, cell: Path, agent: str) -> dict:
    cell.mkdir(parents=True, exist_ok=True)
    state_path = cell / "state.json"
    if state_path.exists():
        return json.loads(state_path.read_text())
    if (cell / "workspace").exists():
        raise RuntimeError("partial initialization requires inspection before reuse")
    # Reflink where available, independent writable copies otherwise; never hardlinks.
    for name in ("workspace", "home"):
        command(["cp", "-a", "--reflink=auto", prepared[name], str(cell / name)], timeout=900)
    (cell / "prompt.txt").write_text(task_prompt(root / "evaluator/tasks" / row["instance_id"]))
    state = {
        "instance_id": row["instance_id"],
        "agent": agent,
        "split": row["split"],
        "language": row["language"],
        "phase": "prepared",
        "image": prepared["image"],
        "prompt_sha256": sha256(cell / "prompt.txt"),
        "suite_sha256": sha256(root / "suite.frozen.json"),
        "environment_sha256": sha256(root / "prepared" / row["instance_id"] / "environment.json"),
    }
    write_json(state_path, state)
    return state


def run_cell(
    root: Path, row: dict, prepared: dict, agent: str, *, resume_request_id: str | None = None
) -> dict:
    cell = root / "runs" / row["instance_id"] / agent
    state = initialize_cell(root, row, prepared, cell, agent)
    state_path = cell / "state.json"
    if (
        state["environment_sha256"]
        != sha256(root / "prepared" / row["instance_id"] / "environment.json")
        or state["suite_sha256"] != sha256(root / "suite.frozen.json")
        or state["image"] != prepared["image"]
    ):
        raise RuntimeError("frozen cell identity changed")
    if state["phase"] == "completed":
        return state
    prior_seconds = 0.0
    if resume_request_id:
        if agent != "patchloop" or state["phase"] != "paused":
            raise ValueError("explicit provider resume requires a paused PatchLoop cell")
        _, task, checkpoint = resume_checkpoint(cell, resume_request_id)
        archive = cell / "records" / f"resume-{time.time_ns()}"
        archive.mkdir(parents=True)
        for name in ("state.json", "stdout.jsonl", "stderr.log", "binding.json", "task.json"):
            if (cell / name).exists():
                shutil.copy2(cell / name, archive / name)
        prior_seconds = checkpoint.elapsed_seconds
        evidence = {
            "task_id": task.id,
            "request_id": resume_request_id,
            "checkpoint_step": checkpoint.next_step_index,
            "elapsed_seconds": prior_seconds,
            "authorized_at": time.time(),
            "source": "explicit_resume_cli",
        }
        write_json(archive / "authorization.json", evidence)
        state.setdefault("resume_history", []).append(evidence)
    if resume_request_id or need_agent(state):
        state.update(phase="agent_running", started_at=time.time())
        write_json(state_path, state)
        if agent == "patchloop":
            args = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--root",
                str(root),
                "--worker",
                row["instance_id"],
            ]
            if resume_request_id:
                args += ["--retry-provider-request", resume_request_id]
            stdin = subprocess.DEVNULL
        else:
            args = codex_command(root, row, prepared, cell)
            stdin = (cell / "prompt.txt").open("rb")
        try:
            with (cell / "stdout.jsonl").open("wb") as out, (cell / "stderr.log").open("wb") as err:
                process = subprocess.Popen(
                    args, stdin=stdin, stdout=out, stderr=err, start_new_session=True
                )
                state["pid"] = process.pid
                write_json(state_path, state)
                try:
                    result = process.wait(
                        timeout=3000 if agent == "codex" else max(0, 3000 - prior_seconds) + 120
                    )
                    reason = "agent_exit"
                except subprocess.TimeoutExpired:
                    if agent == "codex":
                        subprocess.run(
                            ["docker", "stop", "-t", "10", "swerebench-codex"],
                            capture_output=True,
                            timeout=30,
                        )
                    process.terminate()
                    try:
                        process.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    result, reason = -1, "task_timeout"
            state.update(
                agent_exit=result,
                stop_reason=reason,
                agent_seconds=prior_seconds + time.time() - state["started_at"],
            )
            # Keep every final tree, including failures. Grading is independently resumable.
            (cell / "patch.diff").write_text(export_patch(cell / "workspace"))
            state.update(phase="patch_saved", patch_sha256=sha256(cell / "patch.diff"))
            if agent == "patchloop" and (cell / "task.json").exists():
                task = json.loads((cell / "task.json").read_text())
                state["task_status"] = task.get("status")
                state["runtime_condition"] = task.get("runtime_condition")
            if agent_needs_inspection(state):
                state["phase"] = "paused"
                write_json(state_path, state)
                raise RuntimeError(
                    "agent paused; preserve its checkpoint instead of scoring a terminal attempt"
                )
            write_json(state_path, state)
        finally:
            if hasattr(stdin, "close"):
                stdin.close()
    state["phase"] = "grading"
    write_json(state_path, state)
    if sha256(cell / "patch.diff") != state["patch_sha256"]:
        raise RuntimeError("saved patch changed before grading")
    verdict = grade(root, row, prepared, cell / "grading", patch=cell / "patch.diff")
    state["evaluation"] = verdict
    state["phase"] = "completed" if verdict["outcome"] != "evaluation_error" else "patch_saved"
    write_json(state_path, state)
    if state["phase"] != "completed":
        raise RuntimeError("grading failed; resume will grade the saved patch only")
    # Infrastructure failures must not silently consume all subsequent cells.
    if state.get("agent_exit") not in {0, -1}:
        raise RuntimeError("agent exited unexpectedly; patch graded, inspect before continuing")
    if state.get("runtime_condition") in {
        "paused",
        "waiting_for_provider",
        "waiting_for_approval",
        "provider_error",
    }:
        raise RuntimeError("runtime paused; inspect persisted request/approval before continuing")
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--worker")
    parser.add_argument("--resume-instance")
    parser.add_argument("--retry-provider-request")
    args = parser.parse_args()
    root = args.root.resolve()
    suite = load_suite(root / "suite.frozen.json")
    if suite["status"] != "environment_preflight_passed":
        raise ValueError("formal execution requires all environment controls")
    if not args.worker and bool(args.resume_instance) != bool(args.retry_provider_request):
        raise ValueError("resume requires both the instance and exact provider request ID")
    if args.resume_instance and args.resume_instance not in {
        row["instance_id"] for row in suite["instances"]
    }:
        raise ValueError("resume instance is not in the frozen suite")
    if args.worker:
        row = next(r for r in suite["instances"] if r["instance_id"] == args.worker)
        prepared = json.loads(
            (root / "prepared" / row["instance_id"] / "environment.json").read_text()
        )
        patchloop_worker(
            root,
            row,
            prepared,
            root / "runs" / row["instance_id"] / "patchloop",
            args.retry_provider_request,
        )
        return 0
    import fcntl

    with (root / "experiment.lock").open("w") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        completed = []
        try:
            for row in suite["instances"]:
                prepared = json.loads(
                    (root / "prepared" / row["instance_id"] / "environment.json").read_text()
                )
                for agent in row["agent_order"]:
                    write_json(
                        root / "status.json",
                        {
                            "phase": "running",
                            "instance_id": row["instance_id"],
                            "agent": agent,
                            "completed": len(completed),
                            "total": 60,
                        },
                    )
                    completed.append(
                        run_cell(
                            root,
                            row,
                            prepared,
                            agent,
                            resume_request_id=(
                                args.retry_provider_request
                                if row["instance_id"] == args.resume_instance
                                and agent == "patchloop"
                                else None
                            ),
                        )
                    )
                    write_json(root / "results.json", completed)
            write_json(root / "status.json", {"phase": "completed", "completed": 60, "total": 60})
            return 0
        except Exception as error:
            current = json.loads((root / "status.json").read_text())
            current.update(phase="paused", error_type=type(error).__name__, error=str(error))
            write_json(root / "status.json", current)
            write_json(
                root / "pause.json",
                {
                    "type": type(error).__name__,
                    "message": str(error),
                    "completed": len(completed),
                    "at": time.time(),
                },
            )
            raise


if __name__ == "__main__":
    raise SystemExit(main())
