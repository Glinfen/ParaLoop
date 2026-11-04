"""Benchmark approval integration without real model calls or Docker processes."""

import hashlib
import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchloop.domain import TaskBudget, TaskExecutionConfig, ToolCall
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers.base import ModelResponse, ModelUsage
from patchloop.providers.contracts import ProviderError, ProviderErrorKind, ProviderProtocol
from patchloop.sandbox import DockerSandboxConfig, SandboxResult
from tests.integration.test_provider_runtime import _binding, _ScriptedGateway, _without_pricing

ROOT = Path(__file__).parents[2]


class SimulatedWorkerCrash(BaseException):
    pass


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    return importlib.import_module("run_swebench"), importlib.import_module(
        "run_component_ablation"
    )


@pytest.fixture
def agent_case(modules, monkeypatch, tmp_path):
    runner, _ = modules
    repo = tmp_path / "run" / "workspaces" / "astropy__astropy-14365"
    repo.mkdir(parents=True)
    (repo / "example.py").write_text("value = 1\n")
    for command in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "base"],
    ):
        subprocess.run(command, cwd=repo, check=True, capture_output=True)
    image = "sha256:" + "a" * 64
    sandbox = runner.SWEBenchSandbox(DockerSandboxConfig(image=image, user="1000:1000"))
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: image)
    executions = []

    def execute(command, repository, **kwargs):
        executions.append(command)
        return SandboxResult(exit_code=0, output="reproduction succeeded", backend="docker")

    monkeypatch.setattr(sandbox, "execute", execute)
    monkeypatch.setattr(runner, "sandbox_for", lambda _: sandbox)
    binding = _without_pricing(_binding(ProviderProtocol.CHAT_COMPLETIONS))
    providers = []
    monkeypatch.setattr(runner.ProviderFactory, "create", lambda *args: providers[-1])
    instance = runner.SuiteLock.model_validate_json(runner.LOCK_PATH.read_text()).instances[0]
    row = {"problem_statement": "Fix the local example."}
    row.update(
        {key: getattr(instance, key) for key in ("instance_id", "repo", "base_commit", "version")}
    )
    instance = instance.model_copy(
        update={
            "problem_sha256": hashlib.sha256(row["problem_statement"].encode()).hexdigest(),
        }
    )
    execution = TaskExecutionConfig.for_new_task(
        append_only_optimization="layered_v1",
        compression_policy="harness_v1",
        context_budget_policy="harness_window_v2",
        command_execution_policy="sandboxed_argv_v1",
        tool_contract_version="recovery_v1",
    )
    budget = TaskBudget.for_new_task(
        max_context_tokens=10000,
        max_steps=20,
        max_seconds=120,
        max_cost_usd=None,
    )
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=20,
        input_tokens_reported=True,
        output_tokens_reported=True,
        cost_status="unknown",
    )

    def response(name, arguments, call_id):
        return ModelResponse(
            tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)], usage=usage
        )

    plan = response(
        "rewrite_todo_list",
        {
            "expected_revision": 0,
            "items": [
                {"description": "Reproduce and verify the issue", "status": "in_progress"},
            ],
        },
        "plan",
    )
    command = response("run_command", {"command": ["python", "-c", "print(1)"]}, "repro-1")

    def run(
        responses,
        *,
        mode="manual",
        resume=None,
        fail_after=None,
        crash_after=None,
        retry_request=None,
        task_goal=None,
        sandbox_override=None,
        state_directory=None,
        execution_override=None,
    ):
        provider_number = len(providers)

        class Gateway(_ScriptedGateway):
            def complete_request(self, request, *, control=None, on_event=None):
                if fail_after is not None and len(self.requests) == fail_after:
                    self.failure = ProviderError(
                        ProviderErrorKind.TIMEOUT,
                        "fixture stream timeout",
                        request_sent=True,
                        usage_unknown=True,
                    )

                def observe(event):
                    if event.attempt_id:
                        event = event.model_copy(
                            update={
                                "attempt_id": f"{provider_number}:"
                                + request.request_id
                                + ":"
                                + event.attempt_id,
                            }
                        )
                    if on_event:
                        on_event(event)
                    if (
                        crash_after is not None
                        and event.type.value == "attempt_started"
                        and len(self.requests) > crash_after
                    ):
                        raise SimulatedWorkerCrash()

                return super().complete_request(request, control=control, on_event=observe)

        provider = Gateway(binding, responses)
        providers.append(provider)
        task = runner.run_agent(
            instance,
            row,
            repo,
            image,
            binding,
            budget,
            None,
            execution_config=execution_override or execution,
            benchmark_approval=mode,
            resume_task=resume,
            retry_provider_request_id=retry_request,
            task_goal=task_goal,
            sandbox_override=sandbox_override,
            state_directory=state_directory,
        )
        return task, provider

    return SimpleNamespace(
        run=run,
        repo=repo,
        instance=instance,
        execution=execution,
        budget=budget,
        binding=binding,
        executions=executions,
        plan=plan,
        command=command,
        response=response,
        done=ModelResponse(content="Verified and done.", usage=usage),
        store=lambda: SQLiteStore(repo / ".patchloop/patchloop.db"),
    )


@pytest.mark.parametrize("restart", [False, True])
def test_runner_approves_exact_command_and_resumes_without_repeating_response(agent_case, restart):
    c = agent_case
    if restart:
        paused, first = c.run([c.plan, c.command])
        assert paused.runtime_condition.value == "waiting_for_approval"
        assert c.executions == [] and len(first.requests) == 2
        result, provider = c.run([c.done], mode="sandboxed_benchmark_v1", resume=paused)
        assert len(provider.requests) == 1
        assert result.id == paused.id and result.session_id == paused.session_id
    else:
        result, provider = c.run([c.plan, c.command, c.done], mode="sandboxed_benchmark_v1")
        assert len(provider.requests) == 3
    assert result.status.value == "completed", result.error
    assert c.executions == [["python", "-c", "print(1)"]]
    assert result.report.provider_requests == 3
    assert result.report.input_tokens == 300 and result.report.output_tokens == 60
    approvals = c.store().list_approvals(result.id)
    assert len(approvals) == 1 and approvals[0].status.value == "consumed"
    assert approvals[0].scope_kind.value == "once"
    events = EventLogger(c.repo / ".patchloop/trace.jsonl").read()
    assert sum(e.type == "benchmark.approval.authorized" for e in events) == 1


def test_runner_approves_each_new_command_once(agent_case):
    c = agent_case
    second = c.response("run_command", {"command": ["python", "-c", "print(2)"]}, "repro-2")
    result, provider = c.run([c.plan, c.command, second, c.done], mode="sandboxed_benchmark_v1")
    assert result.status.value == "completed", result.error
    assert len(provider.requests) == 4 and len(c.executions) == 2
    assert len(c.store().list_approvals(result.id)) == 2


def test_custom_benchmark_goal_preserves_exact_resume_identity(agent_case, modules, monkeypatch):
    c = agent_case
    runner, _ = modules
    sandbox = runner.sandbox_for("unused")
    monkeypatch.setattr(
        runner, "public_problem", lambda *a: pytest.fail("legacy task wrapper used")
    )
    goal = "Fix the Go project using its existing toolchain."
    paused, _ = c.run([c.plan, c.command], task_goal=goal, sandbox_override=sandbox)
    assert paused.goal == goal
    with pytest.raises(ValueError, match="differs from frozen run"):
        c.run([c.done], resume=paused, task_goal=goal + " changed", sandbox_override=sandbox)
    result, provider = c.run(
        [c.done],
        resume=paused,
        mode="sandboxed_benchmark_v1",
        task_goal=goal,
        sandbox_override=sandbox,
    )
    assert result.status.value == "completed"
    assert len(provider.requests) == 1
    assert c.executions == [["python", "-c", "print(1)"]]
    assert len(c.store().list_approvals(result.id)) == 1


@pytest.mark.parametrize("retry_fails", [False, True])
def test_explicit_transport_resume_keeps_receipts_and_exact_input(agent_case, modules, retry_fails):
    runner, _ = modules
    c = agent_case
    paused, first = c.run([c.plan, c.command], mode="sandboxed_benchmark_v1", fail_after=2)
    assert paused.runtime_condition.value == "paused"
    assert len(first.requests) == 3 and len(c.executions) == 1
    store = c.store()
    request_id = store.get_checkpoint(paused.id).pending_provider_request_id
    original = store.get_provider_request(request_id)
    old_attempt = store.list_provider_attempts(request_id)[0]
    next_command = c.response("run_command", {"command": ["python", "-c", "print(2)"]}, "repro-2")
    result, second = c.run(
        [next_command, c.done],
        mode="sandboxed_benchmark_v1",
        resume=paused,
        retry_request=request_id,
        fail_after=0 if retry_fails else None,
    )
    assert len(second.requests) == (1 if retry_fails else 2)
    assert second.requests[0].request_id == request_id
    assert second.requests[0].messages == first.requests[-1].messages
    assert result.id == paused.id and result.session_id == paused.session_id
    assert c.executions == (
        [["python", "-c", "print(1)"]]
        if retry_fails
        else [
            ["python", "-c", "print(1)"],
            ["python", "-c", "print(2)"],
        ]
    )
    attempts = store.list_provider_attempts(request_id)
    assert len(attempts) == 2 and attempts[0] == old_attempt, (result.error, result.report.summary)
    assert store.get_provider_request(request_id).input_digest == original.input_digest
    assert result.report.unknown_usage_attempts == (2 if retry_fails else 1)
    assert result.report.unknown_model_usage_calls == 1
    assert not result.report.model_usage_exact
    assert result.runtime_condition.value == ("paused" if retry_fails else "ended")
    if not retry_fails:
        assert result.status.value == "completed", result.error
        trace = c.repo / ".patchloop/trace.jsonl"
        assert runner.recovered_usage_can_continue(result, c.binding, trace)
        events = EventLogger(trace).read()
        assert sum(e.type == "provider.request.retry_authorized" for e in events) == 1
        stripped = c.repo / "unauthorized.jsonl"
        stripped.write_text(
            "\n".join(
                e.model_dump_json() for e in events if e.type != "provider.request.retry_authorized"
            ),
            encoding="utf-8",
        )
        assert not runner.recovered_usage_can_continue(result, c.binding, stripped)


@pytest.mark.parametrize("request_id", [None, "wrong-request"])
def test_transport_resume_requires_exact_explicit_authorization(agent_case, request_id):
    c = agent_case
    paused, _ = c.run([], fail_after=0)
    if request_id is not None:
        with pytest.raises(ValueError, match="paused checkpoint"):
            c.run([c.done], resume=paused, retry_request=request_id)
    else:
        result, provider = c.run([c.done], resume=paused)
        assert result.runtime_condition.value == "paused"
        assert provider.requests == []


def test_explicit_retry_rejects_completed_task(agent_case):
    c = agent_case
    task, first = c.run([c.done])
    with pytest.raises(ValueError, match="paused checkpoint"):
        c.run([c.done], resume=task, retry_request=first.requests[0].request_id)


def test_explicit_resume_after_worker_crash_keeps_history_and_unknown_receipt(agent_case):
    c = agent_case
    with pytest.raises(SimulatedWorkerCrash):
        c.run([c.plan, c.done], crash_after=1)
    task_id = EventLogger(c.repo / ".patchloop/trace.jsonl").read()[0].task_id
    store = c.store()
    interrupted = store.get_task(task_id)
    assert interrupted.runtime_condition.value in {"idle", "running"}
    history_before = store.list_tool_results(task_id)
    assert len(history_before) == 1
    request_id = store.get_checkpoint(task_id).pending_provider_request_id
    original = store.get_provider_request(request_id)
    old_attempt = store.list_provider_attempts(request_id)[0]
    assert old_attempt.status.value == "running"
    result, provider = c.run([c.done], resume=interrupted, retry_request=request_id)
    assert result.id == task_id and result.status.value == "completed"
    assert len(provider.requests) == 1 and provider.requests[0].request_id == request_id
    attempts = store.list_provider_attempts(request_id)
    assert len(attempts) == 2 and attempts[0].attempt_id == old_attempt.attempt_id
    assert attempts[0].status.value == "interrupted"
    assert attempts[0].usage is None
    assert store.get_provider_request(request_id).input_digest == original.input_digest
    assert result.report.unknown_usage_attempts == 1
    assert store.list_tool_results(task_id) == history_before


@pytest.mark.parametrize("command", [["pytest", "-q"], ["python", "-m", "unittest"]])
def test_tests_after_general_command_use_container_python(agent_case, command):
    c = agent_case
    tests = c.response("run_tests", {"command": command}, "tests-after-repro")
    task, _ = c.run([c.plan, c.command, tests, c.done], mode="sandboxed_benchmark_v1")
    assert task.status.value == "completed", task.error
    assert c.executions[1] == (
        ["python", "-m", "pytest", "-q"] if command[0] == "pytest" else command
    )
    assert task.report.validations[-1].passed


@pytest.mark.parametrize("drift", ["tool", "workspace", "rule", "backend", "policy_version"])
def test_unattended_approval_does_not_expand_authorization(agent_case, modules, monkeypatch, drift):
    runner, _ = modules
    c = agent_case
    task, _ = c.run([c.plan, c.command])
    store = c.store()
    approval = store.list_approvals(task.id)[0]
    effect = store.get_effect(approval.effect_id)
    if drift == "tool":
        effect = effect.model_copy(update={"tool_name": "install_dependency"})
    elif drift == "workspace":
        effect = effect.model_copy(
            update={
                "action_descriptor": effect.action_descriptor.model_copy(
                    update={"workspace_ref": "elsewhere"},
                )
            }
        )
    elif drift == "rule":
        effect = effect.model_copy(
            update={
                "policy_evaluation": effect.policy_evaluation.model_copy(
                    update={"matched_rule_ids": ("explicit-ask",)},
                )
            }
        )
    monkeypatch.setattr(store, "get_effect", lambda _: effect)
    sandbox = runner.SWEBenchSandbox(DockerSandboxConfig()) if drift != "backend" else object()
    gateway = SimpleNamespace(
        context=SimpleNamespace(sandbox=sandbox),
        policy=SimpleNamespace(
            rules=(),
            engine=runner.ToolPolicy().engine,
            version="changed" if drift == "policy_version" else approval.policy_version,
        ),
    )
    runtime = SimpleNamespace(run=lambda _: task)
    result = runner.drive_benchmark_runtime(
        runtime,
        task,
        gateway,
        store,
        EventLogger(c.repo / "audit.jsonl"),
        benchmark_approval="sandboxed_benchmark_v1",
    )
    assert result.runtime_condition.value == "waiting_for_approval"
    assert store.get_approval(approval.id).status.value == "pending"
    assert c.executions == []


def test_resume_revalidates_changed_workspace_and_does_not_loop(agent_case, modules, monkeypatch):
    runner, _ = modules
    c = agent_case
    original = runner.ApprovalService.decide_current

    def decide(service, *args, **kwargs):
        result = original(service, *args, **kwargs)
        (c.repo / "example.py").write_text("changed_after_approval = True\n")
        return result

    monkeypatch.setattr(runner.ApprovalService, "decide_current", decide)
    result, provider = c.run([c.plan, c.command], mode="sandboxed_benchmark_v1")
    assert result.runtime_condition.value == "waiting_for_approval"
    assert c.executions == [] and len(provider.requests) == 2
    assert any(a.status.value == "pending" for a in c.store().list_approvals(result.id))


def test_primary_pause_reason_is_not_overwritten_by_missing_report(agent_case, modules):
    runner, _ = modules
    task, _ = agent_case.run([agent_case.plan, agent_case.command])
    assert runner.task_stop_reason(task, usage_known=False, recovered=False) == "approval_required"
    completed = task.model_copy(
        update={
            "status": "completed",
            "outcome": "completed",
            "runtime_condition": "ended",
        }
    )
    # Use validation so the enum values reflect real persisted tasks.
    completed = type(task).model_validate(completed.model_dump())
    assert runner.task_stop_reason(completed, usage_known=False, recovered=False) == (
        "incomplete_usage_or_cost"
    )


@pytest.mark.parametrize("provider_resume", [False, True])
def test_approval_resume_validates_configuration_before_reusing_store(
    agent_case, modules, tmp_path, provider_resume
):
    runner, _ = modules
    c = agent_case
    task, _ = c.run([c.plan, c.command], fail_after=0 if provider_resume else None)
    kwargs = (
        {"provider_request_id": c.store().get_checkpoint(task.id).pending_provider_request_id}
        if provider_resume
        else {}
    )
    run_dir = c.repo.parent.parent
    runner.write_json(
        run_dir / "configuration.json",
        {
            "instances": [c.instance.instance_id],
            "execution": c.execution.model_dump(mode="json"),
            "budget": c.budget.model_dump(mode="json"),
            "provider_binding": c.binding.model_dump(mode="json"),
        },
    )
    runner.write_json(
        run_dir / "results.json",
        {
            "complete": False,
            "results": [
                {
                    "instance_id": c.instance.instance_id,
                    "runtime_condition": "paused" if provider_resume else "waiting_for_approval",
                    "task_id": task.id,
                }
            ],
        },
    )
    restored, _ = runner.load_approval_resume(
        run_dir,
        c.instance.instance_id,
        c.execution,
        c.budget,
        c.binding,
        **kwargs,
    )
    assert restored.id == task.id and restored.repository == str(c.repo)
    with pytest.raises(ValueError, match="frozen configuration"):
        runner.load_approval_resume(
            run_dir,
            c.instance.instance_id,
            c.execution,
            c.budget.model_copy(update={"max_steps": 99}),
            c.binding,
            **kwargs,
        )


def test_paused_cell_archive_preserves_original_evidence(modules, tmp_path):
    _, driver = modules
    run = tmp_path / "runs/one-r1-B"
    driver.write_json(
        run / "results.json",
        {
            "complete": False,
            "results": [
                {
                    "instance_id": "one",
                    "runtime_condition": "waiting_for_approval",
                    "task_id": "same",
                    "seconds": 12,
                }
            ],
        },
    )
    (run / "trace.jsonl").write_text("original response\n")
    driver.write_json(run / "cell-manifest.json", driver.cell_manifest(run))
    before = (run / "cell-manifest.json").read_bytes()
    driver.archive_approval_interruption(tmp_path, run, "one")
    archived = tmp_path / "interruptions/one-r1-B"
    assert (archived / "cell-manifest.json").read_bytes() == before
    assert driver.verify_cell_manifest(archived, required=True) == "verified"
    assert not (run / "cell-manifest.json").exists()
    assert json.loads((run / "approval-resume.json").read_text())["task_id"] == "same"


@pytest.mark.parametrize("resume", [False, "approval", "provider", "new_failed"])
def test_runner_main_keeps_approval_pause_ungraded(
    agent_case, modules, monkeypatch, tmp_path, resume
):
    runner, _ = modules
    c = agent_case
    task, _ = c.run([c.plan, c.command])
    paused = task
    if resume:
        task, _ = c.run([c.done], mode="sandboxed_benchmark_v1", resume=task)
    if resume == "new_failed":
        data = task.model_dump(mode="json")
        data.update(status="failed", outcome="failed")
        data["report"]["termination_kind"] = "no_progress"
        task = type(task).model_validate(data)
    root = tmp_path / "benchmark"
    runner.write_json(root / "environment-readiness.json", {})
    runner.write_json(root / "images.lock.json", {})
    monkeypatch.setattr(runner, "check_host", lambda *a, **kw: {"passed": True})
    monkeypatch.setattr(
        runner,
        "command",
        lambda argv, **kw: (
            runner.HARNESS_REVISION
            if argv[0] == "git"
            else str(tmp_path / "SWE-bench/swebench/__init__.py")
        ),
    )
    monkeypatch.setattr(runner, "load_rows", lambda *a: {c.instance.instance_id: {}})
    monkeypatch.setattr(runner, "public_problem", lambda *a: "public issue")
    monkeypatch.setattr(runner, "validate_readiness", lambda *a, **kw: None)
    monkeypatch.setattr(runner.ProfileResolver, "resolve", lambda *a: c.binding)

    def prepare(root, instance, workspace, registry):
        (workspace / ".patchloop").mkdir(parents=True)
        shutil.copyfile(c.repo / ".patchloop/trace.jsonl", workspace / ".patchloop/trace.jsonl")
        return c.instance.image_reference, "image"

    monkeypatch.setattr(runner, "prepare_workspace", prepare)
    monkeypatch.setattr(
        runner,
        "run_public_checks",
        lambda *a: {
            "blocked": False,
            "sources": [],
            "checks": [],
        },
    )
    monkeypatch.setattr(runner, "run_agent", lambda *a, **kw: task)
    monkeypatch.setattr(runner, "export_patch", lambda *a: "")
    graded = []

    def grade(*args):
        assert resume, "paused task must not be graded"
        graded.append(args)
        return "unresolved"

    monkeypatch.setattr(runner, "grade", grade)
    extra = []
    if resume and resume != "new_failed":
        run = root / "runs/paused"
        archive = root / "interruptions/paused"
        archive.mkdir(parents=True)
        (archive / "cell-manifest.json").write_text("{}")
        runner.write_json(
            run / ("provider-resume.json" if resume == "provider" else "approval-resume.json"),
            {
                "original_cell": str(archive),
                "original_manifest_sha256": runner.sha256_file(archive / "cell-manifest.json"),
                "task_id": task.id,
                "provider_request_id": "failed-request" if resume == "provider" else None,
            },
        )
        (run / "configuration.json").write_text("{}")
        (run / f"{c.instance.instance_id}.evidence.json").write_text("old paused evidence")
        (run / "grading").mkdir()
        (run / "grading/old.txt").write_text("old grade")
        prepare(root, c.instance, run / "workspaces" / c.instance.instance_id, None)
        monkeypatch.setattr(runner, "prepare_workspace", lambda *a: pytest.fail("no reset"))
        monkeypatch.setattr(runner, "ensure_pinned_image", lambda *a: None)
        prior_command = runner.command
        monkeypatch.setattr(
            runner,
            "command",
            lambda a, **kw: "image" if a[0] == "docker" else prior_command(a, **kw),
        )
        monkeypatch.setattr(
            runner,
            "load_approval_resume",
            lambda *a, **kw: (
                paused,
                {
                    "image_digest": c.instance.image_reference,
                    "agent_image_id": "image",
                    "public_checks": {"blocked": False, "sources": [], "checks": []},
                    "seconds": 10,
                },
            ),
        )
        extra = ["--resume-approval", "--benchmark-approval", "sandboxed_benchmark_v1"]
        if resume == "provider":
            extra = [
                "--resume-provider-request",
                "failed-request",
                "--benchmark-approval",
                "sandboxed_benchmark_v1",
            ]
    assert runner.main(
        [
            "run",
            "--execute-real",
            "--stage",
            "diagnostic",
            "--instance-id",
            c.instance.instance_id,
            "--run-label",
            "paused",
            "--work-root",
            str(root),
            "--provider",
            "fixture",
            "--model",
            c.binding.model,
            "--harness-python",
            str(tmp_path / "env/bin/python"),
            "--no-cost-limit",
            "--keep-images",
            *extra,
        ]
    ) == (0 if resume else 1)
    result = json.loads((root / "runs/paused/results.json").read_text(encoding="utf-8"))
    assert result["complete"] is bool(resume)
    item = result["results"][0]
    if resume:
        assert len(graded) == 1 and item["outcome"] == "unresolved"
        if resume == "new_failed":
            assert item["task_status"] == "failed"
            assert item["evaluation_complete"] is True
            assert item["terminal_failure_reason"] == "no_progress"
            return
        assert (run / f"{c.instance.instance_id}.evidence.before-resume.json").read_text() == (
            "old paused evidence"
        )
        assert (run / "grading-before-resume/old.txt").read_text() == "old grade"
        evidence = json.loads(
            (run / f"{c.instance.instance_id}.evidence.json").read_text(encoding="utf-8")
        )
        assert evidence["sources"]["task_sha256"] == runner.sha256_file(
            run / f"{c.instance.instance_id}.task.json"
        )
        return
    assert item["outcome"] == "not_evaluated"
    assert item["stop_reason"] == "approval_required"
    assert item["usage_status"] == "task_report_unavailable"


@pytest.mark.parametrize("provider_resume", [False, True, "terminal"])
def test_driver_resumes_only_paused_cell_and_skips_completed(
    modules,
    monkeypatch,
    tmp_path,
    capsys,
    provider_resume,
):
    runner, driver = modules
    terminal = provider_resume == "terminal"
    provider_resume = provider_resume is True
    scope = json.loads(driver.SCOPE_PROTOCOL.read_text())
    binding = SimpleNamespace(
        model_dump=lambda **kw: {
            "profile_id": scope["provider"],
            "model": scope["model"],
            "generation": scope["generation"],
            "transport": scope["transport"],
        }
    )
    monkeypatch.setattr(runner.ProfileResolver, "resolve", lambda *a: binding)
    config = tmp_path / "providers.toml"
    config.write_text("# fixture")
    root = tmp_path / "benchmark"
    argv = [
        "driver",
        "--experiment",
        "repair_scope_v1",
        "--work-root",
        str(root),
        "--model",
        scope["model"],
        "--provider-config",
        str(config),
        "--env-file",
        str(tmp_path / "absent.env"),
        "--harness-python",
        "fixture",
        "--no-cost-limit",
        "--benchmark-approval",
        "sandboxed_benchmark_v1",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    assert driver.main() == 0
    protocol = json.loads(capsys.readouterr().out)
    protocol["provider_binding"] = binding.model_dump()
    driver.write_json(root / "component-protocol.json", protocol)
    archived = root / "source/benchmarks/swebench/repair-scope-v1.protocol.json"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(driver.SCOPE_PROTOCOL.read_bytes())
    completed = {}
    for index, cell in enumerate(protocol["cells"][:3]):
        label = f"{cell['instance_id']}-r1-{cell['arm']}"
        run = root / "runs" / label
        driver.write_json(
            run / "results.json",
            {
                "complete": index < 2,
                "results": [
                    {
                        "instance_id": cell["instance_id"],
                        "task_id": "original-task",
                        "seconds": 12,
                        "task_status": "completed"
                        if index < 2
                        else "failed"
                        if terminal
                        else "running",
                        "outcome": "not_evaluated" if terminal and index == 2 else "unresolved",
                        "metrics": {"termination_kind": "no_progress"} if terminal else {},
                        "runtime_condition": "ended"
                        if index < 2 or terminal
                        else ("paused" if provider_resume else "waiting_for_approval"),
                    }
                ],
            },
        )
        driver.write_json(run / "cell-manifest.json", driver.cell_manifest(run))
        if index < 2:
            completed[label] = (run / "cell-manifest.json").read_bytes()
    calls = []

    def run_child(args, **kw):
        calls.append(args)
        label = args[args.index("--run-label") + 1]
        instance = args[args.index("--instance-id") + 1]
        driver.write_json(
            root / "runs" / label / "results.json",
            {
                "complete": True,
                "results": [
                    {"instance_id": instance, "task_status": "completed", "outcome": "unresolved"}
                ],
            },
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(driver.subprocess, "run", run_child)
    flag = (
        "--grade-failed-task"
        if terminal
        else "--resume-provider-request"
        if provider_resume
        else "--resume-approval"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            *argv,
            "--execute-real",
            flag,
            *(["original-task"] if terminal else ["failed-request"] if provider_resume else []),
        ],
    )
    assert driver.main() == 0
    assert len(calls) == 14 and flag in calls[0]
    assert all(flag not in call for call in calls[1:])
    for label, manifest in completed.items():
        assert (root / "runs" / label / "cell-manifest.json").read_bytes() == manifest
    assert len(list((root / "interruptions").iterdir())) == 1


@pytest.mark.parametrize("drift", ["none", "prompt", "provider", "evidence"])
@pytest.mark.parametrize("provider_resume", [False, True, "terminal"])
def test_maintenance_accepts_only_runner_changes(
    modules, monkeypatch, tmp_path, drift, provider_resume
):
    runner, driver = modules
    terminal = provider_resume == "terminal"
    provider_resume = provider_resume is True
    maintenance_options = {"provider_resume": provider_resume}
    if terminal:
        maintenance_options["terminal_task_id"] = "original-task"
    source = tmp_path / "checkout"
    root = tmp_path / "experiment"
    files = ["benchmarks/run_swebench.py", "benchmarks/run_component_ablation.py", "src/prompts.py"]
    if provider_resume:
        files.append("src/patchloop/execution/model_calls.py")
    for name in files:
        p = source / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("old")
    shutil.copytree(source, root / "source")
    runner.write_json(
        root / "source-manifest.json",
        {"files": {name: runner.sha256_file(source / name) for name in files}},
    )
    (root / "source-dirty.diff").write_text("")
    previous = {
        "version": "repair-scope-v1",
        "source_sha256": "old",
        "driver_sha256": "old",
        "common_argv": [],
        "effective_arms": {},
        "cells": [],
        "provider_binding": "same",
    }
    current = {
        **previous,
        "source_sha256": "new",
        "driver_sha256": "new",
        "common_argv": ["--benchmark-approval", "sandboxed_benchmark_v1"],
    }
    runner.write_json(root / "component-protocol.json", previous)
    (source / files[0]).write_text("fixed")
    if provider_resume:
        (source / files[-1]).write_text("explicit retry")
    monkeypatch.setattr(runner, "ROOT", source)
    monkeypatch.setattr(runner, "source_files", lambda: [source / n for n in files])
    monkeypatch.setattr(runner, "archive_source", lambda root: None)
    if drift == "prompt":
        (source / files[2]).write_text("different prompt")
    elif drift == "provider":
        current["provider_binding"] = "different"
    elif drift == "evidence":
        (root / "source" / files[2]).write_text("tampered")
    if drift != "none":
        with pytest.raises(ValueError):
            driver.accept_runner_maintenance(root, previous, current, **maintenance_options)
        assert json.loads((root / "component-protocol.json").read_text()) == previous
        assert not (root / "maintenance").exists()
    else:
        driver.accept_runner_maintenance(root, previous, current, **maintenance_options)
        assert json.loads((root / "component-protocol.json").read_text()) == current
        assert (
            json.loads(
                (
                    root
                    / "maintenance"
                    / (
                        "terminal-grading-v1"
                        if terminal
                        else "provider-resume-v1"
                        if provider_resume
                        else "approval-resume-v1"
                    )
                    / "component-protocol.json"
                ).read_text()
            )
            == previous
        )
