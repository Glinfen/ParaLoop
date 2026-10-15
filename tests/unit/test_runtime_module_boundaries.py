"""Dependency gates for the extracted services and their pure algorithms."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "src" / "patchloop"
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
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module or ""
            yield from (f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call) and node.args:
            dynamic = (
                isinstance(node.func, ast.Name) and node.func.id in {"__import__", "import_module"}
            ) or (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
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
