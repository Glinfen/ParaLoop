"""The local map stays bounded and labels heuristic relations."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from patchloop.domain import ToolCall
from patchloop.intelligence.index import RepositoryIndexer
from patchloop.intelligence.repo_map import build_repo_map
from patchloop.intelligence.search import RepositorySearch
from patchloop.tools.base import ToolContext
from patchloop.tools.gateway import ToolGateway
from patchloop.tools.intelligence import ExperimentSearchCodeTool, GetRepoMapTool


def test_repo_map_scope_budget_and_orientation(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "widget.py").write_text("def widget():\n    return 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_widget.py").write_text(
        "from src.widget import widget\n\ndef test_widget():\n    assert widget() == 1\n",
        encoding="utf-8",
    )
    snapshot = RepositoryIndexer(tmp_path).build()
    search = RepositorySearch(tmp_path, snapshot)
    first = build_repo_map(snapshot, search, "widget", "fixed", budget_tokens=2000)
    second = build_repo_map(snapshot, search, "widget", "fixed", budget_tokens=2000)
    assert first == second
    assert first.entries
    assert first.orientation_only is False
    assert any(entry.signature for entry in first.entries)
    assert all(entry.source for entry in first.entries)

    scoped = build_repo_map(snapshot, search, "widget", "fixed", path="src")
    assert all(entry.path.startswith("src/") for entry in scoped.entries)
    orientation = build_repo_map(snapshot, search, "totallyunmatched", "fixed")
    assert orientation.orientation_only
    assert orientation.entries[0].source == "path_orientation"
    with pytest.raises(ValueError, match="budget insufficient"):
        build_repo_map(snapshot, search, "widget", "fixed", budget_tokens=1)
    with pytest.raises(ValueError, match="relative"):
        build_repo_map(snapshot, search, "widget", "fixed", path="../outside")


def test_map_tool_runs_through_gateway_and_limits_calls(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "widget.py").write_text("def widget():\n    return 1\n", encoding="utf-8")
    search_tool = ExperimentSearchCodeTool(tmp_path / "private-index", "fixed-corpus")
    map_tool = GetRepoMapTool(search_tool, lambda _context: ("widget.py",))
    gateway = ToolGateway(ToolContext(repository), [search_tool, map_tool])
    for index in range(2):
        result = gateway.execute(
            "fixture",
            ToolCall(id=f"map-{index}", name="get_repo_map", arguments={"query": "widget"}),
        )
        assert result.success
        assert "widget.py" in result.output
    rejected = gateway.execute(
        "fixture", ToolCall(id="map-3", name="get_repo_map", arguments={"query": "widget"})
    )
    assert not rejected.success


def test_experiment_search_rejects_changed_content_with_same_mtime(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    source = repository / "widget.py"
    source.write_text("def widget():\n    return 1\n", encoding="utf-8")
    tool = ExperimentSearchCodeTool(tmp_path / "private-index", "fixed-corpus")
    gateway = ToolGateway(ToolContext(repository), [tool])

    def call(label: str):
        return gateway.execute(
            "fixture", ToolCall(id=label, name="search_code", arguments={"query": "widget"})
        )

    assert call("first").success
    stat = source.stat()
    source.write_text("def widget():\n    return 2\n", encoding="utf-8")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = call("stale")
    assert not result.success
    assert "stale" in result.output
