"""Explainable repository intelligence tool."""

from __future__ import annotations

import json
from time import perf_counter

from pydantic import BaseModel, Field

from patchloop.intelligence import RepositoryIndexer, RepositorySearch, RepositorySnapshot
from patchloop.tools.base import Tool, ToolContext, ToolInputModel


class SearchCodeInput(ToolInputModel):
    query: str = Field(min_length=1)
    max_results: int = Field(default=10, ge=1, le=50)


class SearchCodeTool(Tool):
    name = "search_code"
    description = (
        "Search Python code using AST symbols, references, lightweight semantics, and "
        "source/test relationships. Returns scored evidence with ranking reasons."
    )
    input_model = SearchCodeInput

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = SearchCodeInput.model_validate(arguments)
        indexer = RepositoryIndexer(context.repository)
        index_path = context.repository / ".patchloop" / "repository-index.json"
        snapshot: RepositorySnapshot | None = None
        index_reason = "missing"
        load_started = perf_counter()
        if index_path.is_file():
            try:
                loaded = RepositorySnapshot.load(index_path)
                if indexer.is_current(loaded):
                    snapshot = loaded
                    index_reason = "current"
                else:
                    index_reason = "stale"
            except (OSError, ValueError):
                index_reason = "unreadable"
        load_ms = (perf_counter() - load_started) * 1_000
        built = snapshot is None
        build_started = perf_counter()
        if snapshot is None:
            snapshot = indexer.build()
        build_ms = (perf_counter() - build_started) * 1_000 if built else 0.0
        search_started = perf_counter()
        search = RepositorySearch(context.repository, snapshot)
        hits = search.search(
            request.query,
            limit=request.max_results,
            recent_paths=context.recent_paths,
        )
        context.diagnostics["repository_search"] = {
            "schema_version": "patchloop.repository-search.v1",
            "measurement": "measured",
            "index_action": "built" if built else "reused",
            "index_reason": index_reason,
            "load_and_validate_ms": load_ms,
            "build_ms": build_ms,
            "search_ms": (perf_counter() - search_started) * 1_000,
            "indexed_files": len(snapshot.files),
            "hit_count": len(hits),
        }
        for hit in reversed(hits):
            context.remember_access(context.resolve_path(hit.path))
        return json.dumps(
            [hit.model_dump(mode="json") for hit in hits],
            ensure_ascii=False,
            indent=2,
        )
