"""Safe repository-scoped read-only tools."""

from __future__ import annotations

import fnmatch
import hashlib
import json
from pathlib import Path
from typing import Self

from pydantic import BaseModel, Field, field_validator, model_validator

from patchloop.context.history import HISTORY_CAPTURE_LIMIT_BYTES
from patchloop.security import SecretRedactor, UntrustedContentGuard
from patchloop.tools.base import Tool, ToolContext, ToolInputModel
from patchloop.tools.contracts import ToolContractError, file_failure

IGNORED_DIRECTORIES = {
    ".git",
    ".mypy_cache",
    ".patchloop",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
}


def _matches_pattern(path: Path, root: Path, repository: Path, pattern: str) -> bool:
    if "/" not in pattern:
        return fnmatch.fnmatch(path.name, pattern)

    # **/ also matches zero directories; ordinary * remains within one component.
    def match(parts: tuple[str, ...], glob: tuple[str, ...]) -> bool:
        if not glob:
            return not parts
        if glob[0] == "**":
            return match(parts, glob[1:]) or bool(parts and match(parts[1:], glob))
        return bool(parts and fnmatch.fnmatch(parts[0], glob[0]) and match(parts[1:], glob[1:]))

    base = root if root.is_dir() else root.parent
    return any(
        match(path.relative_to(scope).parts, tuple(pattern.split("/")))
        for scope in (repository, base)
    )


def _safe_observation(text: str, context: ToolContext) -> str:
    redactor = context.read_redactor or (
        context.state_store.redactor if context.state_store else SecretRedactor()
    )
    return UntrustedContentGuard(redactor).inspect(text).safe_text


def _capture_observation(context: ToolContext, text: str, source: dict[str, object]) -> None:
    """Capture the requested observation before display paging, with a bounded UTF-8 prefix."""
    raw = text.encode("utf-8")
    prefix = raw[:HISTORY_CAPTURE_LIMIT_BYTES].decode("utf-8", errors="ignore")
    missing = len(raw) - len(prefix.encode("utf-8"))
    context.raw_history_capture = (
        json.dumps(
            {"source": source, "text": prefix, "missing_size_known": True}, ensure_ascii=False
        ),
        missing > 0,
        missing,
    )


def _observation_page(
    rows: list[dict[str, object]],
    source: dict[str, object],
    *,
    truncated: bool,
    **metadata: object,
) -> str:
    return json.dumps(
        {
            "schema_version": "patchloop.bounded-observation.v2",
            "source": source,
            "rows": rows,
            "display_omitted": truncated,
            **metadata,
        },
        ensure_ascii=False,
    )


def _files_under(root: Path, context: ToolContext) -> list[Path]:
    if context.code_understanding_profile == "portable_v1" and root.is_dir():
        from patchloop.intelligence.discovery import list_paths, ripgrep_path

        executable = ripgrep_path()
        context.diagnostics["discovery_backend"] = "ripgrep" if executable else "python_literal"
        if executable:
            paths, _ = list_paths(
                executable,
                root,
                ignored=IGNORED_DIRECTORIES,
                check_cancelled=context.check_cancelled,
            )
            return [
                path
                for path in paths
                if not any(
                    part in IGNORED_DIRECTORIES
                    for part in path.relative_to(context.repository).parts
                )
                and context.resolve_path(str(path.relative_to(context.repository)))
                == path.resolve()
            ]
    files: list[Path] = []
    for path in [root] if root.is_file() else root.rglob("*"):
        context.check_cancelled()
        relative = path.relative_to(context.repository)
        if not path.is_file() or any(part in IGNORED_DIRECTORIES for part in relative.parts):
            continue
        try:
            resolved = context.resolve_path(str(relative))
        except (OSError, ValueError):
            continue
        if resolved == path.resolve() and not path.is_symlink():
            files.append(path)
    return sorted(files)


class ListFilesInput(ToolInputModel):
    path: str = "."
    pattern: str = "*"
    max_files: int = Field(default=200, ge=1, le=2_000)


class RecoveryListFilesInput(ListFilesInput):
    @field_validator("path")
    @classmethod
    def nonempty_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty_path")
        return value


class ListFilesTool(Tool):
    scheduling = "read_parallel"
    name = "list_files"
    description = "List files inside the repository, optionally filtered by a glob pattern."
    input_model = ListFilesInput

    def input_model_for(self, version: str) -> type[BaseModel]:
        return RecoveryListFilesInput if version == "recovery_v1" else self.input_model

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = ListFilesInput.model_validate(arguments)
        root = context.resolve_path(request.path)
        if not root.is_dir():
            if context.tool_contract_version == "recovery_v1":
                raise ToolContractError(
                    file_failure(
                        "not_a_file",
                        f"not a directory: {request.path}",
                        request.path,
                        invoked=True,
                    )
                )
            raise ValueError(f"not a directory: {request.path}")
        matches = [
            path.relative_to(context.repository).as_posix()
            for path in _files_under(root, context)
            if _matches_pattern(path, root, context.repository, request.pattern)
        ]
        if context.tool_output_policy == "bounded_evidence_v2":
            source = {"kind": "list_files", "path": request.path, "pattern": request.pattern}
            safe = _safe_observation("\n".join(matches), context)
            _capture_observation(context, safe, source)
            rows = []
            used = 0
            for index, path in enumerate(safe.splitlines()[: request.max_files]):
                if used + len(path) > 4000:
                    break
                rows.append({"text": path, "offset": index, "next_offset": index + 1})
                used += len(path)
            return _observation_page(
                rows,
                source,
                truncated=len(rows) < len(matches),
                total_count=len(matches),
                scan_incomplete=False,
            )
        truncated = len(matches) > request.max_files
        matches = matches[: request.max_files]
        if truncated:
            matches.append(f"... truncated after {request.max_files} files")
        return "\n".join(matches)


class ReadFileInput(ToolInputModel):
    path: str
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    max_chars: int = Field(default=20_000, ge=1, le=200_000)


class RecoveryReadFileInput(ReadFileInput):
    @field_validator("path")
    @classmethod
    def nonempty_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty_path")
        return value

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("invalid_line_range")
        return self


class BoundedReadFileInput(RecoveryReadFileInput):
    start_offset: int = Field(default=0, ge=0)


class ReadFileTool(Tool):
    scheduling = "read_parallel"
    name = "read_file"
    description = "Read a UTF-8 text file or a selected inclusive line range."
    input_model = ReadFileInput

    def input_model_for(self, version: str) -> type[BaseModel]:
        return RecoveryReadFileInput if version == "recovery_v1" else self.input_model

    def input_model_for_context(self, context: ToolContext) -> type[BaseModel]:
        if context.tool_output_policy == "bounded_evidence_v2":
            return BoundedReadFileInput
        return super().input_model_for_context(context)

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model_for_context(context).model_validate(arguments)
        path = context.resolve_path(request.path)
        if not path.is_file():
            if context.tool_contract_version == "recovery_v1":
                raise ToolContractError(
                    file_failure(
                        "not_a_file",
                        f"not a file: {request.path}",
                        request.path,
                        invoked=True,
                    )
                )
            raise ValueError(f"not a file: {request.path}")
        context.remember_access(path)
        if request.end_line is not None and request.end_line < request.start_line:
            raise ValueError("end_line must be greater than or equal to start_line")
        raw_content = _read_bytes(path, context)
        content = raw_content.decode("utf-8")
        file_version = hashlib.sha256(raw_content).hexdigest()
        if context.tool_contract_version == "recovery_v1":
            context.diagnostics["resource_version"] = file_version
        lines = content.splitlines()
        selected = lines[request.start_line - 1 : request.end_line]
        if context.tool_output_policy == "bounded_evidence_v2":
            safe = _safe_observation("\n".join(selected), context)
            source = {
                "kind": "read_file",
                "path": request.path,
                "version": file_version,
                "start_line": request.start_line,
                "end_line": request.end_line,
                "start_offset": getattr(request, "start_offset", 0),
            }
            safe_lines = safe.split("\n") if selected else []
            requested_offset = getattr(request, "start_offset", 0)
            if requested_offset > (len(safe_lines[0]) if safe_lines else 0):
                raise ValueError("start_offset exceeds line length")
            requested_text = "\n".join(
                [safe_lines[0][requested_offset:], *safe_lines[1:]] if safe_lines else []
            )
            rows = []
            used = 0
            portable = context.code_understanding_profile == "portable_v1"
            display_limit = request.max_chars if portable else min(request.max_chars, 4000)
            for index, line in enumerate(safe_lines):
                context.check_cancelled()
                number = request.start_line + index
                offset = getattr(request, "start_offset", 0) if index == 0 else 0
                if offset > len(line):
                    raise ValueError("start_offset exceeds line length")
                # Whole lines are preferred; one oversized line makes bounded forward progress.
                remaining = display_limit - used
                if len(line) - offset > remaining and rows:
                    break
                piece = line[offset : offset + max(0, min(remaining, 1000))]
                partial = offset + len(piece) < len(line)
                rows.append(
                    {
                        "text": piece,
                        "line": number,
                        **(
                            {
                                "start_offset": offset,
                                "end_offset": offset + len(piece),
                                "partial_line": partial,
                            }
                            if offset or partial
                            else {}
                        ),
                        "next_start_line": number if partial else number + 1,
                        "next_start_offset": offset + len(piece) if partial else 0,
                    }
                )
                used += len(piece) + 1
                if partial or used >= display_limit:
                    break
            complete = len(rows) == len(safe_lines) and not (
                rows and rows[-1].get("partial_line", False)
            )
            source["line_grouping"] = "contiguous_v1"
            if path.suffix == ".py" and rows and context.python_code_intelligence:
                from patchloop.intelligence.index import python_scopes

                source["code_scopes"] = python_scopes(
                    content,
                    path.relative_to(context.repository).as_posix(),
                    rows[0]["line"],
                    rows[-1]["line"],
                )
            _capture_observation(context, requested_text, source)
            return _observation_page(
                rows,
                source,
                truncated=not complete,
                requested_line_count=len(safe_lines),
                effective_body_chars=display_limit,
                **({"read_presentation": "numbered_v1"} if portable else {}),
            )
        numbered = [
            f"{number}: {line}" for number, line in enumerate(selected, start=request.start_line)
        ]
        output = "\n".join(numbered)
        if len(output) > request.max_chars:
            if context.exploration_policy == "bounded_v1":
                kept = []
                used = 0
                for row in numbered:
                    if used + len(row) + 1 > request.max_chars:
                        break
                    kept.append(row)
                    used += len(row) + 1
                next_line = request.start_line + len(kept)
                return "\n".join(kept) + f"\n... truncated; next_start_line={next_line}"
            return output[: request.max_chars] + "\n... truncated"
        return output


class SearchTextInput(ToolInputModel):
    query: str = Field(min_length=1)
    path: str = "."
    pattern: str = "*"
    case_sensitive: bool = False
    max_results: int = Field(default=50, ge=1, le=500)


class RecoverySearchTextInput(SearchTextInput):
    @field_validator("path")
    @classmethod
    def nonempty_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty_path")
        return value


class PortableSearchTextInput(RecoverySearchTextInput):
    regex: bool = Field(default=False, description="Use ripgrep regular expression syntax.")


class SearchTextTool(Tool):
    scheduling = "read_parallel"
    name = "search_text"
    description = "Search UTF-8 repository files and return file, line, and matching text."
    input_model = SearchTextInput

    def input_model_for(self, version: str) -> type[BaseModel]:
        return RecoverySearchTextInput if version == "recovery_v1" else self.input_model

    def input_model_for_context(self, context: ToolContext) -> type[BaseModel]:
        if context.code_understanding_profile == "portable_v1":
            return PortableSearchTextInput
        return super().input_model_for_context(context)

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        request = self.input_model_for_context(context).model_validate(arguments)
        root = context.resolve_path(request.path)
        if context.code_understanding_profile == "portable_v1":
            result = _portable_search(context, request, root)
            if result is not None:
                return result
        query = request.query if request.case_sensitive else request.query.casefold()
        matches: list[str] = []
        framework = context.tool_output_policy == "bounded_evidence_v2"
        collected: list[dict[str, object]] = []
        limit = min(request.max_results, 200) if framework else request.max_results
        for path in _files_under(root, context):
            if not _matches_pattern(path, root, context.repository, request.pattern):
                continue
            try:
                raw_content = _read_bytes(path, context)
                lines = raw_content.decode("utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for line_number, line in enumerate(lines, start=1):
                context.check_cancelled()
                candidate = line if request.case_sensitive else line.casefold()
                if query in candidate:
                    relative = path.relative_to(context.repository).as_posix()
                    context.remember_access(path)
                    matches.append(f"{relative}:{line_number}:{line.strip()}")
                    if framework:
                        text = _safe_observation(line, context)
                        collected.append(
                            {
                                "path": relative,
                                "line": line_number,
                                "text": text,
                                "version": hashlib.sha256(raw_content).hexdigest(),
                            }
                        )
                    if len(matches) >= limit:
                        if framework:
                            return _search_page(context, request, collected, incomplete=True)
                        matches.append(f"... truncated after {request.max_results} results")
                        return "\n".join(matches)
        if framework:
            return _search_page(context, request, collected, incomplete=False)
        return "\n".join(matches)


def _portable_search(
    context: ToolContext, request: PortableSearchTextInput, root: Path
) -> str | None:
    from patchloop.intelligence.discovery import DiscoveryError, ripgrep_path, search_paths

    executable = ripgrep_path()
    context.diagnostics["discovery_backend"] = "ripgrep" if executable else "python_literal"
    if not executable:
        if request.regex:
            raise DiscoveryError("regex_backend_unavailable: install ripgrep or use literal search")
        return None
    paths = [
        path
        for path in _files_under(root, context)
        if _matches_pattern(path, root, context.repository, request.pattern)
    ]
    matches, incomplete = search_paths(
        executable,
        context.repository,
        paths,
        request.query,
        regex=request.regex,
        case_sensitive=request.case_sensitive,
        max_results=request.max_results,
        check_cancelled=context.check_cancelled,
    )
    allowed = {path.relative_to(context.repository).as_posix(): path for path in paths}
    versions: dict[str, str] = {}
    for match in matches:
        relative = str(match["path"]).replace("\\", "/")
        if relative not in allowed:
            raise DiscoveryError("search_backend_outside_requested_scope")
        path = context.resolve_path(relative)
        if path.is_symlink():
            raise DiscoveryError("search_source_changed")
        if relative not in versions:
            versions[relative] = hashlib.sha256(_read_bytes(path, context)).hexdigest()
        match.update(
            path=relative,
            version=versions[relative],
            text=_safe_observation(str(match["text"]), context),
        )
        context.remember_access(path)
    if context.tool_output_policy == "bounded_evidence_v2":
        return _search_page(context, request, matches, incomplete=incomplete)
    output = "\n".join(f"{m['path']}:{m['line']}:{str(m['text']).strip()}" for m in matches)
    return output + ("\n... search incomplete; narrow query" if incomplete else "")


def _search_page(
    context: ToolContext,
    request: SearchTextInput,
    collected: list[dict[str, object]],
    *,
    incomplete: bool,
) -> str:
    source = {
        "kind": "search_text",
        "path": request.path,
        "query": request.query,
        "pattern": request.pattern,
    }
    if context.code_understanding_profile == "portable_v1":
        source.update(
            regex=getattr(request, "regex", False),
            backend=context.diagnostics.get("discovery_backend"),
        )
    _capture_observation(context, json.dumps(collected, ensure_ascii=False), source)
    rows = []
    used = 0
    for index, match in enumerate(collected):
        original = str(match["text"])
        text = original[: min(1000, 4000 - used)]
        if not text and original:
            break
        rows.append(
            {
                **match,
                "text": text,
                "partial_line": len(text) < len(original),
                "offset": index,
                "next_offset": index + 1,
            }
        )
        used += len(text)
    return _observation_page(
        rows,
        source,
        truncated=len(rows) != len(collected) or any(row["partial_line"] for row in rows),
        collected_count=len(collected),
        has_more=incomplete,
        scan_incomplete=incomplete,
        missing_size_known=not incomplete,
    )


def _read_bytes(path: Path, context: ToolContext) -> bytes:
    chunks = []
    with path.open("rb") as stream:
        while True:
            context.check_cancelled()
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)
