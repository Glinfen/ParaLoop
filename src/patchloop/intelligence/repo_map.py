"""Bounded, local map prototype over the existing Python snapshot."""

from __future__ import annotations

from pathlib import PurePosixPath

from pydantic import BaseModel, Field

from patchloop.context.engine import ContextEngine
from patchloop.intelligence.models import CodeSymbol, RepositorySnapshot, SearchHit, SymbolKind
from patchloop.intelligence.search import RepositorySearch, tokenize
from patchloop.providers.base import ModelMessage


class MapEntry(BaseModel):
    path: str
    line: int = Field(ge=1)
    signature: str | None = None
    relation: str | None = None
    source: str
    heuristic: bool = False


class RepoMap(BaseModel):
    corpus_sha256: str
    scope: str
    entries: list[MapEntry]
    truncated: bool
    orientation_only: bool


def _scoped(path: str, scope: str) -> bool:
    return scope == "." or path == scope or path.startswith(scope.rstrip("/") + "/")


def _validate_scope(scope: str) -> str:
    normalized = scope.replace("\\", "/").strip("/") or "."
    parts = PurePosixPath(normalized).parts
    if scope.startswith(("/", "\\")) or ".." in parts or ":" in scope:
        raise ValueError("map scope must be a relative corpus path")
    return normalized


def _cost(result: RepoMap) -> int:
    return ContextEngine.estimate_message(
        ModelMessage(role="tool", content=result.model_dump_json(exclude_none=True))
    )


def _lexical(hit: SearchHit) -> bool:
    return any(hit.features.get(name, 0) > 0 for name in ("keyword", "symbol", "path", "semantic"))


def _query_definition(symbol: CodeSymbol, query_terms: set[str]) -> bool:
    return bool(query_terms & set(tokenize(symbol.name + " " + symbol.qualified_name)))


def build_repo_map(
    snapshot: RepositorySnapshot,
    search: RepositorySearch,
    query: str,
    corpus_sha256: str,
    *,
    path: str = ".",
    budget_tokens: int = 2000,
    read_paths: tuple[str, ...] = (),
) -> RepoMap:
    if not query.strip():
        raise ValueError("query must not be empty")
    if not 1 <= budget_tokens <= 2000:
        raise ValueError("map budget must be in 1..2000")
    scope = _validate_scope(path)
    by_path = {item.path: item for item in snapshot.files if _scoped(item.path, scope)}
    by_id = {symbol.id: symbol for item in snapshot.files for symbol in item.symbols}
    by_module = {item.module: item for item in snapshot.files if item.path in by_path}
    hits = [hit for hit in search.search(query, limit=50) if hit.path in by_path]
    read = list(dict.fromkeys(path for path in read_paths if path in by_path))[:3]
    lexical = [hit for hit in hits if _lexical(hit)]
    orientation_only = not lexical and not read
    result = RepoMap(
        corpus_sha256=corpus_sha256,
        scope=scope,
        entries=[],
        truncated=False,
        orientation_only=orientation_only,
    )

    def append(entry: MapEntry) -> bool:
        if (
            entry.signature
            and sum(
                existing.path == entry.path and existing.signature is not None
                for existing in result.entries
            )
            >= 3
        ):
            return True
        trial = result.model_copy(update={"entries": [*result.entries, entry]})
        if _cost(trial) > budget_tokens:
            result.truncated = True
            return False
        result.entries.append(entry)
        return True

    if orientation_only:
        for candidate in sorted(by_path):
            if not append(MapEntry(path=candidate, line=1, source="path_orientation")):
                break
    else:
        exact = query.casefold()
        ranked = sorted(
            lexical[:5],
            key=lambda hit: (
                not (exact in hit.path.casefold() or exact in hit.symbol.casefold()),
                -hit.score,
                hit.path,
            ),
        )
        seeds = list(dict.fromkeys([*(hit.path for hit in ranked), *read]))
        query_terms = set(tokenize(query))
        definitions: dict[str, list[CodeSymbol]] = {}
        for seed in seeds:
            symbols = [
                symbol
                for symbol in by_path[seed].symbols
                if symbol.kind is not SymbolKind.MODULE and _query_definition(symbol, query_terms)
            ]
            if not symbols:
                symbols = [
                    symbol
                    for symbol in by_path[seed].symbols
                    if symbol.kind is not SymbolKind.MODULE
                ]
            definitions[seed] = sorted(symbols, key=lambda symbol: symbol.start_line)[:3]
        seen_symbols: set[str] = set()
        for ordinal in range(3):
            for seed in seeds:
                if ordinal >= len(definitions[seed]):
                    continue
                symbol = definitions[seed][ordinal]
                if symbol.id in seen_symbols:
                    continue
                seen_symbols.add(symbol.id)
                if not append(
                    MapEntry(
                        path=symbol.path,
                        line=symbol.start_line,
                        signature=symbol.signature or symbol.qualified_name,
                        source="definition",
                    )
                ):
                    break
            if result.truncated:
                break
        if not result.truncated:
            for seed in seeds:
                item = by_path[seed]
                imports: list[MapEntry] = []
                references: list[MapEntry] = []
                test_mappings: list[MapEntry] = []
                for imported in item.imports:
                    target = by_module.get(imported)
                    if target is not None:
                        imports.append(
                            MapEntry(
                                path=target.path,
                                line=1,
                                relation=f"imports {imported} from {seed}",
                                source=seed,
                            )
                        )
                for reference in item.references:
                    for target_id in reference.target_symbol_ids:
                        target_symbol = by_id.get(target_id)
                        if (
                            target_symbol is not None
                            and target_symbol.path in by_path
                            and target_symbol.path != seed
                        ):
                            references.append(
                                MapEntry(
                                    path=target_symbol.path,
                                    line=target_symbol.start_line,
                                    signature=target_symbol.signature
                                    or target_symbol.qualified_name,
                                    relation=f"same-name reference at {seed}:{reference.line}",
                                    source=seed,
                                    heuristic=True,
                                )
                            )
                for mapping in snapshot.test_mappings:
                    target_path = None
                    if mapping.source_path == seed:
                        target_path = mapping.test_path
                    elif mapping.test_path == seed:
                        target_path = mapping.source_path
                    if target_path in by_path:
                        test_mappings.append(
                            MapEntry(
                                path=target_path,
                                line=1,
                                relation="source/test mapping",
                                source=seed,
                                heuristic=True,
                            )
                        )
                seen_relations: set[tuple[str, int, str | None]] = set()
                related = [
                    *sorted(imports, key=lambda entry: (entry.path, entry.line)),
                    *sorted(references, key=lambda entry: (entry.path, entry.line)),
                    *sorted(test_mappings, key=lambda entry: (entry.path, entry.line)),
                ]
                for entry in related:
                    key = (entry.path, entry.line, entry.relation)
                    if key in seen_relations:
                        continue
                    seen_relations.add(key)
                    if not append(entry):
                        break
                if result.truncated:
                    break
    if not result.entries:
        raise ValueError("map budget insufficient for a minimum entry")
    return result
