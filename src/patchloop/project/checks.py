"""Bind the visible acceptance checks to trusted Git sources and classify their receipts."""

from __future__ import annotations

import ast
import re
from pathlib import Path, PurePosixPath

from patchloop.project.models import CheckSource
from patchloop.workspace.git import GitAdapter
from patchloop.workspace.models import VerificationRecord


class CheckFailure(RuntimeError):
    def __init__(self, kind: str, reason: str):
        super().__init__(reason)
        self.kind = kind


_CONFIGS = {
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "conftest.py",
    "sitecustomize.py",
    "usercustomize.py",
    "pytest.py",
    "unittest.py",
}


def _test_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    return (
        any(p in {"test", "tests", "__tests__"} for p in parts[:-1])
        or name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.js", ".test.ts"))
    )


def _executable(argv: tuple[str, ...]) -> str:
    return argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def _python_args(argv: tuple[str, ...]) -> tuple[str, ...]:
    args = argv[1:]
    while args and args[0] in {"-u", "-B", "-I", "-E", "-s", "-S"}:
        args = args[1:]
    return args


def _runner(argv: tuple[str, ...]) -> str:
    executable = _executable(argv)
    if re.fullmatch(r"python[\d.]*|py", executable):
        args = _python_args(argv)
        if args[:1] == ("-m",) and len(args) > 1:
            return args[1]
    return executable


def _probe(argv: tuple[str, ...]) -> bool:
    return any(
        arg
        in {
            "--version",
            "-V",
            "--help",
            "-h",
            "--collect-only",
            "--co",
            "--list",
            "--listTests",
            "--no-run",
        }
        for arg in argv[1:]
    )


def _contains_check(git: GitAdapter, root: Path, revision: str, path: str, *, script: bool) -> bool:
    data = git.blob(root, revision, path)
    return _contains_assertion(data, path, script=script)


def _contains_assertion(
    data: bytes, path: str, *, script: bool, python_item: tuple[str, ...] = ()
) -> bool:
    if path.endswith(".py"):
        try:
            module = ast.parse(data)
        except (SyntaxError, ValueError):
            return False
        # For a standalone script, an assertion in an uncalled function is not an entry point.
        if script:
            definitions = {n.name: n for n in module.body if isinstance(n, ast.FunctionDef)}
            pending: list[ast.AST] = [
                n
                for n in module.body
                if not isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            nodes: list[ast.AST] = []
            while pending:
                node = pending.pop()
                nodes.append(node)
                if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
                    pending.extend(node.body if node.test.value else node.orelse)
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in definitions
                ):
                    pending.extend(definitions.pop(node.func.id).body)
                elif not isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
                ):
                    pending.extend(ast.iter_child_nodes(node))
        else:
            selected: ast.AST = module
            for component in python_item:
                name = component.partition("[")[0]
                item = next(
                    (
                        n
                        for n in ast.iter_child_nodes(selected)
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                        and n.name == name
                    ),
                    None,
                )
                if item is None:
                    return False
                selected = item
            nodes = list(ast.walk(selected))
        return any(
            (isinstance(n, ast.Assert) and not isinstance(n.test, ast.Constant))
            or (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and (n.func.attr.startswith("assert") or n.func.attr in {"raises", "fail"})
            )
            or (
                isinstance(n, ast.If)
                and not isinstance(n.test, ast.Constant)
                and any(isinstance(s, ast.Raise) for s in n.body)
            )
            for n in nodes
        )
    return bool(
        re.search(
            rb"(?m)^\s*(?:assert[.!_( ]|(?:await\s+)?expect\(.+\)\.(?:not\.)?to\w+\("
            rb"|(?:require|assert)\.\w+\(t,|t\.(?:Fatalf?|Errorf?|FailNow)\("
            rb"|o\(.+\)\.(?:deepEquals|equals)\("
            rb"|(?:test\s+|\[\s+)[^;]+\|\|\s*exit\s+[1-9])",
            data,
        )
    )


def _selected_paths(argv: tuple[str, ...], entries: dict[str, str]) -> set[str]:
    selected = set()
    for arg in argv:
        token = arg.split("::", 1)[0].replace("\\", "/").removeprefix("./").rstrip("/")
        if not token or token.startswith("-"):
            continue
        if token in entries:
            selected.add(token)
        if _runner(argv) == "unittest":
            parts = token.split(".")
            selected.update(
                p for i in range(1, len(parts) + 1) if (p := "/".join(parts[:i]) + ".py") in entries
            )
        selected.update(p for p in entries if p.startswith(token + "/") and _test_file(p))
    return selected


def _script_path(argv: tuple[str, ...], original: dict[str, str]) -> str:
    executable = _runner(argv)
    parts = argv
    if re.fullmatch(r"python[\d.]*|py", executable):
        parts = _python_args(argv)
    elif executable in {"bash", "sh", "node"}:
        parts = parts[1:]
    elif argv[0].startswith("./"):
        parts = argv[:1]
    else:
        raise CheckFailure("unbound_check", f"no verified acceptance entry point for {list(argv)}")
    path = parts[0].replace("\\", "/").removeprefix("./") if parts else ""
    if not original.get(path, "").startswith(("100644 blob ", "100755 blob ")):
        raise CheckFailure(
            "unbound_check", f"check entry point is not a trusted repository file: {list(argv)}"
        )
    return path


def bind_check_sources(
    git: GitAdapter, root: Path, candidate: str, sources: tuple[CheckSource, ...]
) -> None:
    if not any(s.commands or s.paths for s in sources):
        return
    trees = {candidate: git.tree_entries(root, candidate)}
    current = trees[candidate]
    for index, source in enumerate(sources):
        if not source.commands and not source.paths:
            continue
        if source.revision not in trees:
            trees[source.revision] = git.tree_entries(root, source.revision)
        original = trees[source.revision]
        declared = set()
        for path in source.paths:
            matches = {p for p in original if p == path or p.startswith(path.rstrip("/") + "/")}
            if not matches:
                raise CheckFailure(
                    "unbound_check", f"no trusted Git source for {path} at {source.revision}"
                )
            declared.update(matches)
        protected = set(declared)
        has_assertion = False
        for argv in source.commands:
            if _probe(argv):
                if any(check.command == argv for check in source.joint_checks):
                    raise CheckFailure(
                        "unbound_check", f"joint acceptance requires an assertion: {list(argv)}"
                    )
                continue
            runner = _runner(argv)
            suite = runner in {"pytest", "py.test", "unittest"}
            if suite:
                selected = _selected_paths(argv, original)
                tests = {p for p in original if _test_file(p)}
                protected.update(
                    p
                    for p in original.keys() | current.keys()
                    if PurePosixPath(p).name in _CONFIGS
                    or p.startswith(("pytest/", "unittest/", "_pytest/"))
                )
                if not selected:
                    selected = tests
            else:
                selected = {_script_path(argv, original)}
            protected.update(selected)
            protected.update(
                p
                for p in original.keys() | current.keys()
                if PurePosixPath(p).name in {"sitecustomize.py", "usercustomize.py"}
            )
            scripts = [
                p for p in selected if original[p].startswith(("100644 blob ", "100755 blob "))
            ]
            if not scripts or not any(
                _contains_check(git, root, source.revision, p, script=not suite)
                for p in sorted(scripts)
            ):
                raise CheckFailure(
                    "unbound_check",
                    f"no independent executable assertion for {list(argv)} at {source.revision}",
                )
            if argv in source.individual_commands:
                has_assertion = True
        if index and source.individual_commands and not has_assertion:
            raise CheckFailure(
                "unbound_check", "task acceptance has only probes or collection commands"
            )
        for path in sorted(protected):
            if original.get(path) != current.get(path):
                raise CheckFailure(
                    "check_source_changed",
                    f"acceptance source {path} differs from {source.revision}",
                )


def check_result(record: VerificationRecord) -> None:
    argv = tuple(record.command)
    output = record.result_summary
    runner = _runner(argv)
    if record.returncode and re.search(
        r"(?:ModuleNotFoundError|No module named|Cannot find module|command not found)", output
    ):
        raise CheckFailure(
            "missing_dependency", f"check {record.id} has a missing dependency: {output}"
        )
    if (runner in {"pytest", "py.test"} and record.returncode == 5) or re.search(
        r"(?im)^\s*(?:Ran 0 tests?\b|no tests (?:ran|collected)\b)", output
    ):
        raise CheckFailure("no_tests", f"check {record.id} collected no tests")
    if record.returncode:
        raise CheckFailure(
            "check_failed", f"check {record.id} exited {record.returncode}: {output}"
        )
    if not _probe(argv) and runner in {"pytest", "py.test", "unittest"}:
        count = re.search(r"(?:\b([1-9]\d*) passed\b|\bRan ([1-9]\d*) tests?\b)", output)
        if not count:
            raise CheckFailure("no_test_evidence", f"check {record.id} reported no passing tests")
        if (
            runner == "unittest"
            and count[2]
            and (skipped := re.search(r"skipped=(\d+)", output))
            and int(skipped[1]) >= int(count[2])
        ):
            raise CheckFailure("no_test_evidence", f"check {record.id} skipped all tests")
