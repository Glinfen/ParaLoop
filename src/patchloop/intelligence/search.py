"""Explainable hybrid retrieval over a repository snapshot."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, Protocol

from patchloop.intelligence.index import RepositoryChangedError, decode_python
from patchloop.intelligence.models import (
    CodeSymbol,
    IndexedFile,
    RepositorySnapshot,
    SearchHit,
)

TOKEN_PATTERN = re.compile(r"[A-Za-z0-9]+")
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
TEST_INTENT = {"test", "regression", "verify", "specification", "coverage"}
IMPLEMENTATION_INTENT = {"implementation", "source", "production", "logic", "code"}
_SUPPORTED_SOURCE_TYPE = "supported source type"
CHINESE_TERMS = {
    "代码": " code ",
    "定位": " search ",
    "查找": " search ",
    "除法": " divide ",
    "实现": " implementation ",
    "测试": " test ",
    "回归": " regression ",
    "错误": " error ",
    "故障": " error ",
    "持久化": " persist ",
    "存储": " store ",
    "检查点": " checkpoint ",
    "恢复": " recovery ",
    "任务": " task ",
    "函数": " function ",
    "方法": " method ",
    "引用": " reference ",
}


def tokenize(text: str) -> list[str]:
    for chinese, replacement in CHINESE_TERMS.items():
        text = text.replace(chinese, replacement)
    expanded = CAMEL_BOUNDARY.sub(" ", text.replace("_", " "))
    return [token.casefold() for token in TOKEN_PATTERN.findall(expanded)]


class SemanticEncoder(Protocol):
    @property
    def name(self) -> str: ...

    def encode(self, text: str) -> Mapping[str, float]: ...


class SparseSemanticEncoder:
    """Dependency-free semantic fallback with replaceable encoder protocol."""

    _groups: ClassVar[dict[str, set[str]]] = {
        "calculate": {"arithmetic", "calculate", "calculation", "calculator", "math"},
        "divide": {"divide", "division", "fractional", "quotient"},
        "error": {"bug", "error", "exception", "failure", "fault"},
        "function": {"callable", "function", "method", "routine"},
        "persist": {"database", "persist", "persistence", "sqlite", "storage", "store"},
        "recover": {"checkpoint", "recover", "recovery", "resume", "restore"},
        "search": {"find", "locate", "query", "retrieval", "retrieve", "search"},
        "task": {"job", "task", "work"},
        "test": TEST_INTENT | {"assert", "pytest", "testing"},
    }
    _aliases: ClassVar[dict[str, str]] = {
        alias: canonical for canonical, group in _groups.items() for alias in group
    }

    @property
    def name(self) -> str:
        return "sparse-semantic-v1"

    def encode(self, text: str) -> Mapping[str, float]:
        normalized = [self._normalize(token) for token in tokenize(text)]
        counts = Counter(normalized)
        norm = math.sqrt(sum(value * value for value in counts.values())) or 1.0
        return {token: value / norm for token, value in counts.items()}

    def _normalize(self, token: str) -> str:
        alias = self._aliases.get(token)
        if alias is not None:
            return alias
        for suffix in ("ization", "ation", "ments", "ment", "ing", "ies", "ed", "s"):
            if token.endswith(suffix) and len(token) > len(suffix) + 3:
                return token[: -len(suffix)]
        return token


def cosine(left: Mapping[str, float], right: Mapping[str, float]) -> float:
    if len(left) > len(right):
        left, right = right, left
    return sum(value * right.get(token, 0.0) for token, value in left.items())


class RepositorySearch:
    def __init__(
        self,
        repository: Path,
        snapshot: RepositorySnapshot,
        semantic_encoder: SemanticEncoder | None = None,
    ) -> None:
        self.repository = repository.resolve(strict=True)
        if Path(snapshot.repository) != self.repository:
            raise ValueError("repository snapshot belongs to a different repository")
        self.snapshot = snapshot
        self.semantic_encoder = semantic_encoder or SparseSemanticEncoder()
        self._files = {item.path: item for item in snapshot.files}
        self._symbols = {symbol.id: symbol for item in snapshot.files for symbol in item.symbols}
        self._source_cache: dict[str, list[str]] = {}
        self._document_cache: dict[
            str, tuple[set[str], Mapping[str, float], set[str], set[str]]
        ] = {}
        self._snippet_cache: dict[str, str] = {}
        self._name_vectors: dict[str, Mapping[str, float]] = {}
        self._scope_targets: dict[str, set[str]] = {}
        self._test_source_names: dict[str, set[str]] = {}
        self._test_source_tokens: dict[str, set[str]] = {}
        self._test_to_sources: dict[str, set[str]] = {}
        self._source_to_tests: dict[str, set[str]] = {}
        for mapping in snapshot.test_mappings:
            self._test_to_sources.setdefault(mapping.test_path, set()).add(mapping.source_path)
            self._source_to_tests.setdefault(mapping.source_path, set()).add(mapping.test_path)
        for test_path, source_paths in self._test_to_sources.items():
            names = {
                symbol.name
                for source_path in source_paths
                for symbol in self._files[source_path].symbols
            }
            self._test_source_names[test_path] = names
            self._test_source_tokens[test_path] = set().union(
                *(set(tokenize(name)) for name in names)
            )

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        recent_paths: Sequence[str] = (),
        mode: str = "hybrid",
    ) -> list[SearchHit]:
        if not query.strip():
            raise ValueError("query must not be empty")
        if limit < 1:
            raise ValueError("limit must be positive")
        if mode not in {"text", "hybrid"}:
            raise ValueError(f"unsupported search mode: {mode}")
        query_tokens = set(tokenize(query))
        query_vector = self.semantic_encoder.encode(query)
        query_seed_ids = self._query_seed_ids(query_vector)
        seed_paths = {self._symbols[seed].path for seed in query_seed_ids}
        normalized_query = set(self.semantic_encoder.encode(" ".join(query_tokens)))
        wants_test = "test" in normalized_query
        wants_implementation = bool(query_tokens & IMPLEMENTATION_INTENT)
        recent = {path: 1.0 / (position + 1) for position, path in enumerate(recent_paths)}
        candidates: list[SearchHit] = []
        for item in self.snapshot.files:
            for symbol in item.symbols:
                hit = self._score(
                    query,
                    query_tokens,
                    query_vector,
                    query_seed_ids,
                    seed_paths,
                    wants_test,
                    wants_implementation,
                    item,
                    symbol,
                    recent.get(item.path, 0.0),
                    mode,
                )
                if hit.score > 0:
                    candidates.append(hit)
        candidates.sort(key=lambda hit: (-hit.score, hit.path, hit.start_line))
        unique_paths: list[SearchHit] = []
        seen: set[str] = set()
        for hit in candidates:
            if hit.path in seen:
                continue
            seen.add(hit.path)
            unique_paths.append(hit)
            if len(unique_paths) >= limit:
                break
        return unique_paths

    def evidence_search(
        self,
        query: str,
        *,
        limit: int = 10,
        scope: str = ".",
        query_kind: str = "auto",
        recent_paths: Sequence[str] = (),
        snippets: bool = True,
        two_symbols: bool = True,
        diagnostic: bool = False,
    ) -> dict[str, Any]:
        """Opt-in evidence protocol; legacy search remains reproducible."""
        if query_kind not in {"auto", "symbol", "text"}:
            raise ValueError("unsupported query_kind")
        if not 1 <= limit <= 50:
            raise ValueError("max_results must be between 1 and 50")
        target = (self.repository / scope).resolve(strict=True)
        target.relative_to(self.repository)
        scope = target.relative_to(self.repository).as_posix()
        files = [
            item
            for item in self.snapshot.files
            if scope == "." or item.path == scope or item.path.startswith(scope + "/")
        ]
        tokens = set(tokenize(query))
        vector = self.semantic_encoder.encode(query)
        seeds = self._query_seed_ids(vector)
        seed_paths = {self._symbols[key].path for key in seeds}
        recent = {path: 1 / (i + 1) for i, path in enumerate(recent_paths)}
        candidates = []
        eligible = []
        for item in files if tokens else []:
            for symbol in item.symbols:
                hit = self._score(
                    query,
                    tokens,
                    vector,
                    seeds,
                    seed_paths,
                    "test" in vector,
                    bool(tokens & IMPLEMENTATION_INTENT),
                    item,
                    symbol,
                    recent.get(item.path, 0),
                    "hybrid",
                )
                candidates.append(hit)
                relevant = any(
                    hit.features[key] > 0
                    for key in (
                        "keyword",
                        "symbol",
                        "path",
                        "semantic",
                    )
                ) or hit.features["symbol_distance"] in {0.6, 0.8, 1.0}
                if query_kind == "symbol":
                    relevant = query.strip() in {symbol.name, symbol.qualified_name}
                elif query_kind == "text":
                    relevant = query in self._symbol_text(symbol)
                if relevant:
                    eligible.append((hit, symbol))
        eligible.sort(
            key=lambda pair: (-pair[0].score, pair[0].path, pair[0].start_line, pair[1].id)
        )
        selected: list[tuple[SearchHit, CodeSymbol]] = []
        counts: Counter[str] = Counter()
        for pass_number in range(2 if two_symbols else 1):
            for hit, symbol in eligible:
                if counts[hit.path] != pass_number or any(s.id == symbol.id for _, s in selected):
                    continue
                selected.append((hit, symbol))
                counts[hit.path] += 1
                if len(selected) == limit:
                    break
            if len(selected) == limit:
                break
        hits = []
        for hit, symbol in selected:
            reasons = [
                reason.replace("symbol-graph proximity", "name/import heuristic proximity")
                for reason in hit.reasons
                if not reason.startswith(
                    (
                        "Python source preference",
                        _SUPPORTED_SOURCE_TYPE,
                        "recently accessed file",
                    )
                )
            ][:3]
            if query_kind in {"symbol", "text"}:
                reasons = [f"exact {query_kind} match", *reasons[:2]]
            windows = (
                self._evidence_snippets(symbol, query, query_kind)
                if snippets
                else [
                    self._window(
                        symbol,
                        symbol.start_line,
                        min(symbol.end_line, symbol.start_line + 11),
                        legacy=True,
                    )
                ]
            )
            hits.append(
                {
                    "symbol_id": symbol.id,
                    "path": hit.path,
                    "symbol": hit.symbol,
                    "symbol_kind": hit.symbol_kind.value,
                    "symbol_range": {"start_line": symbol.start_line, "end_line": symbol.end_line},
                    "snippets": windows,
                    "score": hit.score,
                    "reasons": reasons,
                    "source_digest": self._files[hit.path].digest,
                }
            )
        self.last_observation = {
            "profile": "evidence_v1",
            "query": query,
            "scope": scope,
            "candidate_count": len(candidates),
            "eligible_count": len(eligible),
            "returned_count": len(hits),
            "selected_symbol_ids": [s.id for _, s in selected],
            "filtered_reasons": {"no_query_match": len(candidates) - len(eligible)},
        }
        if diagnostic:
            self.last_observation["candidates"] = [
                {
                    "symbol_id": symbol.id,
                    "path": hit.path,
                    "start_line": symbol.start_line,
                    "end_line": symbol.end_line,
                    "rank": rank + 1,
                    "features": hit.features,
                }
                for rank, (hit, symbol) in enumerate(eligible)
            ]
        coverage, coverage_warning = self._coverage(files)
        return {
            "schema_version": "patchloop.search-evidence.v1",
            "status": "unsupported_query" if not tokens else "ok" if hits else "no_match",
            "scope": scope,
            "snapshot_digest": self.snapshot.digest,
            "coverage": coverage,
            "hits": hits,
            "omitted_hits": max(0, len(eligible) - len(hits)),
            **({"hint": "Provide an identifier or use search_text."} if not tokens else {}),
            **({"coverage_warning": coverage_warning} if coverage_warning else {}),
        }

    def _coverage(self, files: list[IndexedFile]) -> tuple[dict[str, Any], str | None]:
        errors = Counter(item.language for item in files if item.parse_error is not None)
        error_count = sum(errors.values())
        common = {
            "indexed_files": len(files),
            "parse_errors": error_count,
            "relationships": "name/import heuristics",
        }
        if self.snapshot.index_mode == "python":
            return (
                {
                    "language": "Python",
                    **common,
                    "complete_python_parse": error_count == 0,
                },
                (
                    "Some Python files could not be parsed; absence is unproven."
                    if error_count
                    else None
                ),
            )

        counts = Counter(item.language for item in files)
        warning = None
        if not files:
            warning = (
                "The scope contains zero indexed source files. Use search_text for literal search."
            )
        elif error_count:
            warning = (
                "Some source files have parse errors. "
                "Coverage is limited to parsed definitions and readable text."
            )
        return (
            {
                "language": "Multilingual",
                **common,
                "languages": {
                    language: {"indexed_files": counts[language], "parse_errors": errors[language]}
                    for language in sorted(counts)
                },
                "complete_parse": bool(files) and error_count == 0,
            },
            warning,
        )

    def _window(
        self, symbol: CodeSymbol, start: int, end: int, *, legacy: bool = False
    ) -> dict[str, Any]:
        text = "\n".join(self._source_lines(symbol.path)[start - 1 : end])
        complete = True
        if legacy and len(text) > 2000:
            text = text[:2000]
            complete = False
        return {
            "start_line": start,
            "end_line": start + len(text.split("\n")) - 1,
            "text": text,
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "last_line_complete": complete,
        }

    def _evidence_snippets(self, symbol: CodeSymbol, query: str, kind: str) -> list[dict[str, Any]]:
        lines = self._source_lines(symbol.path)
        tokens = set(tokenize(query))
        ranked = []
        for number in range(symbol.start_line, min(symbol.end_line, len(lines)) + 1):
            line = lines[number - 1]
            exact = bool(query.strip()) and query.strip() in line
            overlap = len(tokens & set(tokenize(line)))
            if exact or overlap:
                ranked.append((-int(exact), -overlap, number))
        ranked.sort()
        centers = ([symbol.start_line] if kind == "symbol" else []) + [r[2] for r in ranked]
        if not centers:
            centers = [symbol.start_line]
        windows: list[tuple[int, int]] = []
        for center in centers:
            start = max(symbol.start_line, center - 2)
            end = min(symbol.end_line, start + 7)
            contained = False
            for index, (left, right) in enumerate(windows):
                if start <= right and end >= left:
                    if max(end, right) - min(start, left) < 8:
                        windows[index] = (min(start, left), max(end, right))
                        contained = True
                    elif left <= center <= right:
                        contained = True
                    elif center > right:
                        start = right + 1
                    else:
                        end = left - 1
            if contained:
                continue
            windows.append((start, end))
            if len(windows) == 2:
                break
        return [self._window(symbol, start, end) for start, end in sorted(windows)]

    def _score(
        self,
        query: str,
        query_tokens: set[str],
        query_vector: Mapping[str, float],
        query_seed_ids: set[str],
        seed_paths: set[str],
        wants_test: bool,
        wants_implementation: bool,
        item: IndexedFile,
        symbol: CodeSymbol,
        recent_access: float,
        mode: str,
    ) -> SearchHit:
        snippet = self._snippet_cache.get(symbol.id)
        if snippet is None:
            snippet = self._snippet(symbol)
            self._snippet_cache[symbol.id] = snippet
        document = self._document_cache.get(symbol.id)
        if document is None:
            searchable_text = self._symbol_text(symbol)
            raw_document = " ".join(
                [
                    item.path,
                    item.module,
                    symbol.name,
                    symbol.qualified_name,
                    symbol.docstring,
                    searchable_text,
                ]
            )
            document = (
                set(tokenize(raw_document)),
                self.semantic_encoder.encode(raw_document),
                set(tokenize(f"{symbol.name} {symbol.qualified_name}")),
                set(tokenize(item.path)),
            )
            self._document_cache[symbol.id] = document
        document_tokens, document_vector, symbol_tokens, path_tokens = document
        keyword = len(query_tokens & document_tokens) / max(1, len(query_tokens))
        symbol_match = len(query_tokens & symbol_tokens) / max(1, len(query_tokens))
        path_match = len(query_tokens & path_tokens) / max(1, len(query_tokens))
        semantic = cosine(query_vector, document_vector)
        symbol_distance = self._symbol_proximity(symbol, query_seed_ids, seed_paths)
        test_relation = self._test_relation(
            query_tokens, item.path, symbol, wants_test, wants_implementation
        )
        multilingual = self.snapshot.index_mode == "multilingual"
        file_type = 1.0 if multilingual or item.path.endswith(".py") else 0.0
        features = {
            "keyword": keyword,
            "symbol": symbol_match,
            "semantic": semantic,
            "path": path_match,
            "symbol_distance": symbol_distance,
            "file_type": file_type,
            "recent_access": recent_access,
            "test_relation": test_relation,
        }
        if mode == "text":
            score = keyword
            reasons = [f"keyword overlap {keyword:.2f}"] if keyword else []
            source = "text_baseline"
        else:
            score = (
                0.28 * keyword
                + 0.22 * symbol_match
                + 0.25 * semantic
                + 0.07 * path_match
                + 0.07 * symbol_distance
                + 0.03 * file_type
                + 0.02 * recent_access
                + 0.06 * test_relation
            )
            reasons = self._reasons(features, multilingual=multilingual)
            parser = "ast" if item.language == "python" else "tree-sitter"
            source = f"{parser}+text+{self.semantic_encoder.name}"
        return SearchHit(
            path=item.path,
            start_line=symbol.start_line,
            end_line=symbol.end_line,
            symbol=symbol.qualified_name,
            symbol_kind=symbol.kind,
            snippet=snippet,
            score=round(score, 6),
            features={name: round(value, 6) for name, value in features.items()},
            reasons=reasons,
            source=source,
        )

    def _query_seed_ids(self, query_vector: Mapping[str, float]) -> set[str]:
        seeds: set[str] = set()
        for symbol in self._symbols.values():
            vector = self._name_vectors.get(symbol.id)
            if vector is None:
                vector = self.semantic_encoder.encode(symbol.name)
                self._name_vectors[symbol.id] = vector
            if cosine(query_vector, vector) > 0:
                seeds.add(symbol.id)
        return seeds

    def _symbol_proximity(
        self, candidate: CodeSymbol, seeds: set[str], seed_paths: set[str]
    ) -> float:
        if candidate.id in seeds:
            return 1.0
        referenced = self._scope_targets.get(candidate.id)
        if referenced is None:
            item = self._files[candidate.path]
            referenced = {
                target
                for reference in item.references
                if reference.scope_symbol_id == candidate.id
                or (
                    reference.scope_symbol_id is None
                    and reference.scope == candidate.qualified_name
                )
                for target in reference.target_symbol_ids
            }
            self._scope_targets[candidate.id] = referenced
        if referenced & seeds:
            return 0.8
        if candidate.path in seed_paths:
            return 0.4
        related_paths = self._source_to_tests.get(
            candidate.path, set()
        ) | self._test_to_sources.get(candidate.path, set())
        if related_paths & seed_paths:
            return 0.6
        return 0.0

    def _test_relation(
        self,
        query_tokens: set[str],
        path: str,
        symbol: CodeSymbol,
        wants_test: bool,
        wants_implementation: bool,
    ) -> float:
        item = self._files[path]
        if wants_test and item.is_test:
            return 1.0
        if wants_implementation and not item.is_test:
            return 1.0
        if (
            item.is_test
            and self._test_to_sources.get(path)
            and (
                symbol.name in self._test_source_names[path]
                or query_tokens & self._test_source_tokens[path]
            )
        ):
            return 0.6
        return 0.0

    def _snippet(self, symbol: CodeSymbol) -> str:
        lines = self._source_lines(symbol.path)
        start = symbol.start_line - 1
        end = min(symbol.end_line, start + 12)
        return "\n".join(lines[start:end])[:2_000]

    def _symbol_text(self, symbol: CodeSymbol) -> str:
        lines = self._source_lines(symbol.path)
        start = symbol.start_line - 1
        return "\n".join(lines[start : symbol.end_line])[:50_000]

    def _source_lines(self, relative_path: str) -> list[str]:
        cached = self._source_cache.get(relative_path)
        if cached is not None:
            return cached
        path = (self.repository / relative_path).resolve(strict=True)
        path.relative_to(self.repository)
        content = path.read_bytes()
        indexed = self._files[relative_path]
        if hashlib.sha256(content).hexdigest() != indexed.digest:
            raise RepositoryChangedError("repository_changed while reading search evidence")
        try:
            text = (
                decode_python(content) if indexed.language == "python" else content.decode("utf-8")
            )
            lines = text.splitlines()
        except (SyntaxError, UnicodeError, LookupError):
            lines = []
        self._source_cache[relative_path] = lines
        return lines

    @staticmethod
    def _reasons(features: Mapping[str, float], *, multilingual: bool = False) -> list[str]:
        labels = {
            "keyword": "keyword overlap",
            "symbol": "symbol-name match",
            "semantic": "semantic similarity",
            "path": "path match",
            "symbol_distance": "symbol-graph proximity",
            "file_type": _SUPPORTED_SOURCE_TYPE if multilingual else "Python source preference",
            "recent_access": "recently accessed file",
            "test_relation": "source/test relationship",
        }
        weights = {
            "keyword": 0.28,
            "symbol": 0.22,
            "semantic": 0.25,
            "path": 0.07,
            "symbol_distance": 0.07,
            "file_type": 0.03,
            "recent_access": 0.02,
            "test_relation": 0.06,
        }
        ranked = sorted(
            features.items(),
            key=lambda item: (-(item[1] * weights[item[0]]), item[0]),
        )
        return [f"{labels[name]} {value:.2f}" for name, value in ranked if value > 0][:5]
