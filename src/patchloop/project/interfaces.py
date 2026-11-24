"""Identify observable Python call interfaces in a pair of source snapshots."""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache

from patchloop.intelligence.index import module_name

Function = ast.FunctionDef | ast.AsyncFunctionDef


@lru_cache(maxsize=24)
def parsed(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (ValueError, SyntaxError, RecursionError):
        return None


def functions(tree: ast.Module) -> dict[str, Function]:
    result = {}

    def collect(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # An implementation follows the @overload definitions.
                result[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                collect(node.body, prefix + node.name + ".")

    collect(tree.body, "")
    return result


def parameters(node: Function) -> tuple:
    args = node.args
    pos = [*args.posonlyargs, *args.args]
    keywords = {
        arg.arg: default is None
        for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True)
    }
    return (
        tuple(arg.arg for arg in pos),
        len(args.posonlyargs),
        len(pos) - len(args.defaults),
        keywords,
        bool(args.vararg),
        bool(args.kwarg),
        isinstance(node, ast.AsyncFunctionDef),
    )


def compatible(before: Function, after: Function) -> bool:
    old, positional, required, kw, var, kwargs, asynchronous = parameters(before)
    new, new_pos, new_req, new_kw, new_var, new_kwargs, new_async = parameters(after)
    return (
        old == new[: len(old)]
        and new_pos <= positional
        and new_req <= required
        and all(
            name in new_kw and (was_required or not new_kw[name])
            for name, was_required in kw.items()
        )
        and not any(needed and name not in kw for name, needed in new_kw.items())
        and (not var or new_var)
        and (not kwargs or new_kwargs)
        and asynchronous == new_async
    )


@dataclass(frozen=True)
class InterfaceChange:
    path: str
    symbol: str
    before: str
    after: str | None

    @property
    def name(self) -> str:
        return self.symbol.split(".")[-1]


def changes(path: str, base: str, current: str) -> list[InterfaceChange]:
    left, right = parsed(base), parsed(current)
    if left is None or right is None:
        return []
    old, new = functions(left), functions(right)
    result = []
    for name, fn in old.items():
        replacement = new.get(name)
        if replacement is not None and compatible(fn, replacement):
            continue
        if replacement is None:
            candidates = [
                node
                for key, node in new.items()
                if key not in old
                and key.rpartition(".")[0] == name.rpartition(".")[0]
                and SequenceMatcher(None, fn.name, node.name).ratio() >= 0.70
            ]
            replacement = candidates[0] if len(candidates) == 1 else None
        after = f"{replacement.name}({ast.unparse(replacement.args)})" if replacement else None
        result.append(InterfaceChange(path, name, f"{fn.name}({ast.unparse(fn.args)})", after))
    return result


def imports_interface(tree: ast.Module, change: InterfaceChange) -> bool:
    module = module_name(change.path)
    owner = change.symbol.split(".")[0]
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module
        and (node.module == module or (node.level and module.endswith("." + node.module)))
        and any(alias.name == owner for alias in node.names)
        for node in ast.walk(tree)
    )


def touched(change: InterfaceChange, path: str, old: str, new: str) -> bool:
    before, after = parsed(old), parsed(new)
    if before is None or after is None:
        return False
    if path == change.path:
        fn = functions(before).get(change.symbol)
        if fn is not None and f"{fn.name}({ast.unparse(fn.args)})" == change.before:
            updated = functions(after).get(change.symbol)
            if updated is None or ast.dump(fn) != ast.dump(updated):
                return True
    elif not (imports_interface(before, change) or imports_interface(after, change)):
        return False

    def call_sites(tree: ast.Module) -> Counter:
        return Counter(
            ast.dump(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None)) == change.name
        )

    return call_sites(before) != call_sites(after)


def saw_definition(text: str, change: InterfaceChange) -> bool:
    return bool(re.search(r"\bdef\s+" + re.escape(change.name) + r"\s*\(", text))
