"""AST import inspection shared by the package dependency gates."""

import ast
from pathlib import Path


def imported_modules(source: str, *, package: str = ""):
    tree = ast.parse(source)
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
            module = node.module or ""
            if node.level:
                base = package.split(".")[: len(package.split(".")) - node.level + 1]
                module = ".".join([*base, *([module] if module else [])])
            yield module
            yield from (f"{module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call) and node.args:
            dynamic = (isinstance(node.func, ast.Name) and node.func.id in dynamic_names) or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"import_module", "__import__"}
            )
            if dynamic and isinstance(node.args[0], ast.Constant):
                module = str(node.args[0].value)
                if module.startswith("."):
                    base = package
                    if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                        base = str(node.args[1].value)
                    level = len(module) - len(module.lstrip("."))
                    module = ".".join(
                        [*base.split(".")[: len(base.split(".")) - level + 1], module.lstrip(".")]
                    ).rstrip(".")
                yield module


def imports(path: Path):
    parts = path.parts
    package = ".".join(parts[parts.index("patchloop") : -1])
    return imported_modules(path.read_text(encoding="utf-8"), package=package)


def assert_no_imports(source: str, forbidden: tuple[str, ...], *, package: str = ""):
    for module in imported_modules(source, package=package):
        assert not any(module == name or module.startswith(name + ".") for name in forbidden), (
            module
        )


def assert_owner_privacy(tree: ast.AST):
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("_")
            and not node.attr.startswith("__")
        ):
            assert isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}, (
                node.lineno,
                ast.unparse(node),
            )


def assert_checkpoint_writer(tree: ast.AST):
    """Resolve the real Writer constructor or typed injection, not an attribute name."""
    checked = set()
    for owner in [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]:
        writers = set()
        parameters = set()
        for node in ast.walk(owner):
            if (
                isinstance(node, ast.arg)
                and isinstance(node.annotation, ast.Name)
                and node.annotation.id == "ExecutionStateWriter"
            ):
                parameters.add(node.arg)
        for node in ast.walk(owner):
            if not isinstance(node, ast.Assign):
                continue
            value = node.value
            is_writer = (isinstance(value, ast.Name) and value.id in parameters) or (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "ExecutionStateWriter"
            )
            if is_writer:
                writers.update(ast.unparse(target) for target in node.targets)
        for node in ast.walk(owner):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "save_checkpoint"
            ):
                assert ast.unparse(node.func.value) in writers, ast.unparse(node)
                checked.add(id(node))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "save_checkpoint"
        ):
            assert id(node) in checked, ast.unparse(node)
