import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from patchloop.evaluation.swebench import (
    ELIGIBLE_REPOS,
    EvaluationBudgetError,
    EvaluationBudgetLedger,
    InstanceLock,
    SuiteLock,
    SWEBenchSandbox,
    export_patch,
    official_outcome,
    public_problem,
    select_suite,
    verify_base_checkout,
)
from patchloop.sandbox import DockerSandboxConfig

ROOT = Path(__file__).parents[2]


def test_selection_is_stable_disjoint_and_independent_of_answers():
    rows = [
        dict(
            instance_id=repo.replace("/", "__") + f"-{i}",
            repo=repo,
            base_commit="a" * 40,
            version="1",
            problem_statement=f"Issue {i}",
            patch="GOLD-SECRET",
            test_patch="HIDDEN-SECRET",
        )
        for repo in ELIGIBLE_REPOS
        for i in range(20)
    ]
    first = select_suite(rows, "b" * 64)
    for row in rows:
        row["patch"] = "different solution"
    second = select_suite(list(reversed(rows)), "b" * 64)
    assert first == second
    assert len(first.selected("diagnostic")) == 20
    assert len(first.selected("smoke")) == 3
    assert len({i.repo for i in first.selected("smoke")}) == 3
    assert "GOLD-SECRET" not in first.model_dump_json()
    with pytest.raises(ValueError, match="reserved"):
        first.selected("holdout")


def test_checked_in_lock_has_expected_counts_and_no_problem_or_answers():
    path = ROOT / "benchmarks/swebench/verified-first.lock.json"
    suite = SuiteLock.model_validate_json(path.read_text())
    assert len(suite.instances) == 50
    assert all("@sha256:" in item.image_reference for item in suite.selected("diagnostic"))
    assert all("patch" not in item for item in json.loads(path.read_text())["instances"])


@pytest.mark.parametrize("policy", ["restricted_v1", "sandboxed_argv_v1"])
def test_public_prompt_does_not_expose_gold_test_targets_or_hints(policy):
    instance = InstanceLock(
        instance_id="pytest-dev__pytest-1",
        repo="pytest-dev/pytest",
        base_commit="a" * 40,
        version="1",
        split="diagnostic",
        problem_sha256=hashlib.sha256(b"Fix issue").hexdigest(),
    )
    row = {
        "instance_id": instance.instance_id,
        "repo": instance.repo,
        "base_commit": instance.base_commit,
        "version": "1",
        "problem_statement": "Fix issue",
        "patch": "GOLD",
        "test_patch": "HIDDEN",
        "FAIL_TO_PASS": "TARGET",
        "hints_text": "HINT",
    }
    prompt = public_problem(instance, row, policy)
    assert ("run_command" in prompt) == (policy == "sandboxed_argv_v1")
    assert prompt.endswith("\n\n" + row["problem_statement"])
    assert public_problem(instance, row) == public_problem(instance, row, "restricted_v1")
    assert "Fix issue" in prompt
    assert not any(secret in prompt for secret in ("GOLD", "HIDDEN", "TARGET", "HINT"))
    row["problem_statement"] = "changed"
    with pytest.raises(ValueError, match="changed"):
        public_problem(instance, row)


@pytest.mark.parametrize("workdir", [None, ".", "pkg", "sub folder"])
def test_swe_sandbox_preserves_isolation_and_editable_install_path(tmp_path, workdir):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "sub folder").mkdir()
    sandbox = SWEBenchSandbox(
        DockerSandboxConfig(image="sha256:" + "a" * 64, cpus=4, memory_mb=6144)
    )
    argv = sandbox.build_command(["python", "-m", "pytest", "-q"], tmp_path, workdir=workdir)
    created, _ = sandbox.build_create_command(
        ["pwd"], tmp_path, command_id="test", execution_id="execution", workdir=workdir
    )
    expected = "/testbed" + ("/" + workdir if workdir not in {None, "."} else "")
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--workdir") + 1] == expected
    assert created[created.index("--workdir") + 1] == expected
    assert "--read-only" in argv
    assert "no-new-privileges" in argv
    assert any("target=/workspace" in arg for arg in argv)
    assert any("target=/testbed" in arg for arg in argv)
    assert not any("API_KEY" in arg or "docker.sock" in arg for arg in argv)


def test_base_checkout_allows_empty_build_commit_but_rejects_source_changes(tmp_path):
    def git(*argv):
        return subprocess.run(
            ["git", *argv], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "code.py").write_text("original\n")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "-m", "SWE-bench")
    verify_base_checkout(tmp_path, base)
    (tmp_path / "code.py").write_text("changed\n")
    with pytest.raises(subprocess.CalledProcessError):
        verify_base_checkout(tmp_path, base)
    git("add", ".")
    git("commit", "-m", "changed")
    with pytest.raises(ValueError, match="tree mismatch"):
        verify_base_checkout(tmp_path, base)


def test_export_patch_captures_new_and_deleted_files_without_state(tmp_path):
    def git(*argv):
        return subprocess.run(["git", *argv], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "old.py").write_text("old\n")
    git("add", ".")
    git("commit", "-m", "initial")
    (tmp_path / "old.py").unlink()
    (tmp_path / "new.py").write_text("new\n")
    (tmp_path / ".patchloop").mkdir()
    (tmp_path / ".patchloop/secret.txt").write_text("PRIVATE")
    patch = export_patch(tmp_path)
    assert "new.py" in patch and "old.py" in patch
    assert "PRIVATE" not in patch and ".patchloop" not in patch
    subprocess.run(
        ["git", "apply", "--check", "--reverse", "-"],
        cwd=tmp_path,
        input=patch,
        text=True,
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("report", "patch", "expected"),
    [
        (None, "", "empty_patch"),
        (None, "diff", "evaluation_error"),
        ({"id": {"patch_successfully_applied": False}}, "diff", "patch_apply_failed"),
        ({"id": {"patch_successfully_applied": True, "resolved": False}}, "diff", "unresolved"),
        ({"id": {"patch_successfully_applied": True, "resolved": True}}, "diff", "resolved"),
    ],
)
def test_official_outcomes_keep_errors_separate(report, patch, expected):
    assert official_outcome(report, "id", patch) == expected


def test_deployment_package_excludes_secrets_and_state(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "package_cvm", ROOT / "scripts/package_swebench_cvm.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/code.py").write_text("pass")
    (tmp_path / "src/.env").write_text("SECRET")
    (tmp_path / ".env").write_text("SECRET")
    (tmp_path / "src/__pycache__").mkdir()
    (tmp_path / "src/__pycache__/x.pyc").write_bytes(b"SECRET")
    assert [p.relative_to(tmp_path).as_posix() for p in module.package_files(tmp_path)] == [
        "src/code.py"
    ]


@pytest.mark.parametrize("cached", [True, False])
def test_pinned_image_only_pulls_when_missing(monkeypatch, cached):
    spec = importlib.util.spec_from_file_location("swe_runner", ROOT / "benchmarks/run_swebench.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    reference = "127.0.0.1:25413/swebench/test@sha256:" + "a" * 64
    info = {"Id": "sha256:" + "b" * 64, "RepoDigests": [reference]}
    calls = []

    def docker(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1 and not cached:
            return subprocess.CompletedProcess(
                argv, 1, "[]", f"Error response from daemon: No such image: {reference}\n"
            )
        if argv[:2] == ["docker", "pull"]:
            return subprocess.CompletedProcess(argv, 0, "downloaded", "")
        return subprocess.CompletedProcess(argv, 0, json.dumps([info]), "")

    monkeypatch.setattr(runner.subprocess, "run", docker)
    assert runner.ensure_pinned_image(reference, info["Id"]) == info
    pulls = [call for call in calls if call[:2] == ["docker", "pull"]]
    assert pulls == ([] if cached else [["docker", "pull", reference]])


@pytest.mark.parametrize("failure", ["daemon", "digest", "identity", "unpinned"])
def test_pinned_image_failures_do_not_trigger_pull(monkeypatch, failure):
    spec = importlib.util.spec_from_file_location("swe_runner", ROOT / "benchmarks/run_swebench.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    reference = "swebench/test@sha256:" + "a" * 64
    info = {"Id": "sha256:" + "b" * 64, "RepoDigests": [reference]}
    if failure == "digest":
        info["RepoDigests"] = []

    def docker(argv, **kwargs):
        assert argv[:3] == ["docker", "image", "inspect"], "must not download on errors"
        if failure == "daemon":
            return subprocess.CompletedProcess(argv, 1, "", "Cannot connect to Docker daemon")
        return subprocess.CompletedProcess(argv, 0, json.dumps([info]), "")

    monkeypatch.setattr(runner.subprocess, "run", docker)
    with pytest.raises((RuntimeError, ValueError)):
        runner.ensure_pinned_image(
            "swebench/test:latest" if failure == "unpinned" else reference,
            "sha256:" + "c" * 64 if failure == "identity" else info["Id"],
        )


@pytest.mark.parametrize("combined", [False, True])
def test_runner_dry_run_needs_neither_credentials_nor_docker(combined):
    import sys

    options = (
        [
            "--stage",
            "diagnostic",
            "--append-only-optimization",
            "layered_v1",
            "--compression-policy",
            "harness_v1",
            "--harness-summary-mid-units",
            "1024",
            "--python-navigation",
            "jedi_v1",
            "--tool-contract-version",
            "recovery_v1",
            "--no-cost-limit",
        ]
        if combined
        else []
    )
    result = subprocess.run(
        [sys.executable, "benchmarks/run_swebench.py", "run", *options],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(result.stdout)
    assert payload["model_calls"] == 0
    assert len(payload["instances"]) == (20 if combined else 3)
    if combined:
        assert payload["execution"]["compression_policy"] == "harness_v1"
        assert payload["execution"]["todo_policy"] == "adaptive_v1"
        assert payload["execution"]["task_notes_policy"] == "on_demand_v1"
        assert payload["execution"]["harness_summary_mid_units"] == 1024
        assert payload["execution"]["python_navigation"] == "jedi_v1"
        assert payload["cost_limit_enabled"] is False


@pytest.mark.parametrize("proxy", [None, "http://172.17.0.1:17896"])
def test_runner_reads_pinned_official_harness_report_layout(tmp_path, monkeypatch, proxy):
    spec = importlib.util.spec_from_file_location("swe_runner", ROOT / "benchmarks/run_swebench.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    instance = SuiteLock.model_validate_json(
        (ROOT / "benchmarks/swebench/verified-first.lock.json").read_text()
    ).selected("smoke")[0]
    (tmp_path / "images.lock.json").write_text(
        json.dumps({instance.instance_id: {"digest": instance.image_reference}})
    )
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: "")

    def harness(argv, *, cwd, **kwargs):
        if proxy:
            config = Path(kwargs["env"]["DOCKER_CONFIG"]) / "config.json"
            settings = json.loads(config.read_text())["proxies"]["default"]
            assert settings["httpsProxy"] == proxy
            assert "localhost" in settings["noProxy"]
        run_id = argv[argv.index("--run_id") + 1]
        # Path contract from the pinned v4.1.0 harness, observed on the CVM.
        report = cwd / "logs/run_evaluation" / run_id / "patchloop" / instance.instance_id
        report.mkdir(parents=True)
        (report / "report.json").write_text(
            json.dumps(
                {instance.instance_id: {"patch_successfully_applied": True, "resolved": True}}
            )
        )
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(runner.subprocess, "run", harness)
    assert (
        runner.grade(
            tmp_path, tmp_path / "run", instance, {}, {"model_patch": "diff"}, Path("python"), proxy
        )
        == "resolved"
    )
    evidence = json.loads(
        (tmp_path / "run/grading" / instance.instance_id / "patch-evidence.json").read_text()
    )
    assert evidence["patch_sha256"] == hashlib.sha256(b"diff").hexdigest()
    with pytest.raises(FileExistsError):
        runner.grade(
            tmp_path,
            tmp_path / "run",
            instance,
            {},
            {"model_patch": "changed"},
            Path("python"),
            proxy,
        )


def test_evaluation_budget_is_shared_across_runs_and_restarts(tmp_path):
    path = tmp_path / "budget.json"
    for index in range(5):
        ledger = EvaluationBudgetLedger(path, 100)
        ledger.reserve(f"run-{index}:task", 20)
        ledger.settle(f"run-{index}:task", 19, usage_known=True)
    with pytest.raises(EvaluationBudgetError, match="remaining"):
        EvaluationBudgetLedger(path, 100).reserve("next-run:task", 20)
    with pytest.raises(EvaluationBudgetError, match="differs"):
        EvaluationBudgetLedger(path, 200).reserve("next-run:task", 20)
    assert len(json.loads(path.read_text())["entries"]) == 5


def test_evaluation_budget_blocks_outstanding_and_unknown_usage(tmp_path):
    path = tmp_path / "budget.json"
    ledger = EvaluationBudgetLedger(path, 100)
    ledger.reserve("interrupted", 20)
    with pytest.raises(EvaluationBudgetError, match="outstanding"):
        EvaluationBudgetLedger(path, 100).reserve("new-run", 20)
    ledger.settle("interrupted", 0.1, usage_known=False)
    with pytest.raises(EvaluationBudgetError, match="outstanding"):
        ledger.reserve("new-run", 20)
    assert json.loads(path.read_text())["entries"]["interrupted"]["state"] == "unknown"


def test_evaluation_budget_rejects_duplicate_or_over_cap_settlement(tmp_path):
    ledger = EvaluationBudgetLedger(tmp_path / "budget.json", 100)
    ledger.reserve("task", 20)
    with pytest.raises(ValueError, match="outside"):
        ledger.settle("task", 21, usage_known=True)
    ledger.settle("task", 1, usage_known=True)
    with pytest.raises(EvaluationBudgetError, match="duplicate"):
        ledger.reserve("task", 20)


@pytest.mark.parametrize(
    "optimization,mid,navigation,retry",
    [
        ("balanced_v1", None, "disabled", False),
        ("harness_v1", None, "disabled", False),
        ("harness_v1", 1024, "disabled", False),
        ("harness_v1", None, "jedi_v1", False),
        pytest.param("layered_v1", 1024, "jedi_v1", False, id="layered_harness_combined"),
        pytest.param("harness_v1", 1024, "disabled", True, id="recovered_408"),
    ],
)
def test_runner_uses_actual_runtime_and_persists_patch_without_gold(
    tmp_path,
    monkeypatch,
    optimization,
    mid,
    navigation,
    retry,
):
    from patchloop.domain import TaskBudget, TaskStatus
    from patchloop.providers.contracts import ProviderProtocol
    from tests.e2e.test_provider_session import _binding
    from tests.unit.test_provider_gateway import FakeResponse, FakeTransport

    spec = importlib.util.spec_from_file_location("swe_runner", ROOT / "benchmarks/run_swebench.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    for argv in (
        ["init"],
        ["config", "user.name", "test"],
        ["config", "user.email", "test@example.invalid"],
    ):
        subprocess.run(["git", *argv], cwd=workspace, check=True, capture_output=True)
    (workspace / "README.md").write_text("initial\n")
    subprocess.run(["git", "add", "."], cwd=workspace, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=workspace, check=True, capture_output=True
    )
    layered = optimization == "layered_v1"
    plan_call = (
        (
            "rewrite_todo_list",
            {
                "expected_revision": 0,
                "items": [{"description": "Create answer", "status": "completed"}],
            },
        )
        if layered
        else ("update_plan", {"items": [{"description": "Create answer", "status": "running"}]})
    )
    responses = []
    for index, (name, args) in enumerate(
        [
            plan_call,
            ("create_file", {"path": "answer.py", "content": "ANSWER = 42\n"}),
            (None, None),
        ]
    ):
        message = {"role": "assistant", "content": "done" if name is None else None}
        if name:
            message["tool_calls"] = [
                {
                    "id": f"call-{index}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]
        body = {
            "choices": [
                {"finish_reason": "stop" if name is None else "tool_calls", "message": message}
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        }
        responses.append(FakeResponse(chunks=[json.dumps(body).encode()]))
    binding = _binding(ProviderProtocol.CHAT_COMPLETIONS)
    if retry:
        from patchloop.providers.contracts import ProviderTransportConfig
        from tests.unit.test_provider_gateway import FakeClock

        binding = binding.model_copy(
            update={
                "transport": ProviderTransportConfig(
                    streaming=False,
                    max_retries=2,
                    total_timeout_seconds=720,
                    attempt_timeout_seconds=180,
                    retry_delay_seconds=60,
                    retry_ambiguous_transport_errors=True,
                )
            }
        )
        binding = type(binding).model_validate(binding.model_dump(exclude={"fingerprint"}))
        responses.insert(0, FakeResponse(status_code=408))
        responses.insert(-1, FakeResponse(status_code=503))
        clock = FakeClock()
        create = runner.ProviderFactory.create

        def create_gateway(self, *args, **kwargs):
            gateway = create(self, *args, **kwargs)
            gateway.clock, gateway.sleep = clock, clock.sleep
            return gateway

        monkeypatch.setattr(runner.ProviderFactory, "create", create_gateway)
    transport = FakeTransport(responses)
    monkeypatch.setattr(runner, "HttpxTransport", lambda *a, **kw: transport)
    instance = InstanceLock(
        instance_id="pytest-dev__pytest-1",
        repo="pytest-dev/pytest",
        base_commit="a" * 40,
        version="1",
        split="diagnostic",
        problem_sha256=hashlib.sha256(b"Create answer.py").hexdigest(),
    )
    row = {
        "instance_id": instance.instance_id,
        "repo": instance.repo,
        "base_commit": instance.base_commit,
        "version": "1",
        "problem_statement": "Create answer.py",
        "patch": "GOLD-SENTINEL",
        "test_patch": "HIDDEN-SENTINEL",
    }
    task = runner.run_agent(
        instance,
        row,
        workspace,
        "fixture-image",
        binding,
        TaskBudget(max_cost_usd=None),
        None,
        optimization=optimization,
        tool_contract_version="recovery_v1",
        harness_summary_mid_units=mid,
        python_navigation=navigation,
        compression_policy="harness_v1" if layered else "legacy_v1",
        repair_scope_policy="scope_check_v1" if layered else "off",
        execution_config=runner.TaskExecutionConfig.for_new_task(
            append_only_optimization="layered_v1",
            compression_policy="harness_v1",
            tool_contract_version="recovery_v1",
            harness_summary_mid_units=mid,
            python_navigation=navigation,
            repair_scope_policy="scope_check_v1",
        )
        if layered
        else None,
    )
    assert task.status is TaskStatus.COMPLETED, task.error
    assert (workspace / "answer.py").read_text() == "ANSWER = 42\n"
    assert task.execution.append_only_optimization == optimization
    assert task.execution.harness_summary_mid_units == mid
    assert task.execution.python_navigation == navigation
    body = transport.encoded[0].body
    tool_names = {t["function"]["name"] for t in body["tools"]}
    assert ("navigate_python" in tool_names) == (navigation == "jedi_v1")
    assert ("rewrite_todo_list" if layered else "update_plan") in tool_names
    if layered:
        from patchloop.context.prompts import REPAIR_SCOPE_CHECK_V1

        assert task.execution.repair_scope_policy == "scope_check_v1"
        assert any(REPAIR_SCOPE_CHECK_V1 in (m.get("content") or "") for m in body["messages"])
        assert task.plan is not None and task.plan.items[0].status.value == "completed"
        assert task.execution.compression_policy == "harness_v1"
        assert task.execution.todo_policy == "adaptive_v1"
        assert task.execution.task_notes_policy == "on_demand_v1"
        assert "write_task_note" in tool_names
        assert len(transport.encoded) == 3  # Completed TODO still permits edits and final answer.
    assert (workspace / ".patchloop/patchloop.db").is_file()
    assert "answer.py" in export_patch(workspace)
    trace = (workspace / ".patchloop/trace.jsonl").read_text(encoding="utf-8")
    assert "GOLD-SENTINEL" not in trace and "HIDDEN-SENTINEL" not in trace
    if retry:
        assert task.report.unknown_usage_attempts == 2
        assert task.report.provider_attempts == 5
        assert clock.value == pytest.approx(120)
        trace_path = workspace / ".patchloop/trace.jsonl"
        assert runner.recovered_usage_can_continue(task, binding, trace_path)
        assert not runner.recovered_usage_can_continue(
            task.model_copy(update={"status": TaskStatus.FAILED}), binding, trace_path
        )
        incomplete = tmp_path / "incomplete-trace.jsonl"
        incomplete.write_text(
            "\n".join(
                line
                for line in trace.splitlines()
                if json.loads(line)["type"] != "provider.request.completed"
            ),
            encoding="utf-8",
        )
        assert not runner.recovered_usage_can_continue(task, binding, incomplete)
        task.budget = task.budget.model_copy(update={"max_cost_usd": 100})
        assert not runner.recovered_usage_can_continue(task, binding, trace_path)


@pytest.fixture
def scope_runner():
    spec = importlib.util.spec_from_file_location(
        "scope_swe_runner", ROOT / "benchmarks/run_swebench.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_holdout_requires_explicit_single_selection_and_can_plan_unpinned(
    scope_runner, monkeypatch, capsys
):
    lock = SuiteLock.model_validate_json(scope_runner.LOCK_PATH.read_text())
    instance = lock.selected("holdout", allow_holdout=True)[0]
    for argv in (["plan", "--stage", "holdout"], ["plan", "--stage", "holdout", "--allow-holdout"]):
        with pytest.raises(ValueError, match="exactly one"):
            scope_runner.main(argv)
    argv = ["--stage", "holdout", "--allow-holdout", "--instance-id", instance.instance_id]
    assert scope_runner.main(["plan", *argv]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["instances"] == [instance.instance_id]
    assert plan["images"][instance.instance_id]["image_status"] == "needs_pin"
    monkeypatch.setattr(scope_runner, "check_host", lambda *a, **kw: pytest.fail("unpinned launch"))
    with pytest.raises(ValueError, match="pinned"):
        scope_runner.main(["run", "--execute-real", *argv])


def test_run_lock_only_accepts_selected_missing_image_pins(scope_runner):
    master = SuiteLock.model_validate_json(scope_runner.LOCK_PATH.read_text())
    instance = master.selected("holdout", allow_holdout=True)[0]
    values = master.model_dump(mode="json")
    entry = next(i for i in values["instances"] if i["instance_id"] == instance.instance_id)
    entry.update(image_digest="sha256:" + "a" * 64, registry_size_bytes=123)
    pinned = SuiteLock.model_validate(values)
    scope_runner.validate_run_lock(pinned, master, {instance.instance_id})
    with pytest.raises(ValueError, match="identity"):
        scope_runner.validate_run_lock(pinned, master, set())
    for field, value in [
        ("base_commit", "f" * 40),
        ("problem_sha256", "f" * 64),
        ("version", "changed"),
    ]:
        changed = pinned.model_dump(mode="json")
        next(i for i in changed["instances"] if i["instance_id"] == instance.instance_id)[field] = (
            value
        )
        with pytest.raises(ValueError, match="identity"):
            scope_runner.validate_run_lock(
                SuiteLock.model_validate(changed), master, {instance.instance_id}
            )


@pytest.mark.parametrize(
    "invalid", [None, "gold", "noop", "identity", "image", "other", "masquerade"]
)
def test_selected_controls_require_exact_coverage(scope_runner, invalid):
    lock = SuiteLock.model_validate_json(scope_runner.LOCK_PATH.read_text())
    instance = lock.selected("holdout", allow_holdout=True)[0].model_copy(
        update={"image_digest": "sha256:" + "a" * 64}
    )
    lock.instances = [
        instance if i.instance_id == instance.instance_id else i for i in lock.instances
    ]
    control = {
        "instance_id": instance.instance_id,
        "instance": instance.model_dump(mode="json"),
        "image_digest": instance.image_reference,
        "gold": "resolved",
        "noop": "unresolved",
    }
    report = {
        "kind": "patchloop.swebench.selected-controls.v1",
        "passed": True,
        "source_sha256": "source",
        "harness_revision": lock.harness_revision,
        "controls": [control],
    }
    if invalid in {"gold", "noop"}:
        control.pop(invalid)
    elif invalid == "identity":
        control["instance"]["base_commit"] = "f" * 40
    elif invalid == "image":
        control["image_digest"] = "sha256:" + "b" * 64
    elif invalid == "other":
        control["instance_id"] = lock.smoke_ids[0]
    elif invalid == "masquerade":
        report["kind"] = "patchloop.swebench.smoke-controls.v1"

    def validate():
        scope_runner.validate_readiness(
            report,
            lock,
            [instance],
            source="source",
            public_checks=None,
            grading_proxy=None,
            image_registry=None,
        )

    if invalid:
        with pytest.raises(ValueError):
            validate()
    else:
        validate()


@pytest.mark.parametrize("stage,expected,skipped", [("diagnostic", 16, 4), ("smoke", 2, 1)])
def test_repository_exclusion_plan_preserves_fixed_order(
    scope_runner, capsys, stage, expected, skipped
):
    lock = SuiteLock.model_validate_json(scope_runner.LOCK_PATH.read_text())
    assert scope_runner.main(["plan", "--stage", stage, "--exclude-repo", "sphinx-doc/sphinx"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["instances"] == [
        i.instance_id for i in lock.selected(stage) if i.repo != "sphinx-doc/sphinx"
    ]
    assert len(plan["instances"]) == expected
    assert len(plan["skipped_instances"]) == skipped
    assert plan["excluded_repos"] == ["sphinx-doc/sphinx"]
    assert plan["model_calls"] == 0
    with pytest.raises(ValueError, match="not in the fixed suite"):
        scope_runner.main(["plan", "--exclude-repo", "sphinx-doc/typo"])
    args = ["plan", "--stage", "smoke"]
    for repo in ("pytest-dev/pytest", "sphinx-doc/sphinx", "sympy/sympy"):
        args.extend(["--exclude-repo", repo])
    with pytest.raises(ValueError, match="no selected instances"):
        scope_runner.main(args)


@pytest.mark.parametrize(
    "invalid", [None, "scope", "missing", "duplicate", "gold", "excluded_instance"]
)
def test_excluded_smoke_controls_still_require_matching_evidence(scope_runner, invalid):
    lock = SuiteLock.model_validate_json(scope_runner.LOCK_PATH.read_text())
    instances = [i for i in lock.selected("diagnostic") if i.repo != "sphinx-doc/sphinx"]
    controls = [
        {
            "instance_id": i.instance_id,
            "image_digest": i.image_reference,
            "gold": "resolved",
            "noop": "unresolved",
        }
        for i in lock.selected("smoke")
        if i.repo != "sphinx-doc/sphinx"
    ]
    report = {
        "kind": "patchloop.swebench.smoke-controls.v1",
        "passed": True,
        "source_sha256": "source",
        "excluded_repos": ["sphinx-doc/sphinx"],
        "controls": controls,
    }
    if invalid == "scope":
        report.pop("excluded_repos")
    elif invalid == "missing":
        controls.pop()
    elif invalid == "duplicate":
        controls.append(controls[0])
    elif invalid == "gold":
        controls[0]["gold"] = "unresolved"
    elif invalid == "excluded_instance":
        instances = lock.selected("diagnostic")

    def validate():
        scope_runner.validate_readiness(
            report,
            lock,
            instances,
            source="source",
            public_checks=None,
            grading_proxy=None,
            image_registry=None,
            excluded_repos=["sphinx-doc/sphinx"],
        )

    if invalid:
        with pytest.raises(ValueError):
            validate()
    else:
        validate()
        with pytest.raises(ValueError, match="excluded repositories"):
            scope_runner.validate_readiness(
                report,
                lock,
                lock.selected("diagnostic"),
                source="source",
                public_checks=None,
                grading_proxy=None,
                image_registry=None,
            )


def test_single_holdout_controls_archive_each_instance_independently(
    scope_runner, monkeypatch, tmp_path
):
    lock = SuiteLock.model_validate_json(scope_runner.LOCK_PATH.read_text())
    ids = ["astropy__astropy-13398", "astropy__astropy-13453"]
    lock.instances = [
        i.model_copy(update={"image_digest": "sha256:" + "a" * 64, "registry_size_bytes": 123})
        if i.instance_id in ids
        else i
        for i in lock.instances
    ]
    lock_path = tmp_path / "suite.json"
    lock_path.write_text(lock.model_dump_json())
    monkeypatch.setattr(scope_runner, "check_host", lambda *a, **kw: {"passed": True})
    monkeypatch.setattr(
        scope_runner,
        "command",
        lambda argv, **kw: (
            lock.harness_revision
            if argv[0] == "git"
            else str(tmp_path / "SWE-bench/swebench/__init__.py")
        ),
    )
    monkeypatch.setattr(
        scope_runner, "load_rows", lambda *a: {i: {"patch": "private gold"} for i in ids}
    )
    monkeypatch.setattr(scope_runner, "public_problem", lambda *a: "public issue")

    def prepare(root, instance, workspace, registry):
        scope_runner.write_json(root / "images.lock.json", {})
        return instance.image_reference, "sha256:agent"

    monkeypatch.setattr(scope_runner, "prepare_workspace", prepare)
    monkeypatch.setattr(
        scope_runner, "run_public_checks", lambda *a: {"blocked": False, "sources": []}
    )
    grades = []

    def grade(root, directory, instance, row, prediction, *args):
        grades.append((directory.name, instance.instance_id))
        return "resolved" if directory.name == "gold" else "unresolved"

    monkeypatch.setattr(scope_runner, "grade", grade)
    root = tmp_path / "work"
    for instance in ids:
        assert (
            scope_runner.main(
                [
                    "environment-check",
                    "--stage",
                    "holdout",
                    "--allow-holdout",
                    "--instance-id",
                    instance,
                    "--suite-lock",
                    str(lock_path),
                    "--work-root",
                    str(root),
                    "--harness-python",
                    str(tmp_path / "env/bin/python"),
                    "--keep-images",
                ]
            )
            == 0
        )
    assert grades == [(kind, instance) for instance in ids for kind in ("gold", "noop")]
    assert not (root / "environment-readiness.json").exists()
    assert len(list((root / "controls").glob("*/readiness.json"))) == 2
    for instance in ids:
        report = json.loads((root / "selected-readiness" / f"{instance}.json").read_text())
        assert report["kind"] == "patchloop.swebench.selected-controls.v1"
        assert [c["instance_id"] for c in report["controls"]] == [instance]
        assert report["controls"][0]["agent_image_id"] == "sha256:agent"
