"""Dependency gates for the extracted services and their pure algorithms."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "src" / "patchloop"
EXECUTION_ADAPTERS = [
    f"execution/{name}.py"
    for name in (
        "bootstrap",
        "scope",
        "tool_execution",
        "approval_flow",
        "session_inputs",
        "checkpointing",
        "context_bridge",
        "memory_runtime",
        "reporting",
        "runtime_events",
    )
]
PURE_EXECUTION = [
    "execution/run_policies.py",
    "execution/runtime_contracts.py",
    "intelligence/answer_evidence.py",
]
SERVICE_FILES = [
    "execution/model_calls.py",
    "execution/model_accounting.py",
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


def imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    dynamic_names = {"__import__", "import_module"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            dynamic_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name in {"__import__", "import_module"}
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module or ""
            yield from (f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call) and node.args:
            dynamic = (isinstance(node.func, ast.Name) and node.func.id in dynamic_names) or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "import_module"
            )
            if dynamic and isinstance(node.args[0], ast.Constant):
                yield str(node.args[0].value)


def test_runtime_does_not_write_context_private_state():
    tree = ast.parse((ROOT / "runtime.py").read_text(encoding="utf-8"))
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
        "patchloop.runtime",
        "patchloop.cli",
        "patchloop.evaluation",
        "benchmarks",
        "patchloop.persistence",
        "patchloop.tools.gateway",
        "patchloop.tools.base.ToolContext",
    )
    for module in imports(ROOT / relative):
        assert not any(module == name or module.startswith(name + ".") for name in forbidden), (
            relative,
            module,
        )
        if relative.startswith("execution/model_"):
            assert module not in {
                "patchloop.context.service",
                "patchloop.context.harness_workflow",
                "patchloop.context.layered_workflow",
                "patchloop.context.tiered_workflow",
                "patchloop.context.compaction",
                "patchloop.context.tiered",
            }, (relative, module)


@pytest.mark.parametrize("relative", EXECUTION_ADAPTERS + PURE_EXECUTION + ["runtime.py"])
def test_execution_dependencies_and_owner_privacy(relative):
    forbidden = ("patchloop.runtime", "patchloop.cli", "patchloop.evaluation", "benchmarks")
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
                    "patchloop.persistence.",
                    "patchloop.tools.gateway",
                    "patchloop.providers.gateway",
                )
            )
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("_")
            and not node.attr.startswith("__")
        ):
            # A component may access its own fields, never another owner's private layout.
            assert isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}, (
                relative,
                node.lineno,
                ast.unparse(node),
            )


def test_runtime_has_one_owner_per_state_and_no_persistence_bypass():
    tree = ast.parse((ROOT / "runtime.py").read_text(encoding="utf-8"))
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
            if node.attr == "save_checkpoint":
                assert isinstance(node.value, ast.Attribute) and node.value.attr == "_writer"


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
        "patchloop.persistence",
        "patchloop.providers.gateway",
        "patchloop.providers.transport",
        "patchloop.tools.gateway",
    )
    for module in imports(ROOT / relative):
        assert not any(module == name or module.startswith(name + ".") for name in forbidden), (
            relative,
            module,
        )
