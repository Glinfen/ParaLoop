"""Bounded P3-05 Linux Docker acceptance; only deterministic FakeProvider responses."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import traceback
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from patchloop.domain import ToolCall
from patchloop.evaluation.public_checks import PublicCheckEntry, PublicChecks, run_public_checks
from patchloop.evaluation.swebench import InstanceLock
from patchloop.providers import ModelResponse
from patchloop.sandbox import DockerSandbox, DockerSandboxConfig
from patchloop.tools import PermissionLevel, RunTestsTool, ToolContext, ToolGateway, ToolPolicy
from tests.integration.test_verification_runtime import response, setup_runtime
from tests.support.runtime_hooks import intercept_model_calls


def run(argv, cwd=None):
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, check=True, timeout=30
    ).stdout.strip()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class ObservedDocker(DockerSandbox):
    """Instrument real execution without replacing the managed sandbox behavior."""

    def __init__(self, config):
        super().__init__(config)
        self.identities = []
        self.invocations = 0

    def _register(self, *args, **kwargs):
        identity = super()._register(*args, **kwargs)
        self.identities.append(identity.model_dump(mode="json"))
        return identity

    def execute(self, *args, **kwargs):
        self.invocations += 1
        return super().execute(*args, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--image", default="patchloop-sandbox:py313")
    args = parser.parse_args()
    if platform.system() != "Linux":
        raise RuntimeError("real Linux Docker is required")
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    image_id = run(["docker", "image", "inspect", args.image, "--format", "{{.Id}}"])
    config = DockerSandboxConfig(image=image_id)
    sandboxes = []
    report = {
        "schema_version": "patchloop.validation-linux-acceptance.v1",
        "started_at": datetime.now(UTC).isoformat(),
        "host": platform.node(),
        "platform": platform.platform(),
        "docker_version": run(["docker", "version", "--format", "{{.Server.Version}}"]),
        "image_reference": args.image,
        "image_id": image_id,
        "sandbox_configuration": config.model_dump(),
        "scope": "self-contained public fixture; not an upstream SWE-bench environment claim",
        "real_model_calls": 0,
        "benchmark_runs": 0,
        "cases": [],
    }

    def sandbox():
        item = ObservedDocker(config)
        sandboxes.append(item)
        return item

    def case(name, probe):
        try:
            evidence = probe()
        except Exception:
            report["cases"].append({"name": name, "passed": False, "error": traceback.format_exc()})
        else:
            report["cases"].append({"name": name, "passed": True, "evidence": evidence})
        write(root / "report.json", report)
        print(json.dumps(report["cases"][-1], ensure_ascii=False), flush=True)

    workspace = root / "public-repository"
    workspace.mkdir()
    files = {
        "README.md": (
            "# Public acceptance fixture\nCollection: pytest --co test_ok.py\n"
            "Smoke: pytest -q test_ok.py\n"
        ),
        "test_ok.py": "def test_ok():\n    assert 1 + 1 == 2\n",
        "test_fail.py": "def test_fail():\n    assert False\n",
        "test_collection_error.py": "raise RuntimeError('public collection fixture')\n",
        "test_empty.py": "VALUE = 1\n",
        "test_skipped.py": "import pytest\n@pytest.mark.skip\ndef test_skip():\n    assert False\n",
        "test_slow.py": (
            "import time\ndef test_slow():\n"
            "    print('timeout-marker', flush=True)\n    time.sleep(30)\n"
        ),
    }
    for name, content in files.items():
        (workspace / name).write_text(content, encoding="utf-8")
    for argv in (
        ["init", "-q"],
        ["config", "user.name", "PatchLoop Acceptance"],
        ["config", "user.email", "acceptance@example.invalid"],
        ["add", "."],
        ["commit", "-qm", "test:公开验收夹具"],
    ):
        run(["git", *argv], workspace)
    base_commit = run(["git", "rev-parse", "HEAD"], workspace)
    entry = PublicCheckEntry(
        instance_id="patchloop__validation-1",
        repo="patchloop/validation",
        base_commit=base_commit,
        source_paths=["README.md", "test_ok.py"],
        collection={"argv": ["pytest", "--co", "test_ok.py"], "timeout_seconds": 30},
        smoke={"argv": ["py.test", "-q", "test_ok.py"], "timeout_seconds": 30},
    )
    public = PublicChecks(schema_version=1, entries=[entry])
    public.bind(
        [
            InstanceLock(
                instance_id=entry.instance_id,
                repo=entry.repo,
                base_commit=base_commit,
                version="fixture",
                split="diagnostic",
                problem_sha256=hashlib.sha256(b"public fixture").hexdigest(),
            )
        ]
    )
    write(root / "public-checks.json", public.model_dump(mode="json"))
    report["public_configuration"] = public.archive()
    report["fixture_base_commit"] = base_commit

    def preflight():
        result = run_public_checks(entry, workspace, sandbox())
        write(root / "public-preflight.json", result)
        assert result["public_checks"] == "declared_checks_succeeded", result
        assert not result["blocked"]
        return result

    case("configured_public_preflight", preflight)
    command_sandbox = sandbox()
    gateway = ToolGateway(
        ToolContext(workspace, command_sandbox),
        [RunTestsTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.EXECUTE}), require_plan_for_mutations=False),
    )
    gateway.context.tool_output_policy = "bounded_evidence_v2"

    def command_check(file, exit_code, reason, timeout=30):
        gateway.context.requires_replan = False
        result = gateway.execute(
            "linux-acceptance",
            ToolCall(
                name="run_tests",
                arguments={
                    "command": ["pytest", "-q", "-s", file],
                    "timeout_seconds": timeout,
                },
            ),
        )
        fact = result.validation
        assert fact is not None
        assert fact.exit_code == exit_code, fact
        assert fact.reason_code == reason, fact
        assert fact.environment_ref["backend"] == "docker"
        if timeout == 2:
            assert fact.termination == "timeout", fact
            assert "timeout-marker" in fact.details, fact
        else:
            assert fact.environment_ref["image_id"] == image_id
            assert fact.environment_ref["execution"]["managed_command_id"]
        return fact.model_dump(mode="json")

    for name, file, code, reason, timeout in (
        ("test_success", "test_ok.py", 0, "command_succeeded", 30),
        ("test_failure", "test_fail.py", 1, "nonzero_exit", 30),
        ("collection_error", "test_collection_error.py", 2, "interrupted_or_collection_error", 30),
        ("no_tests", "test_empty.py", 5, "no_tests", 30),
        ("all_skipped_is_only_command_success", "test_skipped.py", 0, "command_succeeded", 30),
        ("timeout_with_captured_output", "test_slow.py", None, "timeout", 2),
    ):
        case(name, lambda f=file, c=code, r=reason, t=timeout: command_check(f, c, r, t))

    def runtime_check(mode):
        directory = root / mode
        directory.mkdir()
        actual = sandbox()
        runtime, task, provider, store = setup_runtime(
            directory,
            [
                response("run_tests", {"command": ["pytest", "-q", "test_ok.py"]}),
                response("write_file", {"path": "value.py", "content": "VALUE = 2\n"}),
                ModelResponse(
                    content="The command succeeded before the later edit; recheck needed."
                ),
            ],
            mode=mode,
            sandbox=actual,
        )
        repo = runtime.gateway.context.repository
        (repo / "test_ok.py").write_text(files["test_ok.py"])
        (repo / "value.py").write_text("VALUE = 1\n")
        finished = runtime.run(task)
        write(directory / "task.json", finished.model_dump(mode="json"))
        assert finished.report.verification_summary["freshness"] == "needs_recheck", finished.error
        record = finished.report.validations[0]
        assert store.get_tool_result(task.id, record.call_id).validation == record
        messages = provider.requests[-1][0]
        assert any(
            "needs_recheck" in m.content
            for m in messages
            if mode == "layered_v1" or m.role == "tool"
        )
        assert actual.invocations == 1
        return {
            "task_id": task.id,
            "provider": type(provider).__name__,
            "docker_invocations": actual.invocations,
            "verification_summary": finished.report.verification_summary,
        }

    for mode in ("harness_v1", "layered_v1"):
        case(mode + "_write_after_test", lambda m=mode: runtime_check(m))

    def recovery():
        directory = root / "recovery"
        directory.mkdir()
        actual = sandbox()
        runtime, task, _, store = setup_runtime(
            directory,
            [
                response("run_tests", {"command": ["pytest", "-q", "test_ok.py"]}, "once"),
            ],
            sandbox=actual,
        )
        (runtime.gateway.context.repository / "test_ok.py").write_text(files["test_ok.py"])

        def interrupt(execute, policy, request, *args, **kwargs):
            if actual.invocations:
                raise KeyboardInterrupt("acceptance interruption after commit")
            return execute(policy, request, *args, **kwargs)

        intercept_model_calls(runtime, interrupt)
        with suppress(KeyboardInterrupt):
            runtime.run(task)
        saved = store.get_tool_result(task.id, "once")
        assert saved is not None and saved.validation.command_outcome == "succeeded"
        resumed, _, _, _ = setup_runtime(
            directory, [ModelResponse(content="No rerun.")], sandbox=actual
        )
        finished = resumed.resume(store.get_task(task.id), store.get_checkpoint(task.id))
        write(directory / "task.json", finished.model_dump(mode="json"))
        assert actual.invocations == 1
        assert store.get_tool_result(task.id, "once") == saved
        assert finished.report.verification_summary["freshness"] == "unknown"
        return {
            "docker_invocations": actual.invocations,
            "verification_summary": finished.report.verification_summary,
        }

    case("committed_result_recovery_without_rerun", recovery)
    for actual in sandboxes:
        actual.terminate_all("acceptance_complete")
    identities = [identity for actual in sandboxes for identity in actual.identities]
    write(root / "managed-identities.json", identities)
    remaining = set(run(["docker", "ps", "-aq", "--no-trunc"]).splitlines())
    leaked = [item["container_id"] for item in identities if item["container_id"] in remaining]
    report["cleanup"] = {
        "registered_commands": len(identities),
        "remaining_owned_containers": leaked,
    }
    report["passed"] = all(item["passed"] for item in report["cases"]) and not leaked
    report["finished_at"] = datetime.now(UTC).isoformat()
    write(root / "report.json", report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
