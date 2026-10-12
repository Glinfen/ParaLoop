import pytest

from benchmarks.jedi_production_smoke import run_case
from patchloop.domain import ToolCall
from patchloop.providers import FakeProvider, ModelResponse


@pytest.mark.parametrize("case", ["alias_and_references", "resource_limit_fallback"])
def test_smoke_checks_real_navigation_and_fallback(tmp_path, case):
    calls = [
        ("read_file", {"path": "main.py"}),
        ("navigate_python", {"path": "main.py", "line": 2, "column": 9}),
    ]
    if case == "alias_and_references":
        calls += [
            ("read_file", {"path": "lib.py"}),
            (
                "navigate_python",
                {"path": "lib.py", "line": 1, "column": 4, "operation": "references"},
            ),
            ("read_file", {"path": "caller.py"}),
        ]
    else:
        calls += [
            ("search_text", {"query": "def work", "pattern": "lib.py"}),
            ("read_file", {"path": "lib.py"}),
        ]
    provider = FakeProvider(
        [
            ModelResponse(tool_calls=[ToolCall(id=f"c{i}", name=name, arguments=arguments)])
            for i, (name, arguments) in enumerate(calls)
        ]
        + [ModelResponse(content="answer=23; JEDI-LIVE-4927; lib.py:1")]
    )
    check = run_case(tmp_path / case, case, None, provider)
    assert check["passed"], check
