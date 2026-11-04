"""Only the new multilingual adapter and grading/restart boundaries; no model calls."""

import importlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "benchmarks"))
    return importlib.import_module("swe_rebench_support")


def test_selected_suite_and_package_files_match(adapter):
    suite = adapter.load_suite(ROOT / "benchmarks/swe_rebench/suite-v1.lock.json")
    assert len(suite["instances"]) == 30
    # Full task packages are intentionally absent from version control.
    assert all("patch" not in row and "FAIL_TO_PASS" not in row for row in suite["instances"])


def test_package_verification_rejects_changed_instruction(adapter, tmp_path):
    path = tmp_path / "instruction.md"
    path.write_text("original task")
    row = {"instance_id": "example", "files": {"instruction.md": adapter.sha256(path)}}
    adapter.verify_package(row, tmp_path)
    path.write_text("different task")
    with pytest.raises(ValueError, match="hash mismatch"):
        adapter.verify_package(row, tmp_path)


def test_original_workdir_environment_and_both_protected_aliases(adapter, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".patchloop").mkdir()
    (repo / ".patchloop/secret").write_text("private runtime state")
    (repo / ".git").mkdir()
    (repo / ".env").write_text("fixture only")
    home = tmp_path / "home"
    home.mkdir()
    sandbox = adapter.SWERebenchSandbox(
        "sha256:" + "a" * 64,
        "/go-project",
        home,
        {
            "PATH": "/usr/local/go/bin:/usr/bin",
            "HOME": "/root",
            "NODE_OPTIONS": "--dns-result-order=ipv4first",
        },
    )
    sandbox._general_execution = True
    args = sandbox._sandbox_arguments(repo)
    assert args[args.index("--workdir") + 1] == "/go-project"
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--entrypoint") + 1] == ""
    assert "--read-only" in args
    assert "PATH=/usr/local/go/bin:/usr/bin" in args
    assert "NODE_OPTIONS=--dns-result-order=ipv4first" in args
    mounts = [args[i + 1] for i, token in enumerate(args[:-1]) if token == "--mount"]
    for prefix in ("/workspace", "/go-project"):
        for item in (".patchloop", ".git", ".env"):
            assert any(f"target={prefix}/{item},readonly" in mount for mount in mounts)
    assert not any("evaluator" in mount or "solution" in mount for mount in mounts)


def test_only_frozen_internal_links_are_allowed(adapter, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "module").write_text("safe")
    link = repo / "link"
    try:
        link.symlink_to("module")
    except OSError:
        pytest.skip("host does not permit creating symbolic links")
    sandbox = adapter.SWERebenchSandbox("fixture", "/project", tmp_path, {}, {"link": "module"})
    assert sandbox._allow_workspace_link(link, repo)
    link.unlink()
    (repo / ".patchloop").mkdir()
    (repo / ".patchloop/private").write_text("private")
    link.symlink_to(".patchloop/private")
    assert not sandbox._allow_workspace_link(link, repo)
    sandbox.frozen_links = {"link": ".patchloop/private"}
    assert not sandbox._allow_workspace_link(link, repo)
    link.unlink()
    (tmp_path / "outside").write_text("outside")
    link.symlink_to("../outside")
    sandbox.frozen_links = {"link": "../outside"}
    assert not sandbox._allow_workspace_link(link, repo)


@pytest.mark.parametrize(
    "reward,resolved,code,outcome",
    [
        ("1", True, 0, "resolved"),
        ("0", False, 1, "unresolved"),
        ("1", False, 0, "evaluation_error"),
        ("1", True, 2, "evaluation_error"),
        ("0", False, 137, "evaluation_error"),
        ("garbage", False, 0, "evaluation_error"),
    ],
)
def test_verifier_distinguishes_assertion_failure_and_broken_scoring(
    adapter, tmp_path, reward, resolved, code, outcome
):
    (tmp_path / "reward.txt").write_text(reward)
    (tmp_path / "report.json").write_text(json.dumps({"resolved": resolved}))
    assert adapter.verifier_result(tmp_path, code)["outcome"] == outcome


def test_missing_reward_and_timeout_never_count_as_model_failure(adapter, tmp_path):
    assert adapter.verifier_result(tmp_path, 1)["outcome"] == "evaluation_error"
    assert adapter.verifier_result(tmp_path, -1, timed_out=True)["reason"] == "verifier_timeout"


def test_resume_never_repeats_saved_or_uncertain_agent_attempt(adapter):
    assert adapter.need_agent({"phase": "prepared"})
    for phase in ("patch_saved", "grading", "completed"):
        assert not adapter.need_agent({"phase": phase})
    for phase in ("agent_running", "paused"):
        with pytest.raises(RuntimeError, match="checkpoint recovery"):
            adapter.need_agent({"phase": phase})


def test_configuration_matches_frozen_protocol(adapter):
    runner = importlib.import_module("run_swe_rebench")
    config = runner.execution_config()
    assert config.todo_policy == "adaptive_v1"
    assert config.command_execution_policy == "sandboxed_argv_v1"
    assert config.harness_summary_tiers_units["high"] == 64000
    assert config.python_navigation == "jedi_v1"
    assert config.compression_policy == "harness_v1"


def test_grading_copies_official_files_and_preserves_retry_evidence(adapter, tmp_path, monkeypatch):
    from types import SimpleNamespace

    package = tmp_path / "evaluator/tasks/example"
    (package / "tests").mkdir(parents=True)
    (package / "tests/test.sh").write_text("official verifier unchanged")
    row = {
        "instance_id": "example",
        "base_commit": "a" * 40,
        "files": {"tests/test.sh": adapter.sha256(package / "tests/test.sh")},
    }
    prepared = {
        "workdir": "/java-project",
        "image": "sha256:" + "b" * 64,
        "environment": {"NODE_OPTIONS": "--dns-result-order=ipv4first"},
    }
    output = tmp_path / "score"
    output.mkdir()
    (output / "verifier.log").write_text("prior interrupted attempt")
    commands = []
    monkeypatch.setattr(adapter, "command", lambda args, **kwargs: commands.append(args))

    def run(args, **kwargs):
        commands.append(args)
        assert args[-2:] == ["/bin/bash", "/tests/test.sh"]
        (output / "verifier/reward.txt").write_text("1")
        (output / "verifier/report.json").write_text('{"resolved":true}')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(adapter.subprocess, "run", run)
    result = adapter.grade(tmp_path, row, prepared, output)
    assert result["outcome"] == "resolved"
    assert (
        next(iter((output / "previous").rglob("verifier.log"))).read_text()
        == "prior interrupted attempt"
    )
    create = commands[0]
    assert create[create.index("--workdir") + 1] == "/java-project"
    assert "NODE_OPTIONS=--dns-result-order=ipv4first" in create
    assert not any("target=/tests" in arg for arg in create)
    assert any(cmd[:2] == ["docker", "cp"] and cmd[2] == str(package / "tests") for cmd in commands)
    assert not any("solution" in arg for cmd in commands for arg in cmd)


def test_archive_keeps_raw_traces_but_excludes_credentials_and_caches(adapter, tmp_path):
    import tarfile

    launcher = importlib.import_module("start_swe_rebench")
    files = {
        "status.json": "{}",
        "wire/example--patchloop/request/request.json": "{}",
        "runs/example/patchloop/workspace/.patchloop/trace.jsonl": "event",
        "runs/example/patchloop/workspace/source.py": "source",
        "runs/example/patchloop/home/cache.bin": "cache",
        "runs/example/codex/codex-home/sessions/session.jsonl": "transcript",
        "runs/example/codex/codex-home/auth.json": "private",
        "secrets/provider.json": "credential",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    launcher.archive_records(tmp_path)
    with tarfile.open(tmp_path / "records.tar.gz") as archive:
        names = archive.getnames()
    assert "runs/example/patchloop/workspace/.patchloop/trace.jsonl" in names
    assert "runs/example/codex/codex-home/sessions/session.jsonl" in names
    assert not any(
        "auth.json" in name or "secrets/" in name or "cache.bin" in name for name in names
    )
    assert "runs/example/patchloop/workspace/source.py" not in names


def test_maven_proxy_preserves_other_settings_and_deactivates_old_proxy(adapter, tmp_path):
    import xml.etree.ElementTree as ET

    path = tmp_path / "settings.xml"
    path.write_text(
        "<settings><mirrors><mirror><id>existing</id></mirror></mirrors>"
        "<proxies><proxy><active>true</active><host>old</host></proxy></proxies></settings>"
    )
    exec(adapter.maven_proxy_script("127.0.0.1", 7897, settings_path=str(path)), {})
    root = ET.parse(path).getroot()
    assert root.find("mirrors/mirror/id").text == "existing"
    assert root.find("proxies/proxy/active").text == "false"
    proxy = root.findall("proxies/proxy")[-1]
    assert proxy.find("host").text == "127.0.0.1"
    assert proxy.find("port").text == "7897"
    assert proxy.find("active").text == "true"
    assert [p.find("protocol").text for p in root.findall("proxies/proxy")[1:]] == ["http", "https"]


def test_transport_pause_is_not_a_completed_attempt(adapter):
    assert adapter.agent_needs_inspection({"agent_exit": 0, "runtime_condition": "paused"})
    assert adapter.agent_needs_inspection({"agent_exit": 1})
    assert not adapter.agent_needs_inspection({"agent_exit": 0, "runtime_condition": "ended"})
    assert not adapter.agent_needs_inspection({"agent_exit": -1})


@pytest.mark.parametrize(
    "target,allowed",
    [
        ("/usr/local/bin/python3", True),
        ("/usr/bin/python3.12", True),
        ("/usr/local/bin/python3/../../secret", False),
        ("/root/.ssh/id_rsa", False),
        ("/usr/bin/bash", False),
    ],
)
def test_image_interpreter_link_does_not_allow_arbitrary_absolute_paths(adapter, target, allowed):
    assert adapter.image_python_link(target) is allowed


def test_copy_snapshot_allows_image_interpreter_but_rejects_other_absolute_links(
    adapter, tmp_path, monkeypatch
):
    import io
    import tarfile
    from types import SimpleNamespace

    if __import__("os").name == "nt":
        pytest.skip("archive symlink extraction validated on Linux")
    prepare = importlib.import_module("prepare_swe_rebench")

    def extract(target, destination):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            info = tarfile.TarInfo(".venv/bin/python")
            info.type, info.linkname = tarfile.SYMTYPE, target
            archive.addfile(info)
            alias = tarfile.TarInfo(".venv/bin/python3")
            alias.type, alias.linkname = tarfile.SYMTYPE, "python"
            archive.addfile(alias)

        def fake_cp(args, **kwargs):
            kwargs["stdout"].write(buffer.getvalue())
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(prepare.subprocess, "run", fake_cp)
        prepare.copy_directory("fixture", "/project", destination)

    extract("/usr/local/bin/python3", tmp_path / "safe")
    assert (tmp_path / "safe/.venv/bin/python").is_symlink()
    assert (tmp_path / "safe/.venv/bin/python3").is_symlink()
    with pytest.raises(tarfile.AbsoluteLinkError):
        extract("/root/.ssh/id_rsa", tmp_path / "unsafe")


def test_preparation_lock_serializes_same_task_but_allows_other_tasks(
    adapter, tmp_path, monkeypatch
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    pytest.importorskip("fcntl")
    prepare = importlib.import_module("prepare_swe_rebench")
    entered, release = threading.Event(), threading.Event()
    calls = []

    def fake_prepare(root, row, registry):
        calls.append(row["instance_id"])
        if row["instance_id"] == "a":
            entered.set()
            assert release.wait(10)
        return {}

    monkeypatch.setattr(prepare, "prepare_one", fake_prepare)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(prepare.prepare_case, tmp_path, {"instance_id": "a"}, "test", True)
        try:
            assert entered.wait(10)
            second = pool.submit(prepare.prepare_case, tmp_path, {"instance_id": "a"}, "test", True)
            other = pool.submit(prepare.prepare_case, tmp_path, {"instance_id": "b"}, "test", True)
            other.result(timeout=10)
            assert calls.count("a") == 1
            assert not second.done()
        finally:
            release.set()
        first.result(timeout=10)
        second.result(timeout=10)
    assert calls.count("a") == 2


def test_parallel_preflight_failure_preserves_other_progress_without_freezing(
    adapter, tmp_path, monkeypatch
):
    import sys

    prepare = importlib.import_module("prepare_swe_rebench")
    monkeypatch.setattr(
        prepare, "load_suite", lambda _: {"instances": [{"instance_id": "a"}, {"instance_id": "b"}]}
    )
    calls = []

    def fake_case(root, row, registry, images_only):
        calls.append(row["instance_id"])
        if row["instance_id"] == "a":
            raise RuntimeError("official control failed")

    monkeypatch.setattr(prepare, "prepare_case", fake_case)
    monkeypatch.setattr(
        sys, "argv", ["prepare", "--root", str(tmp_path), "--suite", "unused", "--jobs", "3"]
    )
    with pytest.raises(RuntimeError, match="1 environments"):
        prepare.main()
    assert sorted(calls) == ["a", "b"]
    assert not (tmp_path / "suite.frozen.json").exists()
    failures = json.loads((tmp_path / "preparation-failures.json").read_text())
    assert [f["instance_id"] for f in failures] == ["a"]


def test_home_snapshot_omits_pnpm_old_project_registry_and_keeps_packages(
    adapter, tmp_path, monkeypatch
):
    import io
    import tarfile
    from types import SimpleNamespace

    prepare = importlib.import_module("prepare_swe_rebench")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        ref = tarfile.TarInfo(".local/share/pnpm/store/v11/projects/abcd1234")
        ref.type, ref.linkname = tarfile.SYMTYPE, "../../../../../original-project"
        archive.addfile(ref)
        package = tarfile.TarInfo(".local/share/pnpm/store/v11/files/package.js")
        package.size = 4
        archive.addfile(package, io.BytesIO(b"code"))

    def fake_cp(args, **kwargs):
        kwargs["stdout"].write(buffer.getvalue())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(prepare.subprocess, "run", fake_cp)
    prepare.copy_directory("fixture", "/root", tmp_path / "home")
    store = tmp_path / "home/.local/share/pnpm/store/v11"
    assert (store / "files/package.js").read_bytes() == b"code"
    assert not (store / "projects/abcd1234").is_symlink()


def test_frozen_dangling_link_stays_confined_and_cannot_hide_a_created_target(adapter, tmp_path):
    if __import__("os").name == "nt":
        pytest.skip("symlink permissions validated on Linux")
    repo = tmp_path / "repo"
    repo.mkdir()
    link = repo / "CLAUDE.md"
    link.symlink_to("AGENTS.md\n")
    sandbox = adapter.SWERebenchSandbox(
        "image", "/project", tmp_path, {}, {"CLAUDE.md": "AGENTS.md\n"}
    )
    assert sandbox._allow_workspace_link(link, repo)
    (repo / "AGENTS.md\n").write_text("new target")
    assert not sandbox._allow_workspace_link(link, repo)
    link.unlink()
    link.symlink_to("../../outside")
    sandbox.frozen_links["CLAUDE.md"] = "../../outside"
    assert not sandbox._allow_workspace_link(link, repo)


def test_worker_uses_frozen_provider_catalog_instead_of_host_defaults(
    adapter, tmp_path, monkeypatch
):
    import os
    from types import SimpleNamespace

    runner = importlib.import_module("run_swe_rebench")
    existing = importlib.import_module("run_swebench")
    provider = importlib.import_module("patchloop.providers.config")
    monkeypatch.setattr(provider, "DEFAULT_PROVIDER_CONFIG", tmp_path / "missing-home-config.toml")
    monkeypatch.setattr(os, "environ", dict(os.environ))
    (tmp_path / "source").mkdir()
    (tmp_path / "source/providers.toml").write_bytes((ROOT / "providers.toml").read_bytes())
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets/client.env").write_text(
        "OPENAI_API_KEY=fixture-only\nOPENAI_REASONING_EFFORT=high\n"
    )
    (tmp_path / "network.json").write_text('{"gateway":"172.20.0.1"}')
    cell = tmp_path / "cell"
    cell.mkdir()
    (cell / "prompt.txt").write_text("public issue")
    bindings = []

    def run_agent(*args, **kwargs):
        from patchloop.providers.transport import HttpxTransport

        # Exercise the real constructor's TLS/loopback validation before any network call.
        HttpxTransport(args[4].base_url, config=args[4].transport)
        bindings.append(args[4])
        assert args[5].max_cost_usd is None
        return SimpleNamespace(model_dump=lambda **_: {"status": "fixture"})

    monkeypatch.setattr(existing, "run_agent", run_agent)
    runner.patchloop_worker(
        tmp_path,
        {"instance_id": "example"},
        {"image": "fixture", "workdir": "/project", "environment": {}},
        cell,
    )
    binding = bindings[0]
    assert binding.model == "gpt-6.1-sol"
    assert binding.base_url == "http://127.0.0.1:16443/example--patchloop/v1"
    assert binding.generation.reasoning_effort == "high"
    assert binding.generation.max_output_tokens == 65536
    assert binding.transport.max_retries == 2
    assert binding.transport.retry_delay_seconds == 60
    assert binding.pricing is None


def test_gradle_freeze_uses_only_unique_cached_versions(adapter, tmp_path, monkeypatch):
    cache = tmp_path / "caches/modules-2/files-2.1"
    for name in [
        "org.example.build/org.example.build.gradle.plugin/2.0",
        "org.projectlombok/lombok/1.18.44",
        "org.example/ambiguous/1.0",
        "org.example/ambiguous/2.0",
    ]:
        (cache / name).mkdir(parents=True)
    monkeypatch.setenv("GRADLE_USER_HOME", str(tmp_path))
    exec(adapter.gradle_freeze_script(), {})
    pins = json.loads((tmp_path / "init.d/patchloop-frozen-versions.json").read_text())
    assert pins["plugins"] == {"org.example.build": "2.0"}
    assert pins["modules"]["org.projectlombok:lombok"] == "1.18.44"
    assert "org.example:ambiguous" not in pins["modules"]


@pytest.mark.parametrize("initial_condition", ["running", "paused"])
def test_explicit_resume_passes_exact_authorization_and_keeps_the_task(
    adapter, tmp_path, monkeypatch, initial_condition
):
    from types import SimpleNamespace

    runner = importlib.import_module("run_swe_rebench")
    task = SimpleNamespace(
        id="existing-task", runtime_condition=SimpleNamespace(value=initial_condition)
    )
    calls = []
    monkeypatch.setattr(runner, "resume_checkpoint", lambda cell, request: (None, task, None))

    def invoke(existing, request):
        assert existing is task
        calls.append(request)
        task.runtime_condition.value = "paused" if request is None else "ended"
        return task

    assert runner.resume_provider_call(invoke, tmp_path, "exact-request") is task
    assert calls == ["exact-request"]


@pytest.mark.parametrize("mismatch", ["request", "effects", "completed"])
def test_resume_rejects_changed_checkpoint_before_any_invocation(
    adapter, tmp_path, monkeypatch, mismatch
):
    import sqlite3
    from types import SimpleNamespace

    runner = importlib.import_module("run_swe_rebench")
    state = tmp_path / "workspace/.patchloop"
    state.mkdir(parents=True)
    with sqlite3.connect(state / "patchloop.db") as db:
        db.execute("CREATE TABLE tasks (id TEXT)")
        db.execute("INSERT INTO tasks VALUES ('original')")
    task = SimpleNamespace(
        id="original",
        status=SimpleNamespace(value="completed" if mismatch == "completed" else "running"),
    )
    checkpoint = SimpleNamespace(
        pending_provider_request_id="other" if mismatch == "request" else "exact-request",
        pending_effect_ids=["effect"] if mismatch == "effects" else [],
    )
    monkeypatch.setattr(
        runner,
        "SQLiteStore",
        lambda path: SimpleNamespace(
            get_task=lambda task_id: task, get_checkpoint=lambda task_id: checkpoint
        ),
    )
    with pytest.raises(ValueError, match="interrupted provider request"):
        runner.resume_provider_call(
            lambda *_: pytest.fail("must not invoke model"), tmp_path, "exact-request"
        )
