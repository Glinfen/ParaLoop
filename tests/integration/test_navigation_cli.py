import json

import pytest
from typer.testing import CliRunner

from patchloop.cli import _all_tools, _session_runtime_service, _workspace_services, app
from patchloop.domain import ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse


@pytest.mark.parametrize("entry", ["run", "session"])
def test_opt_in_navigation_flows_through_cli_and_restored_service(tmp_path, monkeypatch, entry):
    (tmp_path / "main.py").write_text("from lib import work as go\ngo()\n", encoding="utf-8")
    (tmp_path / "lib.py").write_text("def work(): pass\n", encoding="utf-8")
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="nav",
                        name="navigate_python",
                        arguments={
                            "path": "main.py",
                            "line": 2,
                            "column": 0,
                        },
                    )
                ]
            ),
            ModelResponse(
                tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "lib.py"})]
            ),
            ModelResponse(content="Definition verified in lib.py:1"),
        ]
    )
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)
    runner = CliRunner()
    if entry == "run":
        args = ["run", "Locate and read work", "--repo", str(tmp_path)]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        assert created.exit_code == 0, created.output
        args = [*prefix, "start", json.loads(created.stdout)["id"], "Locate and read work"]
    result = runner.invoke(app, [*args, "--jedi-navigation"])
    assert result.exit_code == 0, result.output
    task = SQLiteStore(tmp_path / ".patchloop/patchloop.db").get_task(
        json.loads(result.stdout)["id"]
    )
    assert task.execution.python_navigation == "jedi_v1"
    assert task.status.value == "completed"
    assert task.report.tool_calls == 2 and task.report.failed_tool_calls == 0
    nav = next(m for m in provider.requests[1][0] if m.role == "tool" and m.tool_call_id == "nav")
    assert "lib.py" in nav.content
    restored = _session_runtime_service(
        _workspace_services(tmp_path), task, provider=FakeProvider([])
    )
    assert any(t.name == "navigate_python" for t in restored.runtime.gateway.specifications())
    assert not any(t.name == "navigate_python" for t in _all_tools())
