import json

import pytest

from patchloop.agent_loop.lifecycle import repository_instruction_message
from patchloop.context.engine import ContextEngine
from patchloop.domain import Task, TaskExecutionConfig
from patchloop.execution.policy import PolicyRule
from patchloop.intelligence.instructions import load_repository_instructions
from patchloop.security import SecretRedactor
from patchloop.tools import ToolContext, ToolGateway, ToolPolicy
from patchloop.tools.readonly import ReadFileTool


def load(root, **kwargs):
    return load_repository_instructions(
        root,
        authorize=kwargs.pop("authorize", lambda _: "allow"),
        redactor=SecretRedactor(),
        max_units=kwargs.pop("max_units", 8192),
        **kwargs,
    )


def payload(message):
    return json.loads(message.content.split("\n", 1)[1])


def test_document_priority_redaction_and_utf8_budget(tmp_path):
    assert load(tmp_path) is None
    (tmp_path / "AGENTS.md").write_text(
        "Use vp test run tests/app-router.test.ts", encoding="utf-8"
    )
    assert "vp test run" in load(tmp_path).content
    (tmp_path / "AGENTS.override.md").write_text(
        'API_KEY="abcdef1234567890"\n' + "按项目约定验证。" * 20000, encoding="utf-8"
    )
    message = load(tmp_path, max_units=512)
    value = payload(message)
    assert value["source"] == "AGENTS.override.md"
    assert value["status"] == "loaded" and value["truncated"]
    assert "abcdef1234567890" not in message.content
    assert "vp test run" not in message.content
    assert ContextEngine.estimate_message(message) <= 512
    assert value["captured_bytes"] <= 32768
    assert "�" not in value["content"]


@pytest.mark.parametrize("effect,expected", [("deny", "deny"), ("ask", "require_approval")])
def test_loader_uses_read_policy_without_requesting_approval(tmp_path, effect, expected):
    (tmp_path / "AGENTS.md").write_text("PRIVATE_PROJECT_INSTRUCTIONS", encoding="utf-8")
    rule = PolicyRule(
        id="instructions",
        source="user",
        workspace_ref=str(tmp_path.resolve()),
        action="read",
        resource_kind="path",
        pattern="AGENTS.md",
        effect=effect,
        policy_version="test",
    )
    policy = ToolPolicy(rules=(rule,), approval_handler=lambda _: pytest.fail("approval consumed"))
    policy.rules = (rule.model_copy(update={"policy_version": policy.version}),)
    gateway = ToolGateway(ToolContext(tmp_path), [ReadFileTool()], policy=policy)
    task = Task(
        goal="Fix the bug", repository=str(tmp_path), execution=TaskExecutionConfig.for_new_task()
    )
    message = repository_instruction_message(task, gateway, [])
    assert payload(message)["status"] == expected
    assert "PRIVATE_PROJECT_INSTRUCTIONS" not in message.content
    gateway.policy = ToolPolicy(frozenset())
    assert payload(repository_instruction_message(task, gateway, []))["status"] == "deny"


def test_invalid_utf8_does_not_fall_through_to_other_file(tmp_path):
    (tmp_path / "AGENTS.md").write_text("fallback", encoding="utf-8")
    (tmp_path / "AGENTS.override.md").write_bytes(b"\xff")
    assert payload(load(tmp_path))["status"] == "invalid_utf8"
    assert "fallback" not in load(tmp_path).content


def test_external_symlink_is_not_read(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "private.txt"
    outside.write_text("external document", encoding="utf-8")
    try:
        (repo / "AGENTS.md").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    message = load(repo, authorize=lambda _: pytest.fail("outside path authorized"))
    assert payload(message)["status"] == "outside_workspace"
    assert "external document" not in message.content
