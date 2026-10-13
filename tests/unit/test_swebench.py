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


def test_public_prompt_does_not_expose_gold_test_targets_or_hints():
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
    prompt = public_problem(instance, row)
    assert "Fix issue" in prompt
    assert not any(secret in prompt for secret in ("GOLD", "HIDDEN", "TARGET", "HINT"))
    row["problem_statement"] = "changed"
    with pytest.raises(ValueError, match="changed"):
        public_problem(instance, row)


def test_swe_sandbox_preserves_isolation_and_editable_install_path(tmp_path):
    sandbox = SWEBenchSandbox(
        DockerSandboxConfig(image="sha256:" + "a" * 64, cpus=4, memory_mb=6144)
    )
    argv = sandbox.build_command(["python", "-m", "pytest", "-q"], tmp_path)
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--workdir") + 1] == "/testbed"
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


def test_runner_dry_run_needs_neither_credentials_nor_docker():
    import sys

    result = subprocess.run(
        [sys.executable, "benchmarks/run_swebench.py", "run"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(result.stdout)
    assert payload["model_calls"] == 0 and len(payload["instances"]) == 3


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


def test_runner_uses_actual_runtime_and_persists_patch_without_gold(tmp_path, monkeypatch):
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
    responses = []
    for index, (name, args) in enumerate(
        [
            ("update_plan", {"items": [{"description": "Create answer", "status": "running"}]}),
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
        _binding(ProviderProtocol.CHAT_COMPLETIONS),
        TaskBudget(),
        None,
    )
    assert task.status is TaskStatus.COMPLETED, task.error
    assert (workspace / "answer.py").read_text() == "ANSWER = 42\n"
    assert task.execution.append_only_optimization == "balanced_v1"
    assert (workspace / ".patchloop/patchloop.db").is_file()
    assert "answer.py" in export_patch(workspace)
    trace = (workspace / ".patchloop/trace.jsonl").read_text(encoding="utf-8")
    assert "GOLD-SENTINEL" not in trace and "HIDDEN-SENTINEL" not in trace
