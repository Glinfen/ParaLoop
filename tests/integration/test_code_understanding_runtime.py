import json

import pytest
from typer.testing import CliRunner

from patchloop.context.tool_batch import bound_tool_batch, rebound_tool_batch
from patchloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskStatus, ToolCall
from patchloop.persistence import SQLiteStore
from patchloop.providers import FakeProvider, ModelResponse
from patchloop.providers.contracts import ProviderError, ProviderErrorKind
from patchloop.runtime import AgentRuntime
from patchloop.security import SecretRedactor
from patchloop.tools import ToolContext, ToolGateway
from patchloop.tools.catalog import repository_tools
from tests.support.layered_harness_fixtures import fixture_binding
from tests.support.multilingual_repository import skip_without_code_index, write_mixed_repository


def setup(tmp_path, responses, *, provider=None):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    store = SQLiteStore(tmp_path / "state.db")
    provider = provider or FakeProvider(responses)
    provider.binding = fixture_binding()
    task = Task(
        goal="Inspect model.go and explain the relevant condition.",
        repository=str(repo),
        execution=TaskExecutionConfig.for_new_task(project_instructions="Follow the user scope."),
        budget=TaskBudget.for_new_task(max_context_tokens=24000, max_steps=5, max_cost_usd=None),
    )
    gateway = ToolGateway(ToolContext(repo), repository_tools())
    return AgentRuntime(provider, gateway, state_store=store), task, provider, store, repo


def test_actual_model_input_has_compact_source_and_project_instructions(tmp_path, monkeypatch):
    read = ToolCall(
        id="read",
        name="read_file",
        arguments={"path": "model.go", "start_line": 2321, "end_line": 2475},
    )
    runtime, task, provider, store, repo = setup(
        tmp_path,
        [
            ModelResponse(tool_calls=[read]),
            ModelResponse(content="Verified model.go:2436."),
        ],
    )
    (repo / "AGENTS.md").write_text("Use vp test run tests/app-router.test.ts", encoding="utf-8")
    lines = [""] * 2320 + ["\tvalue = observed" for _ in range(155)]
    lines[2435] = (
        "\tif m.Screen == ScreenDependencyTree && m.Selection.Preset != model.PresetCustom {"
    )
    (repo / "model.go").write_text("\n".join(lines), encoding="utf-8")
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    first, second = provider.requests[0][0], provider.requests[1][0]
    project = next(m for m in first if m.content.startswith("PATCHLOOP_REPOSITORY_INSTRUCTIONS_V1"))
    assert project.role == "user" and "vp test run" in project.content
    assert any("Follow the user scope." in m.content for m in first if m.role == "system")
    assert first == second[: len(first)]
    page = json.loads(next(m.content for m in second if m.tool_call_id == "read"))
    assert isinstance(page["output"], str)
    assert "2436: \tif m.Screen == ScreenDependencyTree" in page["output"]
    assert page["visible_range"]["end_line"] >= 2436
    saved = store.get_checkpoint(task.id)
    assert any(m.content == project.content for m in saved.messages)
    assert not (repo / ".patchloop" / "repository-index.json").exists()


def test_resume_keeps_initial_document_and_new_task_reloads(tmp_path):
    class Offline(FakeProvider):
        def complete(self, messages, tools):
            self.requests.append((list(messages), list(tools)))
            raise ProviderError(ProviderErrorKind.CONNECTION, "offline", request_sent=False)

    runtime, task, _provider, store, repo = setup(tmp_path, [], provider=Offline([]))
    (repo / "AGENTS.md").write_text("ORIGINAL_COMMAND: vp test run", encoding="utf-8")
    result = runtime.run(task)
    assert result.runtime_condition.value == "paused"
    checkpoint = store.get_checkpoint(task.id)
    (repo / "AGENTS.md").write_text("CHANGED_COMMAND: vp test changed", encoding="utf-8")
    resumed_provider = FakeProvider([ModelResponse(content="Repository instructions inspected.")])
    resumed_provider.binding = fixture_binding()
    resumed = AgentRuntime(
        resumed_provider, ToolGateway(ToolContext(repo), repository_tools()), state_store=store
    )
    result = resumed.resume(store.get_task(task.id), checkpoint)
    assert result.status is TaskStatus.COMPLETED, result.error
    input_text = "\n".join(m.content for m in resumed_provider.requests[0][0])
    assert "ORIGINAL_COMMAND" in input_text and "CHANGED_COMMAND" not in input_text
    next_runtime, next_task, next_provider, _, _ = setup(tmp_path, [ModelResponse(content="Done.")])
    assert next_runtime.run(next_task).status is TaskStatus.COMPLETED
    assert any("CHANGED_COMMAND" in m.content for m in next_provider.requests[0][0])


def test_partial_unicode_read_and_rebudget_cursor(tmp_path):
    repo = tmp_path
    (repo / "large.txt").write_text("first\n" + "汉字" * 1000 + "\nlast", encoding="utf-8")
    context = ToolContext(repo)
    context.code_understanding_profile = "portable_v1"
    context.tool_output_policy = "bounded_evidence_v2"
    context.python_code_intelligence = False
    gw = ToolGateway(context, repository_tools())
    call = ToolCall(
        name="read_file",
        arguments={"path": "large.txt", "start_line": 2, "start_offset": 400, "max_chars": 1200},
    )
    result = gw.execute("task", call)
    assert result.success
    original = result.output
    messages = bound_tool_batch(
        "task",
        [result],
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_output_policy="bounded_evidence_v2",
    )
    page = json.loads(messages[0].content)
    assert page["visible_range"]["start_offset"] == 400
    assert page["next_read"]["start_offset"] == 1400
    assert "last" not in page["output"]
    smaller = rebound_tool_batch(messages, per_tool_chars=1400, fits=lambda _: True)
    small = json.loads(smaller[0].content)
    assert small["visible_range"] is None
    assert small["next_read"] == {"path": "large.txt", "start_line": 2, "start_offset": 400}
    assert rebound_tool_batch(smaller, per_tool_chars=1400, fits=lambda _: True) == smaller
    assert result.output == original
    continuation = gw.execute("task", ToolCall(name="read_file", arguments=page["next_read"]))
    assert continuation.success
    rows = json.loads(continuation.output)["rows"]
    assert rows[0]["start_offset"] == 1400 and rows[-1]["text"] == "last"


def test_large_project_document_fits_small_window(tmp_path):
    from patchloop.context.engine import ContextEngine

    runtime, task, provider, _store, repo = setup(tmp_path, [ModelResponse(content="Done.")])
    task.budget = task.budget.model_copy(update={"max_context_tokens": 5000})
    (repo / "AGENTS.md").write_text("Use vp test run.\n" + "项目约定。" * 10000, encoding="utf-8")
    result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.error
    messages, tools = provider.requests[0]
    assert ContextEngine.estimate_messages(messages) + ContextEngine.estimate_tools(tools) <= 5000
    project = next(
        m for m in messages if m.content.startswith("PATCHLOOP_REPOSITORY_INSTRUCTIONS_V1")
    )
    assert json.loads(project.content.split("\n", 1)[1])["truncated"]


def test_batched_reads_shrink_to_contiguous_truthful_prefixes(tmp_path):
    context = ToolContext(tmp_path)
    context.code_understanding_profile = "portable_v1"
    context.tool_output_policy = "bounded_evidence_v2"
    gw = ToolGateway(context, repository_tools())
    results = []
    for name in ("one.rs", "two.ts"):
        (tmp_path / name).write_text(
            "\n".join(f"value_{n} = observed" for n in range(150)), encoding="utf-8"
        )
        results.append(gw.execute("task", ToolCall(name="read_file", arguments={"path": name})))
    messages = bound_tool_batch(
        "task",
        results,
        per_tool_chars=4000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_output_policy="bounded_evidence_v2",
    )
    smaller = rebound_tool_batch(messages, per_tool_chars=1800, fits=lambda _: True)
    for message in smaller:
        page = json.loads(message.content)
        numbers = [int(line.split(":", 1)[0]) for line in page["output"].splitlines()]
        assert numbers == list(range(1, len(numbers) + 1))
        assert page["next_read"]["start_line"] == len(numbers) + 1
        assert page["display_omitted"]


def test_compact_read_keeps_verified_fragment_provenance_after_rebudget(tmp_path):
    from patchloop.context.fragments import build_catalog, freeze_fragment_sources
    from patchloop.providers.base import ModelMessage
    from tests.support.compaction_fidelity_fixtures import history

    (tmp_path / "source.go").write_text(
        "\n".join(f"observed_{i}" for i in range(200)), encoding="utf-8"
    )
    context = ToolContext(tmp_path)
    context.code_understanding_profile = "portable_v1"
    context.tool_output_policy = "bounded_evidence_v2"
    gw = ToolGateway(context, repository_tools())
    result = gw.execute(
        "task", ToolCall(id="read", name="read_file", arguments={"path": "source.go"})
    )
    entry = history(result.model_dump_json(), call_id="read")
    messages = bound_tool_batch(
        "task",
        [result],
        per_tool_chars=1800,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        tool_output_policy="bounded_evidence_v2",
    )
    for limit in (1800, 1200):
        messages = rebound_tool_batch(messages, per_tool_chars=limit, fits=lambda _: True)
        page = json.loads(messages[0].content)
        page["history_ref"] = entry.ref
        message = ModelMessage(role="tool", tool_call_id="read", content=json.dumps(page))
        sources = freeze_fragment_sources([message], [entry], task_id="task")
        assert sources and all(s.history_refs == [entry.ref] for s in sources)
        assert all(s.origin["path"] == "source.go" for s in sources)
        catalog, fragments = build_catalog("task", sources)
        assert catalog.entries and fragments
        assert "observed_199" not in "".join(s.visible_text for s in sources)
        page["output"] = page["output"].replace("observed_0", "invented_0")
        tampered = message.model_copy(update={"content": json.dumps(page)})
        with pytest.raises(ValueError, match="visible observation changed"):
            freeze_fragment_sources([tampered], [entry], task_id="task")


@pytest.mark.parametrize("entry", ["run", "session"])
@pytest.mark.parametrize("python_index", [False, True])
def test_cli_and_session_preserve_python_opt_in(tmp_path, monkeypatch, entry, python_index):
    from patchloop.cli import _session_runtime_service, _workspace_services, app

    provider = FakeProvider([ModelResponse(content="Done.")])
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)
    runner = CliRunner()
    if entry == "run":
        args = ["run", "Inspect files", "--repo", str(tmp_path)]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        assert created.exit_code == 0, created.output
        args = [*prefix, "start", json.loads(created.stdout)["id"], "Inspect files"]
    if python_index:
        args.append("--python-index")
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    task = SQLiteStore(tmp_path / ".patchloop/patchloop.db").get_task(
        json.loads(result.stdout)["id"]
    )
    assert task.execution.python_code_intelligence is python_index
    assert ("search_code" in {t.name for t in provider.requests[0][1]}) is python_index
    restored = _session_runtime_service(
        _workspace_services(tmp_path), task, provider=FakeProvider([])
    )
    assert (
        "search_code" in {t.name for t in restored.runtime.gateway.specifications()}
    ) is python_index


@pytest.mark.parametrize(
    ("entry", "symbol", "source_path"),
    [
        ("run", "calc.Calculator.Divide", "calc/divide.go"),
        ("session", "web/components/Receipt::ReceiptPanel", "web/components/Receipt.tsx"),
    ],
)
def test_multilingual_cli_resume_reads_reported_location(
    tmp_path, monkeypatch, entry, symbol, source_path
):
    from patchloop.cli import app

    skip_without_code_index()
    write_mixed_repository(tmp_path)

    class Offline(FakeProvider):
        def complete(self, messages, tools):
            self.requests.append((list(messages), list(tools)))
            raise ProviderError(ProviderErrorKind.CONNECTION, "offline", request_sent=False)

    offline = Offline([])
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: offline)
    runner = CliRunner()
    if entry == "run":
        start = ["run", "Locate a definition", "--repo", str(tmp_path), "--code-index"]
    else:
        prefix = ["session", "--repo", str(tmp_path)]
        created = runner.invoke(app, [*prefix, "create"])
        assert created.exit_code == 0, created.output
        session_id = json.loads(created.stdout)["id"]
        start = [
            *prefix,
            "start",
            session_id,
            "Locate a definition",
            "--code-index",
            "--python-index",
        ]
    paused = runner.invoke(app, start)
    assert offline.requests, paused.output
    task_id = json.loads(paused.stdout)["id"]
    store = SQLiteStore(tmp_path / ".patchloop" / "patchloop.db")
    task = store.get_task(task_id)
    assert task.runtime_condition.value == "paused"
    assert task.execution.multilingual_code_index
    assert task.execution.python_code_intelligence is (entry == "session")
    initial_description = [
        spec.description for spec in offline.requests[0][1] if spec.name == "search_code"
    ]
    assert len(initial_description) == 1 and "TypeScript" in initial_description[0]

    def messages_for(call_id):
        messages = provider.requests[-1][0]
        return json.loads(
            next(message.content for message in messages if message.tool_call_id == call_id)
        )["output"]

    def replies():
        yield ModelResponse(
            tool_calls=[
                ToolCall(
                    id="find-definition",
                    name="search_code",
                    arguments={"query": symbol, "max_results": 1},
                )
            ]
        )
        hit = messages_for("find-definition")[0]
        assert (hit["symbol"], hit["path"]) == (symbol, source_path)
        arguments = {key: hit[key] for key in ("path", "start_line", "end_line")}
        yield ModelResponse(
            tool_calls=[ToolCall(id="read-definition", name="read_file", arguments=arguments)]
        )
        lines = (tmp_path / source_path).read_text(encoding="utf-8").splitlines()
        visible = messages_for("read-definition")
        start_line, end_line = hit["start_line"], hit["end_line"]
        for number in range(start_line, end_line + 1):
            assert f"{number}: {lines[number - 1]}" in visible
        yield ModelResponse(content="Located and read the definition.")

    provider = FakeProvider(replies())
    monkeypatch.setattr("patchloop.cli._provider_from_env", lambda: provider)
    if entry == "run":
        resume = ["resume", task_id, "--repo", str(tmp_path)]
    else:
        resume = [*prefix, "resume", session_id]
    resumed = runner.invoke(app, resume)
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    assert [
        spec.description for spec in provider.requests[0][1] if spec.name == "search_code"
    ] == initial_description
    assert store.get_task(task_id).status is TaskStatus.COMPLETED
