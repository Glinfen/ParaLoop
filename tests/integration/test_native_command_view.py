"""Native source provenance with real Git and the existing Docker mount builder."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchloop.domain import ToolCall
from patchloop.execution.policy import (
    ActionDescriptor,
    PolicyEngine,
    PolicyRule,
    ResourceKind,
    ResourceSelector,
)
from patchloop.persistence.native_writes import _install
from patchloop.sandbox import (
    DockerSandbox,
    DockerSandboxConfig,
    ManagedCommandIdentity,
    SandboxResult,
)
from patchloop.tools.base import PermissionLevel, ToolContext
from patchloop.tools.execute import RunCommandTool, RunTestsTool
from patchloop.tools.gateway import ToolGateway, ToolPolicy
from patchloop.workspace.git import GitAdapter
from patchloop.workspace.native_commands import (
    NativeCommandWorkspace,
    closing_native_workspace,
    declared_paths,
)
from patchloop.workspace.ownership import WorkspaceConflict, file_state


@pytest.fixture
def native(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = GitAdapter()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "pkg").mkdir()
    (repo / "pkg/a.go").write_bytes(b"package a\n")
    (repo / ".gitignore").write_bytes(b"cache/\n.env\n")
    (repo / ".env").write_bytes(b"this must never be copied")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-qm", "base"],
        cwd=repo,
        check=True,
    )
    tracked = {p: file_state(repo / p) for p in git.tracked_paths(repo)}
    ledger = SimpleNamespace(
        handle=SimpleNamespace(
            id="work",
            effective_root=repo,
            worktree_git_dir=repo / ".git",
            managed_worktree=True,
            base_revision=git.revision(repo).head,
        ),
        git=git,
        assert_owned=lambda: None,
        baseline=SimpleNamespace(files=tracked, status=SimpleNamespace(paths=[])),
    )
    store = SimpleNamespace(
        path=tmp_path / "state" / "db",
        list_managed_commands=lambda _: [
            ManagedCommandIdentity(
                id="cmd",
                execution_id="exec",
                backend="docker",
                process_id=123,
                process_start_marker="fixture",
                status="exited",
            )
        ],
        get_tool_call_sequence=lambda *_: (1, None),
        edit_reference_lines=lambda *_: None,
        list_changes=lambda _: [],
    )
    sandbox = DockerSandbox(DockerSandboxConfig(user="1000:1000"))
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: "sha256:" + "a" * 64)
    return NativeCommandWorkspace(
        store, ledger, "task", sandbox, SimpleNamespace(execution_id="exec")
    )


def finished(code=0):
    return SandboxResult(
        exit_code=code,
        output="",
        backend="docker",
        execution_id="exec",
        managed_command_id="cmd",
        image_id="sha256:" + "a" * 64,
    )


def test_pinned_submodule_and_empty_gitlink_share_parent_private_view(native, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    from parallact_sandbox import ParallACTSandbox

    repo = native.repository
    upstream = repo / "modules/lib"
    upstream.mkdir(parents=True)
    storage = repo / ".git/modules/lib"
    storage.parent.mkdir()

    def git(root, *argv, data=None):
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=t@example.org",
                "-c",
                "core.autocrlf=false",
                *argv,
            ],
            cwd=root,
            input=data,
            capture_output=True,
            check=True,
        ).stdout.strip()

    git(upstream, "init", "-q", f"--separate-git-dir={storage}")
    (upstream / "pinned.txt").write_bytes(b"committed")
    (upstream / ".env").write_bytes(b"fixture secret")
    git(upstream, "add", ".")
    # Construct Git symlinks without requiring symlink privileges on Windows.
    outside = git(upstream, "hash-object", "-w", "--stdin", data=b"../../outside").decode()
    git(upstream, "update-index", "--add", "--cacheinfo", f"120000,{outside},unsafe-link")
    git(upstream, "commit", "-qm", "pinned tree")
    pin = git(upstream, "rev-parse", "HEAD").decode()
    (repo / ".gitmodules").write_bytes(
        b'[submodule "lib"]\n\tpath = modules/lib\n\turl = ./offline-lib\n'
    )
    git(repo, "add", ".gitmodules")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{pin},modules/lib")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{pin},e")
    git(repo, "commit", "-qm", "Record gitlinks")
    (repo / "modules/lib/pinned.txt").write_bytes(b"private dirty content")
    (repo / "untracked.txt").write_bytes(b"ordinary untracked")
    sandbox = ParallACTSandbox(
        dict(image="native:fixture", environment={}, frozen_links={}, volumes={}, files={}),
        repo.parent / "home",
    )
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: "sha256:" + "a" * 64)
    monkeypatch.setattr(sandbox, "_effective_user", lambda: "1000:1000")
    native.sandbox = sandbox
    view = native.prepare()
    assert (view / "pkg/a.go").is_file() and (
        view / "untracked.txt"
    ).read_bytes() == b"ordinary untracked"
    assert native.modules == {"e": pin, "modules/lib": pin} and native.unavailable == {"e": pin}
    assert (view / "e").is_dir() and not any((view / "modules/lib").iterdir())
    mounts = sandbox._sandbox_arguments(view)

    def snapshot(name):
        bindings = [x for x in mounts if f"target=/workspace/{name}," in x]
        (binding,) = bindings
        assert binding.endswith(",readonly")
        assert binding.replace("/workspace/", "/app/") in mounts
        return Path(binding.split("source=", 1)[1].split(",target=", 1)[0])

    lib = snapshot("modules/lib")
    assert (lib / "pinned.txt").read_bytes() == b"committed"
    assert not any(os.path.lexists(lib / p) for p in (".git", ".env", "unsafe-link"))
    assert not any(snapshot("e").iterdir())
    assert native.command_workdir("modules/lib") == "modules/lib"
    gateway = ToolContext(repo, sandbox)
    gateway.native_workspace = native
    from patchloop.tools.contracts import ToolContractError
    from patchloop.tools.execute import command_workdir

    with pytest.raises(ToolContractError) as caught:
        command_workdir(gateway, "e/nested")
    assert caught.value.failure.code == "submodule_unavailable" and pin in str(caught.value)
    for path in ("e", "e/file", "modules/lib/pinned.txt"):
        with pytest.raises(ValueError, match="submodule_read_only"):
            native.assert_parent_writes([path])
    # Even if something writes to the underlying empty placeholder, it has no file receipt.
    (view / "modules/lib/rogue.txt").write_bytes(b"attempt")
    assert native.capture("effect", "call", finished(), check_only=False) is None
    assert not (repo / "modules/lib/rogue.txt").exists()
    native.prepare()
    assert snapshot("modules/lib") == lib
    sibling = NativeCommandWorkspace(native.store, native.ledger, "sibling", sandbox, native.guard)
    sibling_view = sibling.prepare()
    assert sibling_view != view
    assert any(
        f"source={lib},target=/workspace/modules/lib,readonly" in mount
        for mount in sandbox._sandbox_arguments(sibling_view)
    )


def test_unmerged_gitlink_index_cannot_prepare(native):
    pin = native.ledger.git.revision(native.repository).head
    subprocess.run(
        ["git", "update-index", "--index-info"],
        cwd=native.repository,
        input=f"160000 {pin} 2\te\n".encode(),
        check=True,
    )
    with pytest.raises(ValueError, match="unresolved index stages: e"):
        native.prepare()


def test_gitlink_cannot_redirect_the_snapshot_to_an_unregistered_object_store(native):
    pin = native.ledger.git.revision(native.repository).head
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", f"160000,{pin},e"],
        cwd=native.repository,
        check=True,
    )
    module = native.repository / "e"
    module.mkdir()
    (module / ".git").write_text("gitdir: ../.git\n", encoding="ascii")
    view = native.prepare()
    assert native.unavailable == {"e": pin}
    assert not any((view / "e").iterdir())


def test_private_view_incremental_sync_and_preexisting_failures(
    native, monkeypatch, record_property
):
    calls = []
    copy = shutil.copy2

    def counted(src, dst):
        calls.append(src)
        return copy(src, dst)

    monkeypatch.setattr(shutil, "copy2", counted)
    started = time.perf_counter()
    view = native.prepare("pkg")
    record_property("first_prepare_ms", round((time.perf_counter() - started) * 1000, 1))
    record_property("first_copied_bytes", sum(path.stat().st_size for path in calls))
    assert calls and (view / ".env").read_bytes() == b""
    calls.clear()
    started = time.perf_counter()
    assert native.prepare() == view and calls == []
    record_property("second_prepare_ms", round((time.perf_counter() - started) * 1000, 1))
    record_property("second_copied_bytes", sum(path.stat().st_size for path in calls))
    (view / "pkg/a.go").write_bytes(b"failed run")
    (view / "artifact.txt").write_bytes(b"failed output")
    (view / ".gitignore").write_text("artifact.txt\n")
    assert native.capture("effect", "c", finished(1), check_only=False) is None
    native.prepare()
    assert (view / "pkg/a.go").read_bytes() == b"package a\n"
    assert not (view / "artifact.txt").exists()
    assert native.capture("effect", "c", finished(), check_only=False) is None
    (view / "pkg/a.go").write_bytes(b"polluted")
    with pytest.raises(ValueError, match="test modified source"):
        native.capture("effect", "c", finished(), check_only=True)
    assert (native.repository / "pkg/a.go").read_bytes() == b"package a\n"


def test_missing_private_view_blocks_commands_without_touching_worker(native, monkeypatch):
    context = ToolContext(native.repository, native.sandbox)
    context.command_execution_policy = "sandboxed_argv_v1"
    context.native_workspace_required = True
    context.ledger = SimpleNamespace(refresh=lambda: [], store=native.store, handle=native.handle)
    monkeypatch.setattr(
        native.sandbox, "execute", lambda *a, **kw: pytest.fail("ran on live source")
    )
    gateway = ToolGateway(
        context,
        [RunTestsTool(), RunCommandTool()],
        policy=ToolPolicy(frozenset({PermissionLevel.EXECUTE}), require_plan_for_mutations=False),
    )
    gateway.claim_validator = lambda task, call: True
    for tool, argv in (("run_tests", ["pytest"]), ("run_command", ["python", "-V"])):
        call = ToolCall(name=tool, arguments={"command": argv})
        result = gateway.execute_claimed("task", call, approval_consumed=True)
        assert not result.success and "private command execution unavailable" in result.output
    assert (native.repository / "pkg/a.go").read_bytes() == b"package a\n"


def test_capture_create_delete_mode_and_external_writer(native):
    view = native.prepare()
    (view / "pkg/a.go").unlink()
    (view / "new.go").write_bytes(b"new")
    if os.name != "nt":
        (view / "new.go").chmod(0o750)
    capture = native.capture("effect", "c", finished(), check_only=False)
    assert [(f.path, f.before, f.after.digest) for f in capture.files] == [
        ("new.go", None, file_state(view / "new.go").digest),
        ("pkg/a.go", file_state(native.repository / "pkg/a.go").digest, None),
    ]
    (native.repository / "new.go").write_bytes(b"user")
    with pytest.raises(ValueError, match="conflicts with current file"):
        native.select("effect", capture, [1, 2])
    assert (native.repository / "new.go").read_bytes() == b"user"
    assert (native.repository / "pkg/a.go").is_file()
    other = NativeCommandWorkspace(
        native.store, native.ledger, "other", native.sandbox, native.guard
    )
    with pytest.raises(ValueError, match="no sealed changes"):
        other.load(1)
    with pytest.raises(ValueError, match="supervised completion"):
        native.capture(
            "x", "c", finished().model_copy(update={"managed_command_id": None}), check_only=False
        )
    with pytest.raises(ValueError, match="different image"):
        native.capture(
            "x", "c", finished().model_copy(update={"image_id": "other"}), check_only=False
        )


def test_external_save_in_the_replacement_window_keeps_user_bytes(native, monkeypatch):
    view = native.prepare()
    (view / "pkg/a.go").write_bytes(b"formatted")
    captured = native.capture("format", "c", finished(), check_only=False)
    target = native.repository / "pkg/a.go"
    replace = os.replace

    def save_before_rename(source, destination):
        if source == target:
            target.write_bytes(b"user save")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", save_before_rename)
    with pytest.raises(WorkspaceConflict, match="external edit"):
        _install(native.repository, captured.files[0], native.root / "staging" / "0")
    assert target.read_bytes() == b"user save"
    assert (view / "pkg/a.go").read_bytes() == b"formatted"


def test_private_receipts_survive_an_unsuccessful_worktree_close(native):
    native.prepare()
    journal = native.root / "install.json"
    journal.write_text("{}")
    with (
        pytest.raises(WorkspaceConflict, match="must settle"),
        closing_native_workspace(native.store.path, native.task),
    ):
        pytest.fail("unsettled worktree was closed")
    journal.unlink()
    with (
        pytest.raises(OSError, match="dirty worktree"),
        closing_native_workspace(native.store.path, native.task),
    ):
        raise OSError("dirty worktree")
    assert native.view.is_dir()
    with closing_native_workspace(native.store.path, native.task):
        pass
    assert not native.root.exists()


def test_declared_formatter_paths_obey_edit_policy(native):
    assert declared_paths(["gofmt", "-w", "a.go"], [], "pkg") == ("pkg/a.go",)
    assert declared_paths(["python", "-c", "pass"], [], None) == ()
    for p in ("../x", ".git/config", ".env"):
        with pytest.raises(ValueError):
            declared_paths(["python"], [p], None)
    desc = ActionDescriptor(
        action="execute",
        tool_name="run_command",
        workspace_ref=str(native.repository),
        session_id="s",
        resources=(ResourceSelector(kind=ResourceKind.PATH, value="pkg/a.go"),),
        native_write_paths=("pkg/a.go",),
        arguments_fingerprint="a" * 64,
        side_effect=True,
        risk="high",
    )
    rule = PolicyRule(
        id="no-edits",
        source="project",
        workspace_ref=str(native.repository),
        action="edit",
        resource_kind="path",
        pattern="pkg/**",
        effect="deny",
        policy_version="1",
    )
    assert (
        PolicyEngine()
        .evaluate(desc, rules=(rule,), policy_version="1", config_version="1")
        .decision
        == "deny"
    )


def test_task_image_aliases_mask_the_same_private_source(native, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    from parallact_sandbox import ParallACTSandbox

    home = tmp_path / "command-home"
    sandbox = ParallACTSandbox(
        {
            "image": "native:fixture",
            "environment": {},
            "frozen_links": {},
            "volumes": {"/app/node_modules": "patchloop-parallact-deps-abc"},
            "files": {},
        },
        home,
    )
    monkeypatch.setattr(sandbox, "_effective_user", lambda: "1000:1000")
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: "sha256:" + "a" * 64)
    native.sandbox = sandbox
    view = native.prepare("pkg")
    args = sandbox._sandbox_arguments(view, "pkg")
    for alias in ("/app", "/workspace"):
        assert any(f"source={view},target={alias}," in arg for arg in args)
        assert any(f"target={alias}/.env," in arg and "readonly" in arg for arg in args)
    assert not any(f"source={native.repository}," in arg for arg in args)
    assert any("target=/app/node_modules,readonly" in arg for arg in args)


def test_renumbered_tuta_case_uses_the_pinned_image_and_base(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    from parallact_sandbox import ParallACTSandbox

    cache = tmp_path / "dependencies"
    (cache / "native-cache").mkdir(parents=True)
    (cache / "sqlite-package").mkdir()
    (cache / "sqlite-package" / "marker").write_bytes(b"compiled for this image")
    image = "sha256:" + "a" * 64
    base = "b" * 40
    prepared = dict(index=143, image=image, base=base, environment={}, frozen_links={},
                    volumes={}, files={}, repository=str(tmp_path / "work" / "repo"),
                    tuta_native_cache=str(cache))
    receipt = cache / "receipt.json"
    for data in ({"image": image}, {"image": image, "base": base}):
        receipt.write_text(json.dumps(data))
        sandbox = ParallACTSandbox(prepared, tmp_path / "home")
        assert sandbox.native_cache == cache / "native-cache"
        assert (sandbox.sqlite_package / "marker").read_bytes() == b"compiled for this image"
    for data in ({"image": "sha256:" + "f" * 64}, {"image": image, "base": "c" * 40}):
        receipt.write_text(json.dumps(data))
        with pytest.raises(ValueError, match="do not match"):
            ParallACTSandbox(prepared, tmp_path / "home")


def test_go_proxy_mount_is_read_only_and_scoped(native, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    from parallact_sandbox import ParallACTSandbox

    target = "/opt/parallact-go-proxy"
    volume = "patchloop-parallact-deps-abc"
    sandbox = ParallACTSandbox(dict(image="native:fixture", environment={"GOPROXY": "file://" + target},
                                    frozen_links={}, volumes={target: volume}, files={}), tmp_path / "home")
    monkeypatch.setattr(sandbox, "_effective_user", lambda: "1000:1000")
    monkeypatch.setattr(sandbox, "_resolve_image_id", lambda: "sha256:" + "a" * 64)
    native.sandbox = sandbox
    view = native.prepare()
    args = sandbox._sandbox_arguments(view)
    assert f"type=volume,source={volume},target={target},readonly,volume-nocopy" in args
    assert "GOPROXY=file://" + target in args
    sandbox.volumes = {"/opt/arbitrary": volume}
    with pytest.raises(ValueError, match="unexpected native dependency directory"):
        sandbox._sandbox_arguments(view)
    sandbox.volumes = {target: "unrelated-volume"}
    with pytest.raises(ValueError, match="unexpected native dependency volume"):
        sandbox._sandbox_arguments(view)
