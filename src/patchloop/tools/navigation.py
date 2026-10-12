"""Optional, policy-authorized Python symbol navigation."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel

from patchloop.domain import ErrorKind
from patchloop.execution.policy import ActionDescriptor, normalize_path
from patchloop.intelligence.jedi_navigation import (
    NavigationLimitError,
    Query,
    allowed_path,
    probe,
    source_paths,
)
from patchloop.tools.base import Tool, ToolContext


class NavigatePythonTool(Tool):
    name = "navigate_python"
    description = (
        "Locate Python definitions or references at a repository path, 1-based line and "
        "0-based character column. Uses static Jedi analysis of repository Python sources. "
        "Returns up to 20 candidate locations, not a complete call graph. Verify candidates "
        "with read_file; use search_code/search_text if unsupported or unresolved."
    )
    input_model = Query

    def __init__(self) -> None:
        self._scope: tuple[str, str, tuple[str, ...]] | None = None
        self._scope_error: str | None = None

    def policy_descriptor(
        self, arguments: BaseModel, context: ToolContext, *, include_state: bool = True
    ) -> ActionDescriptor:
        query = Query.model_validate(arguments)
        allowed_path(context.repository, query.path)
        descriptor = super().policy_descriptor(arguments, context, include_state=include_state)
        self._scope_error = None
        try:
            paths = source_paths(context.repository)
        except NavigationLimitError as exc:
            self._scope = (str(context.repository), query.model_dump_json(), ())
            self._scope_error = str(exc)
            return descriptor
        # Include indirect imports/references, so file-scoped denies apply before source reads.
        resources = tuple(normalize_path(path, context) for path in paths)
        self._scope = (str(context.repository), query.model_dump_json(), paths)
        return descriptor.model_copy(update={"resources": resources})

    def run(self, arguments: BaseModel, context: ToolContext) -> str:
        query = Query.model_validate(arguments)
        scope, self._scope = self._scope, None
        if scope is None or scope[:2] != (str(context.repository), query.model_dump_json()):
            raise ValueError("navigation requires an authorized source scope")
        if self._scope_error is not None:
            result: dict[str, Any] = {
                "schema_version": "patchloop.python-navigation.v1",
                "query": query.model_dump(),
                "complete": False,
                "status": "resource_limit",
                "reason": self._scope_error,
                "candidates": [],
                "omitted_count": 0,
                "elapsed_seconds": 0,
                "hint": "Use search_code/search_text/read_file instead.",
            }
        else:
            result = probe(context.repository, query, approved_paths=scope[2])
        context.diagnostics["python_navigation"] = {
            "status": result["status"],
            "elapsed_seconds": result["elapsed_seconds"],
            "candidate_count": len(result["candidates"]),
            "omitted_count": result["omitted_count"],
            "snapshot_files": result.get("snapshot_files", 0),
        }
        return json.dumps(result, ensure_ascii=False)

    def classify_output(self, output: str) -> ErrorKind | None:
        status = json.loads(output)["status"]
        if status in {"ok", "unresolved"}:
            return None
        return ErrorKind.TIMEOUT if status == "timeout" else ErrorKind.EXECUTION_ERROR
