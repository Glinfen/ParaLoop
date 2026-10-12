import builtins
import json
import subprocess
from pathlib import Path

import pytest

from patchloop.domain import TaskExecutionConfig, ToolCall
from patchloop.execution.policy import PolicyRule
from patchloop.intelligence import jedi_navigation as navigation
from patchloop.intelligence.jedi_navigation import Query, probe
from patchloop.tools import NavigatePythonTool, ReadFileTool, ToolContext, ToolGateway, ToolPolicy


def source(root):
    (root / "main.py").write_text("from lib import work as go\ngo()\n", encoding="utf-8")
    (root / "lib.py").write_text("def work(): pass\n", encoding="utf-8")
    return Query(path="main.py", line=2, column=0)


@pytest.mark.parametrize("version", ["legacy_v1", "recovery_v1"])
def test_navigation_gateway_fresh_results_and_readback(tmp_path, version):
    query = source(tmp_path)
    context = ToolContext(tmp_path)
    context.tool_contract_version = version
    gateway = ToolGateway(context, [NavigatePythonTool(), ReadFileTool()])
    call = ToolCall(id="nav", name="navigate_python", arguments=query.model_dump())
    first = gateway.execute("task", call)
    assert first.success, first.output
    assert json.loads(first.output)["candidates"][0]["line"] == 1
    assert context.recent_paths == []  # A candidate is not a completed source read.
    (tmp_path / "lib.py").write_text("# changed\n\ndef work(): pass\n", encoding="utf-8")
    second = gateway.execute("task", call.model_copy(update={"id": "nav2"}))
    assert second.success, second.output
    target = json.loads(second.output)["candidates"][0]
    assert target["line"] == 3
    assert target["source_sha256"] != json.loads(first.output)["candidates"][0]["source_sha256"]
    read = gateway.execute(
        "task", ToolCall(id="read", name="read_file", arguments={"path": target["path"]})
    )
    assert read.success and "def work" in read.output


@pytest.mark.parametrize("version", ["legacy_v1", "recovery_v1"])
def test_navigation_indirect_file_deny_prevents_worker(tmp_path, monkeypatch, version):
    query = source(tmp_path)
    context = ToolContext(tmp_path)
    context.tool_contract_version = version
    policy = ToolPolicy(policy_extension=True)
    policy.contract_version = version
    policy.rules = (
        PolicyRule(
            id="deny-import",
            source="project",
            workspace_ref=str(context.repository),
            action="read",
            resource_kind="path",
            pattern="lib.py",
            effect="deny",
            policy_version=policy.version,
        ),
    )
    monkeypatch.setattr(
        "patchloop.tools.navigation.probe", lambda *a, **kw: pytest.fail("worker started")
    )
    result = ToolGateway(context, [NavigatePythonTool()], policy=policy).execute(
        "task", ToolCall(id="nav", name="navigate_python", arguments=query.model_dump())
    )
    assert not result.success
    assert result.error_kind.value == (
        "path_denied" if version == "recovery_v1" else "permission_denied"
    )


@pytest.mark.parametrize("mutation", ["edit", "delete", "add"])
def test_changed_import_or_source_set_discards_results(tmp_path, monkeypatch, mutation):
    query = source(tmp_path)
    temporary = []

    def complete(*args, **kwargs):
        data = json.loads(kwargs["input"])
        temporary.append(Path(data["root"]).parent)
        if mutation == "edit":
            (tmp_path / "lib.py").write_text("work = None\n", encoding="utf-8")
        elif mutation == "delete":
            (tmp_path / "lib.py").unlink()
        else:
            (tmp_path / "new.py").write_text("a = 1\n", encoding="utf-8")
        return subprocess.CompletedProcess(
            args[0], 0, json.dumps({"status": "ok", "candidates": []})
        )

    monkeypatch.setattr(subprocess, "run", complete)
    result = probe(tmp_path, query)
    assert result["status"] == "source_changed" and result["candidates"] == []
    assert all(not p.exists() for p in temporary)


def test_snapshot_excludes_hidden_and_non_python_and_cleans_timeout(tmp_path, monkeypatch):
    query = source(tmp_path)
    (tmp_path / ".secret").mkdir()
    (tmp_path / ".secret" / "secret.py").write_text("secret = 1\n")
    (tmp_path / "credential.txt").write_text("not copied")
    temporary = []

    def expire(*args, **kwargs):
        data = json.loads(kwargs["input"])
        snapshot = Path(data["root"])
        temporary.append(snapshot.parent)
        assert {p.name for p in snapshot.iterdir()} == {"main.py", "lib.py"}
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", expire)
    result = probe(tmp_path, query)
    assert result["status"] == "timeout"
    assert all(not p.exists() for p in temporary)


@pytest.mark.parametrize("limit", ["MAX_FILES", "MAX_FILE_BYTES", "MAX_TOTAL_BYTES", "MAX_ENTRIES"])
def test_source_resource_limits_never_invoke_worker(tmp_path, monkeypatch, limit):
    query = source(tmp_path)
    monkeypatch.setattr(navigation, limit, 1)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("worker started"))
    assert probe(tmp_path, query)["status"] == "resource_limit"


def test_output_is_bounded_complete_json(tmp_path, monkeypatch):
    query = source(tmp_path)
    raw = {"status": "ok", "candidates": [{"path": "a" * 500} for _ in range(20)]}
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, json.dumps(raw))
    )
    result = probe(tmp_path, query)
    assert len(json.dumps(result, ensure_ascii=False)) <= navigation.MAX_OUTPUT_CHARS
    assert 0 < result["omitted_count"] < 20
    assert result["complete"] is False


def test_missing_dependency_is_explicit(monkeypatch, tmp_path):
    real_import = builtins.__import__

    def missing(name, *args, **kwargs):
        if name == "jedi":
            raise ImportError("uninstalled")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing)
    result = navigation.worker(tmp_path, Query(path="main.py", line=1, column=0), str(tmp_path))
    assert result["status"] == "unsupported"


@pytest.mark.parametrize("status", ["unsupported", "timeout", "resource_limit", "source_changed"])
def test_navigation_failures_do_not_block_read_fallback(tmp_path, monkeypatch, status):
    query = source(tmp_path)
    monkeypatch.setattr(
        "patchloop.tools.navigation.probe",
        lambda *a, **kw: {
            "status": status,
            "reason": status,
            "hint": "Use read_file",
            "candidates": [],
            "omitted_count": 0,
            "elapsed_seconds": 0,
        },
    )
    context = ToolContext(tmp_path)
    context.tool_contract_version = "recovery_v1"
    gateway = ToolGateway(context, [NavigatePythonTool(), ReadFileTool()])
    result = gateway.execute(
        "task", ToolCall(id="nav", name="navigate_python", arguments=query.model_dump())
    )
    assert not result.success and result.failure is not None
    assert status in result.output and "read_file" in result.output
    fallback = gateway.execute(
        "task", ToolCall(id="read", name="read_file", arguments={"path": "lib.py"})
    )
    assert fallback.success


def test_navigation_config_is_frozen_and_opt_in():
    assert "python_navigation" not in TaskExecutionConfig().model_dump()
    selected = TaskExecutionConfig(python_navigation="jedi_v1")
    assert TaskExecutionConfig.model_validate_json(selected.model_dump_json()) == selected
    with pytest.raises(ValueError, match="frozen"):
        selected.python_navigation = "disabled"
    with pytest.raises(ValueError, match="bounded exploration"):
        TaskExecutionConfig(python_navigation="jedi_v1", exploration_policy="bounded_v1")


def test_linked_sources_are_not_in_snapshot(tmp_path):
    query = source(tmp_path)
    try:
        (tmp_path / "linked.py").symlink_to(tmp_path / "lib.py")
    except OSError:
        pytest.skip("symlink creation unavailable")
    assert navigation.source_paths(tmp_path) == ("lib.py", "main.py")
    result = probe(tmp_path, query.model_copy(update={"path": "linked.py"}))
    assert result["status"] == "error" and not result["candidates"]


@pytest.mark.parametrize("field,value", [("line", True), ("line", 10**30), ("column", 10**30)])
def test_cursor_input_rejects_non_integer_or_unbounded_values(field, value):
    with pytest.raises(ValueError):
        Query.model_validate({"path": "main.py", "line": 1, "column": 0, field: value})


def test_gateway_resource_limit_is_explicit_without_worker(tmp_path, monkeypatch):
    query = source(tmp_path)
    monkeypatch.setattr(navigation, "MAX_FILES", 1)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("worker started"))
    gateway = ToolGateway(ToolContext(tmp_path), [NavigatePythonTool()])
    result = gateway.execute(
        "task", ToolCall(id="nav", name="navigate_python", arguments=query.model_dump())
    )
    assert not result.success
    assert json.loads(result.output)["status"] == "resource_limit"
