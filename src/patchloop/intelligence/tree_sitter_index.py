"""Optional Tree-sitter parsing for the non-Python repository index."""

from __future__ import annotations

from bisect import bisect_right
from codecs import BOM_UTF8
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache, partial
from importlib import import_module
from importlib.metadata import version
from itertools import accumulate
from pathlib import PurePosixPath
from typing import Protocol

from patchloop.intelligence.models import (
    PYTHON_PARSER_VERSION,
    CodeLanguage,
    CodeReference,
    CodeSymbol,
    IndexedFile,
    SymbolKind,
)

LANGUAGE_BY_SUFFIX: dict[str, CodeLanguage] = {
    ".py": "python",
    ".go": "go",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "typescript",
}

_GRAMMAR_BINDINGS = {
    "go": ("tree-sitter-go", "tree_sitter_go", "language"),
    "java": ("tree-sitter-java", "tree_sitter_java", "language"),
    "javascript": ("tree-sitter-javascript", "tree_sitter_javascript", "language"),
    "typescript": ("tree-sitter-typescript", "tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree-sitter-typescript", "tree_sitter_typescript", "language_tsx"),
}

_GO_DEFINITIONS = {
    "function_declaration": SymbolKind.FUNCTION,
    "method_declaration": SymbolKind.METHOD,
    "type_spec": SymbolKind.TYPE,
    "type_alias": SymbolKind.TYPE,
}
_JAVA_DEFINITIONS = {
    "class_declaration": SymbolKind.CLASS,
    "interface_declaration": SymbolKind.TYPE,
    "enum_declaration": SymbolKind.TYPE,
    "record_declaration": SymbolKind.TYPE,
    "annotation_type_declaration": SymbolKind.TYPE,
    "method_declaration": SymbolKind.METHOD,
    "constructor_declaration": SymbolKind.METHOD,
    "compact_constructor_declaration": SymbolKind.METHOD,
}
_JS_DEFINITIONS = {
    "class_declaration": SymbolKind.CLASS,
    "abstract_class_declaration": SymbolKind.CLASS,
    "function_declaration": SymbolKind.FUNCTION,
    "generator_function_declaration": SymbolKind.FUNCTION,
    "function_signature": SymbolKind.FUNCTION,
    "interface_declaration": SymbolKind.TYPE,
    "enum_declaration": SymbolKind.TYPE,
    "type_alias_declaration": SymbolKind.TYPE,
}


class CodeIndexUnavailableError(RuntimeError):
    def __init__(self, package: str, cause: Exception) -> None:
        super().__init__(
            f"Multilingual code index unavailable ({package}): {cause}. "
            "Install dependencies with uv sync --frozen --extra code-index."
        )


class _Node(Protocol):
    @property
    def type(self) -> str: ...
    @property
    def start_byte(self) -> int: ...
    @property
    def end_byte(self) -> int: ...
    @property
    def has_error(self) -> bool: ...
    @property
    def parent(self) -> _Node | None: ...
    @property
    def named_children(self) -> Sequence[_Node]: ...
    @property
    def children(self) -> Sequence[_Node]: ...
    def child_by_field_name(self, name: str, /) -> _Node | None: ...


class _Tree(Protocol):
    @property
    def root_node(self) -> _Node: ...


class _Parser(Protocol):
    def parse(self, data: bytes, /) -> _Tree: ...


@dataclass(frozen=True)
class _Runtime:
    parser_version: str
    parsers: dict[str, Callable[[], _Parser]]


@cache
def load_tree_sitter() -> _Runtime:
    """Validate installed native bindings without importing them on the Python path."""
    package = "tree-sitter"
    try:
        binding = import_module("tree_sitter")
        versions = {package: version(package)}
        abi_min = binding.MIN_COMPATIBLE_LANGUAGE_VERSION
        abi_max = binding.LANGUAGE_VERSION
        parsers: dict[str, Callable[[], _Parser]] = {}
        for grammar, (package, module, factory) in _GRAMMAR_BINDINGS.items():
            language = binding.Language(getattr(import_module(module), factory)())
            if not abi_min <= language.abi_version <= abi_max:
                raise ValueError(
                    f"{grammar} grammar ABI {language.abi_version} outside "
                    f"supported range {abi_min}-{abi_max}"
                )
            parsers[grammar] = partial(binding.Parser, language)
            versions[package] = version(package)
    except (ImportError, OSError, AttributeError, TypeError, ValueError) as exc:
        raise CodeIndexUnavailableError(package, exc) from exc
    identity = ",".join(f"{key}={value}" for key, value in sorted(versions.items()))
    return _Runtime(f"multilingual-v1,{PYTHON_PARSER_VERSION},{identity}", parsers)


@dataclass(frozen=True)
class _Source:
    data: bytes
    line_starts: list[int]
    bom_offset: int

    def text(self, node: _Node) -> str:
        return self.data[node.start_byte : node.end_byte].decode("utf-8")

    def line(self, offset: int) -> int:
        return bisect_right(self.line_starts, offset + self.bom_offset)


def _dotted_identifier(source: _Source, node: _Node) -> str:
    parts: list[str] = []
    pending = [node]
    while pending:
        child = pending.pop()
        if child.type == "identifier":
            parts.append(source.text(child))
        elif child.type == "scoped_identifier":
            pending.extend(reversed(child.named_children))
    return ".".join(parts)


def _module_name(indexed: IndexedFile, root: _Node, source: _Source) -> str:
    if indexed.language not in {"go", "java"}:
        return PurePosixPath(indexed.path).with_suffix("").as_posix()
    for node in root.named_children:
        if indexed.language == "go" and node.type == "package_clause":
            return next(
                (
                    source.text(child)
                    for child in node.named_children
                    if child.type == "package_identifier"
                ),
                "",
            )
        if indexed.language == "java" and node.type == "package_declaration":
            return next(
                (
                    name
                    for child in node.named_children
                    if (name := _dotted_identifier(source, child))
                ),
                "",
            )
    return ""


def _receiver_name(node: _Node, source: _Source) -> str:
    receiver = node.child_by_field_name("receiver")
    if receiver is None:
        return ""
    receiver_type = next(
        (
            child.child_by_field_name("type")
            for child in receiver.named_children
            if child.type == "parameter_declaration"
        ),
        None,
    )
    while receiver_type is not None:
        if receiver_type.type == "type_identifier":
            return source.text(receiver_type)
        if receiver_type.type == "generic_type":
            receiver_type = receiver_type.child_by_field_name("type")
        elif receiver_type.type in {"pointer_type", "parenthesized_type"}:
            receiver_type = next(
                (
                    child
                    for child in receiver_type.named_children
                    if child.type in {"type_identifier", "generic_type", "parenthesized_type"}
                ),
                None,
            )
        else:
            break
    return ""


def _definition_kind(node: _Node, language: CodeLanguage) -> SymbolKind | None:
    if language == "go":
        return _GO_DEFINITIONS.get(node.type)
    if language == "java":
        return _JAVA_DEFINITIONS.get(node.type)
    if node.type == "variable_declarator":
        value = node.child_by_field_name("value")
        if value is not None and value.type in {
            "arrow_function",
            "function_expression",
            "generator_function",
        }:
            return SymbolKind.FUNCTION
    if node.type in {"method_definition", "abstract_method_signature"}:
        parent = node.parent
        if parent is not None and parent.type == "class_body":
            return SymbolKind.METHOD
    return _JS_DEFINITIONS.get(node.type)


def _definition(
    indexed: IndexedFile,
    source: _Source,
    node: _Node,
    scope: CodeSymbol,
) -> CodeSymbol | None:
    kind = _definition_kind(node, indexed.language)
    if kind is None:
        return None
    name_node = node.child_by_field_name("name")
    if name_node is None or name_node.type not in {
        "identifier",
        "field_identifier",
        "type_identifier",
        "property_identifier",
        "private_property_identifier",
    }:
        return None
    name = source.text(name_node)
    if indexed.language == "go" and kind == SymbolKind.METHOD:
        prefix = ".".join(filter(None, (indexed.module, _receiver_name(node, source))))
        qualified = f"{prefix}.{name}" if prefix else name
    elif scope.kind != SymbolKind.MODULE:
        qualified = f"{scope.qualified_name}.{name}"
    elif indexed.language in {"javascript", "typescript"}:
        qualified = f"{indexed.module}::{name}"
    else:
        qualified = f"{indexed.module}.{name}" if indexed.module else name
    value = node.child_by_field_name("value") if node.type == "variable_declarator" else node
    body = value.child_by_field_name("body") if value is not None else None
    signature_end = body.start_byte if body is not None else node.end_byte
    return CodeSymbol(
        id=f"{indexed.path}:{kind}:{qualified}:{node.start_byte + source.bom_offset}",
        name=name,
        qualified_name=qualified,
        kind=kind,
        path=indexed.path,
        start_line=source.line(node.start_byte),
        end_line=source.line(node.end_byte - 1),
        signature=source.data[node.start_byte : signature_end].decode("utf-8").strip(),
    )


def _import_name(node: _Node, source: _Source) -> str:
    if node.type == "import_declaration":
        if any(child.type in {"static", "asterisk"} for child in node.children):
            return ""
        return next(
            (name for child in node.named_children if (name := _dotted_identifier(source, child))),
            "",
        )
    if node.type == "import_spec":
        literal = node.child_by_field_name("path")
    elif node.type == "import_statement":
        literal = node.child_by_field_name("source")
    else:
        return ""
    return source.text(literal)[1:-1] if literal is not None else ""


def _call_name(node: _Node) -> _Node | None:
    if node.type == "method_invocation":
        return node.child_by_field_name("name")
    if node.type != "call_expression":
        return None
    target = node.child_by_field_name("function")
    if target is None:
        return None
    if target.type == "selector_expression":
        target = target.child_by_field_name("field")
    elif target.type == "member_expression":
        target = target.child_by_field_name("property")
    if target is not None and target.type in {
        "identifier",
        "field_identifier",
        "property_identifier",
        "private_property_identifier",
    }:
        return target
    return None


def parse_tree_sitter(indexed: IndexedFile, content: bytes) -> None:
    """Fill syntactic records for one already discovered UTF-8 source file."""
    try:
        lines = content.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        indexed.line_count = len(content.splitlines())
        indexed.parse_error = str(exc)
        return
    indexed.line_count = len(lines)
    bom_offset = len(BOM_UTF8) if content.startswith(BOM_UTF8) else 0
    source = _Source(
        data=content[bom_offset:],
        line_starts=list(accumulate((len(line.encode("utf-8")) for line in lines), initial=0)),
        bom_offset=bom_offset,
    )
    path = PurePosixPath(indexed.path)
    grammar = "tsx" if path.suffix.lower() == ".tsx" else indexed.language
    root = load_tree_sitter().parsers[grammar]().parse(source.data).root_node
    indexed.module = _module_name(indexed, root, source)
    module = CodeSymbol(
        id=f"{indexed.path}:module",
        name=path.name,
        qualified_name=indexed.path,
        kind=SymbolKind.MODULE,
        path=indexed.path,
        start_line=1,
        end_line=max(1, indexed.line_count),
    )
    indexed.symbols.append(module)
    if root.has_error:
        indexed.parse_error = f"syntax error in {indexed.language} source"
        return
    imports = set()
    pending = [(root, module)]
    while pending:
        node, scope = pending.pop()
        if symbol := _definition(indexed, source, node, scope):
            indexed.symbols.append(symbol)
            scope = symbol
        if name := _import_name(node, source):
            imports.add(name)
        if target := _call_name(node):
            indexed.references.append(
                CodeReference(
                    name=source.text(target),
                    path=indexed.path,
                    line=source.line(target.start_byte),
                    scope=scope.qualified_name,
                    scope_symbol_id=scope.id,
                )
            )
        pending.extend((child, scope) for child in reversed(node.named_children))
    indexed.imports = sorted(imports)
