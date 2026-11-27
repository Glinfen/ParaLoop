"""Explainable repository intelligence tool."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from pydantic import BaseModel, Field

from patchloop.intelligence import RepositoryIndexer, RepositorySearch
from patchloop.intelligence.cache import RepositorySearchSession, repository_index_path
from patchloop.intelligence.models import IndexMode
from patchloop.intelligence.repo_map import build_repo_map
from patchloop.tools.base import Tool, ToolContext, ToolInputModel


class SearchCodeInput(ToolInputModel):
    query: str = Field(min_length=1)
    max_results: int = Field(default=10, ge=1, le=50)


class EvidenceSearchCodeInput(SearchCodeInput):
    path: str = Field(default=".", description="Limit to this repository file or directory.")
    query_kind: Literal["auto", "symbol", "text"] = Field(
        default="auto",
        description=(
            "symbol: exact case-sensitive name/qualified name; text: case-sensitive literal; "
            "auto: hybrid matching. Symbol mode never silently falls back."
        ),
    )


class SearchCodeTool(Tool):
    name = "search_code"
    description = (
        "Search Python code using AST symbols, references, lightweight semantics, and "
        "source/test relationships. Returns scored evidence with ranking reasons."
    )
    input_model = SearchCodeInput

    def __init__(
        self, retrieval_profile: str = "legacy_v1", *, index_mode: IndexMode = "python"
    ) -> None:
        if retrieval_profile not in {"legacy_v1", "evidence_v1"}:
            raise ValueError("unsupported retrieval profile")
        self.retrieval_profile = retrieval_profile
        if retrieval_profile == "evidence_v1":
            self.input_model = EvidenceSearchCodeInput
        if index_mode == "multilingual":
            self.description = (
                "Search Python, Go, Java, JavaScript, and TypeScript code using indexed symbols, "
                "text, references, and source/test relationships. Returns scored source locations."
            )
        self.session = RepositorySearchSession(index_mode=index_mode)

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model.model_validate(arguments)
        options: dict[str, Any] = {}
        if isinstance(request, EvidenceSearchCodeInput):
            resolved = context.resolve_path(request.path)
            scope = resolved.relative_to(context.repository).as_posix()
            options = {"evidence": True, "scope": scope, "query_kind": request.query_kind}
        hits = self.session.search(
            context.repository,
            repository_index_path(context.repository, self.session.index_mode),
            request.query,
            limit=request.max_results,
            recent_paths=context.recent_paths,
            **options,
        )
        rows = hits["hits"] if isinstance(hits, dict) else hits
        diagnostics = {**self.session.metrics, "hit_count": len(rows)}
        context.diagnostics["repository_search"] = diagnostics
        if options:
            assert self.session.searcher is not None
            context.diagnostics["retrieval.observation"] = self.session.searcher.last_observation
        for hit in reversed(rows):
            context.remember_access(context.resolve_path(hit["path"] if options else hit.path))
        started = perf_counter()
        output = json.dumps(
            hits if options else [hit.model_dump(mode="json") for hit in hits],
            ensure_ascii=False,
            indent=2,
        )
        diagnostics["serialization_ms"] = (perf_counter() - started) * 1000
        return output


class ExperimentSearchCodeTool(Tool):
    """B/C search with a corpus-keyed snapshot outside the model-readable tree."""

    name = SearchCodeTool.name
    description = SearchCodeTool.description
    input_model = SearchCodeInput

    def __init__(self, cache_directory: Path, corpus_sha256: str) -> None:
        self.cache_directory = cache_directory
        self.corpus_sha256 = corpus_sha256
        self._searcher: RepositorySearch | None = None
        self._index_metrics: dict[str, object] = {}

    def _search(self, repository: Path) -> RepositorySearch:
        if self._searcher is None:
            from patchloop.evaluation.retrieval_experiment import load_snapshot

            snapshot = load_snapshot(
                repository, self.corpus_sha256, self.cache_directory, self._index_metrics
            )
            self._searcher = RepositorySearch(repository, snapshot)
        else:
            started = perf_counter()
            current = RepositoryIndexer(repository).is_current(self._searcher.snapshot)
            self._index_metrics = {
                "index_action": "reused",
                "index_reason": "current" if current else "stale",
                "load_and_validate_ms": (perf_counter() - started) * 1000,
                "build_ms": 0.0,
                "save_ms": 0.0,
            }
            if not current:
                raise ValueError("repository snapshot is stale")
        return self._searcher

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = SearchCodeInput.model_validate(arguments)
        searcher = self._search(context.repository)
        search_started = perf_counter()
        hits = searcher.search(
            request.query, limit=request.max_results, recent_paths=context.recent_paths
        )
        context.diagnostics["repository_search"] = {
            **self._index_metrics,
            "search_ms": (perf_counter() - search_started) * 1000,
            "indexed_files": len(searcher.snapshot.files),
            "hit_count": len(hits),
        }
        for hit in reversed(hits):
            context.remember_access(context.resolve_path(hit.path))
        return json.dumps(
            [hit.model_dump(mode="json") for hit in hits], ensure_ascii=False, indent=2
        )


class SharedExperimentSearchCodeTool(SearchCodeTool):
    """New B0/B1 share production lifecycle; the old experiment adapter stays frozen."""

    def __init__(
        self, cache_directory: Path, corpus_sha256: str, retrieval_profile: str = "legacy_v1"
    ) -> None:
        super().__init__(retrieval_profile)
        self.cache_directory = cache_directory
        self.corpus_sha256 = corpus_sha256

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model.model_validate(arguments)
        options: dict[str, Any] = {}
        if isinstance(request, EvidenceSearchCodeInput):
            path = context.resolve_path(request.path).relative_to(context.repository).as_posix()
            options = {"evidence": True, "scope": path, "query_kind": request.query_kind}
        result = self.session.search(
            context.repository,
            self.cache_directory / f"{self.corpus_sha256}-v2.json",
            request.query,
            expected_corpus_digest=self.corpus_sha256,
            limit=request.max_results,
            recent_paths=context.recent_paths,
            **options,
        )
        rows = result["hits"] if options else result
        context.diagnostics["repository_search"] = {**self.session.metrics, "hit_count": len(rows)}
        if options:
            assert self.session.searcher is not None
            context.diagnostics["retrieval.observation"] = self.session.searcher.last_observation
        for row in reversed(rows):
            context.remember_access(context.resolve_path(row["path"] if options else row.path))
        return json.dumps(
            result if options else [row.model_dump(mode="json") for row in rows], ensure_ascii=False
        )


class GetRepoMapInput(ToolInputModel):
    query: str = Field(min_length=1)
    path: str = "."
    budget_tokens: int = Field(default=2000, ge=1, le=2000)


class GetRepoMapTool(Tool):
    name = "get_repo_map"
    description = "Return a bounded local map of Python definitions and labeled relationships."
    input_model = GetRepoMapInput

    def __init__(
        self,
        search_tool: ExperimentSearchCodeTool,
        read_paths: Callable[[ToolContext], tuple[str, ...]],
    ) -> None:
        self.search_tool = search_tool
        self.read_paths = read_paths
        self.calls = 0

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        if self.calls >= 2:
            raise ValueError("repo map call limit reached")
        request = GetRepoMapInput.model_validate(arguments)
        context.resolve_path(request.path)
        search = self.search_tool._search(context.repository)
        self.calls += 1
        build_started = perf_counter()
        result = build_repo_map(
            search.snapshot,
            search,
            request.query,
            self.search_tool.corpus_sha256,
            path=request.path,
            budget_tokens=request.budget_tokens,
            read_paths=self.read_paths(context),
        )
        build_ms = (perf_counter() - build_started) * 1000
        serialize_started = perf_counter()
        output = result.model_dump_json(exclude_none=True)
        context.diagnostics["repository_map"] = {
            "build_ms": build_ms,
            "serialization_ms": (perf_counter() - serialize_started) * 1000,
            "entry_count": len(result.entries),
            "truncated": result.truncated,
            "orientation_only": result.orientation_only,
        }
        return output
