"""Prepare and run a fixed SWE-bench subset. Model execution is explicitly opt-in.

Run from the packaged PatchLoop checkout. All benchmark state belongs outside it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from patchloop.context.prompts import layered_system_prompt, system_prompt
from patchloop.domain import (
    ContextFeaturesV1,
    PromptCacheLayout,
    Task,
    TaskBudget,
    TaskExecutionConfig,
)
from patchloop.evaluation.coding import _coding_tools
from patchloop.evaluation.evidence import write_failure_evidence
from patchloop.evaluation.public_checks import PublicChecks, run_public_checks
from patchloop.evaluation.swebench import (
    DATASET,
    DATASET_REVISION,
    HARNESS_REVISION,
    EvaluationBudgetError,
    EvaluationBudgetLedger,
    SuiteLock,
    SWEBenchSandbox,
    export_patch,
    official_outcome,
    public_problem,
    sha256_file,
    verify_base_checkout,
    write_json,
)
from patchloop.events import Event, EventLogger
from patchloop.execution.approvals import ApprovalService
from patchloop.persistence import SQLiteStore
from patchloop.providers import CredentialResolver, ProfileResolver, ProviderFactory
from patchloop.providers.transport import HttpxTransport
from patchloop.runtime import AgentRuntime
from patchloop.sandbox import DockerSandboxConfig, GeneralCommandSandbox
from patchloop.tools import PermissionLevel, ToolContext, ToolGateway, ToolPolicy

ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / "benchmarks/swebench/verified-first.lock.json"


def command(argv: list[str], *, cwd: Path | None = None, timeout: int = 120) -> str:
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{argv[0]} exited {result.returncode}: {result.stderr[-2000:]}")
    return result.stdout.strip()


def source_files() -> list[Path]:
    return sorted(
        [
            *ROOT.joinpath("src").rglob("*.py"),
            ROOT / "benchmarks/run_swebench.py",
            ROOT / "benchmarks/run_component_ablation.py",
            ROOT / "benchmarks/swebench/repair-scope-v1.protocol.json",
            LOCK_PATH,
            ROOT / "pyproject.toml",
            ROOT / "uv.lock",
            ROOT / "benchmarks/swebench/harness-requirements.lock",
            ROOT / "benchmarks/swebench/agent-test-requirements.lock",
            ROOT / "benchmarks/swebench/Dockerfile.test-tools",
        ]
    )


def source_digest() -> str:
    digest = hashlib.sha256()
    for path in source_files():
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def archive_source(root: Path) -> None:
    """Archive the exact executable inputs, including uncommitted and untracked sources."""
    manifest = {}
    for path in source_files():
        relative = path.relative_to(ROOT)
        destination = root / "source" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        manifest[relative.as_posix()] = sha256_file(path)
    write_json(
        root / "source-manifest.json",
        {
            "files": manifest,
            "source_sha256": source_digest(),
            "commit": command(["git", "rev-parse", "HEAD"], cwd=ROOT),
        },
    )
    diff = command(
        ["git", "diff", "HEAD", "--", "src", "benchmarks", "pyproject.toml", "uv.lock"], cwd=ROOT
    )
    (root / "source-dirty.diff").write_text(diff + "\n", encoding="utf-8")


def check_host(root: Path, *, initial: bool) -> dict:
    checks = {"linux": sys.platform == "linux", "x86_64": platform.machine() in ("x86_64", "AMD64")}
    checks["python_312"] = sys.version_info[:2] == (3, 12)
    checks["cpu"] = (os.cpu_count() or 0) >= 8
    memory_gib = 0.0
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        memory_gib = (
            int(
                next(
                    x for x in meminfo.read_text().splitlines() if x.startswith("MemTotal:")
                ).split()[1]
            )
            / 1024**2
        )
    checks["memory"] = memory_gib >= 14  # a nominal 16GB VM has less usable RAM
    probe = root if root.exists() else root.parent
    free_gib = shutil.disk_usage(probe).free / 1024**3
    checks["disk"] = free_gib >= (120 if initial else 30)
    checks["cgroup_v2"] = Path("/sys/fs/cgroup/cgroup.controllers").exists()
    docker = {}
    try:
        docker = json.loads(command(["docker", "info", "--format", "{{json .}}"], timeout=30))
        checks["docker"] = docker.get("OSType") == "linux" and docker.get("CgroupVersion") == "2"
        docker_root = Path(docker["DockerRootDir"])
        checks["docker_disk"] = shutil.disk_usage(docker_root).free / 1024**3 >= (
            120 if initial else 30
        )
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
        checks["docker"] = False
    result = {
        "checks": checks,
        "passed": all(checks.values()),
        "memory_gib": memory_gib,
        "free_gib": free_gib,
        "docker_version": docker.get("ServerVersion"),
        "docker_root": docker.get("DockerRootDir"),
    }
    return result


def load_rows(root: Path, lock: SuiteLock) -> dict[str, dict]:
    import pyarrow.parquet as pq

    path = root / "evaluator/verified.parquet"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        url = (
            f"https://huggingface.co/datasets/{DATASET}/resolve/{DATASET_REVISION}/"
            "data/test-00000-of-00001.parquet"
        )
        temporary = path.with_suffix(".download")
        with urllib.request.urlopen(url, timeout=90) as response, temporary.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        if sha256_file(temporary) != lock.parquet_sha256:
            raise ValueError("downloaded dataset checksum mismatch")
        temporary.replace(path)
    if sha256_file(path) != lock.parquet_sha256:
        raise ValueError("dataset checksum mismatch")
    return {r["instance_id"]: r for r in pq.read_table(path).to_pylist()}


def prepare_agent_image(
    root: Path,
    instance,
    official_id: str,
    pull_reference: str | None = None,
) -> tuple[str, str | None]:
    """Add isolated pytest only when missing; the official grader keeps the original image."""
    available = command(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "/opt/miniconda3/envs/testbed/bin/python",
            official_id,
            "-c",
            "import importlib.util; print('yes' if importlib.util.find_spec('pytest') else 'no')",
        ]
    )
    if available == "yes":
        return official_id, None
    if available != "no":
        raise ValueError("unexpected pytest availability probe")
    requirement = ROOT / "benchmarks/swebench/agent-test-requirements.lock"
    dockerfile = ROOT / "benchmarks/swebench/Dockerfile.test-tools"
    signature = hashlib.sha256(
        instance.image_reference.encode() + requirement.read_bytes() + dockerfile.read_bytes()
    ).hexdigest()
    tag = "patchloop-swe-test-tools:" + signature[:20]
    context = root.parent / "agent-test-tools"
    if not (context / "wheels").is_dir():
        raise ValueError("fixed pytest wheels missing; complete CVM bootstrap first")
    shutil.copyfile(requirement, context / "requirements.lock")
    shutil.copyfile(dockerfile, context / "Dockerfile")
    command(
        [
            "docker",
            "build",
            "--network",
            "none",
            "--pull=false",
            "--tag",
            tag,
            "--build-arg",
            "BASE_IMAGE=" + (pull_reference or instance.image_reference),
            "--build-arg",
            "TOOLING_SHA=" + signature,
            str(context),
        ],
        timeout=300,
    )
    built = json.loads(command(["docker", "image", "inspect", tag]))[0]
    if built["Config"]["Labels"].get("patchloop.test-tools.sha256") != signature:
        raise ValueError("test tooling image identity mismatch")
    return built["Id"], tag


def image_reference(instance, registry: str | None = None) -> str:
    if registry is not None and not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", registry):
        raise ValueError("image registry must be a hostname with optional port")
    return (registry + "/" if registry else "") + instance.image_reference


def ensure_pinned_image(reference: str, expected_id: str | None = None) -> dict:
    """Reuse the exact local digest; only an absent image permits a network pull."""
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", reference):
        raise ValueError("image reference must be pinned by digest")
    result = subprocess.run(
        ["docker", "image", "inspect", reference],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode:
        # A daemon/permission error is not evidence that the image is absent.
        missing = any(
            line.strip()
            in (
                f"Error response from daemon: No such image: {reference}",
                f"Error: No such image: {reference}",
                f"Error: No such object: {reference}",
            )
            for line in result.stderr.splitlines()
        )
        if not missing:
            raise RuntimeError(
                f"docker image inspect exited {result.returncode}: {result.stderr[-2000:]}"
            )
        command(["docker", "pull", reference], timeout=1200)
        info = json.loads(command(["docker", "image", "inspect", reference]))[0]
    else:
        info = json.loads(result.stdout)[0]
    if reference not in (info.get("RepoDigests") or []):
        raise ValueError("image digest changed")
    if expected_id is not None and info["Id"] != expected_id:
        raise ValueError("saved image ID conflicts with local image")
    return info


def prepare_workspace(
    root: Path,
    instance,
    workspace: Path,
    registry: str | None = None,
) -> tuple[str, str]:
    """Only official base repository files are copied; gold/test patches stay in evaluator data."""
    image_lock_path = root / "images.lock.json"
    image_locks = json.loads(image_lock_path.read_text()) if image_lock_path.exists() else {}
    reference = image_reference(instance, registry)
    if (
        instance.instance_id in image_locks
        and image_locks[instance.instance_id]["digest"] != reference
    ):
        raise ValueError("saved image lock conflicts with suite lock")
    info = ensure_pinned_image(reference, image_locks.get(instance.instance_id, {}).get("id"))
    digest = reference
    image_locks[instance.instance_id] = {
        "digest": digest,
        "id": info["Id"],
        "upstream": instance.image_reference,
    }
    write_json(image_lock_path, image_locks)
    name = "patchloop-extract-" + uuid4().hex
    command(["docker", "create", "--name", name, digest, "true"])
    try:
        workspace.mkdir(parents=True, exist_ok=False)
        command(["docker", "cp", f"{name}:/testbed/.", str(workspace)], timeout=300)
    finally:
        command(["docker", "rm", name])
    # Fresh history prevents future commits in the official checkout from leaking answers.
    git_path = workspace / ".git"
    if git_path.is_symlink() or not git_path.is_dir():
        raise ValueError("unexpected image Git metadata")
    git_path.resolve().relative_to(workspace.resolve())
    # Official images commit dependency/test-runner setup edits. Restore the task's
    # tracked source in this fresh private copy, keeping installed/compiled dependencies.
    command(["git", "reset", "--hard", instance.base_commit], cwd=workspace)
    verify_base_checkout(workspace, instance.base_commit)
    shutil.rmtree(git_path)
    if (workspace / ".patchloop").exists():
        raise ValueError("base image unexpectedly contains PatchLoop state")
    command(["git", "init", "-q"], cwd=workspace)
    command(["git", "config", "user.name", "PatchLoop Evaluation"], cwd=workspace)
    command(["git", "config", "user.email", "evaluation@patchloop.invalid"], cwd=workspace)
    command(["git", "config", "core.autocrlf", "false"], cwd=workspace)
    command(["git", "add", "-A"], cwd=workspace)
    command(["git", "commit", "-qm", "chore:固定评测初始代码"], cwd=workspace)
    agent_id, agent_tag = prepare_agent_image(root, instance, info["Id"], reference)
    image_locks[instance.instance_id].update(agent_id=agent_id, agent_tag=agent_tag)
    write_json(image_lock_path, image_locks)
    return digest, agent_id


def sandbox_for(image: str) -> SWEBenchSandbox:
    return SWEBenchSandbox(
        DockerSandboxConfig(
            image=image,
            cpus=4,
            memory_mb=6144,
            pids_limit=512,
            tmpfs_mb=512,
        )
    )


def run_agent(
    instance,
    row: dict,
    workspace: Path,
    image: str,
    binding,
    budget: TaskBudget,
    env_file: Path | None,
    optimization: str = "balanced_v1",
    context_features: ContextFeaturesV1 | None = None,
    tool_contract_version: str = "legacy_v1",
    harness_summary_mid_units: int | None = None,
    python_navigation: str = "disabled",
    compression_policy: str = "legacy_v1",
    context_budget_policy: str | None = None,
    harness_summary_tiers_units: dict[str, int] | None = None,
    harness_compaction_max_output_tokens: int | None = None,
    command_execution_policy: str = "restricted_v1",
    repair_scope_policy: str = "off",
    execution_config: TaskExecutionConfig | None = None,
    tool_recovery_policy: str = "legacy_limits_v1",
    output_recovery_policy: str = "legacy_v1",
    edit_recovery_policy: str = "off",
    repair_feedback_policy: str = "off",
    post_edit_diagnostics: str = "off",
    command_output_presentation: str = "legacy_tail_v1",
    environment_observation: str = "legacy_v1",
    command_workdir_policy: str = "repository_root_v1",
    tool_scheduling_policy: str = "serial_v1",
    benchmark_approval: str = "manual",
    resume_task: Task | None = None,
    retry_provider_request_id: str | None = None,
    task_goal: str | None = None,
    sandbox_override: SWEBenchSandbox | None = None,
    state_directory: Path | None = None,
) -> Task:
    execution = execution_config or TaskExecutionConfig.for_new_task(
        prompt_cache_layout=PromptCacheLayout.APPEND_ONLY,
        append_only_optimization=optimization,
        context_features=context_features,
        tool_contract_version=tool_contract_version,
        tool_recovery_policy=tool_recovery_policy,
        output_recovery_policy=output_recovery_policy,
        edit_recovery_policy=edit_recovery_policy,
        repair_feedback_policy=repair_feedback_policy,
        post_edit_diagnostics=post_edit_diagnostics,
        command_output_presentation=command_output_presentation,
        environment_observation=environment_observation,
        command_workdir_policy=command_workdir_policy,
        tool_scheduling_policy=tool_scheduling_policy,
        harness_summary_mid_units=harness_summary_mid_units,
        python_navigation=python_navigation,
        compression_policy=compression_policy,
        **({"context_budget_policy": context_budget_policy} if context_budget_policy else {}),
        harness_summary_tiers_units=harness_summary_tiers_units,
        harness_compaction_max_output_tokens=harness_compaction_max_output_tokens,
        command_execution_policy=command_execution_policy,
        repair_scope_policy=repair_scope_policy,
    )
    execution = TaskExecutionConfig.model_validate(
        {
            **execution.model_dump(mode="json"),
            "allowed_permissions": ["read", "write", "execute"],
            "sandbox_image": image,
            "provider": binding,
        }
    )
    state = state_directory or workspace / ".patchloop"
    trace = EventLogger(state / "trace.jsonl")
    store = SQLiteStore(state / "patchloop.db")
    credential = CredentialResolver().resolve(binding, env_file=env_file)
    transport = HttpxTransport(binding.base_url, credential=credential, config=binding.transport)
    provider = ProviderFactory().create(binding, transport)
    sandbox = sandbox_override if sandbox_override is not None else sandbox_for(image)
    if sandbox.config.image != image:
        raise ValueError("benchmark sandbox image differs from frozen run")
    if sandbox_override is not None:
        identity = {
            "type": type(sandbox).__qualname__,
            "config": sandbox.config.model_dump(mode="json"),
            "command_root": sandbox.command_root,
            "adapter": (
                sandbox.benchmark_identity() if hasattr(sandbox, "benchmark_identity") else None
            ),
        }
        identity_path = state / "benchmark_sandbox.json"
        if resume_task is not None:
            if not identity_path.exists() or json.loads(identity_path.read_text()) != identity:
                raise ValueError("benchmark sandbox differs from frozen resume identity")
        else:
            write_json(identity_path, identity)
    goal = (
        task_goal
        if task_goal is not None
        else public_problem(instance, row, execution.command_execution_policy)
    )
    if not goal.strip():
        raise ValueError("benchmark task goal must not be empty")
    tool_context = ToolContext(workspace, sandbox)
    if (
        benchmark_approval == "sandboxed_benchmark_v1"
        and sandbox_override is not None
        and sandbox.name == "managed"
        and isinstance(sandbox, GeneralCommandSandbox)
    ):
        # The installed Harbor worker already attested this container/repository.
        # Cache writes may change its files between approval and claim. Authority
        # remains exact argv/workdir/session/config/isolation, not a file snapshot.
        sandbox.prepare_general_execution(workspace)
        tool_context.command_approval_sandbox = sandbox
    gateway = ToolGateway(
        tool_context,
        _coding_tools(
            layered=execution.append_only_optimization == "layered_v1",
            recovery=execution.tool_contract_version == "recovery_v1",
            edit_recovery=execution.edit_recovery_policy == "last_edit_v1",
            jedi_navigation=execution.python_navigation == "jedi_v1",
            python_index=execution.python_code_intelligence,
            command_execution_policy=execution.command_execution_policy,
        ),
        trace,
        ToolPolicy(
            frozenset({PermissionLevel.READ, PermissionLevel.WRITE, PermissionLevel.EXECUTE})
        ),
    )
    task = resume_task or Task(
        id="swe-" + uuid4().hex,
        goal=goal,
        repository=str(workspace),
        budget=budget,
        execution=execution,
    )
    if resume_task is not None and (
        task.repository != str(workspace)
        or task.goal != goal
        or task.execution != execution
        or task.budget != budget
    ):
        raise ValueError("approval resume task configuration differs from frozen run")
    return drive_benchmark_runtime(
        AgentRuntime(provider, gateway, trace, store),
        task,
        gateway,
        store,
        trace,
        benchmark_approval=benchmark_approval,
        resume=resume_task is not None,
        retry_provider_request_id=retry_provider_request_id,
        authorized_sandbox=sandbox if sandbox.name == "managed" else None,
    )


def drive_benchmark_runtime(
    runtime,
    task: Task,
    gateway,
    store,
    trace,
    *,
    benchmark_approval: str = "manual",
    resume: bool = False,
    retry_provider_request_id: str | None = None,
    authorized_sandbox=None,
) -> Task:
    """Honor explicit unattended sandbox authorization through exact, once-only approvals."""
    if benchmark_approval not in {"manual", "sandboxed_benchmark_v1"}:
        raise ValueError("unknown benchmark approval mode")
    result = (
        runtime.resume(
            store.get_task(task.id),
            store.get_checkpoint(task.id),
            **(
                {"retry_provider_request_id": retry_provider_request_id}
                if retry_provider_request_id
                else {}
            ),
        )
        if resume
        else runtime.run(task)
    )
    approved_calls = set()
    while (
        benchmark_approval == "sandboxed_benchmark_v1"
        and result.runtime_condition.value == "waiting_for_approval"
    ):
        pending = [a for a in store.list_approvals(task.id) if a.status.value == "pending"]
        if len(pending) != 1:
            break
        approval = pending[0]
        effect = store.get_effect(approval.effect_id)
        descriptor = effect.action_descriptor
        if (
            result.execution.command_execution_policy != "sandboxed_argv_v1"
            or not (
                isinstance(gateway.context.sandbox, SWEBenchSandbox)
                or (
                    authorized_sandbox is not None
                    and gateway.context.sandbox is authorized_sandbox
                    and authorized_sandbox.name == "managed"
                    and isinstance(authorized_sandbox, GeneralCommandSandbox)
                )
            )
            or effect.task_id != result.id
            or effect.status.value != "waiting_for_approval"
            or effect.tool_name != "run_command"
            or effect.provider_call_id in approved_calls
            or descriptor is None
            or descriptor.workspace_ref != result.repository
            or descriptor.session_id != result.session_id
            or effect.policy_evaluation is None
            or effect.policy_evaluation.matched_rule_ids
        ):
            break
        # The yield released Runtime's lease. Resume revalidates workspace/isolation under
        # a fresh lease; the outer decision only authorizes this exact persisted binding.
        config_version = store.get_session(result.session_id).config_version
        current = gateway.policy.engine.evaluate(
            descriptor,
            rules=(*gateway.policy.rules, *store.list_policy_rules(result.repository)),
            policy_version=gateway.policy.version,
            config_version=config_version,
        )
        if (
            current.decision.value != "require_approval"
            or current.matched_rule_ids
            or current.policy_version != approval.policy_version
            or current.config_version != approval.config_version
            or not approval.matches_execution_conditions(
                effect,
                workspace_ref=result.repository,
                policy_version=current.policy_version,
                config_version=config_version,
            )
        ):
            break
        ApprovalService(store).decide_current(
            approval.id,
            approved=True,
            source="benchmark:sandboxed_benchmark_v1",
            reason="Explicit unattended benchmark authorization; exact isolated run_command only",
        )
        approved_calls.add(effect.provider_call_id)
        trace.emit(
            Event(
                type="benchmark.approval.authorized",
                task_id=result.id,
                data={
                    "approval_id": approval.id,
                    "effect_id": effect.id,
                    "arguments_fingerprint": effect.arguments_fingerprint,
                    "mode": benchmark_approval,
                    "scope": "once",
                    "state_binding": (
                        "unattended_container"
                        if gateway.context.command_approval_sandbox is gateway.context.sandbox
                        else "workspace_snapshot"
                    ),
                },
            )
        )
        result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    return result


EVALUABLE_FAILURES = {"no_progress", "budget_exceeded"}
OFFICIAL_OUTCOMES = {"resolved", "unresolved", "empty_patch", "patch_apply_failed"}


def evaluable_task(task: Task) -> bool:
    """A stopped agent can still produce a scoreable patch; infrastructure pauses cannot."""
    return task.runtime_condition.value == "ended" and (
        task.status.value == "completed"
        or (
            task.status.value == "failed"
            and task.report is not None
            and task.report.termination_kind in EVALUABLE_FAILURES
        )
    )


def evaluated_cell(item: dict) -> bool:
    # Existing completed-task records predate the explicit evaluation marker.
    return item.get("task_status") == "completed" or (
        item.get("task_status") == "failed"
        and item.get("runtime_condition") == "ended"
        and (item.get("metrics") or {}).get("termination_kind") in EVALUABLE_FAILURES
        and item.get("evaluation_complete") is True
        and item.get("terminal_grading_policy") == "failed_task_v1"
        and item.get("outcome") in OFFICIAL_OUTCOMES
    )


def task_stop_reason(task: Task, *, usage_known: bool, recovered: bool) -> str | None:
    """Preserve the operational cause; missing final usage is secondary to an approval wait."""
    if task.runtime_condition.value == "waiting_for_approval":
        return "approval_required"
    if not evaluable_task(task):
        return "task_not_completed"
    if not usage_known and not recovered:
        return "incomplete_usage_or_cost"
    return None


def grade_saved_failure(
    root: Path,
    run_dir: Path,
    instance,
    row: dict,
    task_id: str,
    execution,
    budget,
    binding,
    harness_python: Path,
    grading_proxy: str | None,
) -> int:
    """Grade the sealed final patch only. Never enter Runtime, tools, or ProviderFactory."""
    marker = json.loads((run_dir / "terminal-grade.json").read_text(encoding="utf-8"))
    original = root / "interruptions" / (run_dir.name + "-before-terminal-grade")
    if marker.get("original_cell") != str(original) or marker.get("task_id") != task_id:
        raise ValueError("terminal grading requires the preserved failed cell")
    manifest_file = original / "cell-manifest.json"
    if sha256_file(manifest_file) != marker.get("original_manifest_sha256"):
        raise ValueError("terminal grading manifest identity changed")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    for name, digest in manifest.items():
        if not (original / name).resolve().is_relative_to(original.resolve()):
            raise ValueError("terminal grading manifest path escapes its cell")
        if sha256_file(original / name) != digest or sha256_file(run_dir / name) != digest:
            raise ValueError("terminal grading evidence changed")
    config = json.loads((run_dir / "configuration.json").read_text(encoding="utf-8"))
    if (
        config.get("instances") != [instance.instance_id]
        or config.get("execution") != execution.model_dump(mode="json")
        or config.get("budget") != budget.model_dump(mode="json")
        or config.get("provider_binding") != binding.model_dump(mode="json")
    ):
        raise ValueError("terminal grading configuration differs from the original task")
    saved = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
    if saved.get("complete") or len(saved["results"]) != 1:
        raise ValueError("terminal grading requires one unevaluated failed task")
    item = saved["results"][0]
    task = Task.model_validate_json(
        (run_dir / f"{instance.instance_id}.task.json").read_text(encoding="utf-8")
    )
    if (
        task.id != task_id
        or item.get("task_id") != task_id
        or task.repository != str(run_dir / "workspaces" / instance.instance_id)
        or item.get("instance_id") != instance.instance_id
        or task.status.value != "failed"
        or not evaluable_task(task)
        or item.get("task_status") != "failed"
        or item.get("runtime_condition") != "ended"
        or item.get("metrics") != task.report.model_dump(mode="json")
        or item.get("outcome") != "not_evaluated"
    ):
        raise ValueError("terminal grading task is not an eligible saved failure")
    predictions = [
        json.loads(line)
        for line in (run_dir / "predictions.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(predictions) != 1 or predictions[0]["instance_id"] != instance.instance_id:
        raise ValueError("terminal grading prediction identity mismatch")
    prediction = predictions[0]
    if hashlib.sha256(prediction["model_patch"].encode()).hexdigest() != item["patch_sha256"]:
        raise ValueError("terminal grading patch differs from the original export")
    started = time.monotonic()
    try:
        item["outcome"] = grade(
            root, run_dir, instance, row, prediction, harness_python, grading_proxy
        )
    except Exception as exc:
        item["outcome"] = "evaluation_error"
        item["grading_error"] = f"{type(exc).__name__}: {exc}"[:4000]
    item["evaluation_complete"] = item["outcome"] in OFFICIAL_OUTCOMES
    item["terminal_grading_policy"] = "failed_task_v1"
    item["terminal_failure_reason"] = task.report.termination_kind.value
    item["posthoc_grading_seconds"] = time.monotonic() - started
    # Preserve original execution time and unknown usage. No new model work occurred.
    recovered = recovered_usage_can_continue(
        task, binding, run_dir / "workspaces" / instance.instance_id / ".patchloop/trace.jsonl"
    )
    item["continued_after_recovered_request"] = recovered
    reason = task_stop_reason(
        task, usage_known=item.get("usage_complete") is True, recovered=recovered
    )
    if not item["evaluation_complete"]:
        reason = "evaluation_error"
    item.pop("stop_reason", None)
    if reason:
        item["stop_reason"] = reason
    saved.update(
        complete=reason is None,
        resolved=int(item["outcome"] == "resolved"),
        resolved_fraction=float(item["outcome"] == "resolved"),
    )
    write_json(
        run_dir / "terminal-grading-result.json",
        {
            "task_id": task_id,
            "source_sha256": source_digest(),
            "model_calls": 0,
            "task_status_preserved": "failed",
            "original_manifest_sha256": marker["original_manifest_sha256"],
            "patch_sha256": item["patch_sha256"],
            "outcome": item["outcome"],
        },
    )
    write_json(run_dir / "results.json", saved)
    print(
        json.dumps(
            {"instance_id": instance.instance_id, "outcome": item["outcome"], "model_calls": 0}
        )
    )
    return 0 if saved["complete"] else 1


def load_approval_resume(
    run_dir: Path,
    instance_id: str,
    execution,
    budget,
    binding,
    *,
    provider_request_id: str | None = None,
) -> tuple:
    """Resume the original task/store/workspace, never recreate an interrupted attempt."""
    config = json.loads((run_dir / "configuration.json").read_text(encoding="utf-8"))
    previous = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
    items = previous.get("results", [])
    if (
        previous.get("complete")
        or len(items) != 1
        or items[0].get("instance_id") != instance_id
        or items[0].get("runtime_condition")
        != ("paused" if provider_request_id else "waiting_for_approval")
        or config.get("instances") != [instance_id]
        or config.get("execution") != execution.model_dump(mode="json")
        or config.get("budget") != budget.model_dump(mode="json")
        or config.get("provider_binding") != binding.model_dump(mode="json")
    ):
        raise ValueError(
            "approval resume requires the original paused task and frozen configuration"
        )
    workspace = run_dir / "workspaces" / instance_id
    store = SQLiteStore(workspace / ".patchloop/patchloop.db")
    task = store.get_task(items[0]["task_id"])
    if task.runtime_condition.value != (
        "paused" if provider_request_id else "waiting_for_approval"
    ) or task.repository != str(workspace):
        raise ValueError("approval resume store no longer matches the paused task")
    checkpoint = store.get_checkpoint(task.id)
    if provider_request_id and checkpoint.pending_provider_request_id != provider_request_id:
        raise ValueError("provider resume request differs from paused checkpoint")
    return task, items[0]


def grade(
    root: Path,
    run_dir: Path,
    instance,
    row: dict,
    prediction: dict,
    harness_python: Path,
    grading_proxy: str | None = None,
) -> str:
    pinned = json.loads((root / "images.lock.json").read_text())[instance.instance_id]
    # The official v4 harness resolves a tag; restore it to our pinned digest before grading.
    command(["docker", "tag", pinned["digest"], instance.image])
    evaluation = run_dir / "grading" / instance.instance_id
    evaluation.mkdir(parents=True, exist_ok=False)
    dataset_file = evaluation / "dataset.json"
    prediction_file = evaluation / "prediction.jsonl"
    write_json(dataset_file, [row])
    prediction_file.write_text(json.dumps(prediction) + "\n", encoding="utf-8")
    # A unique evaluation directory AND run ID prevent stale harness result reuse.
    run_id = "pl-" + uuid4().hex
    write_json(
        evaluation / "patch-evidence.json",
        {
            "run_id": run_id,
            "instance_id": instance.instance_id,
            "base_commit": instance.base_commit,
            "patch_sha256": hashlib.sha256(prediction["model_patch"].encode()).hexdigest(),
        },
    )
    environment = dict(os.environ)
    if grading_proxy:
        parsed = urlsplit(grading_proxy)
        if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("grading proxy must be an HTTP URL without credentials")
        config = evaluation / "docker-client"
        write_json(
            config / "config.json",
            {
                "proxies": {
                    "default": {
                        "httpProxy": grading_proxy,
                        "httpsProxy": grading_proxy,
                        "noProxy": "localhost,127.0.0.1,::1",
                    }
                }
            },
        )
        environment["DOCKER_CONFIG"] = str(config)
    with (evaluation / "harness.log").open("w", encoding="utf-8") as output:
        completed = subprocess.run(
            [
                str(harness_python),
                "-m",
                "swebench.harness.run_evaluation",
                "--dataset_name",
                str(dataset_file),
                "--predictions_path",
                str(prediction_file),
                "--instance_ids",
                instance.instance_id,
                "--run_id",
                run_id,
                "--max_workers",
                "1",
                "--timeout",
                "1200",
                "--cache_level",
                "instance",
                "--clean",
                "False",
                "--report_dir",
                str(evaluation),
            ],
            cwd=evaluation,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=1500,
            env=environment,
        )
    report_files = list((evaluation / "logs/run_evaluation" / run_id).rglob("report.json"))
    if completed.returncode or len(report_files) != 1:
        return "empty_patch" if not prediction["model_patch"].strip() else "evaluation_error"
    return official_outcome(
        json.loads(report_files[0].read_text()), instance.instance_id, prediction["model_patch"]
    )


def release_image(root: Path, instance) -> None:
    """Remove only the exact image pinned by this suite, never a global prune."""
    locks = json.loads((root / "images.lock.json").read_text())
    pinned = locks[instance.instance_id]
    if pinned.get("agent_tag"):
        agent_id = command(
            ["docker", "image", "inspect", "--format", "{{.Id}}", pinned["agent_tag"]]
        )
        if agent_id != pinned["agent_id"]:
            raise ValueError("agent tooling image changed during cleanup")
        command(["docker", "image", "rm", pinned["agent_tag"]], timeout=120)
    if (
        command(["docker", "image", "inspect", "--format", "{{.Id}}", instance.image])
        != pinned["id"]
    ):
        raise ValueError("refusing to remove an image tag that no longer belongs to this suite")
    for reference in (instance.image, pinned["digest"]):
        inspected = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", reference],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if inspected.returncode == 0:
            if inspected.stdout.strip() != pinned["id"]:
                raise ValueError("image reference changed during cleanup")
            command(["docker", "image", "rm", reference], timeout=120)


def record_public_environment(path: Path, instance_id: str, image_id: str, report: dict) -> None:
    configuration = json.loads(path.read_text(encoding="utf-8"))
    environments = configuration.setdefault("public_environments", {})
    identity = {"agent_image_id": image_id, "sources": report["sources"]}
    if instance_id in environments and environments[instance_id] != identity:
        raise ValueError("public environment identity changed within run")
    environments[instance_id] = identity
    write_json(path, configuration)


def recovered_usage_can_continue(task, binding, trace: Path) -> bool:
    """Permit explicitly authorized recovered requests, without claiming exact usage."""
    report = task.report
    if (
        task.budget.max_cost_usd is not None
        or not evaluable_task(task)
        or report is None
        or not report.unknown_usage_attempts
        or report.reserved_cost_usd
    ):
        return False
    events = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    completed = {
        e["data"]["request_id"] for e in events if e["type"] == "provider.request.completed"
    }
    authorized = {
        e["data"]["request_id"] for e in events if e["type"] == "provider.request.retry_authorized"
    }
    if report.unknown_model_usage_calls:
        steps = {
            e["data"]["step"]
            for e in events
            if e["type"] == "provider.request.started"
            and e["data"]["request_id"] in authorized & completed
        }
        unknown_steps = {e["data"]["step"] for e in events if e["type"] == "model.usage_unknown"}
        if len(unknown_steps) != report.unknown_model_usage_calls or not unknown_steps <= steps:
            return False
    unknown = {
        e["data"]["attempt_id"]: e["data"]["request_id"]
        for e in events
        if e["type"] == "provider.attempt.finished" and e["data"].get("usage_unknown")
    }
    return len(unknown) == report.unknown_usage_attempts and all(
        request_id in completed
        and (binding.transport.retry_ambiguous_transport_errors or request_id in authorized)
        for request_id in unknown.values()
    )


def component_observations(trace: Path, report=None) -> dict:
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line]
    checkpoints = [e["data"] for e in events if e["type"] == "cache.epoch.rolled_over"]
    navigation = [
        e["data"]
        for e in events
        if e["type"] == "tool.completed"
        and e["data"].get("call", {}).get("name") == "navigate_python"
    ]
    return {
        "compression_triggered": any(e["type"] == "cache.compression.requested" for e in events)
        or bool(checkpoints)
        or any(e["type"] == "cache.compression.failed" for e in events),
        "checkpoints_published": len(checkpoints),
        "compression_failures": sum(e["type"] == "cache.compression.failed" for e in events),
        "summary_local_units": [c["summary_estimated_tokens"] for c in checkpoints],
        "soft_tiers": [c["soft_tier"] for c in checkpoints if "soft_tier" in c],
        "navigation_calls": len(navigation),
        "navigation_successes": sum(bool(n.get("result", {}).get("success")) for n in navigation),
        "navigation_results": navigation,
        "context_diagnostics": report.context_diagnostics or None if report is not None else None,
        "context_diagnostics_status": "known"
        if report is not None and report.context_diagnostics
        else "unknown",
        "context_events": [
            {"event_index": index, **event}
            for index, event in enumerate(events, 1)
            if event["type"].startswith("context.")
        ],
    }


def workflow_archive(execution: TaskExecutionConfig) -> dict:
    prompt = (
        layered_system_prompt(
            execution.todo_policy,
            execution.task_notes_policy,
            execution.repair_scope_policy,
            execution.tool_recovery_policy,
        )
        if execution.append_only_optimization == "layered_v1"
        else system_prompt(execution.tool_recovery_policy)
    )
    return {
        "repair_scope_policy": execution.repair_scope_policy,
        **(
            {"tool_recovery_policy": execution.tool_recovery_policy}
            if not execution.legacy_limits_enforced
            else {}
        ),
        "workflow_prompt": prompt,
        "workflow_prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
    }


def validate_run_lock(lock: SuiteLock, master: SuiteLock, selected_ids: set[str]) -> None:
    """Only fill missing image pins for explicitly selected instances."""
    expected = master.model_dump(mode="json")
    actual = lock.model_dump(mode="json")
    for original, running in zip(expected["instances"], actual["instances"], strict=True):
        if original["instance_id"] in selected_ids:
            for field in ("image_digest", "registry_size_bytes"):
                if original[field] is None:
                    original[field] = running[field]
    if actual != expected:
        raise ValueError("run suite lock changed identity or an unselected image")


def validate_readiness(
    report: dict,
    lock: SuiteLock,
    instances: list,
    *,
    source: str,
    public_checks,
    grading_proxy,
    image_registry,
    excluded_repos=(),
) -> None:
    if not report.get("passed") or report.get("source_sha256") != source:
        raise ValueError("matching environment controls must pass before paid model calls")
    for key, value in (
        ("public_checks", public_checks),
        ("grading_proxy", grading_proxy),
        ("image_registry", image_registry),
    ):
        if report.get(key) != value:
            raise ValueError(f"{key} must match the validated environment controls")
    if report.get("excluded_repos", []) != list(excluded_repos):
        raise ValueError("excluded repositories must match the validated environment controls")
    if any(i.repo in excluded_repos for i in instances):
        raise ValueError("requested instances include an excluded repository")
    controls = report.get("controls", [])
    ids = [c.get("instance_id") for c in controls]
    selected = report.get("kind") == "patchloop.swebench.selected-controls.v1"
    if selected:
        if len(ids) != 1 or ids != [i.instance_id for i in instances]:
            raise ValueError("selected controls must cover exactly the requested instance")
        if report.get("harness_revision") != lock.harness_revision:
            raise ValueError("selected controls harness identity mismatch")
    else:
        expected = {i.instance_id for i in lock.selected("smoke") if i.repo not in excluded_repos}
        if not expected or set(ids) != expected or len(ids) != len(expected):
            raise ValueError("smoke controls require all non-excluded smoke instances")
    by_id = {i.instance_id: i for i in lock.instances}
    for control in controls:
        instance = by_id.get(control.get("instance_id"))
        if (
            instance is None
            or control.get("gold") != "resolved"
            or control.get("noop") != "unresolved"
        ):
            raise ValueError("controls require matching gold/noop evidence")
        if control.get("image_digest", "").split("@")[-1] != instance.image_digest:
            raise ValueError("control image identity mismatch")
        if selected and control.get("instance") != instance.model_dump(mode="json"):
            raise ValueError("selected control instance identity mismatch")
    if any(i.split == "holdout" for i in instances) and not selected:
        raise ValueError("holdout requires per-instance selected controls")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "preflight", "environment-check", "run"])
    parser.add_argument("--work-root", type=Path, default=Path("/data/PatchLoop/swebench"))
    parser.add_argument("--stage", choices=["smoke", "diagnostic", "holdout"], default="smoke")
    parser.add_argument("--allow-holdout", action="store_true")
    parser.add_argument("--suite-lock", type=Path, default=LOCK_PATH)
    parser.add_argument("--repair-scope-policy", choices=["off", "scope_check_v1"], default="off")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--provider-config", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--public-checks", type=Path)
    parser.add_argument("--grading-proxy", help="HTTP proxy for official grader containers only")
    parser.add_argument(
        "--image-registry", help="Optional pull-through mirror; digest stays pinned"
    )
    parser.add_argument("--execute-real", action="store_true")
    parser.add_argument(
        "--benchmark-approval", choices=["manual", "sandboxed_benchmark_v1"], default="manual"
    )
    parser.add_argument("--resume-approval", action="store_true")
    parser.add_argument("--resume-provider-request", help="Explicitly retry this paused request ID")
    parser.add_argument(
        "--grade-failed-task", help="Grade this saved failed task without rerunning it"
    )
    parser.add_argument("--task-cost-usd", type=float)
    parser.add_argument("--batch-cost-usd", type=float)
    parser.add_argument("--no-cost-limit", action="store_true")
    parser.add_argument("--harness-summary-mid-units", type=int)
    parser.add_argument("--context-budget-policy", choices=["legacy_v1", "harness_window_v2"])
    parser.add_argument("--harness-summary-profile", choices=["wide_64k"])
    parser.add_argument("--harness-compaction-max-output-tokens", type=int)
    parser.add_argument(
        "--command-execution-policy",
        choices=["restricted_v1", "sandboxed_argv_v1"],
        default="restricted_v1",
    )
    parser.add_argument(
        "--compression-policy",
        choices=["legacy_v1", "harness_v1"],
        default="legacy_v1",
        help="Use harness_v1 with layered_v1 to retain execution state, TODO and task notes",
    )
    parser.add_argument("--python-navigation", choices=["disabled", "jedi_v1"], default="disabled")
    parser.add_argument("--instance-id", help="One member of the selected fixed split")
    parser.add_argument(
        "--exclude-repo",
        action="append",
        default=[],
        help="Exclude a repository from both the run and its smoke controls; repeatable",
    )
    parser.add_argument("--run-label", help="Unique output directory name; never overwrite")
    parser.add_argument(
        "--keep-images", action="store_true", help="Reuse pinned images across arms"
    )
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--max-seconds", type=int, default=1200)
    parser.add_argument("--input-tokens")
    parser.add_argument("--output-tokens")
    parser.add_argument("--context-tokens", type=int)
    parser.add_argument(
        "--append-only-optimization",
        choices=["baseline_v1", "balanced_v1", "layered_v1", "harness_v1"],
        default="balanced_v1",
    )
    parser.add_argument("--context-features", help="JSON object of layered display switches")
    parser.add_argument(
        "--tool-contract-version", choices=["legacy_v1", "recovery_v1"], default="legacy_v1"
    )
    parser.add_argument(
        "--harness-python", type=Path, default=Path("/data/PatchLoop/harness-venv/bin/python")
    )
    parser.add_argument(
        "--output-recovery-policy", choices=["legacy_v1", "history_hint_v1"], default="legacy_v1"
    )
    parser.add_argument("--edit-recovery-policy", choices=["off", "last_edit_v1"], default="off")
    parser.add_argument(
        "--repair-feedback-policy", choices=["off", "repeat_check_v1"], default="off"
    )
    parser.add_argument(
        "--post-edit-diagnostics", choices=["off", "python_compile_v1"], default="off"
    )
    parser.add_argument(
        "--command-output-presentation",
        choices=["legacy_tail_v1", "head_tail_v1"],
        default="legacy_tail_v1",
    )
    parser.add_argument(
        "--environment-observation", choices=["legacy_v1", "workspace_v1"], default="legacy_v1"
    )
    parser.add_argument(
        "--command-workdir-policy",
        choices=["repository_root_v1", "repository_relative_v1"],
        default="repository_root_v1",
    )
    parser.add_argument(
        "--tool-scheduling-policy", choices=["serial_v1", "read_parallel_v1"], default="serial_v1"
    )
    parser.add_argument(
        "--tool-recovery-policy",
        choices=["legacy_limits_v1", "feedback_v1"],
        default="legacy_limits_v1",
    )
    args = parser.parse_args(argv)
    selected_features = (
        None
        if args.context_features is None
        else ContextFeaturesV1.model_validate_json(args.context_features)
    )
    from patchloop.domain import parse_token_limit
    from patchloop.execution.reporting import capacity_configuration
    from patchloop.prompt_cache.epoch import WIDE_HARNESS_TIERS

    execution = TaskExecutionConfig.for_new_task(
        allowed_permissions=["read", "write", "execute"],
        append_only_optimization=args.append_only_optimization,
        context_features=selected_features,
        tool_contract_version=args.tool_contract_version,
        tool_recovery_policy=args.tool_recovery_policy,
        output_recovery_policy=args.output_recovery_policy,
        edit_recovery_policy=args.edit_recovery_policy,
        repair_feedback_policy=args.repair_feedback_policy,
        post_edit_diagnostics=args.post_edit_diagnostics,
        command_output_presentation=args.command_output_presentation,
        environment_observation=args.environment_observation,
        command_workdir_policy=args.command_workdir_policy,
        tool_scheduling_policy=args.tool_scheduling_policy,
        harness_summary_mid_units=args.harness_summary_mid_units,
        python_navigation=args.python_navigation,
        compression_policy=args.compression_policy,
        **(
            {"context_budget_policy": args.context_budget_policy}
            if args.context_budget_policy
            else {}
        ),
        harness_summary_tiers_units=dict(WIDE_HARNESS_TIERS)
        if args.harness_summary_profile
        else None,
        harness_compaction_max_output_tokens=args.harness_compaction_max_output_tokens,
        command_execution_policy=args.command_execution_policy,
        repair_scope_policy=args.repair_scope_policy,
    )
    if args.no_cost_limit and (args.task_cost_usd is not None or args.batch_cost_usd is not None):
        raise ValueError("--no-cost-limit cannot be combined with dollar caps")
    if (
        sum(
            bool(x)
            for x in (args.resume_approval, args.resume_provider_request, args.grade_failed_task)
        )
        > 1
    ):
        raise ValueError("select one resume mode")
    resuming = bool(args.resume_approval or args.resume_provider_request)
    if (resuming or args.grade_failed_task) and (
        args.action != "run"
        or not args.execute_real
        or not args.instance_id
        or not args.run_label
        or args.benchmark_approval != "sandboxed_benchmark_v1"
        or not args.no_cost_limit
    ):
        raise ValueError("approval resume requires an explicit uncapped sandboxed benchmark cell")
    if args.run_label and (
        not all(c.isalnum() or c in "-_" for c in args.run_label) or len(args.run_label) > 160
    ):
        raise ValueError("run label must be a simple directory name")
    lock = SuiteLock.model_validate_json(args.suite_lock.read_text(encoding="utf-8"))
    if args.stage == "holdout" and (not args.allow_holdout or not args.instance_id):
        raise ValueError("holdout requires --allow-holdout and exactly one --instance-id")
    instances = lock.selected(args.stage, allow_holdout=args.allow_holdout)
    excluded_repos = sorted(set(args.exclude_repo))
    if set(excluded_repos) - {i.repo for i in lock.instances}:
        raise ValueError("excluded repository is not in the fixed suite")
    skipped_ids = [i.instance_id for i in instances if i.repo in excluded_repos]
    instances = [i for i in instances if i.repo not in excluded_repos]
    if not instances:
        raise ValueError("repository exclusions leave no selected instances")
    scope_archive = (
        {"excluded_repos": excluded_repos, "skipped_instances": skipped_ids}
        if excluded_repos
        else {}
    )
    if args.instance_id:
        instances = [i for i in instances if i.instance_id == args.instance_id]
        if not instances:
            raise ValueError("instance is not in the selected split")
        if args.action == "environment-check" and args.stage != "holdout":
            raise ValueError("environment controls require all three smoke instances")
    master = SuiteLock.model_validate_json(LOCK_PATH.read_text(encoding="utf-8"))
    # A confirmation run lock can pin the complete frozen confirmation subset.
    allowed_pins = {i.instance_id for i in instances}
    if args.stage == "holdout":
        protocol = json.loads((LOCK_PATH.parent / "repair-scope-v1.protocol.json").read_text())
        allowed_pins |= set(protocol["stages"]["confirmation"])
    validate_run_lock(lock, master, allowed_pins)
    lock_hashes = {
        "master_suite_sha256": sha256_file(LOCK_PATH),
        "run_suite_sha256": sha256_file(args.suite_lock),
    }
    if args.image_registry and not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", args.image_registry):
        raise ValueError("image registry must be a hostname with optional port")
    budget = TaskBudget.for_new_task(
        context_budget_policy=execution.context_budget_policy,
        max_steps=args.max_steps,
        max_seconds=args.max_seconds,
        max_cost_usd=args.task_cost_usd,
        **(
            {"max_input_tokens": parse_token_limit(args.input_tokens)}
            if args.input_tokens is not None
            else {}
        ),
        **(
            {"max_output_tokens": parse_token_limit(args.output_tokens)}
            if args.output_tokens is not None
            else (
                {"max_output_tokens": 50_000}
                if execution.context_budget_policy != "harness_window_v2"
                else {}
            )
        ),
        **(
            {"max_context_tokens": args.context_tokens}
            if args.context_tokens is not None
            else (
                {"max_context_tokens": 24_000}
                if execution.context_budget_policy != "harness_window_v2"
                else {}
            )
        ),
    )
    public_config = (
        PublicChecks.model_validate_json(args.public_checks.read_text(encoding="utf-8"))
        if args.public_checks
        else None
    )
    if public_config is not None:
        public_config.bind(lock.instances)
    public_archive = public_config.archive() if public_config else None
    if args.action == "plan" or (args.action == "run" and not args.execute_real):
        print(
            json.dumps(
                {
                    "status": "dry_run",
                    "stage": args.stage,
                    "provider": args.provider,
                    "model": args.model,
                    "provider_binding_status": "not_resolved_offline",
                    "instances": [i.instance_id for i in instances],
                    **scope_archive,
                    "layout": "append_only",
                    "optimization": args.append_only_optimization,
                    "context_features": args.context_features,
                    "tool_contract_version": args.tool_contract_version,
                    "execution": execution.model_dump(mode="json"),
                    **workflow_archive(execution),
                    **lock_hashes,
                    "images": {
                        i.instance_id: {
                            "image_status": "pinned" if i.image_digest else "needs_pin",
                            "reference": image_reference(i, args.image_registry)
                            if i.image_digest
                            else None,
                        }
                        for i in instances
                    },
                    "budget": budget.model_dump(mode="json"),
                    "cost_limit_enabled": not args.no_cost_limit,
                    "image_registry": args.image_registry,
                    "source_sha256": source_digest(),
                    "model_calls": 0,
                    "public_checks": public_archive or "not_configured",
                    "benchmark_approval": args.benchmark_approval,
                },
                indent=2,
            )
        )
        return 0
    for instance in instances:
        image_reference(instance, args.image_registry)
    root = args.work_root.resolve()
    if root == ROOT or ROOT in root.parents or root in ROOT.parents:
        raise ValueError("benchmark work root must be separate from the PatchLoop checkout")
    root.mkdir(parents=True, exist_ok=True)
    host = check_host(root, initial=True)
    write_json(root / "preflight.json", host)
    if not host["passed"]:
        print(json.dumps(host, indent=2))
        return 2
    # venv/bin/python is normally a symlink; resolving it would escape the venv.
    harness_python = args.harness_python.absolute()
    harness_repo = harness_python.parents[2] / "SWE-bench"
    if command(["git", "rev-parse", "HEAD"], cwd=harness_repo) != HARNESS_REVISION:
        raise ValueError("harness revision mismatch")
    loaded = command([str(harness_python), "-c", "import swebench; print(swebench.__file__)"])
    if not Path(loaded).resolve().is_relative_to(harness_repo.resolve()):
        raise ValueError("harness Python imports a different checkout")
    rows = load_rows(root, lock)
    for instance in instances:
        public_problem(instance, rows[instance.instance_id])
    if args.action == "preflight":
        print(json.dumps({"status": "host_preflight_passed", "model_calls": 0}))
        return 0
    if args.action == "environment-check":
        if args.stage not in {"smoke", "holdout"}:
            raise ValueError("environment controls run on the three smoke instances only")
        controls_dir = root / "controls" / uuid4().hex
        controls = []
        for instance in instances:
            print(json.dumps({"phase": "prepare", "instance_id": instance.instance_id}), flush=True)
            workspace = controls_dir / "workspaces" / instance.instance_id
            digest, image_id = prepare_workspace(root, instance, workspace, args.image_registry)
            public = run_public_checks(
                public_config.entry_for(instance.instance_id) if public_config else None,
                workspace,
                sandbox_for(image_id),
            )
            write_json(controls_dir / f"{instance.instance_id}.public-checks.json", public)
            write_json(
                controls_dir / "configuration.json",
                {
                    "public_checks": public_archive,
                    "images": json.loads((root / "images.lock.json").read_text()),
                },
            )
            if public["blocked"]:
                raise RuntimeError("public preflight blocked: " + json.dumps(public))
            row = rows[instance.instance_id]
            statuses = {}
            # Gold remains inside the official grader; neither control changes Agent workspace.
            noop = (
                "diff --git a/PATCHLOOP_ENV_CONTROL.txt b/PATCHLOOP_ENV_CONTROL.txt\n"
                "new file mode 100644\n--- /dev/null\n+++ b/PATCHLOOP_ENV_CONTROL.txt\n"
                "@@ -0,0 +1 @@\n+Environment control only.\n"
            )
            for label, patch in (("gold", row["patch"]), ("noop", noop)):
                prediction = {
                    "instance_id": instance.instance_id,
                    "model_name_or_path": "patchloop",
                    "model_patch": patch,
                }
                statuses[label] = grade(
                    root,
                    controls_dir / label,
                    instance,
                    row,
                    prediction,
                    harness_python,
                    args.grading_proxy,
                )
                print(
                    json.dumps({"instance_id": instance.instance_id, label: statuses[label]}),
                    flush=True,
                )
            controls.append(
                {
                    "instance_id": instance.instance_id,
                    "instance": instance.model_dump(mode="json"),
                    "image_digest": digest,
                    "agent_image_id": image_id,
                    "public_checks": public,
                    **statuses,
                }
            )
            if not args.keep_images:
                release_image(root, instance)
            write_json(controls_dir / "results.json", controls)
        report = {
            "kind": "patchloop.swebench.selected-controls.v1"
            if args.stage == "holdout"
            else "patchloop.swebench.smoke-controls.v1",
            "harness_revision": lock.harness_revision,
            **scope_archive,
            **lock_hashes,
            "source_sha256": source_digest(),
            "controls_dir": str(controls_dir),
            "public_checks": public_archive,
            "controls": controls,
            "model_calls": 0,
            "grading_proxy": args.grading_proxy,
            "image_registry": args.image_registry,
            "passed": all(c["gold"] == "resolved" and c["noop"] == "unresolved" for c in controls),
        }
        write_json(controls_dir / "readiness.json", report)
        readiness_path = (
            root / "selected-readiness" / f"{instances[0].instance_id}.json"
            if args.stage == "holdout"
            else root / "environment-readiness.json"
        )
        write_json(readiness_path, report)
        print(json.dumps(report, indent=2))
        return 0 if report["passed"] else 2
    readiness_path = (
        root / "selected-readiness" / f"{instances[0].instance_id}.json"
        if args.stage == "holdout"
        else root / "environment-readiness.json"
    )
    readiness = json.loads(readiness_path.read_text())
    validate_readiness(
        readiness,
        lock,
        instances,
        source=source_digest(),
        public_checks=public_archive,
        grading_proxy=args.grading_proxy,
        image_registry=args.image_registry,
        excluded_repos=excluded_repos,
    )
    if not args.provider or not args.model:
        raise ValueError("real runs require provider and model")
    ledger = None
    if not args.no_cost_limit:
        if args.task_cost_usd is None or args.batch_cost_usd is None:
            raise ValueError("real runs require dollar caps or explicit --no-cost-limit")
        if not (0 < args.task_cost_usd <= args.batch_cost_usd < float("inf")):
            raise ValueError("evaluation budget must cover at least one task cap")
        ledger = EvaluationBudgetLedger(root / "evaluation-budget.json", args.batch_cost_usd)
    binding = ProfileResolver().resolve(
        args.provider, args.model, args.provider_config, args.env_file
    )
    if not args.no_cost_limit and (
        binding.pricing is None or binding.pricing.input_per_million <= 0
    ):
        raise ValueError("a nonzero, reviewed Provider pricing configuration is required")
    run_dir = root / "runs" / (args.run_label or args.stage + "-" + uuid4().hex)
    if args.grade_failed_task:
        return grade_saved_failure(
            root,
            run_dir,
            instances[0],
            rows[instances[0].instance_id],
            args.grade_failed_task,
            execution,
            budget,
            binding,
            harness_python,
            args.grading_proxy,
        )
    resume_task = None
    previous_result = None
    if resuming:
        evidence_name = (
            "provider-resume.json" if args.resume_provider_request else "approval-resume.json"
        )
        evidence = json.loads((run_dir / evidence_name).read_text(encoding="utf-8"))
        if (
            args.resume_provider_request
            and evidence.get("provider_request_id") != args.resume_provider_request
        ):
            raise ValueError("provider resume request differs from preserved interruption")
        original = root / "interruptions" / run_dir.name
        if evidence.get("original_cell") != str(original) or sha256_file(
            original / "cell-manifest.json"
        ) != evidence.get("original_manifest_sha256"):
            raise ValueError("approval resume requires the preserved original cell manifest")
        resume_task, previous_result = load_approval_resume(
            run_dir,
            instances[0].instance_id,
            execution,
            budget,
            binding,
            **(
                {"provider_request_id": args.resume_provider_request}
                if args.resume_provider_request
                else {}
            ),
        )
        if resume_task.id != evidence.get("task_id"):
            raise ValueError("approval resume task differs from preserved interruption")
        shutil.copyfile(
            run_dir / "configuration.json", run_dir / "configuration-before-resume.json"
        )
        if (run_dir / "grading").exists():
            (run_dir / "grading").rename(run_dir / "grading-before-resume")
        prior_evidence = run_dir / f"{instances[0].instance_id}.evidence.json"
        if prior_evidence.exists():
            preserved = prior_evidence.with_suffix(".before-resume.json")
            if preserved.exists():
                raise ValueError("approval resume evidence was already preserved")
            prior_evidence.rename(preserved)
    else:
        run_dir.mkdir(parents=True)
    write_json(
        run_dir / "configuration.json",
        {
            "stage": args.stage,
            "instances": [i.instance_id for i in instances],
            **scope_archive,
            "execution": execution.model_dump(mode="json"),
            **workflow_archive(execution),
            **lock_hashes,
            "capacity": capacity_configuration(
                budget, execution.model_copy(update={"provider": binding})
            ),
            "provider_binding": binding.model_dump(mode="json"),
            "cost_limit_enabled": not args.no_cost_limit,
            "public_checks": public_archive,
            "images": json.loads((root / "images.lock.json").read_text()),
            "source_sha256": source_digest(),
            "suite": lock.model_dump(),
            "provider": binding.model_dump(mode="json"),
            "budget": budget.model_dump(),
            "batch_cost_usd": args.batch_cost_usd,
            "budget_ledger": str(ledger.path) if ledger else None,
            "grading_proxy": args.grading_proxy,
            "image_registry": args.image_registry,
            "policy": "existing coding benchmark permissions",
            "benchmark_approval": args.benchmark_approval,
            "resume_task_id": resume_task.id if resume_task is not None else None,
            "resume_provider_request_id": args.resume_provider_request,
            "sandbox": {"cpus": 4, "memory_mb": 6144, "pids_limit": 512, "network": "none"},
        },
    )
    results = []
    stop = False
    for instance in instances:
        result = {"instance_id": instance.instance_id, "outcome": "not_run"}
        if stop:
            results.append(result)
            continue
        started = time.monotonic()
        workspace = run_dir / "workspaces" / instance.instance_id
        try:
            if not check_host(root, initial=False)["passed"]:
                raise RuntimeError("host resources below minimum before next task")
            if resume_task is not None:
                digest, image_id = (
                    previous_result["image_digest"],
                    previous_result["agent_image_id"],
                )
                ensure_pinned_image(digest)
                if (
                    command(["docker", "image", "inspect", "--format", "{{.Id}}", image_id])
                    != image_id
                ):
                    raise ValueError("approval resume image identity changed")
            else:
                digest, image_id = prepare_workspace(root, instance, workspace, args.image_registry)
            result["image_digest"] = digest
            # No credential is resolved until the exact image passes the managed sandbox probe.
            result["agent_image_id"] = image_id
            public = (
                previous_result["public_checks"]
                if resume_task is not None
                else run_public_checks(
                    public_config.entry_for(instance.instance_id) if public_config else None,
                    workspace,
                    sandbox_for(image_id),
                )
            )
            result["public_checks"] = public
            write_json(run_dir / f"{instance.instance_id}.public-checks.json", public)
            record_public_environment(
                run_dir / "configuration.json", instance.instance_id, image_id, public
            )
            if public["blocked"]:
                raise RuntimeError("public preflight blocked: " + json.dumps(public))
            if args.stage == "holdout":
                control = readiness["controls"][0]
                if (
                    control["agent_image_id"] != image_id
                    or control["public_checks"]["sources"] != public["sources"]
                ):
                    raise ValueError("selected control environment fingerprint changed")
            reservation = run_dir.name + ":" + instance.instance_id
            if ledger is not None:
                ledger.reserve(reservation, args.task_cost_usd)
            task = run_agent(
                instance,
                rows[instance.instance_id],
                workspace,
                image_id,
                binding,
                budget,
                args.env_file,
                args.append_only_optimization,
                selected_features,
                args.tool_contract_version,
                args.harness_summary_mid_units,
                args.python_navigation,
                compression_policy=args.compression_policy,
                context_budget_policy=execution.context_budget_policy,
                harness_summary_tiers_units=execution.harness_summary_tiers_units,
                harness_compaction_max_output_tokens=execution.harness_compaction_max_output_tokens,
                command_execution_policy=execution.command_execution_policy,
                output_recovery_policy=execution.output_recovery_policy,
                edit_recovery_policy=execution.edit_recovery_policy,
                repair_feedback_policy=execution.repair_feedback_policy,
                post_edit_diagnostics=execution.post_edit_diagnostics,
                command_output_presentation=execution.command_output_presentation,
                environment_observation=execution.environment_observation,
                command_workdir_policy=execution.command_workdir_policy,
                tool_scheduling_policy=execution.tool_scheduling_policy,
                execution_config=execution,
                benchmark_approval=args.benchmark_approval,
                resume_task=resume_task,
                retry_provider_request_id=args.resume_provider_request,
            )
            result["task_id"] = task.id
            result["task_status"] = task.status.value
            result["runtime_condition"] = task.runtime_condition.value
            result["metrics"] = task.report.model_dump(mode="json") if task.report else None
            result["pricing_status"] = (
                "configured"
                if binding.pricing is not None and binding.pricing.input_per_million > 0
                else "unknown"
            )
            result["benchmark_approval"] = args.benchmark_approval
            result["resumed_from_approval"] = bool(args.resume_approval)
            result["resumed_provider_request_id"] = args.resume_provider_request
            result["components"] = component_observations(
                workspace / ".patchloop/trace.jsonl", task.report
            )
            write_json(run_dir / f"{instance.instance_id}.task.json", task.model_dump(mode="json"))
            usage_known = bool(
                task.report is not None
                and (args.no_cost_limit or task.report.cost_status == "estimated")
                and not task.report.unknown_usage_attempts
                and not task.report.unknown_model_usage_calls
                and task.report.reserved_cost_usd == 0
            )
            if ledger is not None:
                ledger.settle(
                    reservation, task.report.cost_usd if task.report else 0, usage_known=usage_known
                )
            write_failure_evidence(
                run_dir / f"{instance.instance_id}.task.json",
                workspace / ".patchloop/trace.jsonl",
                run_dir / f"{instance.instance_id}.evidence.json",
            )
            patch = export_patch(workspace)
            prediction = {
                "instance_id": instance.instance_id,
                "model_name_or_path": "patchloop",
                "model_patch": patch,
            }
            with (run_dir / "predictions.jsonl").open(
                "w" if resuming else "a", encoding="utf-8"
            ) as stream:
                stream.write(json.dumps(prediction) + "\n")
            result["patch_sha256"] = hashlib.sha256(patch.encode()).hexdigest()
            result["patch_evidence"] = {
                "patch_sha256": result["patch_sha256"],
                "task_id": task.id,
                "workspace_ref": str(workspace),
                "base_commit": instance.base_commit,
                "validation_call_ids": [v.call_id for v in task.report.validations]
                if task.report
                else [],
                "semantics": "exported artifact identity; not a tested tree fingerprint",
            }
            result["outcome"] = (
                "not_evaluated"
                if not evaluable_task(task)
                else grade(
                    root,
                    run_dir,
                    instance,
                    rows[instance.instance_id],
                    prediction,
                    harness_python,
                    args.grading_proxy,
                )
            )
            recovered = recovered_usage_can_continue(
                task, binding, workspace / ".patchloop/trace.jsonl"
            )
            result["usage_complete"] = usage_known
            result["usage_status"] = "final_report" if task.report else "task_report_unavailable"
            result["continued_after_recovered_request"] = recovered
            if task.status.value == "failed" and evaluable_task(task):
                result["terminal_grading_policy"] = "failed_task_v1"
                result["terminal_failure_reason"] = task.report.termination_kind.value
                result["evaluation_complete"] = result["outcome"] in OFFICIAL_OUTCOMES
            reason = task_stop_reason(task, usage_known=usage_known, recovered=recovered)
            if reason is not None:
                result["stop_reason"] = reason
                stop = True
            if result["outcome"] == "evaluation_error":
                stop = True
            if not args.keep_images:
                release_image(root, instance)
        except EvaluationBudgetError as exc:
            result["outcome"] = "not_run"
            result["stop_reason"] = "evaluation_budget_guard"
            result["error"] = str(exc)
            stop = True
        except Exception as exc:
            result["outcome"] = "infrastructure_error"
            result["error"] = f"{type(exc).__name__}: {exc}"[:4000]
            stop = True  # Keep evidence; never silently replace or retry a task.
        result["seconds"] = (
            time.monotonic()
            - started
            + (previous_result["seconds"] if previous_result is not None else 0)
        )
        results.append(result)
        write_json(run_dir / "results.json", {"results": results, "expected": len(instances)})
        print(
            json.dumps({"instance_id": instance.instance_id, "outcome": result["outcome"]}),
            flush=True,
        )
    write_json(
        run_dir / "results.json",
        {
            "results": results,
            "expected": len(instances),
            "resolved": sum(r["outcome"] == "resolved" for r in results),
            "resolved_fraction": sum(r["outcome"] == "resolved" for r in results) / len(instances),
            "complete": not stop,
            "stage": args.stage,
        },
    )
    print(str(run_dir))
    return 1 if stop else 0


if __name__ == "__main__":
    raise SystemExit(main())
