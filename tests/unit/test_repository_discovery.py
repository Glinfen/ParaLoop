import json
import sys
from threading import Event

import pytest

from patchloop.domain import TaskExecutionConfig, ToolCall
from patchloop.intelligence import discovery
from patchloop.tools import ToolContext, ToolGateway
from patchloop.tools.base import ReadCancelled
from patchloop.tools.catalog import repository_tools


def gateway(root):
    context = ToolContext(root)
    context.code_understanding_profile = "portable_v1"
    context.tool_output_policy = "bounded_evidence_v2"
    return ToolGateway(context, repository_tools())


def call(gw, name, **arguments):
    result = gw.execute("discovery", ToolCall(name=name, arguments=arguments))
    assert result.success, result.output
    return json.loads(result.output)


def test_multilanguage_rg_search_and_scope(tmp_path):
    if discovery.ripgrep_path() is None:
        pytest.skip("ripgrep is not installed")
    for extension in ("py", "go", "rs", "ts"):
        (tmp_path / f"code.{extension}").write_text("needle42\nNeedle43\n", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "file.ts").write_text("needle42", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "private.ts").write_text("needle42", encoding="utf-8")
    gw = gateway(tmp_path)
    files = call(gw, "list_files")["rows"]
    assert len(files) == 5 and not any(".git" in row["text"] for row in files)
    result = call(gw, "search_text", query="needle42")
    assert len(result["rows"]) == 5
    assert result["source"]["backend"] == "ripgrep"
    assert not result["scan_incomplete"]
    result = call(gw, "search_text", query="needle[0-9]+", regex=True, pattern="**/*.ts")
    assert len(result["rows"]) == 3
    result = call(gw, "search_text", query="needle", path="code.go", case_sensitive=True)
    assert [r["line"] for r in result["rows"]] == [1]
    assert not call(gw, "search_text", query="absent")["rows"]
    assert call(gw, "search_text", query="needle", max_results=1)["scan_incomplete"]
    invalid = gw.execute(
        "discovery", ToolCall(name="search_text", arguments={"query": "[", "regex": True})
    )
    assert not invalid.success and "search_backend_failed" in invalid.output
    assert not gw.execute(
        "discovery", ToolCall(name="search_text", arguments={"query": "x", "path": "../"})
    ).success


def test_literal_fallback_keeps_regex_explicit(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "ripgrep_path", lambda: None)
    (tmp_path / "code.rs").write_text("needle", encoding="utf-8")
    gw = gateway(tmp_path)
    assert call(gw, "search_text", query="needle")["source"]["backend"] == "python_literal"
    assert len(call(gw, "list_files")["rows"]) == 1
    result = gw.execute(
        "discovery", ToolCall(name="search_text", arguments={"query": "needle", "regex": True})
    )
    assert not result.success and "regex_backend_unavailable" in result.output


def test_rg_cancellation_timeout_and_output_bound(tmp_path, monkeypatch):
    # Exercise real subprocess lifecycle with Python standing in for a stalled/verbose rg.
    original = discovery.subprocess.Popen

    def launch(argv, **kwargs):
        return original([sys.executable, "-c", argv[-1]], **kwargs)

    monkeypatch.setattr(discovery.subprocess, "Popen", launch)
    with pytest.raises(discovery.DiscoveryError, match="search_timeout"):
        discovery.run_rg(
            "rg",
            ["import time; time.sleep(10)"],
            root=tmp_path,
            check_cancelled=lambda: None,
            timeout=0.03,
        )
    event = Event()
    context = ToolContext(tmp_path)
    context.cancellation = event
    event.set()
    with pytest.raises(ReadCancelled):
        discovery.run_rg(
            "rg",
            ["import time; time.sleep(10)"],
            root=tmp_path,
            check_cancelled=context.check_cancelled,
        )
    result = discovery.run_rg(
        "rg",
        ["print('line\\n' * 20000)"],
        root=tmp_path,
        check_cancelled=lambda: None,
        max_bytes=100,
    )
    assert result.incomplete and len(result.output.encode()) <= 101


def test_new_defaults_and_explicit_python_opt_in():
    from patchloop.cli import _all_tools
    from patchloop.evaluation.coding import _coding_tools

    old = TaskExecutionConfig.model_validate({})
    new = TaskExecutionConfig.for_new_task()
    assert old.code_understanding_profile == "legacy_v1" and old.python_code_intelligence
    assert "code_understanding_profile" not in old.model_dump()
    assert "python_code_intelligence" not in old.model_dump()
    assert new.code_understanding_profile == "portable_v1" and not new.python_code_intelligence
    for factory in (_all_tools, _coding_tools):
        assert "search_code" not in {tool.name for tool in factory()}
        assert "navigate_python" not in {tool.name for tool in factory()}
        assert {"search_code", "navigate_python"} <= {
            tool.name for tool in factory(python_index=True, jedi_navigation=True)
        }


def test_portable_read_respects_requested_body_limit_without_python_ast(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "patchloop.intelligence.index.python_scopes", lambda *args: pytest.fail("AST enabled")
    )
    (tmp_path / "large.py").write_text(
        "# " + "x" * 58 + "\n" + ("# " + "y" * 58 + "\n") * 99, encoding="utf-8"
    )
    gw = gateway(tmp_path)
    gw.context.python_code_intelligence = False
    page = call(gw, "read_file", path="large.py", max_chars=10000)
    assert len(page["rows"]) == 100
    assert sum(len(row["text"]) for row in page["rows"]) > 4000
    assert not page["display_omitted"]
    assert "code_scopes" not in page["source"]
