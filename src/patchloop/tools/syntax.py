"""Compile only the just-written source; never import or execute repository code."""

from __future__ import annotations

import hashlib
import platform
from pathlib import PurePosixPath

from patchloop.domain import PostEditDiagnostics


def check_python_edit(
    call_id: str, path: str, source: str, *, changed: bool
) -> PostEditDiagnostics:
    evidence = PostEditDiagnostics(
        call_id=call_id,
        path=path,
        target_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        checker_python=platform.python_version(),
        status="clean",
    )
    reason = (
        "unchanged"
        if not changed
        else "not_python"
        if PurePosixPath(path).suffix != ".py"
        else "size_limit"
        if len(source.encode("utf-8")) > 256 * 1024
        else None
    )
    if reason:
        return evidence.model_copy(update={"status": "skipped", "reason": reason})
    try:
        compile(source, path, "exec", dont_inherit=True, optimize=0)
    except SyntaxError as exc:
        return evidence.model_copy(
            update={
                "status": "invalid",
                "error_type": type(exc).__name__,
                "line": exc.lineno,
                "column": exc.offset,
                "message": exc.msg[:240],
            }
        )
    except Exception as exc:
        # Only the pure compiler is inside this boundary. Control exceptions inherit
        # BaseException; no filesystem, ownership or cancellation callback runs here.
        return evidence.model_copy(
            update={
                "status": "unavailable",
                "reason": "checker_error",
                "error_type": type(exc).__name__,
            }
        )
    return evidence


def diagnostic_display(evidence: PostEditDiagnostics) -> dict[str, object]:
    """Small projection; the complete evidence remains in the receipt."""
    import json

    from patchloop.context.engine import ContextEngine
    from patchloop.providers.base import ModelMessage

    value = evidence.model_dump(mode="json", exclude_none=True)
    value["path"] = evidence.path[:160] + ("…" if len(evidence.path) > 160 else "")
    value["tests_run"] = False
    while (
        ContextEngine.estimate_message(ModelMessage(role="tool", content=json.dumps(value))) > 512
    ):
        for key in ("message", "path", "call_id"):
            if len(str(value.get(key, ""))) > 16:
                value[key] = str(value[key])[: len(str(value[key])) // 2] + "…"
                break
        else:
            break
    return value
