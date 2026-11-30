"""One-workspace search session, with content validation before every reuse."""

from __future__ import annotations

from pathlib import Path
from time import perf_counter
from typing import Any, Literal, overload

from patchloop.intelligence.index import RepositoryChangedError, RepositoryIndexer
from patchloop.intelligence.models import IndexMode, RepositorySnapshot, SearchHit
from patchloop.intelligence.search import RepositorySearch


def repository_index_path(repository: Path, index_mode: IndexMode = "python") -> Path:
    filename = (
        "repository-index-multilingual.json"
        if index_mode == "multilingual"
        else "repository-index.json"
    )
    return repository.resolve() / ".patchloop" / filename


class RepositorySearchSession:
    def __init__(self, *, index_mode: IndexMode = "python") -> None:
        self.index_mode = index_mode
        self.searcher: RepositorySearch | None = None
        self.metrics: dict[str, object] = {}

    def invalidate(self) -> None:
        self.searcher = None

    def acquire(
        self,
        repository: Path,
        cache_path: Path,
        expected_corpus_digest: str | None = None,
    ) -> RepositorySearch:
        root = repository.resolve(strict=True)
        started = perf_counter()
        if self.searcher is not None and self.searcher.repository != root:
            self.invalidate()
        if expected_corpus_digest is not None:
            from patchloop.evaluation.manifest import repository_tree_sha256

            if repository_tree_sha256(root) != expected_corpus_digest:
                self.invalidate()
                raise RepositoryChangedError("repository_changed: frozen corpus digest mismatch")
        indexer = RepositoryIndexer(root, index_mode=self.index_mode)
        snapshot = self.searcher.snapshot if self.searcher else None
        reason = "memory" if snapshot else "missing"
        load_ms = 0.0
        if snapshot is None and cache_path.is_file():
            load_started = perf_counter()
            try:
                snapshot = RepositorySnapshot.load(
                    cache_path, index_mode=self.index_mode, parser_version=indexer.parser_version
                )
                reason = "disk"
            except (OSError, ValueError):
                reason = "unreadable"
            load_ms = (perf_counter() - load_started) * 1000
        validate_started = perf_counter()
        if snapshot is not None and not indexer.is_current(snapshot):
            snapshot = None
            self.invalidate()
            reason = "stale"
        validate_ms = (perf_counter() - validate_started) * 1000
        built = snapshot is None
        build_ms = save_ms = 0.0
        cache_write_error = None
        if snapshot is None:
            build_started = perf_counter()
            snapshot = indexer.build()
            build_ms = (perf_counter() - build_started) * 1000
            save_started = perf_counter()
            try:
                snapshot.save(cache_path)
            except OSError as exc:
                cache_write_error = type(exc).__name__
            save_ms = (perf_counter() - save_started) * 1000
        init_started = perf_counter()
        if self.searcher is None or self.searcher.snapshot is not snapshot:
            self.searcher = RepositorySearch(root, snapshot)
        self.metrics = {
            "schema_version": "patchloop.repository-search.v2",
            "index_action": "built" if built else "reused",
            "index_reason": reason,
            "json_load_ms": load_ms,
            "scan_validate_ms": validate_ms,
            "load_and_validate_ms": load_ms + validate_ms,
            "build_ms": build_ms,
            "save_ms": save_ms,
            "cache_write_error": cache_write_error,
            "searcher_init_ms": (perf_counter() - init_started) * 1000,
            "acquire_ms": (perf_counter() - started) * 1000,
            "snapshot_digest": snapshot.digest,
            "indexed_files": len(snapshot.files),
        }
        return self.searcher

    @overload
    def search(
        self,
        repository: Path,
        cache_path: Path,
        query: str,
        *,
        expected_corpus_digest: str | None = None,
        evidence: Literal[True],
        **kwargs: Any,
    ) -> dict[str, Any]: ...

    @overload
    def search(
        self,
        repository: Path,
        cache_path: Path,
        query: str,
        *,
        expected_corpus_digest: str | None = None,
        evidence: Literal[False] = False,
        **kwargs: Any,
    ) -> list[SearchHit]: ...

    def search(
        self,
        repository: Path,
        cache_path: Path,
        query: str,
        *,
        expected_corpus_digest: str | None = None,
        evidence: bool = False,
        **kwargs: Any,
    ) -> list[SearchHit] | dict[str, Any]:
        for attempt in range(2):
            try:
                searcher = self.acquire(repository, cache_path, expected_corpus_digest)
                started = perf_counter()
                method = searcher.evidence_search if evidence else searcher.search
                hits = method(query, **kwargs)
                self.metrics["search_ms"] = (perf_counter() - started) * 1000
                validate_started = perf_counter()
                # Includes selected cached snippets and changes to the allowed file list.
                if not RepositoryIndexer(repository, index_mode=self.index_mode).is_current(
                    searcher.snapshot
                ):
                    raise RepositoryChangedError("repository_changed during query")
                if expected_corpus_digest is not None:
                    from patchloop.evaluation.manifest import repository_tree_sha256

                    if repository_tree_sha256(repository) != expected_corpus_digest:
                        raise RepositoryChangedError("repository_changed: frozen corpus drift")
                self.metrics["post_query_validate_ms"] = (perf_counter() - validate_started) * 1000
                self.metrics["resident_workspace_limit"] = 1
                return hits
            except (RepositoryChangedError, FileNotFoundError):
                self.invalidate()
                if attempt or expected_corpus_digest is not None:
                    raise RepositoryChangedError("repository_changed during query") from None
        raise AssertionError("unreachable")
