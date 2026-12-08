"""Dependency gates for the extracted services and their pure algorithms."""

import ast
from pathlib import Path

import pytest

from tests.support.module_boundaries import (
    assert_checkpoint_writer,
    assert_no_imports,
    assert_owner_privacy,
    imports,
)

ROOT = Path(__file__).resolve().parents[2] / "src" / "paraloop"
AGENT_LOOP_FILES = sorted(
    str(path.relative_to(ROOT)).replace("\\", "/") for path in (ROOT / "agent_loop").rglob("*.py")
)
EXECUTION_ADAPTERS = [
    "execution/scope.py",
    "execution/tool_execution.py",
    "execution/approvals.py",
    "session/inputs.py",
    "context/bridge.py",
    "memory/runtime.py",
    "events.py",
]
PURE_EXECUTION = ["execution/tool_feedback.py", "intelligence/answer_evidence.py"]
SERVICE_FILES = [
    "execution/model_calls.py",
    "execution/model_call_contracts.py",
    "context/runtime_contracts.py",
    "context/workflow_contracts.py",
    "context/service.py",
    "context/observation.py",
    "context/harness_workflow.py",
    "context/layered_workflow.py",
    "context/tiered_workflow.py",
    "context/prompts.py",
]


@pytest.mark.parametrize("relative", [*AGENT_LOOP_FILES, "runtime.py"])
def test_runtime_does_not_write_context_private_state(relative):
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        owner = node.value
        if isinstance(owner, ast.Attribute) and owner.attr == "_context_service":
            assert not node.attr.startswith("_"), node.attr
        if isinstance(owner, ast.Name) and owner.id == "self":
            assert node.attr not in {
                "_prompt_cache",
                "_context_publication",
                "_pending_context_compaction",
                "_last_tiered_compaction",
                "_last_harness_compaction",
                "_last_context_reduction",
                "_context_windows",
                "_context_compactions",
                "_context_reductions",
                "_input_tokens",
                "_output_tokens",
                "_reserved_cost_usd",
            }, node.attr


@pytest.mark.parametrize("relative", SERVICE_FILES)
def test_services_do_not_import_execution_owner_or_application_entries(relative):
    forbidden = (
        "paraloop.runtime",
        "paraloop.agent_loop",
        "paraloop.cli",
        "paraloop.evaluation",
        "benchmarks",
        "paraloop.persistence",
        "paraloop.tools.gateway",
        "paraloop.tools.base.ToolContext",
    )
    for module in imports(ROOT / relative):
        assert not any(module == name or module.startswith(name + ".") for name in forbidden), (
            relative,
            module,
        )
        if relative.startswith("execution/model_"):
            assert module not in {
                "paraloop.context.service",
                "paraloop.context.harness_workflow",
                "paraloop.context.layered_workflow",
                "paraloop.context.tiered_workflow",
                "paraloop.context.compaction",
                "paraloop.context.tiered",
            }, (relative, module)


@pytest.mark.parametrize(
    "relative", EXECUTION_ADAPTERS + PURE_EXECUTION + AGENT_LOOP_FILES + ["runtime.py"]
)
def test_execution_dependencies_and_owner_privacy(relative):
    forbidden = ("paraloop.runtime", "paraloop.cli", "paraloop.evaluation", "benchmarks")
    if relative in EXECUTION_ADAPTERS + PURE_EXECUTION:
        forbidden += ("paraloop.agent_loop",)
    for module in imports(ROOT / relative):
        assert not any(module == name or module.startswith(name + ".") for name in forbidden)
        if relative in PURE_EXECUTION:
            assert not module.startswith(
                (
                    "sqlite3",
                    "httpx",
                    "requests",
                    "subprocess",
                    "pathlib",
                    "os",
                    "paraloop.persistence.",
                    "paraloop.tools.gateway",
                    "paraloop.providers.gateway",
                )
            )
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    assert_owner_privacy(tree)


@pytest.mark.parametrize("relative", [*AGENT_LOOP_FILES, "runtime.py"])
def test_runtime_has_one_owner_per_state_and_no_persistence_bypass(relative):
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    forbidden = {
        "_memory_manager",
        "_working_memory",
        "_episodic_memory",
        "_semantic_memory",
        "_heartbeat",
        "_ownership",
        "_managed_sandbox",
        "_tool_recovery_state",
        "_exploration_state",
        "_context_commit",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in forbidden
    assert_checkpoint_writer(tree)


def test_lower_packages_never_import_or_dynamically_load_the_loop():
    for directory in ("execution", "context", "providers", "tools", "persistence", "prompt_cache"):
        for path in (ROOT / directory).rglob("*.py"):
            for module in imports(path):
                assert not module.startswith(("paraloop.agent_loop", "paraloop.runtime")), path


def test_agent_loop_dependencies_follow_the_directed_graph():
    allowed = {
        "__init__": {"runtime"},
        "runtime": {"assembly", "contracts"},
        "assembly": {"lifecycle", "loop", "model_phase", "tool_phase", "contracts", "run_policies"},
        "loop": {"model_phase", "tool_phase", "lifecycle", "contracts", "run_policies"},
        "model_phase": {"lifecycle", "contracts", "run_policies"},
        "tool_phase": {"lifecycle", "contracts", "run_policies"},
        "lifecycle": {"contracts", "run_policies", "reporting"},
        "contracts": set(),
        "reporting": set(),
        "run_policies": set(),
    }
    for relative in AGENT_LOOP_FILES:
        path = ROOT / relative
        assert path.stem in allowed, relative
        for module in imports(path):
            assert module != "paraloop.project" and not module.startswith("paraloop.project."), (
                relative, "project coordination belongs at task admission"
            )
            if module == "paraloop.agent_loop":
                pytest.fail(f"internal import through package facade: {relative}")
            if module.startswith("paraloop.agent_loop."):
                dependency = module.split(".")[2]
                assert dependency in allowed[path.stem], (relative, module)


def test_compatibility_entry_contains_only_explicit_exports():
    tree = ast.parse((ROOT / "runtime.py").read_text(encoding="utf-8"))
    assert all(isinstance(node, (ast.Expr, ast.ImportFrom, ast.Assign)) for node in tree.body)
    assert {name for name in imports(ROOT / "runtime.py")} == {
        "paraloop.agent_loop",
        "paraloop.agent_loop.AgentRuntime",
        "paraloop.context.prompts",
        "paraloop.context.prompts.SYSTEM_PROMPT",
    }
    definitions = [
        node
        for path in ROOT.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ClassDef) and node.name == "AgentRuntime"
    ]
    assert len(definitions) == 1


def test_agent_loop_contracts_only_depend_on_value_types():
    allowed = {
        "dataclasses",
        "dataclasses.dataclass",
        "paraloop.context",
        "paraloop.context.ContextWindow",
        "paraloop.domain",
        "paraloop.domain.Task",
        "__future__",
        "__future__.annotations",
        "dataclasses.field",
        "paraloop.domain.ErrorKind",
        "paraloop.providers.base",
        "paraloop.providers.base.ModelMessage",
        "paraloop.providers.base.ToolSpec",
        "paraloop.execution.models",
        "paraloop.execution.models.PreparedStep",
        "paraloop.persistence.checkpoint_models",
        "paraloop.persistence.checkpoint_models.RuntimeCheckpoint",
    }
    for module in imports(ROOT / "agent_loop/contracts.py"):
        assert module in allowed, module
    tree = ast.parse((ROOT / "agent_loop/contracts.py").read_text(encoding="utf-8"))
    assert all(
        isinstance(node, (ast.ClassDef, ast.ImportFrom))
        or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
        for node in tree.body
    )
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    assert {node.name for node in classes} == {
        "RunReady",
        "AdvanceFrame",
        "ModelPhaseResult",
        "PhaseFailure",
        "ToolBatchInterrupted",
        "StepProgress",
    }
    assert all(
        isinstance(field, ast.AnnAssign) and field.value is None
        for node in classes
        if node.name in {"RunReady", "AdvanceFrame", "ModelPhaseResult"}
        for field in node.body
    )


@pytest.mark.parametrize(
    "source",
    [
        "import paraloop.agent_loop.loop",
        "from paraloop import agent_loop",
        "from ..agent_loop import AgentRuntime",
        "__import__('paraloop.agent_loop.model_phase')",
        "from importlib import import_module as load\nload('paraloop.agent_loop.loop')",
        "import importlib as il\nil.import_module('.agent_loop', 'paraloop')",
    ],
)
def test_dependency_gate_rejects_reverse_imports(source):
    with pytest.raises(AssertionError):
        assert_no_imports(source, ("paraloop.agent_loop",), package="paraloop.execution")


@pytest.mark.parametrize(
    "source",
    [
        "self._context_service._context_windows = 1",
        "self._tools._recovery_state.clear()",
        "bridge._pending_context_compaction = None",
    ],
)
def test_privacy_gate_rejects_other_owners_private_state(source):
    with pytest.raises(AssertionError):
        assert_owner_privacy(ast.parse(source))


@pytest.mark.parametrize(
    "source",
    [
        "store.save_checkpoint(state)",
        "class Loop:\n def run(self): self.store.save_checkpoint(state)",
        "class Loop:\n def __init__(self, store): self._writer = store\n"
        " def run(self): self._writer.save_checkpoint(state)",
    ],
)
def test_writer_gate_rejects_bypasses_even_when_named_writer(source):
    with pytest.raises(AssertionError):
        assert_checkpoint_writer(ast.parse(source))


def test_writer_gate_accepts_typed_writer_injection():
    assert_checkpoint_writer(
        ast.parse(
            "class Loop:\n def __init__(self, writer: SessionWriter):\n"
            "  self._writer = writer\n"
            " def run(self): self._writer.save_checkpoint(state)"
        )
    )


@pytest.mark.parametrize(
    "relative",
    [
        "context/builder.py",
        "context/engine.py",
        "context/presentation.py",
        "context/tool_batch.py",
        "context/compaction.py",
        "context/harness_compaction.py",
        "context/observation.py",
        "providers/context_budget.py",
    ],
)
def test_pure_context_algorithms_have_no_io_dependencies(relative):
    forbidden = (
        "sqlite3",
        "httpx",
        "requests",
        "subprocess",
        "paraloop.persistence",
        "paraloop.providers.gateway",
        "paraloop.providers.transport",
        "paraloop.tools.gateway",
    )
    for module in imports(ROOT / relative):
        assert not any(module == name or module.startswith(name + ".") for name in forbidden), (
            relative,
            module,
        )
