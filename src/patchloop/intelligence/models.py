"""Data models for repository indexing, retrieval, and evaluation."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from patchloop.domain import utc_now

CodeLanguage = Literal["python", "go", "java", "javascript", "typescript"]
IndexMode = Literal["python", "multilingual"]
PYTHON_PARSER_VERSION = f"python-ast-{sys.version_info.major}.{sys.version_info.minor}-v2"


class SymbolKind(StrEnum):
    MODULE = "module"
    CLASS = "class"
    FUNCTION = "function"
    METHOD = "method"
    TYPE = "type"


class CodeSymbol(BaseModel):
    id: str
    name: str
    qualified_name: str
    kind: SymbolKind
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    signature: str = ""
    docstring: str = ""


class CodeReference(BaseModel):
    name: str
    path: str
    line: int = Field(ge=1)
    scope: str
    scope_symbol_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    target_symbol_ids: list[str] = Field(default_factory=list)


class IndexedFile(BaseModel):
    path: str
    module: str
    digest: str
    line_count: int = Field(ge=0)
    language: CodeLanguage = Field(default="python", exclude_if=lambda value: value == "python")
    is_test: bool = False
    imports: list[str] = Field(default_factory=list)
    symbols: list[CodeSymbol] = Field(default_factory=list)
    references: list[CodeReference] = Field(default_factory=list)
    parse_error: str | None = None


class TestMapping(BaseModel):
    source_path: str
    test_path: str
    reasons: list[str] = Field(min_length=1)


class RepositorySnapshot(BaseModel):
    version: int = 2
    parser_version: str = PYTHON_PARSER_VERSION
    index_mode: IndexMode = Field(default="python", exclude_if=lambda value: value == "python")
    repository: str
    files: list[IndexedFile]
    test_mappings: list[TestMapping] = Field(default_factory=list)
    indexed_at: datetime = Field(default_factory=utc_now)

    @property
    def digest(self) -> str:
        identity = [
            self.repository,
            self.version,
            self.parser_version,
            sorted((item.path, item.digest) for item in self.files),
        ]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    @property
    def symbol_count(self) -> int:
        return sum(len(item.symbols) for item in self.files)

    @property
    def reference_count(self) -> int:
        return sum(len(item.references) for item in self.files)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".index-{uuid4().hex}.tmp")
        try:
            temporary.write_text(self.model_dump_json(indent=2), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return path

    @classmethod
    def load(
        cls,
        path: Path,
        *,
        index_mode: IndexMode = "python",
        parser_version: str = PYTHON_PARSER_VERSION,
    ) -> RepositorySnapshot:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or data.get("version") != 2
            or data.get("index_mode", "python") != index_mode
            or data.get("parser_version") != parser_version
        ):
            raise ValueError("unsupported repository index schema, mode, or parser version")
        return cls.model_validate(data)


class SearchHit(BaseModel):
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    symbol: str
    symbol_kind: SymbolKind
    snippet: str
    score: float = Field(ge=0)
    features: dict[str, float]
    reasons: list[str]
    source: str = "repository_index"


class RetrievalTask(BaseModel):
    id: str
    repository: str
    query: str
    expected_paths: list[str] = Field(min_length=1)
    k: int = Field(default=3, ge=1, le=20)


class RetrievalTaskResult(BaseModel):
    task_id: str
    query: str
    expected_paths: list[str]
    baseline_paths: list[str]
    hybrid_paths: list[str]
    baseline_hit: bool
    hybrid_hit: bool


class RetrievalEvaluationReport(BaseModel):
    task_count: int = Field(ge=1)
    baseline_recall_at_k: float = Field(ge=0, le=1)
    hybrid_recall_at_k: float = Field(ge=0, le=1)
    improvement: float
    results: list[RetrievalTaskResult]
    generated_at: datetime = Field(default_factory=utc_now)
