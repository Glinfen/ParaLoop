"""Name, import, and test-file relationships for non-Python index records."""

from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath
from posixpath import dirname, join, normpath

from patchloop.intelligence.models import CodeLanguage, IndexedFile, SymbolKind, TestMapping
from patchloop.intelligence.tree_sitter_index import LANGUAGE_BY_SUFFIX

_JS_LANGUAGES = {"javascript", "typescript"}
_JS_SUFFIXES = tuple(
    suffix for suffix, language in LANGUAGE_BY_SUFFIX.items() if language in _JS_LANGUAGES
)


def _java_root(path: PurePosixPath) -> tuple[str, ...]:
    parts = path.parts
    for i in range(len(parts) - 3):
        if parts[i : i + 3] in {("src", "main", "java"), ("src", "test", "java")}:
            return parts[: i + 3]
    return ()


def is_tree_sitter_test(relative_path: str, language: CodeLanguage) -> bool:
    path = PurePosixPath(relative_path)
    if language == "go":
        return path.name.endswith("_test.go")
    if language == "java":
        return _java_root(path)[-3:] == ("src", "test", "java")
    return "__tests__" in path.parts or path.stem.endswith((".test", ".spec"))


def _package(item: IndexedFile) -> tuple[CodeLanguage, tuple[str, ...], str] | None:
    path = PurePosixPath(item.path)
    if item.language == "go":
        return item.language, path.parent.parts, item.module
    if item.language == "java":
        return item.language, _java_root(path) or path.parent.parts, item.module
    return None


def _js_candidates(stem: str, paths: set[str]) -> set[str]:
    return {stem + suffix for suffix in _JS_SUFFIXES if stem + suffix in paths}


def _js_import_path(importer: str, name: str, paths: set[str]) -> str | None:
    if not name.startswith(("./", "../")) or "\\" in name:
        return None
    path = normpath(join(dirname(importer), name))
    if path == ".." or path.startswith("../"):
        return None
    if path in paths:
        return path
    if PurePosixPath(path).suffix.lower() in LANGUAGE_BY_SUFFIX:
        return None
    candidates = _js_candidates(path, paths) or _js_candidates(join(path, "index"), paths)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _paired_source(test: IndexedFile, js_paths: set[str]) -> tuple[str, str] | None:
    path = PurePosixPath(test.path)
    if test.language == "go":
        return test.path.removesuffix("_test.go") + ".go", "same-directory Go test filename"
    if test.language == "java":
        root = _java_root(path)
        for suffix in ("Tests", "Test"):
            if path.stem.endswith(suffix):
                filename = path.stem.removesuffix(suffix) + ".java"
                source = PurePosixPath(
                    *root[:-2], "main", "java", *path.parts[len(root) : -1], filename
                )
                return source.as_posix(), "paired Java source and test paths"
        return None
    stem = path.with_suffix("")
    if stem.suffix not in {".test", ".spec"}:
        return None
    candidates = _js_candidates(stem.with_suffix("").as_posix(), js_paths)
    if len(candidates) == 1:
        return next(iter(candidates)), "same-directory JS/TS test filename"
    return None


def build_tree_sitter_relationships(files: list[IndexedFile]) -> list[TestMapping]:
    """Resolve unique syntactic candidates and pair tests using recorded evidence."""
    by_path = {item.path: item for item in files}
    js_paths = {item.path for item in files if item.language in _JS_LANGUAGES}
    available = [item for item in files if item.parse_error is None]
    definitions: dict[str, dict[str, list[str]]] = {}
    packages: dict[tuple[CodeLanguage, tuple[str, ...], str], dict[str, list[str]]] = {}
    java_types: dict[str, set[str]] = defaultdict(set)
    for item in available:
        local: dict[str, list[str]] = defaultdict(list)
        definitions[item.path] = local
        key = _package(item)
        package = packages.setdefault(key, defaultdict(list)) if key is not None else None
        for symbol in item.symbols:
            if symbol.kind == SymbolKind.MODULE:
                continue
            local[symbol.name].append(symbol.id)
            if package is not None:
                package[symbol.name].append(symbol.id)
            if item.language == "java" and symbol.kind in {SymbolKind.CLASS, SymbolKind.TYPE}:
                java_types[symbol.qualified_name].add(item.path)

    mappings: list[TestMapping] = []
    for item in available:
        imported: dict[str, list[str]] = defaultdict(list)
        for name in item.imports:
            if item.language == "java":
                paths = java_types.get(name, set())
                target = next(iter(paths)) if len(paths) == 1 else None
            elif item.language in _JS_LANGUAGES:
                target = _js_import_path(item.path, name, js_paths)
            else:
                continue
            if target is not None and target != item.path:
                imported[target].append(f"imports {name}")

        key = _package(item)
        siblings = packages.get(key, {}) if key is not None else {}
        for reference in item.references:
            candidates = set(definitions[item.path].get(reference.name, ()))
            if not candidates:
                candidates.update(siblings.get(reference.name, ()))
                for path in imported:
                    candidates.update(definitions.get(path, {}).get(reference.name, ()))
            reference.target_symbol_ids = list(candidates) if len(candidates) == 1 else []

        if item.is_test:
            if pair := _paired_source(item, js_paths):
                source_path, reason = pair
                if source_path in by_path:
                    imported[source_path].append(reason)
            for path, reasons in sorted(imported.items()):
                source = by_path[path]
                if not source.is_test and source.parse_error is None:
                    mappings.append(
                        TestMapping(source_path=path, test_path=item.path, reasons=reasons)
                    )
    return mappings
